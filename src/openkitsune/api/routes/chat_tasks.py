"""Async chat task API: submit -> poll -> cancel.

Web clients need a transport that does not depend on a long-lived SSE
connection staying open while the agent runs tool loops or compresses context.
This module mirrors the Telegram adapter's execution shape: the agent turn runs
as a background asyncio task, and the client polls for the final answer.

The SSE path in ``chat.py`` is left untouched; this is an opt-in transport.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from openkitsune.core.engine_bridge import to_engine

from ..schemas import ChatRequest
from . import chat as chat_routes
from .conversation_lifecycle import get_lifecycle_manager
from .double_texting import DoubleTextingPolicy

logger = logging.getLogger(__name__)

router = APIRouter()

MAX_CONCURRENT_CHAT_TASKS = 2
TERMINAL_TTL_SECONDS = 1800.0
EXPIRED_RETENTION_SECONDS = 300.0
RUNNING_STALE_SECONDS = 7200.0
MAX_RECORDS = 200

ChatTaskStatus = Literal[
    "queued",
    "running",
    "succeeded",
    "awaiting_action",
    "failed",
    "cancelled",
    "expired",
]

_TERMINAL_STATUSES = frozenset({"succeeded", "awaiting_action", "failed", "cancelled", "expired"})


@dataclass
class ChatTaskRecord:
    """In-process state for one async chat turn."""

    task_id: str
    conversation_id: str
    request_id: str
    status: ChatTaskStatus = "queued"
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    expired_at: float | None = None
    message: str = ""
    pending_action: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    cancel_requested: bool = False
    completion_actions: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        now = time.time()
        end = self.finished_at or now
        start = self.started_at or self.created_at
        return {
            "task_id": self.task_id,
            "conversation_id": self.conversation_id,
            "request_id": self.request_id,
            "status": self.status,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "elapsed_seconds": round(max(0.0, end - start), 3),
            "message": self.message,
            "pending_action": self.pending_action,
            "error": self.error,
            "cancel_requested": self.cancel_requested,
        }


class ChatTaskRegistry:
    """TTL registry for async chat tasks (single-process, API-loop only)."""

    def __init__(self) -> None:
        self._records: dict[str, ChatTaskRecord] = {}

    # ── lifecycle ────────────────────────────────────────────────────

    def create(
        self,
        conversation_id: str,
        request_id: str,
        completion_actions: list[dict[str, Any]] | None = None,
    ) -> ChatTaskRecord:
        self._expire()
        self._evict_if_needed()
        record = ChatTaskRecord(
            task_id=f"ct_{uuid.uuid4().hex[:12]}",
            conversation_id=conversation_id,
            request_id=request_id,
            completion_actions=list(completion_actions or []),
        )
        self._records[record.task_id] = record
        return record

    def get(self, task_id: str) -> ChatTaskRecord | None:
        self._expire()
        return self._records.get(task_id)

    def mark_running(self, task_id: str) -> None:
        record = self._records.get(task_id)
        if record is None or record.status != "queued":
            return
        record.status = "running"
        record.started_at = time.time()

    def mark_succeeded(
        self,
        task_id: str,
        *,
        message: str,
        pending_action: dict[str, Any] | None = None,
    ) -> None:
        record = self._records.get(task_id)
        if record is None or record.status in _TERMINAL_STATUSES:
            return
        record.message = message
        record.pending_action = pending_action
        record.status = "awaiting_action" if pending_action else "succeeded"
        record.finished_at = time.time()

    def mark_failed(self, task_id: str, code: str, message: str) -> None:
        record = self._records.get(task_id)
        if record is None or record.status in _TERMINAL_STATUSES:
            return
        record.status = "failed"
        record.error = {"code": code, "message": message}
        record.finished_at = time.time()

    def mark_cancelled(self, task_id: str) -> None:
        record = self._records.get(task_id)
        if record is None or record.status in _TERMINAL_STATUSES:
            return
        record.status = "cancelled"
        record.finished_at = time.time()

    def request_cancel(self, task_id: str) -> bool:
        record = self._records.get(task_id)
        if record is None or record.status in _TERMINAL_STATUSES:
            return False
        record.cancel_requested = True
        return True

    def snapshot(self) -> list[dict[str, Any]]:
        self._expire()
        rows: list[dict[str, Any]] = []
        for record in self._records.values():
            row = record.to_dict()
            if len(row["message"]) > 200:
                row["message"] = row["message"][:200] + "..."
            rows.append(row)
        return rows

    def reset_for_tests(self) -> None:
        self._records.clear()

    # ── internals ────────────────────────────────────────────────────

    def _expire(self) -> None:
        now = time.time()
        for record in list(self._records.values()):
            if record.status in ("queued", "running"):
                reference = record.started_at or record.created_at
                if now - reference > RUNNING_STALE_SECONDS:
                    record.status = "failed"
                    record.error = {
                        "code": "task_stale",
                        "message": "task exceeded the maximum run time",
                    }
                    record.finished_at = now
                continue
            if record.status != "expired":
                if record.finished_at and now - record.finished_at > TERMINAL_TTL_SECONDS:
                    record.status = "expired"
                    record.message = ""
                    record.pending_action = None
                    record.expired_at = now
                continue
            if record.expired_at and now - record.expired_at > EXPIRED_RETENTION_SECONDS:
                self._records.pop(record.task_id, None)

    def _evict_if_needed(self) -> None:
        overflow = len(self._records) - MAX_RECORDS + 1
        if overflow <= 0:
            return
        terminal = sorted(
            (r for r in self._records.values() if r.status in _TERMINAL_STATUSES),
            key=lambda r: r.finished_at or r.created_at,
        )
        for record in terminal[:overflow]:
            self._records.pop(record.task_id, None)


# ── app.state helpers ────────────────────────────────────────────────


def _get_registry(app: Any) -> ChatTaskRegistry:
    registry = getattr(app.state, "chat_task_registry", None)
    if registry is None:
        registry = ChatTaskRegistry()
        app.state.chat_task_registry = registry
    return registry


def _get_semaphore(app: Any) -> asyncio.Semaphore:
    semaphore = getattr(app.state, "chat_task_semaphore", None)
    if semaphore is None:
        limit = MAX_CONCURRENT_CHAT_TASKS if getattr(app.state, "agent_pool", None) else 1
        semaphore = asyncio.Semaphore(limit)
        app.state.chat_task_semaphore = semaphore
    return semaphore


def _get_runners(app: Any) -> dict[str, asyncio.Task]:
    runners = getattr(app.state, "chat_task_runners", None)
    if runners is None:
        runners = {}
        app.state.chat_task_runners = runners
    return runners


def cancel_all_chat_tasks(app: Any) -> None:
    """Cancel every in-flight runner (best-effort shutdown hook)."""
    runners = getattr(app.state, "chat_task_runners", None)
    if not isinstance(runners, dict):
        return
    for task in list(runners.values()):
        if not task.done():
            task.cancel()


# ── pending-action mapping ───────────────────────────────────────────


def _pending_action_for_reply(
    actual_agent: Any,
    conversation_id: str,
    reply: str,
) -> dict[str, Any] | None:
    reasoning = getattr(actual_agent, "reasoning_engine", None)
    if getattr(reasoning, "_last_exit_reason", "") != "ask_user":
        return None
    try:
        from openkitsune.core.confirmation_state import get_confirmation_store

        pending = get_confirmation_store().get(conversation_id)
    except Exception:
        pending = None
    if pending is not None:
        return {
            "type": "confirmation",
            "question": reply,
            "confirmation_id": pending.confirmation_id,
        }
    return {"type": "ask_user", "question": reply}


def _risk_response_message(value: Any) -> str:
    """Extract a user-visible message from a pending-risk answer response."""
    payload: Any = value
    if isinstance(value, JSONResponse):
        try:
            payload = json.loads(value.body.decode("utf-8"))
        except Exception:
            payload = None
    if isinstance(payload, dict):
        for key in ("message", "detail", "result", "status"):
            text = payload.get(key)
            if isinstance(text, str) and text:
                return text
        return json.dumps(payload, ensure_ascii=False)
    return str(payload or "")


# ── background runner ────────────────────────────────────────────────


async def _run_chat_task(
    app: Any,
    record: ChatTaskRecord,
    body: ChatRequest,
    ask_reply_context: Any,
    agent: Any,
    busy_generation: int,
    spatial_ip: str | None,
) -> None:
    registry = _get_registry(app)
    semaphore = _get_semaphore(app)
    session_manager = getattr(app.state, "session_manager", None)
    lifecycle = get_lifecycle_manager()
    acquired = False
    session = None
    previous_unattended: bool | None = None
    previous_strategy: str | None = None
    spatial_token = None

    from openkitsune.core.policy_v2 import DeferredApprovalRequired

    try:
        await semaphore.acquire()
        acquired = True

        if record.cancel_requested:
            registry.mark_cancelled(record.task_id)
            return

        registry.mark_running(record.task_id)
        actual_agent = chat_routes._resolve_agent(agent)
        if actual_agent is None:
            registry.mark_failed(record.task_id, "agent_not_ready", "Agent 未初始化")
            return

        try:
            if not actual_agent._initialized:
                await to_engine(actual_agent.initialize())
        except Exception as exc:
            logger.exception("[ChatTask] agent initialize failed (task=%s)", record.task_id)
            registry.mark_failed(record.task_id, "agent_init_failed", str(exc))
            return

        session_messages: list[dict] = []
        if session_manager is not None:
            try:
                session = session_manager.get_session(
                    channel="desktop",
                    chat_id=record.conversation_id,
                    user_id="desktop_user",
                    create_if_missing=True,
                )
            except Exception as exc:
                logger.warning("[ChatTask] session bootstrap failed: %s", exc)
                session = None
            if session is not None:
                if body.agent_profile_id:
                    chat_routes._apply_agent_profile(session, body.agent_profile_id)
                user_attachments = chat_routes._history_attachments_from_request(body.attachments)
                meta = {"attachments": user_attachments} if user_attachments else {}
                session.add_message("user", body.message or "", **meta)
                if ask_reply_context is not None:
                    chat_routes._backfill_ask_user_answer(session, ask_reply_context.answer)
                # Async tasks have no synchronous confirm channel: mark the
                # session unattended for this turn only so CONFIRM-class tools
                # defer to the inbox instead of hanging. Restored in finally.
                previous_unattended = getattr(session, "is_unattended", False)
                previous_strategy = getattr(session, "unattended_strategy", "")
                session.is_unattended = True
                session.unattended_strategy = "defer_to_inbox"
                session_messages = session.context.get_messages()

        if spatial_ip is not None:
            try:
                from openkitsune.core.spatial_context import bind_spatial_request

                spatial_token = bind_spatial_request(spatial_ip, allow_host_fallback=True)
            except Exception:
                spatial_token = None

        effective_mode = body.mode or "agent"
        if body.plan_mode and effective_mode == "agent":
            effective_mode = "plan"

        try:
            reply = await to_engine(
                actual_agent.chat_with_session(
                    message=body.message or "",
                    session_messages=session_messages,
                    session_id=record.conversation_id,
                    session=session,
                    gateway=None,
                    mode=effective_mode,
                    endpoint_override=body.endpoint,
                    endpoint_policy=body.endpoint_policy,
                    thinking_mode=body.thinking_mode,
                    thinking_depth=body.thinking_depth,
                    ask_user_reply=ask_reply_context,
                )
            )
        except asyncio.CancelledError:
            registry.mark_cancelled(record.task_id)
            raise
        except DeferredApprovalRequired as exc:
            pending_id = exc.pending_id or ""
            pending_action = {
                "type": "approval",
                "approval_id": pending_id,
                "approval_url": f"/api/pending_approvals/{pending_id}" if pending_id else None,
                "resolve_url": (
                    f"/api/pending_approvals/{pending_id}/resolve" if pending_id else None
                ),
                "unattended_strategy": exc.unattended_strategy,
                "message": str(exc) or "工具调用需要 owner 审批",
            }
            registry.mark_succeeded(
                record.task_id,
                message=str(exc) or "工具调用需要 owner 审批",
                pending_action=pending_action,
            )
            return
        except Exception as exc:
            logger.exception("[ChatTask] agent turn failed (task=%s)", record.task_id)
            if record.cancel_requested:
                registry.mark_cancelled(record.task_id)
            else:
                registry.mark_failed(record.task_id, "chat_task_failed", str(exc))
            return

        if session is not None:
            try:
                meta = {}
                if body.completion_actions:
                    meta["completion_actions"] = [
                        action.model_dump(mode="json") for action in body.completion_actions
                    ]
                session.add_message("assistant", reply or "", **meta)
                if session_manager is not None:
                    await asyncio.to_thread(session_manager.persist)
            except Exception:
                logger.debug("[ChatTask] assistant persist failed", exc_info=True)

        pending_action = _pending_action_for_reply(
            actual_agent, record.conversation_id, reply or ""
        )
        registry.mark_succeeded(
            record.task_id,
            message=reply or "",
            pending_action=pending_action,
        )
    except asyncio.CancelledError:
        registry.mark_cancelled(record.task_id)
        raise
    except Exception as exc:
        logger.exception("[ChatTask] runner crashed (task=%s)", record.task_id)
        registry.mark_failed(record.task_id, "chat_task_crashed", str(exc))
    finally:
        if spatial_token is not None:
            try:
                from openkitsune.core.spatial_context import reset_spatial_request

                reset_spatial_request(spatial_token)
            except Exception:
                pass
        if session is not None:
            try:
                if previous_unattended is not None:
                    session.is_unattended = previous_unattended
                if previous_strategy is not None:
                    session.unattended_strategy = previous_strategy
            except Exception:
                pass
        try:
            await lifecycle.finish(record.conversation_id, generation=busy_generation)
        except Exception:
            logger.warning(
                "[ChatTask] lifecycle.finish failed (task=%s)", record.task_id, exc_info=True
            )
        if acquired:
            semaphore.release()
        _get_runners(app).pop(record.task_id, None)


# ── endpoints ────────────────────────────────────────────────────────


@router.post("/api/chat/tasks")
async def submit_chat_task(request: Request, body: ChatRequest):
    """Submit an async chat turn and return immediately with a task id."""
    session_manager = getattr(request.app.state, "session_manager", None)
    if not body.conversation_id:
        body.conversation_id = f"async_{uuid.uuid4().hex[:12]}"
    conversation_id = body.conversation_id
    request_id = f"chat_task_{uuid.uuid4().hex[:12]}"

    effective_mode = body.mode or "agent"
    if body.plan_mode and effective_mode == "agent":
        effective_mode = "plan"
    if effective_mode == "plan":
        return JSONResponse(
            status_code=400,
            content={
                "error": "plan_mode_requires_sse",
                "message": "后台任务模式不支持 plan 模式；请关闭后台任务模式或改用流式对话。",
                "conversation_id": conversation_id,
            },
        )

    try:
        chat_routes._bootstrap_working_directory(request, body, session_manager)
    except HTTPException as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": str(exc.detail), "message": str(exc.detail)},
        )

    ask_reply_context = chat_routes._ask_user_reply_context(body)
    if ask_reply_context is not None and not (body.message or "").strip():
        body.message = ask_reply_context.answer
    if not (body.message or "").strip() and not body.attachments:
        return JSONResponse(
            status_code=400,
            content={"error": "empty_message", "message": "消息内容不能为空"},
        )

    if not chat_routes._chat_endpoint_names():
        return JSONResponse(
            status_code=400,
            content={
                "error": "no_chat_endpoints_configured",
                "message": "尚未配置主聊天 LLM 端点。",
            },
        )

    registry = _get_registry(request.app)

    # A reply to a pending high-risk confirmation is a controlled action, not a
    # new agent turn: run it inline and return a terminal task record.
    try:
        risk_response = await chat_routes._handle_pending_risk_answer(
            request=request,
            conversation_id=conversation_id,
            answer=body.message or "",
            as_stream=False,
        )
    except Exception as exc:
        return chat_routes._chat_startup_error_response(
            exc,
            conversation_id=conversation_id,
            request_id=request_id,
            stage="pending_risk_answer",
        )
    if isinstance(risk_response, chat_routes._RiskAuthorizedReplay):
        body.message = risk_response.original_message
    elif risk_response is not None:
        record = registry.create(conversation_id, request_id)
        registry.mark_running(record.task_id)
        registry.mark_succeeded(record.task_id, message=_risk_response_message(risk_response))
        return JSONResponse(
            status_code=202,
            content=record.to_dict(),
            headers={"Location": f"/api/chat/tasks/{record.task_id}"},
        )

    try:
        agent = await chat_routes._get_agent_for_session(
            request, conversation_id, body.agent_profile_id
        )
    except Exception as exc:
        return chat_routes._chat_startup_error_response(
            exc,
            conversation_id=conversation_id,
            request_id=request_id,
            stage="agent_init",
        )
    if chat_routes._resolve_agent(agent) is None:
        return JSONResponse(
            status_code=503,
            content={"error": "agent_not_ready", "message": "Agent 未初始化"},
        )

    lifecycle = get_lifecycle_manager()
    try:
        start_result = await lifecycle.start(
            conversation_id,
            f"chat_task_{uuid.uuid4().hex[:8]}",
            policy=DoubleTextingPolicy.REJECT,
        )
    except Exception as exc:
        return chat_routes._chat_startup_error_response(
            exc,
            conversation_id=conversation_id,
            request_id=request_id,
            stage="conversation_lifecycle",
        )
    if start_result.conflict is not None:
        conflict = start_result.conflict
        return JSONResponse(
            status_code=409,
            headers={"Retry-After": "2"},
            content={
                "error": "conversation_busy",
                "conversation_id": conversation_id,
                "busy_client_id": conflict.client_id,
                "busy_since": conflict.start_time,
                "retry_after_ms": 2000,
                "message": "该会话当前被其他请求占用，请等待空闲后重试。",
            },
        )

    spatial_ip = None
    try:
        from openkitsune.config import settings
        from openkitsune.core.spatial_context import extract_public_ip

        spatial_ip = extract_public_ip(
            request.client.host if request.client else "",
            request.headers.get("x-forwarded-for", ""),
            settings.spatial_trusted_proxies,
        )
    except Exception:
        spatial_ip = None

    completion_actions = None
    if body.completion_actions:
        completion_actions = [action.model_dump(mode="json") for action in body.completion_actions]
    record = registry.create(conversation_id, request_id, completion_actions)
    runner = asyncio.create_task(
        _run_chat_task(
            request.app,
            record,
            body,
            ask_reply_context,
            agent,
            start_result.generation,
            spatial_ip,
        )
    )
    _get_runners(request.app)[record.task_id] = runner

    def _drop_runner(_task: asyncio.Task, tid: str = record.task_id) -> None:
        _get_runners(request.app).pop(tid, None)

    runner.add_done_callback(_drop_runner)

    return JSONResponse(
        status_code=202,
        content=record.to_dict(),
        headers={"Location": f"/api/chat/tasks/{record.task_id}"},
    )


@router.get("/api/chat/tasks/{task_id}")
async def get_chat_task(request: Request, task_id: str):
    """Poll one async chat task."""
    record = _get_registry(request.app).get(task_id)
    if record is None:
        return JSONResponse(
            status_code=404,
            content={
                "error": "task_not_found",
                "message": "任务不存在或已过期",
                "task_id": task_id,
            },
        )
    return record.to_dict()


@router.post("/api/chat/tasks/{task_id}/cancel")
async def cancel_chat_task(request: Request, task_id: str):
    """Cancel a queued or running async chat task (idempotent)."""
    registry = _get_registry(request.app)
    record = registry.get(task_id)
    if record is None:
        return JSONResponse(
            status_code=404,
            content={
                "error": "task_not_found",
                "message": "任务不存在或已过期",
                "task_id": task_id,
            },
        )
    if record.status in _TERMINAL_STATUSES:
        return {"task_id": task_id, "status": record.status, "action": "noop"}

    registry.request_cancel(task_id)

    if record.status == "queued":
        runner = _get_runners(request.app).get(task_id)
        if runner is not None and not runner.done():
            runner.cancel()
        registry.mark_cancelled(task_id)
        try:
            await get_lifecycle_manager().finish(record.conversation_id)
        except Exception:
            logger.debug("[ChatTask] lifecycle.finish on queued cancel failed", exc_info=True)
        return {"task_id": task_id, "status": record.status, "action": "cancel"}

    agent = None
    pool = getattr(request.app.state, "agent_pool", None)
    if pool is not None:
        try:
            agent = pool.get_existing(record.conversation_id)
        except Exception:
            agent = None
    if agent is None:
        agent = getattr(request.app.state, "agent", None)
    actual_agent = chat_routes._resolve_agent(agent)
    if actual_agent is not None:
        try:
            await chat_routes._cancel_running_chat_task(
                actual_agent,
                record.conversation_id,
                "chat task cancelled by user",
                source="ChatTaskCancel",
            )
        except Exception as exc:
            logger.warning("[ChatTask] agent cancel failed (task=%s): %s", task_id, exc)

    return {"task_id": task_id, "status": record.status, "action": "cancel"}


@router.get("/api/chat/tasks")
async def list_chat_tasks(request: Request):
    """Diagnostics snapshot of in-process chat tasks."""
    return {"tasks": _get_registry(request.app).snapshot()}
