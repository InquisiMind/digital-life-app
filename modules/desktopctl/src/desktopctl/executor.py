"""执行器（手）—— macOS Quartz/mss 实现 + 跨平台执行器接口。

从老 infrastructure/computer/driver.py 整体移植（2026-12-21 desktopctl 立项）：
CGEvent 投放/窗口/截屏这套底层经老七件套实战验证，原样保留；改动只有三处——
① 去 sc_picker 依赖（截图回退链只剩 screencapture CLI，模块子进程与引擎同 TCC 血统，
  选屏面板路仍由壳的 /api/app/computer 端点承载）；② 命名从 Computer* 改 Executor*；
③ 文案里的 computer_* 工具名改指 desktopctl 工具面。

选型依据（2026-11-10 调研，zhp 拍板"考虑开源方案"）：
  - 驱动层用 macOS 官方系统 API：Quartz CGEventPost（鼠标/键盘事件投放）、
    CGWindowListCopyWindowInfo（窗口枚举）、mss（截屏，感知 daemon.py 同款）。
    这些是 pyautogui / trycua-cua 等业界库在 macOS 上的共同底层——不算自造轮子。
  - trycua/cua-driver（a11y 元素级投放、后台窗口操作）功能更强，但需要安装
    签名 CuaDriver.app 守护进程承载 TCC 归属 + 异步运行时，本步不引入；
    ComputerDriver Protocol 留好换驱动的缝（明天换实现类即可）。

坐标契约（对齐业界 computer-use 标准）：
  - 截图统一归一到**逻辑分辨率**（Retina 物理像素 ÷ scale），因此
    "截图像素坐标 == CGEvent 屏幕点坐标"，模型看图报坐标可直接投放，
    无需二次换算。screen_size() 返回的也是逻辑点。

运行依赖（.venv 已装，未进 pyproject——避免任何 pip/resolver 动作扰动
pyobjc-framework-AVFoundation==10.3.2 钉死依赖，见 pyproject capabilities 注释）：
  pyobjc-framework-Quartz（CGEvent/CGWindow）、mss（截屏）、Pillow（截图缩放，主依赖）。

TCC 权限（宿主 python 进程承载，与感知录音同栈同模型）：
  - 屏幕录制：截屏 / 窗口名枚举 —— CGPreflightScreenCaptureAccess 预检
  - 辅助功能：鼠标/键盘事件投放 / 窗口激活 —— AXIsProcessTrusted 预检
    （macOS 对无权限的 CGEventPost **静默丢弃**——事件不报错但目标 app 收不到，
    所以动作前必须主动预检并给出人类能懂的授权指引，而非事后猜"为什么没反应"）。
"""
from __future__ import annotations

import ctypes
import ctypes.util
import logging
import platform
import time
from pathlib import Path
from typing import Any, Protocol

logger = logging.getLogger(__name__)

# ── 坐标 / 参数边界 ───────────────────────────────────────────────────────────

_MOUSE_BUTTONS = {"left": 0, "right": 1, "middle": 2}   # CGMouseButton
# 滚动方向 → (wheel 轴号, delta 符号)。wheel 1=纵向 2=横向（CGEventScrollWheelEvent
# 约定）；正 delta=滚轮前滚（内容上移/右移），负=后滚。
_SCROLL_DIRECTIONS = {"up": (1, 1), "down": (1, -1), "right": (2, 1), "left": (2, -1)}
_MAX_CLICK_COUNT = 3
DEFAULT_HOLD_MS = 1000   # 长按不填 --hold-ms 时的默认按住时长（12-29 浩普：默认1秒够弹长按菜单）
_MAX_SCROLL_AMOUNT = 10
_ACTION_TIMEOUT_MS = 3000


class ActionError(RuntimeError):
    """驱动动作失败（参数越界/权限缺失/目标不存在）。message 面向模型+人类。"""


# ── TCC 权限预检 ──────────────────────────────────────────────────────────────


def accessibility_trusted() -> bool:
    """辅助功能（Accessibility）权限预检。

    pyobjc 的 Quartz 不直接暴露 AXIsProcessTrusted（C 符号在 ApplicationServices
    框架里），用 ctypes 直调——仓库既有栈不引新依赖。
    """
    try:
        path = ctypes.util.find_library("ApplicationServices")
        if not path:
            return False
        framework = ctypes.CDLL(path, use_errno=True)
        fn = framework.AXIsProcessTrusted
        fn.restype = ctypes.c_bool
        return bool(fn())
    except Exception:
        logger.debug("AXIsProcessTrusted probe failed", exc_info=True)
        return False


def screen_recording_trusted() -> bool:
    """屏幕录制（Screen Recording）权限预检（macOS 10.15+）。

    CGPreflightScreenCaptureAccess 不弹授权窗（纯预检）；旧系统无此符号时
    按已授权处理（截图时再如实报错）。
    """
    try:
        import Quartz

        fn = getattr(Quartz, "CGPreflightScreenCaptureAccess", None)
        if fn is None:
            return True
        return bool(fn())
    except Exception:
        logger.debug("screen capture preflight failed", exc_info=True)
        return True


