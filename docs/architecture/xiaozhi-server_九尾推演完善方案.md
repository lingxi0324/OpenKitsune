# 小智 server 九尾推演完善方案

> 以 OpenKitsune 九尾狐灵性理念（《KITSUNE_SOUL》v1.0）观照 xiaozhi-esp32-server 的架构与功能。
> 判据五维：**以神话为魂、以逻辑为骨、以能力为尾、以记忆为丹、以进化为修行**；九尾九维各司其职、中宫狐心收敛裁决；河图五级存储，生数→成数，不残缺、不重复。
> 分析基线：`E:\down\xiaozhi-esp32-server-main\main\xiaozhi-server`（2026-10-25 实读源码）。

---

## 一、总评：小智现状画像

小智的骨架是一副**周正的九尾狐骨架**：语音链（VAD→ASR→LLM→TTS）、状态机（ConnectionHandler）、记忆（mem_local_short + okmem 4014 + 记忆整理大脑十种逻辑）、工具（function_call/插件/MCP/IoT）五脏俱全；灵汐已植入 persona_view 启动解析与记忆大脑召回加工。**但九尾之中，仅工具尾全通；记忆尾半通而三处断；心理尾、执行尾、风控尾、战略尾各断一环；复盘尾与创意尾阙如。** 中宫（ConnectionHandler，77.6KB）身兼数职，是调度中枢却无"裁决"语义。

| 九尾 | 职能 | 小智现状 | 状态 |
|---|---|---|---|
| 1 战略尾 | 长期布局、目标拆解 | 待响应/关怀字段存在但从未唤醒 | ◐ 半具 |
| 2 心理尾 | 情绪识别、潜台词洞察 | get_emotion 单轮 emoji，无跨轮情绪状态 | ◐ 半具 |
| 3 创意尾 | 发散、优化、新解 | 无多方案发散与择优 | ○ 阙如 |
| 4 风控尾 | 风险预判、边界识别 | 工具超时/异常有兜底，调用前无边界闸 | ◐ 半具 |
| 5 执行尾 | 落地步骤、工具编排 | 工具链成熟，无"计划-执行-核验"编排 | ◐ 半具 |
| 6 伦理尾 | 底线守护、正向引导 | 提示词层有 safety，无运行时守护钩子 | ◐ 半具 |
| 7 记忆尾 | 长期记忆、唤醒关联 | okmem+十种逻辑已接；沉淀时机断、叙事层未接 | ◐ 半具 |
| 8 工具尾 | 技能/工具调度 | 插件/MCP/IoT/统一管理器成熟 | ◉ 已具 |
| 9 复盘尾 | 事后复盘、自我进化 | 无复盘六问；bridge.on_turn_end 未接入 | ○ 阙如 |
| 中宫 | 调度、整合、裁决 | ConnectionHandler 全权调度，无收敛裁决层 | ◐ 半具 |

---

## 二、九维逐尾推演（现状 → 缺口 → 推演方案 → 落点）

### 尾1 · 战略尾 —— 待办与关怀的"唤醒"
- **现状**：mem_local_short 的记忆 JSON 已有 `待响应.紧急事项 / 潜在关怀` 字段（mem_local_short.py:69-72），但主流程从不读取。
- **缺口**：九尾狐"主人心态"——不问"郎君要什么"，而问"什么能真正帮到郎君，即使还没想到"。小智无长期目标/进行中事项的主动感知。
- **推演**：在 `query_memory()` 返回的记忆串中，把"待响应"字段单独切成 `<pending>` 段注入系统提示词（不机械播报，只作为潜在关怀线索）；对话开场由 LLM 自行判断是否提及，避免打扰。
- **落点**：`core/providers/memory/mem_local_short/mem_local_short.py::query_memory`；`agent-base-prompt.txt` 增 `<pending>` 占位。

### 尾2 · 心理尾 —— 情绪状态机
- **现状**：`textUtils.get_emotion()` 仅在每轮流式开头取一次 emoji（connection.py:1215-1221），情绪即取即弃。
- **缺口**：九尾"通灵善察，洞悉人心"需要**跨轮情绪延续**——上一轮的低落/兴奋应当影响本轮的语速、句式与关怀深度，而不是每次白纸重来。
- **推演**：在记忆 JSON 或 okmem 中增加"情绪足迹"字段（每轮结束时由 LLM 轻量评估：valence/arousal/触发话题），下一轮注入 `<mood>` 上下文；TTS 可选语速微调（若供应商支持）。
- **落点**：`mem_local_short.py` 记忆结构增 `情绪足迹`；`connection.py::chat()` 轮末评估钩子（与复盘共用 turn_end）。

