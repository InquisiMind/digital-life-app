"""规格读取与校验（FR-004：不合格给出可读错误列表，不留半份世界）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from town.spec import schema


def parse_yaml(text: str) -> tuple[dict | None, list[str]]:
    """YAML 文本 → (spec, errors)。解析失败 errors 非空、spec 为 None。"""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        return None, [f"YAML 解析失败：{exc}"]
    if not isinstance(data, dict):
        return None, ["规格顶层必须是映射（key: value）"]
    return data, []


def validate_text(text: str) -> tuple[dict | None, list[str]]:
    """文本 → 结构校验 + 语义校验。通过时返回 (spec, [])。"""
    spec, errors = parse_yaml(text)
    if spec is None:
        return None, errors
    errs = schema.validate(spec)
    return (spec, []) if not errs else (None, errs)


def load_builtin(name: str = "xiwang") -> tuple[dict | None, list[str]]:
    """读内置世界（package data：town/spec/builtin/<name>.yaml）。"""
    p = Path(__file__).resolve().parent / "builtin" / f"{name}.yaml"
    if not p.exists():
        return None, [f"内置世界不存在：{name}"]
    return validate_text(p.read_text(encoding="utf-8"))


def save_spec(text: str, data_dir: Path, spec_id: str | None = None) -> Path:
    """草稿落盘（data/specs/<id>.yaml）——可手改、可再次初始化（FR-006）。"""
    spec, _ = parse_yaml(text)
    sid = (spec or {}).get("id") or spec_id or "draft"
    d = data_dir / "specs"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{sid}.yaml"
    p.write_text(text, encoding="utf-8")
    return p


def load_spec(data_dir: Path, spec_id: str) -> tuple[dict | None, list[str]]:
    p = data_dir / "specs" / f"{spec_id}.yaml"
    if not p.exists():
        return None, [f"规格不存在：{spec_id}"]
    return validate_text(p.read_text(encoding="utf-8"))