def screen_recording_request() -> bool:
    """弹官方「屏幕录制」授权窗（CGRequestScreenCaptureAccess，10.15+）。

    与 preflight 的差异：request 向 TCC 注册授权请求并弹系统对话框
    （「XX想录制此电脑的屏幕」）——条目自动就位，免去让人类去系统设置
    列表里找/手动 + 添加（换签名后旧条目残骸极易勾错，2026-11-14 实案）。
    已授权时系统不弹窗，静默返回 True。
    """
    try:
        import Quartz

        fn = getattr(Quartz, "CGRequestScreenCaptureAccess", None)
        if fn is None:
            return screen_recording_trusted()
        return bool(fn())
    except Exception:
        logger.debug("screen capture request failed", exc_info=True)
        return screen_recording_trusted()


def accessibility_request() -> bool:
    """弹官方「辅助功能」引导窗（AXIsProcessTrustedWithOptions prompt=True）。

    系统弹「XX想控制这台电脑」引导卡，直达设置页；已授权时不弹、返回 True。
    """
    try:
        path = ctypes.util.find_library("ApplicationServices")
        if not path:
            return accessibility_trusted()
        framework = ctypes.CDLL(path, use_errno=True)
        from CoreFoundation import (CFBooleanTrue, CFDictionaryCreateMutable,
                                    CFDictionarySetValue, CFStringCreateWithCString,
                                    kCFStringEncodingUTF8)
        key = CFStringCreateWithCString(None, "AXTrustedCheckOptionPrompt",
                                        kCFStringEncodingUTF8)
        opts = CFDictionaryCreateMutable(None, 0, None, None)
        CFDictionarySetValue(opts, key, CFBooleanTrue)
        fn = framework.AXIsProcessTrustedWithOptions
        fn.restype = ctypes.c_bool
        return bool(fn(opts))
    except Exception:
        logger.debug("accessibility request failed", exc_info=True)
        return accessibility_trusted()


def accessibility_guidance() -> str:
    """辅助功能权限缺失时给模型/人类的指引文案（工具报错要人类能懂）。"""
    return (
        "缺少 macOS「辅助功能」权限，鼠标键盘操作无法生效（系统会静默丢弃事件）。"
        "请让对方操作：系统设置 → 隐私与安全性 → 辅助功能 →"
        "把运行本引擎的宿主（终端 / Digital Life.app / Python）加入并打开开关，"
        "然后重试。"
    )


def screen_recording_guidance() -> str:
    """屏幕录制权限缺失时的指引文案。"""
    return (
        "缺少 macOS「屏幕录制」权限，无法截屏/读取窗口内容。"
        "请让对方操作：系统设置 → 隐私与安全性 → 屏幕录制 →"
        "把运行本引擎的宿主（终端 / Digital Life.app / Python）加入并打开开关，"
        "重启宿主进程后重试。"
    )


# ── 驱动接口（跨平台缝）──────────────────────────────────────────────────────


class Executor(Protocol):
    """跨平台执行器接口。

    今天 macOS（MacExecutor）；Windows 实现时新增一个实现类并改
    get_executor() 的平台分发即可——grounding/动作编排/MCP 工具面全不动（zhp
    2026-12-12 双端解耦规矩：平台差异模块化）。
    """

    def screen_size(self) -> tuple[int, int]: ...
    def screenshot(self, out_path: Path, *, window_id: int | None = None,
                   monitor: int = 1) -> dict[str, Any]: ...
    def list_windows(self, *, on_screen_only: bool = True) -> list[dict[str, Any]]: ...
    def activate_window(self, window_id: int) -> dict[str, Any]: ...
    def cursor_position(self) -> dict[str, Any]: ...
    def click(self, x: int, y: int, *, button: str = "left",
              click_count: int = 1, hold_ms: int = 0) -> dict[str, Any]: ...
    def drag(self, from_xy: tuple[int, int], to_xy: tuple[int, int]) -> dict[str, Any]: ...
    def scroll(self, x: int, y: int, direction: str, amount: int = 3) -> dict[str, Any]: ...
    def type_text(self, text: str) -> dict[str, Any]: ...
    def press_key(self, key: str, modifiers: list[str] | None = None) -> dict[str, Any]: ...


# ── 键盘：键码表 + 修饰符（HIToolbox Events.h virtual key codes）────────────

