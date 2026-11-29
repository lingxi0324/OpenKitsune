"""轮次骨架压缩（Turn Skeleton Compression）。

与 Hermes 侧 2026-11-02 落地的骨架方案保持一致：
- **每轮用户输入原文保留** —— 用户说过的话不能糊掉；
- **每轮 assistant 开篇计划保留** —— 该轮第一条有实质内容的 assistant 文本；
- **每轮 assistant 最终结论保留** —— 该轮最后一条有实质内容的 assistant 文本；
- **中间工具流全部丢弃** —— tool_use / tool_result 不进入骨架；
- **最近 N 轮窗口保留完整原文** —— 上下文滑动，尾部细节不丢；
- **早期轮次压成一行骨架** —— `[轮次 k] 用户: ... | 开篇计划: ... | 最终结论: ...`；
- **滚动累积** —— 上一次压缩产生的骨架会被解析后并入新骨架，轮次编号连续，不丢早期轮次。

零 LLM：全部从消息结构确定性提取，成本可预测、不依赖摘要模型质量。
作为 `_context_runtime.compress_if_needed` 的主路径（
`context_turn_skeleton_primary_enabled`）运行；轮次不足时返回未压缩，由
上层 LLM 摘要兜底。
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

# 注入骨架块的标记（识别"这是压缩骨架而非用户新输入"）
SKELETON_MARKER = "[轮次骨架压缩]"

# 默认保留最近完整原文的轮次数
_DEFAULT_KEEP_LAST_TURNS = 3

# 单轮 user 原文截断上限（极长 user 消息也要截，但保留前缀）
_MAX_USER_QUOTE_CHARS = 600
# 单轮开篇计划截断
_MAX_PLAN_CHARS = 300
# 单轮最终结论截断
_MAX_CONCLUSION_CHARS = 300
# 少于该字符数的 assistant 文本视为占位，跳过
_MIN_TEXT_CHARS = 5

_FOOTER = "（最近轮次保留完整原文，见后续消息）"
_TURN_LINE_RE = re.compile(r"^\[轮次\s*(\d+)\]")
_ASSISTANT_ROLES = ("assistant", "model", "ai")


def _msg_text(msg: dict) -> str:
    """提取消息可读文本。"""
    content = msg.get("content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if not isinstance(item, dict):
                continue
            t = item.get("type")
            if t == "text":
                parts.append(str(item.get("text", "")))
            elif t == "tool_use":
                args = item.get("input", item.get("arguments", {})) or {}
                args_str = json.dumps(args, ensure_ascii=False, default=str)[:160]
                parts.append(f"[工具:{item.get('name', '?')}] {args_str}")
            elif t == "tool_result":
                raw = item.get("content", "")
                if isinstance(raw, list):
                    raw = " ".join(str(x.get("text", "")) for x in raw if isinstance(x, dict))
                parts.append(f"[工具结果] {str(raw)[:120]}")
        return "\n".join(parts)
    return ""


@dataclass
class Turn:
    """一轮对话：从一条 user 消息开始，到下一条 user 消息前结束。"""

    index: int
    user_msg: dict
    messages: list[dict] = field(default_factory=list)

    @property
    def user_text(self) -> str:
        return _msg_text(self.user_msg).strip()


def split_into_turns(messages: list[dict]) -> list[Turn]:
    """按 user 消息切分轮次。assistant/tool 消息归入前一个 user 轮次。

    开头的非 user 消息（如 system、assistant 开场白）归入 turn 0 的前置。
    骨架块自身（_model_source=turn_skeleton）直接跳过，防止二次骨架化。
    """
    turns: list[Turn] = []
    current: Turn | None = None
    for msg in messages:
        # P0 修复：已骨架化的系统块不再参与切分，防止二次压缩
        if msg.get("_model_source") == "turn_skeleton":
            continue
        role = msg.get("role", "")
        if role in ("user", "human"):
            # 跳过系统注入的占位消息（以 [ 开头的控制消息）
            text = _msg_text(msg).strip()
            if text.startswith("[") and (
                "context_epoch" in text or "系统" in text[:6] or "工具结果" in text[:6]
            ):
                if current is not None:
                    current.messages.append(msg)
                continue
            current = Turn(index=len(turns), user_msg=msg, messages=[msg])
            turns.append(current)
        else:
            if current is None:
                # 开头前置消息，跳过（system 由别处保护）
                continue
            current.messages.append(msg)
    return turns


def _assistant_text(msg: dict) -> str:
    """提取 assistant 消息的文本块（跳过 tool_use/tool_result）。"""
    if msg.get("role") not in _ASSISTANT_ROLES:
        return ""
    content = msg.get("content", "")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                text = str(item.get("text", "")).strip()
                if text:
                    parts.append(text)
        return "\n".join(parts).strip()
    return ""


def _normalize(text: str, limit: int) -> str:
    """骨架行只用单行：折叠换行并按上限截断。"""
    return " ".join(text.split())[:limit]


def _extract_plan(turn: Turn) -> str:
    """开篇计划：该轮第一条有实质内容的 assistant 文本。"""
    for msg in turn.messages:
        text = _assistant_text(msg)
        if len(text) >= _MIN_TEXT_CHARS:
            return _normalize(text, _MAX_PLAN_CHARS)
    return ""


def _extract_conclusion(turn: Turn) -> str:
    """最终结论：该轮最后一条有实质内容的 assistant 文本。"""
    for msg in reversed(turn.messages):
        text = _assistant_text(msg)
        if len(text) >= _MIN_TEXT_CHARS:
            return _normalize(text, _MAX_CONCLUSION_CHARS)
    return ""


@dataclass
class TurnSkeleton:
    """早期轮次压缩成的一行骨架。"""

    index: int
    user_quote: str
    plan: str
    conclusion: str


def build_skeleton(turn: Turn, index: int | None = None) -> TurnSkeleton:
    """把一轮压成骨架（用户输入 + 开篇计划 + 最终结论）。"""
    return TurnSkeleton(
        index=turn.index if index is None else index,
        user_quote=_normalize(turn.user_text, _MAX_USER_QUOTE_CHARS),
        plan=_extract_plan(turn),
        conclusion=_extract_conclusion(turn),
    )


def _extract_prior_skeleton(messages: list[dict]) -> tuple[list[str], int]:
    """解析已存在的骨架行，返回 ``(原样保留的轮次行, 已用到的最大轮次编号)``。

    多次压缩时把旧骨架并回新骨架，避免早期轮次随旧骨架块被丢弃。
    """
    lines: list[str] = []
    max_index = 0
    for msg in messages:
        if not is_skeleton_block(msg):
            continue
        raw = msg.get("content", "")
        if not isinstance(raw, str):
            continue
        for line in raw.splitlines():
            text = line.strip()
            if not text or text.startswith(SKELETON_MARKER) or text == _FOOTER:
                continue
            lines.append(text)
            match = _TURN_LINE_RE.match(text)
            if match:
                max_index = max(max_index, int(match.group(1)))
    return lines, max_index


def render_skeleton_block(
    skeletons: list[TurnSkeleton],
    prior_lines: list[str] | None = None,
) -> dict:
    """把多轮骨架渲染成一条注入消息（旧骨架行在前，轮次编号连续）。"""
    lines = [f"{SKELETON_MARKER} 每轮保留：用户输入 / 开篇计划 / 最终结论（确定性骨架）："]
    lines.extend(prior_lines or [])
    for sk in skeletons:
        line = f"[轮次 {sk.index}] 用户: {sk.user_quote}"
        if sk.plan:
            line += f" | 开篇计划: {sk.plan}"
        # 只有一条 assistant 文本时它同时是计划与结论，不重复输出
        if sk.conclusion and sk.conclusion != sk.plan:
            line += f" | 最终结论: {sk.conclusion}"
        lines.append(line)
    lines.append(_FOOTER)
    return {
        "role": "system",
        "content": "\n".join(lines),
        "_model_source": "turn_skeleton",
    }


def compress_with_turn_skeleton(
    messages: list[dict],
    *,
    keep_last_n: int = _DEFAULT_KEEP_LAST_TURNS,
    min_turns_to_compress: int = 5,
    estimate_tokens: Callable[[list[dict]], int] | None = None,
    filter_rules: object | None = None,
    ignore_routing: bool = False,
) -> tuple[list[dict], dict]:
    """主入口：轮次骨架压缩（编码白名单路由）。

    Args:
        messages: 原始消息列表
        keep_last_n: 最近 N 轮保留完整原文
        min_turns_to_compress: 总轮次少于该值不骨架化（避免短对话模板反超）
        estimate_tokens: token 估算函数（用于报告）
        filter_rules: ``SegmentFilterRules``；None 时读取 data/compression_filter.yaml
        ignore_routing: 安全阀，True 时无视白名单压缩全部早期轮次

    Returns:
        (compressed_messages, stats)
    """
    turns = split_into_turns(messages)
    # 短对话门槛：总轮次太少时骨架模板开销 > 压缩收益
    if len(turns) < min_turns_to_compress or len(turns) <= keep_last_n:
        return list(messages), {
            "compressed": False,
            "reason": "short_dialogue" if len(turns) < min_turns_to_compress else "few_turns",
            "turns_total": len(turns),
            "turns_skeletonized": 0,
            "turns_kept_full": len(turns),
        }

    # 切分：早期骨架化 vs 尾部完整保留
    early_turns = turns[:-keep_last_n]
    kept_turns = turns[-keep_last_n:]

    # 编码白名单路由：只有命中编码信号的轮次才进入骨架，其余保留原文
    if ignore_routing:
        rules = None
        classes = [True] * len(early_turns)
    else:
        if filter_rules is None:
            from ._compression_segment_filter import load_rules

            filter_rules = load_rules()
        rules = filter_rules
        classes = (
            [rules.classify_turn(turn.user_text, turn.messages) for turn in early_turns]
            if getattr(rules, "enabled", True)
            else [True] * len(early_turns)
        )
        if not any(classes):
            preserved = len(early_turns)
            return list(messages), {
                "compressed": False,
                "reason": "no_coding_segment",
                "policy": "no_compress",
                "turns_total": len(turns),
                "turns_skeletonized": 0,
                "turns_kept_full": len(turns),
                "turns_preserved": preserved,
            }

    skeleton_turns = [
        turn for turn, is_coding in zip(early_turns, classes, strict=False) if is_coding
    ]
    preserved_turns = [
        turn for turn, is_coding in zip(early_turns, classes, strict=False) if not is_coding
    ]

    # 滚动累积：旧骨架先解析出来，再与新骨架合并成一条消息
    prior_lines, max_index = _extract_prior_skeleton(messages)
    skeletons = [
        build_skeleton(turn, index=max_index + offset + 1)
        for offset, turn in enumerate(skeleton_turns)
    ]

    result: list[dict] = [render_skeleton_block(skeletons, prior_lines=prior_lines)]
    # 非编码段整体保留原文（不摘要、不骨架化）
    for turn in preserved_turns:
        result.extend(turn.messages)
    for turn in kept_turns:
        result.extend(turn.messages)

    stats = {
        "compressed": True,
        "policy": "coding_only",
        "turns_total": len(turns),
        "turns_skeletonized": len(skeleton_turns),
        "turns_kept_full": len(kept_turns),
        "turns_preserved": len(preserved_turns),
        "prior_turns_carried": len(prior_lines),
        "original_msgs": len(messages),
        "compressed_msgs": len(result),
    }
    if rules is not None:
        stats["filter_enabled"] = True
    if estimate_tokens:
        try:
            stats["original_tokens"] = estimate_tokens(messages)
            stats["compressed_tokens"] = estimate_tokens(result)
        except Exception as exc:
            logger.debug("[TurnSkeleton] token estimate failed: %s", exc)

    logger.info(
        "[TurnSkeleton] compressed %d coding + %d preserved + %d full turns (msgs %d -> %d)",
        len(skeleton_turns),
        len(preserved_turns),
        len(kept_turns),
        len(messages),
        len(result),
    )
    return result, stats


def is_skeleton_block(msg: dict) -> bool:
    """判断消息是否为骨架压缩块（防被当用户输入再压缩）。"""
    content = msg.get("content", "")
    return isinstance(content, str) and SKELETON_MARKER in content
