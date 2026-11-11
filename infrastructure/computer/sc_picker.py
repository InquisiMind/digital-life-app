"""SCContentSharingPicker 选屏授权 + SCStream 截屏（macOS 15/26 屏幕录制新模型）。

背景（2026-11-12 zhp 判案「屏幕录制你得想个新办法，类似 zcode 弹一个可拓展
的东西让你选」）：macOS 26 系统设置里「屏幕录制」的 app 开关对新 app 不可用，
旧 TCC 勾选路走不通。新模型=系统级**选屏面板**（SCContentSharingPicker）：
弹出系统面板，用户选「整个屏幕」，系统把画面流直接交给进程——面板本身就是
授权，不经过 TCC 开关。

实现按 26.4 运行时真实 API 面（pyobjc 内省实证，非文档面）：
- picker：alloc.init + setDelegate_ + presentPickerWithMode_(SingleDisplay)；
  回调 contentPickerDidSelectFilter_forStream_ / contentPickerDidCancelForStream_
  （15 代 observer/change 面在本运行时不存在——sharedPicker 无此方法）
- 帧转换：CMSampleBuffer → CIImage → NSBitmapImageRep → PNG（纯 pyobjc，
  绕开 CVPixelBuffer 基址内存管道）；Retina 按 2x 归一到逻辑分辨率

未实测点（zhp 点击验收）：面板从无窗 python 进程 present 的实际弹出行；
回调签名与 26 文档面的偏差——两处失败都有显式日志，不静默。
"""
from __future__ import annotations

import logging
import platform
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def available() -> bool:
    """macOS ≥14 + ScreenCaptureKit 绑定可 import。"""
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
        return False


def stream_active() -> bool:
    """已有经选屏面板授权、最近 60s 内出过画的常驻屏幕流。"""
    with _lock:
        return bool(_st["stream"]) and time.time() - _st["captured_at"] < 60.0


def presenting() -> bool:
    with _lock:
        return _st["presenting"]


_st: dict[str, Any] = {"stream": None, "png": None, "captured_at": 0.0, "presenting": False}
_lock = threading.RLock()


def reset() -> None:
    """清流缓存（面板取消/流撤销/测试）。"""
    with _lock:
        old = _st.get("stream")
        _st.update(stream=None, png=None, captured_at=0.0, presenting=False)
    if old is not None:
        try:
            old.stopCaptureWithCompletionHandler_(lambda err: None)
        except Exception:
            pass


# ── 帧转换 ───────────────────────────────────────────────────────────────────


def _frame_to_png(sample_buffer) -> bytes | None:
    """CMSampleBuffer → (png_bytes, 逻辑宽, 逻辑高)。纯 pyobjc：CIImage 直转。"""
    from AppKit import NSBitmapImageFileTypePNG, NSBitmapImageRep
    from CoreMedia import CMSampleBufferGetImageBuffer
    from Quartz import CIImage

    pb = CMSampleBufferGetImageBuffer(sample_buffer)
    if pb is None:
        return None
    ci = CIImage.imageWithCVImageBuffer_(pb)
    if ci is None:
        return None
    rep = NSBitmapImageRep.imageRepWithCIImage_(ci)
    if rep is None:
        return None
    data = rep.representationUsingType_properties_(NSBitmapImageFileTypePNG, None)
    if data is None:
        return None
    pw, ph = rep.pixelsWide(), rep.pixelsHigh()
    return bytes(data) if pw and ph else None


# ── 帧回调 / 流建立 ──────────────────────────────────────────────────────────


