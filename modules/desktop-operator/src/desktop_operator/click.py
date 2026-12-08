"""真鼠标点击，前面有三道守卫。

真实鼠标事件落在屏幕坐标上。目标应用要是被别的窗口盖着，点击会打到别的应用上。所以任何真点击之前必须同时满足：
目标应用在前台、这个坐标点上的元素属于目标进程、这个元素的类型符合预期。任一不满足就不点，带着原因返回。

实测里第三道守卫真拦下过一次：搜索框的中心命中的是它的内层文本区，和预期的标识不符，脚本没有点就退了。
"""

from __future__ import annotations

import time
from collections.abc import Callable

from desktop_operator.axact import INPUT_ROLES
from desktop_operator.types import Point


def guard(front_pid: int | None, expect_pid: int, hit_pid: int | None, hit_role: str, *,
          expect_roles: tuple[str, ...] | None = None) -> tuple[bool, str]:
    """三道守卫的判定，不碰系统。返回 (能不能点, 不能点的原因)。"""
    if front_pid != expect_pid:
        return False, "目标应用不在前台"
    if hit_pid != expect_pid:
        return False, "这个位置上是别的应用" if hit_pid is not None else "这个位置上没有可点的元素"
    if expect_roles is not None and hit_role not in expect_roles:
        return False, f"这个位置上的控件类型不对（{hit_role or '未知'}）"
    return True, ""


class Clicker:
    """带守卫的点击。前台是谁、命中测试、投递事件都是注入的。"""

    def __init__(self, *, front_pid: Callable[[], int | None], hit_test: Callable[[Point], tuple[int | None, str, str]],
                 post: Callable[[Point], None], sleep: Callable[[float], None] = time.sleep) -> None:
        self._front_pid = front_pid
        self._hit_test = hit_test
        self._post = post
        self._sleep = sleep

    def click(self, point: Point, *, expect_pid: int, expect_roles: tuple[str, ...] | None = None) -> tuple[bool, str]:
        allowed, reason = guard(self._front_pid(), expect_pid, *self._hit_test(point)[:2], expect_roles=expect_roles)
        if not allowed:
            return False, reason
        self._post(point)
        return True, ""

    def post(self, point: Point) -> None:
        """不带守卫的投递。给 CV 档用：界面树关着时命中测试做不了，守卫由调用方换成前台+窗口范围检查。"""
        self._post(point)


def hit_test(point: Point) -> tuple[int | None, str, str]:
    """系统级的命中测试：这个屏幕点上是什么。返回 (进程 pid, 角色, 标识)。"""
    import ApplicationServices as AS

    err, element = AS.AXUIElementCopyElementAtPosition(AS.AXUIElementCreateSystemWide(), point[0], point[1], None)
    if err != 0 or element is None:
        return None, "", ""
    pid = AS.AXUIElementGetPid(element, None)[1]
    return (
        int(pid) if pid is not None else None,
        AS.AXUIElementCopyAttributeValue(element, "AXRole", None)[1] or "",
        AS.AXUIElementCopyAttributeValue(element, "AXIdentifier", None)[1] or "",
    )


def post_click(point: Point, *, sleep: Callable[[float], None] = time.sleep) -> None:
    """发移动、按下、抬起。走 HID 这一层，和真人点一样。

    两件事实测都不能省（2026-12-08 壳运行时四种写法矩阵：普通 HID 被微信 4.2 的
    Qt 整个吞掉——连搜索框的焦点态都不出现；AppKit 老控件如菜单栏不挑，所以
    此前一直误以为点击发出去了）：
    1. 先把真实光标挪到点位再点。合成点击只带事件坐标、不动光标，Qt 有的控件
       按光标位置命中；单独真移光标（CGWarp）即可让点击被收。
    2. 事件挂显式 HID 系统事件源。源状态为默认（组合会话态）的合成点击单独
       也会被吞；显式 HID 源即可被收。两个修法独立起效，这里双保险都用上。
    """
    import Quartz

    try:
        source = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStateHIDSystemState)
    except Exception:
        source = None
    try:
        Quartz.CGAssociateMouseAndMouseCursorPosition(False)
        Quartz.CGDisplayMoveCursorToPoint(Quartz.CGMainDisplayID(), point)
        Quartz.CGAssociateMouseAndMouseCursorPosition(True)
    except Exception:
        pass
    sleep(0.08)
    move = Quartz.CGEventCreateMouseEvent(source, Quartz.kCGEventMouseMoved, point, Quartz.kCGMouseButtonLeft)
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, move)
    sleep(0.08)
    for kind in (Quartz.kCGEventLeftMouseDown, Quartz.kCGEventLeftMouseUp):
        event = Quartz.CGEventCreateMouseEvent(source, kind, point, Quartz.kCGMouseButtonLeft)
        Quartz.CGEventSetIntegerValueField(event, Quartz.kCGMouseEventClickState, 1)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)
        sleep(0.05)


def system_clicker(front_pid: Callable[[], int | None]) -> Clicker:
    return Clicker(front_pid=front_pid, hit_test=hit_test, post=post_click)


def centre(box: tuple[float, float, float, float]) -> Point:
    from desktop_operator.errors import OperatorError

    if not box:
        raise OperatorError("控件还没有位置信息（窗口可能被隐藏、最小化或不在当前桌面）", code="no_frame")
    return ((box[0] + box[2]) / 2.0, (box[1] + box[3]) / 2.0)


__all__ = ["INPUT_ROLES", "Clicker", "centre", "guard", "hit_test", "post_click", "system_clicker"]
