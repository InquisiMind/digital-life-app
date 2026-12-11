"""微信的 CV 适配器：把通用元素化（cv_provider）解读成微信的界面语义。

这里只放微信知道的东西——布局比例档、气泡颜色、会话列表的行文结构；通用原语都在
wechat_perception.cv_provider。比例档是"窗口内比例"，微信 4.2 实测；版本换了重新标定一次，
存成 JSON 用 load_profile 读回来。本模块只读，不发指令。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass

from wechat_perception.cv_provider import CVScreen, LayoutProfile
from wechat_perception.ocr_provider import OcrLine
from wechat_perception.types import INDETERMINATE, READY, Box, Layout, Message

TIME_PAT = re.compile(r"(?:昨天|前天|星期[一二三四五六日天]|\d{1,2}/\d{1,2})?\s*\d{1,2}:\d{2}")
DATE_ONLY_PAT = re.compile(r"^(昨天|前天|星期[一二三四五六日天]|\d{1,2}/\d{1,2})$")

_TIME_PATTERNS = (
    re.compile(r"^([01]?\d|2[0-3]):[0-5]\d$"),
    re.compile(r"^(昨天|前天)$"),
    re.compile(r"^(星期|周)[一二三四五六日天]$"),
    re.compile(r"^\d{1,2}月\d{1,2}日$"),
    re.compile(r"^\d{4}年\d{1,2}月\d{1,2}日$"),
)
_MEMBER_COUNT = re.compile(r"[（(]\d+[)）]\s*$")


@dataclass(frozen=True)
class SessionRow:
    """会话列表里的一行。unread 来自截图 OCR（头像右上的数字角标）或红点标记。"""

    name: str
    preview: str
    time_text: str
    unread: int | None
    muted: bool
    pinned: bool
    frame: Box
    flags: tuple[str, ...] = ()
    """认出来的标记，例如 "unread-dot"（红点无数字）。"""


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


def normalize_chat_name(name: str | None) -> str:
    """比较"标题是不是这个人"之前先归一：去空白，去末尾的群成员数“(数字)”。"""
    return _MEMBER_COUNT.sub("", re.sub(r"\s+", "", name or ""))


def chat_name_matches(actual: str | None, expected: str) -> bool:
    return normalize_chat_name(actual) == normalize_chat_name(expected)

DEFAULT_PROFILE = LayoutProfile(
    app="wechat",
    version="4.2",
    regions={
        # 比例框 (x, y, w, h)，y 从上往下。微信 4.2 主窗实测（837 基线窗）。
        # 参照系（2026-12-08 窗口拉宽事故）：面板自检成功时左侧框按列表面板
        # [0, panel_w]、右侧按聊天面板 [panel_w, win_w] 解释——列表面板宽固定、
        # 不随窗口伸缩，拉伸缩小拖动都不影响。换算：左 ×837/400，右 (×837−400)/437。
        # 自检失败退回整窗参照，即下面的基线数值。
        "nav": (0.105, 0.0, 0.138, 1.0),
        "list": (0.126, 0.0, 0.874, 1.0),  # 左缘 0.126（50pt），宽 0.874=1-0.126：box 是宽语义，
                                           # w=1.0 会把右缘推出面板一个左缘（12-09 拖宽面板事故：
                                           # 右缘超出 85pt，聊天区文字渗进列表框）。右缘=面板右。
        "search": (0.211, 0.018, 0.523, 0.032),
        "chat": (0.0, 0.0, 1.0, 1.0),
        # 标题贴面板缘：窄条只装真标题，右侧浮窗（独立聊天窗/小程序页）抢不走
        "title": (0.005, 0.02, 0.45, 0.08),
        # 输入区右缘收在 0.807（再往右是发送键，"发送"会被当成草稿）；
        # 下缘收在 0.93（底下是表情/加号那排图标，OCR 会认成杂字符）
        "input": (0.042, 0.845, 0.766, 0.085),
        "send": (0.856, 0.885, 0.115, 0.085),
        "bubbles": (0.023, 0.15, 0.977, 0.67),
    },
    fractions={
        "panel_detect": 1,       # 每帧自检面板边界（标题栏白条特征）；失败退回整窗参照
        "split_margin_pt": 12.0,  # 锚点法：时间列右缘中位数 → 分界线的固定边距。
                                  # 12-10 七帧标定：时间右缘 349.3，真分界 361.0（唯一一帧
                                  # 白占比法也对的 B 帧）→ 361.0-349.3=11.7 ≈ 12pt
        "panel_fallback_pt": 397,  # 自检失败时列表面板的兜底宽（pt）。面板宽固定、不随窗口
                                   # 伸缩（4.2 实测 397），整窗比例当参照会把搜索框算进工具栏
        "pitch": 0.073,          # 一行会话的高度（占窗高）
        "name_min_pt": 118,      # 名字列的最左界（绝对 pt）。头像列尺寸固定，不随面板宽伸缩——
                                 # 旧键 name_min_x 是面板比 0.293（400pt 面板≈117pt），面板拖宽到
                                 # 638pt 后变成 187pt，把短名字（C.LS 134pt）全滤进兜底池（12-09）。
        "badge_max_pt": 140,     # 未读数字角标的最右界（绝对 pt）：活体实测角标在头像右上
                                 # （485 面板比 0.268≈130pt），旧键是面板比 0.14，拖宽同理漂移。
        "name_dy": 0.022,        # 名字行与行中心的纵向容差
        "time_col": 0.30,        # 时间列粗滤下界（占面板宽；只挡头像/名字区，真判据是时间
                                 # 正则）。曾经 0.55——12-09 用户把面板拖宽到 638pt 后，时间列
                                 # 落在面板比 0.478，0.55 把全列锚点滤成 0 行（整个感知变瞎）。
                                 # 粗滤别卡紧：聊天区时间已被框右缘挡住，搜索栏被 strip_top 挡住，
                                 # 这里只负责不把名字行当锚点。原始事故（0.73 差半像素清零）同理：
                                 # 这道门槛永远别比真实时间列更紧。原注释留档：真实时间列在
                                 # 旧 400pt 面板比 0.729，门槛 0.73 差半像素就把全列滤成 0 行，
                                 # 这里只是
                                 # 预滤，放宽松到 0.55，正则兜底。
        "badge_max_x": 0.293,    # 未读数字角标的最右界（面板比）。4.2.1 活体实测：数字角标
                                 # 圆心距面板左 106pt（比 0.265），名字列从 0.293 起——数字路尽力而为
        "badge_red_x0": 0.126,   # 红底探针的横带（面板比）：数字角标在头像右上（50–115pt），
        "badge_red_x1": 0.303,   # 纯点在头像左上（53–81pt）——一条带全罩
        "badge_red_dy0": 0.030,  # 红底探针的纵带：角标/圆点都悬在行中心上方，圆心约 0.010 个窗高
        "badge_red_dy1": -0.002,
        "sel_x": 0.60,           # 选中行亮度采样：行框内、自面板比 0.60 到行右缘（旧值 0.55
                                 # 是窗比，采样悬在聊天区，活体上永远选不中——顺手修掉）
        "min_visible_pt": 14.0,  # 气泡高过这个点数才敢说左右方向
    },
)


def detect_panel_split_pt(screen) -> float | None:
    """列表面板与聊天面板的边界——按「灰底列表 → 白底聊天」的列分类找，不按比例、不按最陡跳变。

    每列统计白色像素（min(RGB)≥246）的整高占比：列表侧灰底白字占比≈0；聊天侧白底
    加白气泡，占比 0.68–0.98。判据：从左往右找最小的 x，使 x 窗（40 列中位数）白占比
    ≥0.40，且一直到 0.90W 每个窗都 ≥0.35——「从这列起右边整片都是白的」。
    为什么不用别的：12-09 两轮实证——中带列亮度法被聊天内容骗（暗色链接卡的边缘
    比面板边界更陡，边界被认到窗口一半，整个感知变瞎）；标题栏带法被黑色演示胶囊
    骑断。白占比是整列统计，气泡多厚、胶囊多黑都只是几行，压不塌整列。
    找不到（单面板窗、异常帧）返回 None，调用方退回整窗参照。"""
    try:
        import numpy as np

        px = screen.pixels()[:, :, :3]
    except Exception:
        return None
    h, w = px.shape[:2]
    if w < 300 or h < 200:
        return None
    frac = (px.min(axis=2) >= 246).mean(axis=0)
    win = 40
    run_end = int(w * 0.90)
    lo, hi = int(w * 0.12), int(w * 0.55)

    def window_frac(a: int) -> float:
        a = max(0, min(a, w - win))
        return float(np.median(frac[a:a + win]))

    edge_px = None
    for x in range(lo, hi):
        if window_frac(x) < 0.40:
            continue
        if all(window_frac(xx) >= 0.35 for xx in range(x, run_end - win, 20)):
            edge_px = x
            break
    if edge_px is None:
        return None
    # 细化：±60 列内找第一列白占比过半的（分类无窗口模糊，精度回到单列）
    refined = edge_px
    for xx in range(max(0, edge_px - 60), min(w - 1, edge_px + 40)):
        if frac[xx] >= 0.5:
            refined = xx
            break
    edge_pt = screen.frame.to_global(refined, 0)[0]
    width_pt = screen.win[2] - screen.win[0]
    panel_w = edge_pt - screen.win[0]
    if not (0.20 * width_pt <= panel_w <= 0.60 * width_pt):
        return None   # 边界跑出这个区间就不是「列表｜聊天」的分界
    return panel_w


def detect_panel_split_anchor_pt(screen) -> float | None:
    """分界线锚点投票版：时间戳列共识，颜色无关。

    时间戳只在列表面板右缘成列：右对齐、同一 x、上下排开（12-10 七帧实测：右缘
    349.3±0.1pt、13 个成员；窗口拖动 110pt、换 4 个会话开着都不动）。对窗口左半带
    OCR 一次，时间样式的行按右缘聚类（±8pt），取最大簇（平局取左——聊天区的时间
    分隔也在别的 x 成簇，靠左的永远是列表列）右缘中位数 + 固定边距（split_margin_pt，
    七帧标定 12pt）= 分界。同簇不足 2 个 → None，调用方退白占比法。

    为什么换锚点：白占比法同一批帧 6/7 返 None（聊天顶贴大视频卡、搜索聚焦时整列
    判不白），退整窗参照后标题带套住搜索框，读回杂字把切换守卫逼拦（12-10 实弹轮
    三连拦）。锚点跟颜色无关，35 个稳定元素实测拖动/换会话 Δ≤0.7pt。代价是每帧多
    一次左半带 OCR（Vision ~0.3s，缓存按帧共享）。"""
    left, top, right, bottom = screen.win
    band = (left, top, left + (right - left) * 0.45, bottom)
    edges = []
    for line in screen.ocr(band):
        text = (line.text or "").strip()
        if not TIME_PAT.search(text) or DATE_ONLY_PAT.match(text) or len(text) > 16:
            continue
        edges.append(line.box[2])
    if len(edges) < 2:
        return None
    edges.sort()
    best: list[float] = []
    i = 0
    while i < len(edges):
        j = i
        while j + 1 < len(edges) and edges[j + 1] - edges[j] <= 8.0:
            j += 1
        cluster = edges[i:j + 1]
        if len(cluster) > len(best):
            best = cluster   # 严格大于：平局保留更靠左的簇（列表列）
        i = j + 1
    if len(best) < 2:
        return None
    margin = screen.profile.num("split_margin_pt", 12.0)
    panel_w = best[len(best) // 2] - screen.win[0] + margin
    width_pt = screen.win[2] - screen.win[0]
    if not (0.20 * width_pt <= panel_w <= 0.60 * width_pt):
        return None   # 边界跑出这个区间就不是「列表｜聊天」的分界
    return panel_w


_SPLIT_CACHE: dict[tuple[int, float, float, float], tuple[float, float]] = {}
"""锚点分界缓存：(window_id, 窗宽, 窗高, 缩放) → (panel_w, 记录时刻)。

