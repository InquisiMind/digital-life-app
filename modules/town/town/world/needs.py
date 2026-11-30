"""身体驱动力（FR-032/FR-036）：按时段衰减、按行动消耗、夹在 0..100。

规则驱动，无模型参与。夜间在自己家休息回精力——作息由 machine.py 编排，
本模块只提供数值变换。
"""

from __future__ import annotations

from typing import Any

# 每时段自然衰减（夜里在家休息例外，见 rest_bonus）
PHASE_DECAY = {"satiety": -8, "energy": -6, "social": -3, "health": 0}
REST_ENERGY_BONUS = 20

MIN, MAX = 0, 100


def clamp(v: float) -> int:
    return max(MIN, min(MAX, int(v)))


def apply_decay(drives: dict[str, int], at_home: bool) -> dict[str, int]:
    """时段推进时调用；at_home=night 时段在自己的默认地点。"""
    out = dict(drives)
    for k, d in PHASE_DECAY.items():
        out[k] = clamp(out.get(k, 50) + d)
    if at_home:
        out["energy"] = clamp(out["energy"] + REST_ENERGY_BONUS)
    return out


def apply_cost(drives: dict[str, int], cost: dict[str, Any]) -> dict[str, int]:
    """行动消耗（cost: {satiety: -15, ...}）。"""
    out = dict(drives)
    for k, d in (cost or {}).items():
        if k in out:
            out[k] = clamp(out[k] + int(d))
    return out


def success_probability(drives: dict[str, int]) -> float:
    """行动成功率（FR-036）：精力不足不能做是门槛（rules.py），饥饿降成功率。"""
    p = 1.0
    if drives.get("satiety", 100) < 30:
        p -= 0.5
    if drives.get("energy", 100) < 20:
        p -= 0.3
    return max(0.2, p)


def describe(drives: dict[str, int]) -> str:
    """给人/模型读的一句话身体状态（FR-035 上下文组织用）。"""
    from town.spec.schema import DRIVE_NAMES

    parts = []
    for k in ("satiety", "energy", "health", "social"):
        v = drives.get(k, 50)
        mark = ""
        if k == "satiety" and v < 30:
            mark = "（很饿）"
        elif k == "energy" and v < 20:
            mark = "（很累）"
        elif k == "health" and v < 40:
            mark = "（受伤了）"
        elif k == "social" and v < 25:
            mark = "（很想找人说话）"
        parts.append(f"{DRIVE_NAMES[k]}{v}{mark}")
    return "、".join(parts)
