"""SKILL.md 插件规范兼容层。

与 XiaoZhi（Go）的 rulestore 插件规范保持同构语义：SKILL.md frontmatter
声明插件元数据，技能目录下的 ``config_schema.json`` 描述配置字段，``config.json``
保存默认配置，管理端按 Schema 渲染表单并校验保存。

本模块只提供纯函数，不参与事件总线与工具执行。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# 与 XiaoZhi 保持一致：单文件读取上限 256KiB
_PLUGIN_CONFIG_MAX_BYTES = 256 * 1024
_DEFAULT_SCHEMA_FILE = "config_schema.json"
_CONFIG_FILE = "config.json"

_STRING_TYPES = {"", "text", "string", "password"}
_NUMBER_TYPES = {"number", "slider", "integer", "int", "float"}
_BOOL_TYPES = {"boolean", "bool", "switch"}


def has_plugin_meta(metadata) -> bool:
    """判断技能是否声明了插件化元数据。"""
    if metadata is None:
        return False
    return bool(
        getattr(metadata, "permissions", None)
        or getattr(metadata, "events", None)
        or getattr(metadata, "tools", None)
        or getattr(metadata, "views", None)
        or getattr(metadata, "config_schema", "")
        or getattr(metadata, "homepage", "")
        or getattr(metadata, "icon", "")
    )


def load_plugin_schema(skill_dir: Path, metadata) -> tuple[dict | None, str]:
    """读取技能目录下的 config schema。

    ``metadata.config_schema`` 为空时回退到 ``config_schema.json``。
    路径越界、超限、JSON 非法或不是对象时返回 ``(None, 错误信息)``，绝不抛异常。
    """
    try:
        base = Path(skill_dir).resolve()
    except (OSError, TypeError):
        return None, "技能目录无效"

    raw_path = str(getattr(metadata, "config_schema", "") or "").strip()
    candidate = Path(raw_path) if raw_path else Path(_DEFAULT_SCHEMA_FILE)
    full = candidate if candidate.is_absolute() else base / candidate

    try:
        resolved = full.resolve()
        resolved.relative_to(base)
    except ValueError:
        return None, "config_schema 必须位于技能目录内"
    except (OSError, RuntimeError):
        return None, "config_schema 路径无效"

    if not resolved.is_file():
        return None, ""

    try:
        with resolved.open("rb") as handle:
            raw = handle.read(_PLUGIN_CONFIG_MAX_BYTES + 1)
    except OSError:
        # 读取失败不阻断技能加载，与 XiaoZhi 一致地静默降级
        return None, ""

    if len(raw) > _PLUGIN_CONFIG_MAX_BYTES:
        return None, "config_schema 超过 256KiB 上限"

    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, "config_schema 不是合法 JSON"

    if not isinstance(data, dict):
        return None, "config_schema 必须是 JSON 对象"
    return data, ""


def load_plugin_config(skill_dir: Path, stored: dict | None = None) -> tuple[dict, str]:
    """读取技能目录下的 config.json，并叠加已持久化的用户配置。

    ``stored`` 来自 ``data/skill_configs.json``，优先于 config.json 中的默认值。
    读取失败时返回已获取的部分与错误文本，绝不抛异常。
    """
    values: dict[str, Any] = {}
    error = ""

    try:
        path = Path(skill_dir) / _CONFIG_FILE
        if path.is_file():
            with path.open("rb") as handle:
                raw = handle.read(_PLUGIN_CONFIG_MAX_BYTES + 1)
            if len(raw) > _PLUGIN_CONFIG_MAX_BYTES:
                error = "config.json 超过 256KiB 上限"
            else:
                try:
                    data = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    data = None
                    error = "config.json 不是合法 JSON"
                if data is not None:
                    if isinstance(data, dict):
                        values = data
                    else:
                        error = "config.json 必须是 JSON 对象"
    except (OSError, TypeError):
        error = error or "config.json 读取失败"

    if isinstance(stored, dict):
        values.update(stored)
    return values, error


def mask_plugin_config(schema: dict | None, values: dict | None) -> dict | None:
    """按 Schema 的 ``secret`` 标记遮罩配置值。

    非空密钥统一返回 ``"***"``，空字符串保持原样；没有 Schema 时返回 None，
    避免把未知字段（可能是密钥）原样回传给前端。
    """
    if not isinstance(schema, dict) or not schema:
        return None
    if not isinstance(values, dict) or not values:
        return None

    masked: dict[str, Any] = {}
    for key, value in values.items():
        field = schema.get(key)
        if isinstance(field, dict) and field.get("secret"):
            masked[key] = "" if isinstance(value, str) and value == "" else "***"
        else:
            masked[key] = value
    return masked


def build_plugin_manifest(
    metadata,
    skill_dir: Path | None,
    stored_config: dict | None = None,
    skill_id: str | None = None,
) -> dict | None:
    """构建与 XiaoZhi PluginManifest 同构的清单；无插件元数据时返回 None。

    ``skill_id`` 优先作为清单 id（OpenKitsune 的注册表 id 可能带命名空间），
    未提供时回退到 ``metadata.name``。
    """
    if not has_plugin_meta(metadata):
        return None

    schema: dict | None = None
    config_error = ""
    if skill_dir is not None:
        schema, schema_error = load_plugin_schema(skill_dir, metadata)
        values, config_error = load_plugin_config(skill_dir, stored_config)
        config_error = "；".join(part for part in (schema_error, config_error) if part)
    else:
        schema = None
        values = dict(stored_config) if isinstance(stored_config, dict) else {}

    raw_metadata = getattr(metadata, "metadata", None)
    author = ""
    domain = ""
    if isinstance(raw_metadata, dict):
        author = str(raw_metadata.get("author") or "").strip()
        domain = str(raw_metadata.get("domain") or "").strip()

    events = [
        dict(item) for item in (getattr(metadata, "events", None) or []) if isinstance(item, dict)
    ]
    tools = [
        dict(item) for item in (getattr(metadata, "tools", None) or []) if isinstance(item, dict)
    ]
    views = [
        dict(item) for item in (getattr(metadata, "views", None) or []) if isinstance(item, dict)
    ]

    manifest: dict[str, Any] = {
        "id": str(skill_id or getattr(metadata, "name", "") or ""),
        "name": getattr(metadata, "name", "") or "",
        "version": str(getattr(metadata, "version", "") or ""),
        "author": author,
        "description": getattr(metadata, "description", "") or "",
        "category": getattr(metadata, "category", "") or "",
        "icon": getattr(metadata, "icon", "") or "",
        "homepage": getattr(metadata, "homepage", "") or "",
        "license": str(getattr(metadata, "license", "") or ""),
        "permissions": [str(item) for item in (getattr(metadata, "permissions", None) or [])],
        "events": events,
        "tools": tools,
        "views": views,
        "config_schema_path": getattr(metadata, "config_schema", "") or "",
        "config_schema": schema,
        "config": mask_plugin_config(schema, values),
        "config_error": config_error,
        "format": "skillmd",
    }
    if domain:
        manifest["domain"] = domain
    return manifest


def validate_plugin_config(schema: dict, values: dict) -> tuple[dict, str]:
    """按 Schema 校验配置值，返回 ``(规范化结果, "")`` 或 ``({}, 中文错误)``。

    未知字段直接拒绝，避免拼错的键被静默写入。
    """
    if not isinstance(schema, dict):
        return {}, "config_schema 解析失败"
    if not isinstance(values, dict):
        return {}, "配置项必须为 JSON 对象"

    normalized: dict[str, Any] = {}
    for raw_key, value in values.items():
        key = str(raw_key)
        field = schema.get(key)
        if not isinstance(field, dict):
            return {}, f"未知配置项 {key}"
        error = _check_config_value(key, field, value)
        if error:
            return {}, error
        normalized[key] = value

    for key, field in schema.items():
        if isinstance(field, dict) and field.get("required") and key not in normalized:
            return {}, f"缺少必填配置项 {key}"
    return normalized, ""


def merge_secret_placeholders(schema: dict, incoming: dict, old: dict) -> dict:
    """保留旧密钥：前端只拿到 ``"***"``，原样提交时不能把密钥写成星号。

    仅处理 Schema 中 ``secret: true`` 的字段；``incoming`` 会被原地修改并返回。
    """
    if not isinstance(schema, dict) or not isinstance(incoming, dict):
        return incoming
    previous = old if isinstance(old, dict) else {}

    for key, field in schema.items():
        if not isinstance(field, dict) or not field.get("secret"):
            continue
        if key not in incoming:
            continue
        value = incoming[key]
        if not isinstance(value, str) or (value != "" and value != "***"):
            continue
        if key in previous:
            incoming[key] = previous[key]
        else:
            incoming.pop(key, None)
    return incoming


def _first_present(field: dict, *names: str):
    for name in names:
        if field.get(name) is not None:
            return field[name]
    return None


def _to_float(value) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _to_int(value) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _format_number(value: float) -> str:
    if float(value).is_integer():
        return str(int(value))
    return str(value)


def _check_config_value(key: str, field: dict, value) -> str:
    """按字段类型校验单个值，返回空串表示通过。"""
    typ = str(field.get("type") or "").strip().lower()
    enum = field.get("enum")

    if typ in _STRING_TYPES:
        if not isinstance(value, str):
            return f"配置项 {key} 应为字符串"
        length = len(value)
        min_length = _to_int(field.get("min_length"))
        max_length = _to_int(field.get("max_length"))
        if min_length is not None and length < min_length:
            return f"配置项 {key} 长度不能小于 {min_length}"
        if max_length is not None and max_length > 0 and length > max_length:
            return f"配置项 {key} 长度不能大于 {max_length}"
    elif typ in _NUMBER_TYPES:
        number = _to_float(value)
        if number is None:
            return f"配置项 {key} 应为数字"
        if typ in ("integer", "int") and not number.is_integer():
            return f"配置项 {key} 应为整数"
        minimum = _to_float(_first_present(field, "minimum", "min"))
        maximum = _to_float(_first_present(field, "maximum", "max"))
        if minimum is not None and number < minimum:
            return f"配置项 {key} 不能小于 {_format_number(minimum)}"
        if maximum is not None and number > maximum:
            return f"配置项 {key} 不能大于 {_format_number(maximum)}"
    elif typ in _BOOL_TYPES:
        if not isinstance(value, bool):
            return f"配置项 {key} 应为布尔值"
    elif typ == "select":
        if not isinstance(value, str):
            return f"配置项 {key} 应为字符串选项"
        if isinstance(enum, list) and enum and value not in enum:
            return f"配置项 {key} 取值不在可选范围内"
    # 未识别的类型不阻断插件作者，交给插件自行校验

    if isinstance(enum, list) and enum and typ != "select" and value not in enum:
        return f"配置项 {key} 取值不在可选范围内"
    return ""