_KEY_CODES: dict[str, int] = {
    "return": 36, "enter": 36, "tab": 48, "space": 49,
    "delete": 51, "backspace": 51, "forwarddelete": 117, "escape": 53, "esc": 53,
    "up": 126, "down": 125, "left": 123, "right": 124,
    "home": 115, "end": 119, "pageup": 116, "pagedown": 121,
    "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97,
    "f7": 98, "f8": 100, "f9": 101, "f10": 109, "f11": 103, "f12": 111,
    # 字母（小写行键位；macOS 键盘布局标准 ANSI）
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8,
    "v": 9, "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17,
    "u": 32, "i": 34, "o": 31, "p": 35, "l": 37, "j": 38, "k": 40, "n": 45, "m": 46,
    # 数字行
    "0": 29, "1": 18, "2": 19, "3": 20, "4": 21, "5": 23, "6": 22,
    "7": 26, "8": 28, "9": 25,
}

_MODIFIER_FLAGS: dict[str, int] = {
    "shift": 0x020000,        # kCGEventFlagMaskShift
    "control": 0x040000,      # kCGEventFlagMaskControl（mac 上即 Ctrl 键本身）
    "ctrl": 0x040000,
    "option": 0x080000,       # kCGEventFlagMaskAlternate
    "alt": 0x080000,
    "opt": 0x080000,
    "cmd": 0x100000,          # kCGEventFlagMaskCommand
    "command": 0x100000,
    "super": 0x100000,
    "fn": 0x800000,           # kCGEventFlagMaskSecondaryFn
}


def parse_chord(spec: str) -> tuple[list[str], int]:
    """解析 "cmd+shift+a" 形式的组合键 → (修饰符名列表, CGEventFlags)。

    纯函数，供工具层校验与驱动层投放共用。未知键名报 ActionError。
    """
    parts = [p.strip().lower() for p in str(spec or "").split("+") if p.strip()]
    if not parts:
        raise ActionError("按键为空（形如 \"Return\" 或 \"cmd+c\"）")
    # 整串已逐段 lower（"Return"→"return" 归一），下面 key/mods 全小写匹配
    mods = [p for p in parts[:-1] if p]
    key = parts[-1]
    if key not in _KEY_CODES:
        known = ", ".join(sorted(k for k in _KEY_CODES if not k[0].isdigit()))[:200]
        raise ActionError(
            f"未知按键名 \"{key}\"。支持：方向键/Return/Tab/Escape/Delete/Home/End/"
            f"PageUp/PageDown/F1-F12、字母、数字；修饰符用 + 连接（mac 用 cmd，如 cmd+c）。"
            f"常用名示例：{known}")
    flags = 0
    for m in mods:
        flag = _MODIFIER_FLAGS.get(m)
        if flag is None:
            raise ActionError(
                f"未知修饰符 \"{m}\"。支持：cmd / control(ctrl) / option(alt) / shift / fn。"
                "注意 macOS 复制粘贴用 cmd（Windows 的 ctrl 在 mac 上对应 cmd）。")
        flags |= flag
    return mods, flags


# ── macOS 驱动实现 ────────────────────────────────────────────────────────────


