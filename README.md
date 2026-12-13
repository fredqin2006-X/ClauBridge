# ClauBridge

ClauBridge 是面向 Windows 的本地 Anthropic Messages 网关。兼容客户端连接 `http://127.0.0.1:18643`，网关经 SSH 将请求转发到自管服务器上的 Unix Socket，流式响应循原路返回。桌面程序提供托盘控制、API 密钥管理、日请求上限，以及 Ubuntu 后端部署与维护。

```mermaid
flowchart LR
    subgraph PC["Windows 本机"]
        C["Claude Code / Claude Desktop"]
        G["ClauBridge 网关<br/>127.0.0.1:18643"]
        C <-->|"Messages / SSE"| G
    end
    subgraph S["自管服务器"]
        U["私有 Unix Socket"]
        F["忠实代理"]
        N["远端 Claude Code"]
        U <--> F
        F <--> N
    end
    G <-->|"SSH 隧道"| U
    N <-->|"推理"| M["模型服务"]
```

模型请求工具时，客户端收到 `tool_use` 并在本地执行，再经同一链路发送 `tool_result`，远端 CLI 继续生成响应。

## 开始使用

1. 在 GitHub Release 下载 Windows x64 ZIP，完整解压后运行 `ClauBridge.exe`。[下载 v1.0](https://github.com/fredqin2006-X/ClauBridge/releases/tag/v1.0) · [从源码构建](windows-gateway/README.md#开发)
2. 在部署模式连接受信任的 Ubuntu 服务器，核对 SSH 主机指纹，部署代理后端。进入远端工作账户完成 Claude Code 登录，再选择「接入网关」。
3. 在「API 密钥」创建一枚本机密钥。为兼容客户端设置基础地址 `http://127.0.0.1:18643`，并填入这枚密钥。客户端自行附加 `/v1/messages`。

可选的 NAS 后端使用独立的 DeepSeek Anthropic 兼容端点。[NAS 部署说明](gateway/nas/README.md)

## 与 Safe Code 的关系

ClauBridge 基于 Safe Code 的 `feat/faithful-desktop-proxy` 分支，固定使用提交 `cca93d6`。构建复用上游忠实代理、工具回填和 Windows 管理组件。ClauBridge 补充了本机网关、托盘、密钥与使用量管理和部署流程。[Safe Code 上游分支](https://github.com/MiKoChanCCC/safe-code/tree/feat/faithful-desktop-proxy) · [基线提交](https://github.com/MiKoChanCCC/safe-code/commit/cca93d6fa4aebf7eb2317f998fb362cba4965350)

本仓库包含 ClauBridge 源码及两处上游代理文件的补丁，完整上游依赖按构建说明获取。MIT 许可证保留 Safe Code 的版权声明。[上游补丁](upstream-faithful-desktop.patch) · [许可证](LICENSE)
