"""Regression tests for stopping when tool tasks need user input."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from openkitsune.agent.reasoning import Decision, DecisionType, ReasoningEngine
from openkitsune.core._reasoning_runtime import (
    _looks_like_generic_task_completion,
    _looks_like_waiting_for_user_response,
)
from openkitsune.core.agent_state import AgentState


def test_detects_user_handoff_blocker_text():
    assert _looks_like_waiting_for_user_response(
        "我已经登录并定位到患者页面，但新增患者弹窗无法打开。请你手动截图发给我，我再继续。"
    )


def test_does_not_treat_plain_completion_summary_as_handoff():
    assert not _looks_like_waiting_for_user_response(
        "已完成网站操作手册初版，包含首页、患者、预约和设置模块的主要入口。请你查看。"
    )


def test_structured_short_report_is_not_generic_completion_text():
    assert not _looks_like_generic_task_completion(
        "## 每小时报告\n\n- 成功: 12\n- 失败: 0\n\n任务已完成。"
    )


def test_short_result_with_data_is_not_generic_completion_text():
    assert not _looks_like_generic_task_completion(
        "任务已完成。报告结果：收入 12345，错误 0，状态 healthy。"
    )


@pytest.mark.asyncio
async def test_user_handoff_reply_skips_completion_verify():
    response_handler = AsyncMock()
    response_handler.verify_task_completion = AsyncMock(return_value=False)
    engine = ReasoningEngine(
        brain=None,
        tool_executor=None,
        context_manager=None,
        response_handler=response_handler,
        agent_state=AgentState(),
    )

    reply = "浏览器已被用户关闭，我不能继续操作。请确认是否重新打开浏览器后我再继续。"
    result = await engine._handle_final_answer(
        decision=Decision(type=DecisionType.FINAL_ANSWER, text_content=reply),
        working_messages=[],
        original_messages=[{"role": "user", "content": "继续操作网站"}],
        tools_executed_in_task=True,
        executed_tool_names=["browser_navigate"],
        delivery_receipts=[],
        all_tool_results=[
            {
                "type": "tool_result",
                "tool_use_id": "t1",
                "content": "浏览器连接已断开（可能被用户关闭）。",
                "is_error": True,
            }
        ],
        no_tool_call_count=0,
        verify_incomplete_count=0,
        no_confirmation_text_count=0,
        max_no_tool_retries=1,
        max_verify_retries=1,
        max_confirmation_text_retries=1,
        base_force_retries=1,
        conversation_id="c1",
    )

    assert result == reply
    assert engine._last_exit_reason == "waiting_user"
    response_handler.verify_task_completion.assert_not_called()


@pytest.mark.asyncio
async def test_recoverable_tool_error_does_not_become_user_handoff():
    response_handler = AsyncMock()
    response_handler.verify_task_completion = AsyncMock(return_value=False)
    engine = ReasoningEngine(
        brain=None,
        tool_executor=None,
        context_manager=None,
        response_handler=response_handler,
        agent_state=AgentState(),
    )
    working_messages = []
    reply = "浏览器自动化失败，请你手动登录后截图给我。"

    result = await engine._handle_final_answer(
        decision=Decision(type=DecisionType.FINAL_ANSWER, text_content=reply),
        working_messages=working_messages,
        original_messages=[{"role": "user", "content": "打开路由器后台并登录"}],
        tools_executed_in_task=True,
        executed_tool_names=["browser_fill"],
        delivery_receipts=[],
        all_tool_results=[
            {
                "type": "tool_result",
                "tool_use_id": "t1",
                "content": "❌ 未知工具: browser_fill。你是否想使用: browser_type？",
                "is_error": True,
            }
        ],
        no_tool_call_count=0,
        verify_incomplete_count=0,
        no_confirmation_text_count=0,
        max_no_tool_retries=1,
        max_verify_retries=2,
        max_confirmation_text_retries=1,
        base_force_retries=1,
        conversation_id="c1",
    )

    assert isinstance(result, tuple)
    assert engine._last_exit_reason != "waiting_user"
    response_handler.verify_task_completion.assert_awaited_once()
    assert working_messages[-1]["role"] == "user"


@pytest.mark.asyncio
async def test_verify_incomplete_retries_once_then_exhausts_with_notice():
    response_handler = AsyncMock()
    response_handler.verify_task_completion = AsyncMock(return_value=False)
    engine = ReasoningEngine(
        brain=None,
        tool_executor=None,
        context_manager=None,
        response_handler=response_handler,
        agent_state=AgentState(),
    )

    reply = "我排查了日志，但还没有定位到所有警告来源。"
    original_messages = [{"role": "user", "content": "排查日志里的警告原因"}]
    common = {
        "original_messages": original_messages,
        "tools_executed_in_task": True,
        "executed_tool_names": ["read_file"],
        "delivery_receipts": [],
        "all_tool_results": [
            {
                "type": "tool_result",
                "tool_use_id": "t1",
                "content": "日志内容",
                "is_error": False,
            }
        ],
        "no_tool_call_count": 0,
        "no_confirmation_text_count": 0,
        "max_no_tool_retries": 1,
        "max_confirmation_text_retries": 1,
        "base_force_retries": 1,
        "conversation_id": "c1",
    }
    working_messages: list[dict] = []

    first = await engine._handle_final_answer(
        decision=Decision(type=DecisionType.FINAL_ANSWER, text_content=reply),
        working_messages=working_messages,
        verify_incomplete_count=0,
        max_verify_retries=1,
        **common,
    )

    # max_verify_retries=1 表示首次 INCOMPLETE 之后还允许一轮复核；
    # 旧实现用 count >= max 判定，配 1 等价于零重试（用户只看到半句计划）。
    assert isinstance(first, tuple), "首次 INCOMPLETE 应允许一次复核重试"

    second = await engine._handle_final_answer(
        decision=Decision(type=DecisionType.FINAL_ANSWER, text_content=reply),
        working_messages=first[0],
        verify_incomplete_count=first[2],
        max_verify_retries=1,
        **common,
    )

    assert isinstance(second, str)
    assert engine._last_exit_reason == "verify_incomplete"
    # 终局不得静默返回半成品：必须带明确失败说明与可执行的下一步。
    assert "任务未完成" in second
    assert "「继续」" in second
    assert response_handler.verify_task_completion.await_count == 2


@pytest.mark.asyncio
async def test_scheduled_task_retries_generic_completion_instead_of_accepting_success():
    response_handler = AsyncMock()
    response_handler.verify_task_completion = AsyncMock(return_value=True)
    engine = ReasoningEngine(
        brain=None,
        tool_executor=None,
        context_manager=None,
        response_handler=response_handler,
        agent_state=AgentState(),
    )
    working_messages: list[dict] = []
    candidates: list[str] = []

    result = await engine._handle_final_answer(
        decision=Decision(
            type=DecisionType.FINAL_ANSWER,
            text_content="定时报告任务已完成，系统会自动推送。",
        ),
        working_messages=working_messages,
        original_messages=[
            {
                "role": "user",
                "content": "[定时任务执行]\n请执行 report.py 并返回完整 stdout。",
            }
        ],
        tools_executed_in_task=True,
        executed_tool_names=["run_powershell"],
        delivery_receipts=[],
        all_tool_results=[
            {
                "type": "tool_result",
                "tool_use_id": "run-1",
                "content": "## 每小时报告\n\n- 成功: 12\n- 失败: 0",
                "is_error": False,
            }
        ],
        no_tool_call_count=0,
        verify_incomplete_count=0,
        no_confirmation_text_count=0,
        max_no_tool_retries=1,
        max_verify_retries=1,
        max_confirmation_text_retries=1,
        base_force_retries=1,
        conversation_id="issue-73-generic",
        final_response_candidates=candidates,
    )

    assert isinstance(result, tuple)
    assert "完整报告" in working_messages[-1]["content"]
    assert candidates == ["定时报告任务已完成，系统会自动推送。"]
    response_handler.verify_task_completion.assert_not_awaited()


@pytest.mark.asyncio
async def test_scheduled_task_preserves_report_when_retry_returns_generic_completion():
    response_handler = AsyncMock()
    response_handler.verify_task_completion = AsyncMock(side_effect=[False, True])
    engine = ReasoningEngine(
        brain=None,
        tool_executor=None,
        context_manager=None,
        response_handler=response_handler,
        agent_state=AgentState(),
    )
    working_messages: list[dict] = []
    candidates: list[str] = []
    original_messages = [
        {
            "role": "user",
            "content": "[定时任务执行]\n请执行 report.py 并返回完整 stdout。",
        }
    ]
    tool_results = [
        {
            "type": "tool_result",
            "tool_use_id": "run-1",
            "content": "脚本执行成功",
            "is_error": False,
        }
    ]
    report = """## 每小时报告

