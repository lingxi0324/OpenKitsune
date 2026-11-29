"""Assistant-message persistence payload assembly for the chat stream.

Extracted from ``_stream_chat`` so the "what text do we store, with which
metadata" rules can be tested without an HTTP stream or a SessionManager. The
functions here are pure: no registry, no session writes, no agent calls.
"""

from __future__ import annotations

from typing import Any


def resolve_assistant_text(
    *,
    full_reply: str,
    chain_reply: str,
    ask_user_question: str | None,
    ask_user_options: list[dict[str, Any]] | None,
    ask_user_questions: list[dict[str, Any]] | None,
    task_cancelled: bool,
) -> str:
    """Pick the text persisted for this assistant turn.

    ask_user turns persist the composed question so the next LLM round sees the
    full confirmation context. A cancelled turn that produced no text is stored
    as a visible placeholder rather than silence.
    """
    if ask_user_question or ask_user_questions:
        parts: list[str] = []
        if ask_user_question:
            parts.append(ask_user_question)
        if ask_user_questions:
            for q in ask_user_questions:
                q_prompt = q.get("prompt", "")
                q_opts = q.get("options", [])
                if q_prompt:
                    parts.append(f"\n{q_prompt}")
                if q_opts:
                    for o in q_opts:
                        parts.append(f"  - {o.get('id', '')}: {o.get('label', '')}")
        elif ask_user_options:
            parts.append("\n选项：")
            for o in ask_user_options:
                parts.append(f"  - {o.get('id', '')}: {o.get('label', '')}")
        ask_text = "\n".join(parts)
        text = ask_text if ask_text.strip() else (full_reply or chain_reply)
    else:
        text = full_reply or chain_reply
    if not text and task_cancelled:
        text = "[任务已取消]"
    return text


def build_assistant_message_meta(
    *,
    chain_summary: Any,
    chain_timeline: Any,
    tool_summary: str | None,
    artifacts: list[dict[str, Any]],
    sources: list[dict[str, Any]],
    mcp_calls: list[dict[str, Any]],
    usage: dict[str, Any] | None,
    completion_actions: list[dict[str, Any]] | None,
    ask_user_question: str | None,
    ask_user_options: list[dict[str, Any]] | None,
    ask_user_questions: list[dict[str, Any]] | None,
    agent_errored: bool,
    agent_error_msg: str | None,
) -> dict[str, Any]:
    """Build the metadata dict stored alongside the assistant message.

    Only non-empty fields are written so old sessions stay byte-identical for
    turns that carry no extra structure.
    """
    meta: dict[str, Any] = {}
    if chain_summary:
        meta["chain_summary"] = chain_summary
    if chain_timeline:
        meta["chain_timeline"] = chain_timeline
    if tool_summary:
        meta["tool_summary"] = tool_summary
    if artifacts:
        meta["artifacts"] = artifacts
    if sources:
        meta["sources"] = sources
    if mcp_calls:
        meta["mcp_calls"] = mcp_calls
    if usage and (usage.get("input_tokens") or usage.get("output_tokens")):
        meta["usage"] = usage
    if completion_actions:
        meta["completion_actions"] = completion_actions
    if ask_user_question:
        ask_user_data: dict[str, Any] = {"question": ask_user_question}
        if ask_user_options:
            ask_user_data["options"] = ask_user_options
        if ask_user_questions:
            ask_user_data["questions"] = ask_user_questions
        meta["ask_user"] = ask_user_data
    if agent_errored:
        meta["is_truncated"] = True
        meta["truncation_reason"] = "mid_stream_failure"
        meta["stream_error"] = agent_error_msg
    return meta
