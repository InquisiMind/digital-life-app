"""微信界面的解析：从无障碍树和一帧截图得到布局、会话行、消息、输入状态。

无障碍树给得出位置和文字。它还给未读条数（会话行标题里以"[N条]"开头的一行），但给不出"这条消息是谁发的"
（已实测：气泡是整行等宽、没有子元素、没有方向属性），左右由 pixels 里的规则在同一帧截图上补。本模块只读。

会话行标题的形态（微信 4.2.0 实测，每项一行）：名称；未读时有一行以"[N条]"开头，后面可能直接跟着预览；预览（可多行）；
时间；"消息免打扰"这类固定标记。emoji 在无障碍文本里写成"[名字]"，所以不能按方括号认标记。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from wechat_perception import pixels
from wechat_perception.apps.wechat.selectors import BUBBLE_ID, SELECTORS, VIRTUAL_CELL
from wechat_perception.ax_provider import AXIndex, AXProvider
from wechat_perception.errors import FrameError
from wechat_perception.frame import Frame
from wechat_perception.geometry import intersect
from wechat_perception.types import INACTIVE, INDETERMINATE, Box, Layout, Message, READY

HEADER_PAD = 10.0
"""标题文字上方留出的高度，用来从标题标签推出整个标题栏。"""

BADGE_SLOT = (0.46, -0.22, 0.92, 0.40)
"""在会话行里找未读圆点的范围 (left, top, right, bottom)，各边写成行高的倍数，top 可以为负（伸到上一行底部）。

