# OpenKitsune 异步聊天任务模式（A 方案）实施计划

## 背景与目标

当前 Web 端聊天走 `POST /api/chat` 的 SSE 长连接：Agent 在工具循环 / 上下文压缩期间可能几十秒没有 token 输出，浏览器、反向代理或前端 300s idle 超时会把连接断开，导致「后端跑完但结果回不去」。Telegram 适配器则是「后台跑完整轮 → 一次性投递」，不受前端连接影响。

目标：为 Web 端增加一套与 TG 适配器同构的异步任务模式：

```
POST /api/chat/tasks        → 202 {task_id}（立即返回）
GET  /api/chat/tasks/{id}   → queued / running / succeeded / awaiting_action / failed / cancelled
POST /api/chat/tasks/{id}/cancel
```

前端 `ChatView` 增加一个可切换的「后台任务模式」开关，提交后 1.5s 轮询，完成后一次性渲染全文；SSE 路径完整保留并作为默认，可随时回退。

## 已确认的决策

- 范围：后端任务 API + 前端开关，保留 SSE。
- 任务存储：进程内 TTL 缓存（照搬 `turn_registry.py` 范式），不做持久化。
- 交互事件：轮询返回 `pending_action`，复用现有 `/api/pending_approvals`、`/api/chat/answer`、`/api/chat/cancel`。
- 并发：单人/小团队自用，全局并发 2（无 agent_pool 时降级为 1），会话级用 `ConversationLifecycleManager` 隔离。
- 不支持 `mode="plan"` 的异步任务（plan_ready_for_approval 只在流式路径产生），提交返回 400，前端该轮回落 SSE。

## 关键设计

### 状态机

```
queued → running → succeeded
                 → awaiting_action（有 pending_action，任务已停止，等待人工动作）
                 → failed
queued/running → cancelled
终态 → expired（TTL 到期，仅保留 300s 供最后一次轮询）
```

### 交互事件映射

| Agent 侧信号 | pending_action |
| --- | --- |
| `DeferredApprovalRequired` | `{type:"approval", approval_id, approval_url, resolve_url, message}` |
| `reasoning_engine._last_exit_reason == "ask_user"` | `{type:"ask_user", question}` |
| 同上有 confirmation store 记录 | `{type:"confirmation", question, confirmation_id}` |

`plan_ready_for_approval` 不在异步模式支持范围。

### 后台执行流程（镜像 `/api/chat/sync`）

1. 提交处理器内完成所有需要 `Request` 的步骤：`_bootstrap_working_directory`、`_ask_user_reply_context`、`_handle_pending_risk_answer`（`as_stream=False`）、`_get_agent_for_session`。
2. `lifecycle.start(conversation_id, f"chat_task_{task_id}", policy=REJECT)`，冲突直接 409 `conversation_busy`（不排队）。
3. `ChatTaskRegistry.create()` → `asyncio.create_task(_run_chat_task(...))` → 返回 202。
4. runner：拿全局 `asyncio.Semaphore` → 标记 running → 会话引导（`channel="desktop"`，与 SSE 共用 session 空间）→ 临时置 `is_unattended=True` / `defer_to_inbox` → `await to_engine(agent.chat_with_session(...))` → 分类结果 → `finally` 恢复 session 标记 + `lifecycle.finish` + 释放信号量。
5. `chat_with_session`、`agent.initialize()` 必须经 `to_engine`（生产是双事件循环）；取消走 `_cancel_running_chat_task`（与现有 `/api/chat/cancel` 一致）。

### 不能做的事

- 不要对桌面 session 调用 `apply_classification_to_session`（单向、不可降级，会让后续 SSE 安全确认永久失效）——必须 set/restore。
- 不要在 runner 里重复写 user/assistant 消息；各写一次，`DeferredApprovalRequired` 分支不写 assistant。
- 不要直接 `await agent.chat_with_session(...)`（dual-loop 下会跑错 loop）。

## 代码改动清单

### 后端

1. 新增 `src/openkitsune/api/routes/chat_tasks.py`
   - 常量：`MAX_CONCURRENT_CHAT_TASKS=2`、`TERMINAL_TTL_SECONDS=1800`、`RUNNING_STALE_SECONDS=7200`、`MAX_RECORDS=200`
   - `ChatTaskRecord`（dataclass）+ `ChatTaskRegistry`（同步方法、惰性 TTL 过期、终态淘汰、`reset_for_tests`）
   - `_pending_action_for_reply`、`_await_in_engine`、`_get_task_registry` / `_get_task_semaphore`（读 `app.state`）
   - `_run_chat_task`（镜像 `chat.py` L3875-4014 + L3907-3945 的空间上下文绑定）
   - 4 个端点：`submit_chat_task` / `get_chat_task` / `cancel_chat_task` / `list_chat_tasks`
   - 通过 `from . import chat as chat_routes` 按模块属性调用私有 helper（便于测试 monkeypatch），不要 `from .chat import _foo`
