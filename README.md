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

## 私有清洗范围

Windows 回环网关在 SSH 转发前重建请求，远端网关再校验转发后的数据。清洗范围由本仓库代码定义。[请求处理](gateway/local.py) · [清洗规则](gateway/wire.py) · [远端校验](gateway/backend.py)

| 输入 | 处理方式 |
| --- | --- |
| 客户端元数据 | 普通消息请求移除客户端系统提示、设备与用户元数据、原鉴权头和大部分请求头。会话标识用于关联当前会话。历史消息在本地计算摘要，远端 CLI 使用自己的会话状态续接。 |
| 自动附加的工作区说明 | 清洗已识别的说明和记忆片段，移除匹配常见凭据的行，并将匹配到的用户主目录改写为 `~`。识别为项目 `AGENTS.md` 的自动附件或成功 `Read` 结果会保留原文，且跳过常规凭据匹配，即使其中含有密钥也可能进入远端 CLI。 |
| 用户文本和本地工具结果 | 清理已识别的提醒、令牌提示及后台任务临时输出路径，匹配常见密钥特征的普通请求会被拒绝。用户正文、工具定义和参数、普通文件内容、工具结果与回填图片仍可能进入远端 CLI 并发送给模型服务。图片只校验格式和编码，图片中的文字与图像内容会保留。 |
| 独立工具审核 | VPS 模式识别到独立审核请求时会清理客户端计费字段和已识别的本地项目说明。剩余审核提示和记录会发往 VPS 配置的第三方 HTTPS 模型端点。 |

请将清洗视为有限的内容过滤。上传或提交内容前，仍需检查项目指令、工具返回、图片以及规则未覆盖的凭据格式。SSH 保护传输过程，远端 CLI 和为其提供推理的模型服务仍会接触实际送入模型的内容。

## Anthropic 账号风险

Safe Code 原版忠实代理把客户端系统提示、工具定义和历史作为权威输入，并通过远端原生 Claude Code 执行推理。ClauBridge 在这个基础上增加了本地兼容 API、内容重建和远端续接。使用 Anthropic 订阅登录 VPS 时，这些请求仍消耗登录账号的用量。将本机 API 暴露给其他应用、代其他用户中转，或在普通个人用法之外进行自动化和并发调用，都会增加需要核对的使用条款和账号限制风险。两个项目均受所用账号和接入方式的条款约束，目前没有可验证的证据可以量化两者的账号限制概率。[Safe Code 原版实现](https://github.com/MiKoChanCCC/safe-code/blob/cca93d6fa4aebf7eb2317f998fb362cba4965350/src/SafeCode.Core/Remote/faithful_desktop.py)

Anthropic 的说明区分了用户本人登录未修改的 Claude Code 与第三方开发者替用户转接个人订阅请求。对于集成产品、共享服务或自动化，请核对适用条款，使用获准的 Claude API 密钥或受支持的云服务商。账号限制或停用由 Anthropic 按适用条款决定，内容清洗无法降低或预测此风险。[Claude Code 合规说明](https://code.claude.com/docs/en/legal-and-compliance) · [Anthropic 消费者条款](https://www.anthropic.com/legal/consumer-terms)
