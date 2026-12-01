"""端到端覆盖：回复语音（reply_voice）走真实路由 → artifact 事件 → done。

十一象在 conftest 中全局关闭了 ``reply_voice``（避免测试触达真实 TTS 服务），
这里用假引擎显式打开，锁定「语音回复」的可观测契约：
- 合成成功时在 ``done`` 之前下发 ``artifact``（live 事件带 auto_play）；
- 关闭开关或合成失败时流不中断、不产生语音 artifact。
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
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
    agent.build_tool_trace_summary.return_value = ""
    agent.insert_user_message = AsyncMock(return_value=True)
    agent._last_effective_mode = None
    agent._last_tool_policy_source = "mode_ruleset"
    agent._last_usage_summary = None
    agent._last_finalized_trace = []
    agent.reasoning_engine = SimpleNamespace(_last_react_trace=[])
    agent.agent_state = None

    async def default_stream(*args, **kwargs):
        yield {"type": "text_delta", "content": "Hello from mock agent"}
        yield {"type": "done"}

    agent.chat_with_session_stream = default_stream
    agent.chat_with_session = AsyncMock(return_value="Hello from mock agent")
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


def _frames(response) -> list[dict]:
    frames: list[dict] = []
    for line in response.text.splitlines():
        if line.startswith("data: "):
            frames.append(json.loads(line[len("data: ") :]))
    return frames


@pytest.fixture
def voice_sandbox(tmp_path, monkeypatch):
    """打开 reply_voice，并把工作目录与 TTS 引擎换成沙箱实现。"""
    from openkitsune.voice import config as voice_config
    from openkitsune.voice import tts as voice_tts

    def _fake_get_tts_config(*_args, **_kwargs):
        return {
            "reply_voice": {
                "enabled": True,
                "segment": False,
                "timeout_seconds": 5,
                "auto_play": True,
                "caption": "语音回复（自动播放）",
            }
        }

    def _fake_synthesize(text, *, provider=None, output_path=None, tts_config=None, **_kw):
        path = Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"ID3fakeaudio")
        return {"paths": [str(path)], "provider": "fake", "format": "mp3"}

    monkeypatch.setattr(voice_config, "get_tts_config", _fake_get_tts_config)
    monkeypatch.setattr(voice_tts, "synthesize_text", _fake_synthesize, raising=False)
    monkeypatch.setattr(
        "openkitsune.core.working_directory.session_working_directory",
        lambda session, require_available=False: tmp_path,
    )
    return tmp_path


async def _post(client, conversation_id: str):
    return await client.post(
        "/api/chat",
        json={"message": "Hello", "conversation_id": conversation_id},
    )


async def test_reply_voice_artifact_arrives_after_done_and_persists(
    client, app, voice_sandbox, tmp_path
):
    from openkitsune.sessions.manager import SessionManager

    app.state.session_manager = SessionManager(storage_path=tmp_path / "sessions")
    conversation_id = "test-conv-reply-voice"

    resp = await _post(client, conversation_id)

    assert resp.status_code == 200
    frames = _frames(resp)
    types = [frame.get("type") for frame in frames]

    assert "error" not in types
    assert "done" in types
    voice_artifacts = [
        f
        for f in frames
        if f.get("type") == "artifact" and f.get("artifact_type") == "voice"
    ]
    assert len(voice_artifacts) == 1
    artifact = voice_artifacts[0]
    assert artifact.get("auto_play") is True
    assert artifact.get("file_url", "").startswith("/api/files?path=")
    assert os.path.exists(artifact["path"]) and os.path.getsize(artifact["path"]) > 0
    # 完成信号先到，语音后到：合成不再挟持 done。
    assert types.index("done") < frames.index(artifact)

    # 迟到产物必须回填进已落盘的 assistant 消息，刷新/重放才看得到。
    session = app.state.session_manager.get_session(
        channel="desktop",
        chat_id=conversation_id,
        user_id="desktop_user",
        create_if_missing=False,
    )
    assert session is not None
    persisted = session.context.messages[-1].get("artifacts") or []
    voice_persisted = [a for a in persisted if a.get("artifact_type") == "voice"]
    assert len(voice_persisted) == 1
    assert voice_persisted[0].get("auto_play") is False


async def test_reply_voice_disabled_emits_no_artifact(client):
    resp = await _post(client, "test-conv-reply-voice-off")

    frames = _frames(resp)
    assert not [
        f
        for f in frames
        if f.get("type") == "artifact" and f.get("artifact_type") == "voice"
    ]
    assert "done" in [f.get("type") for f in frames]


async def test_voice_task_survives_waiter_cancellation(voice_sandbox, monkeypatch):
    """客户端断开导致等待方被取消时，合成与回填仍必须完成。"""
    from openkitsune.api.routes import chat as chat_routes
    from openkitsune.voice import tts as voice_tts

    def _slow_synthesize(text, *, provider=None, output_path=None, tts_config=None, **_kw):
        time.sleep(0.3)
        path = Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"ID3fake")
        return {"paths": [str(path)]}

    monkeypatch.setattr(voice_tts, "synthesize_text", _slow_synthesize, raising=False)

    session = SimpleNamespace(
        context=SimpleNamespace(messages=[{"role": "assistant", "content": "hi"}])
    )
    persisted = {"count": 0}

    class _SessionManager:
        def persist(self):
            persisted["count"] += 1

    task = asyncio.create_task(
        chat_routes._synthesize_reply_voice_artifact(
            session=session,
            session_manager=_SessionManager(),
            conversation_id="conv",
            turn_id="turn:1",
            full_reply="你好",
            collected_artifacts=[],
            assistant_saved=True,
        )
    )
    waiter = asyncio.ensure_future(asyncio.shield(task))
    await asyncio.sleep(0.05)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter

    live = await task
    assert live is not None and live["artifact_type"] == "voice"
    persisted_artifacts = session.context.messages[-1]["artifacts"]
    assert persisted_artifacts[0]["auto_play"] is False
    assert persisted["count"] >= 1


async def test_slow_voice_releases_stream_and_backfills(
    client, app, voice_sandbox, monkeypatch, tmp_path
):
    """合成慢于 live 宽限：连接必须立刻释放，产物在后台完成并回填。"""
    from openkitsune.sessions.manager import SessionManager
    from openkitsune.voice import tts as voice_tts

    app.state.session_manager = SessionManager(storage_path=tmp_path / "sessions")

    def _slow_synthesize(text, *, provider=None, output_path=None, tts_config=None, **_kw):
        time.sleep(1.5)
        path = Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"ID3fake")
        return {"paths": [str(path)]}

    monkeypatch.setattr(voice_tts, "synthesize_text", _slow_synthesize, raising=False)

    conversation_id = "test-conv-reply-voice-slow"
    started = time.monotonic()
    resp = await _post(client, conversation_id)
    elapsed = time.monotonic() - started

    assert resp.status_code == 200
    frames = _frames(resp)
    types = [frame.get("type") for frame in frames]
    assert "done" in types
    # 合成耗时 1.5s，但连接在 ~1s 宽限后即关闭，不应出现语音事件
    assert not [
        f
        for f in frames
        if f.get("type") == "artifact" and f.get("artifact_type") == "voice"
    ]
    assert elapsed < 3.0

    session = app.state.session_manager.get_session(
        channel="desktop",
        chat_id=conversation_id,
        user_id="desktop_user",
        create_if_missing=False,
    )
    assert session is not None
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        artifacts = session.context.messages[-1].get("artifacts") or []
        if any(a.get("artifact_type") == "voice" for a in artifacts):
            return
        await asyncio.sleep(0.1)
    pytest.fail("后台语音合成未回填到会话历史")


async def test_history_reconciles_pending_voice_after_crash(
    client, app, monkeypatch, tmp_path
):
    """崩溃窗口对账：消息已落盘但音频回填丢失时，历史读取按文件名补写。"""
    from openkitsune.sessions.manager import SessionManager

    monkeypatch.setattr(
        "openkitsune.core.working_directory.session_working_directory",
        lambda session, require_available=False: tmp_path,
    )
    voice_dir = tmp_path / "voice_replies"
    voice_dir.mkdir(parents=True)
    (voice_dir / "reply_turn_1.mp3").write_bytes(b"ID3recovered")

    session_manager = SessionManager(storage_path=tmp_path / "sessions")
    app.state.session_manager = session_manager
    conversation_id = "test-conv-voice-reconcile"
    session = session_manager.get_session(
        channel="desktop", chat_id=conversation_id, user_id="desktop_user"
    )
    assert session is not None
    session.add_message("user", "你好")
    session.add_message(
        "assistant",
        "语音会稍后补上",
        voice_pending="reply_turn_1",
    )
    session_manager.persist()

    resp = await client.get(f"/api/sessions/{conversation_id}/history")

    assert resp.status_code == 200
    rows = resp.json().get("messages") or []
    assistant_rows = [r for r in rows if r.get("role") == "assistant"]
    assert assistant_rows, rows
    voice = [
        a
        for a in (assistant_rows[-1].get("artifacts") or [])
        if a.get("artifact_type") == "voice"
    ]
    assert len(voice) == 1
    assert voice[0]["auto_play"] is False
    assert voice[0]["file_url"].startswith("/api/files?path=")
    assert "voice_pending" not in assistant_rows[-1]


async def test_reply_voice_failure_keeps_stream_intact(client, voice_sandbox, monkeypatch):
    from openkitsune.voice import tts as voice_tts

    def _boom(*_args, **_kwargs):
        raise RuntimeError("tts down")

    monkeypatch.setattr(voice_tts, "synthesize_text", _boom, raising=False)

    resp = await _post(client, "test-conv-reply-voice-fail")

    frames = _frames(resp)
    types = [frame.get("type") for frame in frames]
    assert "error" not in types
    assert "done" in types
    assert not [
        f
        for f in frames
        if f.get("type") == "artifact" and f.get("artifact_type") == "voice"
    ]