实测（行高 65 点）：头像占 x 12~60、y 14~50；未读圆点是直径 9 点的实心圆，圆心在 (48, 14)，压在头像上缘靠右。
右缘收在头像右缘之内：名称开头的红色 emoji 实测落在 x 67~75，不能再往右放。上缘放宽 14 点，是因为界面在动的时候
无障碍树的行框会落后于像素（实测锁屏动画中错开约 14 点）；上一行底部那一段平时是空的，不会多认东西。
"""

MIN_VISIBLE_PT = 14.0
"""消息行至少露出这么多点才判左右。被标题栏或输入区挡住大半时只剩一条边，判不准。"""

_TIME_PATTERNS = (
    re.compile(r"^([01]?\d|2[0-3]):[0-5]\d$"),
    re.compile(r"^(昨天|前天)$"),
    re.compile(r"^(星期|周)[一二三四五六日天]$"),
    re.compile(r"^\d{1,2}月\d{1,2}日$"),
    re.compile(r"^\d{4}年\d{1,2}月\d{1,2}日$"),
)
_UNREAD = re.compile(r"^\[(\d+)(\+?)\s*条\]\s*(.*)$")
_FLAG_WORDS = ("免打扰", "置顶")
_MEMBER_COUNT = re.compile(r"[（(]\d+[)）]\s*$")


@dataclass(frozen=True)
class TitleParts:
    """会话行标题拆开后的各部分。unread 为空表示标题里没有"[N条]"这一行。"""

    name: str = ""
    preview: str = ""
    time_text: str = ""
    flags: tuple[str, ...] = ()
    unread: int | None = None
    unread_text: str = ""


@dataclass(frozen=True)
class SessionRow:
    """会话列表里的一行。unread 来自无障碍树；badge 是同一行截图上的像素圆点，用来交叉校验。"""

    name: str
    preview: str
    time_text: str
    unread: int | None
    muted: bool
    pinned: bool
    frame: Box
    flags: tuple[str, ...] = ()
    """认出来的固定标记原文，只有"消息免打扰"这类界面词，不会混进消息内容。"""

    unread_text: str = ""
    """标题里写未读数的那一段，例如"[15条]"或"[99+条]"。"""

    badge: pixels.BadgeDecision | None = None


@dataclass(frozen=True)
class InputState:
    """当前会话的输入相关状态。"""

    chat_name: str | None
    value: str | None
    send_enabled: bool | None
    input_focused: bool | None
    search_focused: bool | None


@dataclass
class ChatMessage(Message):
    """微信里的一条消息。clipped 为真表示这一行有一部分被标题栏或输入区挡住，左右是按露出的部分判的。"""

    chat: str | None = None
    sender: str | None = None
    time_text: str | None = None
    kind: str = "text"
    clipped: bool = False


def is_time_text(text: str) -> bool:
    return any(pattern.match(text) for pattern in _TIME_PATTERNS)


def _is_flag_line(part: str) -> bool:
    return len(part) <= 6 and any(word in part for word in _FLAG_WORDS)


def parse_session_title(title: str) -> TitleParts:
    """拆会话行的标题。

    不按固定下标取：先认出以"[N条]"开头的那一行（只认第一处，后面的照样当内容），再把整行只有"消息免打扰"这类
    固定词的挑出来当标记；剩下的第一行是名称，最后一行若是时间就是时间，其余都是预览。
    """
    parts = [part.strip() for part in (title or "").split("\n") if part.strip()]
    flags: list[str] = []
    rest: list[str] = []
    unread: int | None = None
    unread_text = ""
    for part in parts:
        if unread is None:
            matched = _UNREAD.match(part)
            if matched:
                unread = int(matched.group(1))
                unread_text = f"[{matched.group(1)}{matched.group(2)}条]"
                tail = matched.group(3).strip()
                if tail:
                    rest.append(tail)
                continue
        if _is_flag_line(part):
            flags.append(part)
        else:
            rest.append(part)
    name = rest.pop(0) if rest else ""
    time_text = ""
    if rest and is_time_text(rest[-1]):
        time_text = rest.pop()
    return TitleParts(
        name=name,
        preview="\n".join(rest),
        time_text=time_text,
        flags=tuple(flags),
        unread=unread,
        unread_text=unread_text,
    )


def normalize_chat_name(name: str | None) -> str:
    """比较"标题是不是这个人"之前先归一：去空白，去末尾的群成员数“(数字)”。"""
    return _MEMBER_COUNT.sub("", re.sub(r"\s+", "", name or ""))


def chat_name_matches(actual: str | None, expected: str) -> bool:
    return normalize_chat_name(actual) == normalize_chat_name(expected)


def read_layout(ax: AXProvider, idx: AXIndex) -> Layout:
    """各个区域的框，全部来自无障碍树。"""
    layout = Layout()
    layout.search_bar = _frame_of(ax, idx, "search_field")
    layout.chat_entrance = _frame_of(ax, idx, "chat_entrance")
    layout.session_list = _frame_of(ax, idx, "session_list")
    layout.input_area = _frame_of(ax, idx, "input")
    layout.chat_main = _frame_of(ax, idx, "message_list")

    name_el = idx.get(SELECTORS["chat_name"])
    layout.chat_name = ax.value(name_el) if name_el is not None else None
    name_box = ax.frame(name_el) if name_el is not None else None
    if layout.chat_main is not None and name_box is not None:
        # 标题栏：从标题文字上方一点，到聊天主区上缘；左右与聊天主区对齐
        layout.header = (layout.chat_main[0], name_box[1] - HEADER_PAD, layout.chat_main[2], layout.chat_main[1])

    session_list = idx.get(SELECTORS["session_list"])
    if session_list is not None:
        for element in ax.children(session_list):
            if ax.identifier(element) == VIRTUAL_CELL:
                continue
            box = ax.frame(element)
            if box is not None:
                layout.session_rows.append(box)

    if layout.input_area is not None and layout.chat_main is not None:
        layout.state = READY
    elif layout.input_area is None and layout.chat_main is None and layout.chat_name is None:
        layout.state = INACTIVE
    else:
        layout.state = INDETERMINATE
    return layout


def _frame_of(ax: AXProvider, idx: AXIndex, selector_name: str) -> Box | None:
    element = idx.get(SELECTORS[selector_name])
    return ax.frame(element) if element is not None else None


def badge_slot(height_px: int) -> tuple[int, int, int, int]:
    """会话行里找未读圆点的像素范围，原点是行的左上角。四边都按行高算：头像和圆点的大小随行高走，和行宽无关。"""
    left, top, right, bottom = BADGE_SLOT
    return (int(height_px * left), int(height_px * top), int(height_px * right), int(height_px * bottom))


def read_session_rows(ax: AXProvider, idx: AXIndex, frame: Frame | None = None) -> list[SessionRow]:
    """会话列表里的每一行。给了截图时顺带用像素规则找未读圆点，交叉校验无障碍树给的条数。"""
    session_list = idx.get(SELECTORS["session_list"])
    if session_list is None:
        return []
    rows: list[SessionRow] = []
    for element in ax.children(session_list):
        if ax.identifier(element) == VIRTUAL_CELL:
            continue
        box = ax.frame(element)
        if box is None:
            continue
        parts = parse_session_title(ax.title(element) or "")
        badge: pixels.BadgeDecision | None = None
        # 查找范围伸到行的上方，所以截图从行上方一点开始截，范围在截图里的 top 记为 0。
        # 圆点的位置是相对行左上角的：行的左边或这段上方被窗口边缘截掉时对不上，只有没被截的行才查
        pad_pt = -BADGE_SLOT[1] * (box[3] - box[1])
        crop_box = (box[0], box[1] - pad_pt, box[2], box[3])
        if frame is not None and _aligns_with_frame(frame, crop_box):
            height = int(round((box[3] - box[1]) * frame.scale_y))
            slot = badge_slot(height)
            slot = (slot[0], 0, slot[2], slot[3] - slot[1])
            try:
                crop = frame.crop(crop_box)
            except FrameError:
                crop = None
            if crop is not None and slot[3] <= crop.shape[0]:
                slot = (slot[0], 0, min(slot[2], crop.shape[1]), slot[3])
                badge = pixels.red_badge(crop, region=slot, scale=frame.scale_x)
        rows.append(
            SessionRow(
                name=parts.name,
                preview=parts.preview,
                time_text=parts.time_text,
                unread=parts.unread,
                muted=any("免打扰" in flag for flag in parts.flags),
                pinned=any("置顶" in flag for flag in parts.flags),
                frame=box,
                flags=parts.flags,
                unread_text=parts.unread_text,
                badge=badge,
            )
        )
    return rows


def _aligns_with_frame(frame: Frame, box: Box) -> bool:
    """框的左缘和上缘是否在截图里（没被窗口边缘截掉）。"""
    return box[0] >= frame.target.bounds[0] - 0.5 and box[1] >= frame.target.bounds[1] - 0.5


def read_messages(
    ax: AXProvider,
    idx: AXIndex,
    frame: Frame | None = None,
    *,
    chat_name: str | None = None,
) -> list[ChatMessage]:
    """聊天主区里露出来的消息，从上到下。

    列表会滚动，行的框会伸到聊天主区之外（藏在标题栏或输入区后面），所以只取和聊天主区相交的行，左右按相交的那
    一截来判。气泡的左右由像素规则判定；带标识符的行是气泡，其余带文字的行按内容分成时间分隔和系统提示。
    """
    message_list = idx.get(SELECTORS["message_list"])
    if message_list is None:
        return []
    area = ax.frame(message_list)
    messages: list[ChatMessage] = []
    pending_time: str | None = None
    for element in ax.children(message_list):
        identifier = ax.identifier(element)
        if identifier == VIRTUAL_CELL:
            continue
        box = ax.frame(element)
        if box is None or area is None:
            continue
        visible = intersect(box, area)
        if visible is None:
            continue
        text = ax.title(element)
        if identifier == BUBBLE_ID:
            role: str | None = None
            role_source = ""
            confidence = 0.0
            clipped = (box[3] - box[1]) - (visible[3] - visible[1]) > 0.5
            if frame is not None and (visible[3] - visible[1]) >= MIN_VISIBLE_PT:
                try:
                    decision = pixels.bubble_side(frame.crop(visible))
                except FrameError:
                    decision = None
                if decision is not None and decision.side is not None:
                    role, confidence, role_source = decision.side, decision.confidence, "pixel"
            messages.append(
                ChatMessage(
                    role=role,
                    bbox=box,
                    text=text,
                    is_time_marker=False,
                    role_source=role_source,
                    role_confidence=confidence,
                    chat=chat_name,
                    time_text=pending_time,
                    kind="text" if text else "media",
                    clipped=clipped,
                )
            )
            pending_time = None
        elif text:
            is_time = is_time_text(text)
            messages.append(
                ChatMessage(
                    role=None,
                    bbox=box,
                    text=text,
                    is_time_marker=is_time,
                    chat=chat_name,
                    kind="time" if is_time else "system",
                )
            )
            if is_time:
                pending_time = text
    return messages


def read_input_state(ax: AXProvider, idx: AXIndex) -> InputState:
    name_el = idx.get(SELECTORS["chat_name"])
    input_el = idx.get(SELECTORS["input"])
    send_el = idx.get(SELECTORS["send_button"])
    search_el = idx.get(SELECTORS["search_field"])
    focused = ax.focused_element()
    return InputState(
        chat_name=ax.value(name_el) if name_el is not None else None,
        value=ax.value(input_el) if input_el is not None else None,
        send_enabled=ax.is_enabled(send_el) if send_el is not None else None,
        input_focused=ax.same(focused, input_el) if focused is not None and input_el is not None else None,
        search_focused=ax.same(focused, search_el) if focused is not None and search_el is not None else None,
    )
