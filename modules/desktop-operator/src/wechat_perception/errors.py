"""感知层的错误类型。都继承 RuntimeError，调用方只需捕获 PerceptionError。"""

from __future__ import annotations


class PerceptionError(RuntimeError):
    """感知层错误的基类。"""


class TargetError(PerceptionError):
    """找不到目标窗口，或窗口已不可见。"""


class FrameError(PerceptionError):
    """截图失败，或区域换算不出合法的像素框。"""


class AXError(PerceptionError):
    """无障碍树不可用：没有权限，或目标进程不响应。"""


class ProviderError(PerceptionError):
    """文字识别或视觉模型调用失败。"""
