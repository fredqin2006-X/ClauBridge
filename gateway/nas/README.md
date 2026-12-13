# NAS 开发环境

NAS 后端使用 Docker Compose。`worker` 运行原生 Claude Code，并通过 Unix Socket 请求 `provider`。`provider` 通过 HTTPS 向 DeepSeek 的 Anthropic 兼容接口发起请求。Windows 网关通过 SSH 访问 NAS 上的 Unix Socket。

## 准备

在构建说明中获取固定版本的上游源码并应用补丁。[Windows 开发说明](../../windows-gateway/README.md#开发)

NAS 需要 Docker Compose、Python 3、支持 Unix Socket 的 `nc`，以及能通过 `sudo` 操作 Docker 的 SSH 用户。请核对并保存服务器的 SSH 主机指纹到当前用户的 `known_hosts`。

在 NAS 上初始化项目目录。默认目录为 `/opt/claubridge-nas`，应由 UID 1000 所有且权限为 `700`。创建 `app`、`bin`、`ingress`、`private`、`provider`、`state` 子目录，并将适配 NAS CPU 架构的官方 Claude Code 原生可执行文件置于 `bin/claude`。预拉取 `compose.yaml` 指定的容器镜像。

在 Windows 从仓库根目录运行以下命令。`nas.py` 会按需交互读取 SSH 密码和 DeepSeek API 密钥。

```powershell
$env:SCFD_NAS_HOST = 'nas.example.invalid'
$env:SCFD_NAS_USER = 'your-nas-user'
$python = '.\windows-gateway\.venv\Scripts\python.exe'
& $python -B -X utf8 gateway/nas/nas.py deploy
& $python -B -X utf8 gateway/nas/nas.py status
```

`SCFD_NAS_PORT` 可覆盖 CLI 的 SSH 端口。若使用不同的远端目录，通过 `SCFD_NAS_DIR` 为 CLI 和桌面程序设置相同路径。自动化可在进程环境中注入 `SCFD_NAS_PASSWORD` 和 `DEEPSEEK_API_KEY`。部署会重建容器，请在测试环境空闲时运行。

## 客户端验证

在桌面程序中配置 NAS 后，使用本机 API 密钥连接 `http://127.0.0.1:18643`。NAS 测试后端接受 `claude-sonnet-4-6` 模型别名，并把实际推理发送给 DeepSeek。

`gateway/test_gateway.py` 使用模拟 CLI 做离线回归。`gateway/nas/smoke.py` 和 `gateway/nas/client_check.py` 需要已部署的 NAS，会消耗实际 DeepSeek 用量。`smoke.py --restart` 会重启测试 worker，`--capacity` 会占用测试并发名额。
