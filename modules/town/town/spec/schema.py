"""世界规格：数据结构约定 + JSON Schema 校验（FR-001/002/004）。

规格是世界的唯一真源：一句话生成（generate.py）与本文件校验共用同一份
约定；校验失败必须给出可读、可定位的错误列表（给模型带错重试、给人手改）。
"""

from __future__ import annotations

import re
from typing import Any

from town.spec.conditions import parse as _parse_cond

# 五时段（快进：1 游戏日 = 5 时段；world/clock.py 与这里保持一致）
PHASES = ("dawn", "morning", "afternoon", "dusk", "night")
PHASE_NAMES = {"dawn": "清晨", "morning": "上午", "afternoon": "午后",
               "dusk": "黄昏", "night": "夜晚"}

# 身体驱动力与情绪的固定四项（FR-032/033）；顺序即展示顺序
DRIVES = ("satiety", "energy", "health", "social")
DRIVE_NAMES = {"satiety": "饱腹", "energy": "精力", "health": "生命", "social": "社交"}
EMOTIONS = ("joy", "anger", "fear", "sorrow")
EMOTION_NAMES = {"joy": "喜", "anger": "怒", "fear": "惧", "sorrow": "哀"}

_SLUG_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")


def is_slug(s: Any) -> bool:
    return isinstance(s, str) and bool(_SLUG_RE.fullmatch(s))


def json_schema() -> dict[str, Any]:
    """规格的 JSON Schema（jsonschema 库校验用；可读错误再由 loader 补充）。"""
    resident = {
        "type": "object",
        "required": ["id", "name", "role", "home", "public_story", "schedule"],
        "properties": {
            "id": {"type": "string", "pattern": r"^[a-z][a-z0-9_]{0,31}$"},
            "name": {"type": "string", "minLength": 1, "maxLength": 24},
            "role": {"type": "string", "minLength": 1, "maxLength": 24},
            "home": {"type": "string"},
            "public_story": {"type": "string", "minLength": 10},
            "secret_story": {"type": "string"},
            "combat": {
                "type": "object",
                "properties": {"atk": {"type": "integer"}, "def": {"type": "integer"}},
            },
            "stats": {"type": "object"},
            "relations": {"type": "object"},
            "tools": {"type": "array", "items": {"$ref": "#/$defs/action"}},
            "triggers": {"type": "array", "items": {"$ref": "#/$defs/trigger"}},
            "schedule": {
                "type": "object",
                "required": list(PHASES),
                "properties": {p: {"$ref": "#/$defs/schedule_slot"} for p in PHASES},
            },
            "path": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["intent"],
                    "properties": {
                        "when": {"type": "string"},
                        "intent": {"type": "string", "minLength": 4},
                    },
                },
            },
        },
    }
    return {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "$defs": {
            "location": {
                "type": "object",
                "required": ["id", "name", "x", "y"],
                "properties": {
                    "id": {"type": "string", "pattern": r"^[a-z][a-z0-9_]{0,31}$"},
                    "name": {"type": "string", "minLength": 1},
                    "description": {"type": "string"},
                    "x": {"type": "number"},
                    "y": {"type": "number"},
                },
            },
            "stat": {
                "type": "object",
                "required": ["id", "name"],
                "properties": {
                    "id": {"type": "string", "pattern": r"^[a-z][a-z0-9_]{0,31}$"},
                    "name": {"type": "string", "minLength": 1},
                    "init": {"type": "integer", "minimum": 0, "maximum": 100},
                },
            },
            "stage": {
                "type": "object",
                "required": ["id", "name", "when"],
                "properties": {
                    "id": {"type": "string"},
                    "name": {"type": "string"},
                    "when": {"type": "string"},
                    "announce": {"type": "string"},
                },
            },
            "ending": {
                "type": "object",
                "required": ["id", "name", "when"],
                "properties": {
                    "id": {"type": "string"},
                    "name": {"type": "string"},
                    "when": {"type": "string"},
                },
            },
            "schedule_slot": {
                "type": "object",
                "required": ["at"],
                "properties": {
                    "at": {"type": "string"},
                    "doing": {"type": "string"},
                },
            },
            "action": {
                "type": "object",
                "required": ["id", "name"],
                "properties": {
                    "id": {"type": "string", "pattern": r"^[a-z][a-z0-9_]{0,31}$"},
                    "name": {"type": "string", "minLength": 1},
                    "at": {"type": "array", "items": {"type": "string"}},
                    "when": {"type": "string"},
                    "cost": {"type": "object"},
                    "effects": {"type": "object"},
                },
            },
            "trigger": {
                "type": "object",
                "required": ["when", "headline"],
                "properties": {
                    "when": {"type": "string"},
                    "headline": {"type": "string", "minLength": 2},
                    "body": {"type": "string"},
                },
            },
        },
        "type": "object",
        "required": ["id", "name", "logline", "backstory", "locations",
                     "stats", "stages", "endings", "residents"],
        "properties": {
            "id": {"type": "string", "pattern": r"^[a-z][a-z0-9_]{0,31}$"},
            "name": {"type": "string", "minLength": 1, "maxLength": 40},
            "logline": {"type": "string", "minLength": 4},
            "backstory": {"type": "string", "minLength": 20},
            "rules": {"type": "array", "items": {"type": "string"}},
            "locations": {"type": "array", "minItems": 2, "items": {"$ref": "#/$defs/location"}},
            "stats": {"type": "array", "minItems": 1, "items": {"$ref": "#/$defs/stat"}},
            "stages": {"type": "array", "minItems": 1, "items": {"$ref": "#/$defs/stage"}},
            "endings": {"type": "array", "minItems": 1, "items": {"$ref": "#/$defs/ending"}},
            "residents": {"type": "array", "minItems": 1, "maxItems": 16,
                          "items": resident},
            "world_events": {"type": "object"},
        },
    }


