"""Unit tests for the async chat task registry."""

import time

import pytest

from openkitsune.api.routes.chat_tasks import (
    EXPIRED_RETENTION_SECONDS,
    MAX_RECORDS,
    RUNNING_STALE_SECONDS,
    TERMINAL_TTL_SECONDS,
    ChatTaskRegistry,
)


@pytest.fixture
def registry():
    reg = ChatTaskRegistry()
    yield reg
    reg.reset_for_tests()


def _finish(registry: ChatTaskRegistry, record, message: str = "ok"):
    registry.mark_running(record.task_id)
    registry.mark_succeeded(record.task_id, message=message)


def test_create_starts_queued(registry):
    record = registry.create("conv-1", "req-1")
    assert record.task_id.startswith("ct_")
    assert record.status == "queued"
    assert record.started_at is None

    payload = record.to_dict()
    assert payload["conversation_id"] == "conv-1"
    assert payload["status"] == "queued"
    assert payload["elapsed_seconds"] >= 0


def test_mark_running_then_succeeded(registry):
    record = registry.create("conv-1", "req-1")
    registry.mark_running(record.task_id)
    assert record.status == "running"
    assert record.started_at is not None

    registry.mark_succeeded(record.task_id, message="final answer")
    assert record.status == "succeeded"
    assert record.message == "final answer"
    assert record.finished_at is not None


def test_pending_action_marks_awaiting_action(registry):
    record = registry.create("conv-1", "req-1")
    registry.mark_running(record.task_id)
    registry.mark_succeeded(
        record.task_id,
        message="need approval",
        pending_action={"type": "approval", "approval_id": "p1"},
    )
    assert record.status == "awaiting_action"
    assert record.pending_action == {"type": "approval", "approval_id": "p1"}


def test_failed_and_cancelled_are_terminal(registry):
    failed = registry.create("conv-1", "req-1")
    registry.mark_running(failed.task_id)
    registry.mark_failed(failed.task_id, "boom", "exploded")
    assert failed.status == "failed"
    assert failed.error == {"code": "boom", "message": "exploded"}

    cancelled = registry.create("conv-2", "req-2")
    assert registry.request_cancel(cancelled.task_id) is True
    registry.mark_cancelled(cancelled.task_id)
    assert cancelled.status == "cancelled"

    # A late success must not resurrect a cancelled task.
    registry.mark_succeeded(cancelled.task_id, message="late")
    assert cancelled.status == "cancelled"


def test_terminal_record_expires_then_is_dropped(registry):
    record = registry.create("conv-1", "req-1")
    _finish(registry, record)

    record.finished_at = time.time() - TERMINAL_TTL_SECONDS - 1
    got = registry.get(record.task_id)
    assert got is not None
    assert got.status == "expired"
    assert got.message == ""
    assert got.pending_action is None

    got.expired_at = time.time() - EXPIRED_RETENTION_SECONDS - 1
    assert registry.get(record.task_id) is None


def test_stale_running_task_fails(registry):
    record = registry.create("conv-1", "req-1")
    registry.mark_running(record.task_id)
    record.started_at = time.time() - RUNNING_STALE_SECONDS - 1

    got = registry.get(record.task_id)
    assert got is not None
    assert got.status == "failed"
    assert got.error["code"] == "task_stale"


def test_registry_evicts_oldest_terminal_records(registry):
    base = time.time() - 100
    oldest = registry.create("conv-oldest", "req")
    _finish(registry, oldest)
    oldest.finished_at = base

    for index in range(MAX_RECORDS - 1):
        record = registry.create(f"conv-{index}", "req")
        _finish(registry, record)
        record.finished_at = base + index + 1

    registry.create("conv-extra", "req")

    assert len(registry._records) == MAX_RECORDS
    assert oldest.task_id not in registry._records


def test_snapshot_truncates_long_messages(registry):
    record = registry.create("conv-1", "req-1")
    _finish(registry, record, message="x" * 500)

    rows = registry.snapshot()
    assert len(rows) == 1
    assert rows[0]["message"].endswith("...")
    assert len(rows[0]["message"]) <= 203


def test_reset_for_tests_clears_records(registry):
    registry.create("conv-1", "req-1")
    registry.reset_for_tests()
    assert registry.snapshot() == []
