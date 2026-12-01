"""microcompact 指纹缓存：同一结果块重复清理不再重复 JSON + sha256。"""

import hashlib as _hashlib

from openkitsune.core import microcompact as mc


def _big_result_messages() -> list[dict]:
    tool_use = {
        "role": "assistant",
        "content": [
            {"type": "tool_use", "id": "t1", "name": "read_file", "input": {"path": "a"}}
        ],
    }
    result = {
        "role": "user",
        "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "X" * 9000}],
    }
    # 结果必须不在最后 3 条内，才会进入去重分支
    return [
        {"role": "user", "content": "u0"},
        tool_use,
        result,
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a2"},
        {"role": "user", "content": "u2"},
    ]


def _hash_spy(monkeypatch):
    calls = {"n": 0}
    real_sha256 = _hashlib.sha256

    class _HashSpy:
        def sha256(self, data=b""):
            calls["n"] += 1
            return real_sha256(data)

    monkeypatch.setattr(mc, "hashlib", _HashSpy())
    return calls


def test_fingerprint_computed_once_for_same_block(monkeypatch):
    calls = _hash_spy(monkeypatch)
    messages = _big_result_messages()

    mc.microcompact(messages)
    mc.microcompact(messages)

    assert calls["n"] == 1


def test_fingerprint_recomputed_when_result_changes(monkeypatch):
    calls = _hash_spy(monkeypatch)
    messages = _big_result_messages()

    mc.microcompact(messages)
    messages[2]["content"][0]["content"] = "Y" * 9000
    mc.microcompact(messages)

    assert calls["n"] == 2


def test_identical_results_still_deduped(monkeypatch):
    _hash_spy(monkeypatch)
    messages = [
        {"role": "user", "content": "u0"},
        {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": "t1", "name": "read_file", "input": {"path": "a"}},
                {"type": "tool_use", "id": "t2", "name": "read_file", "input": {"path": "a"}},
            ],
        },
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "SAME" * 50}],
        },
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "t2", "content": "SAME" * 50}],
        },
        {"role": "assistant", "content": "a"},
        {"role": "user", "content": "u"},
        {"role": "assistant", "content": "a2"},
    ]

    mc.microcompact(messages)

    assert "identical tool result" in messages[3]["content"][0]["content"]
