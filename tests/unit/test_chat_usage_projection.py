"""Unit tests for the turn-level usage projection used by the ``done`` frame."""

from __future__ import annotations

from types import SimpleNamespace

from openkitsune.api.routes.chat_usage_projection import collect_turn_usage


def _agent(**attrs):
    defaults = {
        "_last_usage_summary": None,
        "_last_finalized_trace": [],
        "reasoning_engine": None,
    }
    defaults.update(attrs)
    return SimpleNamespace(**defaults)


def test_provider_summary_is_used_verbatim_when_present():
    agent = _agent(
        _last_usage_summary={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
    )

    usage = collect_turn_usage(
        agent,
        conversation_id="conv-1",
        latest_context_snapshot=None,
    )

    assert usage == {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}


def test_finalized_trace_is_summed_and_billed_when_not_estimated():
    agent = _agent(
        _last_finalized_trace=[
            {"tokens": {"input": 3, "output": 4}, "usage_source": "provider"},
            {"tokens": {"input": 5, "output": 6}, "usage_source": "provider"},
        ],
    )

    usage = collect_turn_usage(
        agent,
        conversation_id="conv-1",
        latest_context_snapshot=None,
    )

    assert usage == {
        "input_tokens": 8,
        "output_tokens": 10,
        "total_tokens": 18,
        "billable_input_tokens": 8,
        "billable_output_tokens": 10,
        "billable_total_tokens": 18,
        "usage_source": "provider",
    }


def test_estimated_trace_marks_usage_without_billable_fields():
    agent = _agent(
        _last_finalized_trace=[
            {"tokens": {"input": 3, "output": 4}, "usage_estimated": True},
        ],
    )

    usage = collect_turn_usage(
        agent,
        conversation_id="conv-1",
        latest_context_snapshot=None,
    )

    assert usage == {
        "input_tokens": 3,
        "output_tokens": 4,
        "total_tokens": 7,
        "usage_estimated": True,
    }


def test_latest_context_snapshot_is_merged_into_usage():
    agent = _agent()

    usage = collect_turn_usage(
        agent,
        conversation_id="conv-1",
        latest_context_snapshot={
            "conversation_id": "conv-1",
            "context_tokens": 100,
            "context_limit": 1000,
            "updated_at": 1_700_000_000.0,
            "source": "stream_estimate",
        },
    )

    assert usage is not None
    assert usage["context_tokens"] == 100
    assert usage["context_limit"] == 1000
    assert usage["remaining_tokens"] == 900
    assert usage["percent"] == 10.0
    assert usage["source"] == "stream_estimate"


def test_missing_usage_stays_none_instead_of_a_zero_payload():
    usage = collect_turn_usage(
        _agent(),
        conversation_id="conv-1",
        latest_context_snapshot=None,
    )

    assert usage is None


def test_broken_usage_source_never_raises() -> None:
    class _Broken:
        @property
        def _last_usage_summary(self):
            raise RuntimeError("usage exploded")

    usage = collect_turn_usage(
        _Broken(),
        conversation_id="conv-1",
        latest_context_snapshot=None,
    )

    assert usage is None
