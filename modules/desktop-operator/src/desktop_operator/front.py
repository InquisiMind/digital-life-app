"""谁在前台，怎么把应用提到前台、再把前台还回去。

这里不用 NSWorkspace 的查询：脚本进程不跑 run loop 时它给的是旧值（实测把微信激活后它仍报原来的应用）。
前台取窗口列表里最靠前的普通层窗口的属主，每次都是现值。
"""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from desktop_operator.errors import OperatorError


@dataclass(frozen=True)
class FrontApp:
    """某个时刻的前台应用。"""

    pid: int
    name: str


def normalize_windows(raw: Any) -> list[dict]:
    """把窗口服务器给的窗口列表转成普通字典。pyobjc 给的不是 list，键都是 kCGWindow 开头的长名字。"""
    out: list[dict] = []
    for window in raw if hasattr(raw, "__iter__") else ():
        if not hasattr(window, "get"):
            continue
        try:
            out.append(
                {
                    "id": int(window.get("kCGWindowNumber", 0)),
                    "pid": window.get("kCGWindowOwnerPID"),
                    "name": str(window.get("kCGWindowOwnerName") or ""),
                    "title": str(window.get("kCGWindowName") or ""),
                    "layer": int(window.get("kCGWindowLayer") or 0),
                    "alpha": float(window.get("kCGWindowAlpha") if window.get("kCGWindowAlpha") is not None else 1.0),
                    "onscreen": bool(window.get("kCGWindowIsOnscreen")),
                    "bounds": _bounds(window.get("kCGWindowBounds")),
                }
            )
        except (TypeError, ValueError):
            continue
    return out


def _bounds(raw: Any) -> tuple[float, float, float, float] | None:
    if not hasattr(raw, "get"):
        return None
    try:
        x, y = float(raw.get("X", 0)), float(raw.get("Y", 0))
        w, h = float(raw.get("Width", 0)), float(raw.get("Height", 0))
    except (TypeError, ValueError):
        return None
    return (x, y, x + w, y + h)


def frontmost(windows: list[dict]) -> FrontApp | None:
    """窗口列表的顺序就是前后顺序。取第一个普通层、不透明的窗口的属主。"""
    for window in windows:
        if window.get("layer", 0) != 0 or window.get("alpha", 1.0) <= 0:
            continue
        pid = window.get("pid")
        if pid is None:
            continue
        return FrontApp(int(pid), str(window.get("name") or ""))
    return None


def wait_until(predicate: Callable[[], Any], *, timeout_s: float, interval_s: float = 0.05,
               clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> float | None:
    """等条件成立，返回用了多久；超时返回 None。"""
    start = clock()
    while True:
        if predicate():
            return clock() - start
        if clock() - start >= timeout_s:
            return None
        sleep(interval_s)


class SystemFront:
    """真机上的前后台操作。"""

    def windows(self, *, all_windows: bool = False) -> list[dict]:
        import Quartz

        option = Quartz.kCGWindowListOptionAll if all_windows else Quartz.kCGWindowListOptionOnScreenOnly
        return normalize_windows(Quartz.CGWindowListCopyWindowInfo(option, Quartz.kCGNullWindowID))

    def current(self) -> FrontApp | None:
        return frontmost(self.windows())

    def activate(self, pid: int, *, timeout_s: float = 2.0) -> float | None:
        """把应用提到前台。激活是异步的，要轮询到它真的成了前台才算；返回用了多久，没成返回 None。"""
        self._request(pid)
        return wait_until(lambda: self._is_front(pid), timeout_s=timeout_s)

    def give_back(self, front: FrontApp, *, timeout_s: float = 2.0) -> bool:
        """把前台还给原来的应用。原来就是它时什么都不用做。"""
        if self._is_front(front.pid):
            return True
        self._request(front.pid)
        return wait_until(lambda: self._is_front(front.pid), timeout_s=timeout_s) is not None

    def _is_front(self, pid: int) -> bool:
        cur = self.current()
        return cur is not None and cur.pid == pid

    @staticmethod
    def _request(pid: int) -> None:
        """两条路一起走：无障碍的"置前"，和应用激活接口。后者在应用已经自认激活时不一定生效。"""
        import AppKit
        import ApplicationServices as AS

        AS.AXUIElementSetAttributeValue(AS.AXUIElementCreateApplication(pid), "AXFrontmost", True)
        run = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        if run is not None:
            run.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)


def process_pids(name: str) -> list[int]:
    """按进程名精确找（ps 的 comm 一列），返回 pid 列表。"""
    try:
        out = subprocess.run(["pgrep", "-x", name], capture_output=True, text=True, timeout=5, check=False).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise OperatorError(f"查进程失败：{exc}", code="process_error") from exc
    return [int(token) for token in out.split() if token.isdigit()]


def terminate(pid: int, *, timeout_s: float = 6.0) -> bool:
    """请应用正常退出（等同于按 ⌘Q），不强杀。它弹确认框时不强等，返回 False。"""
    import AppKit

    run = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
    if run is None:
        return True
    if not run.terminate():
        return False
    return wait_until(lambda: not _alive(pid), timeout_s=timeout_s, interval_s=0.2) is not None


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True
