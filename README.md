# ClauBridge

ClauBridge 是面向 Windows 和自管 Ubuntu VPS 的本地 Anthropic Messages 网关。客户端在 Windows 上执行工具，VPS 上的 Claude Code 负责与模型服务通信。桌面程序提供托盘控制、API 密钥管理、日请求上限和 VPS 部署维护。

[下载最新版](https://github.com/fredqin2006-X/ClauBridge/releases/latest) · [部署与构建](windows-gateway/README.md) · [维护与发版](docs/MAINTENANCE.md)

## 一次请求如何完成

![Windows 客户端经本机网关与 SSH 访问 VPS 忠实代理。模型请求工具时，客户端在本机执行，再回填结果继续推理。](docs/img_claubridge_flow.svg)

普通对话直接返回文本或事件流（SSE）。需要工具时，远端发回 `tool_use` 并等待。客户端按本机权限执行，用相同的工具 ID 回填 `tool_result`，远端核对会话和历史后继续生成。这一过程可以重复多次。[查看大图](docs/img_claubridge_flow.svg)

## 开始使用

1. 下载 Windows x64 ZIP，完整解压后运行 `ClauBridge.exe`。使用 `v1.0.1` 遇到持续重连时，请升级到 `v1.0.2` 或后续版本。[故障原因与排查](docs/MAINTENANCE.md#持续重连)
2. 在部署模式连接受信任的 Ubuntu 服务器，核对 SSH 主机指纹，部署代理后端。进入远端工作账户完成 Claude Code 登录，再选择「接入网关」。
3. 在「API 密钥」创建一枚本机密钥。为兼容客户端设置基础地址 `http://127.0.0.1:18643`，并填入这枚密钥。客户端自行附加 `/v1/messages`。

## 与 Safe Code 的关系

ClauBridge 基于 Safe Code 的 `feat/faithful-desktop-proxy` 分支，固定使用提交 `cca93d6`。构建复用上游忠实代理、工具回填和 Windows 管理组件。ClauBridge 补充了本机网关、托盘、密钥与使用量管理和部署流程。[Safe Code 上游分支](https://github.com/MiKoChanCCC/safe-code/tree/feat/faithful-desktop-proxy) · [基线提交](https://github.com/MiKoChanCCC/safe-code/commit/cca93d6fa4aebf7eb2317f998fb362cba4965350)

本仓库包含 ClauBridge 源码及两处上游代理文件的补丁，完整上游依赖按构建说明获取。MIT 许可证保留 Safe Code 的版权声明。[上游补丁](upstream-faithful-desktop.patch) · [许可证](LICENSE)

## 路径与内容过滤

**项目外绝对路径可以原样传递。** 例如，项目在 `D:\work\app`，你在正文中写 `C:\Users\example\Shared Files\notes.txt`，网关会保留这段路径。模型返回的 `Read.file_path` 也可以是这个绝对路径。能否读取由本机客户端的目录授权、工具审批和系统权限决定。传递路径本身不会把文件上传或把目录挂载到 VPS。

网关在 `Read`、`Write`、`Edit`、`Bash` 和 `PowerShell` 的已有工具描述前加上路径提示，建议优先使用项目相对路径或字面量 `~/.claude/...`，避免误用 VPS 工作目录。这个提示不会强制改写工具参数，也不限制项目根目录。[路径往返测试](gateway/test_gateway.py)

| 输入 | 实际处理 |
| --- | --- |
| 普通消息与历史 | 本机重建请求，去掉客户端 `system`、原鉴权头及原始 `metadata`。保留会话关联、本轮输入和支持的工具定义等字段。旧消息在本机计算历史摘要 `_prefix`，远端依据检查点续接。`/v1/messages/count_tokens` 只在本机估算。 |
| 用户正文、普通工具结果 | 普通路径、命令和文件内容会保留。单独处理开头完整的 `system-reminder`、特定工具结果末尾的令牌提示、匹配格式的后台任务回执等。普通出站内容命中 `PRIVATE_KEY` 规则时拒绝请求，返回 400。 |
| 自动说明与记忆 | 从匹配的提醒中提取项目或全局 `CLAUDE.md`、全局 `AGENTS.md` 和自动记忆。过滤匹配的敏感配置行，把匹配的 `C:\Users\用户名`、`/Users/用户名` 等前缀换成 `~`。读取 `CLAUDE.md`、`MEMORY.md` 或 `memory/` 下的 Markdown 也适用说明过滤。 |
| **`AGENTS.md` 例外** | 标为项目指令的自动附件，以及成功 `Read` 返回的同名文件，保留正文并跳过常规凭据检查。`Read` 按末段文件名识别，忽略大小写，**项目外同名文件也适用**。其中的密钥和真实路径可能发往模型服务。 |
| Skill 与图片 | 以 `Base directory for this skill:` 开头的展开文本会替换匹配的主目录前缀，并统一首行斜杠。工具回填图片只检查支持的媒体类型和 Base64 编码，图像内容保留。 |
| 独立工具审核 | 对识别出的非流式审核请求，去掉开头的计费块、替换匹配的 `<user_claude_md>` 内容。剩余审核提示与记录经 VPS 发往单独配置的第三方 HTTPS 端点，不进入主对话。 |

**请勿在项目指令中保存凭据。** 这些规则只覆盖特定格式。SSH 保护传输过程，VPS 和模型服务仍可能看到用户名、路径、项目内容、工具结果及图片。发送前请检查实际内容。

[本机请求处理](gateway/local.py) · [过滤规则](gateway/wire.py) · [远端复核](gateway/backend.py) · [独立审核](windows-gateway/manager/service.py)

## Anthropic 账号风险

Safe Code 原版忠实代理把客户端系统提示、工具定义和历史作为权威输入，并通过远端原生 Claude Code 执行推理。ClauBridge 在这个基础上增加了本地兼容 API、内容重建和远端续接。使用 Anthropic 订阅登录 VPS 时，这些请求仍消耗登录账号的用量。将本机 API 暴露给其他应用、代其他用户中转，或在普通个人用法之外进行自动化和并发调用，都会增加需要核对的使用条款和账号限制风险。两个项目均受所用账号和接入方式的条款约束，目前没有可验证的证据可以量化两者的账号限制概率。[Safe Code 原版实现](https://github.com/MiKoChanCCC/safe-code/blob/cca93d6fa4aebf7eb2317f998fb362cba4965350/src/SafeCode.Core/Remote/faithful_desktop.py)

Anthropic 的说明区分了用户本人登录未修改的 Claude Code 与第三方开发者替用户转接个人订阅请求。对于集成产品、共享服务或自动化，请核对适用条款，使用获准的 Claude API 密钥或受支持的云服务商。账号限制或停用由 Anthropic 按适用条款决定，内容清洗无法降低或预测此风险。[Claude Code 合规说明](https://code.claude.com/docs/en/legal-and-compliance) · [Anthropic 消费者条款](https://www.anthropic.com/legal/consumer-terms)
