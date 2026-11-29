"""Characterization tests for the chat SSE stream state machine.

These lock the observable wire contract (event types, ordering, error handling,
cancel persistence and resume replay) of ``_stream_chat`` and the read-only
``/api/chat/resume`` attach endpoint before either is segmented further. They
deliberately assert only what clients already depend on; they are not a spec
for new behaviour.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from openkitsune.agent.sse_replay import reset_registry_for_testing
from openkitsune.api.server import create_app


@pytest.fixture
def mock_agent():
    agent = MagicMock()
    agent.initialized = True
    agent._initialized = True
    agent.state = MagicMock()
    agent.state.has_active_task = False
    agent.state.is_task_cancelled = False
    agent.brain = MagicMock()
    agent.brain.model = "mock-model"
    agent.settings = MagicMock()
    agent.settings.max_iterations = 10
    agent.session_manager = None
    agent.build_tool_trace_summary.return_value = ""
    agent.insert_user_message = AsyncMock(return_value=True)
    # The `done` frame reflects these runtime attributes back to the client, so a
    # bare MagicMock would leak non-serializable placeholders onto the wire.
    agent._last_effective_mode = None
    agent._last_tool_policy_source = "mode_ruleset"
    agent._last_usage_summary = None
    agent._last_finalized_trace = []
    agent.reasoning_engine = SimpleNamespace(_last_react_trace=[])
    # No active TaskState: the stream only consults it to decide whether an
    # empty reply should be persisted as the "[任务已取消]" placeholder.
    agent.agent_state = None

    async def default_stream(*args, **kwargs):
        yield {"type": "text_delta", "content": "Hello"}
        yield {"type": "done"}

    agent.chat_with_session_stream = default_stream
    agent.chat_with_session = AsyncMock(return_value="Hello")
    return agent


@pytest.fixture(autouse=True)
def _fresh_sse_registry():
    """Each test starts with no buffered SSE sessions.

    The registry is a process-wide singleton; leaking sessions across tests
    would let a previous turn's ringbuffer satisfy a resume request.
    """
    reset_registry_for_testing()
    yield
    reset_registry_for_testing()


@pytest.fixture
def app(mock_agent, monkeypatch):
    from openkitsune.api.routes import chat as chat_routes
    from openkitsune.api.routes import conversation_lifecycle

    conversation_lifecycle._instance = None
    monkeypatch.setattr(chat_routes, "_chat_endpoint_names", lambda: {"mock-main"})
    monkeypatch.setattr(chat_routes, "_resolve_agent", lambda agent: agent)
    application = create_app(agent=mock_agent, shutdown_event=asyncio.Event())
    yield application
    force_exit_task = getattr(application.state, "_force_exit_task", None)
    if force_exit_task is not None:
        force_exit_task.cancel()
    conversation_lifecycle._instance = None


@pytest.fixture
async def client(app):
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as c:
        yield c


def _frames(response) -> list[dict]:
    frames: list[dict] = []
    for line in response.text.splitlines():
        if line.startswith("data: "):
            frames.append(json.loads(line[len("data: ") :]))
    return frames


def _types(frames: list[dict]) -> list[str]:
    return [str(frame.get("type")) for frame in frames]


def _frames_with_ids(response) -> list[tuple[int | None, dict]]:
    """Parse SSE frames preserving the optional ``id:`` line.

    Ringbuffer-backed events carry ``id: <seq>``; synthetic frames emitted by
    the resume tail (``resume_attached``, ``reason=task_idle`` done) do not.
    """
    frames: list[tuple[int | None, dict]] = []
    pending_id: int | None = None
    for line in response.text.splitlines():
        if line.startswith("id: "):
            pending_id = int(line[len("id: ") :])
        elif line.startswith("data: "):
            frames.append((pending_id, json.loads(line[len("data: ") :])))
            pending_id = None
    return frames


async def _post(client, conversation_id: str):
    return await client.post(
        "/api/chat",
        json={"message": "hi", "conversation_id": conversation_id},
    )


async def test_text_replace_supersedes_accumulated_deltas(client, mock_agent, monkeypatch):
    async def fake_stream(*args, **kwargs):
        yield {"type": "text_delta", "content": "Hel"}
        yield {"type": "text_delta", "content": "lo"}
        yield {"type": "text_replace", "content": "Hello world"}
        yield {"type": "done"}

    monkeypatch.setattr(mock_agent, "chat_with_session_stream", fake_stream)

    response = await _post(client, "char-text-replace")
    frames = _frames(response)
    types = _types(frames)

    assert "text_delta" in types
    assert "text_replace" in types
    assert types[-1] == "done"
    last_delta = max(i for i, name in enumerate(types) if name == "text_delta")
    assert types.index("text_replace") > last_delta
    replace_frames = [frame for frame in frames if frame.get("type") == "text_replace"]
    assert replace_frames[-1]["content"] == "Hello world"


async def test_ask_user_question_and_options_survive_the_stream(client, mock_agent, monkeypatch):
    async def fake_stream(*args, **kwargs):
        yield {
            "type": "ask_user",
            "question": "Pick one",
            "options": [{"id": "a", "label": "Alpha"}, {"id": "b", "label": "Beta"}],
        }
        yield {"type": "done"}

    monkeypatch.setattr(mock_agent, "chat_with_session_stream", fake_stream)

    response = await _post(client, "char-ask-user")
    frames = _frames(response)
    ask_frames = [frame for frame in frames if frame.get("type") == "ask_user"]

    assert len(ask_frames) == 1
    assert ask_frames[0]["question"] == "Pick one"
    assert [option["id"] for option in ask_frames[0]["options"]] == ["a", "b"]
    assert _types(frames)[-1] == "done", frames


@pytest.mark.parametrize("event_type", ["pending_approval", "plan_ready_for_approval"])
async def test_approval_markers_pass_through_without_error_frame(
    client, mock_agent, monkeypatch, event_type
):
    async def fake_stream(*args, **kwargs):
        yield {"type": event_type, "approval_id": "ap-1"}
        yield {"type": "done"}

    monkeypatch.setattr(mock_agent, "chat_with_session_stream", fake_stream)

    response = await _post(client, f"char-{event_type}")
    frames = _frames(response)
    types = _types(frames)

    assert event_type in types
    assert "error" not in types, frames
    assert types[-1] == "done", frames


async def test_agent_exception_emits_error_then_done(client, mock_agent, monkeypatch):
    async def fake_stream(*args, **kwargs):
        yield {"type": "text_delta", "content": "partial"}
        raise RuntimeError("boom after first chunk")

    monkeypatch.setattr(mock_agent, "chat_with_session_stream", fake_stream)

    response = await _post(client, "char-agent-error")
    frames = _frames(response)
    types = _types(frames)

    assert "partial" not in types
    assert "error" in types
    error_frame = next(frame for frame in frames if frame.get("type") == "error")
    assert "boom" in str(error_frame.get("message"))
    assert types[-1] == "done"


async def test_empty_reply_streams_done_without_synthetic_error(client, mock_agent, monkeypatch):
    async def fake_stream(*args, **kwargs):
        yield {"type": "done"}

    monkeypatch.setattr(mock_agent, "chat_with_session_stream", fake_stream)

    response = await _post(client, "char-empty-reply")
    frames = _frames(response)
    types = _types(frames)

    assert types == ["done"], frames


# ── cancel: what a cancelled turn persists ───────────────────────────


async def test_cancelled_turn_without_text_persists_cancel_placeholder(
    client, app, mock_agent, monkeypatch, tmp_path
):
    """A cancelled turn that produced no text saves "[任务已取消]", not silence.

    The agent reports cancellation through ``TaskState.cancelled``; the wire
    contract still ends with ``done`` (a cancel is not an error).
    """
    from openkitsune.sessions.manager import SessionManager

    conversation_id = "char-cancelled-placeholder"
    app.state.session_manager = SessionManager(storage_path=tmp_path / "sessions")
    mock_agent.agent_state = SimpleNamespace(current_task=SimpleNamespace(cancelled=True))

    async def fake_stream(*args, **kwargs):
        yield {"type": "done"}

    monkeypatch.setattr(mock_agent, "chat_with_session_stream", fake_stream)

    response = await _post(client, conversation_id)
    frames = _frames(response)

    assert _types(frames)[-1] == "done", frames
    assert "error" not in _types(frames), frames

    session = next(
        session
        for session in app.state.session_manager.list_sessions()
        if session.chat_id == conversation_id
    )
    assistant_messages = [
        message for message in session.context.messages if message.get("role") == "assistant"
    ]
    assert assistant_messages[-1]["content"] == "[任务已取消]"


# ── resume: read-only attach to the turn's ringbuffer ────────────────


async def test_resume_without_buffered_stream_returns_404(client):
    response = await client.get(
        "/api/chat/resume",
        params={"conversation_id": "char-resume-never-streamed", "since_seq": 0},
    )

    assert response.status_code == 404
    assert response.json()["error"] == "no_sse_session"


async def test_resume_replays_turn_and_closes_with_task_idle(client, mock_agent, monkeypatch):
    conversation_id = "char-resume-replay"

    async def fake_stream(*args, **kwargs):
        yield {"type": "text_delta", "content": "part1"}
        yield {"type": "text_delta", "content": "part2"}
        yield {"type": "done"}

    monkeypatch.setattr(mock_agent, "chat_with_session_stream", fake_stream)

    post = await _post(client, conversation_id)
    post_frames = _frames_with_ids(post)
    assert post_frames[-1][1]["type"] == "done"

    response = await client.get(
        "/api/chat/resume",
        params={"conversation_id": conversation_id, "since_seq": 0},
    )

    assert response.status_code == 200
    frames = _frames_with_ids(response)
    types = [payload["type"] for _, payload in frames]

    attached = next(payload for _, payload in frames if payload["type"] == "resume_attached")
    assert attached["conversation_id"] == conversation_id

    replayed = [(seq, payload) for seq, payload in frames if seq is not None]
    assert replayed, frames
    replayed_seqs = [seq for seq, _ in replayed]
    assert replayed_seqs == sorted(replayed_seqs)
    assert (
        "".join(
            payload.get("content", "") for _, payload in replayed if payload["type"] == "text_delta"
        )
        == "part1part2"
    )
    assert attached["last_seq"] == replayed_seqs[-1]

    # Once the ringbuffer has seen this turn's terminal event and the lifecycle
    # lease is idle, the tail closes with a synthetic done (no ``id:`` line).
    synthetic_done = [
        payload for seq, payload in frames if seq is None and payload["type"] == "done"
    ]
    assert synthetic_done, frames
    assert synthetic_done[-1]["reason"] == "task_idle"
    assert synthetic_done[-1]["last_seq"] == attached["last_seq"]
    assert "error" not in types, frames


async def test_resume_since_seq_skips_already_seen_events(client, mock_agent, monkeypatch):
    conversation_id = "char-resume-since-seq"

    async def fake_stream(*args, **kwargs):
        yield {"type": "text_delta", "content": "first"}
        yield {"type": "text_delta", "content": "second"}
        yield {"type": "done"}

    monkeypatch.setattr(mock_agent, "chat_with_session_stream", fake_stream)

    await _post(client, conversation_id)

    response = await client.get(
        "/api/chat/resume",
        params={"conversation_id": conversation_id, "since_seq": 1},
    )

    frames = _frames_with_ids(response)
    replayed_seqs = [seq for seq, _ in frames if seq is not None]
    assert replayed_seqs
    assert min(replayed_seqs) > 1


async def test_new_turn_floor_prevents_replaying_previous_turn(client, mock_agent, monkeypatch):
    """A second POST seals a new replay floor for the same conversation."""
    conversation_id = "char-resume-turn-floor"

    async def first_turn(*args, **kwargs):
        yield {"type": "text_delta", "content": "first-turn-answer"}
        yield {"type": "done"}

    monkeypatch.setattr(mock_agent, "chat_with_session_stream", first_turn)
    first_post = await _post(client, conversation_id)
    first_turn_max_seq = max(seq for seq, _ in _frames_with_ids(first_post) if seq is not None)

    async def second_turn(*args, **kwargs):
        yield {"type": "text_delta", "content": "second-turn-answer"}
        yield {"type": "done"}

    monkeypatch.setattr(mock_agent, "chat_with_session_stream", second_turn)
    await _post(client, conversation_id)

    response = await client.get(
        "/api/chat/resume",
        params={"conversation_id": conversation_id, "since_seq": 0},
    )

    frames = _frames_with_ids(response)
    replayed = [(seq, payload) for seq, payload in frames if seq is not None]
    assert replayed
    assert min(seq for seq, _ in replayed) > first_turn_max_seq
    assert all(
        "first-turn-answer" not in str(payload.get("content", "")) for _, payload in replayed
    )
