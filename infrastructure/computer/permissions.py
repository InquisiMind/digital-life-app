"""macOS TCC 权限预检与官方授权弹窗——desktopctl 模块的宿主侧配套（2026-12-21）。

从老 driver.py 原样抽出（老七件套下线，权限预检/弹窗是系统能力不是驱动细节）：
  - 屏幕录制：截屏 / 窗口名枚举 —— CGPreflightScreenCaptureAccess 预检
  - 辅助功能：鼠标/键盘事件投放 / 窗口激活 —— AXIsProcessTrusted 预检
    （macOS 对无权限的 CGEventPost **静默丢弃**——事件不报错但目标 app 收不到，
    所以动作前必须主动预检并给出人类能懂的授权指引，而非事后猜"为什么没反应"）。

消费方：application/api/app_config_routes.py 的电脑控制状态/授权端点（设置页
「电脑控制」卡）。desktopctl 模块自身也内嵌同款预检（模块独立不 import 引擎）。
"""
from __future__ import annotations

import ctypes
import ctypes.util
import logging

logger = logging.getLogger(__name__)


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
