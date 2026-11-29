"""Pure chat event projections extracted from the chat route.

These helpers turn tool-result markers into stable SSE events and artifact
payloads. They intentionally avoid FastAPI and agent imports so they can be
unit-tested in isolation.
"""

from __future__ import annotations

import json
import logging

logger = logging.getLogger(__name__)


def _extract_source_used(event: dict) -> dict | None:
    """Extract OpenKitsune source provenance from tool results.

    Tool handlers prefix result text with ``[OPENKITSUNE_SOURCE] {json}`` so the
    API can emit a small, stable UI event without parsing the full tool output.
    """
    if event.get("type") != "tool_call_end":
        return None
    source = event.get("source")
    if isinstance(source, dict):
        payload = dict(source)
    else:
        result = str(event.get("result", ""))
        marker = "[OPENKITSUNE_SOURCE]"
        if marker not in result:
            return None
        line = result[result.index(marker) + len(marker) :].strip().splitlines()[0].strip()
        try:
            payload = json.loads(line)
        except (json.JSONDecodeError, TypeError, ValueError):
            return None
    payload.setdefault("tool_name", event.get("tool_name") or event.get("tool", ""))
    payload.setdefault("tool_use_id", event.get("call_id") or event.get("id", ""))
    payload.setdefault("requested_url", "")
    payload.setdefault("final_url", payload.get("requested_url", ""))
    payload.setdefault("hostname", "")
    payload.setdefault("redirected", False)
    payload.setdefault("from_cache", False)
    payload.setdefault("status", "ok")
    payload.setdefault("hint", "")
    return payload


def _extract_mcp_call(event: dict) -> dict | None:
    """Extract a structured MCP call summary from a tool result.

    Mirrors :func:`_extract_source_used`: ``call_mcp_tool`` results carry a
    ``[OPENKITSUNE_MCP] {json}`` marker so the chat route can emit a stable
    ``mcp_call`` SSE event without scraping prose.
    """
    if event.get("type") != "tool_call_end":
        return None
    if (event.get("tool_name") or event.get("tool", "")) != "call_mcp_tool":
        return None
    result = str(event.get("result", ""))
    marker = "[OPENKITSUNE_MCP]"
    if marker not in result:
        return None
    try:
        line = result[result.index(marker) + len(marker) :].strip().splitlines()[0].strip()
        payload = json.loads(line)
    except (json.JSONDecodeError, TypeError, ValueError, IndexError):
        return None
    payload.setdefault("tool_use_id", event.get("call_id") or event.get("id", ""))
    payload.setdefault("server", "")
    payload.setdefault("tool", "")
    payload.setdefault("status", "ok")
    payload.setdefault("auto_connected", False)
    payload.setdefault("reconnected", False)
    payload.setdefault("error", "")
    return payload


def _extract_org_structure_change(event: dict) -> dict | None:
    """Extract org create/update/delete metadata from setup_organization results."""
    if event.get("type") != "tool_call_end":
        return None
    if (event.get("tool_name") or event.get("tool", "")) != "setup_organization":
        return None
    result = str(event.get("result", ""))
    marker = "[OPENKITSUNE_ORG]"
    if marker not in result:
        return None
    try:
        line = result[result.index(marker) + len(marker) :].strip().splitlines()[0].strip()
        payload = json.loads(line)
    except (json.JSONDecodeError, TypeError, ValueError, IndexError):
        return None
    if not isinstance(payload, dict):
        return None
    payload.setdefault("tool_use_id", event.get("call_id") or event.get("id", ""))
    payload.setdefault("action", "updated")
    payload.setdefault("org_id", "")
    payload.setdefault("org_name", "")
    return payload


def _strip_org_structure_marker(event: dict) -> dict:
    """Hide the OpenKitsune org marker from frontend tool-result rendering."""
    result = event.get("result")
    if not isinstance(result, str) or "[OPENKITSUNE_ORG]" not in result:
        return event
    next_event = dict(event)
    lines = [
        line for line in result.splitlines() if not line.strip().startswith("[OPENKITSUNE_ORG]")
    ]
    next_event["result"] = "\n".join(lines).rstrip()
    return next_event


def _artifact_data_from_receipt(receipt: dict) -> dict | None:
    """Convert one delivery receipt into the chat artifact shape."""
    if not isinstance(receipt, dict):
        return None
    if receipt.get("status") != "delivered" or not receipt.get("file_url"):
        return None
    return {
        "artifact_type": receipt.get("type", "file"),
        "file_url": receipt["file_url"],
        "path": receipt.get("path", ""),
        "name": receipt.get("name", ""),
        "caption": receipt.get("caption", ""),
        "size": receipt.get("size"),
    }


def _extract_artifact_events(event: dict) -> list[dict]:
    """Extract delivered artifacts from tool events without emitting SSE."""
    if event.get("type") != "tool_call_end":
        return []
    tool_name = event.get("tool")
    artifacts: list[dict] = []
    if tool_name in ("deliver_artifacts", "send_sticker"):
        try:
            result_str = event.get("result", "{}")
            _log_marker = "\n\n[执行日志]"
            if _log_marker in result_str:
                result_str = result_str[: result_str.index(_log_marker)]
            result_data = json.loads(result_str)
            for receipt in result_data.get("receipts", []):
                art_data = _artifact_data_from_receipt(receipt)
                if art_data:
                    artifacts.append(art_data)
            logger.info(
                "[Chat API] Artifact parsed: tool=%s receipts=%d emitted=%d",
                tool_name,
                len(result_data.get("receipts", [])),
                len(artifacts),
            )
        except (json.JSONDecodeError, TypeError, KeyError) as exc:
            logger.warning(
                f"[Chat API] Artifact parse failed for {event.get('tool')}: {exc!r}, "
                f"result preview: {str(event.get('result', ''))[:200]}"
            )
    elif tool_name in ("delegate_to_agent", "delegate_parallel", "spawn_agent"):
        _art_marker = "__ARTIFACT_RECEIPTS__\n"
        _del_result = event.get("result", "")
        _search_pos = 0
        while _art_marker in _del_result[_search_pos:]:
            try:
                _idx = _del_result.index(_art_marker, _search_pos) + len(_art_marker)
                _eol = _del_result.find("\n", _idx)
                _chunk = _del_result[_idx:] if _eol < 0 else _del_result[_idx:_eol]
                _search_pos = _idx + len(_chunk)
                for receipt in json.loads(_chunk):
                    art_data = _artifact_data_from_receipt(receipt)
                    if art_data:
                        artifacts.append(art_data)
            except (json.JSONDecodeError, TypeError, KeyError, ValueError) as exc:
                logger.warning(
                    f"[Chat API] Delegation artifact parse failed: {exc!r}, "
                    f"chunk preview: {_del_result[max(0, _search_pos - 50) : _search_pos + 100]}"
                )
                break
        if _art_marker in _del_result:
            logger.info(
                "[Chat API] Delegation artifact parsed: tool=%s emitted=%d",
                tool_name,
                len(artifacts),
            )
    return artifacts


def _append_unique_artifacts(collected: list[dict], artifacts: list[dict]) -> list[dict]:
    """Append artifacts by stable identity, returning only newly-added items."""
    seen = {
        (
            str(item.get("file_url", "")),
            str(item.get("path", "")),
            str(item.get("name", "")),
        )
        for item in collected
        if isinstance(item, dict)
    }
    added: list[dict] = []
    for art in artifacts:
        key = (str(art.get("file_url", "")), str(art.get("path", "")), str(art.get("name", "")))
        if key in seen:
            continue
        seen.add(key)
        collected.append(art)
        added.append(art)
    return added
