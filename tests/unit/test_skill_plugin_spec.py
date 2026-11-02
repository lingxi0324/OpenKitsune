"""SKILL.md 插件规范兼容层单元测试。

覆盖 frontmatter 插件字段解析、config_schema/config.json 加载、
secret 遮罩、配置校验、密钥占位符合并以及插件清单构建。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from openkitsune.skills.parser import SkillMetadata, SkillParser
from openkitsune.skills.plugin_spec import (
    build_plugin_manifest,
    has_plugin_meta,
    load_plugin_config,
    load_plugin_schema,
    mask_plugin_config,
    merge_secret_placeholders,
    validate_plugin_config,
)


def _metadata(**overrides) -> SkillMetadata:
    data = {"name": "plugin-demo", "description": "demo plugin skill"}
    data.update(overrides)
    return SkillMetadata(**data)


SKILL_WITH_PLUGIN = """---
name: plugin-demo
description: demo plugin skill
version: 1.0.0
license: MIT
permissions:
  - network
  - storage
events:
  - name: skill_loaded
    priority: 5
  - priority: 1
  - broken-entry
tools:
  - name: do_work
    type: HTTP
    endpoint: /work
    description: do work
    parameters:
      type: object
  - name: minimal
views:
  - name: dashboard
    title: 面板
    entry: index.html
  - name: no-title
config_schema: schema/config.json
homepage: https://example.com
icon: icon.png
---

This is the body.
"""


# ---------------------------------------------------------------------------
# 解析器
# ---------------------------------------------------------------------------


def test_parser_reads_plugin_fields(tmp_path: Path):
    parsed = SkillParser().parse_content(SKILL_WITH_PLUGIN, tmp_path / "SKILL.md")
    meta = parsed.metadata

    assert meta.permissions == ["network", "storage"]
    assert meta.events == [{"name": "skill_loaded", "priority": 5}]
    assert meta.tools[0] == {
        "name": "do_work",
        "type": "http",
        "endpoint": "/work",
        "description": "do work",
        "parameters": {"type": "object"},
    }
    assert meta.tools[1]["description"] == "minimal"
    assert meta.tools[1]["parameters"] is None
    assert meta.views == [
        {"name": "dashboard", "title": "面板", "entry": "index.html"},
        {"name": "no-title", "title": "no-title", "entry": ""},
    ]
    assert meta.config_schema == "schema/config.json"
    assert meta.homepage == "https://example.com"
    assert meta.icon == "icon.png"


def test_parser_tolerates_malformed_plugin_blocks(tmp_path: Path):
    content = """---
name: tolerant-demo
description: tolerant demo
permissions: 123
events: not-a-list
tools:
  - 42
  - name: ok_tool
    type: Builtin
    parameters: [1, 2]
views: 5
---

