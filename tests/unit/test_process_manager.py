"""End-to-end tests for the non-blocking background process manager."""

from __future__ import annotations

import asyncio
import sys
import time

from openkitsune.tools.processes import ProcessManager


def _python(code: str) -> str:
    return f'"{sys.executable}" -c "{code}"'


async def _wait_done(task, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while task.running and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    assert not task.running, "process did not finish before timeout"


async def test_start_returns_immediately_and_status_reads_output(tmp_path):
    manager = ProcessManager(default_cwd=str(tmp_path), output_dir=tmp_path)
    code = "import time; print('one', flush=True); time.sleep(2); print('two', flush=True)"

    started = time.monotonic()
    task = await manager.start(_python(code), cwd=str(tmp_path), description="two-step")
    elapsed = time.monotonic() - started

    assert task.task_id.startswith("bash-")
    assert task.pid is not None
    assert elapsed < 1.0, f"bash_start blocked for {elapsed:.2f}s"

    await asyncio.sleep(0.3)
    text, _offset, _total, _more = manager.read_output(task, offset=None, max_bytes=65536)
    assert "one" in text
    assert "two" not in text

    await _wait_done(task)
    text, _offset, _total, _more = manager.read_output(task, offset=None, max_bytes=65536)
    assert "two" in text
    assert task.exit_code == 0
    assert task.output_path.exists()

    await manager.kill(task, wait_ms=0)


async def test_status_long_poll_returns_on_new_output(tmp_path):
    manager = ProcessManager(default_cwd=str(tmp_path), output_dir=tmp_path)
    code = "import time; print('first', flush=True); time.sleep(0.6); print('second', flush=True)"

    task = await manager.start(_python(code), cwd=str(tmp_path))
    version0 = task.version  # snapshot BEFORE sleeping: first may already have arrived
    await asyncio.sleep(0.1)

    # Wait for the first chunk; the incremental cursor excludes the header.
    await manager.wait_for_change(task, version0, 5000)
    text, _offset, _total, _more = manager.read_output(task, offset=None, max_bytes=65536)
    assert "first" in text
    assert "second" not in text

    started = time.monotonic()
    await manager.wait_for_change(task, task.version, 5000)
    waited = time.monotonic() - started

    assert waited < 3.0, f"long poll did not return on new output ({waited:.2f}s)"
    text, _offset, _total, _more = manager.read_output(task, offset=None, max_bytes=65536)
    assert "second" in text

    await _wait_done(task)
    await manager.kill(task, wait_ms=0)


async def test_stdin_reaches_running_process(tmp_path):
    manager = ProcessManager(default_cwd=str(tmp_path), output_dir=tmp_path)
    code = "import sys; line = sys.stdin.readline(); print('got:' + line.strip(), flush=True)"

    task = await manager.start(_python(code), cwd=str(tmp_path))
    ok, detail = await manager.write_stdin(task, "hello")
    assert ok, detail

    await _wait_done(task)
    text, _offset, _total, _more = manager.read_output(task, offset=None, max_bytes=65536)
    assert "got:hello" in text
    assert task.exit_code == 0

    await manager.kill(task, wait_ms=0)


async def test_kill_terminates_process_tree(tmp_path):
    manager = ProcessManager(default_cwd=str(tmp_path), output_dir=tmp_path)
    task = await manager.start(_python("import time; time.sleep(30)"), cwd=str(tmp_path))
    await asyncio.sleep(0.2)
    assert task.running

    await manager.kill(task, wait_ms=8000)
    await asyncio.sleep(0.2)

    assert not task.running
    assert task.status in ("killed", "exited")


async def test_list_tracks_running_and_finished_tasks(tmp_path):
    manager = ProcessManager(default_cwd=str(tmp_path), output_dir=tmp_path)
    first = await manager.start(_python("print('a', flush=True)"), cwd=str(tmp_path))
    second = await manager.start(_python("import time; time.sleep(30)"), cwd=str(tmp_path))

    try:
        await _wait_done(first)
        ids = {task.task_id for task in manager.list()}
        assert first.task_id in ids
        assert second.task_id in ids
        running = {task.task_id for task in manager.list() if task.running}
        assert second.task_id in running
        assert first.task_id not in running
    finally:
        await manager.kill(second, wait_ms=8000)
        await manager.kill(first, wait_ms=0)
