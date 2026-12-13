using System.Reflection;
using System.Text;
using System.Text.Json;

namespace SafeCode.Core;

public sealed partial class SshSession
{
    private static string Source(string name)
    {
        using var input = Assembly.GetExecutingAssembly().GetManifestResourceStream(name)
            ?? throw new IOException("缺少部署组件 " + name);
        using var reader = new StreamReader(input, Encoding.UTF8);
        return reader.ReadToEnd();
    }

    private static Dictionary<string,string> Files() => new() {
        ["service.py"] = Source("Gateway.service.py"),
        ["backend.py"] = Source("Gateway.backend.py"),
        ["wire.py"] = Source("Gateway.wire.py"),
        ["desktop_gateway.py"] = Source("SafeCode.Core.Remote.desktop_gateway.py"),
        ["desktop_tool_bridge.py"] = Source("SafeCode.Core.Remote.desktop_tool_bridge.py"),
        ["faithful_desktop.py"] = Source("SafeCode.Core.Remote.faithful_desktop.py")
    };

    public static object CheckResources()
    {
        foreach (var module in new[] { "agent", "desktop_gateway" })
            if (Source("SafeCode.Core.Remote." + module + ".py").Contains("codex", StringComparison.OrdinalIgnoreCase))
                throw new InvalidDataException("部署脚本包含未启用的适配器。");
        foreach (var module in new[] {"network", "socks_egress", "site_deploy", "mirror_tls", "desktop_clipboard"})
            Source("SafeCode.Core.Remote." + module + ".py");
        Source("SafeCode.Core.PublicApi.claude_usage.py");
        Source("Gateway.provision.py");
        return new { steps = DeploymentCatalog.Steps.Select(s => s.Id).Append("faithful"), files = Files().Keys };
    }

    public async Task<JsonElement> Faithful(string action, int slots = 2)
    {
        if (slots is < 1 or > 8) throw new ArgumentException("并发数须为 1 到 8。");
        if (action == "install" && (!Server!.Statuses.GetValueOrDefault("claude") || !Server.Statuses.GetValueOrDefault("ssh")))
            throw new InvalidOperationException("请先完成 Claude Code 和 SSH 安全通道配置。");
        await operations.WaitAsync();
        try
        {
            if (client?.IsConnected != true) throw new InvalidOperationException("SSH 连接已断开。");
            var request = JsonSerializer.SerializeToUtf8Bytes(new {
                action, slots, files = action == "install" ? Files() : null
            });
            using var command = client.CreateCommand(prefix + "python3 -IB -c " + Quote(Source("Gateway.provision.py")));
            command.CommandTimeout = TimeSpan.FromMinutes(3);
            var execution = command.ExecuteAsync();
            using (var input = command.CreateInputStream()) await input.WriteAsync(request);
            await execution;
            if (command.ExitStatus != 0) throw new InvalidOperationException("忠实代理管理脚本未完成，请检查 Python 3 与 systemd。");
            var result = JsonSerializer.Deserialize<JsonElement>(command.Result);
            if (result.TryGetProperty("error", out var problem)) throw new InvalidOperationException(problem.GetString());
            return result;
        }
        finally { operations.Release(); }
    }
}
