"""L3 Integration Tests: FastAPI /api/chat SSE endpoint and control routes."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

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
    agent.last_stream_kwargs = {}

    async def fake_stream(*args, **kwargs):
        agent.last_stream_kwargs = kwargs
        yield {"type": "text_delta", "content": "Hello from mock agent"}
        yield {"type": "done"}

    agent.chat_with_session_stream = fake_stream
    agent.chat_with_session = AsyncMock(return_value="Hello from mock agent")
    agent.insert_user_message = AsyncMock(return_value=True)
    return agent


@pytest.fixture
def app(mock_agent, monkeypatch):
    from openkitsune.api.routes import chat as chat_routes
    from openkitsune.api.routes import conversation_lifecycle

    conversation_lifecycle._instance = None
    monkeypatch.setattr(chat_routes, "_chat_endpoint_names", lambda: {"mock-main"})
    monkeypatch.setattr(chat_routes, "_resolve_agent", lambda agent: agent)
    app = create_app(
        agent=mock_agent,
        shutdown_event=asyncio.Event(),
    )
    yield app

    force_exit_task = getattr(app.state, "_force_exit_task", None)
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


class TestRootEndpoint:
    async def test_root_returns_status(self, client):
        resp = await client.get("/", follow_redirects=True)
        assert resp.status_code == 200


class TestHealthEndpoint:
    async def test_health_returns_ok(self, client):
        resp = await client.get("/api/health")
        assert resp.status_code == 200


class TestChatEndpoint:
    async def test_chat_returns_sse(self, client):
        resp = await client.post(
            "/api/chat",
            json={"message": "Hello", "conversation_id": "test-conv-1"},
        )
        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers.get("content-type", "")

    async def test_chat_without_mode_uses_agent_default(self, client, mock_agent, monkeypatch):
        captured_kwargs = {}

        async def fake_stream(*args, **kwargs):
            captured_kwargs.update(kwargs)
            yield {"type": "text_delta", "content": "Hello from mock agent"}
            yield {"type": "done"}

        monkeypatch.setattr(mock_agent, "chat_with_session_stream", fake_stream)

        resp = await client.post(
            "/api/chat",
            json={"message": "Hello", "conversation_id": "test-conv-no-mode"},
        )

        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers.get("content-type", "")
        assert "Hello from mock agent" in resp.text
        assert captured_kwargs["mode"] == "agent"
        assert captured_kwargs["plan_mode"] is False

    async def test_chat_streams_and_persists_context_usage(
        self, client, app, mock_agent, monkeypatch, tmp_path
    ):
        from openkitsune.sessions.manager import SessionManager

        conversation_id = "test-conv-context-stream"
        storage = tmp_path / "sessions"
        app.state.session_manager = SessionManager(storage_path=storage)
        mock_agent._last_usage_summary = None
        mock_agent._last_finalized_trace = []
        mock_agent.reasoning_engine = SimpleNamespace(_last_react_trace=[])
        mock_agent.build_tool_trace_summary.return_value = ""

        async def fake_stream(*args, **kwargs):
            yield {
                "type": "context_usage",
                "conversation_id": conversation_id,
                "context_tokens": 100,
                "context_limit": 1000,
                "remaining_tokens": 900,
                "percent": 10.0,
                "source": "stream_estimate",
                "usage_estimated": True,
            }
            yield {"type": "text_delta", "content": "streaming"}
            yield {
                "type": "context_usage",
                "conversation_id": conversation_id,
                "context_tokens": 120,
                "context_limit": 1000,
                "remaining_tokens": 880,
                "percent": 12.0,
                "source": "stream_estimate",
                "usage_estimated": True,
            }
            yield {
                "type": "context_usage",
                "conversation_id": conversation_id,
                "context_tokens": 140,
                "context_limit": 1000,
                "remaining_tokens": 860,
                "percent": 14.0,
                "source": "provider",
                "usage_estimated": False,
            }
            yield {"type": "done"}

        monkeypatch.setattr(mock_agent, "chat_with_session_stream", fake_stream)

        response = await client.post(
            "/api/chat",
            json={"message": "Hello", "conversation_id": conversation_id},
        )

        assert response.status_code == 200
        assert response.text.count('"type": "context_usage"') == 3
        session = next(
            session
            for session in app.state.session_manager.list_sessions()
            if session.chat_id == conversation_id
        )
        assert session.get_metadata("context_usage")["context_tokens"] == 140

        restored = SessionManager(storage_path=storage)
        restored_session = next(
            session for session in restored.list_sessions() if session.chat_id == conversation_id
        )
        assert restored_session.get_metadata("context_usage")["context_tokens"] == 140

    async def test_chat_passes_normal_ask_user_reply_to_agent(
        self, client, mock_agent, monkeypatch
    ):
        captured_kwargs = {}

        async def fake_stream(*args, **kwargs):
            captured_kwargs.update(kwargs)
            yield {"type": "text_delta", "content": "continued"}
            yield {"type": "done"}

        monkeypatch.setattr(mock_agent, "chat_with_session_stream", fake_stream)

        resp = await client.post(
            "/api/chat",
            json={
                "message": "选择方案 A",
                "conversation_id": "test-conv-ask-user-reply",
                "ask_user_reply": {
                    "kind": "normal",
                    "message_id": "ask-msg-1",
                    "answer": "选择方案 A",
                },
            },
        )

        assert resp.status_code == 200
        ask_user_reply = captured_kwargs["ask_user_reply"]
        assert ask_user_reply.answer == "选择方案 A"
        assert ask_user_reply.message_id == "ask-msg-1"

    async def test_chat_permission_mode_sets_policy_v2_session_override(
        self, client, app, tmp_path
    ):
        from openkitsune.sessions.manager import SessionManager

        conversation_id = "test-conv-permission-mode"
        app.state.session_manager = SessionManager(storage_path=tmp_path / "sessions")

        resp = await client.post(
            "/api/chat",
            json={
                "message": "Hello",
                "conversation_id": conversation_id,
                "permission_mode": "accept_edits",
            },
        )

        assert resp.status_code == 200
        session = app.state.session_manager.get_session(
            channel="desktop",
            chat_id=conversation_id,
            user_id="user",
            create_if_missing=False,
        )
        assert session is not None
        assert session.confirmation_mode_override == "accept_edits"

    async def test_chat_permission_mode_plan_uses_plan_role(self, client, mock_agent, monkeypatch):
        captured_kwargs = {}

        async def fake_stream(*args, **kwargs):
            captured_kwargs.update(kwargs)
            yield {"type": "text_delta", "content": "Hello from mock agent"}
            yield {"type": "done"}

        monkeypatch.setattr(mock_agent, "chat_with_session_stream", fake_stream)

        resp = await client.post(
            "/api/chat",
            json={
                "message": "Hello",
                "conversation_id": "test-conv-permission-mode-plan",
                "permission_mode": "plan",
            },
        )

        assert resp.status_code == 200
        assert captured_kwargs["mode"] == "plan"

    async def test_chat_empty_message(self, client):
        resp = await client.post(
            "/api/chat",
            json={"message": "", "conversation_id": "test-conv-1"},
        )
        assert resp.status_code == 400
        assert resp.json()["error"] == "empty_message"

    async def test_chat_requires_main_endpoint(self, client, monkeypatch):
        from openkitsune.api.routes import chat as chat_routes

        monkeypatch.setattr(chat_routes, "_chat_endpoint_names", lambda: set())

        resp = await client.post(
            "/api/chat",
            json={"message": "Hello", "conversation_id": "test-conv-1"},
        )
        assert resp.status_code == 400
        data = resp.json()
        assert data["error"] == "no_chat_endpoints_configured"
        assert "\u4e3b\u804a\u5929" in data["message"]

    async def test_chat_ignores_stale_endpoint(self, client, mock_agent):
        resp = await client.post(
            "/api/chat",
            json={
                "message": "Hello",
                "conversation_id": "test-conv-1",
                "endpoint": "compiler-only",
            },
        )
        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers.get("content-type", "")
        assert "Hello from mock agent" in resp.text
        assert mock_agent.last_stream_kwargs["endpoint_override"] is None

    async def test_chat_startup_error_returns_structured_retryable_json(self, client, monkeypatch):
        from openkitsune.api.routes import chat as chat_routes

        async def fail_agent_init(*args, **kwargs):
            raise RuntimeError("agent pool unavailable")

        monkeypatch.setattr(chat_routes, "_get_agent_for_session", fail_agent_init)

        resp = await client.post(
            "/api/chat",
            json={"message": "Hello", "conversation_id": "test-conv-1"},
        )

        assert resp.status_code == 503
        data = resp.json()
        assert data["error"] == "chat_startup_failed"
        assert data["stage"] == "agent_init"
        assert data["retryable"] is True
        assert "聊天服务" in data["message"]
        assert "agent pool unavailable" in data["detail"]

    async def test_generate_title_thinking_only_response_falls_back(
        self, client, mock_agent, monkeypatch
    ):
        from openkitsune.api.routes import chat as chat_routes

        monkeypatch.setattr(chat_routes, "_resolve_agent", lambda agent: mock_agent)
        mock_agent.brain.think_lightweight = AsyncMock(
            return_value=SimpleNamespace(content="<think>\n只生成了思考内容", usage={})
        )

        resp = await client.post(
            "/api/sessions/generate-title",
            json={"message": "你好", "conversation_id": "test-conv-title"},
        )

        assert resp.status_code == 200
        assert resp.json()["title"] == "你好"


class TestChatSyncEndpoint:
    """C14 / R4-6: non-SSE chat endpoint with 202+poll deferred-approval flow."""

    async def test_sync_returns_completed_json(self, client, mock_agent, monkeypatch):
        from openkitsune.api.routes import chat as chat_routes

        async def fake_get_agent(*args, **kwargs):
            return mock_agent

        monkeypatch.setattr(chat_routes, "_get_agent_for_session", fake_get_agent)
        mock_agent.chat_with_session = AsyncMock(return_value="reply from agent")

        resp = await client.post(
            "/api/chat/sync",
            json={"message": "Hello", "conversation_id": "sync-conv-1"},
        )

        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "completed"
        assert body["conversation_id"] == "sync-conv-1"
        assert body["message"] == "reply from agent"
        assert "request_id" in body
        assert resp.headers.get("content-type", "").startswith("application/json")

    async def test_sync_returns_202_on_deferred_approval(self, client, mock_agent, monkeypatch):
        from openkitsune.api.routes import chat as chat_routes
        from openkitsune.core.policy_v2 import DeferredApprovalRequired

        async def fake_get_agent(*args, **kwargs):
            return mock_agent

        monkeypatch.setattr(chat_routes, "_get_agent_for_session", fake_get_agent)

        async def _raise_deferred(*_args, **_kwargs):
            raise DeferredApprovalRequired(
                "owner approval required",
                pending_id="pending_abc123",
                unattended_strategy="defer_to_inbox",
            )

        mock_agent.chat_with_session = _raise_deferred

        resp = await client.post(
            "/api/chat/sync",
            json={"message": "rm -rf /", "conversation_id": "sync-conv-2"},
        )

        assert resp.status_code == 202
        body = resp.json()
        assert body["status"] == "pending_approval"
        assert body["approval_id"] == "pending_abc123"
        assert body["approval_url"] == "/api/pending_approvals/pending_abc123"
        assert body["resolve_url"] == "/api/pending_approvals/pending_abc123/resolve"
        assert body["unattended_strategy"] == "defer_to_inbox"
        # Location header for REST-style 202 + Location handoff
        assert resp.headers.get("location") == "/api/pending_approvals/pending_abc123"

    async def test_sync_empty_message_returns_400(self, client):
        resp = await client.post(
            "/api/chat/sync",
            json={"message": "", "conversation_id": "sync-conv-3"},
        )
        assert resp.status_code == 400
        assert resp.json()["error"] == "empty_message"

    async def test_sync_no_endpoints_returns_400(self, client, monkeypatch):
        from openkitsune.api.routes import chat as chat_routes

        monkeypatch.setattr(chat_routes, "_chat_endpoint_names", lambda: set())
        resp = await client.post(
            "/api/chat/sync",
            json={"message": "Hello", "conversation_id": "sync-conv-4"},
        )
        assert resp.status_code == 400
        assert resp.json()["error"] == "no_chat_endpoints_configured"

    async def test_sync_runtime_error_returns_503(self, client, mock_agent, monkeypatch):
        from openkitsune.api.routes import chat as chat_routes

        async def fake_get_agent(*args, **kwargs):
            return mock_agent

        monkeypatch.setattr(chat_routes, "_get_agent_for_session", fake_get_agent)

        async def _boom(*_args, **_kwargs):
            raise RuntimeError("llm endpoint down")

        mock_agent.chat_with_session = _boom

        resp = await client.post(
            "/api/chat/sync",
            json={"message": "Hello", "conversation_id": "sync-conv-5"},
        )
        assert resp.status_code == 503
        body = resp.json()
        assert body["error"] == "chat_startup_failed"
        assert body["stage"] == "chat_with_session"
        assert body["retryable"] is True

    async def test_sync_auto_generates_conversation_id(self, client, mock_agent, monkeypatch):
        from openkitsune.api.routes import chat as chat_routes

        async def fake_get_agent(*args, **kwargs):
            return mock_agent

        monkeypatch.setattr(chat_routes, "_get_agent_for_session", fake_get_agent)
        mock_agent.chat_with_session = AsyncMock(return_value="ok")

        resp = await client.post("/api/chat/sync", json={"message": "Hi"})

        assert resp.status_code == 200
        body = resp.json()
        assert body["conversation_id"].startswith("api_sync_")

    async def test_sync_returns_409_when_conversation_busy(self, client, mock_agent, monkeypatch):
        """C14 re-audit D5: concurrent sync on same conv_id must 409, not
        race into chat_with_session and corrupt session state.

        Pre-fix this test would either pass via accident (two parallel
        completions interleaving) or assert race-condition behavior; with
        the lifecycle.start lock the second caller deterministically gets
        409 before chat_with_session is even reached.
        """
        import asyncio as _aio

        from openkitsune.api.routes import chat as chat_routes
        from openkitsune.api.routes.conversation_lifecycle import get_lifecycle_manager

        async def fake_get_agent(*args, **kwargs):
            return mock_agent

        monkeypatch.setattr(chat_routes, "_get_agent_for_session", fake_get_agent)

        gate = _aio.Event()

        async def _slow_chat(*_args, **_kwargs):
            await gate.wait()
            return "ok"

        mock_agent.chat_with_session = _slow_chat

        # Pre-acquire the lifecycle lock from a different "client" so the
        # next request sees a conflict deterministically. This sidesteps
        # the need to actually race two coroutines.
        lifecycle = get_lifecycle_manager()
        await lifecycle.start("sync-busy-conv", "external_client")

        try:
            resp = await client.post(
                "/api/chat/sync",
                json={"message": "Hi", "conversation_id": "sync-busy-conv"},
            )
            assert resp.status_code == 409, (
                f"expected 409 (conversation_busy), got {resp.status_code}: {resp.text}"
            )
            body = resp.json()
            assert body["error"] == "conversation_busy"
            assert body["conversation_id"] == "sync-busy-conv"
            assert body["busy_client_id"] == "external_client"
        finally:
            gate.set()
            await lifecycle.finish("sync-busy-conv")

    async def test_sync_releases_lifecycle_on_completion(self, client, mock_agent, monkeypatch):
        """C14 re-audit D5: a successful sync must release the busy-lock
        so a follow-up call can proceed (no leak on happy path)."""
        from openkitsune.api.routes import chat as chat_routes
        from openkitsune.api.routes.conversation_lifecycle import get_lifecycle_manager

        async def fake_get_agent(*args, **kwargs):
            return mock_agent

        monkeypatch.setattr(chat_routes, "_get_agent_for_session", fake_get_agent)
        mock_agent.chat_with_session = AsyncMock(return_value="reply")

        resp1 = await client.post(
            "/api/chat/sync",
            json={"message": "first", "conversation_id": "sync-release-conv"},
        )
        assert resp1.status_code == 200

        lifecycle = get_lifecycle_manager()
        busy_status = await lifecycle.get_busy_status("sync-release-conv")
        assert busy_status.get("busy") is False, (
            f"lifecycle.finish() must release the lock on happy path; got busy_status={busy_status}"
        )

        resp2 = await client.post(
            "/api/chat/sync",
            json={"message": "second", "conversation_id": "sync-release-conv"},
        )
        assert resp2.status_code == 200, "second call on same conv_id must succeed (lock released)"

    async def test_sync_releases_lifecycle_on_error(self, client, mock_agent, monkeypatch):
        """C14 re-audit D5: exception path must also release the lock —
        otherwise a single 5xx would permanently busy-out the conversation.
        """
        from openkitsune.api.routes import chat as chat_routes
        from openkitsune.api.routes.conversation_lifecycle import get_lifecycle_manager

        async def fake_get_agent(*args, **kwargs):
            return mock_agent

        monkeypatch.setattr(chat_routes, "_get_agent_for_session", fake_get_agent)

        async def _boom(*_args, **_kwargs):
            raise RuntimeError("kaboom")

        mock_agent.chat_with_session = _boom

        resp = await client.post(
            "/api/chat/sync",
            json={"message": "x", "conversation_id": "sync-error-conv"},
        )
        assert resp.status_code == 503

        lifecycle = get_lifecycle_manager()
        busy_status = await lifecycle.get_busy_status("sync-error-conv")
        assert busy_status.get("busy") is False, (
            f"lifecycle.finish() must run via finally even on error; got busy_status={busy_status}"
        )

    async def test_sync_releases_lifecycle_on_deferred_approval(
        self, client, mock_agent, monkeypatch
    ):
        """C14 re-audit D5: 202 deferred path must also release the lock,
        otherwise the conversation stays busy until process restart."""
        from openkitsune.api.routes import chat as chat_routes
        from openkitsune.api.routes.conversation_lifecycle import get_lifecycle_manager
        from openkitsune.core.policy_v2 import DeferredApprovalRequired

        async def fake_get_agent(*args, **kwargs):
            return mock_agent

        monkeypatch.setattr(chat_routes, "_get_agent_for_session", fake_get_agent)

        async def _defer(*_args, **_kwargs):
            raise DeferredApprovalRequired(
                "needs owner",
                pending_id="pending_xyz",
                unattended_strategy="defer_to_inbox",
            )

        mock_agent.chat_with_session = _defer

        resp = await client.post(
            "/api/chat/sync",
            json={"message": "delete db", "conversation_id": "sync-defer-conv"},
        )
        assert resp.status_code == 202

        lifecycle = get_lifecycle_manager()
        busy_status = await lifecycle.get_busy_status("sync-defer-conv")
        assert busy_status.get("busy") is False, (
            f"lifecycle.finish() must run after 202 deferred path; got busy_status={busy_status}"
        )


class TestChatControlEndpoints:
    async def test_cancel_endpoint(self, client, mock_agent):
        mock_agent.state.cancel_task = MagicMock()
        resp = await client.post(
            "/api/chat/cancel",
            json={"conversation_id": "test-conv-1", "reason": "user stopped"},
        )
        assert resp.status_code == 200

    async def test_cancel_idle_conversation_does_not_leave_pending_cancel(self, client, mock_agent):
        mock_agent._pending_cancels = {}
        mock_agent.cancel_current_task = MagicMock()

        resp = await client.post(
            "/api/chat/cancel",
            json={"conversation_id": "idle-conv", "reason": "late cancel"},
        )

        assert resp.status_code == 200
        body = resp.json()
        assert body["action"] == "noop"
        mock_agent.cancel_current_task.assert_not_called()
        assert "idle-conv" not in mock_agent._pending_cancels

    async def test_cancel_busy_conversation_still_cancels_and_releases_lock(
        self, client, mock_agent
    ):
        from openkitsune.api.routes.conversation_lifecycle import get_lifecycle_manager

        lifecycle = get_lifecycle_manager()
        await lifecycle.start("busy-cancel-conv", "client-a")
        mock_agent._current_conversation_id = "busy-cancel-conv"
        mock_agent.agent_state = SimpleNamespace(get_task_for_session=lambda _cid: object())
        mock_agent.cancel_current_task = MagicMock()

        resp = await client.post(
            "/api/chat/cancel",
            json={"conversation_id": "busy-cancel-conv", "reason": "user stopped"},
        )

        assert resp.status_code == 200
        body = resp.json()
        assert body["action"] == "cancel"
        mock_agent.cancel_current_task.assert_called_once_with(
            "user stopped",
            session_id="busy-cancel-conv",
        )
        busy_status = await lifecycle.get_busy_status("busy-cancel-conv")
        assert busy_status["busy"] is False

    async def test_cancel_busy_but_agent_cleaned_up_does_not_leave_pending_cancel(
        self, client, mock_agent
    ):
        from openkitsune.api.routes.conversation_lifecycle import get_lifecycle_manager

        lifecycle = get_lifecycle_manager()
        await lifecycle.start("late-cleanup-conv", "client-a")
        mock_agent._pending_cancels = {"late-cleanup-conv": "stale"}
        mock_agent._current_conversation_id = None
        mock_agent.agent_state = SimpleNamespace(get_task_for_session=lambda _cid: None)
        mock_agent.cancel_current_task = MagicMock(
            side_effect=lambda reason, session_id=None: mock_agent._pending_cancels.update(
                {session_id: reason}
            )
        )

        resp = await client.post(
            "/api/chat/cancel",
            json={"conversation_id": "late-cleanup-conv", "reason": "late cancel"},
        )

        assert resp.status_code == 200
        body = resp.json()
        assert body["action"] == "noop"
        mock_agent.cancel_current_task.assert_not_called()
        assert "late-cleanup-conv" not in mock_agent._pending_cancels
        busy_status = await lifecycle.get_busy_status("late-cleanup-conv")
        assert busy_status["busy"] is False

    async def test_insert_stop_idle_conversation_does_not_leave_pending_cancel(
        self, client, mock_agent
    ):
        mock_agent._pending_cancels = {}
        mock_agent.cancel_current_task = MagicMock()
        mock_agent.classify_interrupt = MagicMock(return_value="stop")

        resp = await client.post(
            "/api/chat/insert",
            json={"conversation_id": "idle-insert-conv", "message": "stop"},
        )

        assert resp.status_code == 200
        body = resp.json()
        assert body["action"] == "noop"
        mock_agent.cancel_current_task.assert_not_called()
        assert "idle-insert-conv" not in mock_agent._pending_cancels

    async def test_skip_endpoint(self, client, mock_agent):
        mock_agent.state.skip_current_step = MagicMock()
        resp = await client.post(
            "/api/chat/skip",
            json={"conversation_id": "test-conv-1"},
        )
        assert resp.status_code == 200

    async def test_insert_endpoint(self, client, mock_agent):
        mock_agent.state.insert_user_message = AsyncMock()
        resp = await client.post(
            "/api/chat/insert",
            json={"conversation_id": "test-conv-1", "message": "new info"},
        )
        assert resp.status_code == 200


class TestShutdownEndpoint:
    async def test_shutdown_sets_event(self, client, app):
        resp = await client.post("/api/shutdown")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "shutting_down"
        assert app.state.shutdown_event.is_set()


class TestChatTaskEndpoints:
    """Async submit -> poll -> cancel transport (opt-in web mode)."""

    @pytest.fixture(autouse=True)
    def _patch_chat_agent(self, mock_agent, monkeypatch):
        """Route every task submission to the shared mock agent."""

    @pytest.fixture(autouse=True)
    def stub_confirmation_store(self, monkeypatch):
        from openkitsune.core.confirmation_state import ConfirmationDecision

        class _Store:
            def get(self, _conversation_id):
                return None

            def consume(self, _conversation_id, _answer):
                return ConfirmationDecision.UNKNOWN, None

        monkeypatch.setattr(
            "openkitsune.core.confirmation_state.get_confirmation_store",
            lambda: _Store(),
        )
        from openkitsune.api.routes import chat as chat_routes

        monkeypatch.setattr(chat_routes, "get_confirmation_store", lambda: _Store())

    @staticmethod
    async def _wait_status(client, task_id: str, statuses: set[str], timeout: float = 5.0) -> dict:
        import time as _time

        deadline = _time.monotonic() + timeout
        last: dict | None = None
        while _time.monotonic() < deadline:
            resp = await client.get(f"/api/chat/tasks/{task_id}")
            assert resp.status_code == 200, resp.text
            last = resp.json()
            if last["status"] in statuses:
                return last
            await asyncio.sleep(0.02)
        pytest.fail(f"task {task_id} did not reach {statuses}: {last}")

    @classmethod
    async def _wait_terminal(cls, client, task_id: str, timeout: float = 5.0) -> dict:
        return await cls._wait_status(
            client,
            task_id,
            {"succeeded", "awaiting_action", "failed", "cancelled"},
            timeout,
        )

    async def test_submit_runs_in_background_and_returns_result(self, client, mock_agent):
        mock_agent.chat_with_session = AsyncMock(return_value="reply from agent")

        resp = await client.post(
            "/api/chat/tasks",
            json={"message": "Hello", "conversation_id": "task-conv-1"},
        )

        assert resp.status_code == 202
        body = resp.json()
        assert body["status"] == "queued"
        assert resp.headers.get("location") == f"/api/chat/tasks/{body['task_id']}"

        done = await self._wait_terminal(client, body["task_id"])
        assert done["status"] == "succeeded"
        assert done["message"] == "reply from agent"
        assert done["pending_action"] is None

    async def test_deferred_approval_maps_to_pending_action(
        self, client, mock_agent, stub_confirmation_store
    ):
        from openkitsune.core.policy_v2 import DeferredApprovalRequired

        async def _raise_deferred(*_args, **_kwargs):
            raise DeferredApprovalRequired(
                "owner approval required",
                pending_id="pending_xyz",
                unattended_strategy="defer_to_inbox",
            )

        mock_agent.chat_with_session = _raise_deferred

        resp = await client.post(
            "/api/chat/tasks",
            json={"message": "rm -rf /", "conversation_id": "task-conv-2"},
        )
        assert resp.status_code == 202

        done = await self._wait_terminal(client, resp.json()["task_id"])
        assert done["status"] == "awaiting_action"
        action = done["pending_action"]
        assert action["type"] == "approval"
        assert action["approval_id"] == "pending_xyz"
        assert action["approval_url"] == "/api/pending_approvals/pending_xyz"
        assert action["resolve_url"] == "/api/pending_approvals/pending_xyz/resolve"

    async def test_ask_user_maps_to_pending_action(
        self, client, mock_agent, stub_confirmation_store
    ):
        mock_agent.reasoning_engine = SimpleNamespace(_last_exit_reason="ask_user")
        mock_agent.chat_with_session = AsyncMock(return_value="请问有发热吗？")

        resp = await client.post(
            "/api/chat/tasks",
            json={"message": "我头晕", "conversation_id": "task-conv-3"},
        )
        assert resp.status_code == 202

        done = await self._wait_terminal(client, resp.json()["task_id"])
        assert done["status"] == "awaiting_action"
        assert done["pending_action"] == {"type": "ask_user", "question": "请问有发热吗？"}

    async def test_plan_mode_requires_sse(self, client):
        resp = await client.post(
            "/api/chat/tasks",
            json={"message": "plan this", "conversation_id": "task-conv-4", "mode": "plan"},
        )
        assert resp.status_code == 400
        assert resp.json()["error"] == "plan_mode_requires_sse"

    async def test_busy_conversation_returns_409(self, client):
        from openkitsune.api.routes.conversation_lifecycle import get_lifecycle_manager

        lifecycle = get_lifecycle_manager()
        await lifecycle.start("task-conv-busy", "other-client")
        try:
            resp = await client.post(
                "/api/chat/tasks",
                json={"message": "Hello", "conversation_id": "task-conv-busy"},
            )
        finally:
            await lifecycle.finish("task-conv-busy")

        assert resp.status_code == 409
        assert resp.json()["error"] == "conversation_busy"

    async def test_cancel_queued_task(self, client, mock_agent):
        release = asyncio.Event()

        async def slow_turn(*_args, **_kwargs):
            await release.wait()
            return "slow done"

        mock_agent.chat_with_session = slow_turn

        first = await client.post(
            "/api/chat/tasks",
            json={"message": "long task", "conversation_id": "task-conv-5"},
        )
        assert first.status_code == 202
        first_id = first.json()["task_id"]
        # Wait deterministically for the first task to hold the only
        # concurrency slot before submitting the second one.
        await self._wait_status(client, first_id, {"running"})

        second = await client.post(
            "/api/chat/tasks",
            json={"message": "queued task", "conversation_id": "task-conv-6"},
        )
        assert second.status_code == 202
        queued_id = second.json()["task_id"]
        assert second.json()["status"] == "queued"

        cancelled = await client.post(f"/api/chat/tasks/{queued_id}/cancel")
        assert cancelled.status_code == 200
        assert cancelled.json()["action"] == "cancel"
        assert (await client.get(f"/api/chat/tasks/{queued_id}")).json()["status"] == "cancelled"

        release.set()
        await self._wait_terminal(client, first_id)

    async def test_cancel_running_task(self, client, mock_agent):
        release = asyncio.Event()

        async def slow_turn(*_args, **_kwargs):
            await release.wait()
            raise asyncio.CancelledError()

        def _cancel(*_args, **_kwargs):
            release.set()

        mock_agent.chat_with_session = slow_turn
        mock_agent.cancel_current_task = _cancel

        submit = await client.post(
            "/api/chat/tasks",
            json={"message": "cancel me", "conversation_id": "task-conv-cancel-run"},
        )
        assert submit.status_code == 202
        task_id = submit.json()["task_id"]
        await self._wait_status(client, task_id, {"running"})

        resp = await client.post(f"/api/chat/tasks/{task_id}/cancel")
        assert resp.status_code == 200
        assert resp.json()["action"] == "cancel"

        done = await self._wait_terminal(client, task_id)
        assert done["status"] == "cancelled"

        from openkitsune.api.routes.conversation_lifecycle import get_lifecycle_manager

        busy = await get_lifecycle_manager().get_busy_status("task-conv-cancel-run")
        assert busy["busy"] is False

    async def test_unknown_task_returns_404(self, client):
        resp = await client.get("/api/chat/tasks/ct_missing")
        assert resp.status_code == 404
        assert resp.json()["error"] == "task_not_found"

    async def test_empty_message_returns_400(self, client):
        resp = await client.post(
            "/api/chat/tasks",
            json={"message": "", "conversation_id": "task-conv-7"},
        )
        assert resp.status_code == 400
        assert resp.json()["error"] == "empty_message"

    async def test_no_endpoints_returns_400(self, client, monkeypatch):
        from openkitsune.api.routes import chat as chat_routes

        monkeypatch.setattr(chat_routes, "_chat_endpoint_names", lambda: set())
        resp = await client.post(
            "/api/chat/tasks",
            json={"message": "Hello", "conversation_id": "task-conv-8"},
        )
        assert resp.status_code == 400
        assert resp.json()["error"] == "no_chat_endpoints_configured"

    async def test_sse_path_still_available_after_task(self, client, mock_agent):
        mock_agent.chat_with_session = AsyncMock(return_value="reply from agent")

        submit = await client.post(
            "/api/chat/tasks",
            json={"message": "Hello", "conversation_id": "task-conv-9"},
        )
        assert submit.status_code == 202
        await self._wait_terminal(client, submit.json()["task_id"])

        resp = await client.post(
            "/api/chat",
            json={"message": "Hello again", "conversation_id": "task-conv-9"},
        )
        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers.get("content-type", "")

    async def test_session_unattended_is_restored_and_messages_written_once(
        self, client, app, mock_agent
    ):
        """The async runner must not leave the desktop session unattended."""

        class _FakeContext:
            def __init__(self):
                self.messages: list[dict] = []

            def get_messages(self):
                return list(self.messages)

        class _FakeSession:
            def __init__(self):
                self.context = _FakeContext()
                self.is_unattended = False
                self.unattended_strategy = ""

            def add_message(self, role, content, **_meta):
                self.context.messages.append({"role": role, "content": content})

        class _FakeSessionManager:
            def __init__(self):
                self.sessions: dict[str, _FakeSession] = {}

            def get_session(self, channel, chat_id, user_id, **kwargs):
                return self.sessions.setdefault(chat_id, _FakeSession())

            def persist(self):
                pass

        mock_agent.chat_with_session = AsyncMock(return_value="reply from agent")

        session_manager = _FakeSessionManager()
        app.state.session_manager = session_manager

        submit = await client.post(
            "/api/chat/tasks",
            json={"message": "Hello", "conversation_id": "task-conv-10"},
        )
        assert submit.status_code == 202
        await self._wait_terminal(client, submit.json()["task_id"])

        session = session_manager.sessions["task-conv-10"]
        assert session.is_unattended is False
        assert session.unattended_strategy == ""
        roles = [m["role"] for m in session.context.messages]
        assert roles == ["user", "assistant"]

    async def test_confirmation_store_maps_to_confirmation_action(
        self, client, mock_agent, monkeypatch
    ):
        from openkitsune.core.confirmation_state import ConfirmationDecision

        class _Store:
            def get(self, _conversation_id):
                return SimpleNamespace(confirmation_id="cf-1")

            def consume(self, _conversation_id, _answer):
                return ConfirmationDecision.UNKNOWN, None

        monkeypatch.setattr(
            "openkitsune.core.confirmation_state.get_confirmation_store",
            lambda: _Store(),
        )
        from openkitsune.api.routes import chat as chat_routes

        monkeypatch.setattr(chat_routes, "get_confirmation_store", lambda: _Store())

        mock_agent.reasoning_engine = SimpleNamespace(_last_exit_reason="ask_user")
        mock_agent.chat_with_session = AsyncMock(return_value="请确认是否继续")

        submit = await client.post(
            "/api/chat/tasks",
            json={"message": "删除文件", "conversation_id": "task-conv-confirm"},
        )
        assert submit.status_code == 202

        done = await self._wait_terminal(client, submit.json()["task_id"])
        assert done["status"] == "awaiting_action"
        assert done["pending_action"] == {
            "type": "confirmation",
            "question": "请确认是否继续",
            "confirmation_id": "cf-1",
        }

    async def test_list_endpoint_returns_snapshot(self, client, mock_agent):
        mock_agent.chat_with_session = AsyncMock(return_value="snapshot reply")

        submit = await client.post(
            "/api/chat/tasks",
            json={"message": "Hello", "conversation_id": "task-conv-list"},
        )
        assert submit.status_code == 202
        task_id = submit.json()["task_id"]
        await self._wait_terminal(client, task_id)

        resp = await client.get("/api/chat/tasks")
        assert resp.status_code == 200
        rows = resp.json()["tasks"]
        row = next(item for item in rows if item["task_id"] == task_id)
        assert row["status"] == "succeeded"
        assert row["conversation_id"] == "task-conv-list"

    async def test_expired_task_reports_expired_then_404(self, client, app, mock_agent):
        import time as _time

        mock_agent.chat_with_session = AsyncMock(return_value="ok")

        submit = await client.post(
            "/api/chat/tasks",
            json={"message": "Hello", "conversation_id": "task-conv-expire"},
        )
        assert submit.status_code == 202
        task_id = submit.json()["task_id"]
        await self._wait_terminal(client, task_id)

        record = app.state.chat_task_registry.get(task_id)
        record.finished_at = _time.time() - 2000
        expired = await client.get(f"/api/chat/tasks/{task_id}")
        assert expired.status_code == 200
        assert expired.json()["status"] == "expired"
        assert expired.json()["message"] == ""

        record.expired_at = _time.time() - 400
        gone = await client.get(f"/api/chat/tasks/{task_id}")
        assert gone.status_code == 404
        assert gone.json()["error"] == "task_not_found"
