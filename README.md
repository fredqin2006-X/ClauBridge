# ClauBridge

> [!WARNING]
> **Claude 订阅额度消耗过快，原因尚未查明。**
> 使用忠实代理时，少量对话就可能消耗大量 5 小时额度。`v1.1.2` 尚未解决这个问题。运行长任务前，建议先用短任务试跑，并在「用量统计」中查看订阅额度变化。

ClauBridge 是面向 Windows 和自管 Ubuntu VPS 的本地 Anthropic Messages 网关。客户端在 Windows 上执行工具，VPS 上的 Claude Code 负责与模型服务通信。桌面程序提供托盘控制、API 密钥管理、日请求上限和 VPS 部署维护。

[下载最新版](https://github.com/fredqin2006-X/ClauBridge/releases/latest) · [部署与构建](windows-gateway/README.md) · [维护与发版](docs/MAINTENANCE.md)

## 一次请求如何完成

![Windows 客户端经本机网关与 SSH 访问 VPS 忠实代理。模型请求工具时，客户端在本机执行，再回填结果继续推理。](docs/img_claubridge_flow.svg)

普通对话直接返回文本或事件流（SSE）。需要工具时，远端发回 `tool_use` 并等待。客户端按本机权限执行，用相同的工具 ID 回填 `tool_result`，远端核对会话和历史后继续生成。这一过程可以重复多次。[查看大图](docs/img_claubridge_flow.svg)

## 开始使用

1. 下载 Windows x64 ZIP，完整解压后运行 `ClauBridge.exe`。使用 `v1.0.1` 遇到持续重连时，请升级到 `v1.0.2` 或后续版本。[故障原因与排查](docs/MAINTENANCE.md#持续重连)
2. 在「连接设置」连接受信任的 Ubuntu 服务器，核对 SSH 主机指纹，在「部署模式」部署代理后端。进入远端工作账户完成 Claude Code 登录，再选择「接入网关」。
3. 在「API 密钥」创建一枚本机密钥。为兼容客户端设置基础地址 `http://127.0.0.1:18643`，并填入这枚密钥。客户端自行附加 `/v1/messages`。

`v1.1.2` 新增可选的思考强度上限，以及缓存读写和思考用量明细。「用量统计」可查看转发目标上 Claude 订阅的 5 小时和 7 天额度。压缩后续聊的修复需要同时更新 Windows 客户端和 VPS 后端。[升级说明](windows-gateway/README.md#升级到-v112)

## 与 Safe Code 的关系

ClauBridge 基于 Safe Code 的 `feat/faithful-desktop-proxy` 分支，固定使用提交 `cca93d6`。构建复用上游忠实代理、工具回填和 Windows 管理组件。ClauBridge 补充了本机网关、托盘、密钥与使用量管理和部署流程。[Safe Code 上游分支](https://github.com/MiKoChanCCC/safe-code/tree/feat/faithful-desktop-proxy) · [基线提交](https://github.com/MiKoChanCCC/safe-code/commit/cca93d6fa4aebf7eb2317f998fb362cba4965350)

本仓库包含 ClauBridge 源码及两处上游代理文件的补丁，完整上游依赖按构建说明获取。MIT 许可证保留 Safe Code 的版权声明。[上游补丁](upstream-faithful-desktop.patch) · [许可证](LICENSE)

## 路径与内容过滤

**v1.0.4 保留 Skill 原始路径，普通消息不再根据密钥格式拒绝请求。** 普通正文、工具定义、说明附件、记忆和文件回填中的配置行、凭据与主目录路径均可传到远端。`Read` 对所有文件名采用同一套处理。升级时请同时[更新 VPS 忠实代理](windows-gateway/README.md#升级到-v104)。

**项目外绝对路径可以原样传递。** 例如，项目在 `D:\work\app`，你在正文中写 `C:\Users\example\Shared Files\notes.txt`，网关会保留这段路径。模型返回的 `Read.file_path` 也可以是这个绝对路径。能否读取由本机客户端的目录授权、工具审批和系统权限决定。传递路径本身不会把文件上传或把目录挂载到 VPS。

网关在 `Read`、`Write`、`Edit`、`Bash` 和 `PowerShell` 的已有工具描述前加上路径提示，建议优先使用项目相对路径或字面量 `~/.claude/...`，避免误用 VPS 工作目录。这个提示不会强制改写工具参数，也不限制项目根目录。[路径往返测试](gateway/test_gateway.py)

| 输入 | 实际处理 |
| --- | --- |
| 普通消息与历史 | 本机重建请求，去掉客户端 `system`、原鉴权头及原始 `metadata`。保留会话关联、本轮输入和支持的工具定义等字段。旧消息在本机计算历史摘要 `_prefix`，远端依据检查点续接。`/v1/messages/count_tokens` 只在本机估算。 |
| 系统提醒与附件 | 解析文本开头和另起一行的末尾 `system-reminder`，支持嵌套与连续提醒。提取识别出的 `CLAUDE.md`、`AGENTS.md` 和自动记忆正文，工具目录仅提取名称，匹配到后台任务的通知只取指定字段。正文里的行内标签和带代码围栏的示例可以保留。开头的提醒未闭合时返回 400。 |
| 工具结果 | 去掉工具结果末尾匹配的剩余令牌提示。匹配特定格式的后台任务回执保留任务 ID，省略临时输出路径。工具引用后重复的 `Tool loaded.` 提示会被忽略。 |
| 执行中插话 | 同一轮工具结果之前、之间和之后的补充文字按原顺序随完整批次送达，包括独立的“继续”。保留失败标记和审批状态，取消审批可以只回填失败结果和停止标记。远端核对挂起工具 ID、会话和历史。[插话兼容性](docs/MAINTENANCE.md#工具执行期间插话) |
| Skill | 展开文本的首行和正文均保留原始路径，包括用户名、空格和正反斜杠。通过目录标题或启动回执和 Markdown 结构识别展开正文。 |
| 图片与 PDF | 用户消息支持 Base64 图片和 PDF。工具可以回填图片，原生 MCP 桥接不支持工具回填 PDF，此时返回 400。`Read` 的缩放说明可以逐张附带或集中在批次末尾。能归属的说明并入对应图片结果，归属不明的标为整批说明。[读图失败后的续接](docs/MAINTENANCE.md#读图后返回-400) |
| 传输与参数 | 本机支持 HTTP/1.1 分块传输和 gzip，压缩前后请求体各限 64 MiB。原生 CLI 的 `tool_choice` 支持 `auto` 和 `none`。强制工具、禁用并行调用、自定义采样和普通请求的停止序列会返回 400。 |
| 压缩与重连 | Windows 使用 DPAPI 保存最多 256 份续接校验记录，只含长度和哈希值。自动压缩、手动压缩和历史裁剪仍需通过 VPS 检查点校验。等待审批期间 SSH 断开可重连，已发送的请求不会自动重放。[兼容范围与限制](docs/COMPATIBILITY.md) |
| 独立工具审核 | 对识别出的非流式审核请求，去掉开头的计费块、替换匹配的 `<user_claude_md>` 内容。剩余审核文本仍含计费标记或匹配的凭据时返回 400。通过检查的审核提示与记录经 VPS 发往单独配置的第三方 HTTPS 端点。审核回复只取完整的非空文本，忽略思考块。此处理不影响主对话的回复。 |

**普通请求不会自动脱敏。** SSH 保护传输过程，VPS 和模型服务仍可能看到用户名、密钥、路径、项目内容、工具结果及图片。发送前请检查实际内容。

[本机请求处理](gateway/local.py) · [过滤规则](gateway/wire.py) · [远端复核](gateway/backend.py) · [独立审核](windows-gateway/manager/service.py)

## Anthropic 账号风险

### 个人自用

这里的自用指你在自己的 VPS 上用个人订阅登录 Claude Code，仅由本人通过本机客户端交互使用。你可以给自己的编辑器和桌面客户端分别签发本机密钥。它们共用同一个 VPS 后端，模型用量都计入远端登录的账号。

Anthropic 允许用户用自己的订阅登录未经修改的 Claude Code。ClauBridge 在[上游代理](https://github.com/MiKoChanCCC/safe-code/blob/cca93d6fa4aebf7eb2317f998fb362cba4965350/src/SafeCode.Core/Remote/faithful_desktop.py)的基础上增加了本机兼容 API，供其他客户端发起请求。**官方文档没有明确说明这种个人转发方式是否获准。** 即使仅限本人使用，也无法保证账号不会受限。

### 多人共享、产品集成与自动化

| 场景 | 风险与要求 |
| --- | --- |
| 多人共享 | 如果朋友或同事通过网关使用你的个人订阅，即使每人持有不同的本机密钥，仍在共用同一账号。消费者条款禁止将个人账号提供给他人使用，免费共享也受此限制。 |
| 产品或服务集成 | 第三方开发者不得用个人订阅凭据代用户转发请求。为应用接入 Claude 能力时，应使用 Claude Console 签发的 API 密钥或受支持的云服务商。若在产品中托管原版 Claude Code，还需遵守托管条件，由每位用户自行认证。 |
| 无人值守自动化 | 即使只为自己运行定时脚本、机器人或批处理，消费者条款也要求使用 Anthropic API 密钥或取得明确许可。ClauBridge 签发的本机密钥只用于网关鉴权。 |

Anthropic 可依据适用条款限制或停用账号。没有可靠数据可用于比较 ClauBridge 与 Safe Code 的账号受限概率，也没有证据表明内容清洗能降低这种风险。

[Claude Code 合规说明](https://code.claude.com/docs/en/legal-and-compliance) · [Anthropic 消费者条款第 2、3、12 节](https://www.anthropic.com/legal/consumer-terms)
