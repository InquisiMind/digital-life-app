"""游戏时钟（FR-011）：快进映射、暂停、调速——纯函数，锚点记账。

1 游戏日 = 10800 真实秒，五时段各 2160 秒。锚点记账法：
  累计游戏秒 = carried + (now − anchor) × speed
暂停时冻结 carried 并记 paused_at；继续/调速时重设锚点。
连接器每 5 秒 tick 一次，跨过时段边界才推进世界。
"""

from __future__ import annotations

from typing import Any

from town.spec.schema import PHASES

DAY_REAL_SECONDS = 10800
PHASE_SECONDS = DAY_REAL_SECONDS // len(PHASES)   # 2160
DEFAULT_SPEED = 1.0
TICK_SECONDS = 5


def new_clock(now: float, speed: float = DEFAULT_SPEED) -> dict[str, Any]:
    return {"anchor": now, "carried": 0.0, "speed": speed, "paused_at": None}


def total_game_seconds(clk: dict[str, Any], now: float) -> float:
    ref = clk.get("paused_at")
    effective = float(ref) if ref is not None else float(now)
    return float(clk.get("carried", 0.0)) + (effective - float(clk["anchor"])) * float(clk.get("speed", 1.0))


def game_day_phase(clk: dict[str, Any], now: float) -> tuple[int, str]:
    total = max(0.0, total_game_seconds(clk, now))
    day = int(total // DAY_REAL_SECONDS) + 1
    phase = PHASES[int(total % DAY_REAL_SECONDS) // PHASE_SECONDS]
    return day, phase


def pause(clk: dict[str, Any], now: float) -> None:
    """暂停：累计到当前为止，冻结时间轴（暂停期不计入，FR-011）。"""
    if clk.get("paused_at") is None:
        clk["carried"] = total_game_seconds(clk, now)
        clk["paused_at"] = now


def resume(clk: dict[str, Any], now: float) -> None:
    """继续：从暂停处接着走（顺延，FR-011 边缘）。"""
    if clk.get("paused_at") is not None:
        clk["anchor"] = now
        clk["paused_at"] = None


def set_speed(clk: dict[str, Any], now: float, speed: float) -> None:
    """调速：以当前累计为基数换锚点（暂停中也允许改）。"""
    speed = max(0.1, float(speed))
    clk["carried"] = total_game_seconds(clk, now)
    clk["anchor"] = now
    clk["speed"] = speed


def phases_crossed(clk: dict[str, Any], now: float, last_total: float) -> list[tuple[int, str]]:
    """自上次已消费的游戏秒以来跨过的 (day, phase) 边界（顺延到继续之后，FR-011 边缘）。"""
    total = max(0.0, total_game_seconds(clk, now))
    out: list[tuple[int, str]] = []
    t = max(0.0, last_total)
    while True:
        boundary = (int(t // PHASE_SECONDS) + 1) * PHASE_SECONDS
        if boundary > total:
            break
        day = int(boundary // DAY_REAL_SECONDS) + 1
        phase = PHASES[int(boundary % DAY_REAL_SECONDS) // PHASE_SECONDS]
        out.append((day, phase))
        t = boundary
        if len(out) > 64:   # 兜底：极端调速时也不无限循环
            break
    return out
