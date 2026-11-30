"""Non-blocking background process manager.

Backs the ``bash_*`` tool family.  The core contract is that starting a
process never waits for it: ``start()`` spawns the subprocess, attaches a
collector task, and returns immediately.  Callers inspect progress with
``status()`` (optionally long-polling), feed interactive prompts with
``write_stdin()``, and tear the whole process tree down with ``kill()``.

Output is streamed to ``data/processes/<task_id>.log`` and also tracked by
byte offset, so ``status()`` can return only the bytes produced since the
previous poll without keeping unbounded buffers in memory.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..config import settings

logger = logging.getLogger(__name__)

MAX_WAIT_MS = 60_000
DEFAULT_MAX_READ_BYTES = 32 * 1024
MAX_TASKS = 100
_KILL_WAIT_TIMEOUT_S = 5.0
_POSIX_TERM_GRACE_S = 1.0
_COLLECT_CHUNK_BYTES = 8192


def _process_dir() -> Path:
    directory = Path(settings.openkitsune_home) / "data" / "processes"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _is_windows() -> bool:
    return sys.platform == "win32"


_shell_helper: Any = None


def prepare_shell_command(command: str) -> str:
    """Apply the platform shell conventions used by the old shell tool.

    On Windows, PowerShell cmdlets are wrapped with ``-EncodedCommand`` and
    plain cmd.exe invocations are prefixed with ``chcp 65001`` so UTF-8
    output survives.  POSIX commands pass through unchanged.
    """
    if not _is_windows():
        return command

    global _shell_helper
    if _shell_helper is None:
        try:
            from .shell import ShellTool

            _shell_helper = ShellTool()
        except Exception:  # pragma: no cover - defensive
            logger.warning("ShellTool helper unavailable; passing command through as-is")
            return command

    if _shell_helper._needs_powershell(command):
        return _shell_helper._wrap_for_powershell(command)
    return f"chcp 65001 >nul && {command}"


@dataclass
class ProcessTask:
    """One background process tracked by :class:`ProcessManager`."""

    task_id: str
    command: str
    description: str
    cwd: str
    output_path: Path
    pid: int | None = None
    process: asyncio.subprocess.Process | None = None
    status: str = "running"  # running | exited | killed | error
    exit_code: int | None = None
    started_at: float = field(default_factory=time.time)
    ended_at: float | None = None
    output_size: int = 0
    cursor: int = 0
    version: int = 0
    kill_requested: bool = False
    error: str | None = None
    collector: asyncio.Task | None = field(default=None, repr=False)
    file_obj: Any = field(default=None, repr=False)
    stdin_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)

    @property
    def running(self) -> bool:
        return self.status == "running"

    def elapsed_ms(self) -> int:
        end = self.ended_at or time.time()
        return max(0, int((end - self.started_at) * 1000))

    def summary(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "status": self.status,
            "pid": self.pid,
            "exit_code": self.exit_code,
            "elapsed_ms": self.elapsed_ms(),
            "output_bytes": self.output_size,
            "description": self.description,
            "command": self.command,
            "cwd": self.cwd,
            "output_file": str(self.output_path),
        }


class ProcessManager:
    """Per-agent registry of background processes."""

    def __init__(
        self,
        default_cwd: str,
        execution_env_spec: Any = None,
        output_dir: Path | None = None,
    ) -> None:
        self.default_cwd = default_cwd
        self.execution_env_spec = execution_env_spec
        self.tasks: dict[str, ProcessTask] = {}
        self._output_dir = output_dir

    def _resolve_output_dir(self) -> Path:
        if self._output_dir is not None:
            self._output_dir.mkdir(parents=True, exist_ok=True)
            return self._output_dir
        return _process_dir()

    # ── lifecycle ────────────────────────────────────────────────────

    async def start(
        self,
        command: str,
        *,
        cwd: str | None = None,
        description: str = "",
        env: dict[str, str] | None = None,
        env_scope: str | None = None,
    ) -> ProcessTask:
        """Spawn ``command`` and return immediately with a running task."""
        self._prune()

        work_dir = cwd or self.default_cwd
        task_id = f"bash-{uuid.uuid4().hex[:8]}"
        output_path = self._resolve_output_dir() / f"{task_id}.log"

        task = ProcessTask(
            task_id=task_id,
            command=command,
            description=description or "",
            cwd=work_dir,
            output_path=output_path,
        )

        cmd_env = self._build_env(env=env, env_scope=env_scope, task_id=task_id)
        prepared = prepare_shell_command(command)

        kwargs: dict[str, Any] = {}
        if _is_windows():
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True

        process = await asyncio.create_subprocess_shell(
            prepared,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            cwd=work_dir,
            env=cmd_env,
            **kwargs,
        )

        task.process = process
        task.pid = process.pid

        try:
            task.file_obj = open(output_path, "wb")  # noqa: SIM115 - closed by collector
            header = (
                f"# bash_start task={task_id} pid={process.pid}\n"
                f"# command: {command}\n"
                f"# cwd: {work_dir}\n"
                f"# started_at: {time.strftime('%Y-%m-%d %H:%M:%S')}\n\n"
            ).encode()
            task.file_obj.write(header)
            task.file_obj.flush()
        except Exception:
            try:
                process.kill()
            except Exception:
                pass
            raise
        task.output_size = len(header)
        # The header is metadata, not command output: keep it out of the
        # incremental cursor so bash_status only returns process stdout.
        task.cursor = task.output_size

        self.tasks[task_id] = task
        task.collector = asyncio.create_task(self._collect(task))
        logger.info("[bash_start] %s pid=%s cmd=%s", task_id, process.pid, command[:200])
        return task

    def get(self, task_id: str) -> ProcessTask | None:
        return self.tasks.get(task_id)

    def list(self) -> list[ProcessTask]:
        return sorted(self.tasks.values(), key=lambda item: item.started_at, reverse=True)

    async def settle(self, task: ProcessTask, timeout: float = 0.2) -> None:
        """Let the collector finalize a process that already exited.

        ``asyncio.subprocess`` sets ``returncode`` as soon as the child exits,
        but the collector still has to drain the pipe and write the footer.
        Status/listing callers use this to avoid reporting ``running`` for a
        process that is already gone.
        """
        if not task.running or task.process is None:
            return
        if task.process.returncode is None or task.collector is None:
            return
        try:
            await asyncio.wait_for(asyncio.shield(task.collector), timeout=timeout)
        except Exception:  # noqa: BLE001 - best effort
            pass

    async def kill(self, task: ProcessTask, wait_ms: int = 1000) -> None:
        """Kill the whole process tree and optionally wait for it to settle."""
        if not task.running:
            return

        process = task.process
        if process is not None and process.returncode is not None:
            # The process already exited; the collector just has not finalized
            # the task yet. Do not mislabel a natural exit as "killed".
            if wait_ms > 0:
                await self.wait_for_change(task, task.version, wait_ms)
            return

        task.kill_requested = True
        pid = task.pid
        if pid:
            if _is_windows():
                await asyncio.to_thread(self._taskkill_sync, pid)
            else:
                await self._kill_posix(pid, task.process)

        if wait_ms > 0:
            await self.wait_for_change(task, task.version, wait_ms)

    async def write_stdin(
        self,
        task: ProcessTask,
        text: str,
        *,
        append_newline: bool = True,
        close_stdin: bool = False,
    ) -> tuple[bool, str]:
        process = task.process
        if not task.running or process is None or process.stdin is None:
            return False, "process is not running or stdin is closed"

        payload = text + ("\n" if append_newline else "")
        async with task.stdin_lock:
            try:
                process.stdin.write(payload.encode("utf-8"))
                await process.stdin.drain()
                if close_stdin:
                    process.stdin.close()
            except (BrokenPipeError, ConnectionResetError, RuntimeError) as exc:
                return False, f"stdin write failed: {exc}"
        return True, "written"

    async def wait_for_change(
        self,
        task: ProcessTask,
        last_version: int,
        wait_ms: int,
    ) -> None:
        """Long-poll: return when new output arrives, the task exits, or timeout."""
        wait_ms = max(0, min(int(wait_ms or 0), MAX_WAIT_MS))
        if wait_ms == 0 or task.version > last_version or not task.running:
            return

        task.event.clear()
        if task.version > last_version or not task.running:
            return
        try:
            await asyncio.wait_for(task.event.wait(), timeout=wait_ms / 1000.0)
        except TimeoutError:
            pass

    # ── output ───────────────────────────────────────────────────────

    def read_output(
        self,
        task: ProcessTask,
        *,
        offset: int | None = None,
        max_bytes: int = DEFAULT_MAX_READ_BYTES,
    ) -> tuple[str, int, int, bool]:
        """Read output from ``offset``.

        Returns ``(text, next_offset, total_bytes, has_more)``.  When
        ``offset`` is ``None`` the per-task cursor is used and advanced.
        """
        total = task.output_size
        if offset is None:
            start = task.cursor
        else:
            start = max(0, int(offset))
        if start > total:
            start = total

        limit = max(1, min(int(max_bytes or DEFAULT_MAX_READ_BYTES), 256 * 1024))
        remaining = total - start
        read_size = min(limit, remaining)

        data = b""
        if read_size > 0:
            try:
                with open(task.output_path, "rb") as handle:
                    handle.seek(start)
                    data = handle.read(read_size)
            except FileNotFoundError:
                data = b""

        next_offset = start + len(data)
        if offset is None:
            task.cursor = next_offset
        text = data.decode("utf-8", errors="replace")
        return text, next_offset, total, remaining > len(data)

    # ── internals ────────────────────────────────────────────────────

    async def _collect(self, task: ProcessTask) -> None:
        process = task.process
        if process is None or process.stdout is None:
            return

        exit_code: int | None = None
        try:
            while True:
                chunk = await process.stdout.read(_COLLECT_CHUNK_BYTES)
                if not chunk:
                    break
                task.file_obj.write(chunk)
                task.file_obj.flush()
                task.output_size += len(chunk)
                task.version += 1
                task.event.set()

            exit_code = await process.wait()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - defensive
            task.error = str(exc)
            logger.warning("[bash_status] collector error task=%s: %s", task.task_id, exc)
        finally:
            task.ended_at = time.time()
            if task.status == "running":
                task.status = "killed" if task.kill_requested else "exited"
                if task.error and not task.kill_requested:
                    task.status = "error"
            task.exit_code = exit_code if exit_code is not None else process.returncode

            footer = (
                f"\n\n# bash_status task={task.task_id} status={task.status} "
                f"exit_code={task.exit_code} elapsed_ms={task.elapsed_ms()}\n"
            ).encode()
            try:
                if task.file_obj is not None and not task.file_obj.closed:
                    task.file_obj.write(footer)
                    task.file_obj.flush()
                    task.output_size += len(footer)
            except Exception:
                pass
            finally:
                try:
                    if task.file_obj is not None and not task.file_obj.closed:
                        task.file_obj.close()
                except Exception:
                    pass

            task.version += 1
            task.event.set()

    def _build_env(
        self,
        *,
        env: dict[str, str] | None,
        env_scope: str | None,
        task_id: str,
    ) -> dict[str, str]:
        from ..runtime_manager import build_user_subprocess_environment

        overrides = {str(k): str(v) for k, v in (env or {}).items()}
        merged = build_user_subprocess_environment(overrides)

        spec = self.execution_env_spec
        scope = (env_scope or "").strip().lower()
        if scope == "shared":
            spec = None
        elif scope == "scratch":
            try:
                from ..runtime_envs import resolve_scratch_env

                spec = resolve_scratch_env(session_id=task_id)
            except Exception as exc:
                logger.warning("[bash_start] scratch env unavailable: %s", exc)
                spec = None

        if spec is not None:
            try:
                from ..runtime_manager import apply_execution_environment, ensure_execution_env

                merged = apply_execution_environment(merged, ensure_execution_env(spec))
            except Exception as exc:
                logger.warning("[bash_start] execution env fallback: %s", exc)
        return merged

    async def _kill_posix(
        self,
        pid: int,
        process: asyncio.subprocess.Process | None,
    ) -> None:
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass

        if process is not None:
            try:
                await asyncio.wait_for(process.wait(), timeout=_POSIX_TERM_GRACE_S)
                return
            except TimeoutError:
                pass

        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                if process is not None:
                    process.kill()
            except Exception:
                pass

    @staticmethod
    def _taskkill_sync(pid: int) -> None:
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(pid)],
                capture_output=True,
                timeout=_KILL_WAIT_TIMEOUT_S,
            )
        except Exception as exc:
            logger.debug("[bash_kill] taskkill failed pid=%s: %s", pid, exc)

    def _prune(self) -> None:
        if len(self.tasks) < MAX_TASKS:
            return
        finished = [task for task in self.tasks.values() if not task.running]
        finished.sort(key=lambda item: item.started_at)
        for task in finished[: max(1, len(self.tasks) - MAX_TASKS + 1)]:
            self.tasks.pop(task.task_id, None)

    def close_sync(self) -> None:
        """Best-effort teardown used when the owning agent is garbage-collected."""
        for task in list(self.tasks.values()):
            if task.running and task.pid:
                if _is_windows():
                    self._taskkill_sync(task.pid)
                else:
                    try:
                        os.killpg(os.getpgid(task.pid), signal.SIGKILL)
                    except (ProcessLookupError, PermissionError, OSError):
                        pass
            if task.collector is not None and not task.collector.done():
                task.collector.cancel()
            try:
                if task.file_obj is not None and not task.file_obj.closed:
                    task.file_obj.close()
            except Exception:
                pass
        self.tasks.clear()


async def shutdown_manager(manager: ProcessManager) -> None:
    """Kill every tracked process and await collector shutdown."""
    await asyncio.gather(
        *(manager.kill(task, wait_ms=0) for task in list(manager.tasks.values())),
        return_exceptions=True,
    )
    collectors = [
        task.collector
        for task in manager.tasks.values()
        if task.collector is not None and not task.collector.done()
    ]
    if collectors:
        try:
            await asyncio.wait_for(
                asyncio.gather(*collectors, return_exceptions=True),
                timeout=_KILL_WAIT_TIMEOUT_S,
            )
        except TimeoutError:
            for collector in collectors:
                collector.cancel()
