"""Background process tool definitions (bash_* family).

Execution and observation are deliberately split:

* ``bash_start`` only spawns a process and returns a task id — it never
  waits, so the agent can keep working while the command runs.
* ``bash_status`` reports progress with an optional long-poll window.
* ``bash_kill`` tears down the whole process tree.
* ``bash_stdin`` feeds interactive prompts without blocking the agent.
* ``bash_list`` gives a global view of running/finished tasks.
"""

PROCESS_TOOLS = [
    {
        "name": "bash_start",
        "category": "Process",
        "description": (
            "Start a shell command in the background and return immediately with a "
            "task_id and pid. This tool NEVER waits for the command to finish.\n\n"
            "Workflow:\n"
            "1. bash_start(command=...)\n"
            "2. Continue with other work, or call bash_status(task_id=..., wait_ms=...)\n"
            "3. Use bash_kill(task_id=...) to stop a hung process tree.\n"
            "4. Use bash_stdin(task_id=..., text=...) for interactive prompts.\n\n"
            "Rules:\n"
            "- Do NOT wrap commands in `sleep` to wait — use bash_status wait_ms.\n"
            "- Output streams to data/processes/<task_id>.log; bash_status returns only "
            "new bytes since the last poll.\n"
            "- Prefer dedicated tools (read_file, grep, write_file, web_fetch, "
            "run_powershell, execute_code) over shell equivalents.\n"
            "- Windows: PowerShell cmdlets are auto-encoded; plain commands run through "
            "cmd.exe with UTF-8 (chcp 65001).\n"
            "- To read huge output or the whole log, use read_file on the reported "
            "output_file.\n\n"
            "Multiple commands:\n"
            "- Independent commands → separate bash_start calls (they run concurrently).\n"
            "- Dependent commands → chain with && or start the next one after "
            "bash_status reports exit code 0."
        ),
        "detail": """在后台启动命令，立即返回 task_id / pid，不阻塞等待。

**核心模式**:
1. `bash_start(command="npm run dev")` → 立刻拿到 task_id
2. Agent 继续做别的事
3. 需要进度时 `bash_status(task_id=..., wait_ms=5000)`（长轮询）
4. 卡死时 `bash_kill(task_id=...)`（杀整个进程树）

**注意**:
- 不要用 `sleep` 等待，改用 `bash_status` 的 `wait_ms`。
- 输出实时写入 `data/processes/<task_id>.log`，可用 `read_file` 直接读。
- Windows 下 PowerShell cmdlet 自动 EncodedCommand，普通命令自动 chcp 65001。""",
        "input_schema": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "要执行的 Shell 命令（Windows 用 PowerShell/cmd 语法）",
                },
                "working_directory": {
                    "type": "string",
                    "description": "工作目录（可选，默认当前工作目录）",
                },
                "description": {
                    "type": "string",
                    "description": "命令的 5-15 字简要描述，便于 bash_list 识别",
                },
                "env": {
                    "type": "object",
                    "description": "额外环境变量覆盖（可选，键值均为字符串）",
                },
                "env_scope": {
                    "type": "string",
                    "description": (
                        "Python 环境作用域：agent（当前 Agent 环境，默认）、"
                        "scratch（一次性临时环境）、shared（历史共享 agent-venv）。"
                    ),
                    "enum": ["agent", "scratch", "shared"],
                },
            },
            "required": ["command"],
        },
    },
    {
        "name": "bash_status",
        "category": "Process",
        "description": (
            "Check a background task and return incremental output plus exit code.\n\n"
            "Long-poll: set wait_ms (0-60000). The call returns as soon as new output "
            "arrives or the task exits; if neither happens it returns status=running "
            "after the timeout. wait_ms=0 returns immediately.\n\n"
            "Output is incremental by default: each call returns bytes after the "
            "previous cursor and reports next_offset. Pass an explicit offset to "
            "re-read from a specific byte position. Large output is capped by "
            "max_bytes; check has_more and call again with next_offset, or read the "
            "output_file with read_file.\n\n"
            "Typical use: poll every 1-5 seconds while doing other work; use a larger "
            "wait_ms (e.g. 15000) when you have nothing else to do."
        ),
        "detail": """查看后台任务状态与增量输出。

- `wait_ms`：长轮询等待毫秒数（0-60000）。有新输出或任务结束立即返回；
  超时则返回 `status=running`，不会无限阻塞。
- 默认增量读取：返回上次 cursor 之后的新字节，并给出 `next_offset`。
- 输出过多时按 `max_bytes` 截断，`has_more=true` 时用 `next_offset` 继续读，
  或直接 `read_file` 读取 `output_file`。""",
        "input_schema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "bash_start 返回的 task_id"},
                "wait_ms": {
                    "type": "integer",
                    "description": "长轮询等待毫秒数，0=立即返回（默认 2000，最大 60000）",
                    "default": 2000,
                },
                "offset": {
                    "type": "integer",
                    "description": ("可选：从指定字节偏移读取。省略时使用该任务的增量 cursor。"),
                },
                "max_bytes": {
                    "type": "integer",
                    "description": "本次最多返回的字节数（默认 32768，最大 262144）",
                    "default": 32768,
                },
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "bash_kill",
        "category": "Process",
        "description": (
            "Terminate a background task and its entire process tree.\n\n"
            "Use this when a command is hung, no longer needed, or holding a port "
            "or file lock. Windows uses `taskkill /T /F`; POSIX sends SIGTERM to the "
            "process group and escalates to SIGKILL. Killing only the parent would "
            "leave orphan children, so the whole tree is always targeted.\n\n"
            "Returns the final status and exit code. Killing an already-finished "
            "task is a no-op."
        ),
        "detail": """终止后台任务及其整个进程树。

- 仅杀主进程会留下孤儿进程（端口占用/资源泄漏），因此始终按进程树终止。
- Windows: `taskkill /T /F`；POSIX: 进程组 SIGTERM → 1 秒后 SIGKILL。
- 已结束的任务调用本工具是幂等的。""",
        "input_schema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "要终止的 task_id"},
                "wait_ms": {
                    "type": "integer",
                    "description": "终止后等待退出的毫秒数（默认 2000，最大 60000）",
                    "default": 2000,
                },
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "bash_stdin",
        "category": "Process",
        "description": (
            "Write text to a running task's standard input.\n\n"
            "Use for interactive scripts, REPLs, confirmation prompts, or CLIs that "
            "wait for input. Add a trailing newline with append_newline=true (default). "
            "Set close_stdin=true to send EOF after writing."
        ),
        "detail": """向运行中的进程写入标准输入。

- 用于交互式脚本、REPL、需要确认的 CLI，避免进程因等待输入而“假死”。
- `append_newline=true`（默认）自动补换行。
- `close_stdin=true` 写入后关闭 stdin（发送 EOF）。""",
        "input_schema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "目标 task_id"},
                "text": {"type": "string", "description": "要写入的文本"},
                "append_newline": {
                    "type": "boolean",
                    "description": "是否追加换行符（默认 true）",
                    "default": True,
                },
                "close_stdin": {
                    "type": "boolean",
                    "description": "写入后是否关闭 stdin 发送 EOF（默认 false）",
                    "default": False,
                },
            },
            "required": ["task_id", "text"],
        },
    },
    {
        "name": "bash_list",
        "category": "Process",
        "description": (
            "List background tasks (running and finished) with task_id, status, pid, "
            "exit code, elapsed time, output size, and command.\n\n"
            "Use this to regain a global view of background jobs so nothing is "
            "forgotten and stale processes can be cleaned up. Set "
            "include_finished=false to show only running tasks."
        ),
        "detail": """列出当前所有后台任务，便于全局管理与清理。

- 默认同时显示运行中和已结束的任务。
- `include_finished=false` 只看运行中的任务。""",
        "input_schema": {
            "type": "object",
            "properties": {
                "include_finished": {
                    "type": "boolean",
                    "description": "是否包含已结束任务（默认 true）",
                    "default": True,
                },
                "max_tasks": {
                    "type": "integer",
                    "description": "最多显示多少条（默认 50）",
                    "default": 50,
                },
            },
        },
    },
]
