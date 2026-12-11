"""CV 兜底读层：合成一帧 2 倍屏截图加假识别，把会话行、气泡、输入状态和元素表各走一遍。

不碰 macOS 框架。几何按通用层的窗口比例档换算（窗口 1000×825 点，2 倍屏）。
"""

from __future__ import annotations

import pytest

import numpy as np

from dataclasses import replace

from perception_helpers import (
    COLORS,
    FakeAX,
    FakeElement,
    FakeFrameSource,
    canvas,
    disc,
    make_frame,
    make_target,
    rect,
)
from wechat_perception import fusion
from wechat_perception.cv_provider import CVScreen
from wechat_perception.apps.wechat import cv_snapshot
from wechat_perception.ocr_provider import OcrLine
from wechat_perception.trace import MemoryTrace

W, H = 1000.0, 825.0

GREEN = (149, 236, 105)
WHITE = (255, 255, 255)
CHAT_BG = (240, 240, 242)
LIST_BG = (238, 238, 240)
SEL = (225, 227, 230)
PITCH = 60.0
Y0 = 90.0


class WorldOCR:
    """假识别：从预放的 (文字, 中心) 表里挑中心落在查询框里的行。位置按中心给，框高 16 点。"""

    def __init__(self, world: list[tuple[str, float, float]]) -> None:
        self.world = world

    def recognize(self, frame, box) -> list[OcrLine]:
        left, top, right, bottom = box
        hits = [OcrLine(text, 1.0, (cx - 40, cy - 8, cx + 40, cy + 8))
                for text, cx, cy in self.world
                if left <= cx <= right and top <= cy <= bottom]
        return sorted(hits, key=lambda line: (line.box[1], line.box[0]))


def list_scene(*, width: float = W, rows: int = 10, selected: int = 5, unread: int = 3,
               missing_time: int = 4, digit_badge: int = 7):
    """画一张会话列表：selected 行选中（整行更暗），unread 行有红点（无数字），
    digit_badge 行有红底数字角标（4.2.1 活体实测：数字角标在头像右上、圆心距窗左 0.130 个
    窗宽；纯点在头像左上、圆心距窗左 0.075 个窗宽；都在行中心上方约 0.010 个窗高），
    missing_time 行的时间不识别（测补插）。
    面板宽固定 485：真实微信列表面板不随窗拉伸，换 width 只改聊天侧。"""
    img = canvas(width, H, LIST_BG)
    rect(img, (485, 0, width, 55), WHITE)    # 聊天面板标题栏白条
    rect(img, (485, 55, width, H), WHITE)    # 聊天面板底白：边界检测的特征（真机列表灰、聊天白）
    world: list[tuple[str, float, float]] = []
    dot_x, badge_x = 75.0, 130.0         # 活体实测：纯点在头像左上，数字角标在头像右上（面板比 0.155/0.268）
    badge_dy = 0.01 * H
    for i in range(rows):
        cy = Y0 + i * PITCH
        rect(img, (110.0, cy - PITCH / 2 + 2, 485.0, cy + PITCH / 2 - 2), SEL if i == selected else LIST_BG)  # 行不越过面板线
        if i == unread:
            disc(img, dot_x, cy - badge_dy, 6.0, COLORS["badge"])
        if i == digit_badge:
            disc(img, badge_x, cy - badge_dy, 7.0, COLORS["badge"])
        if i == digit_badge:
            world.append(("2", badge_x, cy - badge_dy))
        world.append((f"联系人{i}", 160.0, cy - 10.0))
        world.append((f"预览{i}", 210.0, cy + 12.0))
        if i != missing_time:
            world.append(("14:03", 430.0, cy))
    return img, world


