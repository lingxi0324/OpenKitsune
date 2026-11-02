"""SKILL.md 插件规范 → hooks / 动态工具桥接。

XiaoZhi（Go）插件规范里的事件与 HTTP 工具在 OpenKitsune 没有直接对应物，
本模块负责把两者接到现有的插件钩子与工具机制上：

- 事件：``plugins.hooks.HookRegistry``（``HOOK_NAMES`` / ``register`` / ``dispatch``）。
- 工具：``tools.catalog.ToolCatalog``（``add_tool`` / ``has_tool`` / ``get_tool_info``）
  与 ``tools.handlers.SystemHandlerRegistry``（``register`` / ``execute_by_tool``）。

OpenKitsune 的工具执行统一走 ``SystemHandlerRegistry.execute_by_tool``，
而 LLM 可见的工具定义来自 ``Agent._tools`` / ``ToolCatalog``。两者都可以在
运行期动态追加，因此这里不依赖完整 Agent 实例：``DynamicToolCatalog`` 负责
保存动态工具定义与处理器，模块级 ``get_skill_plugin_tool(name)`` 供接线点取用。
"""

from __future__ import annotations

import json
import logging
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from ..plugins.hooks import HOOK_NAMES, HookRegistry

logger = logging.getLogger(__name__)

_EVENT_BUFFER_SIZE = 200
_MAX_RESPONSE_BYTES = 32 * 1024
_HTTP_TIMEOUT = 20.0
_PLUGIN_HANDLER_NAME = "skill_plugin"
_TRUNCATION_MARKER = "\n[响应已截断至 32 KiB]"

# XiaoZhi 事件名 → OpenKitsune 钩子名。仅映射语义一致的项；
# 其余 XiaoZhi 事件（after_llm / task_done / call_*）在 OpenKitsune 没有
# 对应生命周期节点，必须显式报告为 unsupported，不能静默丢弃。
EVENT_ALIASES: dict[str, str] = {
    "before_llm": "on_before_llm_call",
    "tool_call": "on_after_tool_use",
    "on_tool_result": "on_tool_result",
    "before_agent_run": "before_agent_run",
    "after_agent_run": "after_agent_run",
    "on_session_start": "on_session_start",
    "on_session_end": "on_session_end",
}

_ALLOWED_TOOL_TYPES = frozenset({"http", "sidecar", "webhook"})


class PluginEventRecorder:
    """有界环形缓冲，记录技能插件钩子实际收到的事件。

    只保存最近 ``capacity`` 条，避免长期运行累积内存。``record`` 与
    ``recent`` 都是线程安全的轻量操作（deque append 原子；读取时复制快照）。
    """

    def __init__(self, capacity: int = _EVENT_BUFFER_SIZE) -> None:
        self._capacity = max(1, int(capacity))
        self._events: deque[dict[str, Any]] = deque(maxlen=self._capacity)

    def record(self, event: str, skill_id: str, fields: dict | None = None) -> dict[str, Any]:
        """记录一条事件，返回写入的条目。"""
        payload = dict(fields) if isinstance(fields, dict) else {}
        hook = str(payload.pop("hook", "") or "")
        entry: dict[str, Any] = {
            "event": str(event or ""),
            "hook": hook,
            "skill_id": str(skill_id or ""),
            "at": time.time(),
            "fields": payload,
        }
        self._events.append(entry)
        return entry

    def recent(self, limit: int = 50, skill_id: str | None = None) -> list[dict[str, Any]]:
        """返回最近 ``limit`` 条事件（按时间升序）；可按 skill_id 过滤。"""
        try:
            count = int(limit)
        except (TypeError, ValueError):
            count = 50
        count = max(1, min(count, self._capacity))
        snapshot = list(self._events)
        if skill_id:
            snapshot = [item for item in snapshot if item.get("skill_id") == skill_id]
        return snapshot[-count:]

    def reset(self) -> None:
        self._events.clear()


_recorder = PluginEventRecorder()


def get_skill_plugin_recorder() -> PluginEventRecorder:
    """返回进程级事件记录器（API 与运行时共用）。"""
    return _recorder


