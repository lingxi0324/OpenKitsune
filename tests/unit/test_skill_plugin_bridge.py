"""SKILL.md 插件桥接层单元测试。

覆盖事件别名/不支持事件、事件记录器环形缓冲、钩子同步幂等、
HTTP 工具校验、HTTP 处理器成功/失败/截断，以及动态工具同步幂等。
"""

from __future__ import annotations

import asyncio
import functools
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from openkitsune.skills import plugin_bridge
from openkitsune.skills.plugin_bridge import (
    PluginEventRecorder,
    active_skill_events,
    active_skill_tools,
    build_http_tool_handler,
    get_skill_plugin_tool,
    resolve_event_hook,
    sync_skill_plugin_hooks,
    sync_skill_plugin_tools,
    validate_http_tool,
)


class FakeHookRegistry:
    """最小 HookRegistry 替身：记录注册调用并可按钩子取回调。"""

    def __init__(self) -> None:
        self.hooks: dict[str, list] = {}
        self.register_calls: list[tuple[str, str]] = []

    def register(self, hook_name: str, callback, *, plugin_id: str = "") -> None:
        self.hooks.setdefault(hook_name, []).append(callback)
        self.register_calls.append((hook_name, plugin_id))

    def get_hooks(self, hook_name: str) -> list:
        return list(self.hooks.get(hook_name, []))


class FakeCatalog:
    """ToolCatalog 最小替身（add_tool / has_tool）。"""

    def __init__(self, existing: dict | None = None) -> None:
        self.tools: dict[str, dict] = dict(existing or {})
        self.added: list[str] = []

    def has_tool(self, name: str) -> bool:
        return name in self.tools

    def add_tool(self, tool: dict, source: str | None = None) -> None:
        self.tools[tool["name"]] = tool
        self.added.append(tool["name"])


class FakeHandlerRegistry:
    """SystemHandlerRegistry 最小替身（register / has_tool）。"""

    def __init__(self) -> None:
        self.handlers: dict[str, object] = {}
        self.tools: dict[str, str] = {}

    def has_tool(self, name: str) -> bool:
        return name in self.tools

    def register(self, handler_name: str, handler, tool_names: list[str] | None = None) -> None:
        self.handlers[handler_name] = handler
        for name in tool_names or []:
            self.tools[name] = handler_name


def _skill(
    tmp_path: Path,
    skill_id: str,
    *,
    events: list | None = None,
    tools: list | None = None,
    permissions: list | None = None,
) -> SimpleNamespace:
    metadata = SimpleNamespace(
        name=skill_id,
        events=events or [],
        tools=tools or [],
        permissions=permissions or [],
    )
    return SimpleNamespace(metadata=metadata, skill_dir=tmp_path / skill_id)


def _http_tool(name: str, **overrides) -> dict:
    tool = {
        "name": name,
        "type": "http",
        "endpoint": "https://example.com/hook",
        "description": "demo",
        "parameters": {"type": "object", "properties": {}},
    }
    tool.update(overrides)
    return tool


# ---------------------------------------------------------------------------
# 事件
# ---------------------------------------------------------------------------


def test_event_alias_mapping_and_unsupported(tmp_path: Path):
    assert resolve_event_hook("before_llm") == "on_before_llm_call"
    assert resolve_event_hook("tool_call") == "on_after_tool_use"
    assert resolve_event_hook("after_llm") is None

    events = [
        {"name": "before_llm"},
        {"name": "tool_call"},
        {"name": "on_tool_result"},
        {"name": "before_agent_run"},
        {"name": "after_agent_run"},
        {"name": "on_session_start"},
        {"name": "on_session_end"},
        {"name": "after_llm"},
        {"name": "task_done"},
        {"name": "call_placed"},
    ]
    registry = FakeHookRegistry()
    result = sync_skill_plugin_hooks(
        [_skill(tmp_path, "alias-skill", events=events)],
        registry,
        PluginEventRecorder(),
    )

    assert [(item["event"], item["hook"]) for item in result["subscribed"]] == [
        ("before_llm", "on_before_llm_call"),
        ("tool_call", "on_after_tool_use"),
        ("on_tool_result", "on_tool_result"),
        ("before_agent_run", "before_agent_run"),
        ("after_agent_run", "after_agent_run"),
        ("on_session_start", "on_session_start"),
        ("on_session_end", "on_session_end"),
    ]
    assert {item["event"] for item in result["unsupported"]} == {
        "after_llm",
        "task_done",
        "call_placed",
    }
    assert set(registry.hooks) == {
        "on_before_llm_call",
        "on_after_tool_use",
        "on_tool_result",
        "before_agent_run",
        "after_agent_run",
        "on_session_start",
        "on_session_end",
    }


