"""Todo and progress-journal projections extracted from the chat route.

These helpers fold progress SSE events into the persisted todo snapshot. They
keep lazy imports of ``message_parts`` and the plan tool handlers so the chat
route stays import-light.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


def _observe_todo_snapshot_event(current: dict | None, event: dict) -> dict | None:
    """Fold one progress event into the latest todo snapshot.

    Kept as a compatibility wrapper for tests and older call sites; the
    persisted source of truth is now the progress-event journal.
    """
    from ..message_parts import append_progress_event, project_progress_events_to_todo

    journal: list[dict] = []
    if isinstance(current, dict):
        journal = append_progress_event(journal, {"type": "todo_created", "plan": current})
    journal = append_progress_event(journal, event)
    return project_progress_events_to_todo(journal) or current


def _observe_progress_event_journal(current: list[dict] | None, event: dict) -> list[dict]:
    """Append a progress SSE event to this turn's persisted event journal."""
    from ..message_parts import append_progress_event

    return append_progress_event(current, event)


def _attach_todo_snapshot_meta(
    meta: dict,
    *,
    conversation_id: str,
    todo_snapshot: dict | None,
    progress_events: list[dict] | None = None,
) -> None:
    """Attach progress journal and latest todo projection to assistant metadata."""
    try:
        from ..message_parts import (
            normalize_progress_events,
            project_progress_events_to_todo,
            serialize_plan_to_chat_todo,
        )

        journal = normalize_progress_events(progress_events)
        snapshot = project_progress_events_to_todo(journal)
        if snapshot is None and isinstance(todo_snapshot, dict):
            snapshot = serialize_plan_to_chat_todo(todo_snapshot)
        if not (snapshot and snapshot.get("steps")):
            from ...tools.handlers.plan import get_todo_handler_for_session, has_active_todo

            if conversation_id and has_active_todo(conversation_id):
                handler = get_todo_handler_for_session(conversation_id)
                plan = handler.get_plan_for(conversation_id) if handler else None
                snapshot = serialize_plan_to_chat_todo(plan)
                if snapshot and not journal:
                    journal = normalize_progress_events(
                        [{"type": "todo_created", "plan": snapshot, "restored": True}]
                    )
        if journal:
            meta["progress_events"] = journal
        if snapshot and snapshot.get("steps"):
            meta["todo"] = snapshot
    except Exception:
        pass


def _complete_active_todo_after_final_answer(
    conversation_id: str,
    todo_snapshot: dict | None,
    progress_events: list[dict] | None,
) -> tuple[dict | None, list[dict]]:
    """Finalize an active todo when a normal visible assistant answer ends the turn."""
    next_events = list(progress_events or [])
    if not conversation_id:
        return todo_snapshot, next_events

    try:
        from ...tools.handlers.plan import (
            complete_todo_after_final_answer,
            get_active_plan_id,
            get_todo_handler_for_session,
            has_active_todo,
        )
        from ..message_parts import serialize_plan_to_chat_todo

        if not has_active_todo(conversation_id):
            return todo_snapshot, next_events

        plan_id = get_active_plan_id(conversation_id) or ""
        handler = get_todo_handler_for_session(conversation_id)
        plan = handler.get_plan_for(conversation_id) if handler else None
        seed_snapshot = serialize_plan_to_chat_todo(plan) if isinstance(plan, dict) else None

        if not complete_todo_after_final_answer(conversation_id):
            return seed_snapshot or todo_snapshot, next_events

        next_snapshot = serialize_plan_to_chat_todo(plan) or seed_snapshot or todo_snapshot
        event_plan_id = plan_id or (seed_snapshot or {}).get("id") or ""
        already_completed = any(
            ev.get("type") == "todo_completed"
            and (not event_plan_id or not ev.get("planId") or ev.get("planId") == event_plan_id)
            for ev in next_events
            if isinstance(ev, dict)
        )
        if not already_completed:
            event: dict[str, Any] = {"type": "todo_completed"}
            if event_plan_id:
                event["planId"] = event_plan_id
            next_events = _observe_progress_event_journal(next_events, event)
            next_snapshot = _observe_todo_snapshot_event(next_snapshot, event)
        return next_snapshot, next_events
    except Exception:
        logger.debug("[Chat API] final-answer todo completion failed", exc_info=True)
        return todo_snapshot, next_events
