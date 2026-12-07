"""微信的 CV 适配器：把通用元素化（cv_provider）解读成微信的界面语义。

这里只放微信知道的东西——布局比例档、气泡颜色、会话列表的行文结构；通用原语都在
wechat_perception.cv_provider。比例档是"窗口内比例"，微信 4.2 实测；版本换了重新标定一次，
存成 JSON 用 load_profile 读回来。本模块只读，不发指令。
"""

from __future__ import annotations

import re

from wechat_perception.cv_provider import CVScreen, Element, LayoutProfile, render_html
from wechat_perception.ocr_provider import OcrLine
from wechat_perception.types import INDETERMINATE, READY, Box, Layout
from wechat_perception.apps.wechat.snapshot import ChatMessage, InputState, SessionRow, is_time_text

TIME_PAT = re.compile(r"(?:昨天|前天|星期[一二三四五六日天]|\d{1,2}/\d{1,2})?\s*\d{1,2}:\d{2}")
DATE_ONLY_PAT = re.compile(r"^(昨天|前天|星期[一二三四五六日天]|\d{1,2}/\d{1,2})$")

DEFAULT_PROFILE = LayoutProfile(
    app="wechat",
    version="4.2",
    regions={
        # 窗口内比例框 (x, y, w, h)，y 从上往下。微信 4.2 主窗实测。
        "nav": (0.05, 0.0, 0.055, 1.0),
        "list": (0.11, 0.0, 0.375, 1.0),
        "search": (0.10, 0.018, 0.25, 0.032),
        "chat": (0.485, 0.0, 0.515, 1.0),
        "title": (0.50, 0.02, 0.45, 0.08),
        # 输入区右缘收在 0.90（再往右是发送键，"发送"会被当成草稿）；
        # 下缘收在 0.93（底下是表情/加号那排图标，OCR 会认成杂字符）
        "input": (0.50, 0.845, 0.40, 0.085),
        "send": (0.925, 0.885, 0.06, 0.085),
        "bubbles": (0.49, 0.15, 0.51, 0.67),
    },
    fractions={
        "pitch": 0.073,          # 一行会话的高度（占窗高）
        "name_min_x": 0.14,      # 名字列的最左界（时间列在右边）
        "name_dy": 0.022,        # 名字行与行中心的纵向容差
        "time_col": 0.72,        # 列表内时间列起点（占列表宽）
        "unread_dy": 0.018,      # 红点探针相对行中心的上偏移
        "sel_x": 0.55,           # 选中行亮度采样从行内这个比例起
        "min_visible_pt": 14.0,  # 气泡高过这个点数才敢说左右方向
    },
)

WINDOW_TITLE_X = (0.185, 0.20, 0.215)
"""红点探针的横向位置（窗宽比例），钉在头像右缘那一小片。"""


def open_screen(frame, ocr, profile: LayoutProfile | None = None) -> CVScreen:
    return CVScreen(frame, ocr, profile or DEFAULT_PROFILE)


def load_profile(path) -> LayoutProfile | None:
    return LayoutProfile.load(path)


# ---- 颜色谓词（微信配色实测）---------------------------------------------------------

def is_green(rgb):
    """发出去的气泡那种绿 (#95EC69 一带)。"""
    g = rgb[..., 1]
    r = rgb[..., 0]
    b = rgb[..., 2]
    return (g > 216) & (r > 128) & (r < 191) & (b < 140)


def is_white(rgb):
    """收到的气泡那种近白。"""
    return rgb.min(axis=-1) > 248


def is_red(rgb):
    """未读圆点那种红。"""
    r = rgb[..., 0]
    return (r > 150) & (rgb[..., 1] < 90) & (rgb[..., 2] < 90)


def is_send_green(rgb):
    """发送键的实心绿。"""
    return (rgb[..., 1] > 180) & (rgb[..., 0] < 120) & (rgb[..., 2] < 160)


def is_colorful(rgb):
    """不是灰白的：头像、彩色气泡这类。灰底、白气泡、黑字都过不了这道。"""
    r = rgb[..., 0]
    g = rgb[..., 1]
    b = rgb[..., 2]
    return (abs(r - g) > 25) | (abs(r - b) > 25) | (abs(g - b) > 25)


# ---- 会话列表 -----------------------------------------------------------------------