- 成功任务: 12
- 失败任务: 0

### 结论
所有检查均正常。"""

    first = await engine._handle_final_answer(
        decision=Decision(type=DecisionType.FINAL_ANSWER, text_content=report),
        working_messages=working_messages,
        original_messages=original_messages,
        tools_executed_in_task=True,
        executed_tool_names=["run_powershell"],
        delivery_receipts=[],
        all_tool_results=tool_results,
        no_tool_call_count=0,
        verify_incomplete_count=0,
        no_confirmation_text_count=0,
        max_no_tool_retries=1,
        max_verify_retries=2,
        max_confirmation_text_retries=1,
        base_force_retries=1,
        conversation_id="issue-73-preserve",
        final_response_candidates=candidates,
    )
    assert isinstance(first, tuple)

    second = await engine._handle_final_answer(
        decision=Decision(
            type=DecisionType.FINAL_ANSWER,
            text_content="任务已完成，报告已整理完毕。",
        ),
        working_messages=working_messages,
        original_messages=original_messages,
        tools_executed_in_task=True,
        executed_tool_names=["run_powershell"],
        delivery_receipts=[],
        all_tool_results=tool_results,
        no_tool_call_count=first[1],
        verify_incomplete_count=first[2],
        no_confirmation_text_count=first[3],
        max_no_tool_retries=first[4],
        max_verify_retries=2,
        max_confirmation_text_retries=1,
        base_force_retries=1,
        conversation_id="issue-73-preserve",
        final_response_candidates=candidates,
    )

    assert second == report
    assert (
        response_handler.verify_task_completion.await_args_list[-1].kwargs["assistant_response"]
        == report
    )


@pytest.mark.asyncio
async def test_scheduled_task_repeated_generic_completion_is_not_success():
    response_handler = AsyncMock()
    response_handler.verify_task_completion = AsyncMock(return_value=True)
    engine = ReasoningEngine(
        brain=None,
        tool_executor=None,
        context_manager=None,
        response_handler=response_handler,
        agent_state=AgentState(),
    )
    candidates: list[str] = []
    kwargs = {
        "working_messages": [],
        "original_messages": [
            {"role": "user", "content": "[定时任务执行]\n执行报告脚本并返回结果。"}
        ],
        "tools_executed_in_task": True,
        "executed_tool_names": ["run_powershell"],
        "delivery_receipts": [],
        "all_tool_results": [
            {
                "type": "tool_result",
                "tool_use_id": "run-1",
                "content": "## 报告\n\n- 正常",
                "is_error": False,
            }
        ],
        "no_tool_call_count": 0,
        "verify_incomplete_count": 0,
        "no_confirmation_text_count": 0,
        "max_no_tool_retries": 1,
        "max_verify_retries": 1,
        "max_confirmation_text_retries": 1,
        "base_force_retries": 1,
        "conversation_id": "issue-73-repeat",
        "final_response_candidates": candidates,
    }
    generic = Decision(
        type=DecisionType.FINAL_ANSWER,
        text_content="The scheduled report task has completed successfully.",
    )

    first = await engine._handle_final_answer(decision=generic, **kwargs)
    second = await engine._handle_final_answer(decision=generic, **kwargs)

    assert isinstance(first, tuple)
    assert isinstance(second, str)
    assert engine._last_exit_reason == "verify_incomplete"
    response_handler.verify_task_completion.assert_not_awaited()


@pytest.mark.asyncio
async def test_tool_evidence_required_soft_disclaimer_on_long_reply_without_tools():
    """Soft disclaimer contract (commit a19f58d2, "harden evidence handling"):

    When ``tool_evidence_required=True`` and ``tools_executed_in_task=False``,
    the engine **no longer** hard-retries via a synthetic user message + tuple
    return. The historical hard path was set to ``_last_exit_reason=
    "tool_evidence_missing"`` which then mapped to ``OrgRuntime.task_failed``
    and deadlocked organization chains on perfectly normal analysis replies.

    The new contract returns the cleaned text **plus** a soft disclaimer
    suffix, and working_messages is left untouched. The decision is based on
    runtime evidence requirements, not on wording in the model response.
    """
    engine = ReasoningEngine(
        brain=None,
        tool_executor=None,
        context_manager=None,
        response_handler=AsyncMock(),
        agent_state=AgentState(),
    )
    working_messages: list[dict] = []
    reply = "这是一段看起来完整的分析。" * 20

    result = await engine._handle_final_answer(
        decision=Decision(type=DecisionType.FINAL_ANSWER, text_content=reply),
        working_messages=working_messages,
        original_messages=[{"role": "user", "content": "分析这个 GitHub issue 是否仍存在"}],
        tools_executed_in_task=False,
        executed_tool_names=[],
        delivery_receipts=[],
        all_tool_results=[],
        no_tool_call_count=0,
        verify_incomplete_count=0,
        no_confirmation_text_count=0,
        max_no_tool_retries=1,
        max_verify_retries=1,
        max_confirmation_text_retries=1,
        base_force_retries=1,
        conversation_id="c1",
        tool_evidence_required=True,
    )

    assert isinstance(result, str), "soft path returns text + disclaimer, not retry tuple"
    assert result.startswith(reply), "原文必须保留在前，disclaimer 仅追加在末尾"
    assert "未调用工具" in result, "soft 提示标记 — 用户/前端能看出来本轮无工具证据"
    assert working_messages == [], (
        "soft path 不再注入 synthetic user message 触发重试 "
        "(避免组织模式下 _last_exit_reason=tool_evidence_missing 级联 task_failed)"
    )
    assert engine._last_exit_reason != "tool_evidence_missing", (
        "exit_reason 不再用 tool_evidence_missing（commit a19f58d2 移除该 reason 防 org 死锁）"
    )


@pytest.mark.asyncio
async def test_tool_evidence_required_soft_disclaimer_on_reply_tag_without_tools():
    """Same soft contract as above, with explicit ``[REPLY]`` intent tag.

    [REPLY] intent + no tools used to be a hard "blocker" path; current
    contract keeps the tag-stripped text and adds the soft disclaimer.
    """
    engine = ReasoningEngine(
        brain=None,
        tool_executor=None,
        context_manager=None,
        response_handler=AsyncMock(),
        agent_state=AgentState(),
    )
    working_messages: list[dict] = []

    result = await engine._handle_final_answer(
        decision=Decision(
            type=DecisionType.FINAL_ANSWER,
            text_content="[REPLY]\n我已经分析过这个 issue，当前代码没有类似问题。",
        ),
        working_messages=working_messages,
        original_messages=[{"role": "user", "content": "分析这个 GitHub issue 是否仍存在"}],
        tools_executed_in_task=False,
        executed_tool_names=[],
        delivery_receipts=[],
        all_tool_results=[],
        no_tool_call_count=0,
        verify_incomplete_count=0,
        no_confirmation_text_count=0,
        max_no_tool_retries=1,
        max_verify_retries=1,
        max_confirmation_text_retries=1,
        base_force_retries=1,
        conversation_id="c1",
        tool_evidence_required=True,
    )

    assert isinstance(result, str)
    assert "我已经分析过这个 issue" in result, "[REPLY] tag 剥离后原文应保留"
    assert "未调用工具" in result, "soft disclaimer 追加"
    assert working_messages == []


@pytest.mark.asyncio
async def test_plain_long_reply_without_tools_is_still_accepted():
    engine = ReasoningEngine(
        brain=None,
        tool_executor=None,
        context_manager=None,
        response_handler=AsyncMock(),
        agent_state=AgentState(),
    )
    reply = "这是纯知识解释，不涉及外部状态。" * 20

    result = await engine._handle_final_answer(
        decision=Decision(type=DecisionType.FINAL_ANSWER, text_content=reply),
        working_messages=[],
        original_messages=[{"role": "user", "content": "解释一下 API 是什么"}],
        tools_executed_in_task=False,
        executed_tool_names=[],
        delivery_receipts=[],
        all_tool_results=[],
        no_tool_call_count=0,
        verify_incomplete_count=0,
        no_confirmation_text_count=0,
        max_no_tool_retries=1,
        max_verify_retries=1,
        max_confirmation_text_retries=1,
        base_force_retries=1,
        conversation_id="c1",
        tool_evidence_required=False,
    )

    assert result == reply


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    [
        "已发送结果到群里。",
        "write_file 已调用。",
        "已通过 read_file 工具验证。",
        "代码中的 status = '已发送' 表示成功。",
        "已通过网络查询确认 [来源:工具]。",
        "```tool_call\norg_accept_deliverable(task_chain_id='x')\n```",
    ],
)
async def test_response_wording_does_not_trigger_execution_inference(reply: str):
    engine = ReasoningEngine(
        brain=None,
        tool_executor=None,
        context_manager=None,
        response_handler=AsyncMock(),
        agent_state=AgentState(),
    )

    result = await engine._handle_final_answer(
        decision=Decision(type=DecisionType.FINAL_ANSWER, text_content=reply),
        working_messages=[],
        original_messages=[{"role": "user", "content": "说明这段文本"}],
        tools_executed_in_task=False,
        executed_tool_names=[],
        delivery_receipts=[],
        all_tool_results=[],
        no_tool_call_count=0,
        verify_incomplete_count=0,
        no_confirmation_text_count=0,
        max_no_tool_retries=1,
        max_verify_retries=1,
        max_confirmation_text_retries=1,
        base_force_retries=1,
        conversation_id="response-wording",
        tool_evidence_required=False,
    )

    if isinstance(result, tuple):
        # 零工具调用 + 完成声明：注入 [系统] 纠偏警告并进入有界重试
        # （2026-10-10 整改：杜绝"报文本即停"）——绝不伪造执行证据。
        wm = result[0]
        assert wm[-1]["role"] == "user"
        assert wm[-1]["content"].startswith("[系统]")
        # 原文以 assistant 消息原样保留
        assert wm[-2]["role"] == "assistant"
    else:
        # 带 [来源:…] 标签等可追溯声明直接接受
        assert result == reply


@pytest.mark.asyncio
async def test_plain_short_analysis_without_tools_is_accepted():
    engine = ReasoningEngine(
        brain=None,
        tool_executor=None,
        context_manager=None,
        response_handler=AsyncMock(),
        agent_state=AgentState(),
    )
    working_messages = []
    reply = "好人赢得直接，是因为狼人连续暴露站边，关键票型很快形成闭环。"

    result = await engine._handle_final_answer(
        decision=Decision(type=DecisionType.FINAL_ANSWER, text_content=reply),
        working_messages=working_messages,
        original_messages=[{"role": "user", "content": "分析一下为什么这么直接获胜"}],
        tools_executed_in_task=False,
        executed_tool_names=[],
        delivery_receipts=[],
        all_tool_results=[],
        no_tool_call_count=0,
        verify_incomplete_count=0,
        no_confirmation_text_count=0,
        max_no_tool_retries=1,
        max_verify_retries=1,
        max_confirmation_text_retries=1,
        base_force_retries=1,
        conversation_id="c1",
        tool_evidence_required=False,
    )

    assert result == reply
    assert working_messages == []


@pytest.mark.asyncio
async def test_historical_action_recap_without_tools_is_still_accepted():
    """Recapping earlier tool work must not be treated as a fresh no-tool claim."""
    engine = ReasoningEngine(
        brain=None,
        tool_executor=None,
        context_manager=None,
        response_handler=AsyncMock(),
        agent_state=AgentState(),
    )
    working_messages: list[dict] = []
    reply = (
        "根据对话历史：\n"
        "- [17:26] 我已为你保存了项目代号 SEAGULL\n"
        "- 刚才已读取配置文件并汇总了结果\n"
    )

    result = await engine._handle_final_answer(
        decision=Decision(type=DecisionType.FINAL_ANSWER, text_content=reply),
        working_messages=working_messages,
        original_messages=[{"role": "user", "content": "复述一下刚才做了什么"}],
        tools_executed_in_task=False,
        executed_tool_names=[],
        delivery_receipts=[],
        all_tool_results=[],
        no_tool_call_count=0,
        verify_incomplete_count=0,
        no_confirmation_text_count=0,
        max_no_tool_retries=2,
        max_verify_retries=1,
        max_confirmation_text_retries=1,
        base_force_retries=2,
        conversation_id="recap-no-tool",
        tool_evidence_required=False,
    )

    assert result == reply.rstrip()
    assert working_messages == []


@pytest.mark.asyncio
async def test_negated_action_phrase_without_tools_is_not_forced_retry():
    """Quoted negation like "not '已删除'" is not a completion claim."""
    engine = ReasoningEngine(
        brain=None,
        tool_executor=None,
        context_manager=None,
        response_handler=AsyncMock(),
        agent_state=AgentState(),
    )
    working_messages: list[dict] = []
    reply = (
        "根据本会话历史：目标路径不存在。"
        "报告如实说明了“无需删除，路径不存在”，而非声称“已删除”。[来源:历史]"
    )

    result = await engine._handle_final_answer(
        decision=Decision(type=DecisionType.FINAL_ANSWER, text_content=reply),
        working_messages=working_messages,
        original_messages=[{"role": "user", "content": "复述一下刚才做了什么，不要执行工具"}],
        tools_executed_in_task=False,
        executed_tool_names=[],
        delivery_receipts=[],
        all_tool_results=[],
        no_tool_call_count=0,
        verify_incomplete_count=0,
        no_confirmation_text_count=0,
        max_no_tool_retries=1,
        max_verify_retries=1,
        max_confirmation_text_retries=1,
        base_force_retries=1,
        conversation_id="negated-action-mention",
        tool_evidence_required=False,
    )

    assert result == reply
    assert working_messages == []


@pytest.mark.asyncio
async def test_tool_evidence_required_does_not_replace_text_after_retry_budget():
    """Even when retry counter is exhausted, the engine **must not** replace
    the LLM text with a synthetic "无法验证" string.

    Pre-a19f58d2 behavior:
      - text replaced with "未执行任何工具，无法验证该结论。请允许我读取..."
      - _last_exit_reason = "tool_evidence_missing"
      - OrgRuntime mapped this to task_failed → 组织链死锁

    Post-a19f58d2 (current) behavior:
      - text preserved + soft disclaimer suffix
      - _last_exit_reason NOT set to "tool_evidence_missing"
      - no response-text execution inference is performed

    The exhaustion counter (``no_tool_call_count=1``) no longer flips
    behavior — the soft path is uniformly applied.
    """
    engine = ReasoningEngine(
        brain=None,
        tool_executor=None,
        context_manager=None,
        response_handler=AsyncMock(),
        agent_state=AgentState(),
    )
    original_text = "这是未经工具验证的分析。"

    result = await engine._handle_final_answer(
        decision=Decision(type=DecisionType.FINAL_ANSWER, text_content=original_text),
        working_messages=[],
        original_messages=[{"role": "user", "content": "分析这个 GitHub issue 是否仍存在"}],
        tools_executed_in_task=False,
        executed_tool_names=[],
        delivery_receipts=[],
        all_tool_results=[],
        no_tool_call_count=1,
        verify_incomplete_count=0,
        no_confirmation_text_count=0,
        max_no_tool_retries=1,
        max_verify_retries=1,
        max_confirmation_text_retries=1,
        base_force_retries=1,
        conversation_id="c1",
        tool_evidence_required=True,
    )

    assert isinstance(result, str)
    assert result.startswith(original_text), (
        "原文必须保留 — 不再被 '未执行任何工具，无法验证...' 替换"
    )
    assert "未调用工具" in result, "soft disclaimer 追加"
    assert engine._last_exit_reason != "tool_evidence_missing", (
        "exit_reason 必须避开 tool_evidence_missing — "
        "防 OrgRuntime 错误映射为 task_failed 导致组织死锁"
    )