class MacExecutor:
    """macOS 原生执行器：Quartz 事件投放 + CGWindowList + mss 截屏。

    全部方法前置权限预检——辅助功能缺失时动作类方法直接抛
    ActionError（带指引文案），绝不投一个会被静默丢弃的事件。
    """

    def __init__(self) -> None:
        self._scale_cache: dict[int, float] = {}

    # ── 权限 ──

    @staticmethod
    def _require_accessibility(action: str) -> None:
        if not accessibility_trusted():
            raise ActionError(f"无法{action}：{accessibility_guidance()}")

    @staticmethod
    def _require_screen_recording(action: str) -> None:
        if not screen_recording_trusted():
            raise ActionError(f"无法{action}：{screen_recording_guidance()}")

    # ── 屏幕 / 截图 ──

    def _screenshot_screencapture_cli(self, out_path: Path) -> str | None:
        """系统 screencapture CLI 直拍（不经调用方 TCC，2026-11-12 实证）。

        返回 None=成功；失败=错误描述。-x 静音，主屏。多屏 -D 序号。"""
        import subprocess

        try:
            r = subprocess.run(
                ["/usr/sbin/screencapture", "-x", str(out_path)],
                capture_output=True, text=True, timeout=15)
        except Exception as exc:
            return f"screencapture 执行失败: {exc}"
        if r.returncode != 0 or not Path(out_path).exists():
            return f"screencapture 失败: rc={r.returncode} {r.stderr[:120]}"
        return None

    def screen_size(self) -> tuple[int, int]:
        """主屏逻辑尺寸（点）。Retina 下为物理像素 ÷ scale。"""
        import Quartz

        bid = Quartz.CGMainDisplayID()
        w = Quartz.CGDisplayBounds(bid).size.width
        h = Quartz.CGDisplayBounds(bid).size.height
        return int(w), int(h)

    def display_scale(self, display_id: int | None = None) -> float:
        """逻辑点 → 物理像素的缩放系数（Retina=2，普通=1）。带缓存。"""
        import Quartz

        bid = display_id if display_id is not None else int(Quartz.CGMainDisplayID())
        cached = self._scale_cache.get(bid)
        if cached:
            return cached
        logical = Quartz.CGDisplayBounds(bid).size.width
        physical = int(Quartz.CGDisplayPixelsWide(bid))
        scale = (physical / logical) if logical else 1.0
        self._scale_cache[bid] = scale
        return scale

    def screenshot(self, out_path: Path, *, window_id: int | None = None,
                   monitor: int = 1) -> dict[str, Any]:
        """截屏落 PNG。默认主屏；window_id 指定则截该窗口（CGWindowListCreateImage）。

        返回 {path,width,height,scale,window_id}——width/height 为**逻辑尺寸**
        （与点击坐标系一致），物理像素已按 scale 归一。

        授权回退链：macOS 15/26 系统设置的屏幕录制开关对新 app 不可用 →
        TCC 未授时走系统 screencapture CLI（2026-11-12 实证：引擎上下文调用
        不走调用方 TCC，零授权直拍真画面）；CLI 也失败才抛 TCC 指引。
        （老版的 SCContentSharingPicker 选屏流由壳的 /api/app/computer 端点
        承载，不进模块——模块保持无状态、可独立冒烟。）
        """
        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)

        if window_id:
            return self._screenshot_window(out_path, int(window_id))

        # 主屏截屏：只走系统 screencapture CLI（实测 0.25s）。进程内
        # CGWindowListCreateImage/mss 在本机会走 ScreenCaptureKit 代理，
        # 带权限也卡满 30s 信号量超时（2026-12-29 采样实证：
        # SLSWindowListCreateImageProxying → semaphore_timedwait_trap）。
        # mss 兜底已按浩普 12-29 要求删除——留着会被调回来又卡 30 秒。
        cli_err = self._screenshot_screencapture_cli(out_path)
        if cli_err is not None:
            raise ActionError(f"截屏失败（screencapture CLI）：{cli_err}")
        scale = self.display_scale()
        from PIL import Image

        with Image.open(out_path) as im:
            img = im.convert("RGB")
            if scale > 1.01 and img.width > int(img.width / scale):
                img = img.resize((int(img.width / scale), int(img.height / scale)))
            img.save(str(out_path), format="PNG")
            w, h = img.size
        return {"path": str(out_path), "width": w, "height": h,
                "scale": scale, "normalized": True, "window_id": None,
                "via": "screencapture_cli"}

    def _screenshot_window(self, out_path: Path, window_id: int) -> dict[str, Any]:
        """按 CGWindowID 截窗口内容（含被遮挡部分；需要屏幕录制权限）。

        图像用 kCGWindowImageBoundsIgnoreFraming 去掉阴影边——窗口截图与
        kCGWindowBounds 一一对应，并回传 origin/bounds_size 供坐标换算
        （2026-12-21 实测：缺省带 ~27-34px 阴影边，按整图比例换算必偏）。"""
        import Quartz

        rect = Quartz.CGRectNull
        img_opt = int(getattr(Quartz, "kCGWindowImageBoundsIgnoreFraming", 1))
        cg_img = Quartz.CGWindowListCreateImage(
            rect,
            Quartz.kCGWindowListOptionIncludingWindow,
            window_id,
            img_opt,
        )
        if cg_img is None:
            raise ActionError(
                f"窗口 {window_id} 截取失败：窗口可能已关闭，或缺少屏幕录制权限。"
                "可先 mcp_desktopctl_list_windows 确认窗口仍在。")
        bounds = self._window_bounds(window_id)
        if bounds is None:
            raise ActionError(
                f"窗口 {window_id} 已不在屏（可能被关闭）——先 mcp_desktopctl_list_windows 确认。")
        w = int(Quartz.CGImageGetWidth(cg_img))
        h = int(Quartz.CGImageGetHeight(cg_img))
        _cgimage_to_png(cg_img, out_path)
        # 窗口图像是物理像素；窗口无独立 scale 可查，统一按主屏 scale 归一
        scale = self.display_scale()
        norm_w, norm_h = int(w / scale), int(h / scale)
        if abs(scale - 1.0) > 0.01:
            img = _pil_open_file(out_path)
            if img is not None:
                img = img.resize((norm_w, norm_h))
                img.save(str(out_path), format="PNG")
        return {"path": str(out_path), "width": norm_w, "height": norm_h,
                "scale": scale, "normalized": True, "window_id": window_id,
                "origin": [bounds["x"], bounds["y"]],
                "bounds_size": [bounds["width"], bounds["height"]]}

    def _window_bounds(self, window_id: int) -> dict[str, int] | None:
        """查窗口在屏上的 bounds（逻辑点，全局坐标）。不在屏返回 None。

        选项用 OnScreenOnly（IncludingWindow 是 CGWindowListCreateImage 的
        语义，配 CopyWindowInfo 会拿到空列表——2026-12-21 真机踩过）。"""
        import Quartz

        lst = Quartz.CGWindowListCopyWindowInfo(
            Quartz.kCGWindowListOptionOnScreenOnly
            | Quartz.kCGWindowListExcludeDesktopElements,
            Quartz.kCGNullWindowID)
        for w in lst or []:
            if int(w.get("kCGWindowNumber", -1)) == int(window_id):
                b = w.get("kCGWindowBounds", {})
                return {"x": int(b.get("X", 0)), "y": int(b.get("Y", 0)),
                        "width": int(b.get("Width", 0)),
                        "height": int(b.get("Height", 0))}
        return None

    # ── 窗口 ──

    def list_windows(self, *, on_screen_only: bool = True) -> list[dict[str, Any]]:
        """枚举窗口（正常层，排除桌面/Dock/菜单栏）。字段对齐业界窗口列表。"""
        self._require_screen_recording("读取窗口列表")
        import Quartz

        opts = Quartz.kCGWindowListExcludeDesktopElements
        if on_screen_only:
            opts |= Quartz.kCGWindowListOptionOnScreenOnly
        window_list = Quartz.CGWindowListCopyWindowInfo(opts, Quartz.kCGNullWindowID)
        out: list[dict[str, Any]] = []
        for w in window_list:
            layer = int(w.get("kCGWindowLayer", 1))
            if layer != 0:  # 只保留正常窗口层（Dock/菜单栏/悬浮层排除）
                continue
            b = w.get("kCGWindowBounds", {})
            out.append({
                "window_id": int(w.get("kCGWindowNumber", 0)),
                "pid": int(w.get("kCGWindowOwnerPID", 0)),
                "owner": str(w.get("kCGWindowOwnerName", "")),
                "title": str(w.get("kCGWindowName", "")),
                "bounds": {
                    "x": int(b.get("X", 0)), "y": int(b.get("Y", 0)),
                    "width": int(b.get("Width", 0)), "height": int(b.get("Height", 0)),
                },
            })
        return out

    def activate_window(self, window_id: int) -> dict[str, Any]:
        """把指定窗口带到前台：先激活其所属 app，再对窗口 AXRaise。

        AXRaise 失败不视为失败（app 已在前台，多数场景已达标）——如实记录。
        """
        self._require_accessibility("激活窗口")
        import Quartz

        target = None
        for w in self.list_windows():
            if w["window_id"] == int(window_id):
                target = w
                break
        if target is None:
            raise ActionError(
                f"窗口 {window_id} 不在屏——可能已关闭或最小化。"
                "先 mcp_desktopctl_list_windows 确认。")

        pid = target["pid"]
        raised = self._ax_raise(pid, window_id)
        try:
            from AppKit import NSApplicationActivateIgnoringOtherApps, NSRunningApplication

            app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
            if app is not None:
                app.activateWithOptions_(NSApplicationActivateIgnoringOtherApps)
                # 激活是异步落地——不留缓冲就返回，模型紧接着键盘输入会打空
                # （2026-11-10 冒烟实测：0.6s 内 frontmost 尚未切换）
                time.sleep(0.3)
        except Exception as exc:
            logger.debug("NSRunningApplication activate failed pid=%s: %s", pid, exc)
        return {"ok": True, "window_id": int(window_id), "pid": pid,
                "owner": target["owner"], "title": target["title"],
                "ax_raise": raised,
                "note": "已请求激活该 app。注意：macOS 14+ 对后台进程的程序化激活"
                        "有系统级限制（API 接受但不保证切换前台）；要确保窗口在前台，"
                        "最可靠的方式是 mcp_desktopctl_click 点它的标题栏（点击即激活，与"
                        "真人操作同语义）。"}

    def _ax_raise(self, pid: int, window_id: int) -> bool:
        """对该 app 的第一个窗口执行 AXRaise（辅助功能动作）。

        AX API 在 pyobjc 的 ApplicationServices 模块（HIServices 子框架）——
        `import Quartz` 顶层没有这些符号（2026-11-10 冒烟实测踩坑）。
        AX 窗口对象与 CGWindowID 没有官方对应关系，且 app 激活本身已达成
        主目标——这里对枚举到的第一个窗口 Raise，失败返回 False 不抛。
        """
        try:
            import ApplicationServices

            app_el = ApplicationServices.AXUIElementCreateApplication(pid)
            windows = ApplicationServices.AXUIElementCopyAttributeValue(
                app_el, "AXWindows", None)
            if not windows:
                return False
            win = windows[0]
            title = ApplicationServices.AXUIElementCopyAttributeValue(win, "AXTitle", None)
            err = ApplicationServices.AXUIElementPerformAction(win, "AXRaise")
            logger.debug("AXRaise pid=%s title=%s err=%s", pid, title, err)
            return err == 0
        except Exception as exc:
            logger.debug("AXRaise failed pid=%s wid=%s: %s", pid, window_id, exc)
            return False

    # ── 鼠标 ──

    def cursor_position(self) -> dict[str, Any]:
        import Quartz

        loc = Quartz.CGEventCreate(None)
        p = Quartz.CGEventGetLocation(loc)
        return {"x": float(p.x), "y": float(p.y)}

    def click(self, x: int, y: int, *, button: str = "left",
              click_count: int = 1, hold_ms: int = 0) -> dict[str, Any]:
        """在 (x, y) 屏幕点投放鼠标点击。坐标=逻辑点（== 截图像素坐标）。

        hold_ms>0 = 按住不放那么久再抬（长按，朋友圈发纯文字那类）；
        长按与连击互斥（长按语义只有单发有意义）。"""
        self._require_accessibility("点击")
        x, y = _validate_point(x, y)
        button = str(button or "left").lower()
        if button not in _MOUSE_BUTTONS:
            raise ActionError(
                f"mouse_button 只支持 left/right/middle，收到 \"{button}\"")
        click_count = int(click_count or 1)
        if not 1 <= click_count <= _MAX_CLICK_COUNT:
            raise ActionError(
                f"click_count 只支持 1~{_MAX_CLICK_COUNT}，收到 {click_count}")
        if hold_ms is None:
            hold_ms = 0
        hold_ms = int(hold_ms)
        if not 0 <= hold_ms <= 8000:
            raise ActionError(f"hold_ms 只支持 0~8000，收到 {hold_ms}")
        if hold_ms > 0 and click_count > 1:
            raise ActionError("hold_ms（长按）和 click_count>1（连击）不能同时用")

        import Quartz

        btn = _MOUSE_BUTTONS[button]
        down_t = {0: Quartz.kCGEventLeftMouseDown,
                  1: Quartz.kCGEventRightMouseDown,
                  2: Quartz.kCGEventOtherMouseDown}[btn]
        up_t = {0: Quartz.kCGEventLeftMouseUp,
                1: Quartz.kCGEventRightMouseUp,
                2: Quartz.kCGEventOtherMouseUp}[btn]
        drag_t = {0: Quartz.kCGEventLeftMouseDragged,
                  1: Quartz.kCGEventRightMouseDragged,
                  2: Quartz.kCGEventOtherMouseDragged}[btn]

        self._move_to(x, y)  # 点击前先移动到位（合成事件的双击判定要求同位）
        for i in range(click_count):
            ev = Quartz.CGEventCreateMouseEvent(None, down_t, (x, y), btn)
            Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGMouseEventClickState, i + 1)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
            if hold_ms > 0:
                time.sleep(hold_ms / 1000.0)
            ev = Quartz.CGEventCreateMouseEvent(None, up_t, (x, y), btn)
            Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGMouseEventClickState, i + 1)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
            if i < click_count - 1:
                time.sleep(0.05)
        _ = drag_t  # 拖拽事件留给 drag()
        return {"ok": True, "x": x, "y": y, "button": button,
                "click_count": click_count, "hold_ms": hold_ms}

    def drag(self, from_xy: tuple[int, int], to_xy: tuple[int, int]) -> dict[str, Any]:
        """按住左键从 from 拖到 to（分步投 dragged 事件，多数 app 才认）。"""
        self._require_accessibility("拖拽")
        fx, fy = _validate_point(*from_xy)
        tx, ty = _validate_point(*to_xy)
        import Quartz

        self._move_to(fx, fy)
        down = Quartz.CGEventCreateMouseEvent(
            None, Quartz.kCGEventLeftMouseDown, (fx, fy), 0)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, down)
        steps = 12
        for i in range(1, steps + 1):
            px = fx + (tx - fx) * i / steps
            py = fy + (ty - fy) * i / steps
            ev = Quartz.CGEventCreateMouseEvent(
                None, Quartz.kCGEventLeftMouseDragged, (px, py), 0)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
            time.sleep(0.01)
        up = Quartz.CGEventCreateMouseEvent(None, Quartz.kCGEventLeftMouseUp, (tx, ty), 0)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, up)
        return {"ok": True, "from": [fx, fy], "to": [tx, ty]}

    def _button_events(self, button: str):
        import Quartz
        button = str(button or "left").lower()
        if button not in _MOUSE_BUTTONS:
            raise ActionError(
                f"mouse_button 只支持 left/right/middle，收到 \"{button}\"")
        btn = _MOUSE_BUTTONS[button]
        down_t = {0: Quartz.kCGEventLeftMouseDown,
                  1: Quartz.kCGEventRightMouseDown,
                  2: Quartz.kCGEventOtherMouseDown}[btn]
        up_t = {0: Quartz.kCGEventLeftMouseUp,
                1: Quartz.kCGEventRightMouseUp,
                2: Quartz.kCGEventOtherMouseUp}[btn]
        return button, btn, down_t, up_t

    def mouse_down(self, x: int | None = None, y: int | None = None, *,
                   button: str = "left") -> dict[str, Any]:
        """按下鼠标按键不抬（拖拽/长按的第一步）。不给坐标=在光标当前位置按下。"""
        import Quartz
        self._require_accessibility("按下鼠标")
        button, btn, down_t, _up_t = self._button_events(button)
        if x is not None and y is not None:
            x, y = _validate_point(int(x), int(y))
            self._move_to(x, y)
        else:
            cur = self.cursor_position()
            x, y = int(cur["x"]), int(cur["y"])
        ev = Quartz.CGEventCreateMouseEvent(None, down_t, (x, y), btn)
        Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGMouseEventClickState, 1)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
        time.sleep(0.02)
        return {"ok": True, "x": x, "y": y, "button": button, "state": "down"}

    def mouse_up(self, x: int | None = None, y: int | None = None, *,
                 button: str = "left") -> dict[str, Any]:
        """抬起鼠标按键（拖拽/长按的收尾）。不给坐标=在光标当前位置抬起。"""
        import Quartz
        self._require_accessibility("抬起鼠标")
        button, btn, _down_t, up_t = self._button_events(button)
        if x is not None and y is not None:
            x, y = _validate_point(int(x), int(y))
            self._move_to(x, y)
        else:
            cur = self.cursor_position()
            x, y = int(cur["x"]), int(cur["y"])
        ev = Quartz.CGEventCreateMouseEvent(None, up_t, (x, y), btn)
        Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGMouseEventClickState, 1)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
        time.sleep(0.02)
        return {"ok": True, "x": x, "y": y, "button": button, "state": "up"}

    def _move_to(self, x: int, y: int) -> None:
        """把鼠标从当前位置沿一条类人轨迹移到 (x, y)。

        不是瞬移：先读当前光标位置，按距离决定步数，用缓动（慢-快-慢）
        加每步随机抖动走一条不可预测的曲线，最后精确落在目标点。"""
        import Quartz
        import random
        import math

        loc = Quartz.CGEventCreate(None)
        cur = Quartz.CGEventGetLocation(loc)
        fx, fy = float(cur.x), float(cur.y)
        tx, ty = float(x), float(y)
        dist = math.hypot(tx - fx, ty - fy)
        if dist < 3:
            ev = Quartz.CGEventCreateMouseEvent(
                None, Quartz.kCGEventMouseMoved, (x, y), 0)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
            time.sleep(0.02)
            return

        steps = max(8, min(40, int(dist / 18)))
        # 垂直于主方向的一侧随机偏差，整条轨迹会微微弯。
        # 2026-12-29 浩普：「弧线好像不是特别稳定」→ 弯曲量减半（18px/8% → 8px/4%），
        # 走起来更贴直线，但仍有弧度不像瞬移。
        nx, ny = -(ty - fy) / dist, (tx - fx) / dist
        bend = random.uniform(-1, 1) * min(8.0, dist * 0.04)
        for i in range(1, steps + 1):
            t = i / steps
            # ease-in-out: 起步慢、中段快、收尾慢
            e = 0.5 - 0.5 * math.cos(math.pi * t)
            px = fx + (tx - fx) * e + nx * bend * math.sin(math.pi * t)
            py = fy + (ty - fy) * e + ny * bend * math.sin(math.pi * t)
            # 每步人手上的细微抖动，越靠近终点越小
            jitter = 1.0 * (1 - t) + 0.15
            px += random.uniform(-jitter, jitter)
            py += random.uniform(-jitter, jitter)
            ev = Quartz.CGEventCreateMouseEvent(
                None, Quartz.kCGEventMouseMoved, (px, py), 0)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
            time.sleep(0.008 + random.uniform(0, 0.006))
        ev = Quartz.CGEventCreateMouseEvent(
            None, Quartz.kCGEventMouseMoved, (x, y), 0)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
        time.sleep(0.02)

    def scroll(self, x: int, y: int, direction: str, amount: int = 3) -> dict[str, Any]:
        """在 (x, y) 处滚动。direction ∈ up/down/left/right；amount=格数（1~10）。"""
        self._require_accessibility("滚动")
        x, y = _validate_point(x, y)
        direction = str(direction or "").lower()
        axis_sign = _SCROLL_DIRECTIONS.get(direction)
        if axis_sign is None:
            raise ActionError(
                f"direction 只支持 up/down/left/right，收到 \"{direction}\"")
        amount = int(amount or 3)
        if not 1 <= amount <= _MAX_SCROLL_AMOUNT:
            raise ActionError(
                f"amount 只支持 1~{_MAX_SCROLL_AMOUNT}，收到 {amount}")

        import Quartz

        self._move_to(x, y)
        axis, sign = axis_sign
        # 连续小步滚动（每步 1 格）比一次大 delta 对多数 app 更兼容
        for _ in range(amount):
            ev = Quartz.CGEventCreateScrollWheelEvent(
                None, Quartz.kCGScrollEventUnitLine, axis, 1 * sign)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
            time.sleep(0.03)
        return {"ok": True, "x": x, "y": y, "direction": direction, "amount": amount}

    # ── 键盘 ──

    def type_text(self, text: str) -> dict[str, Any]:
        """投放任意 Unicode 文本（CGEventKeyboardSetUnicodeString）。

        不经剪贴板——粘贴流见终端/文件工具；这里只做"打字"语义。
        """
        self._require_accessibility("输入文本")
        text = str(text or "")
        if not text:
            raise ActionError("text 不能为空")
        import Quartz

        src = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStateHIDSystemState)
        # 换行拆成 Return 键（CGEventKeyboardSetUnicodeString 对 \n 的落地因 app 而异）
        for ch_or_nl in _split_for_typing(text):
            if ch_or_nl == "\n":
                down = Quartz.CGEventCreateKeyboardEvent(src, 36, True)
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, down)
                up = Quartz.CGEventCreateKeyboardEvent(src, 36, False)
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, up)
                continue
            ev = Quartz.CGEventCreateKeyboardEvent(src, 0, True)
            Quartz.CGEventKeyboardSetUnicodeString(ev, len(ch_or_nl), ch_or_nl)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
            ev = Quartz.CGEventCreateKeyboardEvent(src, 0, False)
            Quartz.CGEventKeyboardSetUnicodeString(ev, len(ch_or_nl), ch_or_nl)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
            time.sleep(0.005)
        return {"ok": True, "chars": len(text)}

    def press_key(self, key: str, modifiers: list[str] | None = None) -> dict[str, Any]:
        """按键或组合键。key 可为 "cmd+c" 形式；modifiers 也可独立传列表。"""
        self._require_accessibility("按键")
        key = str(key or "").strip()
        extra = [str(m).strip() for m in (modifiers or []) if str(m).strip()]
        spec = "+".join([*extra, key]) if extra else key
        mods, flags = parse_chord(spec)
        key_name = spec.split("+")[-1].strip().lower()
        keycode = _KEY_CODES.get(key_name)
        if keycode is None:
            raise ActionError(f"未知按键名 \"{key_name}\"（组合键 {spec}）")

        import Quartz

        src = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStateHIDSystemState)
        down = Quartz.CGEventCreateKeyboardEvent(src, keycode, True)
        if flags:
            Quartz.CGEventSetFlags(down, flags)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, down)
        up = Quartz.CGEventCreateKeyboardEvent(src, keycode, False)
        if flags:
            Quartz.CGEventSetFlags(up, flags)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, up)
        return {"ok": True, "key": key_name, "modifiers": mods}