键带缩放：窗口从 1x 外接屏挪到 2x 内置屏，pt 尺寸不变时旧键会命中，
跨屏那几秒的几何不该跨缩放复用（12-10 同事机线索）。

分界=列表面板宽，拖动/拉伸窗口都不变（12-10 七帧实测），换窗或拖面板分隔才变；
TTL 兜「同窗同尺寸但人拖了分隔」的长尾——过期自动重测，错也只错 TTL 内且方向安全
（读不对守卫拦，不会发错）。稳态时省掉每帧 ~0.3-0.5s 的锚点带 OCR（12-10 FTZ 轮
15.4s vs 上午同路 13.4s 的差主要就是它）。"""
SPLIT_CACHE_TTL_S = 30.0


def open_screen(frame, ocr, profile: LayoutProfile | None = None) -> CVScreen:
    screen = CVScreen(frame, ocr, profile or DEFAULT_PROFILE)
    if screen.profile.num("panel_detect", 0):
        key = (int(getattr(frame.target, "window_id", -1)),
               round(screen.win[2] - screen.win[0]), round(screen.win[3] - screen.win[1]),
               round(float(getattr(frame.target, "scale", 1.0) or 1.0), 1))
        hit = _SPLIT_CACHE.get(key)
        panel_w = hit[0] if hit is not None and time.monotonic() - hit[1] <= SPLIT_CACHE_TTL_S else None
        if panel_w is None:
            panel_w = detect_panel_split_anchor_pt(screen)
            if panel_w is not None:
                _SPLIT_CACHE[key] = (panel_w, time.monotonic())
        if not panel_w:
            panel_w = detect_panel_split_pt(screen)   # 白占比法兜底（时间列没成列时）
        if panel_w:
            left, top, right, bottom = screen.win
            screen.win_list = (left, top, left + panel_w, bottom)
            screen.win_chat = (left + panel_w, top, right, bottom)
    return screen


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


def is_row_selection_green(rgb):
    """会话行选中态的底绿（4.2 实测 ≈ RGB(24,172,113) 一带）：G 明显压过 R，B 居中。
    和气泡的浅绿 (#95EC69) 不是一回事——那个 R 高，过不了 r<110 这道门。"""
    r = rgb[..., 0]
    g = rgb[..., 1]
    b = rgb[..., 2]
    return (g > 130) & (g < 230) & (r < 110) & (b > 60) & (b < 200) & ((g - r) > 60)


def row_selected(screen: CVScreen, row_box: Box) -> bool:
    """会话行是不是选中态。行右侧 60%（避开头像）取带，绿底占比过三成算选中。
    选中=右侧正开着这个会话；对已选中的行再点一次，微信会把右侧收起（12-09 用户实证）。"""
    x0, y0, x1, y1 = row_box
    w, h = x1 - x0, y1 - y0
    probe = (x0 + 0.40 * w, y0 + 0.15 * h, x1 - 0.04 * w, y1 - 0.15 * h)
    total = max(1.0, (probe[2] - probe[0]) * (probe[3] - probe[1]))
    return screen.count_where(probe, is_row_selection_green) / total > 0.30


def is_red(rgb):
    """未读圆点那种红。"""
    r = rgb[..., 0]
    return (r > 150) & (rgb[..., 1] < 90) & (rgb[..., 2] < 90)


def is_overlay_gray(rgb):
    """内嵌面板（视频号/小程序半屏）的底色 (247,247,247)，和聊天底 (240,240,242)、白气泡 (255) 都不同。"""
    return (abs(rgb[..., 0] - 247) <= 2) & (abs(rgb[..., 1] - 247) <= 2) & (abs(rgb[..., 2] - 247) <= 2)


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
    win = screen.win_list
    left, top, right, bottom = win
    width = right - left
    height = bottom - top
    list_box = screen.profile.box("list", win)
    lx0, _, lx1, _ = list_box

    # 时间列：列表右侧那条窄带。顶缘收到搜索栏之下、右缘收到列表末尾——
    # 再往右是聊天区的时间戳、往上搜索栏图标、往下溢出的预览，都可能被当成行锚点。
    # 4.2.1 实测：这条窄带（~90px 宽）单独裁出来识别，Vision 一行都读不出；
    # 整表一起识别时间行却读得好好的。所以只识整表一次，时间行按 x 滤出来。
    time_x = lx0 + screen.profile.num("time_col", 0.72) * (lx1 - lx0)
    strip_top = top + screen.profile.num("list_top", 0.055) * height
    all_lines = screen.ocr(list_box)
    time_lines = [line for line in all_lines
                  if time_x <= CVScreen.line_cx(line) <= lx1 and CVScreen.line_cy(line) >= strip_top]

    def is_time_anchor(text: str) -> bool:
        text = text.strip()
        return bool(TIME_PAT.fullmatch(text) or DATE_ONLY_PAT.match(text))

    anchors = sorted(CVScreen.line_cy(line) for line in time_lines if is_time_anchor(line.text))
    pitch_pts = screen.profile.num("pitch", 0.073) * height
    anchors = CVScreen.fill_gaps(anchors, min_gap=0.03 * height, max_gap=0.10 * height, expected=pitch_pts)
    if not anchors:
        return []

    half = pitch_pts * 0.52
    rows: list[SessionRow] = []
    for anchor in anchors:
        band = [line for line in all_lines
                if abs(CVScreen.line_cy(line) - anchor) < half * 1.5]
        if not band:
            continue  # 时间锚点附近没有任何文字：不会有这样的会话行
        center = anchor  # 锚点就是行心（时间行和名字行同一行高）
        row_box: Box = (lx0, center - half, lx1, center + half)
        # 时间行取离行心最近的那个锚——带比行距宽，列表移位时邻行的时间会渗进来，
        # 取「第一个命中」会拿到邻行的（12-08 晚：别的群的行跳到顶，整列下移半行，
        # FTZ 槽位的时间/预览全是邻行的，造出假事件）。
        time_candidates = [line for line in band if is_time_anchor(line.text)]
        time_line = min(time_candidates, key=lambda line: abs(CVScreen.line_cy(line) - center)) if time_candidates else None
        rest = [line for line in band if line is not time_line]
        if not rest:
            continue
        # 名字行是带上最靠上的一行（微信行文：第一行名字，下面才是预览）。
        # 先过 x 过滤：左缘 0.14 以内是头像和未读角标区，角标"3"比名字行还高，会被当成名字。
        # 只在名字线高度内选，预览溢出的碎片和别行的漏网文字进不来
        min_x = screen.profile.num("name_min_pt", 100.0)
        on_name_line = [line for line in rest
                        if abs(CVScreen.line_cy(line) - center) < screen.profile.num("name_dy", 0.022) * height
                        and CVScreen.line_cx(line) - left > min_x]
        pool = on_name_line or rest
        name_line = min(pool, key=lambda line: line.box[1])
        name = name_line.text
        # 未读角标：头像右上那片里的短纯数字行就是未读数（微信把数字画在红底上，
        # OCR 读的是白字）。角标比名字行高、比名字列靠左，x 界单独一档（badge_max_x）；
        # 纵向只认行中心上方那一小段——识别带比行距宽，下一行的角标会渗进上一行的带里。
        badge_max_x = screen.profile.num("badge_max_pt", 62.0)
        badge_dy0 = screen.profile.num("badge_red_dy0", 0.032) * height
        badge_dy1 = screen.profile.num("badge_red_dy1", 0.005) * height
        badge_line = next((line for line in band
                           if line.text.strip().isdigit() and len(line.text.strip()) <= 3
                           and CVScreen.line_cx(line) - left < badge_max_x
                           and -badge_dy0 < CVScreen.line_cy(line) - center < badge_dy1), None)
        unread = int(badge_line.text) if badge_line else None
        # 预览收进 ±0.45 行距的紧带：名字行下面那条才是本行预览，宽带会把邻行的长预览
        # 捞进来（带内取最长，邻行更长必赢）——列表一移位就造出「FTZ 收到别的群的消息」。
        preview_half = pitch_pts * 0.45
        others = [line for line in rest
                  if line is not name_line and line is not badge_line
                  and abs(CVScreen.line_cy(line) - center) < preview_half]
        preview = max(others, key=lambda line: len(line.text)).text if others else ""
        flags: tuple[str, ...] = ()
        if unread is None and _unread_dot(screen, row_box):
            flags = ("unread-dot",)
        if name:
            rows.append(SessionRow(name=name, preview=preview, time_text=time_line.text if time_line else "",
                                   unread=unread, muted=False, pinned=False, frame=row_box, flags=flags))
    return rows


def _unread_dot(screen: CVScreen, row_box: Box) -> bool:
    """行内头像右上那一片数红像素；够数就算有圆点。

    4.2.1 活体实测：未读角标（红底数字或纯红点）画在头像右上角，红盘横跨约
    0.084–0.097 个窗宽、圆心在行中心上方约 0.010 个窗高。红底白字的数字识别引擎
    经常不吐文本行，这片红像素才是主信号。
    """
    win = screen.win_list
    left, top, right, bottom = win
    height = bottom - top
    width = right - left
    cy = (row_box[1] + row_box[3]) / 2
    probe: Box = (left + screen.profile.num("badge_red_x0", 0.115) * width,
                  cy - screen.profile.num("badge_red_dy0", 0.032) * height,
                  left + screen.profile.num("badge_red_x1", 0.145) * width,
                  cy - screen.profile.num("badge_red_dy1", 0.005) * height)
    return screen.count_where(probe, is_red) >= 6


# ---- 聊天区 -------------------------------------------------------------------------

def chat_blocked(screen: CVScreen) -> bool:
    """微信内嵌面板（视频号/小程序半屏，不是独立 OS 窗，CGWindowList 看不见）盖住聊天侧右半时
    返回 True。它切过输入区右段和发送键：OCR 会把面板内容读成草稿（永远"清不掉"），
    点发送键会点到面板上，读回核验也会读到面板文字——盖着的时候聊天侧的读写都不可信，
    调用方应如实拒绝而不是硬来。特征：右半中部出现大面积面板底灰（12-08 活体量得 247,247,247，
    聊天底 240/白气泡 255 都不在带内）。"""
    left, top, right, bottom = screen.win_chat
    width, height = right - left, bottom - top
    probe = (left + 0.55 * width, top + 0.25 * height, left + 0.95 * width, top + 0.75 * height)
    sx, sy = screen.frame.scale_x, screen.frame.scale_y
    area = (probe[2] - probe[0]) * sx * (probe[3] - probe[1]) * sy   # 像素²，和 count_where 同单位
    gray = screen.count_where(probe, is_overlay_gray)
    if gray > 0.5 * area:
        return True
    found = input_strip(screen)                                     # 面板底色不典型时看输入条有没有被截断
    return bool(found and found[1])


BORDER_MIN, BORDER_MAX = 215, 245
"""输入板上下边线的灰度带（min 通道）。12-10 活体：边线 223-227，板内底 250。"""

BORDER_COVER = 0.50
"""一行里这条线要横跨板宽的比例。草稿字和工具栏图标只占少数列，过不了这道门。"""

MIN_PLATE_PT = 14.0
"""输入板最矮高度（pt）：低于这个只可能是识别错的线。"""

MAX_PLATE_FRAC = 0.40
"""输入板最高占窗高比例：再高就是把聊天区的什么线当成边了。"""

UI_LABELS = {"发送", "语音输入", "语音", "表情", "文件", "截图", "取消"}
"""输入板底部图标排上的 UI 标签。量出来的框（input_strip）含这一排，OCR 会把
「发送」读成一行字（12-10 活体），不当草稿——否则发送后的清空核验永远看到
"还没清空"。纯符号行（麦克风读成「⑨」）另由 _WORDISH 过滤。"""


def _plate_edges(mn, left_px: int, right_px: int, y_a: int, y_b: int, height_px: int) -> tuple[int | None, int | None]:
    """量输入板的上下边线（像素 y）。

    12-10 标定（活体 2930×1650、2 倍屏）：板内底 250、聊天底 250 都亮过亮门限，
    分不出板从哪开始；横贯板宽的中间灰（215-245）只出现在边界上。判据看「灰行
    的哪一侧接着亮底（248+）」：上边线下面是板内亮底，下边线上面是板内亮底。
    工具栏那种整片灰带两侧都不亮（贴着窗口底），自然不是板缘。灰线不苛求 1px
    （活体下边线实测 2-8px 带抗锯齿）——先归成灰段，再量段外 2-4px 处亮不亮。
    取最靠下的上边线、其下最靠上的下边线（矮板板顶在种子带里、高板板底在种子带
    里，两头都罩得住）。找不到返回 (None, None)，调用方退回比例档。"""
    if right_px - left_px < 40:
        return None, None
    rows = mn.shape[0]

    def frac(y: int, lo: int, hi: int) -> float:
        if y < 0 or y >= rows:
            return 0.0
        row = mn[y, left_px:right_px]
        return float(((row >= lo) & (row <= hi)).mean())

    def gray(y: int) -> bool:
        return frac(y, BORDER_MIN, BORDER_MAX) >= BORDER_COVER

    def bright(y: int) -> bool:
        return frac(y, 248, 255) >= BORDER_COVER

    def bright_near(y0: int, step: int, count: int = 3) -> bool:
        return any(bright(y0 + step * k) for k in range(2, 2 + count))

    runs: list[tuple[int, int]] = []
    y = 0
    while y < rows:
        if not gray(y):
            y += 1
            continue
        start = y
        while y + 1 < rows and gray(y + 1):
            y += 1
        runs.append((start, y))
        y += 1

    floor_top = max(0, int(0.30 * height_px))
    # 上边线取灰段的最后一行（灰段可能含抗锯齿），下边线取灰段的第一行：
    # 下边线常和下面的工具栏灰带连成一片（活体：边框 1623-1628 与工具栏 1642+
    # 之间只隔 10px 亮行；高倍屏下抗锯齿还会把两者粘上），用段首才是板缘本身。
    tops = [end for start, end in runs
            if floor_top <= start <= y_b and bright_near(end, +1)]
    bots = [start for start, end in runs
            if start >= y_a and bright_near(start, -1)]
    top_px = max(tops) if tops else None
    later = [y for y in bots if top_px is None or y > top_px + 2]
    bot_px = min(later) if later else None
    return top_px, bot_px


def input_strip(screen: CVScreen) -> tuple[Box, bool] | None:
    """按特征找输入框：底部一条大白带，竖向位置和高度都从画面实测。

    横向：0.845-0.93 窗高的种子带里逐列看"亮像素占比 ≥0.55"，从聊天面板左缘往右找
    长度 ≥0.10 窗宽的白段、左缘落在聊天面板左半的那条（12-09 变宽事故后从面板缘起扫）。
    竖向：从种子带向上下各找一条横贯板宽的 1px 边线（_plate_edges），量出板的真实
    上下缘。12-10 同事机教训：高度写死 0.845-0.93，对方输入框更高，第一行字落在
    框外读不到→假阴性→撤字重打。量不到边线就退回比例档，找不到白段返回 None。
    返回 (可见框, 右缘是否被截断, 板缘是否实测到)——内嵌面板/别的窗盖住右半时白带右缘自然缩短；
    第三位是给「拿框顶当板缘」的调用方的提醒：False 时框顶只是种子带的位置。
    """
    left, top, right, bottom = screen.win
    width, height = right - left, bottom - top
    try:
        px = screen.pixels()[:, :, :3]
    except Exception:
        return None
    h, w = px.shape[:2]
    sx, sy = screen.frame.scale_x, screen.frame.scale_y
    mn = px.min(axis=2)                                        # int16，整帧算一次
    y_a, y_b = int(0.845 * h), int(0.93 * h)
    bright = (mn[y_a:y_b] >= 248).mean(axis=0) >= 0.55     # 每列：种子带内亮像素占比
    # 从聊天面板左缘起扫（12-09 变宽事故：写死 0.32 窗宽的起点，窗变宽后越过输入框
    # 真左缘，草稿开头四个字被切在扫描起点之外——读回逐轮都恰好少 4 字，19 字读 15）
    x_start = max(0, int((screen.win_chat[0] - left) * sx))   # pt→px：从聊天面板左缘起扫
    runs: list[tuple[int, int]] = []                            # 白段 (起px, 止px)
    run = 0
    for x in range(x_start, w):
        if bright[x]:
            run += 1
        else:
            if run >= 0.10 * w:
                runs.append((x - run, x))
            run = 0
    if run >= 0.10 * w:
        runs.append((w - run, w))
    for left_px, right_px in runs:
        left_pt = left + left_px / sx
        chat_left, chat_right = screen.win_chat[0], screen.win_chat[2]
        if not (chat_left <= left_pt <= chat_left + 0.35 * (chat_right - chat_left)):
            continue   # 输入框的左缘必须在聊天面板左半（同是 pt，直接比）——再往左就是列表区
        right_edge_pt = left + right_px / sx                    # 白段自身的右缘（发送键/盖住物都是非白，自然断开）
        truncated = (right_edge_pt - left) < 0.75 * width       # 12-08 活体：全宽右缘 ~0.87 窗宽，被面板截到 0.65
        top_px, bot_px = _plate_edges(mn, left_px, right_px, y_a, y_b, h)
        measured = None
        if top_px is not None and bot_px is not None:
            plate_pt = (bot_px - top_px) / sy
            if MIN_PLATE_PT <= plate_pt <= MAX_PLATE_FRAC * height:
                measured = (top + top_px / sy, top + bot_px / sy)
        if measured is not None:
            box = (left_pt, measured[0], right_edge_pt, measured[1])
            return box, truncated, True
        # 量不到边线：退回种子带比例框。框顶只是带宽的位置，不是板缘——
        # 谁拿它当板顶用谁就被骗（12-11 语音提示态：框顶 0.845 窗高比布局档
        # 下界还深，气泡区因此伸进板里，占位提示被读成消息）。measured=False
        # 就是在提醒这件事。
        box = (left_pt, top + 0.845 * height, right_edge_pt, top + 0.93 * height)
        return box, truncated, False
    return None




PLACEHOLDERS = {"长按鼠标语音输入", "输入消息", "长按鼠标语音", "长按触控板语音输入"}


def _placeholderish(value: str) -> bool:
    """占位提示过滤：OCR 读它必有噪字（实测「语音」读成「语普」），精确集合匹配会漏。

    同长错至多 2 字、或互相包含，都算占位。真草稿撞上这几条短语的概率可忽略。
    """
    text = (value or "").replace(" ", "").replace("\n", "")
    if not text:
        return True
    for entry in PLACEHOLDERS:
        if text in entry or entry in text:
            return True
        if len(text) == len(entry) and sum(x != y for x, y in zip(text, entry)) <= 2:
            return True
    return False


def pick_title_lines(screen: CVScreen) -> list:
    """标题带的识别行，按高度再筛一遍。

    比例框的下沿（win_chat 高的 10%）伸进聊天区 40+pt：聊天顶上贴着大卡片时（视频卡、
    图片），卡片上的白色字幕会整段被识别进来，「取最靠左的行」就拿到卡片文字的碎片——
    12-09 李四轮的「王」/杂字/空读全来自这里。标题行贴框顶（行心在框高上半段），
    卡片字幕在下半段，按这个分。"""
    tb = screen.profile.box("title", screen.win_chat)
    top, bottom = tb[1], tb[3]
    return [line for line in screen.ocr(tb)
            if CVScreen.line_cy(line) < top + 0.5 * (bottom - top)]


def send_region(screen: CVScreen, plate: Box | None = None) -> Box:
    """发送键的框：竖向跟着实测输入板的底缘，横向贴聊天面板右缘。

    12-10 主人把输入框拉高后实证：按钮永远贴着输入板底部（板 663-1002pt 时按钮
    灰底在 968-998），布局档的固定比例框（窗高的 0.885）落在按钮上方 50pt。空框时
    按钮是灰的看不出来，粘贴文件卡那步靠这块绿色判「卡片进没进去」，板再变高就会
    假报 paste_no_effect。
    横向不拿板右缘：按钮往往压在板的右缘上（真机白色右缘 1249.5，按钮 1195-1245；
    合成/窄窗时按钮索性在板外），贴聊天面板右缘才对得稳。宽度至少 60pt，
    把图标和「发送」标签一起罩住。量不到板就退回布局档。"""
    if plate is None:
        found = input_strip(screen)
        plate = found[0] if found else None
    if plate is None:
        return screen.profile.box("send", screen.win_chat)
    chat_right = screen.win_chat[2]
    chat_w = chat_right - screen.win_chat[0]
    height = min(60.0, max(34.0, 0.35 * (plate[3] - plate[1])))
    right = chat_right - 4.0
    return (right - max(0.13 * chat_w, 60.0), plate[3] - 4.0 - height, right, plate[3] - 4.0)


def _draft_read_box(screen: CVScreen, box: Box, send_box: Box | None = None) -> Box:
    """读草稿用的框：右缘收在发送键左边。

    量出来的板（input_strip）右缘贴着板边，把发送键和它的「发送」标签也框进来了。
    发送键位置（send_region）跟着实测板走，左缘再让 6pt。
    底部图标行不裁：草稿行在 UI_LABELS 里被剔掉（裁高度会切掉多行草稿的最后一行）。"""
    send_left = (send_box or send_region(screen))[0]
    right = min(box[2], send_left - 6.0)
    return (box[0], box[1], max(box[0] + 10.0, right), box[3])


_WORDISH = re.compile(r"[0-9A-Za-z\u4e00-\u9fff]")


def input_state(screen: CVScreen, input_box: Box | None = None) -> InputState:
    picked = pick_title_lines(screen)
    # 真标题贴着面板缘：取最靠左的行，别按行高挑（浮窗标题可能更高）
    chat_name = min(picked, key=lambda line: line.box[0]).text if picked else None

    # 调用方钉死的输入条框优先（12-10 同事机实弹：点击和读回各自找框，读回那拍
    # 重绘半绘帧没找到白带，掉进比例兜底框罩到列表栏，读漏第一行判了假阴性）。
    found = input_strip(screen)
    plate = input_box or (found[0] if found else None)
    draft_box = plate or screen.profile.box("input", screen.win_chat)
    draft_lines = screen.ocr(_draft_read_box(screen, draft_box, send_region(screen, plate)))
    # 去重：宽面板的裁剪会让 Vision 对同一条草稿出两条重叠假设（12-09 实证：36 字的
    # 一行读成 37+36 两条、join 成 74，读回门全拦死）。行心几乎同高的只留最长那条。
    kept: list = []
    for line in sorted(draft_lines, key=lambda l: len(l.text), reverse=True):
        cy = CVScreen.line_cy(line)
        text = (line.text or "").strip()
        if not _WORDISH.search(text):
            continue   # 图标被读成纯符号（活体：麦克风读成「⑨」），不是草稿
        if text in UI_LABELS:
            continue   # 发送键/图标排上的 UI 标签（活体：「发送」），不是草稿
        if all(abs(cy - CVScreen.line_cy(k)) > (line.box[3] - line.box[1]) * 0.6 for k in kept):
            kept.append(line)
    value = "\n".join(line.text for line in kept) if kept else ""
    if _placeholderish(value):
        value = ""

    send_box = send_region(screen, plate)
    send_green = screen.count_where(send_box, is_send_green) >= 30
    return InputState(chat_name=chat_name, value=value or None,
                      send_enabled=send_green or None, input_focused=None, search_focused=None)


def messages(screen: CVScreen, chat_name: str | None = None) -> list[ChatMessage]:
    """聊天区读消息：文字行按纵向间隙归组成消息，左右优先用气泡颜色，没颜色时按对齐猜。

    对方的气泡贴左、我方的贴右；有些会话（比如文件传输助手）底色就是白的，白气泡
    和白底分不开，颜色量法在那儿失效——对齐是兜底，颜色是证据。
    """
    win = screen.win_chat
    left, top, right, bottom = win
    width = right - left
    height = bottom - top
    chat_box = screen.profile.box("chat", win)
    bubbles_box = screen.profile.box("bubbles", win)
    bubble_top, bubble_bottom = bubbles_box[1], bubbles_box[3]
    # 消息区下界跟着输入板走：布局档的比例下界（0.82 窗高）在输入框拉高后伸进板里，
    # 草稿会被读成一条消息（12-10 主人拉高板后板顶 663、比例下界 848）。板量到就截到板顶。
    # 只信实测板顶：种子带框顶（0.845 窗高）是带的位置不是板缘，没有资格收窄气泡区
    # （12-11 语音提示态实证：板缘量不到时提示行落进布局档下界之内被读成 left 消息）。
    # 量不到板的那段靠下面的占位过滤兜——输入区的一切文本都不是消息。
    found = input_strip(screen)
    if found is not None and found[2]:
        bubble_bottom = min(bubble_bottom, found[0][1] - 2.0)
        bubbles_box = (bubbles_box[0], bubbles_box[1], bubbles_box[2], bubble_bottom)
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
        if _placeholderish(text):
            group, group_box, group_side = [], None, None
            return   # 输入区的占位/提示（「输入消息」「长按触控板 语音输入」…）不是消息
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
    rows = session_rows(screen)
    title_box = screen.profile.box("title", screen.win_chat)
    picked = pick_title_lines(screen)
    # 真标题贴着面板缘：取最靠左的行，别按行高挑（浮窗标题可能更高）
    chat_name = min(picked, key=lambda line: line.box[0]).text if picked else None
    return Layout(
        session_list=screen.profile.box("list", screen.win_list),
        session_rows=[row.frame for row in rows],
        input_area=screen.profile.box("input", screen.win_chat),
        header=title_box,
        chat_main=screen.profile.box("chat", win),
        state=READY if rows else INDETERMINATE,
        chat_name=chat_name,
    )


class WechatCvBackend:
    """感知层（fusion/driver）的 CV 兜底入口：一帧截图，按需出微信语义的各类状态。

    上层只知道这个面（input_state/session_rows/messages/layout/element_table/html_view），
    不知道底下是 CV 还是树。界树关着时它就是唯一可读的通道。
    """

    def __init__(self, frame, ocr, profile: LayoutProfile | None = None) -> None:
        self.screen = open_screen(frame, ocr, profile)

    def input_state(self, input_box: Box | None = None) -> InputState:
        return input_state(self.screen, input_box)

    def session_rows(self) -> list[SessionRow]:
        return session_rows(self.screen)

    def messages(self, chat_name: str | None = None) -> list[ChatMessage]:
        return messages(self.screen, chat_name)

    def layout(self) -> Layout:
        return layout(self.screen)

    def ocr_lines(self, region: str | None = None, box: tuple[float, float, float, float] | None = None) -> dict:
        """诊断用（只读）：一个布局区域的原始识别行，排 CV 版式用的，不进事件。

        region 用档里的区域名；box 直接给窗口比例框 (x, y, w, h)，排窄条、边缘这些没进档的区域用。
        """
        win = self.screen.win
        crop = self.screen.profile.box(region, win) if region else win
        if box is not None:
            bx, by, bw, bh = box
            left, top, right, bottom = win
            crop = (left + bx * (right - left), top + by * (bottom - top),
                    left + (bx + bw) * (right - left), top + (by + bh) * (bottom - top))
        left, top, right, bottom = win
        width, height = max(1.0, right - left), max(1.0, bottom - top)
        lines = []
        for line in self.screen.ocr(crop):
            x0, y0, x1, y1 = line.box
            lines.append({"text": line.text,
                          "cx": round((CVScreen.line_cx(line) - left) / width, 3),
                          "cy": round((CVScreen.line_cy(line) - top) / height, 3),
                          "w": round((x1 - x0) / width, 3)})
        return {"region": region or ("box" if box else "window"), "lines": lines}

    def debug_red(self, region: str | None = None) -> dict:
        """诊断用（只读）：一个布局区域里红色连通块的位置和大小，排角标探针用的。"""
        win = self.screen.win
        crop = self.screen.profile.box(region, win) if region else win
        left, top, right, bottom = win
        width, height = max(1.0, right - left), max(1.0, bottom - top)
        spots = []
        for box_ in self.screen.color_components(crop, is_red):
            x0, y0, x1, y1 = box_
            spots.append({"cx": round(((x0 + x1) / 2 - left) / width, 3),
                          "cy": round(((y0 + y1) / 2 - top) / height, 3),
                          "w": round((x1 - x0) / width, 3), "h": round((y1 - y0) / height, 3)})
        return {"region": region or "window", "red_spots": spots}
