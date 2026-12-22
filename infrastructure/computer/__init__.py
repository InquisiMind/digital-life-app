"""电脑控制能力（系统级）——2026-12-21 结构调整后的残余责任。

老七件套（computer_* 工具 + Quartz 驱动）整体下线，电脑操作移交
modules/desktopctl 模块（MCP 工具面 + 专职定位模型，坐标域表管换算）。
本包保留两件系统级配套：
  - permissions.py — macOS TCC 权限预检与官方授权弹窗（设置页「电脑控制」卡）
  - sc_picker.py   — macOS 15/26 选屏面板（面板即授权）状态与唤起
"""
from __future__ import annotations

from infrastructure.computer.permissions import (
    accessibility_guidance,
    accessibility_request,
    accessibility_trusted,
    screen_recording_guidance,
    screen_recording_request,
    screen_recording_trusted,
)

__all__ = [
    "accessibility_guidance",
    "accessibility_request",
    "accessibility_trusted",
    "screen_recording_guidance",
    "screen_recording_request",
    "screen_recording_trusted",
]
