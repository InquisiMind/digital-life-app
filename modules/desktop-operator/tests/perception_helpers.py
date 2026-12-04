"""测试替身：假的无障碍树、假的截帧源、假的文字识别，外加在数组上画图的工具。都不依赖 macOS 框架。

几何与颜色取自微信 4.2.0 在 2 倍屏上的实测值，这样测试里的场景和真机上的样子是同一套数。
"""

from __future__ import annotations

import numpy as np

from wechat_perception.ax_provider import AXIndex, AXProvider, ElementInfo
from wechat_perception.frame import Frame
from wechat_perception.ocr_provider import OcrLine
from wechat_perception.types import Box, WindowTarget

BUNDLE_ID = "com.tencent.xinWeChat"

WINDOW: Box = (0.0, 160.0, 1000.0, 985.0)
"""测试用的窗口：825 点高，和真机一样，位置合法性校验的规则才对得上。"""

COLORS = {
    "chat_bg": (250, 250, 250),
    "list_bg": (238, 238, 240),
    "bubble_other": (255, 255, 255),
    "bubble_mine": (149, 236, 105),
    "text": (26, 26, 26),
    "avatar": (90, 120, 160),
    "badge": (250, 81, 81),
    "avatar_red": (232, 42, 46),
}


class FakeElement:
    def __init__(
        self,
        *,
        identifier: str | None = None,
        title: str | None = None,
        value: str | None = None,
        role: str | None = None,
        frame: Box | None = None,
        enabled: bool | None = None,
        children: list["FakeElement"] | None = None,
    ) -> None:
        self.identifier = identifier
        self.title = title
        self.value = value
        self.role = role
        self.frame = frame
        self.enabled = enabled
        self.children = list(children or [])


class FakeAX(AXProvider):
    """用一棵 FakeElement 树顶替真的无障碍树。只实现解析代码用到的那几个读法。"""

    def __init__(self, root: FakeElement, *, focused: FakeElement | None = None) -> None:
        self.root = root
        self.focused = focused
        self.reads = 0

    def index(self, root: FakeElement | None = None) -> AXIndex:
        entries: list[ElementInfo] = []
        queue = [root if root is not None else self.root]
        while queue:
            element = queue.pop(0)
            self.reads += 1
            entries.append(ElementInfo(element, element.identifier, element.title, element.role))
            queue.extend(element.children)
        return AXIndex(entries)

    def children(self, element: FakeElement) -> list[FakeElement]:
        return list(element.children)

    def identifier(self, element: FakeElement) -> str | None:
        return element.identifier

    def title(self, element: FakeElement) -> str | None:
        return element.title

    def value(self, element: FakeElement) -> str | None:
        return element.value

    def is_enabled(self, element: FakeElement) -> bool | None:
        return element.enabled

    def frame(self, element: FakeElement) -> Box | None:
        return element.frame

    def focused_element(self) -> FakeElement | None:
        return self.focused

    @staticmethod
    def same(a, b) -> bool | None:
        return None if a is None or b is None else a is b


class FakeFrameSource:
    """总是给出同一帧。raise_with 设了就每次截图都抛这个异常，用来测没有截图时的退路。"""

    def __init__(self, frame: Frame | None = None, *, raise_with: Exception | None = None) -> None:
        self._frame = frame
        self._raise_with = raise_with
        self.captures = 0
        self.moving = False

    @property
    def last(self) -> Frame | None:
        return self._frame

    def capture(self, target: WindowTarget, *, max_age_ms: int | None = None, force: bool = False) -> Frame:
        self.captures += 1
        if self._raise_with is not None:
            raise self._raise_with
        assert self._frame is not None
        return self._frame

    def region_changed(self, target: WindowTarget, region: Box, *, threshold: float = 0.002) -> bool:
        return True

    def is_changing(self, target: WindowTarget, region: Box, *, gap_ms: int = 50, threshold: float = 0.002) -> bool:
        return self.moving


