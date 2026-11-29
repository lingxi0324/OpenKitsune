"""Unit tests for the assistant-message persistence payload rules."""

from __future__ import annotations

from openkitsune.api.routes.chat_message_payload import (
    build_assistant_message_meta,
    resolve_assistant_text,
)


def _text(**overrides):
    kwargs = {
        "full_reply": "",
        "chain_reply": "",
        "ask_user_question": None,
        "ask_user_options": None,
        "ask_user_questions": None,
        "task_cancelled": False,
    }
    kwargs.update(overrides)
    return resolve_assistant_text(**kwargs)


def _meta(**overrides):
    kwargs = {
        "chain_summary": None,
        "chain_timeline": None,
        "tool_summary": None,
        "artifacts": [],
        "sources": [],
        "mcp_calls": [],
        "usage": None,
        "completion_actions": None,
        "ask_user_question": None,
        "ask_user_options": None,
        "ask_user_questions": None,
        "agent_errored": False,
        "agent_error_msg": None,
    }
    kwargs.update(overrides)
    return build_assistant_message_meta(**kwargs)


def test_text_replace_falls_back_to_chain_reply_when_full_reply_is_empty():
    assert _text(chain_reply="chain answer") == "chain answer"


def test_ask_user_question_wins_over_reply_text():
    assert (
        _text(
            full_reply="partial",
            ask_user_question="请选择部署方式",
            ask_user_options=[{"id": "a", "label": "蓝绿"}, {"id": "b", "label": "滚动"}],
        )
        == "请选择部署方式\n\n选项：\n  - a: 蓝绿\n  - b: 滚动"
    )


def test_ask_user_questions_render_prompts_and_options():
    text = _text(
        ask_user_questions=[
            {
                "prompt": "选择区域",
                "options": [{"id": "cn", "label": "中国"}],
            }
        ]
    )

    assert text == "\n选择区域\n  - cn: 中国"


def test_options_without_a_question_do_not_replace_the_reply():
    """Options only render as part of an ask_user question."""
    assert _text(full_reply="answer", ask_user_options=[{"id": "a", "label": "A"}]) == "answer"


def test_cancelled_empty_turn_persists_the_placeholder():
    assert _text(task_cancelled=True) == "[任务已取消]"


def test_cancelled_turn_keeps_text_it_already_produced():
    assert _text(full_reply="partial", task_cancelled=True) == "partial"


def test_meta_omits_every_empty_field():
    assert _meta() == {}


def test_meta_omits_zero_token_usage_but_keeps_real_usage():
    assert "usage" not in _meta(usage={"input_tokens": 0, "output_tokens": 0})
    assert _meta(usage={"input_tokens": 3, "output_tokens": 4})["usage"] == {
        "input_tokens": 3,
        "output_tokens": 4,
    }


def test_meta_records_stream_failure_as_truncation():
    meta = _meta(agent_errored=True, agent_error_msg="provider timeout")

    assert meta["is_truncated"] is True
    assert meta["truncation_reason"] == "mid_stream_failure"
    assert meta["stream_error"] == "provider timeout"


def test_meta_groups_ask_user_payload():
    meta = _meta(
        ask_user_question="选择方案",
        ask_user_options=[{"id": "a", "label": "A"}],
        ask_user_questions=[{"prompt": "确认?", "options": []}],
    )

    assert meta["ask_user"] == {
        "question": "选择方案",
        "options": [{"id": "a", "label": "A"}],
        "questions": [{"prompt": "确认?", "options": []}],
    }


def test_meta_keeps_collected_structures_in_order():
    artifacts = [{"artifact_type": "voice", "path": "/tmp/a.wav"}]
    sources = [{"title": "doc"}]
    calls = [{"tool": "search"}]
    actions = [{"type": "submit_feedback"}]

    meta = _meta(
        chain_summary={"steps": 2},
        chain_timeline=[{"phase": "act"}],
        tool_summary="2 tools",
        artifacts=artifacts,
        sources=sources,
        mcp_calls=calls,
        completion_actions=actions,
    )

    assert list(meta) == [
        "chain_summary",
        "chain_timeline",
        "tool_summary",
        "artifacts",
        "sources",
        "mcp_calls",
        "completion_actions",
    ]
    assert meta["artifacts"] == artifacts
    assert meta["sources"] == sources
    assert meta["mcp_calls"] == calls
    assert meta["completion_actions"] == actions
