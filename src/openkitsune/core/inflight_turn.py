"""In-flight turn markers for hard-kill attribution.

A ReAct turn writes ``data/logs/inflight_turns/<conversation>.json`` when it
starts and removes it when the turn settles. A hard process kill (taskkill,
crash, launcher restart) leaves the file behind; the next startup reports it
and renames it to ``*.stale-<ts>.json``, so a half-streamed reply can be
attributed to a lifecycle event instead of being guessed from overwritten
stdout logs (``start.ps1`` used to delete ``serve_win.log`` on every start).

All functions are best-effort and never raise into the reasoning path.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path

logger = logging.getLogger(__name__)

__all__ = [
    "mark_turn_started",
    "clear_turn_marker",
    "report_stale_turns",
]

_MARKER_DIR = Path("data") / "logs" / "inflight_turns"
_UNSAFE = re.compile(r"[^A-Za-z0-9_.-]+")


def _marker_path(conversation_id: str) -> Path:
    safe = _UNSAFE.sub("_", conversation_id or "unknown")[:96] or "unknown"
    return _MARKER_DIR / f"{safe}.json"


def mark_turn_started(
    *,
    conversation_id: str,
    session_type: str = "",
    model: str = "",
) -> None:
    """Record that a turn is in flight (best-effort)."""
    if not conversation_id:
        return
    try:
        _MARKER_DIR.mkdir(parents=True, exist_ok=True)
        path = _marker_path(conversation_id)
        payload = {
            "pid": os.getpid(),
            "conversation_id": conversation_id,
            "session_type": session_type,
            "model": model,
            "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except Exception as exc:  # pragma: no cover - diagnostics must not break turns
        logger.debug("[InflightTurn] mark failed: %s", exc)


def clear_turn_marker(conversation_id: str) -> None:
    """Remove the marker for a settled turn (best-effort)."""
    if not conversation_id:
        return
    try:
        _marker_path(conversation_id).unlink(missing_ok=True)
    except Exception as exc:  # pragma: no cover
        logger.debug("[InflightTurn] clear failed: %s", exc)


def report_stale_turns() -> int:
    """Report markers left behind by a previous process; keep them as evidence.

    Returns the number of stale turns found. Called once at serve startup,
    before any new turn can write a marker.
    """
    if not _MARKER_DIR.is_dir():
        return 0
    stale = 0
    for path in sorted(_MARKER_DIR.glob("*.json")):
        # 已归档的 *.stale-<ts>.json 是上一次启动留下的证据，不重复报警。
        if ".stale-" in path.name:
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                payload = {}
        except Exception:
            payload = {}
        logger.warning(
            "[InflightTurn] previous process exited with an unfinished turn: "
            "conversation=%s session_type=%s model=%s started_at=%s pid=%s — "
            "the last reply may have been cut mid-stream",
            payload.get("conversation_id", path.stem),
            payload.get("session_type", "?"),
            payload.get("model", "?"),
            payload.get("started_at", "?"),
            payload.get("pid", "?"),
        )
        try:
            path.replace(path.with_name(f"{path.stem}.stale-{int(time.time())}.json"))
        except Exception:  # pragma: no cover
            logger.debug("[InflightTurn] unable to archive %s", path, exc_info=True)
        stale += 1
    return stale
