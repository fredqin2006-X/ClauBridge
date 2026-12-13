global using System.IO;
global using System.Net.Http;
using System.Diagnostics;
using System.Text;
using System.Text.Json;
using SafeCode.Core;

namespace SafeCode.Desktop;

public sealed record DesktopResolution(int Width = 1280, int Height = 800);

internal static class ConnectionErrors
{
    public static string DescribeOperation(Exception error) => UserErrorText.Describe(error);
}

// One private stdio connection per Qt process. Credentials never go in argv or logs.
internal sealed class Manager
{
    private readonly string directory = Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "SafeCodeFaithfulTest", "vps");
    private static readonly JsonSerializerOptions Json = new(JsonSerializerDefaults.Web);
    private SshSession? session;
    private WindowsHostControl? control;
    private RdpDesktop? desktop;
    private readonly List<Process> terminals = [];
    private static readonly object outputLock = new();
    private static void Send(object value)
    {
        lock (outputLock) Console.WriteLine(JsonSerializer.Serialize(value, Json));
    }

    private static void Progress(string line)
    {
        // Never forward arbitrary command output or account details into the UI log.
        string[] stages = ["正在更新软件源", "正在下载系统更新", "软件包已下载", "系统准备完成",
            "正在创建工作用户", "正在通过 VPS 网络获取 Claude Code", "VPS 下载完成", "正在为普通工作用户安装",
            "正在等待任务通道", "正在建立服务器任务通道", "远端任务已启动", "SSH 认证成功", "准备远端部署模块"];
        foreach (var stage in stages)
            if (line.Contains(stage, StringComparison.Ordinal)) { Send(new { progress = stage }); return; }
    }

    [STAThread]
    static int Main(string[] args)
    {
        if (args is ["--host-bridge-install", var path])
            return HostBridgeInstaller.RunAsync(path).GetAwaiter().GetResult();
        if (args is not ["--stdio"]) return 2;
        Console.InputEncoding = Console.OutputEncoding = new UTF8Encoding(false);
        Application.SetHighDpiMode(HighDpiMode.PerMonitorV2);
        Application.EnableVisualStyles();
        var manager = new Manager();
        Application.Idle += Start;
        Application.Run();
        return 0;

        async void Start(object? sender, EventArgs e)
        {
            Application.Idle -= Start;
            SynchronizationContext.SetSynchronizationContext(new WindowsFormsSynchronizationContext());
            using var reader = new StreamReader(Console.OpenStandardInput(), Encoding.UTF8);
            while (await Task.Run(reader.ReadLine) is string line)
            {
                try
                {
                    using var doc = JsonDocument.Parse(line);
                    var body = doc.RootElement;
                    var op = body.GetProperty("op").GetString()!;
                    var value = await manager.Handle(op, body);
                    Send(new { ok = true, value });
                    if (op == "quit") break;
                }
                catch (HostTrustRequiredException ex) { Send(new { trust = ex.Key }); }
                catch (Exception ex)
                {
                    var msg = ex is ArgumentException or InvalidOperationException or UnsupportedOsException or SshSetupConnectionException
                        ? ex.Message : ex is Renci.SshNet.Common.SshAuthenticationException ? "SSH 登录失败，请检查账号和密码。"
                        : "操作失败，请检查 SSH 连接、服务器权限与组件状态。(" + ex.GetType().Name + ")";
                    Send(new { error = msg });
                }
            }
            try { await manager.Close(); } finally { Application.ExitThread(); }
        }
    }

    private async Task Close()
    {
        if (control?.Enabled == true) await control.DisableAsync();
        if (session?.HasMounts == true) await session.UnmountAsync();
        desktop?.Close();
        desktop = null;
        foreach (var term in terminals) term.Dispose();
        terminals.Clear();
        session?.Dispose();
        session = null;
    }

    private async Task<object> Snapshot(SshSession target)
    {
        var server = target.Server!;
        var faithful = await target.Faithful("inspect");
        server.Statuses["faithful"] = faithful.GetProperty("healthy").GetBoolean();
        return new {
            target.Host, target.Port, target.Fingerprint, server, faithful,
            mounts = target.GetMountStatus(), mappings = target.ReadMountMappings(),
            control = control?.Status, known = target.KnownHostsPath,
            key = server.Statuses.GetValueOrDefault("ssh") ? target.CreateWorkspaceKey().Path : ""
        };
    }

    private async Task<object> Handle(string op, JsonElement body)
    {
        string Text(string field) => body.TryGetProperty(field, out var v) ? v.GetString() ?? "" : "";
        bool Confirmed() => body.TryGetProperty("confirmed", out var yes) && yes.ValueKind == JsonValueKind.True;
        if (op == "check") return SshSession.CheckResources();
        if (op is "disconnect" or "quit") { await Close(); return true; }
        if (op == "connect")
        {
            if (session != null) throw new InvalidOperationException("请先断开当前管理会话。");
            var login = new ConnectionSettings(Text("host").Trim(), Text("user").Trim(), Text("password"), body.GetProperty("port").GetInt32());
            if (login.Host is "127.0.0.1" or "::1" or "localhost")
                throw new ArgumentException("请填写独立 Ubuntu VPS 的地址。");
            var candidate = new SshSession(directory);
            candidate.Log += Progress;
            try
            {
                await candidate.ConnectAsync(login, k => k.PreviousFingerprint == null && k.Fingerprint == Text("trust"));
                var result = await Snapshot(candidate);
                session = candidate;
                return result;
            }
            catch { candidate.Dispose(); throw; }
        }
        var s = session ?? throw new InvalidOperationException("请先连接独立 VPS。");
        var ct = CancellationToken.None;
        if (op is not ("inspect" or "account" or "cloud.login" or "rdp" or "resize" or "terminal"
            or "cloud.open" or "socks.probe" or "host.disable" or "unmount" or "verify" or "resume") && !Confirmed())
            throw new ArgumentException("需要确认本次操作。");
        switch (op)
        {
            case "inspect":
                await s.RequestAsync<ServerInfo>("inspect");
                break;
            case "resume":
                await s.ResumeJobAsync(Text("id"));
                break;
            case "deploy":
                string step = Text("step");
                if (step == "faithful")
                {
                    await s.VerifyWorkspaceKeyAsync();
                    await s.Faithful("install", body.GetProperty("slots").GetInt32());
                }
                else
                {
                    if (step != "input_remove" && !DeploymentCatalog.Steps.Any(t => t.Id == step))
                        throw new ArgumentException("无效的部署项目。");
                    var locale = DeploymentCatalog.FindLocale(Text("region"));
                    if (step == "localization" && locale == null) throw new ArgumentException("请选择地区。");
                    await s.DeployAsync(step, locale, Text("workspace"), ct, Text("workPassword"), Text("hostname"));
                    if (step == "ssh") await s.VerifyWorkspaceKeyAsync();
                }
                break;
            case "verify": await s.VerifyWorkspaceKeyAsync(); break;
            case "start": case "stop": case "restart": case "rollback":
                await s.Faithful(op);
                break;
            case "account": return await s.RequestAsync<AccountInfo>("account_info");
            case "rdp": case "resize":
                var size = new DesktopResolution(body.GetProperty("width").GetInt32(), body.GetProperty("height").GetInt32());
                if (desktop is { IsDisposed: false } && desktop.CanActivateDesktop)
                {
                    desktop.ApplyResolution(size);
                    desktop.WindowState = FormWindowState.Normal;
                    desktop.Activate();
                }
                else if (op == "rdp")
                {
                    var acct = await s.RequestAsync<AccountInfo>("desktop_account");
                    var rdp = await s.PrepareRemoteDesktopAsync(acct.Username, false, ct);
                    desktop = new RdpDesktop(size, new RdpResizePreferences(directory), null, s.BindDesktopImagePaste(acct.Username, rdp.Port));
                    try { desktop.Show(); desktop.Connect("127.0.0.1", rdp.Port, acct.Username, acct.Password, size); }
                    catch { desktop.Dispose(); throw; }
                }
                return true;
            case "terminal":
                await s.VerifyWorkspaceKeyAsync();
                string executable = Path.Combine(Environment.SystemDirectory, "OpenSSH", "ssh.exe");
                var start = new ProcessStartInfo(executable) { UseShellExecute = true };
                string[] options = ["-t","-F","none","-i",s.KeyPath,"-p",s.Port.ToString(),"-o","BatchMode=yes",
                    "-o","ForwardAgent=no","-o","IdentitiesOnly=yes","-o","StrictHostKeyChecking=yes",
                    "-o",SshClientOptions.UserKnownHostsFile(s.KnownHostsPath),s.Server!.Username+"@"+s.Host,".local/bin/safe-code-terminal"];
                foreach (var opt in options) start.ArgumentList.Add(opt);
                terminals.Add(Process.Start(start) ?? throw new InvalidOperationException("无法启动 Windows OpenSSH。"));
                return true;
            case "cloud.install": await s.RequestAsync<ServerInfo>("cloud"); break;
            case "cloud.login": return await s.RequestAsync<JsonElement>("safe_code_api", new { action = "cloudcli_login" });
            case "cloud.open":
                await s.RequestAsync<ServerInfo>("cloud_setup");
                return new { port = await s.ForwardCloudCliAsync() };
            case "cloud.expose": return await s.RequestAsync<JsonElement>("cloud_public", new { host = s.Host });
            case "mount.install": await s.RequestAsync<ServerInfo>("mount_install"); break;
            case "mount.apply": await s.ApplyMountsAsync(body.GetProperty("mappings").Deserialize<List<MountMapping>>(Json)!); break;
            case "unmount": await s.UnmountAsync(); break;
            case "ip.apply":
                await s.ApplyIpPolicyAsync(body.GetProperty("policy").Deserialize<IpPolicySettings>(Json)!, ct);
                break;
            case "socks.probe": return await s.ProbeSocksEgressAsync(Text("proxy"));
            case "socks.enable": case "socks.disable":
                await s.SetSocksEgressAsync(op == "socks.enable" ? Text("proxy") : null);
                break;
            case "host.enable":
                control ??= new WindowsHostControl(directory);
                await control.EnableAsync(s, Text("alias"), ct);
                break;
            case "host.disable": if (control != null) await control.DisableAsync(); break;
            default: throw new ArgumentException("不支持的操作。");
        }
        return await Snapshot(s);
    }
}
