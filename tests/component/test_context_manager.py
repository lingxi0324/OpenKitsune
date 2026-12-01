"""L2 Component Tests: ContextManager compression and message grouping."""

import pytest

from openkitsune.agent.context import ContextManager


@pytest.fixture
def ctx_manager(mock_brain):
    mock_brain.llm_client.set_default_response("Summary: earlier conversation discussed Python.")
    return ContextManager(brain=mock_brain)


class TestEstimateTokens:
    def test_empty(self, ctx_manager):
        assert ctx_manager.estimate_tokens("") == 0

    def test_english(self, ctx_manager):
        tokens = ctx_manager.estimate_tokens("hello world test")
        assert tokens > 0

    def test_chinese(self, ctx_manager):
        tokens = ctx_manager.estimate_tokens("你好世界")
        assert tokens > 0

    def test_chinese_more_expensive(self, ctx_manager):
        en_tokens = ctx_manager.estimate_tokens("a" * 100)
        cn_tokens = ctx_manager.estimate_tokens("你" * 100)
        assert cn_tokens > en_tokens


class TestEstimateMessagesTokens:
    def test_empty_list(self, ctx_manager):
        tokens = ctx_manager.estimate_messages_tokens([])
        assert tokens >= 1

    def test_single_message(self, ctx_manager):
        msgs = [{"role": "user", "content": "Hello"}]
        tokens = ctx_manager.estimate_messages_tokens(msgs)
        assert tokens > 10  # at least overhead

    def test_includes_overhead(self, ctx_manager):
        msgs = [
            {"role": "user", "content": "Hi"},
            {"role": "assistant", "content": "Hello"},
        ]
        tokens = ctx_manager.estimate_messages_tokens(msgs)
        assert tokens >= 20  # 10 per message overhead

    def test_list_content(self, ctx_manager):
        msgs = [
            {"role": "user", "content": [{"type": "text", "text": "Hello"}]},
        ]
        tokens = ctx_manager.estimate_messages_tokens(msgs)
        assert tokens > 0


class TestGroupMessages:
    def test_empty(self):
        assert ContextManager.group_messages([]) == []

    def test_simple_messages(self):
        msgs = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello"},
        ]
        groups = ContextManager.group_messages(msgs)
        assert len(groups) == 2
        assert groups[0] == [msgs[0]]
        assert groups[1] == [msgs[1]]

    def test_tool_call_and_result_grouped(self):
        msgs = [
            {"role": "user", "content": "search files"},
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "Let me search."},
                    {"type": "tool_use", "id": "t1", "name": "search", "input": {"q": "x"}},
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "t1", "content": "Found 3 files"},
                ],
            },
            {"role": "assistant", "content": "Found 3 files for you."},
        ]
        groups = ContextManager.group_messages(msgs)
        assert len(groups) == 3
        assert len(groups[1]) == 2  # tool_call + tool_result together

    def test_multiple_tool_results_grouped(self):
        msgs = [
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "t1", "name": "a", "input": {}},
                    {"type": "tool_use", "id": "t2", "name": "b", "input": {}},
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "t1", "content": "r1"},
                    {"type": "tool_result", "tool_use_id": "t2", "content": "r2"},
                ],
            },
        ]
        groups = ContextManager.group_messages(msgs)
        assert len(groups) == 1
        assert len(groups[0]) == 2

    def test_tool_role_messages_grouped(self):
        msgs = [
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "t1", "name": "a", "input": {}},
                ],
            },
            {"role": "tool", "content": "result", "tool_use_id": "t1"},
        ]
        groups = ContextManager.group_messages(msgs)
        assert len(groups) == 1
        assert len(groups[0]) == 2

    def test_non_tool_assistant_stays_separate(self):
        msgs = [
            {"role": "assistant", "content": "just text, no tools"},
            {"role": "user", "content": "ok"},
        ]
        groups = ContextManager.group_messages(msgs)
        assert len(groups) == 2


class TestCompressIfNeeded:
    async def test_short_conversation_not_compressed(self, ctx_manager):
        msgs = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello"},
        ]
        result = await ctx_manager.compress_if_needed(msgs, max_tokens=100000)
        assert len(result) == 2

    async def test_returns_list(self, ctx_manager):
        msgs = [{"role": "user", "content": "test"}]
        result = await ctx_manager.compress_if_needed(msgs, max_tokens=100000)
        assert isinstance(result, list)


