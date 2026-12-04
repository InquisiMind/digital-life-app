"""用户是不是正在操作这台电脑。要抢前台之前先问它。"""

from __future__ import annotations

import time
from collections.abc import Callable

from desktop_operator.config import ForegroundPolicy


def is_idle(keyboard_idle: float | None, mouse_idle: float | None, policy: ForegroundPolicy) -> bool:
    """键盘和鼠标都静了够久才算停手。读不到空闲时间（None）按没停手处理。"""
    if keyboard_idle is None or mouse_idle is None:
        return False
    return keyboard_idle >= policy.idle_keyboard_s and mouse_idle >= policy.idle_mouse_s


def wait_for_idle(read_idle: Callable[[], tuple[float | None, float | None]], policy: ForegroundPolicy, *,
                  timeout_s: float | None = None, interval_s: float = 0.2,
                  clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> float | None:
    """等到用户停手，返回等了多久；超过 timeout_s（默认取策略里的值）还没停返回 None，不动。"""
    limit = policy.idle_wait_timeout_s if timeout_s is None else timeout_s
    start = clock()
    while True:
        keyboard, mouse = read_idle()
        if is_idle(keyboard, mouse, policy):
            return clock() - start
        if clock() - start >= limit:
            return None
        sleep(interval_s)


def user_idle_seconds() -> tuple[float | None, float | None]:
    """距上一次键盘、鼠标事件各过了多少秒。读不到时对应位置是 None。"""
    import Quartz

    source = Quartz.kCGEventSourceStateCombinedSessionState
    keyboard = Quartz.CGEventSourceSecondsSinceLastEventType(source, Quartz.kCGEventKeyDown)
    mouse = min(
        Quartz.CGEventSourceSecondsSinceLastEventType(source, kind)
        for kind in (Quartz.kCGEventLeftMouseDown, Quartz.kCGEventRightMouseDown,
                     Quartz.kCGEventMouseMoved, Quartz.kCGEventScrollWheel)
    )
    return (float(keyboard) if keyboard is not None else None, float(mouse) if mouse is not None else None)
