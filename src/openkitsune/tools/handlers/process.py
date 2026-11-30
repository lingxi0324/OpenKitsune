"""Background process handlers for the ``bash_*`` tool family.

Execution and waiting are decoupled: ``bash_start`` returns as soon as the
subprocess is spawned, and progress is observed through ``bash_status``
(optionally long-polling), ``bash_stdin``, ``bash_list`` and ``bash_kill``.

# ApprovalClass checklist (新增 / 修改工具时必读)
# 1. 在本文件 Handler 类的 TOOLS 列表加新工具名
# 2. 在同 Handler 类的 TOOL_CLASSES 字典加 ApprovalClass 显式声明
# 3. 行为依赖参数 → 在 policy_v2/classifier.py:_refine_with_params 加分支
# 4. 跑 pytest tests/unit/test_classifier_completeness.py 验证
# 详见 docs/policy_v2_research.md §4.21
"""

from __future__ import annotations

import asyncio
import logging
import re
import sys
import time
import weakref
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ...core.policy_v2 import ApprovalClass
from ..processes import MAX_WAIT_MS, ProcessManager, shutdown_manager

if TYPE_CHECKING:
    from ...agent.core import Agent

logger = logging.getLogger(__name__)

_process_managers: weakref.WeakValueDictionary = weakref.WeakValueDictionary()
_process_mgr_strong_refs: dict[int, ProcessManager] = {}

_ALIAS_KEYS = ("script", "cmd", "shell", "bash", "code")


def _finalize_manager(agent_id: int) -> None:
    manager = _process_mgr_strong_refs.pop(agent_id, None)
    if manager is None:
        return
    try:
        manager.close_sync()
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("[bash] manager cleanup failed: %s", exc)


def _get_process_manager(agent: Agent) -> ProcessManager:
    agent_id = id(agent)
    manager = _process_mgr_strong_refs.get(agent_id)
    if manager is not None:
        manager.execution_env_spec = getattr(agent, "_execution_env_spec", None)
        return manager

    from ...core.working_directory import current_working_directory

    try:
        default_cwd = str(current_working_directory(require_available=True))
    except Exception:
        default_cwd = getattr(agent, "default_cwd", None) or "."

    manager = ProcessManager(
        default_cwd=default_cwd,
        execution_env_spec=getattr(agent, "_execution_env_spec", None),
    )
    _process_mgr_strong_refs[agent_id] = manager
    try:
        weakref.finalize(agent, _finalize_manager, agent_id)
    except TypeError:
        pass
    return manager


def _fmt_ms(value: int) -> str:
    if value < 1000:
        return f"{value}ms"
    seconds = value / 1000.0
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, remainder = divmod(int(seconds), 60)
    return f"{minutes}m{remainder:02d}s"


def _clip(text: str, limit: int = 100) -> str:
    single_line = " ".join(str(text or "").splitlines())
    if len(single_line) <= limit:
        return single_line
    return single_line[: limit - 1] + "…"


# HTTP 4xx/5xx 响应特征：命令本身成功退出，但目标接口不可用。命中即按失败
# 返回，让模型与 supervisor 都能看到"接口不存在"这个事实。
_HTTP_ERROR_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"HTTP/\d(?:\.\d)?\s+([45]\d{2})\b[^\n]{0,40}", re.IGNORECASE),
    re.compile(
        r"(?m)^\s*([45]\d{2})\s+"
        r"(?:page not found|not found|bad request|unauthorized|forbidden|"
        r"method not allowed|internal server error|bad gateway|service unavailable|"
        r"gateway timeout)\s*$",
        re.IGNORECASE,
    ),
    re.compile(r'"detail"\s*:\s*"not found"', re.IGNORECASE),
    re.compile(r'"(?:code|status|statusCode)"\s*:\s*([45]\d{2})\b'),
)


def _http_error_hint(text: str) -> str:
    """返回命中的 HTTP 错误片段；未命中返回空串。"""
    if not text:
        return ""
    for pattern in _HTTP_ERROR_PATTERNS:
        match = pattern.search(text)
        if match:
            return " ".join(match.group(0).split())[:120]
    return ""


