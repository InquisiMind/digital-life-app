"""电脑控制能力（系统级，zhp 2026-11-10 立项）。

定位：**系统能力**——基座提供电脑控制驱动与工具面，实例只是 tool
注册/授予的问题（与供应商档案同构：系统注册能力，实例启用）。

分层：
  - driver.py   — 跨平台驱动接口（ComputerDriver Protocol）+ macOS 实现
    （Quartz CGEvent 鼠标键盘 / CGWindowList 窗口 / mss 截屏）。
  - interfaces.tools.computer_tools — computer_* 工具面（对齐业界
    computer-use 标准动作集）。

选型（2026-11-10 调研定稿）：驱动用 macOS 官方系统 API（业界各库的
共同底层），动作语义对齐 Anthropic computer-use / ZCode 动作集；
trycua/cua-driver（a11y 元素级投放）列为后续增强路径——Protocol 已留好
换驱动的缝，届时只需新增一个实现类。
"""
from __future__ import annotations

from infrastructure.computer.driver import (
    MacOSComputerDriver,
    accessibility_trusted,
    accessibility_guidance,
    get_driver,
    screen_recording_trusted,
)

__all__ = [
    "MacOSComputerDriver",
    "accessibility_trusted",
    "accessibility_guidance",
    "get_driver",
    "screen_recording_trusted",
]
