"""Last-mile checks on the actual provider body, after conversion and option merging."""

import hashlib
import json
import logging
from collections import OrderedDict

from openkitsune.core.context_utils import estimate_tokens

logger = logging.getLogger(__name__)
_prefixes: OrderedDict[tuple, list[bytes]] = OrderedDict()

# 叶子文本 token 估算缓存：本函数在每个 LLM 请求前都会把整份 body 逐键逐值
# 走一遍，历史消息里的工具结果动辄数百 KB；而同一段内容字符串在整轮对话里
# 是同一个对象。按对象身份缓存后，重复请求退化为 O(叶子数) 的字典查询。
# 值同时持强引用（防 id 复用），并按总字符数兜底，避免长期驻留大段文本。
_LEAF_TOKEN_CACHE: dict[int, tuple[str, int]] = {}
_LEAF_TOKEN_CACHE_MAX_CHARS = 8_000_000
_leaf_cache_chars = 0


def _leaf_tokens(text: str) -> int:
    """带对象身份缓存的文本 token 估算（数值与 estimate_tokens 完全一致）。"""
    global _leaf_cache_chars
    if not text:
        return 0
    cached = _LEAF_TOKEN_CACHE.get(id(text))
    if cached is not None and cached[0] is text:
        return cached[1]
    tokens = estimate_tokens(text)
    if _leaf_cache_chars + len(text) > _LEAF_TOKEN_CACHE_MAX_CHARS:
        # 先清再插：保证条目与字符计数始终同步（不会留下“已计入但不在表里”的残值）。
        _LEAF_TOKEN_CACHE.clear()
        _leaf_cache_chars = 0
    _LEAF_TOKEN_CACHE[id(text)] = (text, tokens)
    _leaf_cache_chars += len(text)
    return tokens


def _estimated_body_tokens(value):
    if isinstance(value, dict):
        kind = value.get("type")
        # Tool schemas can contain a property named "type" or a union type list.
        if isinstance(kind, str):
            if kind in {"image", "image_url", "input_image"}:
                return 1600
            if kind in {"video", "video_url"}:
                return 4800
        return (
            sum(_leaf_tokens(str(k)) + _estimated_body_tokens(v) for k, v in value.items()) + 4
        )
    if isinstance(value, list):
        return sum(_estimated_body_tokens(v) for v in value) + 2
    return _leaf_tokens(str(value))


def validate_request_body(body: dict, config) -> None:
    from openkitsune.config import settings

    payload = json.dumps(body, ensure_ascii=False, default=str)
    if len(payload.encode()) > 1_800_000:
        raise ValueError("Final provider request exceeds payload byte budget")
    window = config.context_window
    if settings.context_max_window > 0:
        window = min(window, settings.context_max_window) if window else settings.context_max_window
    reserve = (
        body.get("max_output_tokens")
        or body.get("max_completion_tokens")
        or body.get("max_tokens")
        or config.max_tokens
        or 4096
    )
    # [整改 2026-10-10] 输出预留不得超过窗口的合理比例：chat 请求携带的
    # max_tokens（如 16384）打到小窗口端点（如 embedding 8192）时，旧逻辑
    # 会误报 "Final provider request exceeds context window"，直接中断任务。
    # 钳制后由端点本身决定能否生成，校验只负责真实的超限拦截。
    if window:
        reserve = min(reserve, max(window // 4, 1))
    # This is deliberately an estimate. Endpoint usage remains the calibration source.
    estimate = _estimated_body_tokens(body)
    logger.debug(
        "Request budget endpoint=%s estimated_input=%s reserve=%s window=%s bytes=%s",
        config.name,
        estimate,
        reserve,
        window,
        len(payload.encode()),
    )
    if window and estimate + reserve > window:
        raise ValueError("Final provider request exceeds context window including output reserve")
    from openkitsune.core.token_tracking import get_tracking_context

    tracking = get_tracking_context()
    if tracking and tracking.session_id:
        # Hash blocks of the final prompt projection, never log or retain raw content.
        projection = {
            key: body[key]
            for key in ("system", "instructions", "tools", "messages", "input")
            if key in body
        }
        wire = json.dumps(projection, ensure_ascii=False, separators=(",", ":")).encode()
        blocks = [
            hashlib.sha256(wire[i : i + 1024]).digest()
            for i in range(0, len(wire) // 1024 * 1024, 1024)
        ]
        key = (tracking.session_id, tracking.agent_profile_id, config.name, tracking.operation_type)
        previous = _prefixes.get(key, [])
        equal = 0
        for before, after in zip(previous, blocks, strict=False):
            if before != after:
                break
            equal += 1
        logger.debug(
            "Prompt prefix endpoint=%s session=%s matching_full_kib=%s prompt_bytes=%s",
            config.name,
            tracking.session_id,
            equal,
            len(wire),
        )
        _prefixes[key] = blocks
        _prefixes.move_to_end(key)
        while len(_prefixes) > 128:
            _prefixes.popitem(last=False)
