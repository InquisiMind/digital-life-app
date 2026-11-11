"""屏幕选屏面板承载进程（faceless 引擎弹不出面板——面板 UI 由承载进程渲染）。

背景（2026-11-12 实证）：SCContentSharingPicker 从无 NSApplication 的后台
进程 present 时 API 返回成功但无处渲染（zhp「你弹哪里去了」）——面板窗口
挂在承载进程的 App 上下文里。本进程以 Accessory 模式起 NSApplication
（无 Dock 图标）承载面板与出画。

生命周期：
- 选屏成功 → 1fps 持续写 --out/latest.png（tmp+replace 原子换）
- 面板取消 → 立即退出（引擎侧感知=无新帧）
- 父死自灭 → PPID 守护（a5c0c99 worker/helper 同款，5s 一查）
- 引擎重启 → 旧承载成为孤儿自动退；下次截屏重新弹面板
"""
from __future__ import annotations

import argparse
import os
import threading
import time
from pathlib import Path


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ppid", type=int, required=True, help="引擎 master pid（守护判据）")
    ap.add_argument("--out", required=True, help="帧输出目录")
    args = ap.parse_args()
    latest = Path(args.out) / "latest.png"
    latest.parent.mkdir(parents=True, exist_ok=True)

    def watchdog() -> None:
        while True:
            time.sleep(5)
            try:
                os.kill(args.ppid, 0)
            except OSError:
                os._exit(0)   # 父进程已死：自灭（引擎重启后由新会话重新弹面板）

    threading.Thread(target=watchdog, daemon=True).start()

    from AppKit import (
        NSApplication,
        NSApplicationActivationPolicyAccessory,
        NSBitmapImageFileTypePNG,
        NSBitmapImageRep,
    )
    from CoreMedia import CMSampleBufferGetImageBuffer
    from Foundation import NSObject
    from PyObjCTools import AppHelper
    from Quartz import CIImage
    import ScreenCaptureKit as SCK

    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)   # 无 Dock 图标

    class _FrameOut(NSObject):
        def stream_didOutputSampleBuffer_ofType_(self, _s, sample_buffer, of_type):
            if int(of_type) != 0:   # 只要 complete 帧
                return
            try:
                pb = CMSampleBufferGetImageBuffer(sample_buffer)
                if pb is None:
                    return
                ci = CIImage.imageWithCVImageBuffer_(pb)
                rep = NSBitmapImageRep.imageRepWithCIImage_(ci)
                if rep is None:
                    return
                data = rep.representationUsingType_properties_(NSBitmapImageFileTypePNG, None)
                if not data:
                    return
                tmp = latest.with_suffix(".tmp")
                tmp.write_bytes(bytes(data))
                tmp.replace(latest)   # 原子换（读侧不会拿到半个文件）
            except Exception:
                pass   # 帧转换失败不致命（下一帧 1s 后再来）

    class _PickDelegate(NSObject):
        def contentPicker_didSelectFilter_forStream_(self, _picker, _filt, stream):
            out = _FrameOut.alloc().init()
            rc = stream.addStreamOutput_type_sampleHandlerQueue_error_(out, 0, None, None)
            if rc is False:
                os._exit(3)   # 挂帧输出失败：退出让引擎重新弹
            stream.startCaptureWithCompletionHandler_(lambda err: None)
            # 不退出进程：常驻出画直到父死/用户撤销共享

        def contentPickerDidCancelForStream_(self, _stream):
            os._exit(2)   # 用户取消：退出，引擎侧无 fresh 帧即知未授权

    d = _PickDelegate.alloc().init()
    picker = SCK.SCContentSharingPicker.sharedPicker()
    try:   # 只允许选整个屏幕（保持 computer 工具整屏坐标契约）
        from Foundation import NSSet
        modes = [SCK.SCContentSharingPickerModeSingleWindow,
                 SCK.SCContentSharingPickerModeMultipleWindows,
                 SCK.SCContentSharingPickerModeSingleApplication,
                 SCK.SCContentSharingPickerModeMultipleApplications]
        picker.setExcludedPickingModes_(NSSet.setWithArray_(modes))
    except Exception:
        pass
    picker.setDelegate_(d)
    picker.presentPickerWithMode_(int(SCK.SCContentSharingPickerModeSingleDisplay))
    AppHelper.runConsoleEventLoop(installInterrupt=False)   # NSRunLoop 常驻


if __name__ == "__main__":
    main()
