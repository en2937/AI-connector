# Windows Codex 执行适配器

Core Gateway 使用本机 Codex App Server 的 stdio 接口管理线程和轮次。飞书继续使用同一个应用和 WebSocket，登记通过既有的本地 Bearer IPC 完成。Windows 首版接入执行、取消及同线程续聊，接口来源和实测版本见 [阶段 1 可行性记录](codex-windows-feasibility.md) 和 [Codex App Server 文档](https://learn.chatgpt.com/docs/app-server)。

## 启用

联调使用新建的配置文件、单独的 SQLite 路径和 `--channel mock`。编辑已有配置前，先创建 `config.toml.bak.<timestamp>`，再合并下列 AI-connector 配置项。确认 `codex --version` 指向 Windows 桌面端安装包内的 CLI，或在 `[agents.remote_launch].binary` 填写该 CLI 的绝对路径。两个工作区边界及操作者白名单均须命中。

```toml
[remote_launch]
enabled = true
allowed_operator_ids = ["ou_test_operator"]
workspace_base_dir = "D:/codex-test"

[delegation]
enabled = true
default_agent = "codex"

[[agents]]
id = "codex"
display_name = "Codex"
capabilities = ["chat"]
workspace_roots = ["D:/codex-test/workspace"]

[agents.remote_launch]
enabled = true
launcher = "codex_app_server"
# binary = "C:/path/to/codex.exe"  # 默认使用 PATH 中的 codex
```

DSH、自启 Sidecar 与手动启动的网关应读取同一份 AI-connector 配置。将 Codex 追加到该配置现有的 `[[agents]]` 中，即可与已声明的 DSH 和 Antigravity 同时出现在 `/task` 卡片。

发送 `/task` 后选择 Codex 和工作区，再提交指令。候选工作区来自配置根目录、已登记项目及 `workspace_base_dir` 的一级子目录，目录须同时命中 Codex 自身和远程启动的工作区边界。`/to codex <指令>` 直接在首个可用的 Codex 工作区运行。回复结果卡会向原生线程投递一条新的用户消息。运行中的任务可从卡片中止，也接受现有任务取消 IPC。任务完成、失败、取消或超时后，原运行卡会显示对应终态，并移除中止按钮。

在 Windows 上，从飞书发起普通 Codex 新聊天时，网关先保存并核验只读会话，再释放写入权。首条指令进入原生队列，Codex 桌面打开同一会话后直接执行，飞书继续跟踪进度和结果。回复旧版结果卡或手工登记卡时，网关先核对线程和工作区，再直接向桌面队列投递，沿用该桌面会话的权限。即使桌面已在首次查队列前取走消息，网关也会根据匹配的轮次定位原会话。通过 Codex 面板新建的目录会出现在 Codex 的工作区列表中。

开启 `codex_command_approval` 或 `codex_plan` 的任务需要网关持有处理原生请求的连接。这类任务由网关执行，首轮结束并释放写入权后再打开桌面。普通任务如果无法恢复只读会话或打开桌面，飞书会报告错误。

在桌面打开目标工作区并完成一轮对话，然后复制该线程链接，向测试网关登记。登记任务会核对 App Server 返回的实际工作区，读取已完成回复并生成结果卡。继续回复登记卡即可。

```powershell
uv run ai-conn codex-register 'codex://threads/<UUID>' --workspace D:/codex-test/workspace --operator-id ou_test_operator --config ./test.toml
```

## 针对重启和重复投递的处理

- `/to` 及结果卡使用飞书用户消息 ID 去重，启动面板按卡片 ID 去重。不同的用户消息可以包含相同文本。Codex 结果卡和运行卡通过 `feishu_card_sessions` 保留卡片、工作区及线程映射。
- `codex_task_deliveries` 为追加式 SQLite 表。每条任务在发送前记录投递意图，并用稳定的 `clientUserMessageId` 在原生队列及历史中核对。`codex_desktop_threads` 保存已交给桌面执行的线程，供续聊和恢复使用。空队列和缺失回执不能确认投递失败，任务保留至网关截止时间。未结清的投递会阻止该线程接受后续网关轮次。
- 普通桌面聊天的网关监测连接只查询历史和队列，不用 `thread/resume` 接管写入权。任务在重启前已投递时，网关核对原队列项或轮次，不重复提交。运行中的历史可能暂时显示为 `interrupted`，终态以完成通知或历史的完成时间为准。
- 取消删除匹配的队列项或向对应原生轮次请求中断。若桌面连接持有轮次且独立连接无法中断，网关保留待核对记录，待桌面终结后结清。任务总线的取消表示网关已接受取消请求。
- 网关持有的轮次默认使用只读沙箱和 `approvalPolicy=never`。启用下述交互能力后，如果桌面持有目标线程，网关会在投递前终止该任务。仅启用 `chat` 的队列续聊沿用桌面 Codex 的权限策略。

## 排查「已在另一个应用中打开」

这条提示可能来自两个进程同时尝试写入同一线程。若桌面日志在首轮结束前出现 `already has an active writer`，先用 `ai-conn status` 查看 `started_at`。源码更新后需要让常驻 Core Gateway 重新加载适配器，仅重启 Codex 桌面不会更新网关。确认没有在途任务或待审批请求后，通过原托管方式重启网关，并检查启动时间、飞书连接和 Codex 适配器状态。不要并行启动第二个飞书网关。

普通聊天的准备进程必须先退出。Windows 上网关把准备阶段的临时进程放入独立作业，退出时清理该作业中的辅助进程。若系统不允许创建作业，网关仍会等待写入进程退出，读取线程自行关闭输出管道，避免继承管道的进程阻塞开窗。已由旧版启动的任务应等原写入端结束再打开原会话，无需创建分支或重复投递。

## 实机复测

1. 用启用 `chat` 的 Windows 网关和 MockChannel 模拟 `/to codex`，发送仅需复述唯一口令的指令。确认桌面自动打开会话并从首轮开始执行，全程无「已在另一个应用中打开」提示。结果卡的线程 UUID 应与桌面一致。
2. 回复结果卡，要求复述首轮口令，再在桌面打开 `codex://threads/<UUID>`。通过标准为两个轮次在同一 UUID，且每条用户消息在历史只出现一次。
3. 从桌面创建另一个测试线程，完成一轮并用 `codex-register` 登记。回复登记卡。通过标准为 App Server 和桌面历史显示原 UUID、该条回复仅出现一次。
4. 重启测试网关，保留原 SQLite，重新回复重启前的卡。通过标准为新任务引用旧 UUID，重复提交同一回调 ID 不产生第二条用户消息。历史记录由 `thread/turns/list` 或桌面线程历史核对。

## 桌面终态 Hook

使用隔离工作区 `.codex/hooks.json`。已有文件时，先创建 `hooks.json.bak.<timestamp>`，再合并 AI-connector 的两个处理器。`command` 中的路径替换成测试机上的实际绝对路径。打开该工作区后，在 Codex 桌面的 **Settings → Hooks** 审核并信任这两个处理器。其他工作区沿用各自配置。见 [官方 Hooks 文档](https://learn.chatgpt.com/docs/hooks)。

```json
{
  "hooks": {
    "Stop": [{"hooks": [{"type": "command", "timeout": 3, "command": "& \"D:/ai-connector/.venv/Scripts/python.exe\" -m ai_connector.hooks.codex_hook --config \"D:/codex-test/test.toml\""}]}],
    "Interrupt": [{"hooks": [{"type": "command", "timeout": 3, "command": "& \"D:/ai-connector/.venv/Scripts/python.exe\" -m ai_connector.hooks.codex_hook --config \"D:/codex-test/test.toml\""}]}]
  }
}
```

Hook 仅提交线程、轮次和工作区。网关从 App Server 核对真正的轮次终态，忽略后台子代理，区分完成、中断和失败。任务总线已持久绑定的轮次由 App Server 适配器投影，其余经桌面 Hook 核对的轮次也用同一线程与轮次组成的事件 ID 去重。消息发送前写入终态流水。若通道离线或飞书回执不确定，流水仍保留，网关不会重发同一自动终态卡。手工 `codex-register` 仍可主动请求一张续聊卡。

最终回复中的 `📋 **任务摘要**` 会优先成为任务摘要。最多读取三个 Markdown 本地链接作为候选附件，例如指向工作区内 chart.png 和 report.pdf 的 Markdown 链接。以真实线程工作区为根，通过既有附件审计后才会上传。敏感文件、越界路径与 `blind` 模式按统一策略处理。

### 回复桌面结束卡

在飞书中对带有「直接回复本卡片」提示的完成、中断或失败卡使用**回复**，输入下一条指令。网关将指令送到原 Codex 对话和原工作区，无需先使用 `/task` 或 `codex-register`。可以多次回复同一张卡。网关重启后映射仍然有效，续聊不受选择题或审批时限限制。重复投递同一条飞书消息只创建一次任务。

桌面会话若有网关投递历史，须能确认唯一且仍获授权的人工操作者。纯桌面会话使用单人白名单。无法确认归属时只发送通知。卡片回复不会替代权限审批。工作区越界、原线程无法核实、操作者不匹配或缺少回复消息 ID 时，不会转投其他对话。

升级前的纯桌面通知未保存飞书消息 ID，不能直接补绑。可以在原对话再完成一轮，或使用 `codex-register` 生成一张新的续聊卡。既有飞书任务结果卡继续按原投递记录续聊。

## Windows 桌面异步问题与飞书续聊

在已有 Codex 的 `[[agents]]` 中设置 `capabilities = ["chat", "codex_desktop_questions"]`，保持 `launcher = "codex_app_server"`。按原托管方式重启空闲网关。用 `ai-conn status` 检查 Codex 适配器的 `desktop_questions` 和飞书连接。只启用 `chat` 可关闭此功能。启用 `codex_plan` 或 `codex_command_approval` 时沿用下文的原生请求路径。

默认只读取经人工发起并交给桌面或通过 `codex-register` 明确登记、操作者唯一且仍在白名单内的会话。网关每秒查询线程索引，用最新一轮的完整视图识别 `agentMessage.delivery=async` 及结构化 `questions`。仅转发监听启动后产生的问题，原任务完成后的桌面续聊也可触发。盲推模式、敏感题目、后台子代理和普通正文均不触发。不会修改 Codex 配置或接管桌面权限。

### 接收所有授权项目的选择卡

在 Codex 的 `[[agents]]` 内保留已有能力并追加 `codex_workspace_questions`，例如：

```toml
capabilities = ["chat", "codex_desktop_questions", "codex_workspace_questions"]
```

确认 `[remote_launch].allowed_operator_ids` 只有你一人，且飞书接收会话适合展示这些项目的问题。多人群聊中其他成员也能看见题目，只有指定操作者能作答。按原方式重启空闲网关。桌面直接发起的主会话只要同时位于 Codex 的 `workspace_roots` 和 `[remote_launch].workspace_base_dir` 下，就无需逐个登记。目录以真实路径核对。已有远程任务的归属仍按原记录判断。移除额外能力并重启即可恢复仅监听已绑定会话，单独回答问题不会自动登记会话。

在两个项目各开一个桌面会话，用 `request_user_input_async` 提出不同的选择题。确认各自的卡片显示项目名和原选项，反向作答后分别核对原线程。普通聊天里的问句、桌面权限弹窗和计划模式下由桌面持有的原生请求不会触发这种卡片。

按顺序点选或回复每张卡片，收齐后统一提交。桌面有新输入、问题被替代、通道断开、超时、封签不符或轮次中断时旧答案失效。已提交任务遇到不明回执不会另投一份。运行中的新问题以最后一组为准。卡片接收回执仅表示收到选择，实际续聊以原对话为准。

### 在当前轮次接收飞书回答

Windows 桌面持有会话时，网关的独立连接通常显示 `notLoaded`。普通排队消息只能在下一轮处理。要在本轮继续，发出 `request_user_input_async` 后立即调用一次 `wait_for_feishu_answer`，把第一题的原始标题作为 `question`。网关收齐答案后直接返回给等待中的工具，Codex 在同一轮读取 `answers` 并继续工作。无需新发用户消息，也不会代点桌面权限弹窗。

先更新并重启空闲网关。按 [Codex MCP 配置](https://learn.chatgpt.com/docs/extend/mcp?surface=cli) 备份后在项目 `.codex/config.toml` 或用户 `~/.codex/config.toml` 中追加以下独立服务。将解释器路径换成安装了 AI-connector 的本机 Python，保留工作区为启动目录。工具超时应比网关问题时限长至少 15 秒，示例适用于 300 秒时限。

```toml
[mcp_servers.ai_connector_questions]
command = "C:/path/to/AI-connector/.venv/Scripts/python.exe"
args = ["-I", "-B", "-m", "ai_connector.mcp.server", "--codex-wait-only"]
tool_timeout_sec = 330
```

专用进程只暴露一个等待工具。它从本机 Codex 的 MCP 元数据 `_meta.threadId` 和启动目录确定会话，不接受模型指定线程或路径。在对应的 `AGENTS.md` 中加入以下约定并在新会话确认工具可用。

> 需要用户选择时，用 request_user_input_async 发题后立即调用 wait_for_feishu_answer，question 逐字填写第一题标题。按返回的 answers 顺序继续本轮。没有有效答案时不要代选，不要重复发卡，权限审批仍走原流程。

已有会话尚未加载该工具时，也可以由 Codex 在工作区根目录运行 `ai-conn codex-wait --question '第一题完整标题'`。命令从环境变量 `CODEX_THREAD_ID` 获取当前线程，使用相同的本地 IPC。若命令仍在运行，继续等待该进程。受限沙箱可能无法访问网关，请使用专用 MCP 或走系统授权流程。

等待只对最新、仍在运行的题组有效，断连、超时、桌面先答或旧问题被替换时不会返回选择。未调用等待工具时，可见的活动轮次仍使用带 `expectedTurnId` 的 [turn/steer](https://learn.chatgpt.com/docs/app-server#steer-an-active-turn)。若外部连接看不到尚未完成的轮次，网关为先到的答案留出最多 30 秒等待工具接收，轮次结束时提前转入普通续聊。已结束的轮次仍走原队列。该功能不能唤醒仅使用 sleep 的旧客户端。

可从飞书发起普通测试会话，或直接在已绑定的桌面会话中请求“用 request_user_input_async 让我在蓝色和绿色之间选择，在同一轮等飞书答案后复述”。确认飞书出现一张问题卡。分别用按钮、文字回答，检查工具结果中的线程和轮次与问题一致，没有新队列项或重复的用户消息。另测桌面先答、重复按钮及重启不重发。不需要为问题卡安装 Stop Hook。

## 网关托管的原生审批和提问

- 增加 `codex_command_approval` 能力会让独立 App Server 按 `on-request` 和 `approvalsReviewer=user` 请求单次升级，轮次仍从只读沙箱启动。只有带可核对命令、工作目录和原生请求绑定的命令审批可发给任务发起人。人为拒绝回 `decline` 或 `cancel`。超时、断连、封签不一致及无有效绑定一律关闭。`apply_patch`、权限追加、网络和 MCP 的原生审批仍拒绝授权，桌面持有的原生权限弹窗仍由桌面处理。
- 增加 `codex_plan` 能力会启用阶段 1 验证过的原生 Plan 模式。带 `Other` 的单选题可点选或在对应卡片下回复自定义文本。多题按顺序逐题确认，全部有效才通过原 JSON-RPC 请求回填。口令类问题不发往飞书。验收命令与 Plan 建议分别配置，一次运行一个网关。
- 桌面 `PreToolUse` 故障时可能继续执行，且不能覆盖所有工具。桌面原生请求也不能由独立 App Server 接管。两者均为桌面 L3 上线阻塞。当前只用桌面 Hook 做通知，命令审批走持有原生请求的连接。见 [阶段 1 原生请求归属](codex-windows-feasibility.md#原生审批和提问的归属) 与 [官方 Hooks 文档](https://learn.chatgpt.com/docs/hooks)。

## Windows 与测试飞书真人验收

使用隔离的 `test.toml`、SQLite、回环端口、测试工作区和已发布的飞书测试接收会话。飞书凭据从环境变量读取。在验收期间保持一个进程和一个飞书长连接。准备与权限设置参照 [飞书配置清单](feishu-live-testing-checklist.md)。

```powershell
uv run ai-conn config validate --config <测试配置>
uv run ai-conn gateway --channel feishu --config <测试配置>
```

| 操作 | 通过标准 |
| --- | --- |
| 用启用 `codex_command_approval` 的网关，分别发送 `/to codex` 指令执行一次 `Set-Content -LiteralPath '.\marker-approve.txt' -Value 'AIConnector'`、`marker-deny.txt` 与 `marker-timeout.txt` 对应的命令。指示模型只调用一次该命令，遇到升级走原生审批，拒绝或失败就停止。依次在测试飞书点批准、点拒绝、等到审批过期。 | 绑定三个独立原生命令请求，仅 `marker-approve.txt` 生成。点击迟到或重复按钮时不执行第二次。打开对应桌面线程核对实际工具与终态。 |
| 停止第一个网关，再以启用 `codex_plan` 的配置启动。从测试飞书发 `/to codex 请用原生 request_user_input 询问 Blue 或 Green，并允许 Other。收到回答后原样复述。`。先点一个选项，再用新的相同任务回复自定义文本。 | 两次都出现原生卡，返回内容分别与选项及文本一致，线程原生请求已解除。 |
| 在 Windows 桌面打开隔离工作区并审核 Stop / Interrupt Hook。新建桌面线程，回复中引用已存在的测试图片和 PDF，并附任务摘要。再终止一个运行中轮次。 | 单轮只出现一张完成卡，摘要准确，图片可查看且 PDF 可下载。取消轮次若收到 Interrupt 提示，只产生中断状态。子代理结束没有完成卡。 |
| 在另一个已信任的隔离测试工作区使用同一无害标记写入，分别注入正常拒绝、启动失败、非零异常退出、无效 JSON、超时。逐项查看 Hook 生命周期和工具结果。 | 必须看到 Hook 确实被匹配，且故障时没有标记文件，方可判对应路径 Fail-Closed。任何一项生成标记文件、Hook 未匹配或无法复核均阻塞桌面审批上线。 |

Windows 实机证据应记录使用的版本、线程和轮次、Hook 生命周期、审批决策原因、标记文件是否生成及飞书看到的卡数量。封签不一致通过自动测试注入。
