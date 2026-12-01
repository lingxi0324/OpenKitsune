"""断连探测节流：长回复不应每个 SSE 事件都做一次 ASGI receive 往返。"""

from __future__ import annotations

import asyncio
import json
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
    agent.build_tool_trace_summary.return_value = ""
    agent.insert_user_message = AsyncMock(return_value=True)
    agent._last_effective_mode = None
    agent._last_tool_policy_source = "mode_ruleset"
    agent._last_usage_summary = None
    agent._last_finalized_trace = []
    agent.reasoning_engine = MagicMock()
    agent.reasoning_engine._last_react_trace = []
    agent.agent_state = None

    async def _stream(*args, **kwargs):
        # 单块大于 coalescer 的 2000 字符窗口：每个 delta 都会独立下发，
        # 若没有节流，每个事件都会触发一次断连探测。
        for _ in range(40):
            yield {"type": "text_delta", "content": "x" * 3000}
        yield {"type": "done"}

    agent.chat_with_session_stream = _stream
    agent.chat_with_session = AsyncMock(return_value="ok")
    return agent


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
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as c:
        yield c


async def test_disconnect_probe_is_throttled(client, monkeypatch):
    from starlette.requests import Request

    calls = {"n": 0}
    real_is_disconnected = Request.is_disconnected

    async def _counting(self):
        calls["n"] += 1
        return await real_is_disconnected(self)

    monkeypatch.setattr(Request, "is_disconnected", _counting)

    resp = await client.post(
        "/api/chat",
        json={"message": "hi", "conversation_id": "test-conv-disconnect-probe"},
    )

    assert resp.status_code == 200
    frames = [
        json.loads(line[len("data: ") :])
        for line in resp.text.splitlines()
        if line.startswith("data: ")
    ]
    assert "done" in [frame.get("type") for frame in frames]
    assert "x" * 3000 in resp.text
    # 40 个独立下发的事件，探测次数必须被时间窗口压到个位数。
    assert 1 <= calls["n"] <= 5