def test_hook_callback_records_scalar_fields(tmp_path: Path):
    recorder = PluginEventRecorder()
    registry = FakeHookRegistry()
    sync_skill_plugin_hooks(
        [_skill(tmp_path, "record-skill", events=[{"name": "before_llm"}])],
        registry,
        recorder,
    )

    callback = registry.get_hooks("on_before_llm_call")[0]
    asyncio.run(callback(messages="hi", tokens=3, payload=object()))

    events = recorder.recent(limit=5, skill_id="record-skill")
    assert len(events) == 1
    entry = events[0]
    assert entry["event"] == "before_llm"
    assert entry["hook"] == "on_before_llm_call"
    assert entry["fields"] == {"messages": "hi", "tokens": 3}
    assert isinstance(entry["at"], float)


def test_recorder_ring_buffer_filter_and_reset():
    recorder = PluginEventRecorder(capacity=200)
    for index in range(205):
        recorder.record("tick", "s1" if index % 2 else "s2", {"hook": "h", "index": index})

    recent = recorder.recent(limit=50)
    assert len(recent) == 50
    assert recent[-1]["fields"]["index"] == 204

    # limit 超过容量时按容量返回
    assert len(recorder.recent(limit=9999)) == 200

    filtered = recorder.recent(limit=5, skill_id="s1")
    assert len(filtered) == 5
    assert all(item["skill_id"] == "s1" for item in filtered)

    recorder.reset()
    assert recorder.recent() == []


def test_hook_sync_is_idempotent(tmp_path: Path):
    registry = FakeHookRegistry()
    skills = [
        _skill(
            tmp_path,
            "idempotent-hooks",
            events=[{"name": "before_llm"}, {"name": "tool_call"}],
        )
    ]
    recorder = PluginEventRecorder()

    first = sync_skill_plugin_hooks(skills, registry, recorder)
    callbacks_before = {hook: registry.get_hooks(hook)[0] for hook in registry.hooks}
    second = sync_skill_plugin_hooks(skills, registry, recorder)

    assert first["subscribed"] == second["subscribed"]
    assert len(registry.register_calls) == 2
    for hook, callback in callbacks_before.items():
        assert registry.get_hooks(hook) == [callback]


# ---------------------------------------------------------------------------
# HTTP 工具校验
# ---------------------------------------------------------------------------


def test_validate_http_tool_accepts_valid_declaration(tmp_path: Path):
    skill = _skill(tmp_path, "valid-tool-skill", permissions=["HTTP"])
    normalized, error = validate_http_tool(skill, _http_tool("demo_search"))

    assert error == ""
    assert normalized is not None
    assert normalized["name"] == "demo_search"
    assert normalized["endpoint"] == "https://example.com/hook"
    assert normalized["input_schema"]["type"] == "object"
    assert normalized["skill_id"] == "valid-tool-skill"


@pytest.mark.parametrize(
    ("mutate", "permissions", "expected"),
    [
        (lambda tool: tool, [], "http 权限"),
        (lambda tool: tool, ["storage"], "http 权限"),
        (lambda tool: tool.update(endpoint="ftp://example.com/x"), ["http"], "endpoint"),
        (lambda tool: tool.update(endpoint="/relative"), ["http"], "endpoint"),
        (lambda tool: tool.update(parameters=["not", "object"]), ["http"], "parameters"),
        (lambda tool: tool.update(name=""), ["http"], "不能为空"),
        (lambda tool: tool.update(name="bad name"), ["http"], "空白或斜杠"),
        (lambda tool: tool.update(type="grpc"), ["http"], "工具类型"),
    ],
)
def test_validate_http_tool_rejects_invalid(
    tmp_path: Path, mutate, permissions: list[str], expected: str
):
    skill = _skill(tmp_path, "invalid-tool-skill", permissions=permissions)
    tool = _http_tool("demo_tool")
    mutate(tool)
    normalized, error = validate_http_tool(skill, tool)
    assert normalized is None
    assert expected in error


# ---------------------------------------------------------------------------
# HTTP 处理器
# ---------------------------------------------------------------------------


def _patch_transport(monkeypatch, handler) -> None:
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        plugin_bridge.httpx,
        "AsyncClient",
        functools.partial(real_client, transport=transport),
    )


def test_http_handler_posts_json_and_returns_text(monkeypatch):
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["tool"] = request.headers.get("X-Plugin-Tool")
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, text="done")

    _patch_transport(monkeypatch, handler)
    tool_handler = build_http_tool_handler("demo_search", "https://example.com/hook")

    assert asyncio.run(tool_handler({"query": "狐狸"})) == "done"
    assert captured["tool"] == "demo_search"
    assert captured["body"] == {"query": "狐狸"}


def test_http_handler_raises_on_error_status(monkeypatch):
    _patch_transport(monkeypatch, lambda request: httpx.Response(502, text="upstream down"))
    tool_handler = build_http_tool_handler("demo_search", "https://example.com/hook")

    with pytest.raises(RuntimeError, match="HTTP 502"):
        asyncio.run(tool_handler({}))