def chat_scene(*, width: float = W, plate: tuple[float, float, float, float] = (505.0, 700.0, 960.0, 766.0),
               border: bool = False, draft_cy: float = 750.0, scale: float = 2.0):
    """画一张聊天窗：我方两条绿气泡、对方一条白气泡、一条时间分隔、标题、草稿、绿色发送键。

    plate 是输入板的白底框，border=True 时在它的上下缘各画一条横贯板宽的 1px 中间灰线
    （真机 223-227 那两条边线）——量高度靠的就是这两条。draft_cy 是草稿行的中心 y。
    scale 是画布的像素密度（1x 外接屏用 1.0）。"""
    img = canvas(width, H, CHAT_BG, scale=scale)
    rect(img, (485, 55, width, 700), WHITE, scale=scale)    # 聊天区底白：边界检测的特征（左列表灰、右聊天白）
    rect(img, (485, 700, width, H), LIST_BG, scale=scale)   # 底部工具条灰：输入条白框搁在灰上（真机结构）
    rect(img, plate, WHITE, scale=scale)   # 输入框白条：输入条特征检测的目标（活体：底带大白带）
    if border:
        line = (223, 223, 223)
        rect(img, (plate[0], plate[1] - 1.0 / scale, plate[2], plate[1]), line, scale=scale)   # 上边线（1px）
        rect(img, (plate[0], plate[3], plate[2], plate[3] + 1.0 / scale), line, scale=scale)   # 下边线
    rect(img, (700.0, 200.0, 940.0, 280.0), GREEN, scale=scale)
    rect(img, (520.0, 320.0, 760.0, 400.0), WHITE, scale=scale)
    rect(img, (700.0, 600.0, 940.0, 660.0), GREEN, scale=scale)
    rect(img, (930.0, 735.0, 980.0, 795.0), (52, 199, 89), scale=scale)
    world = [
        ("甲乙对话", 700.0, 45.0),
        ("我说的", 820.0, 240.0),
        ("你说的", 640.0, 360.0),
        ("12:30", 740.0, 560.0),
        ("再一条", 820.0, 630.0),
        ("草稿一句", 700.0, draft_cy),
    ]
    return img, world


def make_screen(img, world):
    target = make_target(W, H, origin=(0.0, 0.0))
    frame = make_frame(img, target)
    return cv_snapshot.open_screen(frame, WorldOCR(world))


def test_session_rows_survive_a_widened_list_panel() -> None:
    """面板被人拖宽（12-09：397→638pt）后，锚点粗滤、名字列、角标界要全部跟得住。

    那次事故：真实时间列落到面板比 0.478，time_col=0.55 把锚点全滤成 0 行——
    行选死、整条感知变瞎；搜索框比例点也漂到加号上。解析层的界要么贴边界
    （列表框右缘=面板右），要么用绝对 pt（头像列），要么放宽到只挡明显异物。"""
    left, top, panel_w, bottom = 424.0, 127.0, 638.0, 952.0
    names = ["乐刻|官方宠粉福利.", "重度 Agent 用户经验交⋯", "燃卡教练我风",
             "微信支付", "GPTs 离谱小组", "空军预备役"]
    times = ["14:09", "14:04", "12:54", "12:22", "12:19", "11:53"]
    world: list[tuple[str, float, float]] = []
    for i, (name, tm) in enumerate(zip(names, times)):
        cy = 239.0 + 65.0 * i
        world.append((name, left + 0.30 * panel_w, cy - 10.0))   # 名字列：面板比 0.30
        world.append((tm, left + 0.478 * panel_w, cy))           # 时间列：面板比 0.478
        world.append((f"预览行文字{i}", left + 0.28 * panel_w, cy + 21.0))
    world.append(("GenAI学术与理论信息讨论（293）", left + panel_w + 200.0, 155.0))  # 聊天区标题，别当锚
    img = np.full((1100, 1710, 3), LIST_BG, np.uint8)
    # 聊天区纯白：检测器按「列白占比」分类，边界画在窗相对 638pt 对应的像素列
    boundary_px = int(round(panel_w * 1710.0 / 1286.0))
    img[:, boundary_px:, :] = WHITE
    target = make_target(1286.0, 825.0, origin=(424.0, 127.0))
    screen = cv_snapshot.open_screen(make_frame(img, target), WorldOCR(world))
    rows = cv_snapshot.session_rows(screen)
    assert [row.name for row in rows] == names
    assert all(row.time_text == tm for row, tm in zip(rows, times))