class TestTokenEstimationCache:
    def test_estimate_tokens_caches_identical_text(self, ctx_manager, monkeypatch):
        from openkitsune.core import _context_runtime as rt

        calls = {"n": 0}
        real = rt._shared_estimate_tokens

        def _counting(text):
            calls["n"] += 1
            return real(text)

        monkeypatch.setattr(rt, "_shared_estimate_tokens", _counting)
        text = "系统提示词" * 100

        first = ctx_manager.estimate_tokens(text)
        second = ctx_manager.estimate_tokens(text)

        assert first == second
        assert calls["n"] == 1

    def test_estimate_tokens_distinguishes_different_text(self, ctx_manager, monkeypatch):
        from openkitsune.core import _context_runtime as rt

        calls = {"n": 0}
        real = rt._shared_estimate_tokens

        def _counting(text):
            calls["n"] += 1
            return real(text)

        monkeypatch.setattr(rt, "_shared_estimate_tokens", _counting)

        assert ctx_manager.estimate_tokens("hello") == ctx_manager.estimate_tokens("hello")
        ctx_manager.estimate_tokens("hello world")
        assert calls["n"] == 2

    def test_estimate_tools_tokens_caches_same_list(self, ctx_manager, monkeypatch):
        from openkitsune.core import _context_runtime as rt

        calls = {"n": 0}
        real_json = rt.json

        class _JsonSpy:
            def dumps(self, *args, **kwargs):
                calls["n"] += 1
                return real_json.dumps(*args, **kwargs)

        monkeypatch.setattr(rt, "json", _JsonSpy())
        tools = [
            {
                "name": "read_file",
                "description": "read",
                "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}},
            }
        ]

        first = ctx_manager.estimate_tools_tokens(tools)
        second = ctx_manager.estimate_tools_tokens(tools)

        assert first == second > 0
        assert calls["n"] == 1

        other = [
            {
                "name": "write_file",
                "description": "write",
                "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}},
            }
        ]
        assert ctx_manager.estimate_tools_tokens(other) > 0
        assert calls["n"] == 2


class TestToolCallsKeyCache:
    def test_tool_calls_key_is_computed_once_per_object(self, ctx_manager, monkeypatch):
        from openkitsune.core import _context_runtime as rt

        calls = {"n": 0}
        real_json = rt.json

        class _JsonSpy:
            def dumps(self, *args, **kwargs):
                calls["n"] += 1
                return real_json.dumps(*args, **kwargs)

        monkeypatch.setattr(rt, "json", _JsonSpy())
        tool_calls = [
            {"id": "t1", "function": {"name": "read_file", "arguments": '{"path":"a"}'}}
        ]
        msg = {"role": "assistant", "content": "", "tool_calls": tool_calls}

        first = ctx_manager._estimate_single_message_tokens(msg)
        second = ctx_manager._estimate_single_message_tokens(msg)

        assert first == second > 0
        # 首次：构造缓存键 1 次 + 计算值 1 次；命中后不再序列化。
        assert calls["n"] == 2

    def test_tool_calls_key_invalidates_for_new_object(self, ctx_manager):
        first_calls = [{"id": "a", "function": {"name": "x", "arguments": "{}"}}]
        second_calls = [{"id": "b", "function": {"name": "x", "arguments": "{}"}}]

        key_a = ctx_manager._tool_calls_cache_key(first_calls)
        key_b = ctx_manager._tool_calls_cache_key(second_calls)

        assert key_a is not None and key_b is not None
        assert key_a != key_b


class TestMessageContentCacheKey:
    def test_list_content_key_is_structural(self, ctx_manager):
        key_a = ctx_manager._message_content_cache_key([{"type": "text", "text": "hello"}])
        key_b = ctx_manager._message_content_cache_key([{"type": "text", "text": "hello"}])
        key_c = ctx_manager._message_content_cache_key([{"type": "text", "text": "bye"}])

        assert key_a is not None
        assert key_a == key_b
        assert key_a != key_c

    def test_image_blocks_share_fixed_estimate_key(self, ctx_manager):
        block_a = [{"type": "image_url", "image_url": {"url": "data:a" + "A" * 64}}]
        block_b = [{"type": "image_url", "image_url": {"url": "data:b" + "B" * 64}}]

        assert ctx_manager._message_content_cache_key(
            block_a
        ) == ctx_manager._message_content_cache_key(block_b)

    def test_unsupported_block_skips_cache(self, ctx_manager):
        assert ctx_manager._message_content_cache_key([{"type": "audio", "data": b"x"}]) is None

    def test_estimate_is_stable_across_equivalent_messages(self, ctx_manager):
        msg = {"role": "user", "content": [{"type": "text", "text": "hello"}]}
        first = ctx_manager._estimate_single_message_tokens(msg)
        second = ctx_manager._estimate_single_message_tokens(dict(msg))
        assert first == second