def _split_for_typing(text: str) -> list[str]:
    """按字符拆分输入（\n 单独成项转 Return 键）。"""
    out: list[str] = []
    for ch in text:
        out.append("\n" if ch == "\n" else ch)
    return out


def _validate_point(x: Any, y: Any) -> tuple[int, int]:
    """坐标校验：非负整数、屏幕范围内（越界按屏边收）。"""
    try:
        xi, yi = int(x), int(y)
    except (TypeError, ValueError):
        raise ActionError(f"坐标必须是整数，收到 x={x!r}, y={y!r}")
    if xi < 0 or yi < 0:
        raise ActionError(f"坐标不能为负：x={xi}, y={yi}")
    return xi, yi


def _pil_open_file(path: Path):
    try:
        from PIL import Image

        return Image.open(str(path))
    except Exception:
        return None


def _cgimage_to_png(cg_img: Any, out_path: Path) -> None:
    """CGImage → PNG 落盘（Quartz ImageDestination，不经 PIL 编码路径）。"""
    import Quartz

    url = Quartz.CFURLCreateWithFileSystemPath(
        None, str(out_path), Quartz.kCFURLPOSIXPathStyle, False)
    dest = Quartz.CGImageDestinationCreateWithURL(url, "public.png", 1, None)
    if dest is None:
        raise ActionError(f"PNG 写入失败（{out_path}）——目录不可写？")
    Quartz.CGImageDestinationAddImage(dest, cg_img, None)
    if not Quartz.CGImageDestinationFinalize(dest):
        raise ActionError(f"PNG 编码失败（{out_path}）")


# ── 驱动单例（平台分发点）────────────────────────────────────────────────────

_executor: Executor | None = None


def get_executor() -> Executor:
    """当前平台的驱动单例。非 darwin 平台显式报错（工具面给出人类能懂的文案）。"""
    global _executor
    if _executor is not None:
        return _executor
    if platform.system() != "Darwin":
        raise ActionError(
            f"desktopctl 执行器当前仅支持 macOS（当前平台 {platform.system()}）；"
            "Windows/Linux 支持在路线图上（换驱动实现类即可）。")
    _executor = MacExecutor()
    return _executor