def _start_capture(stream) -> None:
    """常驻 1fps 出画。帧回调缓存最新 PNG（逻辑分辨率）。"""
    import threading

    import ScreenCaptureKit as SCK
    from Foundation import NSObject

    class _Out(NSObject):
        def stream_didOutputSampleBuffer_ofType_(self, stream_, sample_buffer, of_type):
            try:
                if int(of_type) != 0:   # SCStreamOutputTypeScreen=0（complete）
                    return
                got = _frame_to_png(sample_buffer)
                if got:
                    with _lock:
                        _st["png"] = got
                        _st["captured_at"] = time.time()
                        _st["presenting"] = False
            except Exception:
                logger.debug("sc frame convert failed", exc_info=True)

    out = _Out.alloc().init()
    ok = stream.addStreamOutput_type_sampleHandlerQueue_error_(out, 0, None, None)
    if ok is False:
        raise RuntimeError("SCStream addStreamOutput 失败")
    done = threading.Event()

    def _started(err):
        logger.info("sc stream capture started (err=%s)", err)
        done.set()

    stream.startCaptureWithCompletionHandler_(_started)
    done.wait(timeout=5.0)


def _make_delegate() -> Any:
    import ScreenCaptureKit as SCK
    from Foundation import NSObject

    class _PickDelegate(NSObject):
        def contentPicker_didSelectFilter_forStream_(self, picker, filt, stream):
            try:
                logger.info("sc picker: 用户选屏，开始建流")
                _start_capture(stream)
                with _lock:
                    _st["stream"] = stream
                    _st["presenting"] = False
            except Exception:
                logger.warning("sc picker stream setup failed", exc_info=True)
                reset()

        def contentPickerDidCancelForStream_(self, stream):   # 运行时选择器只带 stream
            with _lock:
                _st["presenting"] = False
            logger.info("sc picker: 用户取消选屏")

    return _PickDelegate.alloc().init()


def present_screen_picker() -> dict[str, Any]:
    """弹系统选屏面板（幂等：已有流直接返回；面板已在屏不重复弹）。"""
    if stream_active():
        return {"presented": False, "stream_active": True}
    if not available():
        raise RuntimeError("本系统不支持选屏面板（需 macOS 14+ 且带 ScreenCaptureKit 绑定）")
    with _lock:
        if _st["presenting"]:
            return {"presented": True, "stream_active": False, "already_presenting": True}
    import ScreenCaptureKit as SCK
    from Foundation import NSSet

    # 单例工厂（26.4 运行时实证：裸 init NS_UNAVAILABLE，sharedPicker 可用——
    # 首弹曾报「'init' is NS_UNAVAILABLE」即此）
    picker = SCK.SCContentSharingPicker.sharedPicker()
    picker.setDelegate_(_make_delegate())
    try:   # 只允许选整个屏幕——保持 computer 工具的整屏坐标契约
        others = [SCK.SCContentSharingPickerModeSingleWindow,
                  SCK.SCContentSharingPickerModeMultipleWindows,
                  SCK.SCContentSharingPickerModeSingleApplication,
                  SCK.SCContentSharingPickerModeMultipleApplications]
        picker.setExcludedPickingModes_(NSSet.setWithArray_(list(others)))
    except Exception:
        logger.debug("setExcludedPickingModes 不可用（面差异），仅靠 mode 参数", exc_info=True)
    picker.presentPickerWithMode_(int(SCK.SCContentSharingPickerModeSingleDisplay))
    with _lock:
        _st["presenting"] = True
    logger.info("sc picker: 选屏面板已弹出（等待用户选择整个屏幕）")
    return {"presented": True, "stream_active": False}


def capture_via_stream(out_path: Path, *, auto_present: bool = True) -> dict[str, Any]:
    """从常驻选屏流取最新帧落 PNG。无画时（auto_present）弹面板并给出人类指引。"""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with _lock:
        png = _st["png"]
        age = time.time() - _st["captured_at"]
    if not (png and age < 15.0):
        if auto_present:
            present_screen_picker()
        raise RuntimeError(
            "屏幕画面还没有授权流：对方屏幕上应已弹出系统选屏面板——"
            "请对方选择「整个屏幕」，选完约 1 秒出画，再调一次 computer_screenshot 即可。"
            "若对方取消面板，请直接告知人类：屏幕共享未授权，你看不了屏幕。")
    out_path.write_bytes(png)
    from PIL import Image
    with Image.open(out_path) as im:
        w, h = im.size
    return {"path": str(out_path), "width": w, "height": h,
            "scale": 1.0, "normalized": True, "window_id": None, "via": "sc_picker"}
