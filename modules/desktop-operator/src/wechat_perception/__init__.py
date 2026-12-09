"""微信桌面端感知服务。

截屏（frame + native/capture）→ 本机文字识别（ocr_provider）→ 微信语义（apps/wechat/cv_snapshot），
fusion 把三层组装成对外的几个读法。设计与依据见上级目录的 PERCEPTION.md。

系统框架一律在函数内惰性导入，包本身可在任何平台被导入，纯逻辑部分可以脱离 macOS 做单元测试。
"""

from __future__ import annotations

from wechat_perception.frame import Frame
from wechat_perception.types import (
    Ask,
    Box,
    Candidate,
    Ground,
    Layout,
    Message,
    Observation,
    Point,
    Result,
    Unread,
    WindowTarget,
)

__version__ = "0.1.0"

__all__ = [
    "Ask",
    "Box",
    "Candidate",
    "Frame",
    "Ground",
    "Layout",
    "Message",
    "Observation",
    "Point",
    "Result",
    "Unread",
    "WindowTarget",
    "__version__",
]
