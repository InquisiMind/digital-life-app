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
    """发移动、按下、抬起。优先走点击小助手，编不出来再本进程直发。

    血统事实（2026-12-08 深夜录屏实证）：终端血统的进程（CLI 拉起的服务、探针）发
    合成点击，真移光标 + 显式 HID 事件源即可被微信 4.2 收；**壳血统的进程（引擎拉起
    的服务）无论怎么写都被整口吞掉**——连搜索框焦点态都不出现。所以生产路线照截图
    助手的方子：点击交给独占可执行文件路径的编译小程序（wechat_perception/native/
    click_helper.c），截完即退，不背 python 进程的锅。"""
    import subprocess

    helper = _ensure_click_helper()
    if helper is not None:
        try:
            subprocess.run([str(helper), f"{float(point[0]):.1f},{float(point[1]):.1f}"],
                           check=True, timeout=5, capture_output=True)
            return
        except (OSError, subprocess.SubprocessError):
            pass  # 助手跑不起来就退回本进程直发，别让点击卡死
    _post_click_inprocess(point, sleep=sleep)


def post_scroll(point: Point, clicks: int, *, sleep: Callable[[float], None] = time.sleep) -> None:
    """在屏幕坐标 point 处滚轮滚动：正数向下、负数向上，一格 ≈ 3 行。

    滚轮事件落在光标下的窗口上，不需要抢前台——列表滚动是读操作。
    血统照 post_click 的实证办：真移光标 + 显式 HID 事件源。"""
    import Quartz

    try:
        source = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStateHIDSystemState)
    except Exception:
        source = None
    try:
        Quartz.CGDisplayMoveCursorToPoint(Quartz.CGMainDisplayID(), point)
    except Exception:
        pass
    sleep(0.08)
    move = Quartz.CGEventCreateMouseEvent(source, Quartz.kCGEventMouseMoved, point, Quartz.kCGMouseButtonLeft)
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, move)
    sleep(0.08)
    step = 3 if clicks > 0 else -3
    for _ in range(abs(int(clicks))):
        wheel = Quartz.CGEventCreateScrollWheelEvent(source, Quartz.kCGScrollEventUnitLine, 1, step)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, wheel)
        sleep(0.05)


def post_drag(start: Point, end: Point, *, sleep: Callable[[float], None] = time.sleep) -> None:
    """按住从 start 拖到 end：down → 分步 dragged（先快后慢带抖动）→ up。

    血统照 post_click 的实证办：优先点击小助手（带两个点即拖动模式），
    壳血统进程的合成拖拽同样会被吞，编不出助手再本进程直发（终端血统通）。"""
    import subprocess

    helper = _ensure_click_helper()
    if helper is not None:
        try:
            subprocess.run([str(helper), f"{float(start[0]):.1f},{float(start[1]):.1f}",
                            f"{float(end[0]):.1f},{float(end[1]):.1f}"],
                           check=True, timeout=20, capture_output=True)
            return
        except (OSError, subprocess.SubprocessError):
            pass  # 助手跑不起来就退回本进程直发，别让拖动卡死
    _post_drag_inprocess(start, end, sleep=sleep)


def _post_drag_inprocess(start: Point, end: Point, *, sleep: Callable[[float], None] = time.sleep) -> None:
    """本进程直发的拖动：真移光标 + 显式 HID 事件源（终端血统的进程用这条路是通的）。"""
    import Quartz

    try:
        source = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStateHIDSystemState)
    except Exception:
        source = None
    try:
        Quartz.CGDisplayMoveCursorToPoint(Quartz.CGMainDisplayID(), start)
    except Exception:
        pass
    sleep(0.08)
    move = Quartz.CGEventCreateMouseEvent(source, Quartz.kCGEventMouseMoved, start, Quartz.kCGMouseButtonLeft)
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, move)
    sleep(0.08)
    down = Quartz.CGEventCreateMouseEvent(source, Quartz.kCGEventLeftMouseDown, start, Quartz.kCGMouseButtonLeft)
    Quartz.CGEventSetIntegerValueField(down, Quartz.kCGMouseEventClickState, 1)
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, down)
    sleep(0.06)
    dx, dy = end[0] - start[0], end[1] - start[1]
    steps = 24
    for i in range(1, steps + 1):
        t = 1.0 - (1.0 - i / steps) ** 1.8  # 先快后慢
        p = (start[0] + dx * t, start[1] + dy * t)
        drag_ev = Quartz.CGEventCreateMouseEvent(source, Quartz.kCGEventLeftMouseDragged, p, Quartz.kCGMouseButtonLeft)
        Quartz.CGEventSetIntegerValueField(drag_ev, Quartz.kCGMouseEventClickState, 1)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, drag_ev)
        sleep(0.02)
    up = Quartz.CGEventCreateMouseEvent(source, Quartz.kCGEventLeftMouseUp, end, Quartz.kCGMouseButtonLeft)
    Quartz.CGEventSetIntegerValueField(up, Quartz.kCGMouseEventClickState, 1)
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, up)
    sleep(0.05)


def _post_click_inprocess(point: Point, *, sleep: Callable[[float], None] = time.sleep) -> None:
    """本进程直发：真移光标 + 显式 HID 事件源。终端血统的进程用这条路是通的。"""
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


def _click_helper_source():
    from pathlib import Path

    import wechat_perception

    return Path(wechat_perception.__file__).with_name("native") / "click_helper.c"


def _ensure_click_helper():
    """点击小助手的可执行文件；编不了返回 None（post_click 会退回本进程直发）。

    编译一次，名字带源码指纹（同截图助手），常驻进程只在第一次点击时编。"""
    import hashlib
    import os
    import subprocess
    from pathlib import Path

    from wechat_perception.frame import helper_root

    try:
        source = _click_helper_source()
        if not source.is_file():
            return None
        digest = hashlib.sha256(source.read_bytes()).hexdigest()[:12]
        target = helper_root() / f"click-{digest}"
        if target.exists() and os.access(target, os.X_OK):
            return target
        if subprocess.run(["/usr/bin/xcode-select", "-p"], capture_output=True, timeout=10).returncode != 0:
            return None
        staging = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        proc = subprocess.run(
            ["/usr/bin/cc", "-O2", "-std=c11", "-mmacosx-version-min=14.0",
             "-framework", "CoreGraphics", "-framework", "CoreFoundation",
             "-o", str(staging), str(source)],
            capture_output=True, timeout=120)
        if proc.returncode != 0 or not staging.exists():
            staging.unlink(missing_ok=True)
            return None
        os.chmod(staging, 0o755)
        staging.replace(target)
        return target
    except Exception:
        return None


def system_clicker(front_pid: Callable[[], int | None]) -> Clicker:
    return Clicker(front_pid=front_pid, hit_test=hit_test, post=post_click)


def centre(box: tuple[float, float, float, float]) -> Point:
    from desktop_operator.errors import OperatorError

    if not box:
        raise OperatorError("控件还没有位置信息（窗口可能被隐藏、最小化或不在当前桌面）", code="no_frame")
    return ((box[0] + box[2]) / 2.0, (box[1] + box[3]) / 2.0)


__all__ = ["INPUT_ROLES", "Clicker", "centre", "guard", "hit_test", "post_click", "post_drag", "post_scroll", "system_clicker"]
