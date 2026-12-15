# ClauBridge 维护与发版

适用于 Windows 桌面网关和自管 Ubuntu VPS，当前源码版本为 `v1.1.2`。公开仓库只发布 VPS 版。NAS 私有部署版已停止维护，不再向其移植改动。

## v1.1.2 压缩与思考上限

纯文字压缩续聊且项目指令匹配时，本机发送已完成摘要的 SHA-256。VPS 只从自身检查点读取摘要，校验后以新原生会话继续，避免仍然 `--resume` 全量旧历史。检查点在获得并发名额后消费。客户端可见内容继续用于历史校验，后端注入的摘要不重复计入。Windows SDK 的末尾 system 消息不会阻止识别压缩后的首轮。

这项修复需成对更新 Windows 和 VPS，等活动请求及挂起工具结束再部署。自动压缩保留助手或工具后缀、指令缺失、旧检查点没有新标记时仍沿用原生历史。诊断时同时核对 `--resume`、上游实际输入与摘要正确性，单看客户端上下文条不能证明 VPS 已缩小。

“连接设置”的思考强度上限默认跟随客户端，可选 low、medium、high。设置按本机用户持久化，对所有本机密钥生效。只降低高于上限的明确 effort，不改工具回填、独立审核或模型。只用此设置无需更新 VPS。配套 CloudCLI 1.37.7 的对照实测为 medium，1.37.13 为 high，不能仅凭客户端请求推断实际档位。简单任务的上限对照未显示明显节省。

## v1.1.1 会话修复

Windows 在请求投影前处理 SDK 命名请求。检查命名、主请求和工具回填的先后顺序时，应同时核对远端 CLI 启动数和历史校验值。工具失败也要按原 ID 传递 `is_error`。SDK 删除冗余的 Bash 当前目录前缀时，Windows 只根据同一会话完整响应产生的校验值续接。VPS 仍校验整个工具批次，进程释放并发名额时允许紧随的调用等待最多 400 毫秒。

工具说明中的绝对路径要求可能导致模型把 VPS 目录拼到 Windows 项目文件名上。`wire.client_paths` 只调整说明，诊断时仍要区分请求的路径、实际审批和工具结果。不要自动批准或重放失败的命令。

对照用量时按上游请求去重，分开记录普通输入、缓存写入、缓存读取和输出。思考量包含在输出中。桌面统计表的缓存和输出单元格提供明细，旧缓存记录只有合计。第三方接口的 token 统计无法换算订阅百分比。密钥日上限仍按已经准入的消息请求次数计算。