def _shell_syntax_hints(command: str) -> list[str]:
    """bash 命令常见误用预检（K4）。

    这些命令即使启动也会在百毫秒级"快速失败退出"，而失败信息又不含原因，
    模型只能 read 日志、换参数重试，形成 4~8 轮空转。能在启动前识别并给出
    诊断的错误，就不该等进程跑完再发现。
    """
    hints: list[str] = []
    if re.search(r"(?:^|[\s;|&(])[^\s\"']*2>\s*nul(?:\s|$)", command):
        hints.append(
            "'2>nul' 是 Windows CMD 的重定向语法；bash 中应写 '2>/dev/null'。"
            "当前写法会把 stderr 丢到名为 'nul' 的普通文件，错误信息被吞掉，"
            "导致快速失败后日志无诊断价值。"
        )
    if re.search(r"(?<!['\"])https?://[^\s\"']*\?[^\s\"']*&[^\s\"']*", command):
        hints.append(
            "URL 含 '&' 参数分隔符但整个 URL 未加引号：bash 会把 '&' 之后的内容"
            "当作后台作业，命令在 '&' 处被截断，导致请求畸形。请给整个 URL 加引号。"
        )
    return hints


class ProcessHandler:
    """Handles ``bash_start`` / ``bash_status`` / ``bash_kill`` / ``bash_stdin`` / ``bash_list``."""

    TOOLS = ["bash_start", "bash_status", "bash_kill", "bash_stdin", "bash_list"]

    TOOL_CLASSES = {
        "bash_start": ApprovalClass.EXEC_CAPABLE,
        "bash_status": ApprovalClass.READONLY_GLOBAL,
        "bash_kill": ApprovalClass.INTERACTIVE,
        "bash_stdin": ApprovalClass.EXEC_CAPABLE,
        "bash_list": ApprovalClass.READONLY_GLOBAL,
    }

    def __init__(self, agent: Agent):
        self.agent = agent

    async def handle(self, tool_name: str, params: dict[str, Any]) -> str:
        if not isinstance(params, dict):
            return (
                f"❌ 工具 '{tool_name}' 参数格式错误：期望 JSON 对象，"
                f"实际收到 {type(params).__name__}。"
            )
        if tool_name == "bash_start":
            return await self._start(params)
        if tool_name == "bash_status":
            return await self._status(params)
        if tool_name == "bash_kill":
            return await self._kill(params)
        if tool_name == "bash_stdin":
            return await self._stdin(params)
        if tool_name == "bash_list":
            return await self._list(params)
        return f"❌ Unknown process tool: {tool_name}"

    # ── bash_start ───────────────────────────────────────────────────

    async def _start(self, params: dict[str, Any]) -> str:
        command = params.get("command")
        used_alias: str | None = None
        if not command:
            for alias in _ALIAS_KEYS:
                value = params.get(alias)
                if isinstance(value, str) and value.strip():
                    command = value
                    used_alias = alias
                    break
        if not command or not isinstance(command, str) or not command.strip():
            return self._missing_command(params)

        policy = getattr(self.agent, "_selfcheck_fix_policy", None)
        if isinstance(policy, dict) and policy.get("enabled"):
            for pattern in policy.get("deny_shell_patterns") or []:
                try:
                    if re.search(pattern, command, flags=re.IGNORECASE):
                        logger.warning("[bash_start] selfcheck guard blocked: %s", command)
                        return (
                            "❌ 自检自动修复护栏：禁止执行可能涉及系统/Windows 层面的命令。"
                            f"\n命令: {command}"
                        )
                except re.error:
                    continue

        from ...core.working_directory import resolve_working_path
        from .filesystem import FilesystemHandler

        raw_cwd = params.get("working_directory") or params.get("cwd")
        if raw_cwd:
            guard = FilesystemHandler(self.agent)._guard_path_boundary(str(raw_cwd), op="shell cwd")
            if guard:
                return guard
            try:
                work_dir = str(resolve_working_path(str(raw_cwd), strict=True))
            except Exception as exc:
                return f"❌ 无效的 working_directory: {raw_cwd} ({exc})"
        else:
            from ...core.working_directory import current_working_directory

            try:
                work_dir = str(current_working_directory(require_available=True))
            except Exception:
                work_dir = str(getattr(self.agent, "default_cwd", None) or ".")

        if sys.platform == "win32" and any(ch in command for ch in ("\r", "\n")):
            command = FilesystemHandler._fix_windows_python_c(command)

        # K4: 常见 shell 误用预检——启动前拦截，避免"启动→快速失败→读日志→再试"循环。
        try:
            syntax_hints = _shell_syntax_hints(command)
        except Exception:  # noqa: BLE001 - best-effort pre-check, never block
            syntax_hints = []
        if syntax_hints:
            return (
                "❌ bash_start 命令疑似存在 shell 语法问题（进程未启动）：\n"
                + "\n".join(f"- {hint}" for hint in syntax_hints)
                + f"\n命令: {command}\n"
                "请修正后重试；进程尚未启动，无需 read 日志。"
            )

        env = params.get("env")
        if env is not None and not isinstance(env, dict):
            return '❌ \'env\' 必须是对象（键值对），例如 {"NODE_ENV": "development"}。'

        manager = _get_process_manager(self.agent)
        try:
            task = await manager.start(
                command,
                cwd=work_dir,
                description=str(params.get("description") or ""),
                env=env if isinstance(env, dict) else None,
                env_scope=params.get("env_scope"),
            )
        except Exception as exc:
            logger.exception("[bash_start] failed to spawn command")
            return f"❌ bash_start 启动失败: {exc}"

        note = f"\n参数别名: 已把 '{used_alias}' 当作 'command' 使用。" if used_alias else ""
        # --- 快速退出探测：极短时间退出的命令直接报告真实结果 ---
        # 查询类命令（如 okmem）可能因命令无效在百毫秒级失败退出；若只返回
        # "已启动"，agent 会误以为任务仍在运行而反复重试同一命令，形成几十次
        # 空转。此处等待 collector 收尾（进程退出即完成）最多 500ms：已退出则
        # 给出明确失败/完成信号——失败以 ❌ 前缀返回，supervisor 据此按
        # success=False 记录，并由 _check_tool_thrashing 自动接管拦截循环；
        # 仍在运行（长任务）则 500ms 后按原样返回，不阻塞。
        # 注意不能只等"首个输出事件"：命令有输出时该事件早于进程退出触发，
        # 会导致误判为仍在运行。
        try:
            if task.collector is not None:
                # 能快速退出的命令直接把结果内联返回。3s 对 Windows 上的目录统计/
                # 递归查询偏短：这类命令常跑 4-8s，被误判为“后台运行”后模型还要多
                # 花一轮去 bash_status/read_file 取结果（本地模型一轮≈10-15s）。
                # 等待上限放宽到 8s：仍在跑的长任务只是晚 8s 返回“后台启动”，
                # 代价远小于多一轮模型往返。
                await asyncio.wait_for(asyncio.shield(task.collector), timeout=8.0)
        except TimeoutError:
            pass
        except Exception:  # noqa: BLE001 - best-effort quick check, never block
            logger.debug("[bash_start] quick-exit probe failed", exc_info=True)
        if not task.running:
            if task.exit_code not in (0, None):
                # K4: 快速失败信息直接内嵌日志尾部——模型无需再 read_file 日志，
                # 且拿到的是真实诊断而不是空壳头部。
                tail_text = ""
                try:
                    output_path = Path(task.output_path)
                    if output_path.exists():
                        raw_text = output_path.read_text(encoding="utf-8", errors="replace")
                        meaningful_lines = [ln for ln in raw_text.splitlines() if ln.strip()]
                        tail_text = "\n".join(meaningful_lines[-12:])[-1000:]
                except Exception:  # noqa: BLE001 - best-effort tail read
                    tail_text = ""
                diag = (
                    f"task_id: {task.task_id}\n"
                    f"exit_code: {task.exit_code}\n"
                    f"elapsed_ms: {task.elapsed_ms()}\n"
                    f"cwd: {task.cwd}\n"
                )
                if tail_text:
                    diag += f"实际输出(尾部):\n{tail_text}\n"
                else:
                    diag += "输出为空（stderr 可能被命令的重定向吞掉，或命令本身无效）。\n"
                diag += (
                    "诊断建议：确认命令可执行且参数正确；不要在 bash 命令里混用 CMD 语法"
                    "（如 '2>nul' 应为 '2>/dev/null'）；URL 含 '&' 时需整体加引号。\n"
                    "若问题持续：停止重试 bash_start，改用已注册的专用工具"
                    "（okmem 相关用 okmem_* 工具），或 bash_status 读取已有任务。"
                )
                return f"❌ bash_start 命令快速失败退出\n{diag}"
            # 成功快退：把输出尾部直接内联返回。只报“请用 read_file 读取”会逼模型
            # 多走一轮（本地模型一轮≈10-15s），而这正是快速退出探测要省掉的开销。
            out_text = ""
            truncated = False
            try:
                output_path = Path(task.output_path)
                if output_path.exists():
                    raw_text = output_path.read_text(encoding="utf-8", errors="replace")
                    meaningful_lines = [ln for ln in raw_text.splitlines() if ln.strip()]
                    out_text = "\n".join(meaningful_lines[-40:])[-4000:]
                    truncated = len(raw_text) > len(out_text)
            except Exception:  # noqa: BLE001 - best-effort inline output
                out_text = ""
            # 命令成功退出 ≠ 业务成功：curl 默认对 4xx/5xx 返回 0，输出里只有
            # "404 page not found"。若仍按 ✅ 返回，模型会把"接口不存在"当成
            # 有效结果，反复用同一命令重试（实测连续 28 轮、上下文涨到 90k）。
            http_error = _http_error_hint(out_text)
            if http_error:
                return (
                    "❌ bash_start 命令执行完成，但目标返回 HTTP 错误"
                    "（exit_code=0，失败在 HTTP 层）\n"
                    f"task_id: {task.task_id}\n"
                    f"命中: {http_error}\n"
                    f"实际输出(尾部):\n{out_text}\n"
                    "诊断建议：接口不存在、路径写错或鉴权失败，原样重试不会改变结果。"
                    "请先确认正确的 URL/路由（读服务端路由定义，或改用专用工具），"
                    "不要用相同命令重试，也不要只追加请求头重试。"
                )
            body = (
                "✅ bash_start 命令已快速完成\n"
                f"task_id: {task.task_id}\n"
                f"exit_code: 0\n"
                f"elapsed_ms: {task.elapsed_ms()}\n"
                f"cwd: {task.cwd}\n"
            )
            if out_text:
                body += f"实际输出(尾部):\n{out_text}\n"
                if truncated:
                    body += (
                        f"（输出较长，这里只给尾部；完整内容在 output_file: {task.output_path}）\n"
                    )
                else:
                    body += "以上即完整输出，可直接据此作答，无需再读取文件。\n"
            else:
                body += "输出为空（命令没有产生 stdout；若预期有输出，检查重定向或命令本身）。\n"
            return body
        return (
            "✅ bash_start（已在后台启动，未等待）\n"
            f"task_id: {task.task_id}\n"
            f"pid: {task.pid}\n"
            f"status: {task.status}\n"
            f"cwd: {task.cwd}\n"
            f"output_file: {task.output_path}\n"
            f'下一步: bash_status(task_id="{task.task_id}") 查看输出（默认等待约 2s）；'
            f'需要时 bash_kill(task_id="{task.task_id}") 终止。\n'
            "提示: 不要用 sleep 等待，也不要重复启动同一命令。"
            f"{note}"
        )

    def _missing_command(self, params: dict[str, Any]) -> str:
        keys = list(params.keys()) if isinstance(params, dict) else []
        return (
            "❌ bash_start 缺少必要参数 'command'。\n"
            'Usage: bash_start(command="npm run dev", working_directory=None, description="dev server")\n'
            f"You passed keys: {keys}\n"
            "常见误传字段：script / cmd / shell / bash / code → 都应使用 'command'。"
        )

    # ── bash_status ──────────────────────────────────────────────────

    async def _status(self, params: dict[str, Any]) -> str:
        task_id = str(params.get("task_id") or "").strip()
        if not task_id:
            return (
                "❌ bash_status 缺少必要参数 'task_id'。请先调用 bash_start，或用 bash_list 查看。"
            )
        task = _get_process_manager(self.agent).get(task_id)
        if task is None:
            return self._not_found(task_id)

        # 默认短等 2s：模型常常不带 wait_ms，默认 0 会让它看到空输出后误判
        # “没结果”并反复重跑同一命令。短等能覆盖绝大多数已就绪的输出。
        try:
            wait_ms = max(0, min(int(params.get("wait_ms") or 2000), MAX_WAIT_MS))
        except (TypeError, ValueError):
            wait_ms = 2000
        try:
            max_bytes = int(params.get("max_bytes") or 32768)
        except (TypeError, ValueError):
            max_bytes = 32768

        offset = params.get("offset")
        if offset is not None:
            try:
                offset = max(0, int(offset))
            except (TypeError, ValueError):
                offset = None

        manager = _get_process_manager(self.agent)
        await manager.settle(task)
        text, next_offset, total, has_more = manager.read_output(
            task, offset=offset, max_bytes=max_bytes
        )

        waited = 0
        if wait_ms and not text and task.running:
            version_before = task.version
            waited_started = time.monotonic()
            await manager.wait_for_change(task, version_before, wait_ms)
            waited = int((time.monotonic() - waited_started) * 1000)
            text, next_offset, total, has_more = manager.read_output(
                task, offset=offset, max_bytes=max_bytes
            )

        lines = [
            f"bash_status: {task.status}",
            f"task_id: {task.task_id}",
            f"pid: {task.pid}",
            f"elapsed: {_fmt_ms(task.elapsed_ms())}",
            f"exit_code: {task.exit_code if task.exit_code is not None else '-'}",
            f"output_bytes: {total}",
            f"next_offset: {next_offset}",
            f"has_more: {str(has_more).lower()}",
            f"output_file: {task.output_path}",
        ]
        if task.description:
            lines.append(f"description: {task.description}")
        if waited:
            lines.append(f"long_poll: waited {waited}ms")
        if task.error:
            lines.append(f"error: {task.error}")

        if text:
            lines.append("--- new output ---")
            lines.append(text.rstrip("\n"))
        elif task.running:
            lines.append("(no new output)")
        else:
            lines.append("(process finished; no new output)")

        if has_more:
            lines.append(
                f'提示: 还有更多输出，继续调用 bash_status(task_id="{task.task_id}", '
                f"offset={next_offset})，或用 read_file 读取 output_file。"
            )
        if task.running:
            lines.append(
                f'下一步: 稍后 bash_status(task_id="{task.task_id}", wait_ms=5000) '
                "继续查看；卡死时用 bash_kill。"
            )
        return "\n".join(lines)

    # ── bash_kill ────────────────────────────────────────────────────

    async def _kill(self, params: dict[str, Any]) -> str:
        task_id = str(params.get("task_id") or "").strip()
        if not task_id:
            return "❌ bash_kill 缺少必要参数 'task_id'。请先调用 bash_start，或用 bash_list 查看。"
        manager = _get_process_manager(self.agent)
        task = manager.get(task_id)
        if task is None:
            return self._not_found(task_id)

        try:
            wait_ms = max(0, min(int(params.get("wait_ms") or 2000), MAX_WAIT_MS))
        except (TypeError, ValueError):
            wait_ms = 2000

        was_running = task.running
        await manager.kill(task, wait_ms=wait_ms)

        return (
            "✅ bash_kill（已按进程树终止）\n"
            f"task_id: {task.task_id}\n"
            f"pid: {task.pid}\n"
            f"was_running: {str(was_running).lower()}\n"
            f"status: {task.status}\n"
            f"exit_code: {task.exit_code if task.exit_code is not None else '-'}\n"
            f"elapsed: {_fmt_ms(task.elapsed_ms())}\n"
            f"output_file: {task.output_path}"
        )

    # ── bash_stdin ───────────────────────────────────────────────────

    async def _stdin(self, params: dict[str, Any]) -> str:
        task_id = str(params.get("task_id") or "").strip()
        if not task_id:
            return (
                "❌ bash_stdin 缺少必要参数 'task_id'。请先调用 bash_start，或用 bash_list 查看。"
            )
        manager = _get_process_manager(self.agent)
        task = manager.get(task_id)
        if task is None:
            return self._not_found(task_id)

        text = params.get("text")
        if not isinstance(text, str):
            return "❌ bash_stdin 缺少必要参数 'text'（字符串）。"

        ok, detail = await manager.write_stdin(
            task,
            text,
            append_newline=bool(params.get("append_newline", True)),
            close_stdin=bool(params.get("close_stdin", False)),
        )
        if not ok:
            return f"❌ bash_stdin 失败: {detail}\ntask_id: {task_id}\nstatus: {task.status}"
        return (
            "✅ bash_stdin\n"
            f"task_id: {task.task_id}\n"
            f"bytes: {len(text)}\n"
            f"append_newline: {str(bool(params.get('append_newline', True))).lower()}\n"
            f"close_stdin: {str(bool(params.get('close_stdin', False))).lower()}\n"
            f'下一步: bash_status(task_id="{task.task_id}", wait_ms=1000) 查看响应。'
        )

    # ── bash_list ────────────────────────────────────────────────────

    async def _list(self, params: dict[str, Any]) -> str:
        include_finished = bool(params.get("include_finished", True))
        try:
            limit = max(1, min(int(params.get("max_tasks") or 50), 200))
        except (TypeError, ValueError):
            limit = 50

        tasks = _get_process_manager(self.agent).list()
        if not include_finished:
            tasks = [task for task in tasks if task.running]
        tasks = tasks[:limit]

        if not tasks:
            return "No background tasks."

        header = (
            f"{'task_id':<16} {'status':<8} {'pid':>7} {'exit':>5} "
            f"{'elapsed':>8} {'bytes':>9}  command"
        )
        rows = [header, "-" * len(header)]
        for task in tasks:
            rows.append(
                f"{task.task_id:<16} {task.status:<8} "
                f"{(task.pid if task.pid is not None else '-'):>7} "
                f"{(task.exit_code if task.exit_code is not None else '-'):>5} "
                f"{_fmt_ms(task.elapsed_ms()):>8} {task.output_size:>9}  "
                f"{_clip(task.description or task.command)}"
            )
        lines = ["bash_list", *rows]
        running = sum(1 for task in tasks if task.running)
        lines.append(f"summary: {len(tasks)} task(s), {running} running")
        lines.append(
            '下一步: bash_status(task_id="...") 查看输出；bash_kill(task_id="...") 清理进程树。'
        )
        return "\n".join(lines)

    # ── helpers ──────────────────────────────────────────────────────

    def _not_found(self, task_id: str) -> str:
        manager = _get_process_manager(self.agent)
        known = [task.task_id for task in manager.list()[:10]]
        suffix = f"\n已知 task_id: {', '.join(known)}" if known else "\n当前没有后台任务。"
        return f"❌ 未找到后台任务: {task_id!r}{suffix}"


def create_handler(agent: Agent):
    """Create the process handler bound to ``agent``."""
    handler = ProcessHandler(agent)
    return handler.handle


async def shutdown_agent_processes(agent: Agent) -> None:
    """Terminate every background process owned by ``agent``."""
    manager = _process_mgr_strong_refs.pop(id(agent), None)
    if manager is None:
        return
    try:
        await shutdown_manager(manager)
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("[bash] shutdown cleanup failed: %s", exc)


__all__ = ["ProcessHandler", "create_handler", "shutdown_agent_processes"]
