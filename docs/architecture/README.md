# Architecture

OpenKitsune 运行时架构文档索引。入口、编排、运行时、能力、记忆与平台支撑的完整分层见
[架构与流程思维导图](openkitsune-mindmap/openkitsune-mindmap.html)。

## 运行时

| 文档 | 内容 |
|------|------|
| [startup_readiness.md](startup_readiness.md) | 启动顺序、readiness 状态机与 `chat_ready` 门控 |
| [context-continuity.md](context-continuity.md) | 压缩检查点、上下文 epoch、工具输出冷存与工作区快照 |
| [context-compression-safety.md](context-compression-safety.md) | 压缩安全不变量、失败处理与恢复 |
| [durable-model-context.md](durable-model-context.md) | 持久化模型上下文设计 |
| [prompt-caching.md](prompt-caching.md) | 提示词缓存与用量核算 |
| [conversation_concurrency.md](conversation_concurrency.md) | 会话并发、取消与任务隔离 |

## 设计与规范

| 文档 | 内容 |
|------|------|
| [ADR 目录](../adr/) | 架构决策记录，含 Agent 架构与分层约束 |
| [S5-B 实施检查清单](s5b_checklist.md) | 会话并发与中断相关实施检查项 |
| [流程规则整改 v2.0](流程规则整改-v2.md) | 思维与任务流程规则整改版 |
| [河洛映射技术整改规范](Agent系统河洛映射技术整改规范V1.html) | 技术整改规范（HTML） |

## 维护约定

- 新增运行时机制时，同步更新本索引与对应文档，避免 `docs/README.md` 出现死链。
- 过程性报告放入 `docs/analysis/`，不要把一次性草稿留在仓库根目录。