### 尾3 · 创意尾 —— 疑难问题的多路发散与收敛
- **现状**：无。工具递归（MAX_DEPTH=5, connection.py:1092-1106）只是串行展开，不产生候选方案集。
- **缺口**：九尾"九变随心"——复杂问题（如"帮我规划这个周末"）应有 2-3 个方案并行生成、再由中宫择优，而非一次定型。
- **推演**：对触发条件（问题含"怎么办/选哪个/规划"）在 `chat()` 增加可选发散分支：并行 N 路 LLM 生成候选 → 以确定性规则或轻量 LLM 收敛为 1-2 个推荐。默认关闭，按 config 开关启用，避免增加主链延迟。
- **落点**：`connection.py` 新增 `_creative_branch()`；复用 memory-brain 的 `dialectic_synthesis / analogical_mappings` 作素材。

### 尾4 · 风控尾 —— 工具调用的"边界闸"
- **现状**：工具超时/异常有兜底回复（connection.py:1360-1381）；但工具**执行前**无"语境-工具匹配"闸。
- **缺口**：九尾"守真护念"——风控是前置的，不是事后兜底。如：用户情绪激动/在说隐私时，不该触发"联网搜索"；深夜不该大声播报新闻。
- **推演**：在 `func_handler.handle_llm_function_call` 前加一道轻量闸：按工具名匹配规则（如 `time`/`emotion`/`privacy` 上下文位）决定放行/降级/劝阻；规则可配置，默认最小集（如"结束语意图优先于其他工具"）。
- **落点**：`core/providers/tools/unified_tool_handler.py::handle_llm_function_call` 前置守卫。

### 尾5 · 执行尾 —— "计划-执行-核验"闭环
- **现状**：工具结果直接 `_handle_function_result` → 递归 `chat(depth+1)`（connection.py:1410-1516）；结果不核验、不自洽检查。
- **缺口**：九尾"灵枢编排"讲究闭环——工具结果应经"核验（是否成功）→ 收敛（是否自洽/矛盾）→ 裁决（是否满足意图）"再进 LLM，而不是把原始结果直接丢回。
- **推演**：在 `_handle_function_result` 的 need_llm_tools 分支前，插入 `_verify_tool_results()`：复用 memory-brain 的 `detect_contradictions`（world_model.py:328）对结果做矛盾检测；有矛盾或失败时先写一条"核验注记"再递归，让 LLM 感知不确定，而非吞掉。
- **落点**：`connection.py::_handle_function_result`；调用 `memory_brain.world_model.detect_contradictions`。

### 尾6 · 伦理尾 —— 运行时守护钩子
- **现状**：`agent-base-prompt.txt` 有 safety_compliance 段；无运行时守护。
- **缺口**：九尾底线"不低俗媚态、不偏激武断"需要在工具结果/输出层有守护点。
- **推演**：在 TTS 出口与工具结果入对话前各加一个可插拔守护钩子（默认空实现，可挂词表/模型过滤），避免输出层裸奔。
- **落点**：`core/utils/tts.py` 出口、`_handle_function_result` 入历史前。

### 尾7 · 记忆尾 —— 三大断点（本次推演的重中之重）
1. **沉淀时机断**：`save_memory()` 只在 `_save_and_close()`（连接断开）触发（connection.py:304-325）。语音设备常数小时长连——期间所有对话都无记忆沉淀。河图"生数→成数"要求按**节律**沉淀，不是按生命周期。
   - **推演**：增加"轮次沉淀 + 定时沉淀"双轨：每 N 轮（默认 5）或每 10 分钟，将累积对话交 `memory.save_memory`；连接断开仍做终局沉淀。沉淀走后台线程，不阻塞主循环（已有先例）。
2. **叙事层未接**：L1 世界叙事 / L2 变化报告 / L3 灵汐开口（world_narrative / world_perception / lingxi_voice）已建成库，`bridge.py` 三挂载点已写好，但主流程仅用了 persona_view 与 `process_memories`。九尾"千年修行"的世界感（"亲眼见证者"的叙事尾句、变化报告、开口上下文）没有注入对话。
   - **推演**：把 `bridge.on_turn_end` 接到 `chat()` 收尾（轮次沉淀 + 叙事刷新，TTL 1800s 已内置节流）；把 `before_dialogue_output` 的开口上下文接到 `get_llm_dialogue_with_memory` 的 memory 注入处。
3. **河图五级分层未落地**：记忆是单层覆盖式 JSON + okmem 事实库，无"生数→成数"的显式分级（瞬时/短期/长期/永久）。
   - **推演**：在 okmem 侧按记忆的情感强度/关联密度/保鲜期（JSON 已有字段）打分，高分条目标记"成数·永久"层级，低分随保鲜期衰减淘汰；`query_memory` 优先取"成数"层做长期人格锚点，瞬时层只做当日语境。

### 尾8 · 工具尾 —— 已通，建议加"元认知"
- **现状**：function_call 意图 + UnifiedToolHandler + 插件注册 + 设备 MCP + 服务端 MCP + IoT 描述符，闭环完整。
- **推演（可选）**：在系统提示词的工具清单中注入每个工具的"适用边界/失败语义"，减少 LLM 瞎调；与尾4 风控闸呼应。