# ---- 通用原语 -----------------------------------------------------------------------

def test_fill_gaps_interpolates_missing_rows() -> None:
    filled = CVScreen.fill_gaps([10.0, 70.0, 190.0], min_gap=20.0, max_gap=150.0, expected=60.0)
    assert filled == [10.0, 70.0, 130.0, 190.0]


def test_color_components_finds_bubbles_in_order() -> None:
    img, world = chat_scene()
    screen = make_screen(img, world)
    bubbles = screen.profile.box("bubbles", screen.win)
    boxes = screen.color_components(bubbles, cv_snapshot.is_green)
    assert len(boxes) == 2
    assert boxes[0][1] < boxes[1][1]  # 从上到下


def test_color_components_drops_chrome_that_hugs_two_edges() -> None:
    """贴住搜索框两条边的白块是界面镶边（实测：聊天区白边框把真气泡连成一大块），丢弃。"""
    # 工具语义场景，自建画布（make_frame 升采样后 make_screen 之后的涂画进不了像素，
    # 一切要在 make_screen 前画）：聊天区白底是边界检测要的场景特征，但白底上白块
    # 不成块，这条工具的前提是非白底——所以这里用 CHAT_BG 当聊天底。
    img = canvas(W, H, CHAT_BG)
    rect(img, (700.0, 200.0, 940.0, 280.0), GREEN)    # 对方？不，绿气泡两条
    rect(img, (520.0, 320.0, 760.0, 400.0), WHITE)    # 真白气泡
    rect(img, (700.0, 600.0, 940.0, 660.0), GREEN)
    screen = make_screen(img, [])
    bubbles = screen.profile.box("bubbles", screen.win)
    bx0, by0, bx1, by1 = bubbles
    rect(img, (bx0, by0 + 4, bx1, by0 + 20), WHITE)   # 横贯泡泡区顶部的白带（镶边）
    rect(img, (bx1 - 30, by0, bx1, by1), WHITE)       # 贴右缘整高的白边（镶边）
    boxes = screen.color_components(bubbles, cv_snapshot.is_green)
    white_boxes = screen.color_components(bubbles, cv_snapshot.is_white)
    assert len(boxes) == 2          # 真气泡不受影响
    assert len(white_boxes) == 1 and abs(white_boxes[0][0] - 520.0) < 4  # 只剩那条真白气泡，镶边整块不要


# ---- 微信适配器 -----------------------------------------------------------------------

def test_session_rows_names_dot_and_filled_anchor() -> None:
    img, world = list_scene()
    rows = cv_snapshot.session_rows(make_screen(img, world))
    assert [row.name for row in rows] == [f"联系人{i}" for i in range(10)]
    assert rows[3].flags == ("unread-dot",)
    assert all("unread-dot" not in row.flags for i, row in enumerate(rows) if i != 3)
    assert rows[7].unread == 2 and rows[7].flags == ()  # 数字角标：直接读数，不用红点兜底
    assert all(row.unread is None for i, row in enumerate(rows) if i != 7)
    assert rows[4].time_text == ""  # 时间没识别出来，行还在
    assert all(row.time_text == "14:03" for i, row in enumerate(rows) if i != 4)
    assert rows[0].preview == "预览0"


def test_input_state_reads_title_draft_and_send() -> None:
    img, world = chat_scene()
    state = cv_snapshot.input_state(make_screen(img, world))
    assert state.chat_name == "甲乙对话"
    assert state.value == "草稿一句"
    assert state.send_enabled is True


