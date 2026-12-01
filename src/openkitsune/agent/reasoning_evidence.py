"""推理编排单一门面：计划 + okmem 记忆侧证据 + 非阻塞注入。

- 计划：由内部的 :mod:`openkitsune.agent.reasoning_coop` 生成（纯规则、无 IO）。
- 证据：按计划使用的方法各查一次 okmem（同步 SQLite）。

API SSE 与 Agent 主路径（IM / 桌面 / CLI）都只从本模块取用，确保两条入口注入的
内容完全一致；``reasoning_coop`` 是内部纯规则引擎，不对生产代码暴露。
所有 IO 都集中在 ``build_reasoning_injection_async``：它把同步读取放到工作线程，
调用方只需 ``await``，不会阻塞事件循环。

依赖方向保持 ``agent → memory`` 单向；okmem 相关导入全部延迟到函数内部，
导入本模块本身不会触碰 okmem。
"""

from __future__ import annotations

import asyncio
import logging

from .reasoning_coop import (
    METHOD_BY_ID,
    ReasoningPlan,
    build_plan,
    build_reasoning_injection,
    has_reasoning_marker,
    render_plan_prompt,
)

__all__ = [
    "METHOD_BY_ID",
    "ReasoningPlan",
    "apply_reasoning_method",
    "build_plan",
    "build_reasoning_injection_async",
    "build_reasoning_injection_with_evidence",
    "has_reasoning_marker",
    "render_plan_prompt",
]

logger = logging.getLogger(__name__)


def apply_reasoning_method(method_id: str, method_name: str = "") -> str:
    """根据推理方法，从 okmem 记忆中提取对应的推理结果（10 法全覆盖）。

    命名差异：reasoning_coop 的 method_id 为 ``systems_feedback``，
    okmem world_model 侧函数名为 ``system_feedback_loops``。
    """
    try:
        from ..memory.okmem_provider import okmem_memory_db_path

        db = okmem_memory_db_path()  # 内部会确保 okmem 可导入
        from okmem import world_model as _wm

        # (标题, 提取函数)；perspective_view 返回 str，包成 list 统一处理
        _handlers: dict = {
            "abductive": ("最可能的原因/解释：", lambda: _wm.abductive_explanations(db, limit=5)),
            "causal_chain": ("因果链条分析：", lambda: _wm.analyze_causal_chain(db, limit=5)),
            "inductive": (
                "归纳出的规律/模式：",
                lambda: _wm.inductive_patterns(db, min_support=2, limit=5),
            ),
            "analogical": ("类比映射：", lambda: _wm.analogical_mappings(db, limit=5)),
            "systems_feedback": ("系统反馈回路：", lambda: _wm.system_feedback_loops(db, limit=3)),
            "first_principles": (
                "第一性原理拆解：",
                lambda: _wm.first_principles_breakdown(db, limit=5),
            ),
            "timeline": ("时间线演化：", lambda: _wm.build_timeline(db, days=30, limit=8)),
            "dialectic": ("辩证综合（正→反→合）：", lambda: _wm.dialectic_synthesis(db, limit=3)),
            "deductive": ("演绎推导：", lambda: _wm.deductive_inference(db, limit=3)),
            "perspective": ("多视角代入：", lambda: [_wm.perspective_view(db, limit=3)]),
        }
        handler = _handlers.get(method_id)
        if handler is None:
            return ""
        title, fn = handler
        result = fn()
        if not result:
            return ""
        lines = [title]
        for i, r in enumerate(result[:5], 1):
            lines.append(f"  {i}. {str(r)[:100]}")
        return "\n".join(lines)

    except Exception as e:  # noqa: BLE001 - 证据缺失不得影响对话
        logger.debug("[Reasoning] %s failed: %s", method_name or method_id, e)
        return ""


def _reasoning_evidence(plan: ReasoningPlan) -> str:
    """按计划使用的方法收集 okmem 记忆侧证据。"""
    parts: list[str] = []
    seen: set[str] = set()
    for method_id in plan.method_ids():
        if method_id in seen:
            continue
        seen.add(method_id)
        spec = METHOD_BY_ID[method_id]
        text = apply_reasoning_method(method_id, method_name=spec.name)
        if text:
            parts.append(f"[{spec.name}]\n{text}")
    return "\n".join(parts)


def build_reasoning_injection_with_evidence(user_message: str) -> str:
    """同步版本：计划 + okmem 证据。仅在非事件循环上下文（脚本/测试）直接调用。"""
    return build_reasoning_injection(user_message, evidence_fn=_reasoning_evidence)


async def build_reasoning_injection_async(user_message: str) -> str:
    """事件循环版本：同步 SQLite 读取整体放到工作线程，调用方 await 即可。

    证据提取会对计划里的每种方法各读一次 okmem（最多 10 条），直接放在协程里
    会整轮阻塞事件循环；返回内容与同步版本逐字一致。
    """
    return await asyncio.to_thread(build_reasoning_injection_with_evidence, user_message)
