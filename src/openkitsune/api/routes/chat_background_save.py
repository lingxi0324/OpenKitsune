"""Background persistence for chat replies that outlive the SSE stream.

When a long-running agent task finishes after the HTTP stream has closed, this
callback drains the remaining events and writes the final reply to the session
so a refresh still shows it.
"""

from __future__ import annotations

import asyncio
import logging

from .chat_events import (
    _append_unique_artifacts,
    _extract_artifact_events,
    _extract_mcp_call,
    _extract_source_used,
)
from .chat_todo_projection import (
    _attach_todo_snapshot_meta,
    _complete_active_todo_after_final_answer,
    _observe_progress_event_journal,
    _observe_todo_snapshot_event,
)
from .conversation_lifecycle import get_lifecycle_manager

logger = logging.getLogger(__name__)


def _schedule_background_save(
    agent_task: asyncio.Task,
    agent_done: asyncio.Event,
    agent_queue: asyncio.Queue,
    sse_fn,
    session,
    session_manager,
    conversation_id: str,
    full_reply_snapshot: str,
    collected_artifacts: list,
    save_done: bool,
    todo_snapshot: dict | None = None,
    collected_sources: list | None = None,
    collected_mcp_calls: list | None = None,
    progress_events: list[dict] | None = None,
    completion_actions: list[dict] | None = None,
) -> None:
    """Register a background callback so that when a long-running agent task
    finally completes after the SSE stream has closed, the result is still
    saved to the session.  The user will see it when they refresh the page."""

    async def _bg_drain_and_save():
        try:
            await agent_done.wait()
        except Exception:
            return

        bg_reply = full_reply_snapshot
        bg_artifacts = list(collected_artifacts)
        bg_sources = list(collected_sources or [])
        bg_mcp_calls = list(collected_mcp_calls or [])
        bg_todo_snapshot = todo_snapshot
        bg_progress_events = list(progress_events or [])
        bg_ask_user_seen = False
        bg_pending_approval_seen = False
        bg_plan_ready_for_approval_seen = False
        try:
            while not agent_queue.empty():
                ev = agent_queue.get_nowait()
                if ev is None or ev.get("type") == "__agent_error__":
                    break
                bg_progress_events = _observe_progress_event_journal(bg_progress_events, ev)
                bg_todo_snapshot = _observe_todo_snapshot_event(bg_todo_snapshot, ev)
                _append_unique_artifacts(bg_artifacts, _extract_artifact_events(ev))
                _source_used = _extract_source_used(ev)
                if _source_used:
                    bg_sources.append(_source_used)
                _mcp_call = _extract_mcp_call(ev)
                if _mcp_call:
                    bg_mcp_calls.append(_mcp_call)
                et = ev.get("type", "")
                if et == "text_delta" and "content" in ev:
                    bg_reply += ev["content"]
                elif et == "text_replace" and "content" in ev:
                    bg_reply = ev["content"]
                elif et == "ask_user":
                    bg_ask_user_seen = True
                elif et == "pending_approval":
                    bg_pending_approval_seen = True
                elif et == "plan_ready_for_approval":
                    bg_plan_ready_for_approval_seen = True
        except Exception:
            pass

        if session and bg_reply and not save_done:
            try:
                meta: dict = {}
                if bg_artifacts:
                    meta["artifacts"] = bg_artifacts
                if bg_sources:
                    meta["sources"] = bg_sources
                if bg_mcp_calls:
                    meta["mcp_calls"] = bg_mcp_calls
                if completion_actions:
                    meta["completion_actions"] = completion_actions
                if (
                    conversation_id
                    and not bg_ask_user_seen
                    and not bg_pending_approval_seen
                    and not bg_plan_ready_for_approval_seen
                ):
                    bg_todo_snapshot, bg_progress_events = _complete_active_todo_after_final_answer(
                        conversation_id,
                        bg_todo_snapshot,
                        bg_progress_events,
                    )
                _attach_todo_snapshot_meta(
                    meta,
                    conversation_id=conversation_id,
                    todo_snapshot=bg_todo_snapshot,
                    progress_events=bg_progress_events,
                )
                session.add_message("assistant", bg_reply, **meta)
                if session_manager:
                    await asyncio.to_thread(session_manager.persist)
                logger.info(
                    "[Chat API] Background save: %d chars (conv=%s)",
                    len(bg_reply),
                    conversation_id,
                )
            except Exception as e:
                logger.warning("[Chat API] Background save failed: %s", e)

        if conversation_id:
            try:
                await get_lifecycle_manager().finish(conversation_id)
            except Exception:
                pass

    asyncio.create_task(_bg_drain_and_save())
    logger.info(
        "[Chat API] Scheduled background save for long-running task (conv=%s)",
        conversation_id,
    )
