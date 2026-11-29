"""okmem 4014 只读端点 handler（httpx）。

实现与 `tools/definitions/okmem_http.py` 对应的工具族，全部为只读查询：
直接调用本地 fusion-memory / okmem HTTP 服务，不写数据、不派生进程。

设计要点：
- 服务地址从 ``OPENKITSUNE_OKMEM_SERVICE_PORT`` / ``OPENKITSUNE_OKMEM_SERVICE_HOST``
  读取（默认 127.0.0.1:4014），与 ``memory/okmem_stack.py`` 的端口约定一致。
- 响应按 ``MAX_RESPONSE_CHARS`` 截断，防止大响应撑爆上下文（/memory/list
  实测可达 59KB）。
- 服务不可达 / 端点错误时返回可读错误并提示改用库路径工具，不抛异常。
- 每个工具语义只读：``READONLY_GLOBAL`` / ``READONLY_SEARCH``，无需确认。
"""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING, Any

import httpx

from ...core.policy_v2 import ApprovalClass

if TYPE_CHECKING:
    from ...agent.core import Agent

logger = logging.getLogger(__name__)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 4014
DEFAULT_TIMEOUT = 15.0
MAX_RESPONSE_CHARS = 8000


def _service_base_url() -> str:
    host = os.environ.get("OPENKITSUNE_OKMEM_SERVICE_HOST", DEFAULT_HOST).strip() or DEFAULT_HOST
    port = os.environ.get("OPENKITSUNE_OKMEM_SERVICE_PORT", str(DEFAULT_PORT)).strip() or str(
        DEFAULT_PORT
    )
    try:
        port_int = int(port)
    except ValueError:
        logger.warning("[OkmemHttp] invalid port %r, using %s", port, DEFAULT_PORT)
        port_int = DEFAULT_PORT
    return f"http://{host}:{port_int}"


class OkmemHttpHandler:
    """Handles the ``okmem_*`` HTTP read-only tool family."""

    TOOLS = [
        "okmem_service_stats",
        "okmem_memory_core",
        "okmem_memory_recent",
        "okmem_memory_list",
        "okmem_xuan_yi_stats",
        "okmem_http_search",
        "okmem_analyze",
    ]

    TOOL_CLASSES = {
        "okmem_service_stats": ApprovalClass.READONLY_GLOBAL,
        "okmem_memory_core": ApprovalClass.READONLY_GLOBAL,
        "okmem_memory_recent": ApprovalClass.READONLY_GLOBAL,
        "okmem_memory_list": ApprovalClass.READONLY_GLOBAL,
        "okmem_xuan_yi_stats": ApprovalClass.READONLY_GLOBAL,
        "okmem_http_search": ApprovalClass.READONLY_SEARCH,
        "okmem_analyze": ApprovalClass.READONLY_SEARCH,
    }

    def __init__(self, agent: Agent):
        self.agent = agent

    async def handle(self, tool_name: str, params: dict[str, Any]) -> str:
        if not isinstance(params, dict):
            return (
                f"❌ 工具 '{tool_name}' 参数格式错误：期望 JSON 对象，"
                f"实际收到 {type(params).__name__}。"
            )
        base = _service_base_url()
        if tool_name == "okmem_service_stats":
            return (
                await self._get_json(base, "/stats", None)
                + "\n"
                + await self._get_json(base, "/health", None)
            )
        if tool_name == "okmem_memory_core":
            return await self._get_json(base, "/memory/core", None)
        if tool_name == "okmem_memory_recent":
            limit = min(int(params.get("limit", 10) or 10), 50)
            offset = int(params.get("offset", 0) or 0)
            return await self._get_json(base, "/recent", {"limit": limit, "offset": offset})
        if tool_name == "okmem_memory_list":
            limit = min(int(params.get("limit", 10) or 10), 20)
            return await self._get_json(base, "/memory/list", {"limit": limit})
        if tool_name == "okmem_xuan_yi_stats":
            return await self._get_json(base, "/xuan-yi/stats", None)
        if tool_name == "okmem_http_search":
            query = params.get("query")
            if not query or not str(query).strip():
                return "❌ okmem_http_search 需要 query 参数。"
            limit = min(int(params.get("limit", 5) or 5), 10)
            return await self._post_json(
                base, "/search", {"query": str(query).strip(), "limit": limit}
            )
        if tool_name == "okmem_analyze":
            text = params.get("text")
            if not text or not str(text).strip():
                return "❌ okmem_analyze 需要 text 参数。"
            mode = str(params.get("mode", "quick") or "quick")
            return await self._post_json(
                base, "/analyze", {"text": str(text).strip(), "mode": mode}
            )
        return f"❌ Unknown okmem_http tool: {tool_name}"

    # ------------------------------------------------------------------

    async def _get_json(self, base: str, path: str, params: dict | None) -> str:
        url = f"{base}{path}"
        try:
            async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
                resp = await client.get(url, params=params)
                resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code if exc.response is not None else "?"
            return (
                f"❌ HTTP {code}: GET {path}。"
                f"端点不可用或参数错误（{_hint(path)}），请改用库路径工具 okmem_search / okmem_recall。"
            )
        except httpx.TimeoutException:
            return f"❌ GET {path} 超时（>{DEFAULT_TIMEOUT}s）。服务可能繁忙，稍后再试或改用 okmem_search。"
        except httpx.HTTPError as exc:
            logger.warning("[OkmemHttp] GET %s failed: %s", path, exc)
            return f"❌ okmem 服务不可达（{_service_base_url()}）：{exc.__class__.__name__}。"
        return _clamp(resp.text)

    async def _post_json(self, base: str, path: str, payload: dict) -> str:
        url = f"{base}{path}"
        try:
            async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
                resp = await client.post(url, json=payload)
                resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code if exc.response is not None else "?"
            return (
                f"❌ HTTP {code}: POST {path}。请求格式不被服务接受"
                f"（{_hint(path)}），请改用库路径工具或调整参数。"
            )
        except httpx.TimeoutException:
            return f"❌ POST {path} 超时（>{DEFAULT_TIMEOUT}s）。服务繁忙，稍后再试。"
        except httpx.HTTPError as exc:
            logger.warning("[OkmemHttp] POST %s failed: %s", path, exc)
            return f"❌ okmem 服务不可达（{_service_base_url()}）：{exc.__class__.__name__}。"
        return _clamp(resp.text)


def _clamp(text: str) -> str:
    if len(text) <= MAX_RESPONSE_CHARS:
        return text
    return text[:MAX_RESPONSE_CHARS] + f"\n…（响应过长，已截断至 {MAX_RESPONSE_CHARS} 字符）"


def _hint(path: str) -> str:
    hints = {
        "/memory/list": "仅支持 GET，不要用 POST",
        "/synthesis": "请求格式未公开，勿再探测 /synthesis",
        "/recent": "支持 ?limit= &offset= 查询参数",
        "/search": '仅接受 POST，body 为 {"query": str, "limit": int}，不支持 GET',
        "/analyze": 'POST body 为 {"text": str, "mode": str}',
        "/memory/stats": "该端点不存在（404），服务统计请看 okmem_service_stats",
        "/api/stats": "该端点不存在（404）",
        "/ping": "该端点不存在（404）",
        "/recall": "参数格式未公开（422），请用 okmem_recall 库工具",
    }
    return hints.get(path, "见工具说明")


def create_handler(agent: Agent):
    """Create the okmem HTTP read-only handler bound to ``agent``."""
    handler = OkmemHttpHandler(agent)
    return handler.handle


__all__ = ["OkmemHttpHandler", "create_handler"]
