"""SCContentSharingPicker 选屏授权（macOS 15/26 屏幕录制新模型）——编排面。

背景（2026-11-12 zhp 判案「屏幕录制你得想个新办法，类似 zcode 弹一个可拓展
的东西让你选」）：macOS 15/26 系统设置里「屏幕录制」开关对新 app 不可用，
新模型=系统级选屏面板，面板本身即授权。

架构（面板渲染两轮实证后的终态）：
- **面板必须由带 NSApplication 的进程承载**——faceless 引擎进程 present
  返回成功但无处渲染（zhp「你弹哪里去了」）→ 由 screen_presenter.py
  子进程承载（Accessory 模式无 Dock 图标），选完屏 1fps 持续落帧文件，
  PPID 守护父死自灭
- 本模块=编排：起/看承载进程 + 读帧文件。引擎对 SCStream 零依赖——
  流活在承载进程里，帧经 latest.png（原子落盘）过进程边界
- screenshot() 回退链：TCC 已授走 mss → 未授走本模块（见 driver.py）
"""
from __future__ import annotations

import logging
import os
import platform
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def available() -> bool:
    """macOS ≥14 + ScreenCaptureKit 绑定可 import（承载子进程用同解释器同绑定）。"""
    try:
        ver = int(platform.mac_ver()[0].split(".")[0] or 0)
    except Exception:
        return False
    if ver < 14:
        return False
    try:
        import ScreenCaptureKit  # noqa: F401
        return True
    except Exception:
        logger.debug("ScreenCaptureKit import failed", exc_info=True)
        return False


# ── 帧文件 / 状态 ────────────────────────────────────────────────────────────

_frames_dir: Path | None = None
_child: subprocess.Popen | None = None
_lock = threading.Lock()


def frames_dir() -> Path:
    """帧输出目录（系统级一处：流=一台显示器，与实例无关）。"""
    global _frames_dir
    if _frames_dir is None:
        try:
            from infrastructure.config import get_project_root

            base = Path(get_project_root()) / "var" / "computer" / "screen_stream"
        except Exception:
            base = Path("/tmp/digital-life-screen-stream")
        _frames_dir = base
        base.mkdir(parents=True, exist_ok=True)
    return _frames_dir


def _latest() -> Path:
    return frames_dir() / "latest.png"


def _fresh(age_s: float) -> bool:
    try:
        return time.time() - _latest().stat().st_mtime < age_s
    except OSError:
        return False


def stream_active() -> bool:
    """选屏流活着（最近 60s 内出过画）。"""
    return _fresh(60.0)


def presenting() -> bool:
    """面板在屏上待选择（承载进程活着且还没有出画）。"""
    with _lock:
        if _child is None or _child.poll() is not None:
            return False
    return not _fresh(15.0)


# ── 承载进程编排 ─────────────────────────────────────────────────────────────


def present_screen_picker() -> dict[str, Any]:
    """弹系统选屏面板（幂等）。面板由 screen_presenter 子进程承载。"""
    if stream_active():
        return {"presented": False, "stream_active": True}
    with _lock:
        global _child
        if _child is not None and _child.poll() is None:
            return {"presented": True, "stream_active": False, "already_presenting": True}
        if not available():
            raise RuntimeError("本系统不支持选屏面板（需 macOS 14+ 且带 ScreenCaptureKit 绑定）")
        presenter = Path(__file__).with_name("screen_presenter.py")
        _child = subprocess.Popen(
            [sys.executable, str(presenter),
             "--ppid", str(os.getpid()), "--out", str(frames_dir())],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True,
        )
    logger.info("sc picker: 承载进程已起（pid=%s），面板应已弹出", _child.pid)
    return {"presented": True, "stream_active": False}


# ── 截图取帧 ─────────────────────────────────────────────────────────────────


def capture_via_stream(out_path: Path, *, scale: float = 1.0,
                       auto_present: bool = True) -> dict[str, Any]:
    """取最新帧落 PNG（物理像素按 scale 归一到逻辑分辨率，与 mss 路同契约）。

    无画时（auto_present）起承载进程弹面板，并抛人类可执行的指引。
    """
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if not _fresh(15.0):
        if auto_present:
            present_screen_picker()
        state = ("面板已弹出——请在屏幕上出现的系统面板里选择「整个屏幕」，"
                 "选完约 1 秒出画，再调一次 computer_screenshot 即可。"
                 "若屏幕上没有面板或被取消，请告知人类：屏幕共享未授权，你看不了屏幕。")
        raise RuntimeError(state)
    shutil.copyfile(_latest(), out_path)
    from PIL import Image
    with Image.open(out_path) as im:
        img = im.convert("RGB")
        if scale > 1.01 and img.width > int(img.width / scale):
            img = img.resize((int(img.width / scale), int(img.height / scale)))
        img.save(str(out_path), format="PNG")
        w, h = img.size
    return {"path": str(out_path), "width": w, "height": h,
            "scale": scale, "normalized": True, "window_id": None, "via": "sc_picker"}