def test_messages_stop_at_the_measured_plate_top() -> None:
    """输入板拉高后，消息区下界要截到实测板顶，别把草稿读成一条消息。

    12-10 主人把板拉高到窗高的 0.62-0.99：布局档的消息区下界（0.82 窗高）整个落进板里，
    板里的草稿行会被当成最后一条消息（发件箱核对、事件尾巴比对都会跟着错）。
    自建画布：chat_scene 的气泡固定压在 600-660，压不住这条边界。"""
    img = canvas(W, H, CHAT_BG, scale=2.0)
    rect(img, (485, 55, W, 600), WHITE, scale=2.0)           # 聊天白底
    rect(img, (485, 600, W, H), LIST_BG, scale=2.0)          # 底部工具条灰
    rect(img, (505, 610, 960, 800), WHITE, scale=2.0)        # 高输入板：顶 610，伸进 0.82 窗高 (676.5)
    line = (223, 223, 223)
    rect(img, (505, 610 - 0.5, 960, 610), line, scale=2.0)
    rect(img, (505, 800, 960, 800.5), line, scale=2.0)
    rect(img, (700, 200, 940, 280), GREEN, scale=2.0)        # 一条我方消息
    world = [("甲乙对话", 700.0, 45.0), ("我说的", 820.0, 240.0), ("草稿一句", 700.0, 624.0)]
    screen = make_screen(img, world)
    texts = [m.text for m in cv_snapshot.messages(screen)]
    assert texts == ["我说的"]


def test_sent_message_tail_ignores_draft() -> None:
    """板矮（标准档）时消息区照旧覆盖到 0.82 窗高：不能因为截板把最后一条真消息也裁掉。"""
    img, world = chat_scene()   # 板 700-766，草稿 750
    texts = [m.text for m in cv_snapshot.messages(make_screen(img, world))]
    assert texts == ["我说的", "你说的", "12:30", "再一条"]


def test_messages_split_by_bubble_color_and_carry_time() -> None:
    img, world = chat_scene()
    messages = cv_snapshot.messages(make_screen(img, world))
    assert [(m.role, m.text) for m in messages] == [
        ("right", "我说的"), ("left", "你说的"), (None, "12:30"), ("right", "再一条"),
    ]
    assert messages[0].is_time_marker is False and messages[2].is_time_marker is True
    assert messages[0].role_source == "pixel" and messages[0].role_confidence == pytest.approx(0.95)
    assert messages[0].time_text is None and messages[3].time_text == "12:30"


# ---- 融合层的兜底 -------------------------------------------------------------------

def test_sessions_falls_back_to_cv_when_the_tree_is_closed() -> None:
    img, world = list_scene()
    target = make_target(W, H, origin=(0.0, 0.0))
    root = FakeElement()  # 界面树关着：什么都读不到
    perceiver = fusion.Perceiver(
        target=target, frames=FakeFrameSource(make_frame(img, target)), ax=FakeAX(root),
        ocr=WorldOCR(world), trace=MemoryTrace(), refresher=lambda t: t,
        screen_locked=lambda: False,
    )
    result = perceiver.sessions()
    assert result.ok and result.source == "cv" and "cv:fallback" in result.fallbacks
    assert [row.name for row in result.data] == [f"联系人{i}" for i in range(10)]


def test_sessions_without_a_frame_stays_honest() -> None:
    from wechat_perception.errors import FrameError

    root = FakeElement()
    target = make_target(W, H, origin=(0.0, 0.0))
    perceiver = fusion.Perceiver(
        target=target, frames=FakeFrameSource(raise_with=FrameError("没有录屏权限")), ax=FakeAX(root),
        ocr=WorldOCR([]), trace=MemoryTrace(), refresher=lambda t: t,
        screen_locked=lambda: False,
    )
    result = perceiver.sessions()
    assert not result.ok and result.source == "ax" and result.data == []