2. `src/openkitsune/api/routes/__init__.py`：import 元组加入 `chat_tasks`
3. `src/openkitsune/api/server.py`：
   - `.routes` import 元组加入 `chat_tasks`
   - `app.include_router(chat_tasks.router, tags=["对话"])`，紧跟 `chat.router`
   - `create_app` 内初始化 `app.state.chat_task_registry` / `app.state.chat_task_semaphore`
   - 可选：shutdown 时取消在跑任务

### 前端

1. `apps/setup-center/src/views/chat/utils/chatTypes.ts`：`StreamContext` 增加 `asyncTaskId`、`asyncPollAbort`
2. `apps/setup-center/src/views/ChatView.tsx`：
   - `asyncTaskMode` 状态 + localStorage 持久化 + ref + 顶栏按钮（plan 模式置灰）
   - `runAsyncChatTask`：POST 提交、1.5s 轮询、按状态渲染、`pending_action` 映射、409 复用现有 busy 处理
   - `sendMessage` 的 `try` 内插入分支（return 时仍走现有 finally 清理）
   - `handleCancelTask` 增加 task 取消分支；清理路径 abort `asyncPollAbort`
3. `src/i18n/zh.json` / `en.json`：新增异步模式文案

### 测试

1. 新增 `tests/unit/test_chat_task_registry.py`：状态流转、TTL 过期、MAX_RECORDS 淘汰、running 超时、reset
2. `tests/integration/test_api_chat.py` 追加 `TestChatTaskEndpoints`：
   - happy path（submit → poll succeeded，且 session 只有 1 user + 1 assistant）
   - cancel（poll cancelled，lifecycle 释放）
   - approval 映射
   - ask_user 映射
   - plan 模式 400
   - busy 409
   - SSE 回归（`is_unattended` 已恢复；`/api/chat` 仍返回 `text/event-stream`）
   - 空消息 / 无端点 400

## 实施步骤

1. 写 `chat_tasks.py` 的注册表与数据结构。
2. 写 `_run_chat_task`（严格对齐 sync 的 session 引导与结果分类）。
3. 写 4 个端点与错误码。
4. 接线 `routes/__init__.py`、`server.py`。
5. 写单元测试并跑通。
6. 追加集成测试并跑通。
7. 前端类型与传输分支。
8. 前端开关 / 取消 / 清理 / i18n。
9. 全量验证。

## 验证

```powershell
.venv\Scripts\python.exe -m pytest tests/unit/test_chat_task_registry.py -q
.venv\Scripts\python.exe -m pytest tests/integration/test_api_chat.py -q -k "task or sync"
.venv\Scripts\python.exe -m ruff check src/openkitsune/api/routes/chat_tasks.py src/openkitsune/api/routes/__init__.py src/openkitsune/api/server.py
.venv\Scripts\python.exe -m ruff format --check src/openkitsune/api/routes/chat_tasks.py
cd apps/setup-center
npm run build
```

手工验证（本机回环免鉴权）：

```powershell
curl.exe -s -X POST http://127.0.0.1:8000/api/chat/tasks -H "Content-Type: application/json" -d '{\"message\":\"列出当前目录\",\"conversation_id\":\"manual-async-1\"}'
curl.exe -s http://127.0.0.1:8000/api/chat/tasks/<task_id>
curl.exe -s -X POST http://127.0.0.1:8000/api/chat/tasks/<task_id>/cancel
```

端到端：在 `ChatView` 打开「后台任务模式」，发一条会触发长工具链的消息，确认提交后立即转圈、期间不断流、最终一次性出全文；再关闭开关确认 SSE 逐字输出仍正常。

## 风险与规避

1. **session 分类污染** → 临时 set/restore + 回归测试。
2. **双事件循环** → `to_engine` 包裹 `initialize` / `chat_with_session`；取消复用现网路径。
3. **消息双写** → user/assistant 各写一次，approval 分支不写 assistant。
4. **生命周期锁泄漏** → 所有退出路径 `finally` 调 `finish(generation=busy_gen)`。
5. **进程重启** → 轮询 404，前端提示重新发送；结果已写入会话历史，刷新可见。
6. **plan 模式** → 明确 400 + 前端回落 SSE，避免静默丢审批事件。
