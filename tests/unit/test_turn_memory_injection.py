"""「归一」：世界状态与关联记忆的唯一注入入口。"""

import asyncio

import pytest

from openkitsune.core._agent_runtime import Agent


def _agent() -> Agent:
    return Agent.__new__(Agent)


def test_injects_world_first_then_history_after_leading_system(monkeypatch):
    agent = _agent()
    monkeypatch.setattr(
        Agent, "_read_world_state_snapshot", classmethod(lambda cls, msg: "世界" * 40)
    )
    monkeypatch.setattr(
        Agent, "_read_history_memory_snapshot", classmethod(lambda cls, msg: "【相关历史记忆】\n记忆")
    )
    messages = [
        {"role": "system", "content": "推理骨架"},
        {"role": "user", "content": "你好"},
    ]

    asyncio.run(agent._inject_turn_memory_context(messages, "你好", session_id="s1"))

    contents = [m["content"] for m in messages]
    assert contents[0].startswith("【世界状态上下文】")
    assert contents[1] == "推理骨架"
    assert contents[2].startswith("【相关历史记忆】")
    assert contents[3] == "你好"


def test_is_idempotent_when_markers_already_present(monkeypatch):
    calls: list[str] = []

    def _reader(cls, msg):
        calls.append(msg)
        return "重复"

    monkeypatch.setattr(Agent, "_read_world_state_snapshot", classmethod(_reader))
    monkeypatch.setattr(Agent, "_read_history_memory_snapshot", classmethod(_reader))
    messages = [
        {"role": "system", "content": "【世界状态上下文】\n已有"},
        {"role": "system", "content": "【记忆演化时间线】\n已有"},
        {"role": "user", "content": "你好"},
    ]

    asyncio.run(_agent()._inject_turn_memory_context(messages, "你好"))

    assert calls == []
    assert len(messages) == 3


def test_history_injected_at_head_when_world_is_empty(monkeypatch):
    monkeypatch.setattr(Agent, "_read_world_state_snapshot", classmethod(lambda cls, msg: ""))
    monkeypatch.setattr(
        Agent, "_read_history_memory_snapshot", classmethod(lambda cls, msg: "【当前世界实体图谱】\n图")
    )
    messages = [{"role": "user", "content": "你好"}]

    asyncio.run(_agent()._inject_turn_memory_context(messages, "你好"))

    assert messages[0]["content"].startswith("【当前世界实体图谱】")
    assert messages[1]["content"] == "你好"


def test_reader_failure_does_not_break_turn(monkeypatch):
    def _boom(cls, msg):
        raise RuntimeError("okmem down")

    monkeypatch.setattr(Agent, "_read_world_state_snapshot", classmethod(_boom))
    monkeypatch.setattr(Agent, "_read_history_memory_snapshot", classmethod(_boom))
    messages = [{"role": "user", "content": "你好"}]

    asyncio.run(_agent()._inject_turn_memory_context(messages, "你好"))

    assert messages == [{"role": "user", "content": "你好"}]


def test_okmem_paths_follow_env_home(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENKITSUNE_OKMEM_HOME", str(tmp_path))

    root, db_path = Agent._okmem_paths()

    assert root == str(tmp_path)
    assert db_path.endswith("data/okmem/memory.db") or db_path.endswith(
        "data\\okmem\\memory.db"
    )


def test_world_state_snapshot_uses_shared_db_path(monkeypatch):
    seen: dict[str, str] = {}

    _, expected_db = Agent._okmem_paths()
    world_model = pytest.importorskip("okmem.world_model")

    def _fake_get(db, user_input=""):
        seen["db"] = db
        return "快照"

    monkeypatch.setattr(world_model, "get_world_state_cached", _fake_get)

    assert Agent._read_world_state_snapshot("你好") == "快照"
    assert seen["db"] == expected_db


def test_returns_true_when_recall_block_is_injected(monkeypatch):
    monkeypatch.setattr(Agent, "_read_world_state_snapshot", classmethod(lambda cls, msg: ""))
    monkeypatch.setattr(
        Agent, "_read_history_memory_snapshot", classmethod(lambda cls, msg: "【相关历史记忆】\n记忆")
    )
    messages = [{"role": "user", "content": "你好"}]

    injected = asyncio.run(_agent()._inject_turn_memory_context(messages, "你好"))

    assert injected is True


def test_returns_false_when_only_graph_and_timeline_injected(monkeypatch):
    monkeypatch.setattr(Agent, "_read_world_state_snapshot", classmethod(lambda cls, msg: ""))
    monkeypatch.setattr(
        Agent,
        "_read_history_memory_snapshot",
        classmethod(lambda cls, msg: "【当前世界实体图谱】\n图\n\n【记忆演化时间线】\n线"),
    )
    messages = [{"role": "user", "content": "你好"}]

    injected = asyncio.run(_agent()._inject_turn_memory_context(messages, "你好"))

    # 只有图谱/时间线、没有结论记忆块时，prompt 侧仍保留外部记忆召回。
    assert injected is False


@pytest.mark.parametrize("leading_system", [0, 1, 3])
def test_insert_after_leading_system_respects_block(leading_system):
    messages = [{"role": "system", "content": f"sys{i}"} for i in range(leading_system)]
    messages.append({"role": "user", "content": "u"})

    Agent._inject_after_leading_system(messages, {"role": "system", "content": "mem"})

    assert messages[leading_system]["content"] == "mem"
    assert messages[-1]["content"] == "u"


class TestTrimRecallItems:
    """「归一」：关联记忆的预算必须由消费端兜底执行。"""

    def test_short_text_is_unchanged(self):
        text = "[L2 结论记忆]\n#1 [semantic] 短记忆"

        trimmed, cut = Agent._trim_recall_items(text, 1200)

        assert trimmed == text
        assert cut is False

    def test_long_text_is_cut_on_line_boundary_within_budget(self):
        lines = ["[L2 结论记忆]"] + [f"#{i} [semantic] " + "记" * 40 for i in range(20)]
        text = "\n".join(lines)

        trimmed, cut = Agent._trim_recall_items(text, 200)

        assert cut is True
        assert len(trimmed) <= 200
        # 不得从条目中间截断
        assert all(line.startswith(("#", "[L2")) for line in trimmed.splitlines())
        assert trimmed.splitlines()[-1] in text

    def test_empty_or_zero_budget_returns_empty(self):
        assert Agent._trim_recall_items("", 100) == ("", False)
        assert Agent._trim_recall_items("abc", 0) == ("abc", False)

    def test_default_budget_constant_is_bounded(self):
        assert 0 < Agent._HISTORY_MEMORY_RECALL_CHARS <= 2000
