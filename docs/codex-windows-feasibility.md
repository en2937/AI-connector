# Codex Windows 桌面接力可行性实测

实测日期为 2026-12-17，时间均为北京时间。前一轮《规划 Codex 端功能适配》确认了 Windows 首版和双向同线程验收要求，本轮是第一阶段。现有 DSH 与 Antigravity 的对照分别见 [DSH adapter](dsh-agent-adapter.md) 和 [飞书联调清单](feishu-live-testing-checklist.md)。本轮使用三个独立测试目录和当前桌面账户，仅投递测试口令。飞书回复由本机投递模拟。没有修改 AI-connector 运行时代码、Schema 或既有配置。

双向续聊、忙碌排队、响应丢失后的核对和完整桌面重启均已在本机复测通过。独立 App Server 的原生审批和提问可由发起连接处理。桌面自有轮次的审批接管和 Plan 提问回填仍缺少可用接口或实机证据，不能据此启用桌面 L3 远程审批。

## 环境与接口

- Microsoft Store 安装包 `OpenAI.Codex 26.1212.5555.0`。使用其 `app\resources\codex.exe`，`codex --version` 返回 `0.178.0-alpha.5`，App Server `initialize` 返回 `Windows 10.0.26300`、`x86_64`。Windows 注册了 `codex:` URI 协议。
- `codex queue --thread <UUID> --message <TEXT> --resume` 输出排队 ID。`--resume` 失败时可同时返回 0 和警告，需单独核对执行。 [官方 CLI 命令](https://learn.chatgpt.com/docs/developer-commands?surface=cli#codex-queue)
- `codex app-server --listen stdio://` 已实测通过 `thread/start`、`turn/start`、`thread/read` 和 `thread/turns/list`，并从本机 `--experimental` 生成的 Schema 核对 `thread/queue/add`、`thread/queue/list` 和原生交互。独立进程对已存在的问答线程调用 `thread/resume` 时返回 `-32600` 和 `already has an active writer`，该次未发新轮次。实验接口以该宿主版本为准。 [官方 App Server 协议](https://learn.chatgpt.com/docs/app-server)
- 宿主权限下 `codex app-server daemon version` 与 `codex app-server proxy` 均在默认 `app-server-control.sock` 上报 WinSock 10050。另起 stdio 进程能看到持久历史和队列。读取已在桌面宿主加载的 A 时，独立进程仍返回 `notLoaded`，未发现从该入口接管桌面运行态请求的证据。测试期间未启动或改配持久 daemon。
- Windows Shell 接受了 `codex://threads/<UUID>`，桌面宿主的直接导航工具也返回 `navigated: true`。线程身份以桌面实际复制的链接和存储中用户消息为准。宿主工具 `send_message_to_thread` 在该版本写入 `functionCallOutput`，适合传递工具消息，不能用这条记录证明桌面用户发言。 [官方桌面线程链接](https://learn.chatgpt.com/docs/reference/commands#chats)

## 双向链路

| 链路 | 证据 | 判定 |
| --- | --- | --- |
| A · 桌面创建 → CLI 投递 → 桌面原线程执行 | 真人建聊并复制 UUID `<验证线程-01>`。首轮回复 `AICX-A0-7F31C8E2`。CLI 提交 `AICX-A1-54AB7CE9` 获得队列 ID `<验证线程-02>`。同一 UUID 的桌面历史显示该用户消息一次，轮次 `<验证线程-03>` 完成并复述首轮口令。 | 通过 |
| B · App Server 创建 → 桌面打开并续聊 | `thread/start` 返回 `<验证线程-04>`，首轮 `<验证线程-05>` 完成，回复 `AICX-B0-3164DA9F`。第一次桌面实输 `AICX-B1-5E0B49A7` 进入 A。宿主代发 `AICX-B2-4DACE302` 进入 B 的工具输出。导航到 B 后，CLI 对照 `AICX-BQ-2EC260F7` 成功复述 B 的口令。真人随后在 B 的输入框发送 `AICX-B3-EC1452A7`。同一 UUID 的桌面历史只有一条该标记的 `userMessage`，轮次 `<验证线程-06>` 完成并准确回复 `AICX-B0-3164DA9F`。 | 通过 |

## 排队、确认与恢复

- 桌面忙碌测试在 A 上进行。第一轮 `<验证线程-07>` 约 10:36:54 开始。10:36:57 外部提交 `AICX-AD-QUEUE-DE1A25C0`，队列包含它。第一轮约 10:37:12 完成，第二轮 `<验证线程-08>` 随即开始，约 10:37:14 完成。第二条用户消息仅出现一次，复述了 A 的首轮口令。
- 受理但未获确认测试在独立真实 stdio 线程 `<验证线程-09>` 执行。客户端发送 `thread/queue/add` 后故意弃用其应答。10:30:48 通过 `thread/queue/list` 按 `clientUserMessageId` 找到队列项 `<验证线程-10>`。保持同一次提交，10:31:02 忙碌轮完成后自动开新轮。10:31:05 查历史确认 `AICX-C-QUEUE-42B78DEE` 只有一条用户消息。这个故障注入覆盖应答丢失后核对，未验证重投幂等性。
- 单独对未加载的测试线程调用 `codex queue --resume`，CLI 返回 0 并提示无法恢复。另起 App Server 当时查到队列项 `<验证线程-11>`，线程仍为 `notLoaded`。稍后复看，队列已空，同一线程历史显示 `AICX-CLI-72E444FB` 只运行一次，10:35:27 完成，回复早先的 `AICX-C-HOLD-3BAF494D`。本组没有再次投递或显式恢复该线程。因此可以分别验证已入队、已开轮和已完成，警告和空队列都不能单独判定消息丢失。
- 完全退出并重开桌面复测通过。首次监测从 10:38:38 至 10:42:38，进程未归零，未发测试消息。第二次监测于 10:47:26 启动。10:49:13 进程归零后，CLI 向 A 提交 `AICX-AR-13C19902`，队列 ID 为 `<验证线程-12>`。10:49:14 从独立进程查到队列项，桌面进程仍为零。10:49:30 检测到桌面新进程，10:49:41 原线程开轮，10:49:45 完成。轮次 `<验证线程-13>` 的同一 UUID 历史里只有一条重启标记用户消息，最终回复 `AICX-A0-7F31C8E2`。

## 原生审批和提问的归属

| 场景 | 实测结果 |
| --- | --- |
| 外部 App Server 拥有的审批 | 用 `approvalPolicy: on-request`、`approvalsReviewer: user` 启动隔离线程。`item/commandExecution/requestApproval` 带 `threadId`、`turnId`、`itemId` 和该连接的 JSON-RPC 请求 ID。对仅写临时标记文件的请求回 `cancel`，收到 `serverRequest/resolved`，轮次 `interrupted`，标记文件未生成。首次试验因脚本对命令字符串的 Windows 转义校验过严而退出，复测按 `commandActions` 核对路径和可用决定。 |
| 外部 App Server 拥有的提问 | Plan 模式收到 `item/tool/requestUserInput`，问题为 Blue 或 Green。按问题 ID 回 `{"answers":{"color":{"answers":["Blue"]}}}`，收到 `serverRequest/resolved`，同一轮完成并报告 Blue。两个独立 App Server 连接都曾使用请求 ID `0`，不能把这个 ID 当作全局键。 |
| 桌面拥有的审批，当前默认配置 | 通过队列投入 `AICX-ADA-36EB124F`，桌面历史记录工具执行成功，临时标记文件实际生成。联调期间没有人为这条标记命令发送批准。外部默认控制套接字连接失败，外部客户端无法对本次桌面操作给出决定，也无法用外部历史判定桌面审批策略的内部路径。该观测不能作为 L3 人工审批通过证据。 |
| 桌面拥有的提问，当前默认模式 | `AICX-ADQ-84E18FF5` 返回测试约定的 `AICX-ADQ-UNAVAILABLE`，未收到原生选项。`codex features list` 显示 `default_mode_request_user_input` 为开发中且关闭。外部 Plan 模式已验证，桌面 Plan 面板及由谁应答尚未实测。 |

外部 App Server 试验验证了发起连接可以处理请求和核对结果。同一条历史可读，并不足以证明另一进程能接收原生请求或替桌面处理请求。本轮未覆盖桌面审批断连、超时和回退的 Fail-Closed 验收。

## 实际执行的检查

| 命令或入口 | 结果 |
| --- | --- |
| `Get-Command codex`、`Get-AppxPackage OpenAI.Codex`、`Get-ItemProperty Registry::HKEY_CLASSES_ROOT\codex`、`codex --version`、`codex --help`、`codex queue --help`、`codex app-server --help`、`codex features list` | 核对包、协议和功能版本。 |
| `codex app-server generate-json-schema --experimental --out <隔离目录>` | 通过，Schema 仅用于探测本机版本。 |
| `codex app-server daemon version`、`codex app-server proxy` | 宿主权限复现默认套接字 10050。 |
| `codex queue --thread <测试 UUID> --message <唯一标记> --resume` | 多次真实受理，默认 daemon 无法恢复的警告与队列和历史分别核对。 |
| `.venv/Scripts/python.exe <隔离目录>/probe.py` 的 `start`、`queue-list`、`resume`，以及 `scenarios.py` 的 `queued`、`approval`、`question`、`drain` | 运行真实 Codex stdio。普通工作区沙箱中启动时，宿主 SQLite 无权打开。宿主权限下建聊、查队列和两种原生交互通过。恢复试验返回 `already has an active writer`。尝试加载曾有排队项的测试线程前发现队列已清空，随后从桌面历史确认该项已执行一次。 |
| `Start-Process -FilePath 'codex://threads/…'`、桌面宿主 `navigate_to_codex_page` / `read_thread` / `send_message_to_thread` | URI 交给 Windows，导航工具报告成功。桌面宿主历史用于确认消息归属。代发实验保存的是工具输出。 |
| `<隔离目录>/restart.ps1 -Python <Python> -Trial <隔离目录> -Thread <A 的 UUID>` | 首次观察窗口未见完整退出。第二次以隐藏的独立 PowerShell 进程执行监测，记录了桌面进程归零、离线入队、新进程启动和原线程完成。 |
| `uv run pytest -q tests/test_agent_launch_and_delegation.py tests/test_agent_task_bus.py tests/test_multi_agent_schemas.py tests/test_storage.py` | 首次因默认 uv 缓存权限失败。使用隔离 `UV_CACHE_DIR` 和 `UV_NO_SYNC=1` 后 34 通过。 |
| `uv run pytest -q` | 宿主默认临时目录下 291 通过、2 跳过、3 失败。失败为 `tests/test_dsh_plugin.py` 的 Cordis 挂载检查和 `tests/test_remote_task_launcher.py` 的两项工作区与历史路由检查。`TEMP` 和 `TMP` 指到普通隔离目录后，这 3 项定向重跑通过，随后全量 294 通过、2 跳过。两项跳过均为真实 DSH 冒烟，未设置其启用变量。 |

本地原始记录保存在隔离测试目录 `codex-poc`。`a-cli.txt` 和 `a-busy-cli.txt` 记录 CLI。`b-native.jsonl`、`queued-native.jsonl`、`approval-retry.jsonl`、`question-native.jsonl` 分别记录外部建聊、忙碌排队和两种原生交互。`desktop-host-evidence.json` 摘录初始桌面宿主线程历史，`desktop-b-manual-evidence.json` 记录 B 的桌面用户续聊，`restart-host.txt` 和 `desktop-restart-evidence.json` 对应重启的进程、队列与线程证据。
