"""目标窗口的解析与跟踪。

用 CGWindowList 找窗口、用 NSRunningApplication 找进程。只读，不激活、不置前。
"""

from __future__ import annotations

import logging
import time
from dataclasses import replace

from wechat_perception.errors import TargetError
from wechat_perception.types import Box, WindowTarget

logger = logging.getLogger(__name__)

WECHAT_BUNDLE_ID = "com.tencent.xinWeChat"
WECHAT_OWNER_NAMES = ("微信", "WeChat", "Weixin")


def _window_infos() -> list[dict]:
    import Quartz

    infos = Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionAll, Quartz.kCGNullWindowID)
    return [dict(w) for w in (infos or [])]


def _bounds(info: dict) -> Box | None:
    b = info.get("kCGWindowBounds")
    if not b:
        return None
    try:
        x, y = float(b.get("X", 0)), float(b.get("Y", 0))
        w, h = float(b.get("Width", 0)), float(b.get("Height", 0))
    except (TypeError, ValueError):
        return None
    if w <= 1 or h <= 1:
        return None
    return (x, y, x + w, y + h)


def _screen_scale(bounds: Box) -> float:
    """窗口中心所在屏幕的缩放比。AppKit 的屏幕坐标原点在左下，先换算成左上原点再判断。"""
    import AppKit

    screens = list(AppKit.NSScreen.screens() or [])
    if not screens:
        return 1.0
    primary_h = float(screens[0].frame().size.height)
    cx = (bounds[0] + bounds[2]) / 2.0
    cy = (bounds[1] + bounds[3]) / 2.0
    best = 1.0
    for screen in screens:
        frame = screen.frame()
        left = float(frame.origin.x)
        top = primary_h - (float(frame.origin.y) + float(frame.size.height))
        if left <= cx <= left + float(frame.size.width) and top <= cy <= top + float(frame.size.height):
            return float(screen.backingScaleFactor())
        best = max(best, float(screen.backingScaleFactor()))
    return best


def _running_pids(bundle_id: str) -> list[int]:
    import AppKit

    apps = AppKit.NSRunningApplication.runningApplicationsWithBundleIdentifier_(bundle_id) or []
    return [int(app.processIdentifier()) for app in apps if not app.isTerminated()]


def _bundle_id_of(pid: int) -> str:
    import AppKit

    app = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
    return str(app.bundleIdentifier() or "") if app is not None else ""


def resolve(
    *,
    bundle_id: str = WECHAT_BUNDLE_ID,
    owner_names: tuple[str, ...] = WECHAT_OWNER_NAMES,
) -> WindowTarget:
    """找到目标应用的主窗口。有多个时取在屏的、面积最大的那个。"""
    infos = _window_infos()
    pids = set(_running_pids(bundle_id))
    if not pids:
        # 按窗口归属名兜底：应用改了 bundle id 时仍能找到
        for info in infos:
            if str(info.get("kCGWindowOwnerName", "")) in owner_names:
                pids.add(int(info.get("kCGWindowOwnerPID", -1)))
    pids.discard(-1)
    if not pids:
        raise TargetError("没有找到正在运行的微信")

    candidates: list[tuple[dict, Box]] = []
    for info in infos:
        if int(info.get("kCGWindowOwnerPID", -1)) not in pids:
            continue
        if int(info.get("kCGWindowLayer", -1)) != 0:
            continue
        bounds = _bounds(info)
        if bounds is not None:
            candidates.append((info, bounds))
    if not candidates:
        raise TargetError("找到了微信进程，但它没有窗口（可能在别的桌面空间，或已被隐藏）")

    on_screen = [c for c in candidates if c[0].get("kCGWindowIsOnscreen")]
    pool = on_screen or candidates
    info, bounds = max(pool, key=lambda c: (c[1][2] - c[1][0]) * (c[1][3] - c[1][1]))
    pid = int(info.get("kCGWindowOwnerPID", -1))
    target = WindowTarget(
        pid=pid,
        bundle_id=_bundle_id_of(pid) or bundle_id,
        app_name=str(info.get("kCGWindowOwnerName", "")),
        window_id=int(info.get("kCGWindowNumber", -1)),
        title=str(info.get("kCGWindowName", "")),
        bounds=bounds,
        scale=_screen_scale(bounds),
        on_screen=bool(info.get("kCGWindowIsOnscreen")),
    )
    logger.debug("target resolved: pid=%s window=%s bounds=%s scale=%s", pid, target.window_id, bounds, target.scale)
    return target


def screen_locked() -> bool:
    """屏幕是否处于锁定状态。

    实测（macOS 26.4）：锁定后应用的无障碍树只剩窗口壳，界面内容不再暴露；截图仍能返回画面，但那是停住的。
    所以感知只在解锁状态下有效，无人值守时要把系统的自动锁定关掉。
    """
    import Quartz

    info = Quartz.CGSessionCopyCurrentDictionary() or {}
    return bool(info.get("CGSSessionScreenIsLocked", False))


def refresh(target: WindowTarget) -> WindowTarget:
    """按窗口编号重读位置、尺寸、可见性。窗口消失时抛 TargetError。"""
    import Quartz

    infos = Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionIncludingWindow, target.window_id)
    info = dict(infos[0]) if infos else {}
    bounds = _bounds(info)
    if not info or bounds is None:
        raise TargetError("微信主窗口已不可见（被关闭，或已最小化到程序坞）")
    scale = _screen_scale(bounds)
    return replace(
        target,
        bounds=bounds,
        scale=scale,
        on_screen=bool(info.get("kCGWindowIsOnscreen")),
        title=str(info.get("kCGWindowName", target.title)),
        resolved_at=time.time(),
    )