[请求时序](img_claubridge_flow.svg) · [路径与内容过滤](../README.md#路径与内容过滤) · [部署和构建](../windows-gateway/README.md) · [发布检查](#发布检查)

## 工具执行期间插话

`v1.0.7` 处理了显式停止、取消审批和并行读图，但把成功工具结果后面的普通文字一概拒绝。Claude Code 2.1.346 会把工作期间的插话放在同一条 `user` 消息里，紧随 `tool_result`。旧版在 SSH 转发前返回 `400 Unmatched text beside tool results`。自动续聊会保留出错的输入并附加“继续”，因此也会失败。

`v1.0.8` 的 [attach_mid_turn_text](../gateway/wire.py) 在合并图片说明后、处理停止标志前核对整批 ID。只把尾随的客户端文字作为独立文本块带回一次，保留原工具内容、错误标记和工具 ID。插话没有审批效力。无需匹配特定英文插话模板，计数、当前请求和回放使用同一套规则。上游 CLI 等待 MCP 回填时已关闭标准输入，补充文字通过本轮 MCP 返回，模型收到的内容带有来源说明。现有 VPS 可以直接接收，修复这项 400 只需换 Windows 包。

`v1.0.9` 支持完整批次内前置、穿插和尾随的文字，保留用户单独发的“继续”。取消工具可以没有后续消息，仍需匹配失败结果与工具 ID。新版本还更新了远端附件校验、工具批次状态检查和独立审核回复处理。等活动请求和挂起工具结束后再[升级后端](../windows-gateway/README.md#升级到-v109)。

诊断时先看 `api-request-blob` 的块类型、顺序、是否报错和 ID 对应关系。缺少结果、重复 ID、与工具结果混排的顶层附件和未闭合的开头提醒仍会被拒绝。VPS 上的会话、历史或挂起工具不匹配仍返回 409。不要为验证重放真实用户工具，使用合成输入。

## 读图后返回 400

Claude Code 2.1.346 在 `Read` 返回缩放图片后，会在 `tool_result` 旁边附上 `[Image: original ...]` 坐标换算说明。`v1.0.6` 只处理紧邻图片的一条说明。并行读图时，客户端可以先发全部工具结果，再发多条说明。余下的说明会被当作用户正文，导致本机返回 400，尚未进入 SSH。

`v1.0.7` 在 [wire.py](../gateway/wire.py) 中先校验工具结果，再按批次归并说明。当前轮、计数与历史回放采用一致的规则。排查时核对客户端请求里的块顺序，界面上显示的文件顺序可能不同。回归用例为 `test_parallel_read_notes_after_all_results` 和 `test_mixed_sizes_and_ambiguous_notes`。相关识别规则、压缩校验、断线恢复和剩余限制见[兼容性清单](COMPATIBILITY.md)。

先只换 Windows 客户端，保持原 VPS、工作用户和会话，在原对话单独发送“继续”。不要在等待工具回填时重启或重新部署后端。挂起工具通常保留 30 分钟；超时、换后端或丢失挂起状态会导致 409。不要关闭历史摘要或工具 ID 校验来强行续接。

另一个独立的 400 “消息请求格式无效”可能来自 MCP 对端在 `write` 和 `flush` 之间退出。上游补丁让关闭与发送共用连接锁。等挂起任务结束再更新 VPS，才能应用此项修复。回归用例：`test_read_image_coordinates_and_retry`、`test_read_image_coordinates_stream`、`test_image_tool_result_round_trip`。

## 持续重连

2026-12-14，`v1.0.1` 的 `2314e56` 在移除 NAS 分支时，同时删掉了 `Connection.inspect()` 内嵌统计脚本的 `os` 导入。脚本仍调用 `os.cpu_count()` 和 `os.getloadavg()`。SSH 已建立，远端 `python3 -c` 却抛出 `NameError`，`Connection.run()` 将非零退出码转成 `RuntimeError`。异常穿过 `listen()`，本机监听随之关闭，`Engine.run()` 等待 10 秒后重试。

`v1.0.2` 的 `3865f49` 恢复了脚本内的导入，并在 [test_desktop.py](../windows-gateway/test_desktop.py) 加入 `test_vps_inspection_executes_remote_statistics_script`。它用模拟的 `/proc` 数据和独立命名空间执行真实脚本。桌面进程的导入不会传给远端解释器。只编译外层文件、模拟整个 `inspect()` 或运行 EXE 自检都无法覆盖此故障。

| 观察到的状态 | 优先检查 |
| --- | --- |
| `重连中`，详情为远程服务检查失败 | 先确认正在运行的 EXE 版本。`v1.0.1` 退出托盘后换成完整的 `v1.0.2` 或后续安装包。其他版本检查 `Connection.run()` 的失败阶段、远端 Python、状态目录和统计脚本。仅记录脱敏错误类型。 |
| `重连中`，提示握手失败或端口占用 | 分别核对 VPS 主机指纹与 `known_hosts`、本机 `18643` 监听进程。先确认旧实例是否仍在托盘运行。 |
| `验证失败` | SSH 身份验证失败时线程退出。检查工作用户、私钥和选中的 VPS 配置。 |
| `服务异常` | 统计脚本已返回，Socket 探测未得到预期的 401。检查 `scfd-faithful.service`、工作用户和 `~/.local/state/scfd-vps/api.sock`。 |
| `运行中`，消息仍失败 | 无凭据 `GET /v1/models` 返回 401 只能确认服务可达且要求鉴权。另查本机密钥、日限额、远端 CLI 登录、模型可用性和独立审核配置。 |

统计脚本由 Windows 端随 SSH 命令发送。修复这次故障只需升级桌面包。保留本机配置、SSH 指纹和远端会话，避免为排查探测错误重装 VPS。

## 功能与代码边界

| 功能 | 代码入口 | 修改时要保留的行为 |
| --- | --- | --- |
| 桌面生命周期 | [app.py](../windows-gateway/app.py)、[controls.py](../windows-gateway/controls.py) | 单实例唤回，关闭窗口进入托盘，显式退出才停止本机服务。活动请求期间阻止手动停止。管理服务器只在“连接设置”中连接和断开，未连接时部署和维护页不可进入。表格按批次刷新，页面切换使用快照过渡，不在活动页面上长期挂载图形效果。 |
| 接入与计量 | [engine.py](../windows-gateway/engine.py) 的 `Handler`、`Meter`，以及 [store.py](../windows-gateway/store.py) | 仅监听回环地址。每次准入的消息请求占用一次额度，流式写入即时转发。密钥用 DPAPI 保护，记录统计字段。旧 NAS 配置不能被当成 VPS 目标。 |
| 订阅与登录状态 | [subscription.py](../windows-gateway/subscription.py) | 用量页查询转发目标；部署提示查询本次管理目标。两者均通过固定主机指纹的独立 SSH 工作连接执行。仅在 VPS 上使用 Claude 登录信息，限流时退避，不将异常原文或账户资料返回界面，不在网关健康探测中执行。 |
| SSH 与探测 | `Connection`、`VpsLink`、`Engine.monitor`、`listen`、`VpsChannels`、[transport.py](../gateway/transport.py) | 校验主机指纹和服务密钥，单次使用 SSH 通道，首字节发出后不自动重放。预热失败可重开通道。统计脚本、Socket 探测和 `VPS_TUNNEL` 各自运行在独立解释器中。 |
| 本机续接 | [continuity.py](../gateway/continuity.py)、[store.py](../windows-gateway/store.py) | 按服务、本机密钥和会话隔离。只保存摘要长度及哈希值，完整回复才生成压缩校验记录。压缩或裁剪后仍由后端复核历史哈希。 |
| API 与输入 | [local.py](../gateway/local.py)、[wire.py](../gateway/wire.py) | 分离本机凭据和服务凭据。普通请求重建为当前轮与历史摘要，计数留在本机。流式客户端断开时通知上游。保留独立审核分流。 |
| 状态与工具 | [backend.py](../gateway/backend.py) 的 `PrivateHandler`、`PrivateHistory`、`AdmissionSlots`、`BatchBridge` | 远端复核规范化请求。工具回填绑定会话、摘要与挂起 ID。历史冲突返回 409。容量不足时保留检查点。兼容串行 MCP、乱序回填、取消和工具目录刷新。 |
| 远端运行 | [service.py](../windows-gateway/manager/service.py)、[上游补丁](../upstream-faithful-desktop.patch) | 普通工作用户通过私有 Socket 提供服务。远端 CLI 负责推理，客户端工具由本机执行。独立审核另走第三方 HTTPS。保留断连检查、已确认输入的中断续接、流式心跳和批次完整性检查。 |
| 部署与维护 | [management.py](../windows-gateway/management.py)、[Manager.cs](../windows-gateway/manager/Manager.cs)、[Faithful.cs](../windows-gateway/manager/Faithful.cs)、[provision.py](../windows-gateway/manager/provision.py) | 管理进程通过标准输入输出通信。连接管理服务器与切换流量目标是两个操作。保留部署确认、工作用户隔离、健康检查和失败恢复。 |
| 客户端配置 | [desktop_profile.py](../windows-gateway/desktop_profile.py) | 仅显式接入时写入 Claude Desktop 配置。保留原索引备份，外部修改后停止自动恢复。目录挂载和远程控制另需授权。 |

### 修改路径或过滤规则

1. `wire.project()` 在普通工具描述前加 `LOCAL_PATH_RULE`。上游 `faithful_desktop.transform_block()` 去掉工具名的 MCP 前缀，保留输入参数。用户指定的项目外绝对路径应能往返。禁止把 VPS 工作目录拼到 Windows 路径前。
2. `local_instructions()` 根据附件标题识别文件，保留正文中的配置行、主目录路径与缩进。`user_blocks()` 负责把 Skill 展开文本并入相应的工具结果。它和 `tool_text()` 都应保留首行和正文中的原始路径。用 `test_skill_paths_remain_literal` 和 `test_skill_file_round_trip` 检查两端处理后的文本。网关不根据消息中的路径主动打开本机文件。
3. 普通消息、工具定义与结果不做凭据匹配。仅 `auto_review()` 对独立审核文本使用 `REVIEW_CREDENTIAL`。联调使用合成凭据，避免携带真实配置。重点检查 `test_message_and_tool_schema_keep_credential_examples`、`test_read_results_do_not_depend_on_filename` 和 `test_sdk_review_drops_billing_and_private_context`。
4. `advance()` 的规范化规则参与两端历史摘要。调整任一端前评估已存在的会话、挂起调用和版本混用。用 `test_external_path_round_trip`、`test_read_agents_keeps_credentials_and_checkpoint` 及完整网关测试验证。

`v1.0.3` 仅在本地构建，仍会改写 Skill 路径。公开版 `v1.0.4` 移除了路径改写和旧的 `_project_agents` 隧道标记。旧后端可能拒绝含凭据或原始 Skill 路径的请求，新后端也会拒绝携带旧标记的请求。按[升级说明](../windows-gateway/README.md#升级到-v104)成对更新，回滚时也应配套切换。涉及内容变化的旧会话可能出现 409，保留摘要校验并新开会话。

### 修改构建或上游

- 使用 [开发说明](../windows-gateway/README.md#开发) 中固定的 Safe Code 提交和补丁。修改上游时在独立工作树重建补丁，复核 `desktop_gateway.py`、`faithful_desktop.py` 的差异。更新基线时同步更新两份 README 和补丁。
- [build_remote.py](../windows-gateway/build_remote.py) 裁剪上游的 `agent.py` 和 `desktop_gateway.py`，结果写入 `windows-gateway/build/`。修改裁剪规则应检查嵌套的 `USER_FILES` 等脚本。构建目录内的改动会被覆盖。
- [Manager.csproj](../windows-gateway/manager/Manager.csproj) 嵌入资源，`Faithful.cs` 的 `Files()` 与 `provision.py` 的 `FILES` 约定六个文件。它们是 `service.py`、`backend.py`、`wire.py`、`desktop_gateway.py`、`desktop_tool_bridge.py`、`faithful_desktop.py`。调整名单需同步检查三处和部署测试。
- Windows 程序内置部署资源。更换 EXE 不会自动更新已部署的六个文件。改动 `wire.py` 等共享协议时应验证两端兼容性并安排后端更新。

## 发布检查

### 全量测试

`v1.1.2` 的本地全量基线为 **111 项自动化测试**，另有 **1 次 ZIP 解压自检**。修改期间可只跑相关测试。最终构建统一执行 [build.py](../windows-gateway/build.py)，每次都重新跑全量，不能沿用旧结果。

| 测试文件 | 基线 | 覆盖范围 |
| --- | ---: | --- |
| [test_gateway.py](../gateway/test_gateway.py) | 75 | 鉴权、审核隔离、分块与 gzip、提醒、路径、工具 ID、附件、插话、停止、审批、批量回填、SSE、历史裁剪、手动和自动压缩、新原生会话、摘要与指令校验、会话隔离、SDK 标题和 Bash 重放 |
| [test_desktop.py](../windows-gateway/test_desktop.py) | 18 | SSH 通道、重连、远端统计、密钥删除与迁移、限额、缓存读写和思考量、思考强度上限、重启后续接、窗口与托盘 |
| [test_management.py](../windows-gateway/test_management.py) | 14 | 本次管理程序、GUI 管道、自动连接与指纹、授权提示、额度刷新、部署队列、布局、桌面接入还原、模拟 VPS 安装与回滚 |
| [test_subscription.py](../windows-gateway/test_subscription.py) | 4 | 运行实际查询脚本，模拟 HTTPS 和 CLI；验证响应过滤、重置时间、限流和登录失败 |

网关中的 7 项 `test_mid_turn_` 已计入 75 项。覆盖读图插话和自动重试、失败工具后连发两条、残缺与错序批次、乱序多图、Skill 和工具引用、插话后自动压缩、插话后手动压缩。测试检查收到的内容、执行次数和下一轮续接。

在 `windows-gateway` 目录按[开发说明](../windows-gateway/README.md#开发)准备依赖。桌面测试使用原生 Windows Qt 环境，离屏平台的字体宽度可能不同。开发时按名称筛选的示例如下。

```powershell
$py = (Resolve-Path .\.venv\Scripts\python.exe).Path
& $py -B -X utf8 ..\gateway\test_gateway.py -v -k mid_turn
if ($LASTEXITCODE) { throw 'Steering regression' }
```

最终构建使用以下命令。

```powershell
.\.venv\Scripts\python.exe -B -X utf8 build.py
if ($LASTEXITCODE) { throw 'Release checks or build failed' }
```

构建先编译管理程序，设置 `SCFD_TEST_OPS` 指向本次产物，再由 [release_tests.py](../windows-gateway/release_tests.py) 分进程发现 `gateway` 和 `windows-gateway` 下的 `test_*.py`，隔离两套同名 `management` 模块。每个模块至少达到表中基线，新增用例也全部执行。失败、错误、跳过、预期失败、数量不足或未执行完都会中止打包。新增或迁移测试时同步更新 `SUITES` 和上表。通过后才运行 PyInstaller、生成 ZIP 并解压执行 `--self-check`。自检失败不会替换已有 ZIP。

### 实机与发布

独立 VPS 实测需要真实推理，单独记录，未计入上述 111 项。涉及工具或续接时，在测试端用合成输入验证普通工具插话、图片插话、后续追问和压缩，检查随机码只出现一次、回复内容正确和远端会话 ID。纯摘要重建应更换原生会话，普通追问应续接。修改 SSH 等待逻辑时加测工具回填前断线重连。

1. 检查 `git status --short`、`git diff --check` 和上一次标签以来的差异。删除模块或导入前先搜索调用点，包括 `python3 -c` 字符串、动态导入、资源名、部署清单和测试。禁止把私有配置、真实输入、诊断日志或上游工作树打入发布仓库。
2. 对照 `windows-gateway/version.txt` 和 `manager/Manager.csproj` 的版本。核对完整构建日志中的两组测试数量及 `OK`，确认解压自检通过。需要复查包内管理程序时按[开发说明](../windows-gateway/README.md#开发)设置 `SCFD_TEST_OPS` 后再跑 Windows 组。
3. 实机验收时，在授权的测试环境用解压后的程序连接工作账户。确认首次探测及至少一次 30 秒周期刷新后仍为 `运行中`。用合成输入检查文本、SSE、获批的项目外临时文件读取、工具回填和中断续接。单独记录服务探测、登录、真实推理及独立审核的结果。未执行项标为未验证。
4. 从通过验证的提交打标签。给 ZIP 加版本号后生成 `SHA256SUMS.txt`，核对发布页的标签、文件名、大小以及下载包 SHA-256。保留当前包和可用回滚版本。文档和测试变更无需替换既有二进制包。

## 回滚与清理

- **Windows** 等活动请求结束，从托盘退出，完整解压已验证的旧包到独立目录。保留 `_internal` 和 `%LOCALAPPDATA%\SafeCodeFaithfulTest`。不要回退到有已知重连问题的 `v1.0.1`。
- **VPS** 先结束挂起工具调用。通过维护模式回滚到 `/opt/scfd-faithful/previous` 指向的版本，检查 `current`、systemd 状态及未鉴权 401，再验证消息。保护 `~/.local/state/scfd-vps/` 中的服务密钥、会话与检查点。
- **工作区** 可以清理已停用的临时解压目录、PyInstaller 输出、`manager/bin`、`manager/obj` 和 Python 缓存。先核对 `build/OpenSSH-Win64.zip`、当前管理测试程序和回滚副本的位置。保留测试源码、补丁、上游改动、验收依据和用户上传。仅按用途清理，不能按扩展名批量删除。
