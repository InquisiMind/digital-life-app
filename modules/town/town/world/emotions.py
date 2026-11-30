"""情绪（FR-033/FR-034）：规则映射产生、按时段回落；身体状态影响情绪。

喜怒惧哀各 0..100；出现在居民上下文作为言行底色；对对抗判定做 ±2 修正
（rules.py）。数值不得由模型改写——模型只能通过行动间接影响。
"""

from __future__ import annotations

from typing import Any

SETTLE_STEP = 3     # 每时段向 0 回落的步长


def settle(emotions: dict[str, int]) -> dict[str, int]:
    """时段推进：情绪向 0 回落。"""
    out = dict(emotions)
    for k, v in out.items():
        out[k] = max(0, v - SETTLE_STEP)
    return out


def from_body(emotions: dict[str, int], drives: dict[str, int]) -> dict[str, int]:
    """身体→情绪（FR-033）：饿→哀+怒；伤→惧；孤独→哀。时段推进时调用。"""
    out = dict(emotions)
    if drives.get("satiety", 100) < 30:
        out["sorrow"] = min(100, out["sorrow"] + 6)
        out["anger"] = min(100, out["anger"] + 4)
    if drives.get("health", 100) < 40:
        out["fear"] = min(100, out["fear"] + 6)
    if drives.get("social", 100) < 25:
        out["sorrow"] = min(100, out["sorrow"] + 4)
    return out


def on_combat_result(emotions: dict[str, int], won: bool) -> dict[str, int]:
    """对抗结果对情绪的即时冲击（胜负都会写进下一份上下文）。"""
    out = dict(emotions)
    if won:
        out["joy"] = min(100, out["joy"] + 10)
        out["anger"] = min(100, out["anger"] + 4)
    else:
        out["anger"] = min(100, out["anger"] + 8)
        out["fear"] = min(100, out["fear"] + 10)
    return out


def on_social(emotions: dict[str, int], positive: bool = True) -> dict[str, int]:
    """社交互动（被搭话、收到东西）。"""
    out = dict(emotions)
    if positive:
        out["joy"] = min(100, out["joy"] + 5)
    else:
        out["anger"] = min(100, out["anger"] + 5)
    return out


def combat_modifier(emotions: dict[str, int]) -> int:
    """对抗修正（FR-034）：怒≥60 攻+2，惧≥60 攻−2，幅度硬性 ±2。"""
    if emotions.get("anger", 0) >= 60:
        return 2
    if emotions.get("fear", 0) >= 60:
        return -2
    return 0


def describe(emotions: dict[str, int]) -> str:
    """给人/模型读的情绪一行（FR-035）。"""
    from town.spec.schema import EMOTION_NAMES

    strong = [f"{EMOTION_NAMES[k]}{v}" for k, v in emotions.items() if v >= 40]
    return "、".join(strong) if strong else "心情平静"
