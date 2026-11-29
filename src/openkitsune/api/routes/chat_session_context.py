"""Chat request/session context helpers extracted from the chat route.

Covers conversation-root bootstrapping, desktop session lookup, startup error
shaping and resume-idle decisions. Kept separate from the SSE state machine so
these request-scoped rules can be unit-tested without an HTTP stream.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from ..schemas import AttachmentInfo, ChatRequest

logger = logging.getLogger(__name__)


def _should_replace_context_usage(
    previous: dict[str, Any] | None,
    incoming: dict[str, Any],
) -> bool:
    """Keep provider usage authoritative within the same request iteration."""
    if not isinstance(previous, dict):
        return True
    previous_scope = str(previous.get("context_scope_id") or "")
    incoming_scope = str(incoming.get("context_scope_id") or "")
    if previous_scope and incoming_scope and previous_scope != incoming_scope:
        return True
    previous_provider = (
        previous.get("source") == "provider" and previous.get("usage_estimated") is not True
    )
    incoming_provider = (
        incoming.get("source") == "provider" and incoming.get("usage_estimated") is not True
    )
    if previous_provider and not incoming_provider:
        return False
    previous_updated = float(previous.get("updated_at") or 0)
    incoming_updated = float(incoming.get("updated_at") or 0)
    return incoming_provider or incoming_updated >= previous_updated


def _bootstrap_working_directory(
    request: Request,
    body: ChatRequest,
    session_manager: object | None,
):
    """Create/validate the immutable conversation root before streaming starts."""
    if session_manager is None or not body.conversation_id:
        return None
    requested: str | None = None
    try:
        from ...core.feature_flags import is_enabled

        enabled = is_enabled("session_working_directory_v1")
    except Exception:
        enabled = True
    if enabled and body.working_directory:
        from ..working_directories import authorize_working_directory

        requested = str(authorize_working_directory(request, body.working_directory))

    existing = session_manager.get_session(
        channel="desktop",
        chat_id=body.conversation_id,
        user_id="desktop_user",
        create_if_missing=False,
    )
    if existing is not None and requested:
        from ...core.working_directory import session_working_directory

        if session_working_directory(existing) != __import__("pathlib").Path(requested):
            raise HTTPException(status_code=409, detail="working_directory_locked")
    session = existing or session_manager.get_session(
        channel="desktop",
        chat_id=body.conversation_id,
        user_id="desktop_user",
        create_if_missing=True,
        working_directory=requested,
    )
    if session is not None:
        from ..working_directories import resolve_chat_attachments

        resolve_chat_attachments(body.attachments, session)
    return session


def _history_attachments_from_request(
    attachments: list[AttachmentInfo] | None,
) -> list[dict[str, Any]]:
    return [att.to_chat_attachment_dict() for att in attachments or []]


def _chat_startup_error_response(
    exc: Exception,
    *,
    conversation_id: str,
    request_id: str,
    stage: str,
) -> JSONResponse:
    """Return a structured pre-stream error instead of FastAPI's bare 500 page."""
    logger.exception(
        "[Chat API] Pre-stream startup failed stage=%s conv=%s request=%s",
        stage,
        conversation_id,
        request_id,
    )
    detail = str(exc)[:300] if str(exc) else type(exc).__name__
    return JSONResponse(
        status_code=503,
        content={
            "error": "chat_startup_failed",
            "stage": stage,
            "conversation_id": conversation_id,
            "request_id": request_id,
            "retryable": True,
            "message": "聊天服务启动本轮回复时遇到临时异常，消息没有丢失。请稍后重试，或切换一个可用的模型端点。",
            "hint": "如果后端健康但仍反复出现，请检查模型端点网络、API Key 或当前端点是否可用。",
            "detail": detail,
        },
    )


def _chat_endpoint_names() -> set[str]:
    """Return configured main-chat endpoint names.

    Compiler/STT endpoints are intentionally excluded here: they can validate
    API keys or support prompt compilation, but they cannot serve chat turns.
    """
    try:
        from openkitsune.api.routes.config import _get_endpoint_manager

        mgr = _get_endpoint_manager()
        return {
            str(ep.get("name"))
            for ep in (mgr.list_endpoints("endpoints") or [])
            if ep.get("name") and ep.get("enabled", True)
        }
    except Exception as exc:
        logger.warning("[Chat API] Failed to inspect chat endpoints: %s", exc)
        return set()


def _should_emit_resume_task_idle(
    *,
    busy: bool,
    terminal_seen: bool,
    seconds_since_event: float,
) -> bool:
    """Whether ``/api/chat/resume`` may close with synthetic task_idle.

    Busy state alone is not a completion signal: the lifecycle lease can be
    released by stale cleanup, explicit cancel, or background handoff.  Resume
    only uses synthetic ``done`` after the SSE session itself has observed a
    real terminal event for the current turn.
    """
    return (not busy) and terminal_seen and seconds_since_event > 1.0
