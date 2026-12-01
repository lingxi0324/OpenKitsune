"""TTS 异步引擎必须有硬超时，避免故障服务永久占用线程池 worker。"""

import asyncio

import pytest

from openkitsune.voice import tts


def test_engine_timeout_prefers_request_timeout():
    assert tts._engine_timeout_seconds({"request_timeout_seconds": 5}) == 5
    assert tts._engine_timeout_seconds({"timeout_seconds": 12}) == 12
    assert (
        tts._engine_timeout_seconds({"request_timeout_seconds": "7", "timeout_seconds": 12})
        == 7
    )
    assert tts._engine_timeout_seconds({}) == 60
    assert tts._engine_timeout_seconds({"timeout_seconds": "bad"}) == 60


def test_run_engine_times_out_instead_of_hanging(monkeypatch):
    async def _never_returns(text, output_path, cfg):
        await asyncio.sleep(3600)

    monkeypatch.setattr(tts, "_is_async_engine", lambda provider: True)

    with pytest.raises(TimeoutError):
        tts._run_engine(_never_returns, "hi", "out.mp3", {"timeout_seconds": 0.05}, "edge")


def test_run_engine_returns_engine_result(monkeypatch):
    async def _ok(text, output_path, cfg):
        return f"{text}:{output_path}"

    monkeypatch.setattr(tts, "_is_async_engine", lambda provider: True)

    assert (
        tts._run_engine(_ok, "hi", "out.mp3", {"timeout_seconds": 5}, "edge")
        == "hi:out.mp3"
    )
