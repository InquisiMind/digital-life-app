"""距离 → 听觉档位（FR-020/021/024）。

坐标欧氏距离；阈值：≤1.0 清楚、≤2.5 模糊、≤4.0 只有声音、更远听不到。
喊把全部阈值乘 1.5；压低声音不走距离档（speech.py 单独处理）。
"""

from __future__ import annotations

import math

CLEAR = 1.0
FUZZY = 2.5
SOUND = 4.0
SHOUT_FACTOR = 1.5

CLARITY_CLEAR = "clear"
CLARITY_FUZZY = "fuzzy"
CLARITY_SOUND = "sound"
CLARITY_NONE = "none"


def distance(a: dict, b: dict) -> float:
    return math.hypot(float(a.get("x", 0)) - float(b.get("x", 0)),
                      float(a.get("y", 0)) - float(b.get("y", 0)))


def clarity(dist: float, mode: str = "normal") -> str:
    """声音模式（normal/shout）+ 距离 → 档位。压低声音不经过这里。"""
    factor = SHOUT_FACTOR if mode == "shout" else 1.0
    if dist <= CLEAR * factor:
        return CLARITY_CLEAR
    if dist <= FUZZY * factor:
        return CLARITY_FUZZY
    if dist <= SOUND * factor:
        return CLARITY_SOUND
    return CLARITY_NONE


def adjacent(dist: float) -> bool:
    """相邻（走得过去且不耗时）≈ 听得清的范围（FR-028）。"""
    return dist <= CLEAR
