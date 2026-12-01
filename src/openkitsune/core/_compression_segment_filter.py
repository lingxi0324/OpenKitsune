"""压缩段路由：编码白名单（coding-only whitelist）。

实现 2026-11-02 《压缩筛选》方案：
- **默认不压缩**；只有命中编码信号的 task segment 才允许骨架压缩；
- **优先级 1（强纳入）**：出现写文件/改文件/打补丁/跑命令/测试/构建类工具调用，
  整段标记为编码段，不再看其他信号；
- **优先级 2（强排除）**：明确的解释/讨论/对比/总结/写文档意图，或交付物是 prose，
  整段保留原文；
- **优先级 3（形态判定）**：有可交付代码（diff / 文件:行号 / 堆栈）+ 修改意图 → 编码段；
- **优先级 4（兜底）**：其余一律不压缩（保守）。
- 相邻同类轮次合并为一段，多次 edit 同一文件的迭代属于同一个编码段。

规则表默认内置，也可由 ``data/compression_filter.yaml`` 覆盖（见
``load_rules``）。模块只依赖标准库 + PyYAML（缺失时退回内置默认）。
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_COMPRESS_TOOLS: tuple[str, ...] = (
    # 文件写入/修改
    "write_file",
    "edit_file",
    "patch",
    "apply_patch",
    "str_replace",
    "str_replace_editor",
    "create_file",
    "delete_file",
    "move_file",
    "edit_notebook",
    # 命令/代码执行
    "terminal",
    "bash",
    "bash_start",
    "bash_exec",
    "run_powershell",
    "run_command",
    "execute_code",
    "process_manage",
    "run_tests",
    "pytest",
    # git / 构建
    "git_diff",
    "git_apply",
    "git_commit",
    "cargo",
    "npm",
    "pnpm",
    "yarn",
    "make",
    "lint",
    "ruff",
    "mypy",
)

DEFAULT_MODIFY_INTENTS: tuple[str, ...] = (
    "实现",
    "修改",
    "修复",
    "重构",
    "加个",
    "加一个",
    "添加",
    "补上",
    "去掉",
    "删除",
    "调通",
    "报错",
    "调试",
    "优化",
    "写测试",
    "跑测试",
    "部署",
    "接入",
    "改成",
    "换成",
    "更新",
    "改一下",
    "跑一下",
    "重跑",
    "回滚",
    "落地",
    "写代码",
    "implement",
    "fix",
    "refactor",
    "add ",
    "remove ",
    "debug",
    "optimi",
    "write test",
    "run test",
    "deploy",
    "integrate",
    "update ",
    "change ",
    "patch ",
    "build ",
    "write code",
)

DEFAULT_EXCLUDE_INTENTS: tuple[str, ...] = (
    "解释",
    "为什么",
    "怎么看",
    "讨论",
    "对比",
    "比较",
    "总结",
    "写文章",
    "写文档",
    "文案",
    "方案",
    "分析",
    "评估",
    "推演",
    "设计思路",
    "聊聊",
    "说说",
    "讲讲",
    "原理",
    "概念",
    "explain",
    "why ",
    "discuss",
    "compare",
    "summar",
    "write an article",
    "write a doc",
    "proposal",
    "analysis",
    "brainstorm",
    "review",
    "trade-off",
)

# 看起来像代码工具、但并不是交付物（语音/网页/元工具）
_NON_CODE_PREFIXES = (
    "browser_",
    "web_",
    "llama_",
    "divination_",
    "memory",
    "skill_",
    "skills_",
    "todo",
    "session_",
    "cron",
    "clarify",
    "delegate",
    "vision_",
    "text_to_speech",
    "desktop_",
    "manage_",
    "opencli_doctor",
    "tool_search",
    "structured_output",
)

_CODE_TOKENS = frozenset(
    {
        "write",
        "edit",
        "patch",
        "replace",
        "run",
        "exec",
        "execute",
        "shell",
        "bash",
        "terminal",
        "powershell",
        "test",
        "tests",
        "lint",
        "build",
        "compile",
        "pytest",
    }
)

_DIFF_RE = re.compile(r"(?m)^(?:diff --git|@@ |\+\+\+ |--- )")
_FILE_LINE_RE = re.compile(
    r"[\w./\\-]+\.(?:py|ts|tsx|js|jsx|rs|go|java|c|cc|cpp|h|hpp|cs|rb|php|sh|ps1|ya?ml|json|toml):\d+"
)
_TRACEBACK_RE = re.compile(r'Traceback \(most recent call last\)|^\s+File ".+", line \d+', re.M)
_FENCE_RE = re.compile(r"```[\w+-]*\n")

_DEFAULT_RULES_PATH = Path(__file__).resolve().parents[3] / "data" / "compression_filter.yaml"


@dataclass
class Segment:
    """连续同类的任务段。"""

    is_coding: bool
    messages: list[dict[str, Any]] = field(default_factory=list)
    turns: int = 0


@dataclass
class SegmentFilterRules:
    """编码白名单规则表。"""

    enabled: bool = True
    compress_tools: tuple[str, ...] = DEFAULT_COMPRESS_TOOLS
    modify_intents: tuple[str, ...] = DEFAULT_MODIFY_INTENTS
    exclude_intents: tuple[str, ...] = DEFAULT_EXCLUDE_INTENTS
    default_policy: str = "no_compress"
    force_above_ratio: float = 0.90

    @classmethod
    def from_dict(cls, cfg: dict[str, Any] | None) -> SegmentFilterRules:
        cfg = cfg if isinstance(cfg, dict) else {}

        def _tuple(key: str, default: tuple[str, ...]) -> tuple[str, ...]:
            value = cfg.get(key)
            if isinstance(value, (list, tuple)) and value:
                return tuple(str(item) for item in value if str(item).strip())
            return default

        try:
            ratio = float(cfg.get("force_above_ratio", 0.90))
        except (TypeError, ValueError):
            ratio = 0.90
        return cls(
            enabled=bool(cfg.get("enabled", True)),
            compress_tools=_tuple("compress_tools", DEFAULT_COMPRESS_TOOLS),
            modify_intents=_tuple("modify_intents", DEFAULT_MODIFY_INTENTS),
            exclude_intents=_tuple("exclude_intents", DEFAULT_EXCLUDE_INTENTS),
            default_policy=str(cfg.get("default_policy", "no_compress")),
            force_above_ratio=max(0.5, min(ratio, 1.0)),
        )

    # -- 工具信号 ----------------------------------------------------------

    def is_code_tool(self, name: str) -> bool:
        normalized = str(name or "").strip().lower().replace("-", "_")
        if not normalized or normalized.startswith(_NON_CODE_PREFIXES):
            return False
        tokens = {token for token in normalized.split("_") if token}
        if normalized in self.compress_tools or normalized in DEFAULT_COMPRESS_TOOLS:
            return True
        # write_file / edit_file / move_file ...（不含 create_file：计划文件不算编码）
        if normalized.endswith("_file") and tokens & {
            "write",
            "edit",
            "delete",
            "move",
            "patch",
            "replace",
        }:
            return True
        if tokens & _CODE_TOKENS:
            return True
        return any(pattern and pattern in normalized for pattern in self.compress_tools)

    # -- 意图 / 形态信号 ---------------------------------------------------

    def classify_text_intent(self, text: str) -> bool | None:
        """True=编码意图，False=明确非编码，None=未知（未知按保守策略不压缩）。"""
        lowered = str(text or "").lower()
        if not lowered:
            return None
        exclude = any(word and word in lowered for word in self.exclude_intents)
        if exclude:
            return False
        return True if any(word and word in lowered for word in self.modify_intents) else None

    @staticmethod
    def has_deliverable_code(text: str) -> bool:
        if not text:
            return False
        return bool(
            _DIFF_RE.search(text)
            or _FILE_LINE_RE.search(text)
            or _TRACEBACK_RE.search(text)
            or _FENCE_RE.search(text)
        )

    def classify_turn(self, user_text: str, messages: Iterable[dict[str, Any]]) -> bool:
        """判定一个 user 轮次（user 行 + 其后的 assistant/tool 行）是否为编码轮。"""
        messages = list(messages)
        if any(
            self.is_code_tool(_tool_call_name(call))
            for msg in messages
            for call in _tool_calls(msg)
        ):
            return True
        intent = self.classify_text_intent(user_text)
        if intent is False:
            return False
        if intent is True:
            assistant_text = "\n".join(
                _assistant_text(msg)
                for msg in messages
                if _role(msg) in ("assistant", "model", "ai")
            )
            if self.has_deliverable_code(assistant_text):
                return True
        return False

    # -- 分段 --------------------------------------------------------------

    def partition(
        self,
        messages: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
        """把消息窗口切成 ``(编码消息, 保留消息, 统计)``。

        轮次从一条 user 行开始，到下一条 user 行前结束；相邻同类轮次合并为一段。
        开头没有 user 行的前置消息按自身工具调用判定（非编码则保留）。
        """
        if not messages:
            return (
                [],
                [],
                {"segments": 0, "coding_segments": 0, "coding_turns": 0, "preserved_turns": 0},
            )

        groups: list[list[dict[str, Any]]] = []
        current: list[dict[str, Any]] = []
        for msg in messages:
            if _role(msg) in ("user", "human") and current:
                groups.append(current)
                current = []
            current.append(msg)
        if current:
            groups.append(current)

        segments: list[Segment] = []
        for group in groups:
            user_text = next((_msg_text(m) for m in group if _role(m) in ("user", "human")), "")
            is_coding = self.classify_turn(user_text, group)
            if segments and segments[-1].is_coding == is_coding:
                segments[-1].messages.extend(group)
                segments[-1].turns += 1
            else:
                segments.append(Segment(is_coding=is_coding, messages=list(group), turns=1))

        coding = [msg for seg in segments if seg.is_coding for msg in seg.messages]
        preserved = [msg for seg in segments if not seg.is_coding for msg in seg.messages]
        stats = {
            "segments": len(segments),
            "coding_segments": sum(1 for seg in segments if seg.is_coding),
            "coding_turns": sum(seg.turns for seg in segments if seg.is_coding),
            "preserved_turns": sum(seg.turns for seg in segments if not seg.is_coding),
            "coding_messages": len(coding),
            "preserved_messages": len(preserved),
        }
        return coding, preserved, stats

    def should_force(self, tokens: int | None, context_window: int | None) -> bool:
        """安全阀：临近上下文硬上限时，允许无视白名单执行压缩。"""
        if not tokens or not context_window or context_window <= 0:
            return False
        return (tokens / context_window) >= self.force_above_ratio


def load_rules(path: Path | str | None = None) -> SegmentFilterRules:
    """加载规则表（默认 ``data/compression_filter.yaml``，缺失/损坏时用内置默认）。

    以 (路径, mtime) 做缓存：规则文件改动后自动重载，未改动时零 I/O 开销。
    """
    rules_path = Path(path) if path else _DEFAULT_RULES_PATH
    try:
        mtime = rules_path.stat().st_mtime if rules_path.exists() else 0.0
    except OSError:
        mtime = 0.0
    return _load_rules_cached(str(rules_path), mtime)


@lru_cache(maxsize=8)
def _load_rules_cached(path_str: str, mtime: float) -> SegmentFilterRules:
    rules_path = Path(path_str)
    try:
        import yaml  # 局部导入：没有 PyYAML 时仍可用内置默认

        if mtime and rules_path.exists():
            data = yaml.safe_load(rules_path.read_text(encoding="utf-8")) or {}
            if isinstance(data, dict):
                return SegmentFilterRules.from_dict(data)
    except Exception as exc:  # pragma: no cover - 规则文件损坏不影响主流程
        logger.debug("[SegmentFilter] rules load failed (%s): %s", rules_path, exc)
    return SegmentFilterRules()


# ---------------------------------------------------------------------------
# 消息辅助函数
# ---------------------------------------------------------------------------


def _role(msg: Any) -> str:
    return str(msg.get("role", "")) if isinstance(msg, dict) else ""


def _msg_text(msg: Any) -> str:
    if not isinstance(msg, dict):
        return ""
    content = msg.get("content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(item.get("text", ""))
            for item in content
            if isinstance(item, dict) and item.get("type") in ("text", "input_text", "output_text")
        )
    return ""


def _assistant_text(msg: Any) -> str:
    if _role(msg) not in ("assistant", "model", "ai"):
        return ""
    return _msg_text(msg)


def _tool_calls(msg: Any) -> list[Any]:
    if not isinstance(msg, dict):
        return []
    calls = msg.get("tool_calls")
    if isinstance(calls, list):
        return calls
    content = msg.get("content")
    if isinstance(content, list):
        return [
            item
            for item in content
            if isinstance(item, dict) and item.get("type") in ("tool_use", "tool_call")
        ]
    return []


def _tool_call_name(call: Any) -> str:
    if not isinstance(call, dict):
        return ""
    function = call.get("function")
    if isinstance(function, dict) and function.get("name"):
        return str(function["name"])
    return str(call.get("name", ""))