class FakeOCR:
    def __init__(self, lines: list[str]) -> None:
        self._lines = lines

    def recognize(self, frame: Frame, box: Box) -> list[OcrLine]:
        return [OcrLine(text, 1.0, box) for text in self._lines]

    def read_text(self, frame: Frame, box: Box) -> str:
        return "\n".join(self._lines)


def make_target(width: float, height: float, *, origin: tuple[float, float] = (0.0, 160.0)) -> WindowTarget:
    return WindowTarget(
        pid=769,
        bundle_id=BUNDLE_ID,
        app_name="微信",
        window_id=1,
        title="微信",
        bounds=(origin[0], origin[1], origin[0] + width, origin[1] + height),
        scale=2.0,
        on_screen=True,
    )


def make_frame(rgba: np.ndarray, target: WindowTarget, frame_id: str = "test-frame") -> Frame:
    height, width = rgba.shape[:2]
    return Frame(frame_id, 0.0, target, width, height, rgba=rgba)


def canvas(width_pt: float, height_pt: float, color: tuple[int, int, int], *, scale: float = 2.0) -> np.ndarray:
    """一块纯色的 RGBA 画布，尺寸按逻辑点乘缩放比。"""
    height, width = int(round(height_pt * scale)), int(round(width_pt * scale))
    rgba = np.zeros((height, width, 4), dtype=np.uint8)
    rgba[..., :3] = color
    rgba[..., 3] = 255
    return rgba


def rect(rgba: np.ndarray, box: Box, color: tuple[int, int, int], *, scale: float = 2.0) -> None:
    """按逻辑点的框填一个矩形（不含描边、不做抗锯齿）。"""
    x0, y0, x1, y1 = (int(round(v * scale)) for v in box)
    rgba[y0:y1, x0:x1, :3] = color


def disc(rgba: np.ndarray, cx: float, cy: float, radius: float, color: tuple[int, int, int], *, scale: float = 2.0) -> None:
    """按逻辑点画一个实心圆。"""
    height, width = rgba.shape[:2]
    ys, xs = np.mgrid[0:height, 0:width]
    inside = ((xs + 0.5) / scale - cx) ** 2 + ((ys + 0.5) / scale - cy) ** 2 <= radius * radius
    rgba[inside, :3] = color


def session_row(rgba: np.ndarray, row: Box, *, dot: bool = False, avatar_color: tuple[int, int, int] | None = None) -> None:
    """画一行会话：头像在 x 12~60、y 14~50；dot 为真时在头像右上画未读圆点（圆心 (48, 14)，半径 4.5）。"""
    left, top = row[0], row[1]
    rect(rgba, row, COLORS["list_bg"])
    color = COLORS["avatar"] if avatar_color is None else avatar_color
    rect(rgba, (left + 12, top + 14, left + 60, top + 50), color)
    if dot:
        disc(rgba, left + 48, top + 14, 4.5, COLORS["badge"])


def message_row(rgba: np.ndarray, row: Box, side: str, *, bubble_width: float = 160.0) -> None:
    """画一行消息：行宽铺满聊天主区，头像贴着主人那一侧，气泡挨着头像。

    对方的气泡是白的，和底色只差 5，所以气泡里要画几笔深色的"文字"才算有内容；我方的气泡是绿的。
    """
    left, top, right, bottom = row
    rect(rgba, row, COLORS["chat_bg"])
    text = (top + 20, top + 36)
    if side == "left":
        rect(rgba, (left + 20, top + 5, left + 56, top + 41), COLORS["avatar"])
        rect(rgba, (left + 64, top + 8, left + 64 + bubble_width, bottom - 8), COLORS["bubble_other"])
        for i in range(4):
            rect(rgba, (left + 76 + i * 20, text[0], left + 90 + i * 20, text[1]), COLORS["text"])
    else:
        rect(rgba, (right - 56, top + 5, right - 20, top + 41), COLORS["avatar"])
        rect(rgba, (right - 64 - bubble_width, top + 8, right - 64, bottom - 8), COLORS["bubble_mine"])


