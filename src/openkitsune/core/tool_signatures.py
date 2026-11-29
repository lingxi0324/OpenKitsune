"""Shared helpers for identifying tool invocations.

The supervisor must distinguish "same tool, same arguments" from normal batch
work such as writing several different files. Keep that rule in one place so
reasoning paths and diagnostics cannot drift apart again.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from typing import Any

_TARGET_FIELDS = (
    "path",
    "file_path",
    "filepath",
    "target_path",
    "directory",
    "url",
    "query",
    "command",
)

# 承载 shell 命令的工具：其重复调用指纹需要先做命令归一化，否则模型每轮只
# 追加一个重复参数（实测 `-H 'Accept: application/json'` 被复制 18 次）就会
# 让签名完全不同，签名重复检测形同虚设。
SHELL_COMMAND_TOOLS = frozenset(
    {
        "bash_start",
        "run_command",
        "execute_command",
        "shell",
        "terminal",
    }
)

_COMMAND_TOKEN_RE = re.compile(r"'[^']*'|\"[^\"]*\"|\S+")


def normalize_shell_command(command: str) -> str:
    """Collapse cosmetic variations of the same shell command into one form.

    去重只作用于「指纹」，从不影响实际执行：同一个 token 只保留首次出现，
    因此 ``curl ... -H 'Accept: json' -H 'Accept: json'`` 与单次写法指纹相同。
    """
    tokens = _COMMAND_TOKEN_RE.findall(" ".join(str(command or "").split()))
    seen: set[str] = set()
    deduped: list[str] = []
    for token in tokens:
        if token in seen:
            continue
        seen.add(token)
        deduped.append(token)
    return " ".join(deduped)


def canonical_tool_args(tool_name: str, tool_args: Any) -> Any:
    """Return the argument form used for fingerprinting (never for execution)."""
    if not isinstance(tool_args, dict):
        return tool_args
    if str(tool_name or "") not in SHELL_COMMAND_TOOLS:
        return tool_args
    command = tool_args.get("command")
    if not isinstance(command, str) or not command.strip():
        return tool_args
    canonical = dict(tool_args)
    canonical["command"] = normalize_shell_command(command)
    return canonical


def _stable_param_string(tool_args: Any) -> str:
    try:
        return json.dumps(tool_args or {}, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        return str(tool_args)


def tool_invocation_key(tool_name: str, tool_args: Any, *, hash_len: int = 8) -> str:
    """Return the canonical ``name(hash)`` key for one concrete invocation."""
    canonical_args = canonical_tool_args(tool_name, tool_args)
    param_hash = hashlib.md5(_stable_param_string(canonical_args).encode()).hexdigest()[:hash_len]
    return f"{tool_name}({param_hash})"


def canonical_tool_name(tool_name: str, tool_args: Any) -> str:
    """Normalize tool names only when two names need different loop semantics."""
    name = str(tool_name or "")
    if name == "read_file" and isinstance(tool_args, dict):
        path = str(tool_args.get("path", "") or tool_args.get("file_path", ""))
        normalized_path = path.replace("\\", "/").lower()
        if "/terminals/" in normalized_path and normalized_path.endswith(".txt"):
            return "read_file_terminal"
    return name


class ToolSignatureBuilder:
    """Stateful signature builder for one reasoning loop.

    Some browser page-read tools have tiny argument payloads, so their signature
    also includes the last navigated URL. The caller owns one builder per task.
    """

    def __init__(self, browser_page_read_tools: Iterable[str] = ()) -> None:
        self._browser_page_read_tools = frozenset(browser_page_read_tools)
        self._last_browser_url = ""

    def signature_for_call(self, tool_call: dict[str, Any]) -> str:
        name = str(tool_call.get("name", ""))
        tool_args = tool_call.get("input", tool_call.get("arguments", {}))

        if name == "browser_navigate" and isinstance(tool_args, dict):
            self._last_browser_url = str(tool_args.get("url", "") or "")

        param_str = _stable_param_string(canonical_tool_args(name, tool_args))
        canonical_name = canonical_tool_name(name, tool_args)
        if (
            canonical_name in self._browser_page_read_tools
            and len(param_str) <= 20
            and self._last_browser_url
        ):
            param_str = f"{param_str}|url={self._last_browser_url}"

        param_hash = hashlib.md5(param_str.encode()).hexdigest()[:8]
        return f"{canonical_name}({param_hash})"


def tool_call_target_summary(tool_call: dict[str, Any], *, max_chars: int = 120) -> str:
    """Return a human-readable target summary for diagnostics."""
    name = str(tool_call.get("name", "?") or "?")
    tool_args = tool_call.get("input", tool_call.get("arguments", {}))
    if not isinstance(tool_args, dict):
        return name

    for field in _TARGET_FIELDS:
        value = tool_args.get(field)
        if value:
            text = str(value).replace("\n", " ")
            if len(text) > max_chars:
                text = text[: max_chars - 3] + "..."
            return f"{name}:{field}={text}"

    return name