def validate(spec: Any) -> list[str]:
    """校验规格，返回可读错误列表（空 = 通过）。

    jsonschema 管结构；这里再补一层语义检查（id 唯一、作息地点存在、
    条件能解析）——这些是模型生成最容易错、也最致命的部分。
    """
    errors: list[str] = []
    try:
        import jsonschema

        validator = jsonschema.Draft7Validator(json_schema())
        for err in sorted(validator.iter_errors(spec), key=lambda e: list(e.path)):
            path = "/".join(str(p) for p in err.path) or "(根)"
            errors.append(f"{path}: {err.message}")
    except Exception as exc:  # noqa: BLE001 — 校验器自身故障也要可见
        errors.append(f"校验器异常: {exc}")
        return errors
    if not isinstance(spec, dict):
        return errors

    # ── 语义层 ──
    loc_ids = {loc.get("id") for loc in spec.get("locations") or []}
    stat_ids = {st.get("id") for st in spec.get("stats") or []}
    rids: set = set()
    for r in spec.get("residents") or []:
        rid = r.get("id", "?")
        if rid in rids:
            errors.append(f"residents/{rid}: 居民 id 重复")
        rids.add(rid)
        if r.get("home") not in loc_ids:
            errors.append(f"residents/{rid}/home: 地点 {r.get('home')!r} 不存在")
        for phase, slot in (r.get("schedule") or {}).items():
            at = (slot or {}).get("at")
            if at not in loc_ids:
                errors.append(f"residents/{rid}/schedule/{phase}: 地点 {at!r} 不存在")
        for tool in r.get("tools") or []:
            for at in tool.get("at") or []:
                if at not in loc_ids:
                    errors.append(f"residents/{rid}/tools/{tool.get('id')}: 地点 {at!r} 不存在")

    from town.spec.conditions import parse

    def _check_when(expr: str, where: str) -> None:
        if not expr:
            return
        ok, err = parse(expr)
        if not ok:
            errors.append(f"{where}: 条件不可解析——{err}")

    for st in spec.get("stats") or []:
        for stage in spec.get("stages") or []:
            _check_when(stage.get("when", ""), f"stages/{stage.get('id')}")
        for ending in spec.get("endings") or []:
            _check_when(ending.get("when", ""), f"endings/{ending.get('id')}")
        for r in spec.get("residents") or []:
            rid = r.get("id", "?")
            for tg in r.get("triggers") or []:
                _check_when(tg.get("when", ""), f"residents/{rid}/triggers")
            for step in r.get("path") or []:
                _check_when(step.get("when", ""), f"residents/{rid}/path")
            for tool in r.get("tools") or []:
                _check_when(tool.get("when", ""), f"residents/{rid}/tools/{tool.get('id')}")

    # 条件里引用的值必须存在（world 值 / 驱动力 / 情绪 / 个人数值 / 函数名）
    known_names = set(stat_ids) | set(DRIVES) | set(EMOTIONS) | {"day", "phase", "stage", "loc"}
    for st in spec.get("stats") or []:
        for stage in spec.get("stages") or []:
            _check_names(stage.get("when", ""), known_names, f"stages/{stage.get('id')}", errors)
        for ending in spec.get("endings") or []:
            _check_names(ending.get("when", ""), known_names, f"endings/{ending.get('id')}", errors)
        for r in spec.get("residents") or []:
            rid = r.get("id", "?")
            # 居民条件还能引用自己的个人数值（stats/combat 声明的键）
            personal = set((r.get("stats") or {}).keys()) | set((r.get("combat") or {}).keys()) | {"coin"}
            local_known = known_names | personal
            for tg in r.get("triggers") or []:
                _check_names(tg.get("when", ""), local_known, f"residents/{rid}/triggers", errors)
            for step in r.get("path") or []:
                _check_names(step.get("when", ""), local_known, f"residents/{rid}/path", errors)
            for tool in r.get("tools") or []:
                _check_names(tool.get("when", ""), local_known,
                             f"residents/{rid}/tools/{tool.get('id')}", errors)
    return errors


def _check_names(expr: str, known: set, where: str, errors: list) -> None:
    """条件里的自由名字必须可解析（拼写错误在此暴露，而不是运行时静默为假）。"""
    if not expr:
        return
    ok, err = _parse_cond(expr)
    if not ok:
        return  # 语法错误已由 _check_when 报过
    for name in _free_names(expr):
        if name not in known and name not in {"at", "flag"}:
            errors.append(f"{where}: 条件引用了未定义的名字 {name!r}")


def _free_names(expr: str) -> set:
    import ast

    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError:
        return set()
    return {
        n.id for n in ast.walk(tree)
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)
    }