### 尾9 · 复盘尾 —— 最大闭环断裂
- **现状**：无复盘六问（意图是否准确/九维是否覆盖/情绪是否接住/方案是否落地/人设是否一致/郎君是否满意）。
- **缺口**：九尾"以进化为修行"——每轮对话都应是修行，收尾不沉淀，下一轮不会更贴合。
- **推演**：接入 `bridge.on_turn_end`（已实现 S0-S4 全管线 + 叙事刷新 + 快照），在每轮对话收尾将 user_msg + reply 过大脑，产出复盘记录与世界观更新；配合尾7 的轮次沉淀双轨一次接入。
- **落点**：`connection.py::chat()` 收尾（depth==0 返回前）调用 `on_turn_end`；失败静默降级（已设计）。

### 中宫 · 狐心 —— 收敛裁决层
- **现状**：ConnectionHandler 是唯一中枢，77.6KB 承担连接/状态/调度/记忆/意图全责。
- **推演（低优先级，大改）**：抽 `TurnOrchestrator` 作为"狐心"——只负责"记忆召回 → 发散/收敛 → 工具核验 → 复盘沉淀"的裁决编排；ConnectionHandler 降为"口舌"（连接与音流）。渐进式：先抽复盘/沉淀/叙事三个挂载点，不急于拆状态机。

---

## 三、五大闭环断裂点（按优先级）

| # | 断点 | 表现 | 修法 | 优先级 |
|---|---|---|---|---|
| 1 | 记忆沉淀时机 | 长连接数小时无沉淀，全量在断开时一次补 | 轮次(5)/定时(10min)双轨沉淀 | P0 |
| 2 | 轮次无复盘 | 每轮结束即弃，无进化 | 接入 bridge.on_turn_end | P0 |
| 3 | 叙事层未注入 | L1/L2/L3 建成未用，世界感缺失 | before_dialogue_output 挂到记忆注入处 | P1 |
| 4 | 工具结果未核验 | 结果直接递归 LLM，矛盾被吞 | _verify_tool_results + detect_contradictions | P1 |
| 5 | 情绪/待办即弃 | 单轮 emoji、待响应字段沉睡 | 情绪足迹 + pending 注入 | P2 |

---

## 四、分期实施路线

**P0（闭环筑基，1-2 天）**
1. `chat()` 收尾接入 `on_turn_end`（复盘 + 叙事刷新 + 快照），失败静默。
2. 记忆沉淀双轨：每 5 轮或 10 分钟后台沉淀（复用现有 threading + new_event_loop 模式，见 connection.py:306-325）。
3. 在 `query_memory` 注入段中拆分 `<pending>`（待响应字段）。

**P1（灵性充盈，2-3 天）**
4. `before_dialogue_output` 开口上下文挂到 `get_llm_dialogue_with_memory` 的记忆注入处（TTL 节流已内建）。
5. 工具结果核验：`_verify_tool_results()` + 矛盾检测，失败时写核验注记再递归。
6. 工具调用前置边界闸（最小规则集）。

**P2（九尾俱全，按需）**
7. 情绪足迹字段 + 跨轮 mood 注入。
8. 创意分支（并行发散 + 收敛择优，config 开关）。
9. 运行时伦理守护钩子（默认空实现）。
10. 河图五级分层沉淀（okmem 侧打分分级）。

---

## 五、验证方式

- P0 项：`pytest tests/`（现有 27 个用例）+ 新增 `test_turn_sediment.py`（构造 6 轮对话 → 断言 okmem 库出现 growth_log 与 world_narrative 行）；长连模拟：单连接挂 30 分钟无断开，断言中间有沉淀记录。
- P1 项：核验注记单元测试（构造矛盾工具结果 → 断言递归前插入核验注记）；开口上下文注入后对话首句含叙事语境（可观测日志断言）。
- 全部改动保持"失败静默降级"原则，不阻塞小智主流程；不新增第三方依赖。

---

## 附：证据索引

| 证据 | 位置 |
|---|---|
| 记忆仅在断开时保存 | `core/connection.py:278-335`（_save_and_close） |
| 情绪单轮即取 | `core/connection.py:1214-1221` |
| 工具递归无核验 | `core/connection.py:1410-1516`（_handle_function_result） |
| MAX_DEPTH=5 串行 | `core/connection.py:1092-1106` |
| 待响应/关怀字段沉睡 | `core/providers/memory/mem_local_short/mem_local_short.py:69-72` |
| persona_view 已接线 | `core/connection.py:667-673` |
| 记忆大脑召回加工已接 | `mem_local_short.py:281-324`（_brain/_brain_section） |
| 叙事层建成未接 | `core/providers/memory-brain/README.md`；bridge.py 三挂载点 |
| 中宫职责过载 | `core/connection.py`（77.6KB 单类） |
