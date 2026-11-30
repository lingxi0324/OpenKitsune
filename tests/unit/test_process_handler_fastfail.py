"""Tests for bash_start quick-exit detection and supervisor takeover.

Regression context:
    An agent once issued dozens of failing ``bash_start`` queries in a loop
    (e.g. ``python -m okmem.query ...`` before the command existed) because
    bash_start always reported "✅ started" even when the command exited
    with a non-zero code within ~100 ms. The failure was invisible to both
    the agent and the supervisor, so the loop never tripped any guard.

The fix:
    1. ``bash_start`` waits a tiny window for a quick exit and reports the
       real result (``❌`` prefix on failure) instead of a success shell.
    2. The supervisor's existing ``_check_tool_thrashing`` (8-window / 3
       failure threshold) then sees ``success=False`` records and escalates
       to STRATEGY_SWITCH, breaking the retry loop.
"""

from __future__ import annotations

import sys

from openkitsune.core._supervisor_runtime import (
    InterventionLevel,
    RuntimeSupervisor,
)
from openkitsune.tools.handlers.process import ProcessHandler, _get_process_manager


def _quick_cmd(exit_code: int) -> str:
    """A command that exits within tens of ms with the given code."""
    if sys.platform == "win32":
        return f"cmd /c exit {exit_code}"
    return f"sh -c 'exit {exit_code}'"


def _echo_cmd(text: str) -> str:
    """A command that exits quickly after printing ``text``."""
    if sys.platform == "win32":
        return f"cmd /c echo {text}"
    return f"sh -c 'echo {text}'"


class _FakeAgent:
    """Minimal agent stub satisfying ProcessHandler / _get_process_manager."""

    def __init__(self, cwd: str) -> None:
        self.default_cwd = cwd
        self._execution_env_spec = None
        self._selfcheck_fix_policy = None


def _handler(cwd: str) -> ProcessHandler:
    return ProcessHandler(_FakeAgent(cwd))


async def test_fast_failed_command_returns_error_prefix(tmp_path):
    handler = _handler(str(tmp_path))
    out = await handler.handle(
        "bash_start",
        {"command": _quick_cmd(1), "description": "fast fail"},
    )
    assert out.startswith("❌"), out
    assert "快速失败退出" in out
    assert "exit_code" in out
    # K4: 失败信息内嵌日志尾部（有内容时）或空输出提示，模型无需再 read_file
    assert ("实际输出(尾部)" in out) or ("输出为空" in out), out


async def test_fast_success_command_returns_quick_done(tmp_path):
    handler = _handler(str(tmp_path))
    out = await handler.handle(
        "bash_start",
        {"command": _quick_cmd(0), "description": "fast ok"},
    )
    assert out.startswith("✅"), out
    assert "已快速完成" in out
    assert "exit_code: 0" in out


async def test_fast_success_inlines_output(tmp_path):
    """快速成功时直接内联输出，避免模型再花一轮 read_file。"""
    handler = _handler(str(tmp_path))
    out = await handler.handle(
        "bash_start",
        {"command": _echo_cmd("inline-ok"), "description": "fast echo"},
    )
    assert "实际输出(尾部)" in out, out
    assert "inline-ok" in out, out
    assert "请用 read_file" not in out, out


async def test_http_404_with_zero_exit_is_reported_as_failure(tmp_path):
    """curl 默认对 404 仍退出 0：若按 ✅ 返回，模型会把"接口不存在"当成功，
    然后原样重试（实测连续 28 轮）。"""
    handler = _handler(str(tmp_path))
    out = await handler.handle(
        "bash_start",
        {"command": _echo_cmd("404 page not found"), "description": "http 404"},
    )
    assert out.startswith("❌"), out
    assert "HTTP" in out, out
    assert "404 page not found" in out, out


async def test_plain_output_with_number_is_not_mistaken_for_http_error(tmp_path):
    handler = _handler(str(tmp_path))
    out = await handler.handle(
        "bash_start",
        {"command": _echo_cmd("500 items processed"), "description": "plain text"},
    )
    assert out.startswith("✅"), out


async def test_long_running_command_still_background(tmp_path):
    agent = _FakeAgent(str(tmp_path))
    handler = ProcessHandler(agent)
    out = await handler.handle(
        "bash_start",
        {
            "command": (
                f'"{sys.executable}" -c "import time; time.sleep(20)"'
                if sys.platform == "win32"
                else f'"{sys.executable}" -c "import time; time.sleep(20)"'
            ),
            "description": "long running",
        },
    )
    assert out.startswith("✅"), out
    assert "已在后台启动，未等待" in out
    try:
        manager = _get_process_manager(agent)
        for task in list(manager.tasks.values()):
            await manager.kill(task, wait_ms=0)
    except Exception:
        pass


# ───────────────────────── supervisor takeover ─────────────────────────


def test_supervisor_thrashing_takes_over_after_three_failures():
    sup = RuntimeSupervisor(enabled=True)
    for i in range(3):
        sup.record_tool_call(
            "bash_start",
            {"command": f"python -m okmem.query --type t{i}"},
            success=False,
            iteration=i,
            result_text="❌ bash_start 命令快速失败退出\n...",
        )
    out = sup._check_tool_thrashing(iteration=3)
    assert out is not None
    assert out.level == InterventionLevel.STRATEGY_SWITCH
    assert "bash_start" in out.message


def test_supervisor_no_intervention_below_threshold():
    sup = RuntimeSupervisor(enabled=True)
    for i in range(2):
        sup.record_tool_call(
            "bash_start",
            {"command": f"cmd-{i}"},
            success=False,
            iteration=i,
            result_text="❌ bash_start 命令快速失败退出\n...",
        )
    assert sup._check_tool_thrashing(iteration=2) is None


def test_supervisor_success_does_not_count_as_failure():
    sup = RuntimeSupervisor(enabled=True)
    for i in range(3):
        sup.record_tool_call(
            "bash_start",
            {"command": f"cmd-{i}"},
            success=True,
            iteration=i,
        )
    assert sup._check_tool_thrashing(iteration=3) is None
