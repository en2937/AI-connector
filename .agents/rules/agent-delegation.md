# AI-connector 跨 Agent 委派规则

本规则由 AI-connector 安全生成，适用于当前工作区内的 Google Antigravity 会话。
工作区 MCP 配置应为 `ai-connector` 注入 `AI_CONNECTOR_AGENT_ID=antigravity`；
所有 Agent 间委派都必须经 Core Gateway 任务总线完成，不得通过飞书机器人互相 @。

## 一、跨 Agent 委派约定
1. 工具与身份：通过 MCP 工具 list_agents / delegate_task / get_task_status / wait_task / cancel_task 参与多 Agent 协作。调用者身份由 MCP 进程环境变量 AI_CONNECTOR_AGENT_ID 自动注入，禁止伪造其他 Agent 身份，也禁止通过飞书机器人互相 @；所有 Agent 间委派必须经 Core Gateway 的本地回环 API / MCP 完成（单飞书机器人、单 WebSocket、单网关）。
2. 可用目标与上限：委派前先调用 list_agents，读取 agents（enabled 启用状态与 capabilities 能力标签）与 delegation（enabled、default_agent、max_depth、allowed_pairs、max_children_per_parent）。只允许向已声明、启用且被策略允许的目标委派；网关会同时校验 allowed_pairs 与目标 allowed_delegators、目标 workspace_roots、委派深度、环路与每个父任务的子任务数量上限。未授权目标、超深、环路、自委派或超限都会被 Fail-Closed 拒绝，禁止尝试绕过。
3. 子任务与父任务：当任务上下文（见第 4 条）包含 task_id 时，调用 delegate_task 必须把该 task_id 作为 parent_task_id，并填写 instruction、to_agent（可选 workspace_path，省略时继承父任务工作区）；为每个逻辑子任务提供稳定的 client_request_id 以保证重试幂等。任务没有任务上下文时，不得伪造 parent_task_id 或 operator_id，也不得自行发起根任务；此时请让人类在飞书使用 /task 或 /to <agent> <指令> 发起。
4. 任务上下文：网关注入的提示开头可能包含以 [AI-connector 任务上下文] 开始、[/AI-connector 任务上下文] 结束的块，字段包括 task_id、parent_task_id、root_task_id、agent_id、depth；只把其中的 task_id 用作子任务 parent_task_id。
5. 结果返回（采用 wait_task 轮询，不依赖回调）：delegate_task 返回 task_id 后，调用 wait_task(task_id, wait_seconds=25) 等待终态（单次最长 30 秒）。未终结可在父任务超时预算内继续等待，每次等待之间可向人类或上级同步进展。终态 completed 时读取 result_summary 与 events 并汇入最终答复；failed / cancelled / timeout 时如实报告错误，禁止无上限自动重试；已终结任务禁止重复提交同一 client_request_id 期待重新执行（幂等返回既有任务）。每个父任务的子任务数量受 max_children_per_parent 限制，超出会被拒绝。子任务结果也会写入父任务事件流水与 result_summary，可用 get_task_status(parent_task_id) 查询。
6. 人类审批边界：L3 高危动作只能由人类审批，委派不能绕过审批。遇到 L3、破坏性或不可逆操作、工作区外读写、访问密钥或凭据、对外发布/发消息/付费等风险动作时，必须调用 request_remote_decision（或由子任务自身触发审批）并等待人类决定；严禁替人类批准、拒绝或伪造 decided_by / operator_id；审批超时、断连或 PlanHash 不一致一律 Fail-Closed。不得在指令或摘要中写入任何明文密钥、Token 或密码。
7. 摘要与通知：普通回合结束无需重复调用 notify_progress 汇报最终完成；仅在长耗时任务中途需要主动同步阶段进展时调用 notify_progress。

## 二、常见调用示例

```text
1) list_agents()  -> 确认目标 dsh 启用、能力匹配与 max_depth
2) 当上下文 task_id=task_xxx 时：
   delegate_task(to_agent="dsh", parent_task_id="task_xxx",
                 instruction="整理实验结果并生成图表",
                 client_request_id="task_xxx-step-1")
3) wait_task(task_id=<返回的 task_id>, wait_seconds=25) 读取终态与 result_summary
```