def wechat_tree() -> tuple[FakeElement, dict[str, FakeElement]]:
    """一棵按真机几何搭的假微信界面树，返回 (根, 具名元素)。

    会话三行：甲有未读（带条数、免打扰），乙没有，丙有未读。消息从上到下：整行藏在标题栏后面的、被标题栏挡住上半截的、
    时间分隔、对方一条、我方一条、一条系统提示、我方一条没有文字的媒体消息。
    """
    entrance = FakeElement(title="微信", role="AXButton", frame=(0, 264, 60, 300))
    search = FakeElement(title="搜索", role="AXTextArea", frame=(96, 179, 343, 197))
    row_a = FakeElement(title="群甲\n[3条] 某人: 在吗\n12:34\n消息免打扰", frame=(60, 201, 397, 266))
    row_b = FakeElement(title="张三\n好的\n昨天", frame=(60, 266, 397, 331))
    row_c = FakeElement(title="李四\n[1条]\n[抱拳][抱拳][抱拳]\n星期三", frame=(60, 331, 397, 396))
    virtual = FakeElement(identifier="virtual_cell", frame=(0, 0, 0, 0))
    sessions = FakeElement(identifier="session_list", frame=(60, 212, 397, 981), children=[virtual, row_a, row_b, row_c])
    chat_name = FakeElement(identifier="current_chat_name_label", value="张三", frame=(417, 177, 500, 197))
    hidden = FakeElement(identifier="chat_bubble_item_view", title="看不见的", frame=(397, 40, 1000, 97))
    clipped = FakeElement(identifier="chat_bubble_item_view", title="被标题栏挡了一半", frame=(397, 180, 1000, 237))
    time_row = FakeElement(title="12:30", frame=(397, 237, 1000, 278))
    from_them = FakeElement(identifier="chat_bubble_item_view", title="在吗", frame=(397, 278, 1000, 335))
    from_me = FakeElement(identifier="chat_bubble_item_view", title="好的", frame=(397, 335, 1000, 392))
    system = FakeElement(title="你已添加了张三，现在可以开始聊天了", frame=(397, 392, 1000, 433))
    media = FakeElement(identifier="chat_bubble_item_view", title=None, frame=(397, 433, 1000, 490))
    messages = FakeElement(
        identifier="chat_message_list",
        frame=(397, 212, 1000, 841),
        children=[hidden, clipped, time_row, from_them, from_me, system, media],
    )
    input_field = FakeElement(identifier="chat_input_field", frame=(417, 850, 960, 929), value="")
    send = FakeElement(title="发送", role="AXButton", frame=(900, 860, 950, 890), enabled=False)
    root = FakeElement(children=[entrance, search, sessions, chat_name, messages, input_field, send])
    named = {
        "entrance": entrance, "search": search, "row_a": row_a, "row_b": row_b, "row_c": row_c,
        "sessions": sessions, "chat_name": chat_name, "hidden": hidden, "clipped": clipped, "time_row": time_row,
        "from_them": from_them, "from_me": from_me, "system": system, "media": media, "messages": messages,
        "input_field": input_field, "send": send,
    }
    return root, named


def draw_wechat_window() -> np.ndarray:
    """给 wechat_tree 画一张对应的截图（1000×825 点，2 倍）。甲那行有圆点，丙那行条数在、圆点没画出来。"""
    rgba = canvas(WINDOW[2] - WINDOW[0], WINDOW[3] - WINDOW[1], COLORS["chat_bg"])
    origin_y = WINDOW[1]
    for key, dot in (("row_a", True), ("row_b", False), ("row_c", False)):
        left, top, right, bottom = {
            "row_a": (60, 201, 397, 266), "row_b": (60, 266, 397, 331), "row_c": (60, 331, 397, 396),
        }[key]
        session_row(rgba, (left, top - origin_y, right, bottom - origin_y), dot=dot)
    for key, side in (("hidden", "left"), ("clipped", "left"), ("from_them", "left"), ("from_me", "right"), ("media", "right")):
        top, bottom = {
            "hidden": (40, 97), "clipped": (180, 237), "from_them": (278, 335), "from_me": (335, 392), "media": (433, 490),
        }[key]
        message_row(rgba, (397, top - origin_y, 1000, bottom - origin_y), side, bubble_width=120)
    return rgba