def session_rows(screen: CVScreen) -> list[SessionRow]:
    """锚定时间列读会话行：精识时间条带拿行锚点，补插漏行，再把整表文字归带。"""
    win = screen.win
    left, top, right, bottom = win
    height = bottom - top
    list_box = screen.profile.box("list", win)
    lx0, _, lx1, _ = list_box

    # 时间列：列表右侧那条窄带，用精识保证 "昨天 14:03" 这类不错字。
    time_x = lx0 + screen.profile.num("time_col", 0.72) * (lx1 - lx0)
    time_lines = screen.ocr((time_x, top, right, bottom))
    anchors = sorted(CVScreen.line_cy(line) for line in time_lines
                     if TIME_PAT.search(line.text) or DATE_ONLY_PAT.match(line.text))
    pitch_pts = screen.profile.num("pitch", 0.073) * height
    anchors = CVScreen.fill_gaps(anchors, min_gap=0.03 * height, max_gap=0.10 * height, expected=pitch_pts)
    if not anchors:
        return []

    half = pitch_pts * 0.52
    rows: list[SessionRow] = []
    for band in CVScreen.cluster_bands(screen.ocr(list_box), anchors, half):
        if not band:
            continue  # 时间带附近没有任何文字：聊天区的时间分隔线也会造出这种空带
        cy = (band[0].box[1] + band[0].box[3]) / 2
        row_box: Box = (lx0, cy - half, lx1, cy + half)
        name = preview = time_text = ""
        candidates = [line for line in band
                      if CVScreen.line_cx(line) / (right - left) > screen.profile.num("name_min_x", 0.14)]
        time_lines_in_band = [line for line in candidates if TIME_PAT.search(line.text)]
        if time_lines_in_band:
            time_line = time_lines_in_band[0]
            time_text = time_line.text
            candidates = [line for line in candidates if line is not time_line]
        if candidates:
            name_line = min(candidates, key=CVScreen.line_cx)
            if abs(CVScreen.line_cy(name_line) - cy) < screen.profile.num("name_dy", 0.022) * height:
                name = name_line.text
            others = [line for line in candidates if line is not name_line]
            if others:
                preview = max(others, key=lambda line: len(line.text)).text
        flags: tuple[str, ...] = ()
        if _unread_dot(screen, row_box):
            flags = ("unread-dot",)
        if name:
            rows.append(SessionRow(name=name, preview=preview, time_text=time_text,
                                   unread=None, muted=False, pinned=False, frame=row_box, flags=flags))
    return rows


def _unread_dot(screen: CVScreen, row_box: Box) -> bool:
    """行内头像右上那一片数红像素；够数就算有圆点。"""
    win = screen.win
    left, top, right, bottom = win
    height = bottom - top
    width = right - left
    cy = (row_box[1] + row_box[3]) / 2
    dy = screen.profile.num("unread_dy", 0.018) * height
    probe: Box = (left + WINDOW_TITLE_X[0] * width, cy - dy,
                  left + WINDOW_TITLE_X[-1] * width, cy + 0.006 * height)
    return screen.count_where(probe, is_red) >= 6


