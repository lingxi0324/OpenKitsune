import asyncio
from unittest.mock import AsyncMock, MagicMock

from openkitsune.agent.reasoning import ReasoningEngine


def _make_engine(executor) -> ReasoningEngine:
    return ReasoningEngine(
        brain=None,
        tool_executor=executor,
        context_manager=None,
        response_handler=None,
        agent_state=None,
    )


def _make_executor(safe_names: set[str]) -> MagicMock:
    executor = MagicMock()
    executor.parallel_enabled.return_value = True
    executor.canonicalize_tool_name.side_effect = lambda name: name
    executor.is_concurrency_safe.side_effect = lambda name, args=None: name in safe_names
    return executor


def _calls(*paths: str) -> list[dict]:
    return [
        {"id": f"call_{i}", "name": "read_file", "input": {"path": path}}
        for i, path in enumerate(paths)
    ]


def _plan(engine, tool_calls):
    return engine._parallel_readonly_plan(
        tool_calls,
        state=None,
        allowed_tool_names=None,
        effective_mode="agent",
        tool_call_counter={},
        tool_name_counter={},
        max_same_tool_per_task=0,
    )


def test_plan_selects_whitelisted_readonly_batch():
    engine = _make_engine(_make_executor({"read_file"}))

    plan = _plan(engine, _calls("a.txt", "b.txt"))

    assert plan is not None
    assert [item["name"] for item in plan] == ["read_file", "read_file"]
    assert [item["id"] for item in plan] == ["call_0", "call_1"]


def test_plan_falls_back_when_batch_contains_side_effect_tool():
    engine = _make_engine(_make_executor({"read_file"}))
    tool_calls = _calls("a.txt") + [
        {"id": "call_w", "name": "write_file", "input": {"path": "a.txt", "content": "x"}}
    ]

    assert _plan(engine, tool_calls) is None


def test_plan_falls_back_for_single_call():
    engine = _make_engine(_make_executor({"read_file"}))

    assert _plan(engine, _calls("a.txt")) is None


async def test_group_executes_concurrently_and_preserves_order():
    executor = _make_executor({"read_file"})
    active = 0
    peak = 0

    async def _run(tool_name=None, tool_input=None, policy_result=None, session_id=None):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.03)
        active -= 1
        return f"content:{tool_input['path']}", None

    executor.execute_tool_with_policy = AsyncMock(side_effect=_run)
    engine = _make_engine(executor)
    plan = _plan(engine, _calls("a.txt", "b.txt", "c.txt"))
    tool_results: list[dict] = []

    async for _evt in engine._stream_parallel_readonly_group(
        plan,
        state=None,
        conversation_id="conv-1",
        tool_call_counter={},
        tool_name_counter={},
        cancel_event=asyncio.Event(),
        non_denied_tool_names=[],
        actual_tool_calls_for_budget=[],
        tool_results_for_msg=tool_results,
        flags={},
    ):
        pass

    assert peak > 1
    assert [r["content"] for r in tool_results] == [
        "content:a.txt",
        "content:b.txt",
        "content:c.txt",
    ]