def test_panel_split_survives_window_resize() -> None:
    """拉伸窗口上层零影响的核心测试：微信列表面板是固定宽，窗宽 1000→1400 面板线不动，
    面板自检按标题栏白条找到同一条线，会话行解析结果原样。"""
    img, world = list_scene(width=1400.0)
    target = make_target(1400.0, H, origin=(0.0, 0.0))
    screen = cv_snapshot.open_screen(make_frame(img, target), WorldOCR(world))
    # 锚点法（时间列）先命中：值可能比白占比法左 ~3pt，两条路都算「找到固定面板线」
    assert screen.win_list[2] == pytest.approx(485.0, abs=4.0)   # 不是整窗
    rows = screen.profile.box("list", screen.win_list)
    assert rows[0] == pytest.approx(61.0, abs=0.5)               # 列表常数仍在面板内换算（锚点线可偏 ~3pt）
    # 同一场景窄窗下解析出的行应逐字段一致
    img2, world2 = list_scene()
    target2 = make_target(W, H, origin=(0.0, 0.0))
    screen2 = cv_snapshot.open_screen(make_frame(img2, target2), WorldOCR(world2))
    a = [(r.name, r.unread, r.flags, r.time_text) for r in cv_snapshot.session_rows(screen)]
    b = [(r.name, r.unread, r.flags, r.time_text) for r in cv_snapshot.session_rows(screen2)]
    assert a == b
    assert "unread-dot" in a[3][2] and a[7][1] == 2   # 行3纯点（flags），行7数字角标（unread）


def test_title_picks_the_line_hugging_the_panel_edge() -> None:
    """浮窗压进聊天区时标题条里会有两行字：真标题贴面板缘，取最靠左的行，行高会挑错。"""
    img, world = chat_scene()
    world.append(("浮窗标题字更大", 800.0, 43.0))   # 更靠右、更高（框高 16 同 WorldOCR，位置在标题带内）
    screen = make_screen(img, world)
    state = cv_snapshot.input_state(screen)
    assert state.chat_name == "甲乙对话"


def test_input_state_ignores_the_send_label() -> None:
    """量出来的框含底部图标排：OCR 会把发送键读成「发送」——不能当草稿。

    否则发送后的清空核验（_wait_input_empty）永远看到"还没清空"，每一条发送都会
    判失败（12-10 活体验证：动态框一上，读回值直接从 None 变成「发送」）。"""
    img, world = chat_scene()
    world.append(("发送", 950.0, 770.0))     # 发送键的标签落在板内
    world.append(("⑨", 1120.0, 772.0))      # 麦克风被读成纯符号
    state = cv_snapshot.input_state(make_screen(img, world))
    assert state.value == "草稿一句"


def test_input_strip_found_by_feature() -> None:
    """输入框是底部白条这个特征找出来的，不是比例常数钉的。"""
    img, world = chat_scene()
    screen = make_screen(img, world)
    found = cv_snapshot.input_strip(screen)
    assert found is not None
    box, truncated, measured = found
    assert box[0] == pytest.approx(505.0, abs=3.0)
    assert box[2] == pytest.approx(930.0, abs=3.0)   # 白带的可见右缘=第一个非白物（合成里是发送键；真窗是框右缘）
    assert not truncated
    state = cv_snapshot.input_state(screen)
    assert state.value == "草稿一句"


def test_input_strip_measures_a_taller_plate() -> None:
    """输入板比别人高一截（12-10 同事机）：上下边线量出真实高度，草稿再靠上也要读到。

    事故：高度写死 0.845-0.93 窗高，对方输入框更高，第一行字落在框外读不到 →
    读回假阴性 → 撤字重打。边线画在哪，框就得量到哪。"""
    plate = (505.0, 668.0, 960.0, 800.0)     # 高 132pt，比标准档高、坐得也更靠上
    img, world = chat_scene(plate=plate, border=True, draft_cy=690.0)   # 草稿在框顶附近
    screen = make_screen(img, world)
    found = cv_snapshot.input_strip(screen)
    assert found is not None
    box, _, measured = found
    assert measured and box[1] == pytest.approx(plate[1], abs=2.0)
    assert box[3] == pytest.approx(plate[3], abs=2.0)
    assert cv_snapshot.input_state(screen).value == "草稿一句"