def selected_row(screen: CVScreen, rows: list[SessionRow]) -> str | None:
    """选中行比背景暗。行内右侧取平均亮度，唯一显著更暗的那行就是选中的。"""
    if not rows:
        return None
    win = screen.win
    left, top, right, bottom = win
    width = right - left
    means = []
    for row in rows:
        f = row.frame
        x0 = left + screen.profile.num("sel_x", 0.55) * width
        means.append(screen.region_mean((x0, f[1], right, f[3])))
    bg = sorted(means)[len(means) // 2]
    dark = [i for i, m in enumerate(means) if m < bg - 6]
    return rows[dark[0]].name if len(dark) == 1 else None


# ---- 聊天区 -------------------------------------------------------------------------

PLACEHOLDERS = {"长按鼠标语音输入", "输入消息", "长按鼠标语音"}
"""输入框空时的占位提示（去空格后比对）。OCR 把它当文字读进来，得过滤掉。"""


def input_state(screen: CVScreen) -> InputState:
    title_box = screen.profile.box("title", screen.win)
    title_lines = screen.ocr(title_box)
    chat_name = max(title_lines, key=lambda line: line.box[3] - line.box[1]).text if title_lines else None

    input_box = screen.profile.box("input", screen.win)
    draft_lines = screen.ocr(input_box)
    value = "\n".join(line.text for line in draft_lines) if draft_lines else ""
    if value.replace(" ", "").replace("\n", "") in PLACEHOLDERS:
        value = ""

    send_box = screen.profile.box("send", screen.win)
    send_green = screen.count_where(send_box, is_send_green) >= 30
    return InputState(chat_name=chat_name, value=value or None,
                      send_enabled=send_green or None, input_focused=None, search_focused=None)


def messages(screen: CVScreen, chat_name: str | None = None) -> list[ChatMessage]:
    """聊天区读消息：文字行按纵向间隙归组成消息，左右优先用气泡颜色，没颜色时按对齐猜。

    对方的气泡贴左、我方的贴右；有些会话（比如文件传输助手）底色就是白的，白气泡
    和白底分不开，颜色量法在那儿失效——对齐是兜底，颜色是证据。
    """
    win = screen.win
    left, top, right, bottom = win
    width = right - left
    height = bottom - top
    chat_box = screen.profile.box("chat", win)
    bubbles_box = screen.profile.box("bubbles", win)
    bubble_top, bubble_bottom = bubbles_box[1], bubbles_box[3]
    chat_center = (chat_box[0] + chat_box[2]) / 2
    min_visible = screen.profile.num("min_visible_pt", 14.0)
    title_bottom = screen.profile.box("title", win)[3]

    color_boxes: list[tuple[Box, str]] = [(box, "right") for box in screen.color_components(bubbles_box, is_green)]
    color_boxes += [(box, "left") for box in screen.color_components(bubbles_box, is_white)]

    lines = [line for line in screen.ocr(chat_box)
             if bubble_top <= (line.box[1] + line.box[3]) / 2 <= bubble_bottom]
    lines.sort(key=lambda line: (line.box[1], line.box[0]))

    out: list[ChatMessage] = []
    group: list[OcrLine] = []
    group_box: Box | None = None
    group_side: str | None = None

    def flush() -> None:
        nonlocal group, group_box, group_side
        if not group:
            return
        text = " ".join(line.text for line in group)
        l = min(line.box[0] for line in group)
        t = min(line.box[1] for line in group)
        r = max(line.box[2] for line in group)
        b = max(line.box[3] for line in group)
        if group_box is not None:
            l, t = min(l, group_box[0]), min(t, group_box[1])
            r, b = max(r, group_box[2]), max(b, group_box[3])
            visible = group_box[3] - group_box[1]
            confidence = 0.95 if visible >= min_visible else 0.4
            source = "pixel"
        else:
            confidence, source = 0.7, "align"
        out.append(ChatMessage(role=group_side, bbox=(l, t, r, b), text=text,
                               role_source=source, role_confidence=confidence, chat=chat_name,
                               clipped=t < title_bottom))
        group, group_box, group_side = [], None, None

    gap_limit = screen.profile.num("msg_gap", 0.020) * height
    for line in lines:
        cy = (line.box[1] + line.box[3]) / 2
        cx = (line.box[0] + line.box[2]) / 2
        # 短、居中、长得像时刻的文字是时间分隔线（长句里带时间的行不算）
        if len(line.text) <= 16 and TIME_PAT.search(line.text) and abs(cx - chat_center) < 0.12 * width:
            flush()
            out.append(ChatMessage(role=None, bbox=line.box, text=line.text,
                                   is_time_marker=True, chat=chat_name))
            continue
        color = next(((box, side) for box, side in color_boxes if _in_any(line.box, [box])), None)
        if group:
            evidence_changed = (color is None) != (group_box is None)
            gap_too_big = (line.box[1] - group[-1].box[3]) > gap_limit
            if evidence_changed or gap_too_big:
                flush()
        if color is not None and group_box is None:
            group_box, group_side = color[0], color[1]
        if group_box is None:
            group.append(line)
            # 无颜色证据：先看头像条（消息行左/右边缘的彩色头像块，最稳），
            # 再看重心和贴边（文字框有膨胀，这两票只当补票）
            t = min(x.box[1] for x in group)
            b = max(x.box[3] for x in group)
            strip = 0.07 * width
            left_av = screen.count_where((chat_box[0], t, chat_box[0] + strip, b), is_colorful)
            right_av = screen.count_where((chat_box[2] - strip, t, chat_box[2], b), is_colorful)
            if left_av >= 150 and right_av < 150:
                group_side = "left"
            elif right_av >= 150 and left_av < 150:
                group_side = "right"
            else:
                mean_cx = sum((x.box[0] + x.box[2]) / 2 for x in group) / len(group)
                if mean_cx < chat_center - 0.06 * width:
                    group_side = "left"
                elif mean_cx > chat_center + 0.06 * width:
                    group_side = "right"
                else:
                    group_side = None
        else:
            group.append(line)
    flush()

    out.sort(key=lambda m: m.bbox[1])
    # 时间归属：分隔线之后的消息都记它的时刻，直到下一条分隔线。
    current_time: str | None = None
    for message in out:
        if message.is_time_marker:
            current_time = message.text
        else:
            message.time_text = current_time
    return out


def _in_any(box: Box, boxes: list[Box]) -> bool:
    l, t, r, b = box
    return any(bl <= l and t >= bt and r <= br and b <= bb for bl, bt, br, bb in boxes)


def layout(screen: CVScreen) -> Layout:
    win = screen.win
    rows = session_rows(screen)
    title_box = screen.profile.box("title", win)
    title_lines = screen.ocr(title_box)
    chat_name = max(title_lines, key=lambda line: line.box[3] - line.box[1]).text if title_lines else None
    return Layout(
        session_list=screen.profile.box("list", win),
        session_rows=[row.frame for row in rows],
        input_area=screen.profile.box("input", win),
        header=title_box,
        chat_main=screen.profile.box("chat", win),
        state=READY if rows else INDETERMINATE,
        chat_name=chat_name,
    )


# ---- 元素表与 HTML 视图 -------------------------------------------------------------

def element_table(screen: CVScreen) -> list[Element]:
    """元素表：会话行、消息、输入框、发送键，各有 id。模型只认 id，不认坐标。"""
    elements: list[Element] = []
    rows = session_rows(screen)
    selected = selected_row(screen, rows)
    for i, row in enumerate(rows, 1):
        attrs = [("preview", row.preview)] if row.preview else []
        if row.time_text:
            attrs.append(("time", row.time_text))
        if "unread-dot" in row.flags:
            attrs.append(("unread-dot", "1"))
        if row.name == selected:
            attrs.append(("selected", "1"))
        elements.append(Element(id=f"s{i}", kind="row", bbox=row.frame, text=row.name,
                                attrs=tuple(attrs)))

    title_box = screen.profile.box("title", screen.win)
    title_lines = screen.ocr(title_box)
    chat_name = max(title_lines, key=lambda line: line.box[3] - line.box[1]).text if title_lines else None
    if chat_name:
        elements.append(Element(id="title", kind="chat-title", bbox=title_box, text=chat_name))

    state = input_state(screen)
    for i, message in enumerate(messages(screen, chat_name), 1):
        if message.is_time_marker:
            elements.append(Element(id=f"m{i}", kind="time", bbox=message.bbox, text=message.text or ""))
            continue
        elements.append(Element(id=f"m{i}", kind="msg", bbox=message.bbox, text=message.text or "",
                                attrs=(("side", message.role or "?"),)))
    if state.value:
        elements.append(Element(id="input", kind="input", bbox=screen.profile.box("input", screen.win),
                                text=state.value))
    if state.send_enabled:
        elements.append(Element(id="send", kind="send-button",
                                bbox=screen.profile.box("send", screen.win)))
    return elements


def html_view(screen: CVScreen) -> str:
    return render_html(element_table(screen), root="wechat-window")


class WechatCvBackend:
    """感知层（fusion/driver）的 CV 兜底入口：一帧截图，按需出微信语义的各类状态。

    上层只知道这个面（input_state/session_rows/messages/layout/element_table/html_view），
    不知道底下是 CV 还是树。界树关着时它就是唯一可读的通道。
    """

    def __init__(self, frame, ocr, profile: LayoutProfile | None = None) -> None:
        self.screen = open_screen(frame, ocr, profile)

    def input_state(self) -> InputState:
        return input_state(self.screen)

    def session_rows(self) -> list[SessionRow]:
        return session_rows(self.screen)

    def messages(self, chat_name: str | None = None) -> list[ChatMessage]:
        return messages(self.screen, chat_name)

    def layout(self) -> Layout:
        return layout(self.screen)

    def element_table(self) -> list[Element]:
        return element_table(self.screen)

    def html_view(self) -> str:
        return html_view(self.screen)
