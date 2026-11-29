"""Turn-level usage projection for the chat ``done`` frame.

Extracted from ``_stream_chat`` so the provider-usage / context-snapshot merge
can be exercised without driving an HTTP stream. The function is pure apart
from reading runtime attributes off ``agent``, and it never raises: a broken
usage source must not take down a finished turn.
"""

from __future__ import annotations

from typing import Any

from ...core.context_stats import (
    context_snapshot_from_dict,
    get_context_snapshot,
    merge_context_snapshot_into_usage,
)


def collect_turn_usage(
    agent: Any,
    *,
    conversation_id: str,
    latest_context_snapshot: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Merge provider usage and the latest context snapshot for one turn.

    Called once per turn and reused for both the SSE ``done`` payload and the
    persisted assistant message. Missing provider usage must not be persisted
    as a real-looking zero, so an empty result stays ``None``.
    """
    usage_data: dict[str, Any] | None = None
    try:
        cached = getattr(agent, "_last_usage_summary", None)
        if cached:
            usage_data = dict(cached)
        else:
            re = getattr(agent, "reasoning_engine", None)
            trace = getattr(agent, "_last_finalized_trace", None) or (
                getattr(re, "_last_react_trace", []) if re else []
            )
            if trace:
                total_in = sum(t.get("tokens", {}).get("input", 0) for t in trace)
                total_out = sum(t.get("tokens", {}).get("output", 0) for t in trace)
                if total_in or total_out:
                    usage_estimated = any(bool(t.get("usage_estimated")) for t in trace)
                    usage_sources = {
                        str(t.get("usage_source"))
                        for t in trace
                        if str(t.get("usage_source") or "").strip()
                    }
                    usage_data = {
                        "input_tokens": total_in,
                        "output_tokens": total_out,
                        "total_tokens": total_in + total_out,
                    }
                    if usage_estimated:
                        usage_data["usage_estimated"] = True
                    else:
                        # Fix-13: 双写新字段名，前端可逐步切换。
                        usage_data["billable_input_tokens"] = total_in
                        usage_data["billable_output_tokens"] = total_out
                        usage_data["billable_total_tokens"] = total_in + total_out
                    if usage_sources:
                        usage_data["usage_source"] = (
                            "mixed" if len(usage_sources) > 1 else next(iter(usage_sources))
                        )
        snapshot = context_snapshot_from_dict(latest_context_snapshot) or get_context_snapshot(
            agent,
            conversation_id=conversation_id or None,
        )
        usage_data = merge_context_snapshot_into_usage(usage_data, snapshot)
    except Exception:
        # Preserve the pre-extraction contract: usage projection is best-effort
        # and must never surface as a stream error after the turn completed.
        pass
    return usage_data