def test_input_strip_says_when_the_plate_top_is_only_a_seed_band() -> None:
    """量不到板缘时明说：框顶只是种子带的位置，不是板缘（12-11 幻影事件的教训）。

    语音提示态下面板没有可量的边线结构，input_strip 退回比例框——调用方得知道
    这个框顶是编的，不能拿去当板缘收窄气泡区。"""
    img, world = chat_scene()
    found = cv_snapshot.input_strip(make_screen(img, world))
    assert found is not None and found[2] is False          # 没画边线：量不到
    img, world = chat_scene(border=True)
    found = cv_snapshot.input_strip(make_screen(img, world))
    assert found is not None and found[2] is True           # 画了边线：实测到


def test_messages_never_report_the_input_hint() -> None:
    """输入区的占位提示（「长按触控板 语音输入」）不是消息，量没量到板都不能出树。

    12-11 幻影事件：提示常驻后一显一隐，基线一变就当 left 消息报给 agent。
    两层各管一段：量到板缘靠截（板顶之下的都不看），量不到靠占位过滤。"""
    hint = "长按触控板 语音输入"
    plate = (505.0, 660.0, 960.0, 800.0)                     # 比布局档下界（0.82 窗高=676.5）更高的板
    # 板缘实测：截到板顶，提示（在板顶之下）根本不进识别带
    img, world = chat_scene(plate=plate, border=True, draft_cy=672.0)
    world = [(hint, 700.0, 672.0) if text == "草稿一句" else (text, x, y) for text, x, y in world]
    msgs = cv_snapshot.messages(make_screen(img, world), "甲乙对话")
    assert all("语音输入" not in m.text for m in msgs)
    # 板缘量不到：提示行落进布局档下界之内，靠占位过滤兜住
    img, world = chat_scene(plate=plate, border=False, draft_cy=672.0)
    world = [(hint, 700.0, 672.0) if text == "草稿一句" else (text, x, y) for text, x, y in world]
    screen = make_screen(img, world)
    msgs = cv_snapshot.messages(screen, "甲乙对话")
    assert all("语音输入" not in m.text for m in msgs)
    assert any(m.text == "再一条" for m in msgs)             # 别误伤真消息
    assert cv_snapshot.input_state(screen).value is None     # 草稿读数同样不认提示


def test_placeholder_fuzzy_covers_the_trackpad_variant() -> None:
    assert cv_snapshot._placeholderish("长按触控板 语音输入")
    assert cv_snapshot._placeholderish("长按鼠标语音输入")
    assert cv_snapshot._placeholderish("长按触控板语普输入")   # OCR 噪字
    assert not cv_snapshot._placeholderish("约好三点碰头")


def test_input_strip_measures_a_short_plate() -> None:
    """矮输入框（标准档只有 66pt）也要按边线量出来，不能比比例档高。"""
    plate = (505.0, 720.0, 960.0, 780.0)
    img, world = chat_scene(plate=plate, border=True, draft_cy=750.0)
    screen = make_screen(img, world)
    box, _, _m = cv_snapshot.input_strip(screen)
    assert box[1] == pytest.approx(plate[1], abs=2.0)
    assert box[3] == pytest.approx(plate[3], abs=2.0)


def test_input_strip_falls_back_when_no_border_lines() -> None:
    """没有边线可量（贴纸背景/半绘帧）：退回比例档，不报错、不把框量到天上去。"""
    img, world = chat_scene()   # 不画边线
    screen = make_screen(img, world)
    box, truncated, _measured = cv_snapshot.input_strip(screen)
    assert box[1] == pytest.approx(0.845 * H, abs=1.0)
    assert box[3] == pytest.approx(0.93 * H, abs=1.0)


def test_input_strip_follows_a_rescaled_window() -> None:
    """换屏/缩放变了（1x 外接屏）：pt 坐标和像素的换算跟着帧走，量出来的还是那块板。"""
    plate = (505.0, 668.0, 960.0, 790.0)
    img, world = chat_scene(plate=plate, border=True, draft_cy=690.0, scale=1.0)
    target = replace(make_target(W, H, origin=(0.0, 0.0)), scale=1.0)
    screen = cv_snapshot.open_screen(make_frame(img, target), WorldOCR(world))
    found = cv_snapshot.input_strip(screen)
    assert found is not None
    box, _, _measured = found
    assert box[1] == pytest.approx(plate[1], abs=3.0)
    assert box[3] == pytest.approx(plate[3], abs=3.0)


