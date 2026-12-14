# ClauBridge 维护与发版

适用于 Windows 桌面网关和自管 Ubuntu VPS，基线为 `v1.0.5`。公开仓库只发布 VPS 版。NAS 私有部署版已停止维护，不再向其移植改动。

[请求时序](img_claubridge_flow.svg) · [路径与内容过滤](../README.md#路径与内容过滤) · [部署和构建](../windows-gateway/README.md) · [发布检查](#发布检查)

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
| SSH 与探测 | `Connection`、`Engine.run`、`listen`、`VpsChannels`、[transport.py](../gateway/transport.py) | 校验主机指纹，单次使用 SSH 通道，首字节发出后不自动重放。预热失败可重开通道。统计脚本、Socket 探测和 `VPS_TUNNEL` 各自运行在独立解释器中。 |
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

按 [开发说明](../windows-gateway/README.md#开发) 准备依赖，在仓库的 `windows-gateway` 目录执行。下面只用本机临时目录、回环服务和模拟 CLI。失败时停止发布并检查对应模块。

```powershell
$py = (Resolve-Path .\.venv\Scripts\python.exe).Path
& $py -B -X utf8 -m unittest -v test_desktop.DesktopTests.test_vps_inspection_executes_remote_statistics_script
if ($LASTEXITCODE) { throw 'Remote statistics regression' }
& $py -B -X utf8 ..\gateway\test_gateway.py -v
if ($LASTEXITCODE) { throw 'Gateway regression' }
```

1. 检查 `git status --short`、`git diff --check` 和上一次标签以来的差异。删除模块或导入前先搜索调用点，包括 `python3 -c` 字符串、动态导入、资源名、部署清单和测试。禁止把私有配置、真实输入、诊断日志或上游工作树打入发布仓库。
2. 对照 `windows-gateway/version.txt` 和 `manager/Manager.csproj` 的版本。按 [构建与解压验证](../windows-gateway/README.md#开发) 生成 ZIP，运行 `test_desktop` 和 `test_management`。确认测试使用本次包内的管理程序。`build.py` 自动执行的 `--self-check` 覆盖窗口和管理资源，未连接 VPS。
3. 实机验收时，在授权的测试环境用解压后的程序连接工作账户。确认首次探测及至少一次 30 秒周期刷新后仍为 `运行中`。用合成输入检查文本、SSE、获批的项目外临时文件读取、工具回填和中断续接。单独记录服务探测、登录、真实推理及独立审核的结果。未执行项标为未验证。
4. 从通过验证的提交打标签。给 ZIP 加版本号后生成 `SHA256SUMS.txt`，核对发布页的标签、文件名、大小以及下载包 SHA-256。保留当前包和可用回滚版本。文档和测试变更无需替换既有二进制包。

## 回滚与清理

- **Windows** 等活动请求结束，从托盘退出，完整解压已验证的旧包到独立目录。保留 `_internal` 和 `%LOCALAPPDATA%\SafeCodeFaithfulTest`。不要回退到有已知重连问题的 `v1.0.1`。
- **VPS** 先结束挂起工具调用。通过维护模式回滚到 `/opt/scfd-faithful/previous` 指向的版本，检查 `current`、systemd 状态及未鉴权 401，再验证消息。保护 `~/.local/state/scfd-vps/` 中的服务密钥、会话与检查点。
- **工作区** 可以清理已停用的临时解压目录、PyInstaller 输出、`manager/bin`、`manager/obj` 和 Python 缓存。先核对 `build/OpenSSH-Win64.zip`、当前管理测试程序和回滚副本的位置。保留测试源码、补丁、上游改动、验收依据和用户上传。仅按用途清理，不能按扩展名批量删除。
