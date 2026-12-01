"""Regression tests for the "task stops mid-way" fixes.

Covers:
* ``_is_in_progress_promise`` must inspect the tail of long progress reports.
* ``view_switch_review`` must work with both brain signatures (``prompt`` and
  ``messages``).
* ``read_file`` must turn a missing file into an actionable tool result instead
  of raising and logging a server-side traceback.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from openkitsune.evolution.view_switch_review import _call_lightweight
from openkitsune.tools.handlers.filesystem import FilesystemHandler

# ── in-progress promise detection ──────────────────────────────────


def test_in_progress_promise_detected_after_long_progress_report() -> None:
    from openkitsune.core._reasoning_runtime import ReasoningEngine

    completed_steps = "\n".join(
        f">{' ' * 40}步骤 {i} 已完成，已读取文件 {i}.md" for i in range(1, 12)
    )
    text = f"{completed_steps}\n找到了关键文件路径，现在读取需要修正的4个文件："
    assert len(text) > 500
    assert ReasoningEngine._is_in_progress_promise(text) is True


def test_completed_long_report_is_not_an_in_progress_promise() -> None:
    from openkitsune.core._reasoning_runtime import ReasoningEngine

    text = "\n".join(f"步骤 {i} 已完成，结果已写入 output-{i}.md" for i in range(1, 30))
    assert len(text) > 500
    assert ReasoningEngine._is_in_progress_promise(text) is False


def test_short_promise_still_detected() -> None:
    from openkitsune.core._reasoning_runtime import ReasoningEngine

    assert ReasoningEngine._is_in_progress_promise("正在生成报告，请稍候") is True


def test_real_session_promise_phrasing_is_detected() -> None:
    """Two exact replies from the reported session must not be treated as final."""
    from openkitsune.core._reasoning_runtime import ReasoningEngine

    first = (
        "好的，郎君。我立即接续上次的任务——修正4个文件，"
        "基于河图生成数·脏腑配属根本论。\n\n先读取需要修正的4个文件，确认当前内容。"
    )
    second = "好的，郎君。我先找到刚才计划要修正的4个文件，然后读取它们的内容。"
    assert ReasoningEngine._is_in_progress_promise(first) is True
    assert ReasoningEngine._is_in_progress_promise(second) is True


def test_comma_joined_plan_sentence_is_detected() -> None:
    """2026-11-30 22:35 会话的终稿只有「先拉架构全景，再看具体痛点。」。

    旧实现的两套正则同时漏判：``先…再…`` 模板不允许中间出现逗号，动作词表
    也没有「拉 / 看」。结果复核判 INCOMPLETE 后连一次救援轮都没有触发，
    任务直接在半句计划上终局。
    """
    from openkitsune.core._reasoning_runtime import ReasoningEngine
    from openkitsune.core.response_handler import has_trailing_continue_intent

    text = "先拉架构全景，再看具体痛点。"
    assert ReasoningEngine._is_in_progress_promise(text) is True
    assert has_trailing_continue_intent(text) is True


# ── view-switch lightweight call compatibility ────────────────────


class _RuntimeOnlyBrain:
    """Mimics ``core._brain_runtime.Brain`` (single prompt, no messages=)."""

    def __init__(self) -> None:
        self.kwargs: dict = {}

    async def think_lightweight(
        self,
        prompt: str,
        system: str | None = None,
        max_tokens: int = 2048,
    ):
        self.kwargs = {"prompt": prompt, "system": system, "max_tokens": max_tokens}
        return SimpleNamespace(content="ok")


class _ProtocolBrain:
    """Mimics ``agent.brain.Brain`` (SupervisorBrain protocol surface)."""

    def __init__(self) -> None:
        self.kwargs: dict = {}

    async def think_lightweight(
        self,
        prompt: str | None = None,
        *,
        system: str = "",
        messages: list[dict] | None = None,
        max_tokens: int | None = None,
        temperature: float = 0.0,
        **kwargs,
    ):
        self.kwargs = {
            "prompt": prompt,
            "system": system,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        return SimpleNamespace(content="ok")


async def test_call_lightweight_adapts_to_runtime_brain_signature() -> None:
    brain = _RuntimeOnlyBrain()
    resp = await _call_lightweight(
        brain,
        system="sys",
        prompt="review this",
        max_tokens=64,
        temperature=0.2,
    )
    assert resp.content == "ok"
    assert brain.kwargs == {"prompt": "review this", "system": "sys", "max_tokens": 64}


async def test_call_lightweight_uses_messages_for_protocol_brain() -> None:
    brain = _ProtocolBrain()
    await _call_lightweight(
        brain,
        system="sys",
        prompt="review this",
        max_tokens=64,
        temperature=0.2,
    )
    assert brain.kwargs["messages"] == [{"role": "user", "content": "review this"}]
    assert brain.kwargs["temperature"] == 0.2


# ── read_file missing file ────────────────────────────────────────


class _MissingFileTool:
    def _resolve_path(self, path: str) -> Path:
        return Path(path)

    async def read(self, path: str) -> str:
        raise FileNotFoundError(path)


async def test_read_file_missing_returns_actionable_message(monkeypatch) -> None:
    agent = SimpleNamespace(file_tool=_MissingFileTool())
    handler = FilesystemHandler(agent)  # type: ignore[arg-type]
    monkeypatch.setattr(handler, "_guard_path_boundary", lambda *a, **k: None)
    monkeypatch.setattr(handler, "_get_fix_policy", lambda: None)

    result = await handler._read_file({"path": "docs/does-not-exist.md"})

    assert "文件不存在" in result
    assert "glob" in result
    assert "不要重复读取同一路径" in result


# ── local model-manager admission control ─────────────────────────


def test_admission_rejected_retry_delay_backs_off_exponentially() -> None:
    from openkitsune.llm.client import LLMClient
    from openkitsune.llm.types import LLMError

    client = LLMClient.__new__(LLMClient)
    error = LLMError(
        "upstream non-stream error status=503",
        status_code=503,
        raw_body='{"error":{"message":"Agent 类型 default 并发数已达上限","type":"admission_rejected"}}',
        retry_after_seconds=1,
    )

    assert client._get_retry_delay(1, error) == 1.0
    assert client._get_retry_delay(2, error) == 2.0
    assert client._get_retry_delay(4, error) == 8.0
    assert client._get_retry_delay(5, error) == 8.0


def test_regular_503_still_honors_upstream_retry_after() -> None:
    from openkitsune.llm.client import LLMClient
    from openkitsune.llm.types import LLMError

    client = LLMClient.__new__(LLMClient)
    error = LLMError("model loading", status_code=503, retry_after_seconds=3)

    assert client._get_retry_delay(1, error) == 3.0


# ── StallGuard 端到端：进行中承诺强制继续（20:15 会话断开模式）──────


async def test_stallguard_force_continue_on_in_progress_promise() -> None:
    """端到端钉死 20:15 会话的断开模式：

    final_answer 文本停在"立即接续…/先读取…"进行中承诺上、整轮零工具调用时，
    _handle_final_answer 必须返回 (working_messages, ...) 继续循环并注入
    "[系统] 你刚才只是预告了后续动作…" 提示，而不是把文本当最终答复直接收尾。
    """
    from openkitsune.core._reasoning_runtime import Decision, DecisionType, ReasoningEngine

    engine = ReasoningEngine.__new__(ReasoningEngine)
    text = (
        "好的，郎君。我立即接续上次的任务——修正4个文件，"
        "基于河图生成数·脏腑配属根本论。\n\n"
        "先读取需要修正的4个文件，确认当前内容。"
    )
    decision = Decision(
        type=DecisionType.FINAL_ANSWER,
        text_content=text,
        assistant_content=[{"type": "text", "text": text}],
        thinking_content="",
    )
    working_messages: list[dict] = [{"role": "user", "content": "继续刚才的任务"}]
    original_messages = list(working_messages)

    result = await engine._handle_final_answer(
        decision=decision,
        working_messages=working_messages,
        original_messages=original_messages,
        tools_executed_in_task=False,
        executed_tool_names=[],
        delivery_receipts=[],
        all_tool_results=None,
        no_tool_call_count=0,
        verify_incomplete_count=0,
        no_confirmation_text_count=0,
        max_no_tool_retries=1,
        max_verify_retries=2,
        max_confirmation_text_retries=2,
        base_force_retries=0,
        conversation_id=None,
        supervisor_intervened=False,
        tool_evidence_required=False,
        mode="agent",
        final_response_candidates=None,
    )

    # tuple = 需要继续循环；str = 被当作最终答复收尾（旧 bug 行为）
    assert isinstance(result, tuple), f"应强制继续循环，实际直接收尾: {result!r}"
    joined = "\n".join(
        m.get("content", "") for m in working_messages if isinstance(m.get("content"), str)
    )
    assert "预告了后续动作" in joined
    assert "没有调用任何工具" in joined
    assert result[1] == 1  # no_tool_call_count 已递增


async def test_stallguard_exhausted_returns_explicit_pending_notice() -> None:
    """重试预算耗尽时返回明确的未执行提示，而不是假装任务已完成。"""
    from openkitsune.core._reasoning_runtime import Decision, DecisionType, ReasoningEngine

    engine = ReasoningEngine.__new__(ReasoningEngine)
    text = "接下来修改文件，先读取它。"
    decision = Decision(
        type=DecisionType.FINAL_ANSWER,
        text_content=text,
        assistant_content=[{"type": "text", "text": text}],
        thinking_content="",
    )
    working_messages: list[dict] = [{"role": "user", "content": "继续"}]

    result = await engine._handle_final_answer(
        decision=decision,
        working_messages=working_messages,
        original_messages=list(working_messages),
        tools_executed_in_task=False,
        executed_tool_names=[],
        delivery_receipts=[],
        all_tool_results=None,
        no_tool_call_count=1,  # 预算 max(1, 1) 已用尽
        verify_incomplete_count=0,
        no_confirmation_text_count=0,
        max_no_tool_retries=1,
        max_verify_retries=2,
        max_confirmation_text_retries=2,
        base_force_retries=0,
        conversation_id=None,
        supervisor_intervened=False,
        tool_evidence_required=False,
        mode="agent",
        final_response_candidates=None,
    )
    assert isinstance(result, str)
    assert "还没有真正执行" in result