# ---------------------------------------------------------------------------
# 事件钩子
# ---------------------------------------------------------------------------

# (skill_id, hook) -> {"callback": cb, "event": 原始事件名}
_HOOK_REGISTRATIONS: dict[tuple[str, str], dict[str, Any]] = {}

_DEFAULT_HOOK_REGISTRY: HookRegistry | None = None


def get_skill_plugin_hook_registry() -> HookRegistry:
    """返回技能插件专用的兜底 HookRegistry（Agent 未提供插件管理器时使用）。"""
    global _DEFAULT_HOOK_REGISTRY
    if _DEFAULT_HOOK_REGISTRY is None:
        _DEFAULT_HOOK_REGISTRY = HookRegistry()
    return _DEFAULT_HOOK_REGISTRY


def resolve_event_hook(event_name: str) -> str | None:
    """把 XiaoZhi 事件名解析为 OpenKitsune 钩子名；无法映射时返回 None。"""
    name = str(event_name or "").strip()
    if not name:
        return None
    mapped = EVENT_ALIASES.get(name)
    if mapped and mapped in HOOK_NAMES:
        return mapped
    if name in HOOK_NAMES:
        return name
    return None


def _skill_id(skill: Any) -> str:
    """解析技能 id：优先技能目录名（与 SkillLoader._loaded_skills 键一致）。"""
    skill_dir = getattr(skill, "skill_dir", None)
    if skill_dir is not None:
        try:
            return Path(skill_dir).name
        except Exception:
            pass
    metadata = getattr(skill, "metadata", None)
    source = metadata if metadata is not None else skill
    return str(getattr(source, "name", "") or "")


def _metadata(skill: Any) -> Any:
    return getattr(skill, "metadata", None) or skill


def _declared_events(skill: Any) -> list[str]:
    events = getattr(_metadata(skill), "events", None) or []
    names: list[str] = []
    for item in events:
        if isinstance(item, dict):
            name = str(item.get("name") or "").strip()
        else:
            name = str(item or "").strip()
        if name:
            names.append(name)
    return names


def _snapshot_fields(kwargs: dict[str, Any]) -> dict[str, Any]:
    """只保留可 JSON 化的标量字段，避免把大对象塞进环形缓冲。"""
    fields: dict[str, Any] = {}
    for key in sorted(kwargs)[:12]:
        value = kwargs[key]
        if isinstance(value, str):
            fields[key] = value[:200]
        elif isinstance(value, (int, float)) or value is None:
            fields[key] = value
    return fields


def _build_hook_callback(
    skill_id: str,
    hook: str,
    event_name: str,
    recorder: PluginEventRecorder,
) -> Callable:
    async def _callback(**kwargs) -> None:
        try:
            recorder.record(
                event_name,
                skill_id,
                {"hook": hook, **_snapshot_fields(kwargs)},
            )
        except Exception:  # pragma: no cover - 记录失败不能影响主流程
            logger.debug("技能插件事件记录失败: %s/%s", skill_id, hook, exc_info=True)

    return _callback


def _registry_has(registry: Any, hook: str, callback: Callable) -> bool:
    getter = getattr(registry, "get_hooks", None)
    if not callable(getter):
        return False
    try:
        return callback in getter(hook)
    except Exception:
        return False


def sync_skill_plugin_hooks(
    skills: Any,
    hook_registry: HookRegistry | None,
    recorder: PluginEventRecorder | None,
) -> dict[str, list]:
    """把技能声明的插件事件注册到钩子注册表。

    幂等：同一 ``(skill_id, hook)`` 只注册一次，重复同步复用同一个回调对象。
    """
    subscribed: list[dict[str, str]] = []
    unsupported: list[dict[str, str]] = []
    registry = hook_registry
    sink = recorder or _recorder

    for skill in skills or []:
        skill_id = _skill_id(skill)
        if not skill_id:
            continue
        seen_hooks: set[str] = set()
        for event_name in _declared_events(skill):
            hook = resolve_event_hook(event_name)
            if hook is None:
                unsupported.append({"skill_id": skill_id, "event": event_name})
                continue
            if hook in seen_hooks:
                continue
            seen_hooks.add(hook)
            key = (skill_id, hook)
            entry = _HOOK_REGISTRATIONS.get(key)
            if registry is None:
                registry = get_skill_plugin_hook_registry()
            if entry is not None:
                callback = entry["callback"]
                if not _registry_has(registry, hook, callback):
                    registry.register(hook, callback, plugin_id=f"skill:{skill_id}")
            else:
                callback = _build_hook_callback(skill_id, hook, event_name, sink)
                registry.register(hook, callback, plugin_id=f"skill:{skill_id}")
                _HOOK_REGISTRATIONS[key] = {"callback": callback, "event": event_name}
            subscribed.append({"skill_id": skill_id, "event": event_name, "hook": hook})

    return {"subscribed": subscribed, "unsupported": unsupported}


