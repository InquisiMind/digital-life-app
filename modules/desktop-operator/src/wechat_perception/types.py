"""内核的共用类型与唯一的坐标约定。

规范坐标是全局屏幕逻辑点，左上角为原点（见 DESIGN.md §5.2）。无障碍树与 CGWindowList 天然就是这个坐标；
截图像素经 Frame 换算；视觉模型给的千分比坐标先乘图像尺寸，再走同一条换算。
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Generic, TypeVar

Point = tuple[float, float]
"""(x, y)，全局逻辑点。"""

Box = tuple[float, float, float, float]
"""(left, top, right, bottom)，全局逻辑点，右下为开区间。"""

T = TypeVar("T")

READY = "ready"
"""布局状态：有打开的会话，输入区可用。"""

INDETERMINATE = "indeterminate"
"""布局状态：看不出来有没有打开会话。"""

INACTIVE = "inactive"
"""布局状态：没有打开任何会话。"""

LEFT = "left"
"""消息在左侧，对方发的。"""

RIGHT = "right"
"""消息在右侧，我发的。"""


@dataclass(frozen=True)
class WindowTarget:
    """被观察的目标窗口。bounds 是全局逻辑点；scale 是截图像素与逻辑点之比。"""

    pid: int
    bundle_id: str
    app_name: str
    window_id: int
    title: str
    bounds: Box
    scale: float
    on_screen: bool
    resolved_at: float = field(default_factory=time.time)

    @property
    def width(self) -> float:
        return self.bounds[2] - self.bounds[0]

    @property
    def height(self) -> float:
        return self.bounds[3] - self.bounds[1]

    @property
    def geometry(self) -> tuple[float, float, float, float, float]:
        """位置、尺寸、缩放比。任何一项变了，依赖旧窗口几何的结果都要作废。"""
        return (
            round(self.bounds[0], 1),
            round(self.bounds[1], 1),
            round(self.width, 1),
            round(self.height, 1),
            round(self.scale, 3),
        )


@dataclass
class Layout:
    """界面里各个区域在哪。字段与识流的目标检测输出一一对应，另带标题文字。"""

    search_bar: Box | None = None
    chat_entrance: Box | None = None
    input_area: Box | None = None
    session_list: Box | None = None
    session_rows: list[Box] = field(default_factory=list)
    header: Box | None = None
    chat_main: Box | None = None
    state: str = INDETERMINATE
    chat_name: str | None = None


@dataclass
class Unread:
    """有没有未读。has_unread 为空表示没做成，不猜。

    total 是无障碍树给的未读条数之和（没有条数时为空）；row_badges 是有未读的会话行的框；
    dot_missing 列出"有条数但截图里没找到圆点"的行号，dot_only 列出"没条数却看到圆点"的行号。
    """

    has_unread: bool | None = None
    entrance_badged: bool | None = None
    row_badges: list[Box] = field(default_factory=list)
    total: int | None = None
    dot_missing: list[int] = field(default_factory=list)
    dot_only: list[int] = field(default_factory=list)


@dataclass
class Message:
    """一条消息。role 来自像素规则时 role_source 记为 pixel。"""

    role: str | None
    bbox: Box
    text: str | None = None
    is_time_marker: bool = False
    role_source: str = ""
    role_confidence: float = 0.0


@dataclass
class Observation:
    """一次读到的会话内容。fingerprint 用来判断"变没变"，对应识流的消息指纹。"""

    messages: list[Message] = field(default_factory=list)
    last_role: str | None = None
    fingerprint: str = ""
    chat_name: str | None = None


@dataclass(frozen=True)
class Candidate:
    section: str | None
    name: str
    point: Point


@dataclass
class Ground:
    """视觉定位的结果：点了、框了、候选了什么。"""

    points: dict[str, Point] = field(default_factory=dict)
    boxes: dict[str, Box] = field(default_factory=dict)
    candidates: list[Candidate] = field(default_factory=list)


@dataclass
class Ask:
    """是非判定或读一行字的结果。value 为空表示没得到约定的回答。"""

    value: bool | str | None = None
    raw: str = ""


@dataclass
class Result(Generic[T]):
    """每个接口的统一返回：成不成、数据、来源、置信度、试过哪些来源、耗时。"""

    ok: bool
    data: T | None = None
    source: str = ""
    confidence: float = 0.0
    fallbacks: list[str] = field(default_factory=list)
    frame_id: str = ""
    elapsed_ms: int = 0
    error: str = ""
    detail: dict = field(default_factory=dict)

    @classmethod
    def failure(cls, error: str, *, source: str = "", fallbacks: list[str] | None = None) -> "Result[T]":
        return cls(ok=False, error=error, source=source, fallbacks=list(fallbacks or []))


def message_fingerprint(messages: list[Message], size: tuple[int, int] | None = None) -> str:
    """识流用"图像尺寸 + 每条消息的左右和框"做指纹。文字不进指纹，避免把内容写进日志。"""
    payload = {
        "size": list(size) if size else None,
        "messages": [[m.role, [round(v, 1) for v in m.bbox]] for m in messages if not m.is_time_marker],
    }
    return hashlib.sha1(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()[:16]