def test_send_region_follows_the_plate_bottom() -> None:
    """发送键框跟着实测板的底缘走，不跟窗高比例走（12-10 主人把输入框拉高后的事故形态）。

    拉高后按钮从 0.885 窗高挪到板底附近，固定比例框只罩住按钮上部、再高一点就整块落空——
    空框时按钮是灰的看不出来，粘贴文件卡那步的「卡片进没进去」靠这块绿，会假报
    paste_no_effect。板高变了，框跟着板底走。"""
    tall = (505.0, 668.0, 960.0, 800.0)
    img, world = chat_scene(plate=tall, border=True, draft_cy=690.0)
    screen = make_screen(img, world)
    region = cv_snapshot.send_region(screen)
    # 合成场景的绿按钮在 (930,735)-(980,795)：框要罩得住它
    assert region[3] == pytest.approx(tall[3] - 4.0, abs=2.0)
    assert region[1] <= 760.0 <= region[3]
    assert region[2] >= 980.0
    assert screen.count_where(region, cv_snapshot.is_send_green) >= 30
    assert cv_snapshot.input_state(screen).send_enabled is True

    short = (505.0, 700.0, 960.0, 780.0)
    img2, world2 = chat_scene(plate=short, border=True, draft_cy=750.0)
    region2 = cv_snapshot.send_region(make_screen(img2, world2))
    assert region2[3] == pytest.approx(short[3] - 4.0, abs=2.0)
    assert region2[3] < region[3]   # 板矮了，框跟着上移


def test_truncated_input_strip_means_blocked() -> None:
    """内嵌面板盖住聊天侧右半：输入条白带右缘从 0.96 缩到 0.70 窗宽——截断即盖住的证据。"""
    img, world = chat_scene()
    rect(img, (700.0, 100.0, 990.0, 760.0), (247, 247, 247))   # 面板压进来，盖掉输入条右段和发送键
    screen = make_screen(img, world)
    found = cv_snapshot.input_strip(screen)
    assert found is not None and found[1]                       # 白带被截断
    assert cv_snapshot.chat_blocked(screen)


def test_preview_band_does_not_steal_the_neighbor_line(tmp_path=None) -> None:
    """列表移位错位时（锚点插到两行中间），预览带收进 ±0.45 行距就不会把邻行的长预览捞成自己的。"""
    world = []
    y0 = 90.0
    for i in range(4):
        cy = y0 + i * 60.0
        world.append((f"联系人{i}", 160.0, cy - 10.0))
        world.append(("本行自己的短预览" if i == 1 else f"预览{i}", 210.0, cy + 12.0))
        world.append(("14:03", 430.0, cy))
    # 邻行的超长预览：落在行 1 中心下方 40pt（旧宽带 ±47 会捞到，新紧带 ±27 不会）
    world.append(("邻行的非常非常长的预览文字这一条很长", 240.0, y0 + 60.0 + 40.0))
    img = canvas(W, H, LIST_BG)
    rect(img, (485, 0, W, 55), WHITE)
    rect(img, (485, 55, W, H), WHITE)    # 聊天面板底白：边界检测的特征
    target = make_target(W, H, origin=(0.0, 0.0))
    screen = cv_snapshot.open_screen(make_frame(img, target), WorldOCR(world))
    rows = cv_snapshot.session_rows(screen)
    mine = next((r for r in rows if r.name == "联系人1"), None)
    assert mine is not None and mine.preview == "本行自己的短预览"