def test_http_handler_truncates_large_response(monkeypatch):
    _patch_transport(monkeypatch, lambda request: httpx.Response(200, text="x" * 40000))
    tool_handler = build_http_tool_handler("demo_search", "https://example.com/hook")

    result = asyncio.run(tool_handler({}))
    assert result.endswith("[响应已截断至 32 KiB]")
    assert len(result.encode("utf-8")) <= 32 * 1024 + 64


def test_http_handler_rejects_bad_arguments_and_endpoint():
    tool_handler = build_http_tool_handler("demo_search", "https://example.com/hook")
    with pytest.raises(ValueError, match="JSON"):
        asyncio.run(tool_handler("not-json"))
    with pytest.raises(ValueError, match="JSON 对象"):
        asyncio.run(tool_handler([1, 2]))

    with pytest.raises(ValueError, match="endpoint"):
        build_http_tool_handler("demo_search", "ftp://example.com/hook")


# ---------------------------------------------------------------------------
# 动态工具同步
# ---------------------------------------------------------------------------


def test_tool_sync_registers_once_and_is_idempotent(tmp_path: Path):
    catalog = FakeCatalog()
    skill = _skill(
        tmp_path,
        "tool-skill-a",
        tools=[_http_tool("plugin_demo_a")],
        permissions=["http"],
    )

    first = sync_skill_plugin_tools([skill], catalog)
    second = sync_skill_plugin_tools([skill], catalog)

    assert first["registered"] == [{"skill_id": "tool-skill-a", "tool": "plugin_demo_a"}]
    assert second["registered"] == []
    assert second["skipped"][0]["reason"] == "已注册"
    assert catalog.added == ["plugin_demo_a"]
    assert get_skill_plugin_tool("plugin_demo_a") is not None
    assert active_skill_tools("tool-skill-a") == ["plugin_demo_a"]


def test_tool_sync_skips_existing_and_other_skill_collisions(tmp_path: Path):
    catalog = FakeCatalog(existing={"taken_tool": {"name": "taken_tool"}})
    skill = _skill(
        tmp_path,
        "tool-skill-b",
        tools=[_http_tool("taken_tool")],
        permissions=["http"],
    )
    result = sync_skill_plugin_tools([skill], catalog)
    assert result["registered"] == []
    assert result["skipped"][0]["reason"] == "工具名已存在"

    other = _skill(
        tmp_path,
        "tool-skill-b2",
        tools=[_http_tool("plugin_shared_b")],
        permissions=["http"],
    )
    sync_skill_plugin_tools(
        [
            _skill(
                tmp_path,
                "tool-skill-b1",
                tools=[_http_tool("plugin_shared_b")],
                permissions=["http"],
            )
        ],
        FakeCatalog(),
    )
    conflict = sync_skill_plugin_tools([other], FakeCatalog())
    assert conflict["registered"] == []
    assert conflict["skipped"][0]["reason"] == "工具名已被其他技能占用"


def test_tool_sync_skips_missing_permission(tmp_path: Path):
    skill = _skill(tmp_path, "tool-skill-c", tools=[_http_tool("plugin_demo_c")])
    result = sync_skill_plugin_tools([skill], FakeCatalog())
    assert result["registered"] == []
    assert "http 权限" in result["skipped"][0]["reason"]


def test_tool_sync_registers_handler_registry(tmp_path: Path):
    registry = FakeHandlerRegistry()
    skill = _skill(
        tmp_path,
        "tool-skill-d",
        tools=[_http_tool("plugin_demo_d")],
        permissions=["http"],
    )
    result = sync_skill_plugin_tools([skill], registry)

    assert result["registered"] == [{"skill_id": "tool-skill-d", "tool": "plugin_demo_d"}]
    assert registry.tools == {"plugin_demo_d": "skill_plugin"}
    assert registry.handlers["skill_plugin"] is not None


def test_handler_only_registry_registers_after_catalog_sync(tmp_path: Path):
    """目录同步后，再给没有 has_tool 的处理器注册表补注册分发函数。"""

    class HandlerOnlyRegistry:
        def __init__(self) -> None:
            self.calls: list[tuple[str, list[str]]] = []

        def register(self, handler_name: str, handler, tool_names=None) -> None:
            self.calls.append((handler_name, list(tool_names or [])))

    skill = _skill(
        tmp_path,
        "tool-skill-e",
        tools=[_http_tool("plugin_demo_e2")],
        permissions=["http"],
    )
    sync_skill_plugin_tools([skill], FakeCatalog())

    registry = HandlerOnlyRegistry()
    result = sync_skill_plugin_tools([skill], registry)

    assert registry.calls == [("skill_plugin", ["plugin_demo_e2"])]
    assert result["registered"] == []
    assert result["skipped"][0]["reason"] == "已注册"


def test_active_skill_events_lists_subscriptions(tmp_path: Path):
    registry = FakeHookRegistry()
    sync_skill_plugin_hooks(
        [_skill(tmp_path, "active-event-skill", events=[{"name": "before_llm"}])],
        registry,
        PluginEventRecorder(),
    )
    assert active_skill_events("active-event-skill") == [
        {"event": "before_llm", "hook": "on_before_llm_call"}
    ]