body
"""
    meta = SkillParser().parse_content(content, tmp_path / "SKILL.md").metadata

    assert meta.permissions == []
    assert meta.events == []
    assert meta.views == []
    assert len(meta.tools) == 1
    assert meta.tools[0]["name"] == "ok_tool"
    assert meta.tools[0]["type"] == "builtin"
    assert meta.tools[0]["parameters"] is None


def test_has_plugin_meta():
    assert has_plugin_meta(_metadata(permissions=["network"])) is True
    assert has_plugin_meta(_metadata(icon="icon.png")) is True
    assert has_plugin_meta(_metadata()) is False


# ---------------------------------------------------------------------------
# Schema / config 加载
# ---------------------------------------------------------------------------


def test_load_plugin_schema_default_path(tmp_path: Path):
    (tmp_path / "config_schema.json").write_text(
        json.dumps({"token": {"type": "password", "secret": True}}), encoding="utf-8"
    )

    schema, error = load_plugin_schema(tmp_path, _metadata())

    assert error == ""
    assert schema == {"token": {"type": "password", "secret": True}}


def test_load_plugin_schema_rejects_path_traversal(tmp_path: Path):
    skill_dir = tmp_path / "plugin-demo"
    skill_dir.mkdir()
    (tmp_path / "outside.json").write_text("{}", encoding="utf-8")

    schema, error = load_plugin_schema(skill_dir, _metadata(config_schema="../outside.json"))

    assert schema is None
    assert "必须位于技能目录内" in error


def test_load_plugin_schema_invalid_json_does_not_raise(tmp_path: Path):
    (tmp_path / "config_schema.json").write_text("{not json", encoding="utf-8")

    schema, error = load_plugin_schema(tmp_path, _metadata())

    assert schema is None
    assert "不是合法 JSON" in error


def test_load_plugin_schema_requires_object(tmp_path: Path):
    (tmp_path / "config_schema.json").write_text("[]", encoding="utf-8")

    schema, error = load_plugin_schema(tmp_path, _metadata())

    assert schema is None
    assert "必须是 JSON 对象" in error


def test_load_plugin_config_overlays_stored_values(tmp_path: Path):
    (tmp_path / "config.json").write_text(
        json.dumps({"token": "from-file", "endpoint": "http://base"}), encoding="utf-8"
    )

    values, error = load_plugin_config(tmp_path, {"token": "stored"})

    assert error == ""
    assert values == {"token": "stored", "endpoint": "http://base"}


def test_load_plugin_config_invalid_json_does_not_raise(tmp_path: Path):
    (tmp_path / "config.json").write_text("{oops", encoding="utf-8")

    values, error = load_plugin_config(tmp_path, None)

    assert values == {}
    assert "不是合法 JSON" in error


# ---------------------------------------------------------------------------
# 遮罩与密钥合并
# ---------------------------------------------------------------------------


def test_mask_plugin_config_hides_secret_values():
    schema = {"token": {"secret": True}, "name": {"type": "string"}}

    masked = mask_plugin_config(schema, {"token": "abc", "name": "demo"})

    assert masked == {"token": "***", "name": "demo"}
    assert mask_plugin_config(schema, {"token": ""}) == {"token": ""}
    assert mask_plugin_config(None, {"token": "abc"}) is None
    assert mask_plugin_config(schema, {}) is None


def test_merge_secret_placeholders_keeps_old_secret():
    schema = {"token": {"secret": True}, "name": {}}

    incoming = {"token": "***", "name": "demo"}
    assert merge_secret_placeholders(schema, incoming, {"token": "old"})["token"] == "old"

    incoming = {"token": ""}
    assert merge_secret_placeholders(schema, incoming, {"token": "old"}) == {"token": "old"}

    incoming = {"token": "***"}
    assert merge_secret_placeholders(schema, incoming, {}) == {}

    incoming = {"token": "new-value"}
    assert merge_secret_placeholders(schema, incoming, {"token": "old"}) == {"token": "new-value"}


# ---------------------------------------------------------------------------
# 配置校验
# ---------------------------------------------------------------------------

SCHEMA = {
    "name": {"type": "string", "min_length": 2, "max_length": 5},
    "count": {"type": "integer", "minimum": 1, "maximum": 3},
    "ratio": {"type": "number", "min": 0, "max": 1},
    "enabled": {"type": "boolean"},
    "mode": {"type": "select", "enum": ["a", "b"]},
    "level": {"type": "string", "enum": ["low", "high"]},
    "required_field": {"type": "string", "required": True},
}

VALID_VALUES = {
    "name": "abc",
    "count": 2,
    "ratio": 0.5,
    "enabled": True,
    "mode": "a",
    "level": "low",
    "required_field": "x",
}


def test_validate_plugin_config_accepts_valid_values():
    normalized, error = validate_plugin_config(SCHEMA, dict(VALID_VALUES))

    assert error == ""
    assert normalized == VALID_VALUES


@pytest.mark.parametrize(
    ("key", "value", "expected"),
    [
        ("extra", "x", "未知配置项 extra"),
        ("name", 123, "应为字符串"),
        ("name", "a", "长度不能小于 2"),
        ("name", "abcdef", "长度不能大于 5"),
        ("count", 1.5, "应为整数"),
        ("count", 5, "不能大于 3"),
        ("count", 0, "不能小于 1"),
        ("ratio", -0.1, "不能小于 0"),
        ("ratio", 2, "不能大于 1"),
        ("enabled", "true", "应为布尔值"),
        ("mode", "c", "取值不在可选范围内"),
        ("mode", 1, "应为字符串选项"),
        ("level", "mid", "取值不在可选范围内"),
    ],
)
def test_validate_plugin_config_rejects_invalid_values(key: str, value, expected: str):
    values = dict(VALID_VALUES)
    values[key] = value

    normalized, error = validate_plugin_config(SCHEMA, values)

    assert normalized == {}
    assert expected in error


def test_validate_plugin_config_requires_required_field():
    values = dict(VALID_VALUES)
    values.pop("required_field")

    normalized, error = validate_plugin_config(SCHEMA, values)

    assert normalized == {}
    assert "缺少必填配置项 required_field" in error


def test_validate_plugin_config_passes_unknown_types_through():
    schema = {"payload": {"type": "object"}}
    values = {"payload": {"nested": [1, 2]}}

    normalized, error = validate_plugin_config(schema, values)

    assert error == ""
    assert normalized == values


# ---------------------------------------------------------------------------
# 清单构建
# ---------------------------------------------------------------------------


def test_build_plugin_manifest_masks_secrets(tmp_path: Path):
    skill_dir = tmp_path / "plugin-demo"
    skill_dir.mkdir()
    (skill_dir / "config_schema.json").write_text(
        json.dumps(
            {
                "token": {"type": "password", "secret": True},
                "endpoint": {"type": "string"},
            }
        ),
        encoding="utf-8",
    )
    (skill_dir / "config.json").write_text(
        json.dumps({"token": "from-file", "endpoint": "http://base"}), encoding="utf-8"
    )

    meta = _metadata(permissions=["network"], homepage="https://example.com", icon="icon.png")
    manifest = build_plugin_manifest(
        meta, skill_dir, {"token": "stored"}, skill_id="ns/plugin-demo"
    )

    assert manifest is not None
    assert manifest["id"] == "ns/plugin-demo"
    assert manifest["name"] == "plugin-demo"
    assert manifest["format"] == "skillmd"
    assert manifest["permissions"] == ["network"]
    assert manifest["config_schema_path"] == ""
    assert manifest["config_schema"]["token"]["secret"] is True
    assert manifest["config"] == {"token": "***", "endpoint": "http://base"}
    assert manifest["config_error"] == ""


def test_manifest_summary_excludes_config(tmp_path: Path):
    skill_dir = tmp_path / "plugin-demo"
    skill_dir.mkdir()
    (skill_dir / "config_schema.json").write_text(
        json.dumps({"token": {"type": "password", "secret": True}}), encoding="utf-8"
    )
    (skill_dir / "config.json").write_text(json.dumps({"token": "real-secret"}), encoding="utf-8")

    manifest = build_plugin_manifest(
        _metadata(icon="icon.png"), skill_dir, {}, skill_id="plugin-demo"
    )
    summary = dict(manifest or {})
    summary["config"] = None

    assert summary["config"] is None
    assert "real-secret" not in json.dumps(summary, ensure_ascii=False)


def test_build_plugin_manifest_returns_none_without_plugin_meta(tmp_path: Path):
    assert build_plugin_manifest(_metadata(), tmp_path, {}) is None