def test_ocr_same_frame_same_box_runs_once() -> None:
    """同帧同区域的识别只跑一次：一次发送会对同一帧的标题带反复读，重跑是纯浪费。"""
    calls: list[tuple] = []

    class CountingOCR:
        def recognize(self, frame, box):
            calls.append(box)
            return [OcrLine("标题", 1.0, (100.0, 10.0, 180.0, 26.0))]

    img = canvas(W, H, CHAT_BG)
    target = make_target(W, H, origin=(0.0, 0.0))
    screen = cv_snapshot.open_screen(make_frame(img, target), CountingOCR())
    box = (0.0, 0.0, 400.0, 60.0)
    first = screen.ocr(box)
    second = screen.ocr(box)
    # 同框只识别一次（open_screen 的锚点带会多识一次，是另一个框）
    assert calls.count((0.0, 0.0, 400.0, 60.0)) == 1
    assert first == second and first[0].text == "标题"
    assert screen.ocr((0.0, 0.0, 400.0, 61.0))  # 区域不同要重跑
    assert len(calls) == 3   # 锚点带 + 查询框 + 变框


def test_row_selected_needs_the_emerald_band() -> None:
    """选中行的底绿是 4.2 实测的墨绿 RGB(24,172,113)：占行右侧带三成以上算选中。
    未选中（灰白）不算；气泡那种浅绿 (#95EC69) 也不算——R 太高过不了门。"""
    SELECTION = (24, 172, 113)
    row = (110.0, Y0 - 29.0, W, Y0 + 29.0)
    img = canvas(W, H, LIST_BG)
    rect(img, (485, 0, W, 55), WHITE)
    rect(img, row, SELECTION)
    assert cv_snapshot.row_selected(make_screen(img, []), row) is True

    img = canvas(W, H, LIST_BG)
    rect(img, (485, 0, W, 55), WHITE)
    assert cv_snapshot.row_selected(make_screen(img, []), row) is False

    img = canvas(W, H, LIST_BG)
    rect(img, (485, 0, W, 55), WHITE)
    rect(img, row, GREEN)
    assert cv_snapshot.row_selected(make_screen(img, []), row) is False


# ---- 分界线锚点投票版（12-10 王雷轮：白占比法 6/7 帧返 None，时间列锚点实测 Δ≤0.7pt）----

def _anchor_screen(world, *, rgba=None):
    img = rgba if rgba is not None else canvas(W, H, LIST_BG)
    return cv_snapshot.CVScreen(make_frame(img, make_target(W, H)), WorldOCR(world), cv_snapshot.DEFAULT_PROFILE)


def test_panel_split_anchor_time_column_wins():
    # 时间列右缘 = 中心 380 + 半框 40 = 420；聊天区两个时间聚不成更大的簇（也在 0.45W 带外被挡）
    world = [("10:40", 380.0, 100.0), ("10:39", 380.0, 160.0), ("05:55", 380.0, 220.0)]
    split = cv_snapshot.detect_panel_split_anchor_pt(_anchor_screen(world))
    assert split == pytest.approx(420.0 + 12.0, abs=1.0)  # 右缘中位数 + split_margin_pt


def test_panel_split_anchor_takes_leftmost_on_tie():
    # 两簇一样大（各 2 个）→ 取更靠左的（列表列永远在聊天区时间分隔的左边）
    world = [("10:40", 380.0, 100.0), ("10:39", 380.0, 160.0),
             ("10:01", 300.0, 300.0), ("10:02", 300.0, 360.0)]
    split = cv_snapshot.detect_panel_split_anchor_pt(_anchor_screen(world))
    assert split == pytest.approx(340.0 + 12.0, abs=1.0)


def test_panel_split_anchor_none_without_times():
    world = [("王雷", 200.0, 100.0), ("搜索", 100.0, 25.0)]
    assert cv_snapshot.detect_panel_split_anchor_pt(_anchor_screen(world)) is None


def test_open_screen_falls_back_to_white_column():
    # 没有时间行、左灰右白 → 锚点法 None，白占比法接住，下游照常拿到分界
    img = canvas(W, H, LIST_BG)
    rect(img, (485.0, 0.0, W, H), WHITE)
    screen = cv_snapshot.open_screen(make_frame(img, make_target(W, H)), WorldOCR([]))
    assert screen.win_chat[0] == pytest.approx(485.0, abs=12.0)
