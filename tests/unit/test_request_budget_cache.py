"""请求前 body 预算估算的叶子缓存：数值不变，重复请求退化为字典查询。"""

from __future__ import annotations

import pytest

from openkitsune.core.context_utils import estimate_tokens
from openkitsune.llm import request_budget as rb


@pytest.fixture(autouse=True)
def _reset_leaf_cache():
    rb._LEAF_TOKEN_CACHE.clear()
    rb._leaf_cache_chars = 0
    yield
    rb._LEAF_TOKEN_CACHE.clear()
    rb._leaf_cache_chars = 0


def _reference(value) -> int:
    """旧实现（每次调用都逐字符估算）的等价副本。"""
    if isinstance(value, dict):
        kind = value.get("type")
        if isinstance(kind, str):
            if kind in {"image", "image_url", "input_image"}:
                return 1600
            if kind in {"video", "video_url"}:
                return 4800
        return sum(estimate_tokens(str(k)) + _reference(v) for k, v in value.items()) + 4
    if isinstance(value, list):
        return sum(_reference(v) for v in value) + 2
    return estimate_tokens(str(value))


def _sample_body() -> dict:
    return {
        "model": "test",
        "max_tokens": 4096,
        "messages": [
            {"role": "system", "content": "系统提示词" * 50},
            {"role": "user", "content": "帮我看看这个文件" * 10},
            {
                "role": "tool",
                "tool_call_id": "t1",
                "content": "文件内容" * 200,
            },
        ],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "description": "读取文件" * 5,
                    "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
                },
            }
        ],
    }


def test_estimate_matches_legacy_formula():
    body = _sample_body()

    assert rb._estimated_body_tokens(body) == _reference(body)


def test_repeat_requests_hit_the_leaf_cache(monkeypatch):
    body = _sample_body()
    calls = {"n": 0}
    real = rb.estimate_tokens

    def _counting(text):
        calls["n"] += 1
        return real(text)

    monkeypatch.setattr(rb, "estimate_tokens", _counting)

    first = rb._estimated_body_tokens(body)
    first_calls = calls["n"]
    second = rb._estimated_body_tokens(body)

    assert first == second == _reference(body)
    assert first_calls > 0
    # 第二次不再重扫任何文本叶子；仅个别非字符串标量（如 max_tokens）的
    # 临时 str() 会各多算一次，数量恒定且极短。
    assert calls["n"] - first_calls <= 2


def test_new_string_objects_still_produce_same_numbers():
    body = _sample_body()
    first = rb._estimated_body_tokens(body)

    rebuilt = {**body, "messages": [dict(m) for m in body["messages"]]}

    assert rb._estimated_body_tokens(rebuilt) == first


def test_cache_is_cleared_when_char_budget_exceeded(monkeypatch):
    monkeypatch.setattr(rb, "_LEAF_TOKEN_CACHE_MAX_CHARS", 5)

    rb._leaf_tokens("超过五个字符的文本")
    rb._leaf_tokens("另一段超过五个字符的文本")

    # 超限后整体清空，只保留最近一次插入（单条文本可以长于预算本身）
    assert len(rb._LEAF_TOKEN_CACHE) == 1
