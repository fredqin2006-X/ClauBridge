# ClauBridge 桌面版

[维护与发版检查](../docs/MAINTENANCE.md) · [持续重连排查](../docs/MAINTENANCE.md#持续重连)

下载或按下文构建 Windows x64 ZIP。完整解压后双击 `ClauBridge\ClauBridge.exe`，请将 `_internal` 文件夹与 EXE 放在一起。[下载最新版](https://github.com/fredqin2006-X/ClauBridge/releases/latest)

## 使用

1. 程序在 `127.0.0.1:18643` 提供本机接口，使用 SSH 连接已接入的 Ubuntu VPS。兼容客户端使用从 ClauBridge 签发的本机密钥。此端口同一时间只能运行一个网关。
2. 点主窗口标题栏的 **×** 或按 `Alt+F4`，窗口隐藏，托盘图标和本机服务继续运行。点托盘图标或再次启动程序可恢复同一窗口。系统托盘不可用时回退到最小化。
3. 右键托盘可以管理密钥、停止或启动网关。**退出网关** 会结束本机进程，VPS 服务继续运行。程序检测到请求在执行时会阻止手动停止或退出。
4. “连接设置”中的登录启动默认关闭。启用后程序随当前 Windows 用户登录在托盘中启动。更换 EXE 位置后重新设置此项。

## 升级到 v1.0.5

本版只修改 Windows 桌面界面，VPS 端不变。等活动请求结束后从托盘退出旧版，完整解压并运行新版本即可，从 v1.0.4 升级无需重新部署忠实代理。服务器登录移到 **连接设置**，未连接时部署模式和维护模式不可进入。从更早版本升级时，仍按下方 v1.0.4 的说明更新 VPS。

## 升级到 v1.0.4

本版同时修改了 Windows 和 VPS 的请求处理。等挂起的工具调用结束后，从托盘退出旧版，完整解压并运行新版本。在 **维护模式 → 忠实代理 → 管理** 重新部署忠实代理，确认服务健康后新开会话。单独替换 EXE 时，旧后端仍可能因 Skill 路径或凭据格式返回 400。曾包含旧版过滤内容的会话也可能因摘要不同返回 409。

## 独立 VPS

1. 在 **连接设置 → 服务器登录** 输入 Ubuntu 服务器的 SSH 地址、端口、用户名和密码，点击 **连接并检查**。服务器连接只在此处配置和断开；未连接时 **部署模式** 和 **维护模式** 无法进入，点击会提示先连接并跳转到此页。支持 root 或有免密 sudo 权限的用户。先与服务器控制台核对 SSH 指纹。勾选「在此电脑记住登录信息」后，成功连接会用当前 Windows 用户的 DPAPI 加密保存这组登录信息；下次可留空使用已保存的密码。取消勾选并成功连接同一服务器可清除记录。管理连接会上传临时部署脚本并检查环境和出口 IP，现有转发目标保持不变。
2. 在 **部署模式** 核对勾选项，点击 **一键部署** 后确认任务。建议用新装的 Ubuntu。默认 5 项为更新系统并创建工作用户、本地化、安装官方原生 Claude Code 和 Git、tmux、配置 SSH 安全通道、部署忠实代理。默认工作用户为 `workspace`，地区为洛杉矶，语言为 `en_US.UTF-8`，代理并发上限为 2，可设为 1 至 8。另可勾选 XFCE 和回环 xrdp 桌面、Chrome、Fcitx5 中文输入法。
3. 每项完成后会检查状态，失败就暂停。重试时会跳过已完成且未自定义的任务。单独部署忠实代理会补齐工作用户、Claude Code 和工作用户 SSH 通道。更新和回滚前请先结束当前工具调用。
4. 通过 **维护模式 → SSH 终端 → 连接终端** 进入普通工作用户，手动运行 `claude` 完成登录。终端使用 Windows OpenSSH 客户端。服务健康检查确认未授权请求返回 HTTP 401。Claude 登录和推理需在远端 CLI 中验证。
5. 确认授权后选择 **维护模式 → 忠实代理 → 接入网关**。通过验证并确认后，本机有效密钥接收的请求将转发到该 VPS。更换 VPS 后请新开会话。

服务通过 systemd 的 `scfd-faithful.service` 以普通工作用户运行，程序放在 `/opt/scfd-faithful/`，通过 `current`、`previous` 切换版本。服务自行生成内部密钥，通过 SSH 访问 `~/.local/state/scfd-vps/api.sock`，不开放公网模型端口。安装后健康检查失败会尝试恢复之前的服务配置。工作用户私钥和主机指纹保存在 `%LOCALAPPDATA%\SafeCodeFaithfulTest\vps`，私钥使用当前 Windows 用户的文件访问权限保护。

## 维护模式

- **远程访问** 提供远程桌面、分辨率、连接凭据、SSH 终端和工作账户管理。**忠实代理 → 管理** 提供启停、重启、并发配置、重新部署和回滚。
- **CloudCLI** 默认通过 SSH 转发到本机浏览器。仅在明确确认“其他设备”后才会监听所有网卡、尝试放行 3001 端口并重启。公网 HTTP 未加密，请先设置网页账户并限制访问来源。
- **目录挂载** 允许远端工作用户读写所选本机目录。**出入口 IP** 可设置网络策略及 SOCKS5 出口，切换前请保留 VPS 控制台访问权限。**本机远程控制** 经授权后允许 VPS 工作用户以当前 Windows 账户执行命令，首次启用需要 UAC。仅向可信服务器授权。断开管理会话会关闭受管桌面、挂载和本机控制。
- **Claude Desktop → API Key 接入** 只在显式操作后写入当前用户的 `Claude-3p/configLibrary`，不修改系统策略。第三方配置文件含所选网关密钥明文，原配置索引用 DPAPI 加密备份。请先退出客户端再接入或恢复。若配置已被外部修改，恢复会暂停以避免覆盖。

## 数据和限额

- 总览每 30 秒检查转发目标的负载、内存、磁盘与服务健康状态。SSH 用时包含远端读取状态所需时间。
- “API 密钥”可以签发、复制、改名、调整日上限、停用、恢复和撤销密钥。已复制的密钥在 30 秒后仍为当前剪贴板文本时会清除。撤销后不能恢复。各密钥共享同一后端，适用于同一用户的本机应用。
- 日上限按本机零点重置，设为 0 表示不限。每次鉴权通过并获准进入 `/v1/messages` 的请求占用一次，包括后续失败和重试。查询模型和估算 Token 不占次数。超限返回 429。
- `%LOCALAPPDATA%\SafeCodeFaithfulTest\desktop.sqlite3` 中的连接配置和密钥由当前 Windows 用户的 DPAPI 加密。
- 请求记录只保存统计字段，展示最近 50 条消息请求，定期清理超过 30 天的数据。
- “用量与限额”读取 VPS 工作用户已有的 `~/.local/state/safe-code-desktop-api/subscription-snapshot.json`，也可选择已有的本地 Safe Code 快照。有效的本地文件优先。单独部署忠实代理后，需要另备有效的订阅快照才能展示额度。

额度快照采用 Safe Code 的 `state`、`sampled_at` 和 `windows` 格式。`five_hour`、`seven_day` 下的 `used` 是已用百分比。`sampled_at`、`resets_at` 使用 Unix 秒。样本超过 10 分钟、已过重置时间或上游标记 `stale` 时显示过期。缺少数据时不显示估算百分比。

## 开发

在仓库根目录准备上游。

```powershell
git clone https://github.com/MiKoChanCCC/safe-code.git safe-code-faithful-proxy-sourcecode
git -C safe-code-faithful-proxy-sourcecode switch --detach cca93d6fa4aebf7eb2317f998fb362cba4965350
$patch = (Resolve-Path .\upstream-faithful-desktop.patch).Path
git -C safe-code-faithful-proxy-sourcecode apply $patch
```

构建使用 Python 3.12、uv、npm 和 .NET 10 SDK。可以通过 `DOTNET` 指定 `dotnet.exe`。将 `OpenSSH-Win64.zip` 放入 `windows-gateway\build`，或通过 `SCFD_OPENSSH` 指定文件路径。脚本核对 ZIP 的 SHA-256，打包并执行自检，输出 `release\ClauBridge-windows-x64.zip`。可以通过 `SCFD_DIST` 指定输出目录。[Win32-OpenSSH 10.4.0.0p1-Preview](https://github.com/PowerShell/Win32-OpenSSH/releases/tag/10.4.0.0p1-Preview)

```powershell
Set-Location windows-gateway
uv venv --python 3.12 .venv
uv pip install -r requirements.txt
npm install --ignore-scripts --no-save --no-package-lock --no-audit --no-fund lucide-static@0.468.0
```

执行[发布前的离线检查](../docs/MAINTENANCE.md#发布检查)后，在同一目录构建并测试。以下命令使用默认输出目录。若指定了 `SCFD_DIST`，请将 `$dist` 指向实际输出目录。

```powershell
$dist = '..\release'
.\.venv\Scripts\python.exe -B -X utf8 build.py
if ($LASTEXITCODE) { throw 'Build failed' }
$check = Join-Path $dist ("verify-" + [guid]::NewGuid())
Expand-Archive -LiteralPath (Join-Path $dist 'ClauBridge-windows-x64.zip') -DestinationPath $check
$previousOps = $env:SCFD_TEST_OPS
try {
    $env:SCFD_TEST_OPS = (Resolve-Path "$check\ClauBridge\_internal\ops\ClauBridgeManager.exe" -ErrorAction Stop).Path
    .\.venv\Scripts\python.exe -B -X utf8 -m unittest -v test_desktop test_management
    if ($LASTEXITCODE) { throw 'Desktop or management regression' }
} finally {
    $env:SCFD_TEST_OPS = $previousOps
}
```

测试完成后可以清理本次 `$check` 解压目录。`build.py` 的管理程序在打包临时目录生成，构建结束后只随 ZIP 保留。设置 `SCFD_TEST_OPS` 可确保测试使用本次构建的管理程序。

`app.py` 负责原生窗口、系统托盘和单实例唤回。`engine.py` 复用 `../gateway` 的传输和请求处理，按密钥鉴权并统计流式用量。`store.py` 管理本地配置、密钥和记录。`management.py` 通过私有进程管道调用 `manager` 下的独立管理组件。构建复用同级 `safe-code-faithful-proxy-sourcecode`，由 `build_remote.py` 裁剪远程脚本，不修改上游源码。部署与维护测试使用临时目录和模拟服务，EXE 自检不连接真实服务器。
