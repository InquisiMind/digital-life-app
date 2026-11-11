"""屏幕选屏面板承载进程（faceless 引擎弹不出面板——面板 UI 由承载进程渲染）。

背景（2026-11-12 两轮实证）：SCContentSharingPicker 从无窗口进程 present
API 成功但无处渲染（面板 UI 挂宿主 app 自己的界面）——终态改走系统标准
授权提示 CGRequestScreenCaptureAccess：本进程以 Accessory 模式起
NSApplication 承载弹窗（系统级提示有 App 上下文即渲染），允许后 TCC
屏幕录制亮起、引擎 mss 直拍路打通。

生命周期：弹授权提示 → 用户允许 → TCC 生效 → 引擎下次预检翻真走 mss；
父死自灭 → PPID 守护（a5c0c99 worker/helper 同款，5s 一查）。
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
    app.finishLaunching()
    try:   # Accessory 后台进程默认不激活：不激活面板窗口可能不渲染/压底
        app.activateIgnoringOtherApps_(True)
    except Exception:
        try:
            app.activate()
        except Exception:
            pass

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

    # ── 授权弹窗（终态，2026-11-12）─────────────────────────────────
    # SCContentSharingPicker 两轮证伪：faceless/Accessory 进程 present 均
    # API 成功但无处渲染（面板 UI 要挂宿主 app 自己的界面，我们零窗口）。
    # 改走系统标准授权提示：CGRequestScreenCaptureAccess——系统级弹窗，
    # 有 App 上下文即渲染；允许后 TCC 屏幕录制亮起，mss 直拍路打通，
    # 本进程使命即止（帧文件路保留给未来流式需求）。
    # 开机即探针一帧（引擎亲生子上下文跑 screencapture CLI——TCC 归属
    # 与引擎同源，这帧成不成就是引擎直拍路成不成的一手答案）
    import subprocess
    from Quartz import CGRequestScreenCaptureAccess

    CGRequestScreenCaptureAccess()
    try:
        tmp = latest.with_suffix(".tmp")
        r = subprocess.run(["/usr/sbin/screencapture", "-x", str(tmp)],
                           capture_output=True, timeout=15)
        if r.returncode == 0 and tmp.exists():
            tmp.replace(latest)
            print("probe frame ok", flush=True)
        else:
            print(f"probe frame failed rc={r.returncode}", flush=True)
    except Exception as exc:
        print(f"probe frame exc: {exc}", flush=True)
    AppHelper.runConsoleEventLoop(installInterrupt=False)   # NSRunLoop 常驻（保活弹窗）


if __name__ == "__main__":
    main()
