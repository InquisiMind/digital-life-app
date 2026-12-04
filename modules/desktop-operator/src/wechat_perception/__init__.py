"""微信桌面端感知服务。

识流 AI 助手把布局检测、未读红点、消息检测、视觉定位、视觉判定放在它的云端；本包在 macOS 本机给出同构的实现：
无障碍树优先，取不到的用像素规则和本机文字识别，最后才调视觉模型。设计与依据见上级目录的 PERCEPTION.md。

分层：
- 内核：types / geometry / target / frame / ax_provider / pixels / ocr_provider / vlm_provider / validate / fusion / trace
- 应用适配：apps/wechat（选择器表与界面解析）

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
