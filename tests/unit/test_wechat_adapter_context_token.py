from __future__ import annotations

import asyncio
import json
import time

import pytest

from openkitsune.channels.adapters.wechat import (
    CONTEXT_TOKEN_STALE_S,
    WeChatAdapter,
    _ContextTokenEntry,
)
from openkitsune.channels.base import ChannelDeliveryUnavailable


def _make_adapter(tmp_path) -> WeChatAdapter:
    adapter = WeChatAdapter(token="token", channel_name="wechat:test", bot_id="test")
    adapter._sync_buf_dir = tmp_path
    return adapter


def test_stale_context_token_is_not_reused(tmp_path):
    adapter = _make_adapter(tmp_path)
    adapter._context_tokens["chat-1"] = _ContextTokenEntry(
        token="old-token",
        captured_at=time.time() - CONTEXT_TOKEN_STALE_S - 1,
    )

    assert adapter._resolve_context_token("chat-1", {"context_token": "old-token"}) == ""

    entry = adapter._context_tokens["chat-1"]
    assert entry.invalidated
    assert entry.invalid_reason == "context_token stale"


def test_legacy_context_token_file_loads_as_invalidated(tmp_path):
    adapter = _make_adapter(tmp_path)
    adapter._context_tokens_path().write_text(
        json.dumps({"chat-1": "legacy-token"}),
        encoding="utf-8",
    )

    adapter._load_context_tokens()

    assert adapter._resolve_context_token("chat-1", {"context_token": "legacy-token"}) == ""
    entry = adapter._context_tokens["chat-1"]
    assert entry.invalidated
    assert entry.invalid_reason == "legacy token without capture timestamp"


@pytest.mark.asyncio
async def test_send_text_ret_minus_two_invalidates_context_token(tmp_path, monkeypatch):
    adapter = _make_adapter(tmp_path)
    adapter._context_tokens["chat-1"] = _ContextTokenEntry(
        token="fresh-token",
        captured_at=time.time(),
    )

    async def fake_api_post(endpoint, body, *, timeout_s=None):
        assert endpoint == "ilink/bot/sendmessage"
        return {"ret": -2, "errmsg": "context rejected"}

    async def no_wait(chat_id):
        return None

    monkeypatch.setattr(adapter, "_api_post", fake_api_post)
    monkeypatch.setattr(adapter, "_rate_limit_wait", no_wait)

    with pytest.raises(ChannelDeliveryUnavailable) as exc_info:
        await adapter._send_text("chat-1", "hello", "fresh-token")

    assert exc_info.value.channel == "wechat:test"
    assert exc_info.value.chat_id == "chat-1"
    entry = adapter._context_tokens["chat-1"]
    assert entry.invalidated
    assert "ret=-2" in entry.invalid_reason


class TestPollCursorRecovery:
    """ret=-1 = 服务端拒绝旧 get_updates_buf：必须自愈，不能无限重试。"""

    @pytest.mark.asyncio
    async def test_rejected_cursor_is_cleared_and_poll_recovers(self, tmp_path):
        adapter = _make_adapter(tmp_path)
        buf_file = adapter._sync_buf_path()
        buf_file.write_text("stale-cursor", encoding="utf-8")
        adapter._get_updates_buf = "stale-cursor"
        seen: list[str] = []

        async def fake_get_updates():
            await asyncio.sleep(0)  # 让出事件循环，模拟真实长轮询的 await
            seen.append(adapter._get_updates_buf)
            if len(seen) == 1:
                return {"ret": -1}
            return {"ret": 0, "msgs": [], "get_updates_buf": "fresh-cursor"}

        adapter._get_updates = fake_get_updates
        adapter._running = True
        task = asyncio.create_task(adapter._poll_loop())
        try:
            for _ in range(200):
                await asyncio.sleep(0.01)
                if adapter._get_updates_buf == "fresh-cursor":
                    break
        finally:
            adapter._running = False
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        assert seen[0] == "stale-cursor"
        assert seen[1] == ""  # 重置后立即用空游标重试
        assert adapter._get_updates_buf == "fresh-cursor"
        assert buf_file.read_text(encoding="utf-8") == "fresh-cursor"
        assert adapter._sync_reset_attempts == 0
        assert adapter._consecutive_failures == 0

    @pytest.mark.asyncio
    async def test_cursor_is_reset_only_once_per_failure_streak(self, tmp_path, monkeypatch):
        from openkitsune.channels.adapters import wechat as wechat_module

        monkeypatch.setattr(wechat_module, "RETRY_DELAY_S", 0.01)
        adapter = _make_adapter(tmp_path)
        adapter._get_updates_buf = "stale-cursor"

        async def always_rejected():
            await asyncio.sleep(0)
            return {"ret": -1}

        adapter._get_updates = always_rejected
        adapter._running = True
        task = asyncio.create_task(adapter._poll_loop())
        try:
            for _ in range(200):
                await asyncio.sleep(0.01)
                if adapter._consecutive_failures >= 2:
                    break
        finally:
            adapter._running = False
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        # 只自愈一次；之后进入退避与限频日志，不空转。
        assert adapter._sync_reset_attempts == 1
        assert adapter._consecutive_failures >= 2

    @pytest.mark.asyncio
    async def test_empty_response_body_is_treated_as_no_updates(self, tmp_path):
        adapter = _make_adapter(tmp_path)

        class _Resp:
            status_code = 200
            text = ""

            def raise_for_status(self):
                return None

            def json(self):
                raise ValueError("no json")

        class _Http:
            async def post(self, *args, **kwargs):
                return _Resp()

        adapter._http = _Http()

        resp = await adapter._get_updates()

        assert resp["ret"] == 0
        assert resp["msgs"] == []