# ---------------------------------------------------------------------------
# HTTP 工具
# ---------------------------------------------------------------------------


def _validate_endpoint(endpoint: str) -> str:
    parsed = urlparse(str(endpoint or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("插件工具 endpoint 必须是 http/https 地址")
    return str(endpoint).strip()


def validate_http_tool(skill: Any, tool: dict) -> tuple[dict | None, str]:
    """校验单个插件工具声明，返回 ``(规范化定义, "")`` 或 ``(None, 中文错误)``。"""
    if not isinstance(tool, dict):
        return None, "工具声明必须是 JSON 对象"

    name = str(tool.get("name") or "").strip()
    if not name:
        return None, "插件工具名不能为空"
    if any(ch.isspace() for ch in name) or "/" in name or "\\" in name:
        return None, "插件工具名不能包含空白或斜杠"

    tool_type = str(tool.get("type") or "").strip().lower()
    if tool_type not in _ALLOWED_TOOL_TYPES:
        return None, f"不支持的插件工具类型: {tool_type or '(空)'}"

    endpoint = str(tool.get("endpoint") or "").strip()
    parsed = urlparse(endpoint)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None, "插件工具 endpoint 必须是 http/https 地址"

    parameters = tool.get("parameters")
    if not isinstance(parameters, dict):
        return None, "插件工具 parameters 必须是 JSON 对象"

    permissions = [
        str(item).strip().lower()
        for item in (getattr(_metadata(skill), "permissions", None) or [])
        if str(item).strip()
    ]
    if "http" not in permissions:
        return None, "技能未声明 http 权限，无法注册 HTTP 工具"

    input_schema = dict(parameters)
    input_schema.setdefault("type", "object")

    return (
        {
            "name": name,
            "description": str(tool.get("description") or name),
            "input_schema": input_schema,
            "category": "Plugin",
            "type": tool_type,
            "endpoint": endpoint,
            "skill_id": _skill_id(skill),
        },
        "",
    )


def _ensure_json_object(arguments: Any) -> dict:
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except json.JSONDecodeError as exc:
            raise ValueError(f"插件工具参数不是合法 JSON: {exc}") from exc
    if not isinstance(arguments, dict):
        raise ValueError("插件工具参数必须是 JSON 对象")
    try:
        json.dumps(arguments, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"插件工具参数无法序列化为 JSON: {exc}") from exc
    return arguments


def _truncate_response(text: str) -> str:
    raw = (text or "").encode("utf-8", errors="replace")
    if len(raw) <= _MAX_RESPONSE_BYTES:
        return text or ""
    return raw[:_MAX_RESPONSE_BYTES].decode("utf-8", errors="ignore") + _TRUNCATION_MARKER


def build_http_tool_handler(tool_name: str, endpoint: str) -> Callable:
    """构造异步处理器：把模型参数 JSON POST 到插件 endpoint，返回响应文本。

    非 2xx 抛出带状态码与响应片段的错误；响应超过 32 KiB 时截断。
    """
    target = _validate_endpoint(endpoint)

    async def _handler(arguments: Any = None) -> str:
        payload = _ensure_json_object(arguments if arguments is not None else {})
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
            response = await client.post(
                target,
                json=payload,
                headers={"X-Plugin-Tool": tool_name},
            )
        if response.status_code < 200 or response.status_code >= 300:
            snippet = (response.text or "")[:300]
            raise RuntimeError(
                f"插件工具 {tool_name} 调用失败：HTTP {response.status_code} {snippet}".strip()
            )
        return _truncate_response(response.text)

    _handler.__plugin_tool__ = tool_name  # type: ignore[attr-defined]
    return _handler


class DynamicToolCatalog:
    """模块级动态工具目录。

    对齐 ``openkitsune.tools.catalog.ToolCatalog`` 的最小查询接口
    （``add_tool`` / ``has_tool`` / ``list_tools`` / ``get_tool_info``），
    额外保存处理器供 ``tools.handlers.SystemHandlerRegistry`` 派发。
    """

    def __init__(self) -> None:
        self._tools: dict[str, dict] = {}
        self._sources: dict[str, str] = {}

    def add_tool(self, tool: dict, source: str | None = None) -> None:
        name = str(tool.get("name") or "")
        if not name:
            raise ValueError("工具定义必须包含 name")
        self._tools[name] = dict(tool)
        if source:
            self._sources[name] = source

    def has_tool(self, name: str) -> bool:
        return name in self._tools

    def list_tools(self) -> list[str]:
        return list(self._tools)

    def get_tool_info(self, name: str) -> dict | None:
        tool = self._tools.get(name)
        if tool is None:
            return None
        return {
            "name": tool["name"],
            "description": tool.get("description", ""),
            "input_schema": tool.get("input_schema", {}),
        }

    def get_handler(self, name: str) -> Callable | None:
        return _TOOL_HANDLERS.get(name)

    def definitions(self) -> dict[str, dict]:
        return {name: dict(tool) for name, tool in self._tools.items()}

    @property
    def tool_count(self) -> int:
        return len(self._tools)


_DYNAMIC_CATALOG = DynamicToolCatalog()

_TOOL_HANDLERS: dict[str, Callable] = {}
_TOOL_OWNERS: dict[str, str] = {}
# 已把分发函数注册进 SystemHandlerRegistry 的工具；目录注册与处理器注册
# 可能来自两次不同调用（ToolCatalog / HandlerRegistry），需要分别去重。
_HANDLER_REGISTRATIONS: set[str] = set()


def get_dynamic_tool_catalog() -> DynamicToolCatalog:
    """返回模块级动态工具目录。"""
    return _DYNAMIC_CATALOG


def get_skill_plugin_tool(name: str) -> Callable | None:
    """按工具名返回技能插件处理器（接线点使用）。"""
    return _TOOL_HANDLERS.get(str(name or ""))


async def _dispatch_plugin_tool(tool_name: str, params: dict) -> str:
    handler = _TOOL_HANDLERS.get(tool_name)
    if handler is None:
        raise ValueError(f"未知的插件工具: {tool_name}")
    return await handler(params)


def _declared_tools(skill: Any) -> list[dict]:
    tools = getattr(_metadata(skill), "tools", None) or []
    return [dict(item) for item in tools if isinstance(item, dict)]


def sync_skill_plugin_tools(skills: Any, catalog: Any = None) -> dict[str, list]:
    """把技能声明的 HTTP 工具注册到目录 / 处理器注册表。

    - ``catalog`` 为 ``None`` 时只写入模块级 ``DynamicToolCatalog``；
    - 支持 ``ToolCatalog``（``add_tool``）与 ``SystemHandlerRegistry``（``register``）；
    - 工具名冲突（已存在或其他技能占用）一律跳过；重复同步幂等。
    """
    registered: list[dict[str, str]] = []
    skipped: list[dict[str, str]] = []
    add_tool = getattr(catalog, "add_tool", None) if catalog is not None else None
    register = getattr(catalog, "register", None) if catalog is not None else None
    has_tool = getattr(catalog, "has_tool", None) if catalog is not None else None

    for skill in skills or []:
        skill_id = _skill_id(skill)
        if not skill_id:
            continue
        for raw_tool in _declared_tools(skill):
            raw_name = str(raw_tool.get("name") or "").strip()
            normalized, error = validate_http_tool(skill, raw_tool)
            if normalized is None:
                skipped.append({"skill_id": skill_id, "tool": raw_name, "reason": error})
                continue

            name = normalized["name"]
            owner = _TOOL_OWNERS.get(name)
            if owner and owner != skill_id:
                skipped.append(
                    {"skill_id": skill_id, "tool": name, "reason": "工具名已被其他技能占用"}
                )
                continue

            exists = False
            if callable(has_tool):
                try:
                    exists = bool(has_tool(name))
                except Exception:
                    exists = False
            elif owner == skill_id:
                exists = True
            if exists:
                # 目录里已有该工具时，仍要确保 SystemHandlerRegistry 拿到分发函数，
                # 否则工具对模型可见、真正调用却报“未注册处理器”。
                if callable(register) and name not in _HANDLER_REGISTRATIONS:
                    try:
                        register(
                            _PLUGIN_HANDLER_NAME,
                            _dispatch_plugin_tool,
                            tool_names=[name],
                        )
                        _HANDLER_REGISTRATIONS.add(name)
                    except Exception as exc:
                        skipped.append(
                            {
                                "skill_id": skill_id,
                                "tool": name,
                                "reason": f"处理器注册失败: {exc}",
                            }
                        )
                        continue
                reason = "已注册" if owner == skill_id else "工具名已存在"
                skipped.append({"skill_id": skill_id, "tool": name, "reason": reason})
                continue

            try:
                _register_dynamic_tool(skill_id, normalized)
                if callable(add_tool) and catalog is not _DYNAMIC_CATALOG:
                    try:
                        add_tool(normalized, source=f"skill:{skill_id}")
                    except TypeError:
                        add_tool(normalized)
                if callable(register):
                    register(
                        _PLUGIN_HANDLER_NAME,
                        _dispatch_plugin_tool,
                        tool_names=[name],
                    )
                    _HANDLER_REGISTRATIONS.add(name)
            except Exception as exc:
                skipped.append({"skill_id": skill_id, "tool": name, "reason": f"注册失败: {exc}"})
                continue

            registered.append({"skill_id": skill_id, "tool": name})

    return {"registered": registered, "skipped": skipped}


def _register_dynamic_tool(skill_id: str, tool: dict) -> None:
    name = tool["name"]
    _DYNAMIC_CATALOG.add_tool(tool, source=f"skill:{skill_id}")
    _TOOL_HANDLERS[name] = build_http_tool_handler(name, tool["endpoint"])
    _TOOL_OWNERS[name] = skill_id


# ---------------------------------------------------------------------------
# 便捷包装
# ---------------------------------------------------------------------------


def sync_skill_plugins(
    skills: Any,
    hook_registry: HookRegistry | None = None,
    tool_catalog: Any = None,
) -> dict[str, list]:
    """同步技能插件的事件与工具；任一步失败都不影响调用方。"""
    subscribed: list[dict[str, str]] = []
    unsupported: list[dict[str, str]] = []
    registered: list[dict[str, str]] = []
    skipped: list[dict[str, str]] = []

    try:
        hook_result = sync_skill_plugin_hooks(skills, hook_registry, _recorder)
        subscribed = hook_result.get("subscribed", [])
        unsupported = hook_result.get("unsupported", [])
    except Exception as exc:
        logger.warning("技能插件事件同步失败: %s", exc)

    try:
        tool_result = sync_skill_plugin_tools(skills, tool_catalog)
        registered = tool_result.get("registered", [])
        skipped = tool_result.get("skipped", [])
    except Exception as exc:
        logger.warning("技能插件工具同步失败: %s", exc)

    return {
        "subscribed": subscribed,
        "unsupported": unsupported,
        "registered": registered,
        "skipped": skipped,
    }


def active_skill_events(skill_id: str) -> list[dict[str, str]]:
    """返回某技能当前已订阅的事件/钩子。"""
    result: list[dict[str, str]] = []
    for (sid, hook), entry in sorted(_HOOK_REGISTRATIONS.items()):
        if sid == str(skill_id or ""):
            result.append({"event": str(entry.get("event", "")), "hook": hook})
    return result


def active_skill_tools(skill_id: str) -> list[str]:
    """返回某技能当前已注册的插件工具名。"""
    return sorted(name for name, owner in _TOOL_OWNERS.items() if owner == str(skill_id or ""))
