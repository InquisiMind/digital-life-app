"""微信适配：打开会话、发消息、读尾部、恢复原状。

每一步都是"观测 → 判定 → 动作 → 核实"。两条实测出来的规矩决定了这里的写法：

- 在已经打开的会话里，写值和发消息都能在后台完成（无障碍写值，加定向回车），不抢前台。
- 切到别的会话没有后台的做法：必须等用户停手，把微信提到前台，带着守卫点一下会话行或搜索结果，再把前台还回去。

所以"是哪个会话"要在每一次写入之前核对标题栏；输入框里有东西就当是用户的草稿，不覆盖。
"""

from __future__ import annotations

import logging
import random
import os
import time
from pathlib import Path
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, Protocol

import numpy as np

logger = logging.getLogger(__name__)

from wechat_perception.apps.wechat import snapshot
from wechat_perception.apps.wechat.selectors import SELECTORS
from wechat_perception.ax_provider import AXIndex
from wechat_perception.cv_provider import AnchorCandidate, conjunctive_pick
from wechat_perception.apps.wechat.cv_snapshot import (
    DEFAULT_PROFILE,
    InputState,
    WechatCvBackend,
    chat_blocked,
    input_strip,
    is_green,
    row_selected,
)
from wechat_perception.fusion import Perceiver
from wechat_perception.geometry import box_center
from wechat_perception.types import Box, Point

from desktop_operator.click import INPUT_ROLES, centre
from desktop_operator.config import ForegroundPolicy, SendPolicy
from desktop_operator.errors import Busy, ChatBlocked, ChatChanged, OperatorError, SwitchFailed, VerificationFailed, WrongChat
from desktop_operator.safety.policy import ALLOW, ChatPolicy, Quota, mask, same_chat
from desktop_operator.safety.state import SendLog, StopToken, Tracer
from desktop_operator.types import SendResult, SessionSnapshot

ROW_PREFIX = "session_item_"
"""会话行元素的标识是 session_item_ 加显示名。"""

SENT = "sent"
FAILED = "failed"
UNKNOWN = "unknown"


class Backend(Protocol):
    """会产生副作用的系统操作。真机实现和测试替身都按这个接口来。"""

    pid: int

    def front_pid(self) -> int | None: ...
    def activate(self, pid: int) -> float | None: ...
    def give_back(self, pid: int) -> bool: ...
    def wait_idle(self, *, timeout_s: float) -> float | None: ...
    def click(self, point: Point, *, expect_pid: int, expect_roles: tuple[str, ...] | None = None) -> tuple[bool, str]: ...
    def post_click(self, point: Point) -> None: ...
    def post_key(self, pid: int, key: str, mods: Iterable[str] = ()) -> None: ...
    def post_text(self, pid: int, text: str) -> None: ...
    def clipboard_write(self, text: str) -> None: ...
    def clipboard_read(self) -> str: ...
    def pasteboard_save(self) -> tuple[int, list[tuple[str, bytes]]]: ...
    def pasteboard_write_file(self, path: str) -> int: ...
    def pasteboard_restore(self, token: tuple[int, list[tuple[str, bytes]]]) -> bool: ...


class MacBackend:
    """真机上的后端。"""

    def __init__(self, pid: int, *, foreground: ForegroundPolicy, front: Any = None, clicker: Any = None,
                 keys: Any = None, read_idle: Callable[[], tuple[float | None, float | None]] | None = None) -> None:
        from desktop_operator.click import system_clicker
        from desktop_operator.front import SystemFront
        from desktop_operator.idle import user_idle_seconds, wait_for_idle
        from desktop_operator.keys import SystemKeys

        self.pid = pid
        self._foreground = foreground
        self._front = front if front is not None else SystemFront()
        self._front_pid = lambda: (cur.pid if (cur := self._front.current()) is not None else None)
        self._clicker = clicker if clicker is not None else system_clicker(self._front_pid)
        self._keys = keys if keys is not None else SystemKeys()
        self._read_idle = read_idle if read_idle is not None else user_idle_seconds
        self._wait_for_idle = wait_for_idle

    def front_pid(self) -> int | None:
        return self._front_pid()

    def activate(self, pid: int) -> float | None:
        return self._front.activate(pid)

    def give_back(self, pid: int) -> bool:
        from desktop_operator.front import FrontApp

        return self._front.give_back(FrontApp(pid, ""))

    def wait_idle(self, *, timeout_s: float) -> float | None:
        return self._wait_for_idle(self._read_idle, self._foreground, timeout_s=timeout_s)

    def click(self, point: Point, *, expect_pid: int, expect_roles: tuple[str, ...] | None = None) -> tuple[bool, str]:
        return self._clicker.click(point, expect_pid=expect_pid, expect_roles=expect_roles)

    def post_click(self, point: Point) -> None:
        self._clicker.post(point)

    def post_key(self, pid: int, key: str, mods: Iterable[str] = ()) -> None:
        self._keys.post(pid, key, mods)

    def post_text(self, pid: int, text: str) -> None:
        self._keys.post_text(pid, text)

    def clipboard_write(self, text: str) -> None:
        self._keys.clipboard_write(text)

    def clipboard_read(self) -> str:
        return self._keys.clipboard_read()

    def pasteboard_save(self) -> tuple[int, list[tuple[str, bytes]]]:
        return self._keys.pasteboard_save()

    def pasteboard_write_file(self, path: str) -> int:
        return self._keys.pasteboard_write_file(path)

    def pasteboard_restore(self, token: tuple[int, list[tuple[str, bytes]]]) -> bool:
        return self._keys.pasteboard_restore(token)


class MacWrites:
    """（已废弃）无障碍写操作。界面树被微信 4.2 收起后这条写路整体下线，保留空壳只为
    老 host 装配参数兼容，下一刀连壳一起删。"""

    def __init__(self, pid: int) -> None:
        self.pid = pid


@dataclass
class SwitchRecord:
    """一次切换的经过。"""

    switched: bool = False
    how: str = ""
    seconds: float = 0.0
    resolved: str = ""
    """搜索结果行的识别文本（联系人全名）。调用名是简称时（联系人→联系人张三三），
    后续所有标题核验认原名或这个名字都行——不然长度门永远判假。"""


def _search_click_point(bounds: Box, win_list: Box, panel_fallback_pt: float) -> Point:
    """搜索框的点击点（纯函数）。参照系必须是列表面板：比例档左侧区域按面板宽标定，
    面板宽固定、不随窗口伸缩；拿整窗比例硬算，宽窗上搜索框会被算到聊天工具栏里
    （实测 1174 宽窗点在 (604,128)）。面板自检失败时 win_list 退成了整窗，这里按
    固定面板宽兜底。"""
    left, _, right, _ = bounds
    pl, pt, pr, pb = win_list
    win_w = right - left
    if pr - pl > win_w - 1.0:   # 自检没过、退了整窗：收在固定面板宽当参照
        pr = pl + min(win_w, max(0.42 * win_w, panel_fallback_pt))
    return box_center(DEFAULT_PROFILE.box("search", (pl, pt, pr, pb)))


def _paste_landed(text: str | None, name: str) -> bool:
    """粘贴读回的判据：搜索框识别行里出现目标名（去空白后包含）就是粘上了。

    框里只会有我们粘的内容，不会有人家的话，所以包含即算、不看长度。不能借
    _read_is_ours——它的 3 字下限是给「打歪进聊天输入条的认领」设计的（2 字读数
    在别人输入框里多半是杂音），借到粘贴读回就把 2 字名（李四）永远判假，
    再贴又不清框，叠成 李四李四李四（19:20 李四轮实证，帧在案）。"""
    a = "".join((text or "").split())
    b = "".join((name or "").split())
    return bool(a) and bool(b) and b in a


def _candidate_line_matches(read: str | None, name: str) -> bool:
    """搜索候选行的认法（纯函数）：严格同名——同长容错一个识别错字。

    唯一例外是段落头连行（「功能」「最近在搜」和紧随的名字被 OCR 粘成一条，
    10:06 FTZ 轮实证），前缀必须是已知分区头才算。12-09 定调（张三/张三丰）：
    不再认「整名包含」——联系人 不能靠包含关系吃进 联系人张三三，别名救回来的
    发送就是发错人的前奏。目标必须用微信里显示的全名。"""
    a = "".join((read or "").split())
    b = "".join(name.split())
    if not a or not b:
        return False
    if len(a) == len(b) and sum(x != y for x, y in zip(a, b)) <= 1:
        return True
    for header in _SEARCH_GLUE_HEADERS:
        h = "".join(header.split())
        if h and a.startswith(h) and a[len(h):] == b:
            return True
    return False


_SECTION_HEADERS = ("最常使用", "联系人", "群聊", "最近使用", "聊天记录", "搜索聊天记录", "搜索网络结果", "最近在搜")
# 严格同名匹配允许的前缀连行头。比 _SECTION_HEADERS 多一个「功能」：文件传输助手在
# 搜索结果的「功能」区（10:06 FTZ 轮实证粘成「功能文件传输助手」），但「功能」不能进
# _SECTION_HEADERS——那边的 any(h in text) 会把整行连行当成头跳掉，候选表反而丢行。
_SEARCH_GLUE_HEADERS = _SECTION_HEADERS + ("功能",)
"""下拉框里见过的分区头。头的识别行不是候选（点了没用），也是分区边界。"""


def _candidate_elements(lines: list) -> list[tuple[str, Any, str]]:
    """下拉框的元素表（纯函数）：识别行自上而下编成 e1..eN，按分区如实标段。模型选条
    只许引用 id，点击的框由这张表给出——模型做判断、不做定位（12-09 用户定的协议）。

    分区语义不裁剪在代码里（12-09 李四轮用户定调：这类常识是教给模型的——「聊天记录」
    分区下是搜记录命中、点了不开会话，讲给模型听，让它自己判断），这里只标段：
      联系人区（最常使用/联系人/群聊/最近使用）= 能点开会的；
      聊天记录区、网页建议区 = 如实入表、标明段名，选不选由模型按学到的常识判断。
    分区头（「最常使用」这类标题行）不是候选，不入表。"""
    def _top(word: str) -> float | None:
        return next((x.box[1] for x in lines if word in "".join((x.text or "").split())), None)

    record_top = _top("聊天记录")   # 「搜索聊天记录」变体也含这四个字，一并兜住
    web_top = _top("搜索网络结果")
    out: list[tuple[str, Any, str]] = []
    for x in sorted(lines, key=lambda x: (x.box[1], x.box[0])):
        if (x.box[2] - x.box[0]) < 16:   # 单字符杂点不入表
            continue
        text = "".join((x.text or "").split())
        if any(h in text for h in _SECTION_HEADERS):
            continue   # 分区头只是标题，不是可点的条目
        if record_top is not None and x.box[1] > record_top and (web_top is None or x.box[1] < web_top):
            section = "聊天记录区"
        elif web_top is not None and x.box[1] > web_top:
            section = "网页建议区"
        else:
            section = "联系人区"
        out.append((f"e{len(out) + 1}", x, section))
    return out


def visible_screens() -> list[tuple[float, float, float, float]]:
    """各屏可见区（去掉菜单栏/Dock），CG 左上原点——和窗框、System Events 的
    position 同一套坐标系。多屏时负 x 是左侧屏（12-10 实测 Mi Monitor x -1920..0）。"""
    import AppKit

    primary_h = AppKit.NSScreen.screens()[0].frame().size.height
    out = []
    for s in AppKit.NSScreen.screens():
        vf = s.visibleFrame()
        out.append((vf.origin.x, primary_h - vf.origin.y - vf.size.height,
                    vf.origin.x + vf.size.width, primary_h - vf.origin.y))
    return out


def nearest_visible_position(bounds: tuple[float, float, float, float],
                             screens: list[tuple[float, float, float, float]]) -> tuple[float, float] | None:
    """窗悬出屏时的贴回点：窗中心所在那块屏的最近全可见位置（尺寸不动）。

    跨屏悬出时贴回它自己那块，不把窗漂去别的屏；中心已在全部屏外就选中心距最近
    的一块。完全在屏内返回 None。窗比屏还大是病态，按对齐左上角尽力而为。"""
    left, top, right, bottom = bounds
    w, h = right - left, bottom - top
    cx, cy = (left + right) / 2, (top + bottom) / 2
    host = next((r for r in screens if r[0] <= cx <= r[2] and r[1] <= cy <= r[3]), None)
    if host is None:
        if not screens:
            return None
        host = min(screens, key=lambda r: min(abs(cx - r[0]), abs(cx - r[2])) + min(abs(cy - r[1]), abs(cy - r[3])))
    nx = min(max(left, host[0]), max(host[0], host[2] - w))
    ny = min(max(top, host[1]), max(host[1], host[3] - h))
    if abs(nx - left) < 1 and abs(ny - top) < 1:
        return None
    return (nx, ny)


def _move_window_system_events(pos: tuple[float, float], origin: tuple[float, float], pid: int) -> bool:
    """System Events 挪窗：按当前位置（±8pt 方差 <64）匹配进程里那扇窗——
    微信会攒工具窗（搜记录面板/图片查看器），别挪错。"""
    import subprocess

    dx, dy = origin
    script = (
        'tell application "System Events"\n'
        f"  tell (first process whose unix id is {pid})\n"
        "    repeat with w in windows\n"
        "      set p to position of w\n"
        f"      if ((item 1 of p) - {dx:.0f}) * ((item 1 of p) - {dx:.0f})"
        f" + ((item 2 of p) - {dy:.0f}) * ((item 2 of p) - {dy:.0f}) < 64 then\n"
        f"        set position of w to {{{pos[0]:.0f}, {pos[1]:.0f}}}\n"
        "        exit repeat\n"
        "      end if\n"
        "    end repeat\n"
        "  end tell\n"
        "end tell"
    )
    try:
        done = subprocess.run(["osascript", "-e", script], capture_output=True, timeout=6)
        return done.returncode == 0
    except Exception:  # noqa: BLE001 - 挪不动按失败处理，调用方照旧往下走
        return False


class WeChatDriver:
    """对着一个微信窗口干活。所有会动微信的操作都从这里出去，别处不要直接碰。"""

    _pinned_input_box = None
    """本条发送钉死的输入条框（点击时白带找到的框）：读回复用同一框，不各自重找。
    12-10 同事机实弹教训——点击和读回各自找框，读回那拍重绘半绘帧找不到白带，
    掉进比例兜底框罩到列表栏，读漏第一行判假阴性，把打对的字撤了。"""

    def __init__(self, perceiver: Perceiver, backend: Backend, writes: Writes, *, policy: ChatPolicy, quota: Quota,
                 stop: StopToken, send_log: SendLog, foreground: ForegroundPolicy, send_policy: SendPolicy,
                 tracer: Tracer | None = None, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic,
                 rng_factory: Callable[[], random.Random] | None = None,
                 screens_fn: Callable[[], list] | None = None,
                 window_mover: Callable[..., bool] | None = None) -> None:
        self.perceiver = perceiver
        self.backend = backend
        self.writes = writes
        self.policy = policy
        self.quota = quota
        self.stop = stop
        self.send_log = send_log
        self.foreground = foreground
        self.send_policy = send_policy
        self.tracer = tracer
        self._screens_fn = screens_fn or visible_screens
        self._window_mover = window_mover or _move_window_system_events
        self._sleep = sleep
        self._clock = clock
        self._rng_factory = rng_factory or random.Random
        self._cv_mode = False
        """这一轮观测是否处于 CV 档（微信把界面树收起来了，靠截图重建）。"""
        self._cv_last = False
        """上一轮观测是不是 CV 档：发送开头用它跳过一次白读（门里马上强拍新帧）。"""
        self._prev_chat: str | None = None
        self._prev_front: int | None = None
        self._pinned: str | None = None
        self._switched_by_us = False
        self._frame_ttl_ms = 1500
        self._last_title_read = ""
        """读状态的帧复用时限：一次发送里连续读（观察→输入条→标题带参照）共用一帧。
        动作（点击/按键）之后的核验一律 force 强拍新帧，不吃这个缓存。"""
        self._wake_tried = False
        """塌树唤醒只试一次：微信 4.2 的树门在它手里，每条消息都试一遍唤醒白等 0.5 秒。"""
        self._search_alt: str | None = None
        """搜索点中的联系人行识别文本（全名）。open_chat 带出成 SwitchRecord.resolved。"""
        self.last_operation: float = clock()

    @property
    def pid(self) -> int:
        return int(self.perceiver.target.pid)

    @property
    def pinned_chat(self) -> str | None:
        """我们正在用的会话（发过、读过）。"""
        return self._pinned

    @property
    def switched_by_us(self) -> bool:
        """当前这个会话是不是我们从别的会话切过来的。本来就开着的用完不用切回。"""
        return self._pinned is not None and self._switched_by_us

    # ---- 读 ----------------------------------------------------------------------------

    def _observe(self, *, force: bool = False) -> tuple[AXIndex, InputState]:
        """读一次当前状态。树暴露时用树；树被微信收起来时掉 CV 档（截图+本机识别重建）。

        CV 档一次要截图加识别（约 0.3~0.8 秒），树好着的时候不会走到。
        force=绕过帧缓存强拍新帧：打字会触发全窗重绘，缓存里的半绘帧标题 OCR 是空的，
        守卫的重试必须真的拍到新画面才有意义。
        """
        self.perceiver.refresh_target()
        idx = self.perceiver.ax.index()
        state = snapshot.read_input_state(self.perceiver.ax, idx)
        if state.chat_name is not None:
            self._cv_mode, self._cv_last = False, False
            return idx, state
        rows = snapshot.read_session_rows(self.perceiver.ax, idx)
        if rows:
            self._cv_mode, self._cv_last = False, False
            return idx, state
        cv = self._cv(force=force)
        self._cv_mode = cv is not None
        self._cv_last = self._cv_mode
        if cv is not None:
            return idx, cv.input_state(input_box=self._pinned_input_box)
        return idx, state

    def _cv(self, *, force: bool = False) -> WechatCvBackend | None:
        try:
            frame = self.perceiver.frame(force=force, max_age_ms=None if force else self._frame_ttl_ms)
        except Exception:  # noqa: BLE001 - 截不了图（锁屏、窗口没了）按没有 CV 档处理
            return None
        return WechatCvBackend(frame, self.perceiver.ocr_engine)

    def _cv_row(self, name: str) -> tuple[Box, str] | None:
        """CV 档下名字对得上的可见会话行：全局框 + 行上的识别文本（列表行是全名，
        标题带才截断——点这行走 cv-row 时它就是核验用的别名）。"""
        cv = self._cv()
        if cv is None:
            return None
        seen = []
        for row in cv.session_rows():
            hit = self._name_read_matches(row.name, name)
            seen.append({"row": mask(row.name or ""), "hit": hit})
            if hit:
                if self.tracer is not None:
                    self.tracer.log("cv-row-pick", want=name, picked=row.name or "", candidates=seen)
                return row.frame, row.name
        if self.tracer is not None:
            self.tracer.log("cv-row-pick", want=name, picked=None, candidates=seen)
        return None

    def _cv_input_point(self) -> Point:
        """CV 档下输入框的放焦点位置：特征找输入条（底部大白带），点可见段的左 1/4——
        内嵌面板从右侧盖进来时，可见段以左是安全的。特征没找到锚到聊天面板几何，
        绝不信整窗比例：面板边界修正后（638pt 起）整窗比例的点会落进列表面板，
        cmd+A 选中的是列表、清框清了个寂寞（12-09 verification_failed 61=26+35 实证）。"""
        cv = self._cv()
        if cv is not None:
            found = input_strip(cv.screen)
            if found:
                box = found[0]
                self._pinned_input_box = box  # 钉住：本次发送的读回/清理都用这个框
                return (box[0] + 0.25 * (box[2] - box[0]), (box[1] + box[3]) / 2)
            self._pinned_input_box = None
            wc = cv.screen.win_chat
            # 兜底按聊天面板算，不按整窗：输入框永远贴着面板底。整窗比例在面板/窗口
            # 高度变化时会落到板外（12-10 输入框拉高后 0.885 窗高落在板中部以上）。
            return (wc[0] + 0.25 * (wc[2] - wc[0]), wc[3] - 0.10 * (wc[3] - wc[1]))
        bounds = self.perceiver.target.bounds
        return (bounds[0] + 0.55 * (bounds[2] - bounds[0]), bounds[3] - 0.10 * (bounds[3] - bounds[1]))

    def _name_read_matches(self, read: str | None, name: str) -> bool:
        """读回与目标名的比对：全匹配（2026-12-10 zhp 定调——联系人维护绝对正确的
        名字，读回来对不上就是没对上；识别错字不容忍，行不中自然落搜索路，搜索路
        有严格核验）。12-10 实弹教训：两个联系人同长差一字，「错一字容错」把消息
        发给了另一个人。空格是版面噪声不算字差，去掉后比。安全策略不放行这里：
        授权查的永远是目标名本身（policy），这里只判断「现在开着的是不是目标」。"""
        if same_chat(read, name):
            return True
        if not self._cv_mode or not read:
            return False
        return read.replace(" ", "") == name.replace(" ", "")

    def _target_matches(self, read: str | None, target: str, alt: str | None) -> bool:
        """发送全程统一的「当前打开的是不是目标」判定：原名全匹配之外，
        还认 alt（搜索点中行的全名）本身与「读回是 alt 的非空前缀」（标题带截断）。"""
        if self._name_read_matches(read, target):
            return True
        return bool(alt and read and (self._name_read_matches(read, alt) or alt.startswith(read)))

    def _chat_blocked(self) -> bool:
        """内嵌面板盖住聊天侧右半时 True：草稿读数会把面板文字当草稿、点发送会点到面板、
        读回核验会读到面板文字——盖着的时候聊天侧的写操作一律如实拒绝。"""
        if not self._cv_mode:
            return False
        cv = self._cv()
        return cv is not None and chat_blocked(cv.screen)

    def _cv_click(self, point: Point) -> tuple[bool, str]:
        """CV 档的点击守卫：界面树关着时 AX 命中测试必然落空，改查前台和窗口范围。

        "别家的窗口盖在上面"这层由两件事兜着：前台必须已经是微信；而且守卫前刚截的
        帧就是这个窗口的像素——盖住的区域会先混进截图，感知那一步就已经不对了。
        """
        if self.backend.front_pid() != self.pid:
            return False, "目标应用不在前台"
        left, top, right, bottom = self.perceiver.target.bounds
        if not (left <= point[0] <= right and top <= point[1] <= bottom):
            return False, "这个点不在微信窗口里"
        self.backend.post_click(point)
        return True, ""

    _STRAY_WINDOW_TITLES = ("搜索聊天记录", "图片和视频")
    """误点/残留会留下的微信工具窗。你切到微信根本看不见它们，但它们会压住主窗的标题带，
    让所有标题核验读到的是它们的像素（12-09 实证：三轮搜索全因它白烧）。"""

    def _stray_windows(self) -> list[tuple[int, str, tuple[float, float, float, float]]]:
        """微信进程里主窗之外的已知工具窗：(窗口 id, 标题, 边框)。"""
        import Quartz

        out: list[tuple[int, str, tuple[float, float, float, float]]] = []
        for info in Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGNullWindowID) or []:
            if int(info.get("kCGWindowOwnerPID", -1)) != self.pid or int(info.get("kCGWindowLayer", -1)) != 0:
                continue
            wid = int(info.get("kCGWindowNumber", -1))
            if wid == self.perceiver.target.window_id:
                continue
            title = str(info.get("kCGWindowName") or "")
            if title in self._STRAY_WINDOW_TITLES:
                b = info.get("kCGWindowBounds")
                out.append((wid, title, (float(b["X"]), float(b["Y"]), float(b["X"]) + float(b["Width"]), float(b["Y"]) + float(b["Height"]))))
        return out

    def _close_stray_windows(self) -> list[str]:
        """把这些窗关掉——自动化自己的内务，不留给人（12-09 用户定调）。

        关法：点一下它的顶条让它成为 key 窗，cmd+w。cmd+w 只关当前 key 窗，不碰主窗、
        也不用 Esc——Esc 是搜索流程的禁手（会把点开的会话连搜索状态一起撤掉）。
        点完核验窗真没了才算；没关掉的不硬来，交给被盖检测如实报。"""
        closed: list[str] = []
        for wid, title, (l, t, r, b) in self._stray_windows():
            # 直投 post_click：_cv_click 的「点必须在主窗里」守卫会拒掉主窗范围外的
            # 工具窗（查看器顶条就在主窗上边之外）。前台是微信这点 _ensure_front 已保证。
            self.backend.post_click((l + (r - l) / 2, t + 10.0))
            self._sleep(0.25)
            self.backend.post_key(self.pid, "w", ("cmd",))
            self._sleep(0.35)
            if not any(w[0] == wid for w in self._stray_windows()):
                closed.append(title)
        return closed

    def _title_band_covered(self) -> str:
        """主窗标题带被微信自己的其他窗盖住时返回盖住者的标题（核验读不到真标题的原因），没有则空串。"""
        import Quartz

        l, t, r, b = self.perceiver.target.bounds
        band = (l + 0.40 * (r - l), t, r, t + 0.06 * (b - t))
        for info in Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGNullWindowID) or []:
            if int(info.get("kCGWindowOwnerPID", -1)) != self.pid or int(info.get("kCGWindowLayer", -1)) != 0:
                continue
            wid = int(info.get("kCGWindowNumber", -1))
            if wid == self.perceiver.target.window_id:
                continue
            cb = info.get("kCGWindowBounds")
            cl, ct, cr, cbm = float(cb["X"]), float(cb["Y"]), float(cb["X"]) + float(cb["Width"]), float(cb["Y"]) + float(cb["Height"])
            if cl < band[2] and cr > band[0] and ct < band[3] and cbm > band[1]:
                return str(info.get("kCGWindowName") or "未命名的微信窗口")
        return ""

    def _ensure_front(self) -> None:
        """CV 档要真点击、真键盘，微信必须在前台。不在就按前台政策等空档、提前台。"""
        if self.backend.front_pid() == self.pid:
            self._close_stray_windows()
            return
        if not self.foreground.allowed:
            raise OperatorError("需要微信到前台，而配置里不允许抢前台（foreground.allowed）", code="foreground_denied")
        waited = self.backend.wait_idle(timeout_s=self.foreground.idle_wait_timeout_s)
        if waited is None:
            raise Busy("你正在用电脑，没等到不碰键盘鼠标的空档")
        if self.tracer is not None:
            self.tracer.log("wechat.front-wait", ok=True, seconds=round(waited, 2))
        if self.backend.activate(self.pid) is None:
            raise OperatorError("没能把微信提到前台", code="activate_failed")
        # 激活是异步的：窗口要等 macOS 把它变成 key window 才收点击（实测 0.25 秒
        # 不够——激活后立刻点的搜索框会被整个吞掉）。轮询到前台确认真归位再动手。
        took_over = self._clock()
        for _ in range(12):
            self._sleep(0.25)
            if self.backend.front_pid() == self.pid:
                self._sleep(0.4)   # 前台归位后再稳一下，Qt 才收得进第一下点击
                self._close_stray_windows()
                if self.tracer is not None:
                    self.tracer.log("wechat.front-activate", ok=True, seconds=round(self._clock() - took_over, 2))
                return

    def _still_front(self) -> bool:
        """中途前台闸（2026-12-24）：人随时会切走前台——微信一失焦，搜索
        浮层就被它自己收掉，后续 capture_region 截到的全是别的应用，按旧
        坐标点下去就是盲点。ms 级读一次前台 pid，切走了就老实罢手，让外层
        下一轮重新 ensure_front + 重取几何 + 重开搜索（自愈），而不是把
        「看着像候选」的东西点掉。"""
        return self.backend.front_pid() == self.pid

    def _tree_is_exposed(self, idx: AXIndex, state: InputState) -> bool:
        """界面树有没有真的暴露出来：看得见会话头，或者至少有会话行。窗口只剩外壳按钮时两者都没有。

        state 可能是 CV 档重建的（_observe 掉档时）——它有 chat_name 不代表树活着，
        只有树自己读出来的才算数，否则会把 _cv_mode 翻回去、CV 兜底全被跳过。
        """
        if state.chat_name is not None and not getattr(self, "_cv_last", False):
            return True
        return len(snapshot.read_session_rows(self.perceiver.ax, idx)) > 0

    def _ensure_ax_tree(self, idx: AXIndex, state: InputState) -> tuple[AXIndex, InputState]:
        """塌树自诊断：先按标准约定唤醒一次；救不活就转 CV 档（截图重建），CV 也不行才报错。

        2026-12-07 真实事故：微信窗口只剩窗框按钮和菜单栏，会话列表、输入框都读不到——读起来像
        "没有这个控件"（no_frame），sessions 静默返回 0 行。排查到底：权限在、系统无障碍正常（别的应用
        的树读得到）、和请求者身份无关；微信重启、退出重登、重启电脑都恢复不了，原因在微信那一侧。
        当天起模块加了 CV 档：树塌了也能靠截图+本机识别读和发，只是搜索定位等树上的动作不可用。
        """
        if self._tree_is_exposed(idx, state):
            self._cv_mode = False
            return idx, state
        if not self._wake_tried:
            self._wake_tried = True   # 唤醒只试一次：树门在微信手里，试过了不会回来，别每条消息白等 0.5 秒
            self.perceiver.ax.wake()
            self._sleep(0.5)
            idx, state = self._observe()
            if self._tree_is_exposed(idx, state):
                return idx, state
        if self._cv_mode:
            # 树救不活，但 CV 档读到了内容：照常干活，能力降级（没有搜索定位、没有未读条数）
            return idx, state
        raise OperatorError(
            "微信窗口开着，但它的界面树没暴露出来（只剩窗口按钮和菜单栏），CV 档也没有读到内容——"
            "可能窗口被完全遮挡、屏幕锁定或微信没有登录。请把情况告诉人，不要反复重试。",
            code="ax_unavailable",
        )

    def current_chat(self) -> str | None:
        return self._observe()[1].chat_name

    def sessions(self, *, limit: int | None = None) -> SessionSnapshot:
        """可见的会话行。树好着时只读树不截图；树塌了掉 CV 档（截图重建，慢一些）。"""
        idx, state = self._ensure_ax_tree(*self._observe())
        rows = snapshot.read_session_rows(self.perceiver.ax, idx)
        if not rows and self._cv_mode:
            cv = self._cv()
            rows = cv.session_rows() if cv is not None else []
        shown = rows if limit is None else rows[:limit]
        return SessionSnapshot(
            rows=[
                {
                    "name": row.name,
                    "preview": row.preview or "",
                    "time_text": row.time_text or "",
                    "unread": row.unread,
                    "muted": row.muted,
                    "pinned": row.pinned,
                    "flags": list(row.flags),
                }
                for row in shown
            ],
            # 未读合计：数字角标按数，纯点（红点无数字）按 1
            total_unread=sum((row.unread or 0) or (1 if "unread-dot" in row.flags else 0) for row in rows),
            visible=len(rows),
            current_chat=state.chat_name,
            input_value=state.value,
            send_enabled=state.send_enabled,
            input_focused=state.input_focused,
        )

    def _row(self, idx: AXIndex, name: str) -> Any | None:
        """可见会话行里名字对得上的那一行。"""
        for element in self.perceiver.ax.children(idx.get(SELECTORS["session_list"])):
            identifier = self.perceiver.ax.identifier(element) or ""
            if identifier.startswith(ROW_PREFIX) and same_chat(identifier[len(ROW_PREFIX):], name):
                return element
        return None

    # ---- 切换 ------------------------------------------------------------------------------

    def _ensure_window_visible(self) -> str:
        """拖出屏的窗先贴回全可见位置再动手（12-10 T5 实证：窗悬出屏底 ~340pt 时
        感知读得到——截图给整窗缓冲——但屏外点击落不了地，输入框点不进，
        写入读回不一致）。贴回=窗中心所在屏的最近全可见位置，尺寸不动；
        量不了/挪不动就按原样走，后面守卫兜底。"""
        try:
            bounds = tuple(float(v) for v in self.perceiver.target.bounds)
            pos = nearest_visible_position(bounds, self._screens_fn())
            if pos is None:
                return ""
            origin = (bounds[0], bounds[1])
            if not self._window_mover(pos, origin, int(self.pid)):
                return ""
            self.perceiver.refresh_target()
            if self.tracer is not None:
                self.tracer.log("wechat.reposition", x=pos[0], y=pos[1])
            return f"贴回({pos[0]:.0f},{pos[1]:.0f})"
        except Exception:  # noqa: BLE001 - 可见性尽力而为
            return ""

    def _move_window(self, pos: tuple[float, float]) -> bool:
        b = self.perceiver.target.bounds
        return bool(self._window_mover((float(pos[0]), float(pos[1])), (float(b[0]), float(b[1])), int(self.pid)))

    def open_chat(self, name: str) -> SwitchRecord:
        """让微信当前打开的是 name。已经是了就什么都不做；否则等用户停手，前台点一下。

        不自动归还前台：点完切走再抢回来来回闪（12-09 用户实证并定调——所有自动切走
        全部删除，切回只由人显式 deskop release / MCP wechat_release 触发）。"""
        self.stop.check()
        self._search_alt = None
        self._ensure_window_visible()   # 点会话行也要够得着：悬出屏的窗先贴回
        if self._already_open(name):
            self._pinned = name
            if self._prev_front is None:
                self._prev_front = self.backend.front_pid()   # 发送链拿过前台，结束时按这个还
            self.last_operation = self._clock()
            return SwitchRecord(switched=False, how="already")  # 本来就开着：不动会话
        if not self.foreground.allowed:
            raise SwitchFailed("切到别的会话需要微信到前台，而配置里不允许抢前台（foreground.allowed）")
        if self._pinned is None:
            self._prev_chat = self._last_title_read   # _already_open 刚读过：复用，不再多拍一帧
            self._prev_front = self.backend.front_pid()
        waited = self.backend.wait_idle(timeout_s=self.foreground.idle_wait_timeout_s)
        if waited is None:
            raise Busy("你正在用电脑，没等到不碰键盘鼠标的空档，没有切会话")
        if self.backend.activate(self.pid) is None:
            raise SwitchFailed("没能把微信提到前台")
        start = self._clock()
        self._sleep(0.25)
        if self._cv_mode:
            found = self._cv_row(name)
            if found is not None:
                row_box, row_name = found
                self._search_alt = row_name   # 行文本当别名：标题带截断时核验认它
                if self._row_selected(name):
                    ok, how = True, "cv-row-selected"   # 已选中：再点会把右侧收起（12-09 实证），不点
                else:
                    ok, why = self._cv_click(centre(row_box))
                    how = "cv-row"
            else:
                ok, why = self._open_by_search_cv(name)
                how = "cv-search"
        else:
            idx, _ = self._observe()
            row = self._row(idx, name)
            if row is not None:
                ok, why = self.backend.click(centre(self.perceiver.ax.frame(row)), expect_pid=self.pid)
                how = "row"
            else:
                ok, why = self._open_by_search(idx, name)
                how = "search"
        if not ok:
            raise SwitchFailed(f"没有点成：{why}")
        if not self._wait_chat(name, timeout_s=1.5, alt=self._search_alt or name):
            missed = self._observe(force=True)[1].chat_name
            self._debug_shot("open-fail")
            if self.tracer is not None:   # 传原文：Tracer 自己掩码（自己先掩会套两层）
                self.tracer.log("wechat.open-fail", how=how, name=name, alt=self._search_alt or "", read=missed or "")
            raise SwitchFailed(f"点了，但标题栏不是这个会话（读回：{mask(missed or '空')}）")
        self._pinned = self._search_alt or name   # 记全名：release/恢复时的标题比对才对得上
        self._switched_by_us = True
        self.last_operation = self._clock()
        if self.tracer is not None:
            self.tracer.log("wechat.open", how=how, seconds=self._clock() - start)
        return SwitchRecord(switched=True, how=how, seconds=self._clock() - start, resolved=self._search_alt or "")

    def _open_by_search(self, idx: AXIndex, name: str) -> tuple[bool, str]:
        """行不可见时走搜索：点搜索框、写名字、点标题精确等于名字的那条结果。"""
        if self._cv_mode:
            return self._open_by_search_cv(name)
        search = idx.get(SELECTORS["search_field"])
        box = self.perceiver.ax.frame(search)
        ok, why = self.backend.click(centre(box), expect_pid=self.pid, expect_roles=INPUT_ROLES)
        if not ok:
            return False, why
        self._sleep(0.3)
        self.writes.set_value(search, name)
        candidates: list[Box] = []
        for _ in range(15):
            self._sleep(0.1)
            candidates = []
            for identifier, element in self.writes.find_titled(name):
                if identifier.startswith(ROW_PREFIX) or identifier.startswith("chat_"):
                    continue
                frame = self.perceiver.ax.frame(element)
                if frame is not None and frame[1] >= box[3]:
                    candidates.append(frame)
            if candidates:
                break
        if not candidates:
            self._clear_search()
            return False, "搜索结果里没有标题精确匹配的项"
        target = min(candidates, key=lambda frame: frame[1])
        ok, why = self.backend.click(centre(target), expect_pid=self.pid)
        self._clear_search()
        return ok, why

    def _clear_search(self) -> None:
        search = self._observe()[0].get(SELECTORS["search_field"])
        if search is not None and (self.perceiver.ax.value(search) or ""):
            self.writes.set_value(search, "")

    def _read_is_ours(self, text: str, name: str) -> bool:
        """识别行是不是我们刚打的字（打歪进输入条时的认领）：去空白后，一方包含另一方。"""
        a = "".join((text or "").split())
        b = "".join((name or "").split())
        if len(a) < 3 or len(b) < 3:
            return False
        return b in a or a in b

    def _search_box_anchor(self, cv: WechatCvBackend) -> Point | None:
        """搜索框点击点：合取定位（12-10 zhp 定调——不许单元素定位，条件要清晰稳定）。

        候选=顶部带里 OCR 到「搜索」的行（排除「搜一搜」），每个候选跑三条命名条件：
          文字  行文本含「搜索」；
          白框  候选框外扩一圈以白底为主（min(RGB)≥246 占比）——列表灰底(~237)
                过不了这条，杂窗/别家像素多半也不是这个白框；
          右邻  候选右侧近旁有小暗块（加号图标）——纯文字假阳性没有这个邻居。
        采信=≥2 条成立（文字+至少一条结构佐证）；单文字不采信，落比例档，
        浮层签名门仍在下游兜底。深色模式白框条件会失真，靠右邻补位。"""
        try:
            screen = cv.screen
            left, top, right, bottom = screen.win_list
            strip = (left, top, right, top + 0.09 * (bottom - top))
            lines = screen.ocr(strip)
        except Exception:  # noqa: BLE001 - 顶部带读不了就没有候选
            return None
        candidates = [AnchorCandidate(box=line.box, meta={"text": (line.text or "").replace(" ", "")})
                      for line in lines
                      if "搜索" in (line.text or "").replace(" ", "")
                      and "搜一搜" not in (line.text or "").replace(" ", "")]
        if not candidates:
            return None

        def _white(cand: AnchorCandidate) -> bool:
            l, t, r, b = cand.box
            h = max(b - t, 8.0)
            probe = (l - 6, t - 6, min(r + 3.0 * h, right - 8), b + 6)
            area = max(1.0, (probe[2] - probe[0]) * (probe[3] - probe[1]))
            return screen.count_where(probe, lambda px: px.min(axis=2) >= 246) / area >= 0.45

        def _plus(cand: AnchorCandidate) -> bool:
            l, t, r, b = cand.box
            h = max(b - t, 8.0)
            box_r = min(r + 3.0 * h, right - 8)  # 与白框探测同一右缘
            zone = (box_r + 4, t - h * 0.5, box_r + 4 + h * 1.2, b + h * 0.5)
            return screen.count_where(zone, lambda px: px.min(axis=2) < 170) >= 24

        picked = conjunctive_pick(candidates,
                                  [("文字", lambda c: "搜索" in c.meta["text"]),
                                   ("白框", _white), ("右邻", _plus)], require=2)
        if picked is None:
            if self.tracer is not None:
                self.tracer.log("wechat.search-anchor", ok=False, why="conditions_short", n=len(candidates))
            return None
        cand, verdicts = picked
        cx = (cand.box[0] + cand.box[2]) / 2
        cy = (cand.box[1] + cand.box[3]) / 2
        if self.tracer is not None:
            self.tracer.log("wechat.search-anchor", ok=True, conds=verdicts, pt=(round(cx), round(cy)))
        return (cx, cy)

    def _search_dismiss(self) -> None:
        """搜索路收场清残留：点回搜索框清掉我们的查询词，再点聊天区标题空白收掉浮层。
        全程不按 Esc（禁手）。收场不清，浮层就带着残留查询词留在人屏幕上
        （19:20 李四轮实证：李四李四李四 摆在框里）。尽力而为，清不掉就算了。"""
        try:
            cv = self._cv(force=True)
            if cv is None:
                return
            point = self._search_box_anchor(cv) or _search_click_point(
                self.perceiver.target.bounds, cv.screen.win_list,
                DEFAULT_PROFILE.num("panel_fallback_pt", 397.0))
            ok, _why = self._cv_click(point)
            if ok:
                self._sleep(0.2)
                self.backend.post_key(self.pid, "a", ("cmd",))
                self.backend.post_key(self.pid, "delete")
                self._sleep(0.1)
            l, t, r, b = self.perceiver.target.bounds
            self._cv_click((l + 0.70 * (r - l), t + 0.025 * (b - t)))   # 聊天区标题空白，收浮层
            self._sleep(0.2)
        except Exception:  # noqa: BLE001 - 收场清理尽力而为
            pass

    def _open_by_search_cv(self, name: str) -> tuple[bool, str]:
        """CV 档的搜索定位（识流同款架构，对照 biz-E-send-search-layout）：
        点搜索框 → 认浮层签名才写词 → 剪贴板粘贴 → 候选逐个试点+标题后验。

        实证事实（录屏+壳运行时事件矩阵+识流源码）：①下拉是独立悬浮窗，按窗口 id 截
        主窗看不见它——按屏幕矩形截（capture_region，图里合成悬浮窗）；壳的窗口清单
        不吐在屏标记，按窗口找悬浮窗永远找不到。②壳运行时的合成点击必须真移光标+显式
        HID 事件源（post_click 已改）。③搜索词直接键入（盲打同款机制，不走剪贴板）；
        送没送进去由结果轮询判——刷新了就是进去了。④浮层激活认签名（「搜索网络结果/最近在搜」），没等到不写词。⑤候选精确
        匹配优先、逐个试点，每点一个自己核标题，不对就试下一条（禁 Esc）；一个候选都没有才
        查「字粘歪进聊天输入条没有」，歪了只清自己粘的。⑥回车不能按——微信搜索的回车
        开的是「搜一搜」全网面板，不是会话。⑦搜索框点位必须按列表面板参照算：比例档
        左侧区域是按面板宽标定的，面板宽固定、不随窗口伸缩；拿整窗比例硬算，宽窗上
        搜索框被算进聊天工具栏（20:4x 李四轮实证点在 (604,128)），浮层永远出不来。"""
        self._ensure_front()
        why = "没试"
        overlay_open = False   # 浮层一旦开过，收场就得清（不清就带残留词留在人屏幕上）
        box_ready = False      # 框里已核实有目标名：后续轮次不再动框，只重试读结果
        for attempt in range(3):
            self._ensure_front()   # 每轮重新确保前台
            self.perceiver.refresh_target()   # 窗口会被人挪/缩放（实测 20:1x 李四轮），每轮重取几何
            cv = self._cv(force=True)   # 面板参照要新帧：自检在开帧时做，旧帧的 win_list 可能是挪动前的
            if cv is None:
                if overlay_open:
                    self._search_dismiss()
                return False, "主窗帧截不到，搜索定位做不了"
            point = self._search_box_anchor(cv) or _search_click_point(
                self.perceiver.target.bounds, cv.screen.win_list,
                DEFAULT_PROFILE.num("panel_fallback_pt", 397.0))
            l, t, r, b = self.perceiver.target.bounds
            w, h = r - l, b - t
            results_region = (l + 0.03 * w, t + 0.045 * h, l + 0.42 * w, t + 0.48 * h)
            if box_ready:
                # 粘贴已核实：读结果失败只许重读，不许清框重贴——眼睛瞎时把做对的事
                # 推倒重来，人看到的就是「输入→删除→重输」的神经病循环（19:40 FTZ 轮）
                texts = [""]   # 空 baseline：结果区一有内容就算刷新
            else:
                ok, why = self._cv_click(point)
                if not ok:
                    if overlay_open:
                        self._search_dismiss()
                    return False, f"搜索框没点成：{why}"
                activated = False
                front_lost = False
                probe_cv = None
                probe_frames = 0
                probe_failed = 0
                probe_started = self._clock()
                for _ in range(8):
                    self._sleep(0.25 if probe_cv is None else 0.3)   # 下拉出现通常在半秒内，第一拍快探
                    if not self._still_front():
                        # 中途被切前台：浮层已被微信自己收掉，再拍就是别人的屏
                        front_lost = True
                        why = "等浮层时微信被切到前台之外——浮层已被收掉，本轮作废，下轮重新提前台重搜"
                        break
                    _at = self._clock()
                    try:
                        probe = self.perceiver.frames.capture_region(results_region)
                    except Exception:  # noqa: BLE001 - 截不到就再等一轮
                        probe_failed += 1
                        if self.tracer is not None:
                            self.tracer.log("wechat.search-probe", ok=False, failed=probe_failed,
                                            seconds=round(self._clock() - _at, 2))
                        continue
                    probe_frames += 1
                    cv_probe = WechatCvBackend(probe, self.perceiver.ocr_engine)
                    probe_cv = cv_probe
                    texts = ["".join((x.text or "").split()) for x in cv_probe.screen.ocr(results_region)]
                    if any("网络结果" in s or "最近在搜" in s for s in texts if len(s) >= 4):
                        activated = True
                        overlay_open = True
                        break
                if self.tracer is not None:
                    self.tracer.log("wechat.search-probe", ok=activated, frames=probe_frames, failed=probe_failed,
                                    seconds=round(self._clock() - probe_started, 2))
                if activated:
                    self._trace_frame(f"step1-overlay-a{attempt}", probe_cv, name)
                if not activated:
                    if front_lost:
                        # 失焦即浮层自收：不再当「浮层开着」清场（清场点击也是盲的）
                        overlay_open = False
                        self._sleep(1.0)
                        continue
                    # 两类失败要分开说（12-09 实证：点击其实成功、是读回瞎了——截屏撞车/弹窗挡着），
                    # 一律说「浮层没出现」会把眼睛的病当成手的病
                    if probe_cv is None:
                        why = "浮层开没开验证不了：这轮一张区域帧都没拍到（截屏一直失败）"
                    else:
                        why = f"搜索浮层没出现：点了，等了 {self._clock() - probe_started:.1f} 秒拍了 {probe_frames} 帧，帧里没有浮层签名"
                        self._dump_search_scene(name, probe_cv, how=f"noact-{attempt}")
                    self._sleep(1.0)   # 不按 Esc（整条搜索路禁 Esc）：下一轮点搜索框会重置状态
                    continue
                # 写词：直接键入（和聊天输入框盲打同一机制，实弹验证过可靠）。
                # 不走剪贴板——粘贴要处理「还剪贴板 vs 微信异步消费」的赛跑，验证只能靠
                # 截屏看前端；键入没有这个赛跑，送没送进去由结果轮询判（刷新了=进去了）。
                # 19:44 用户点破：为自己写进剪贴板的字符串去截屏 OCR，蠢。
                self.backend.post_key(self.pid, "a", ("cmd",))   # 框里有残留先清掉，防拼接
                self._sleep(0.1)
                self.backend.post_key(self.pid, "delete")
                self._sleep(0.1)
                self.backend.post_text(self.pid, name)
                self._sleep(0.3)   # 等下拉按新词刷新
                if self.tracer is not None:
                    self.tracer.log("wechat.search-type", chars=len(name))
                box_ready = True   # 已写入：后续轮次只重读结果，不动框；结果一直不刷新才重写
            # 下拉实时搜：轮询到结果刷新出来就走（首拍 0.5 秒、之后 0.3）。
            # 「刷新了」= 词进去了的证据：识别文本和写词前（还是「最近在搜」）不一样，
            # 或出现了目标名。轮完一遍还没刷新 → 词可能没进去 → 下一轮清掉重打。
            cv_ov = None
            baseline = tuple(texts)
            refreshed = False
            front_lost = False
            for poll in range(5):
                self._sleep(0.5 if poll == 0 else 0.3)
                if not self._still_front():
                    # 中途被切前台：结果区拍到的已是别人的屏，「刷新了」会误判
                    front_lost = True
                    why = "等结果刷新时微信被切到前台之外——浮层已被收掉，本轮作废，下轮重新重搜"
                    break
                try:
                    region_frame = self.perceiver.frames.capture_region(results_region)
                except Exception:  # noqa: BLE001 - 截不到就再等一轮
                    continue
                if cv_ov is None or cv_ov.screen.frame is not region_frame:
                    cv_ov = WechatCvBackend(region_frame, self.perceiver.ocr_engine)
                lines_now = ["".join((x.text or "").split()) for x in cv_ov.screen.ocr(results_region)]
                if any(_paste_landed(s, name) for s in lines_now) or tuple(lines_now) != baseline:
                    refreshed = True
                    break
            if front_lost:
                # 失焦即浮层自收：框里残留的词也不可信，整段重搜
                overlay_open = False
                box_ready = False
                self._sleep(1.0)
                continue
            if not refreshed:
                why = "结果区没刷新：词可能没进去，下轮清掉重打"
                box_ready = False
                self._sleep(1.0)
                continue
            self._trace_frame(f"step2-refreshed-a{attempt}", cv_ov, name,
                              extra={"poll_lines": len(lines_now)})
            region_frame = cv_ov.screen.frame
            all_lines = list(cv_ov.screen.ocr(results_region))
            # 「搜索网络结果」分界以下是网页搜索建议（点了开搜一搜不是开会话）
            web_top = next((x.box[1] for x in all_lines
                            if "搜索网络结果" in "".join((x.text or "").split())), None)
            compact = "".join(name.split())
            lines = [x for x in all_lines
                     if _candidate_line_matches(x.text or "", name)
                     and (x.box[2] - x.box[0]) >= 16   # 只挡单字符杂点：两字名实测 ~28pt，
                                                       # 40 会把短名全杀掉（20:57 李四轮实证）
                     and (web_top is None or x.box[1] < web_top)]
            lines.sort(key=lambda x: ("".join((x.text or "").split()) != compact, x.box[1]))
            self._trace_frame(f"step3-candidates-a{attempt}", cv_ov, name,
                              extra={"candidates": len(lines), "all_lines": len(all_lines)})
            if not lines:
                # 一个候选都没有：查字粘歪没有（点击没落时会进聊天输入条），并落盘现场
                cv_main = self._cv(force=True)
                if cv_main is not None:
                    strip = (l + 0.04 * w, t + 0.80 * h, l + 0.90 * w, t + 0.90 * h)
                    if any(self._read_is_ours(x.text or "", name) for x in cv_main.screen.ocr(strip)):
                        self.backend.post_key(self.pid, "a", ("cmd",))
                        self._sleep(0.1)
                        self.backend.post_key(self.pid, "delete")
                        why = "字粘进了聊天输入条（搜索框没点中），已清掉自己粘的"
                self._dump_search_scene(name, cv_ov, how=f"noresult-{attempt}")
                if attempt == 0 and why == "没试":
                    # 严格同名（12-09 定调）：首轮就没有同名候选，重搜同词不会变出新的，
                    # 直接带可见列表收场，让调用方改参数
                    self._search_dismiss()
                    return False, self._no_exact_match_reason(name)
            opened = False
            for line in lines:
                if not self._still_front():
                    # 点候选前最后一道闸：行坐标是几百毫秒前拍帧算的，切走就不可信
                    why = "点候选前微信被切到前台之外——行位置不可信，本轮作废，下轮重新重搜"
                    overlay_open = False
                    box_ready = False
                    break
                point = ((line.box[0] + line.box[2]) / 2, (line.box[1] + line.box[3]) / 2)
                ok, why = self._cv_click(point)
                if not ok:
                    continue
                self._sleep(0.4)
                if self._wait_chat(name, timeout_s=2.0, alt=(line.text or "").strip() or None):
                    self._search_alt = (line.text or "").strip()
                    opened = True
                    break
                self._trace_frame(f"step4-rowmissed-a{attempt}", self._cv(force=True), name,
                                  extra={"picked_line_len": len(line.text or "")})
                # 没开成目标会话就试下一条；全程不按 Esc（同上，Esc 会把点开的会话一起撤掉）
            if opened:
                return True, "cv-search"
            self._sleep(1.0)   # 下一轮重点搜索框会重选旧词，粘贴自动覆盖；不按 Esc
        if overlay_open:
            self._search_dismiss()
        return False, f"搜索三轮都没找到结果（最后一轮：{why}）"


    def _no_exact_match_reason(self, name: str) -> str:
        """搜索/列表里没有严格同名会话时的收场话术：带可见会话让调用方改参数重入。"""
        rows: list = []
        cv = self._cv()
        if cv is not None:
            try:
                rows = cv.session_rows()
            except Exception:
                rows = []
        shown: list[str] = []
        for row in rows[:12]:
            nm = (row.name or "").strip()
            if not nm:
                continue
            shown.append(nm if self.policy.decide_read(nm) == ALLOW else mask(nm))
        if self.tracer is not None:
            self.tracer.log("wechat.no-exact-match", ok=False, want=name, rows=len(rows), shown=shown)
        hint = "搜索结果里没有完全同名的会话：目标必须用微信里显示的全名（严格匹配，不用简称）。"
        near = [t for t in shown if t.startswith(name[:2]) or name.startswith(t[:2])]
        if near:
            return hint + f"名字最接近的可见会话：{'、'.join(near[:3])}。要用它请改用这个全名重发。"
        if shown:
            return hint + f"当前可见的会话：{'、'.join(shown[:8])}。"
        return hint + "会话列表此刻读不出来，请稍后重试。"

    def _trace_frame(self, how: str, cv: "WechatCvBackend | None",
                     name: str = "", extra: dict | None = None) -> None:
        """搜索流程逐步截图（2026-12-23 zhp「每步截图，就知道卡在哪」）。

        DESKOP_TRACE_FRAMES=0 关；缺省开（当前排障期）。失败现场本就有
        _dump_search_scene 兜底，这里补的是成功路上的每一步——浮层什么时候
        没的、读到的行长什么样，看图说话不再靠猜。"""
        if os.environ.get("DESKOP_TRACE_FRAMES", "1").lower() in ("0", "false", "off"):
            return
        if cv is None:
            return
        self._dump_search_scene(name, cv, how=how, extra=extra)

    def _dump_search_scene(self, name: str, cv: WechatCvBackend, how: str = "miss",
                           extra: dict | None = None) -> None:
        """人专用排障：搜索现场的截图落盘到临时目录（整窗半尺寸截图 + 全窗识别行框，文字只留长度）。

        extra 有内容时一并落 extra.json——选点对账信息记在这里，可对账。
        不用 PIL：壳的打包运行时没有它（repo venv 才有），PNG 用 zlib 手工编码。"""
        try:
            import tempfile
            import zlib
            import struct
            from pathlib import Path as _Path
            import json as _json
            out = _Path(tempfile.gettempdir()) / f"deskop-search-debug-{how}-{int(self._clock())}"
            out.mkdir(exist_ok=True)
            rgb = cv.screen.pixels().astype("uint8")[::2, ::2]      # 半尺寸（隔行取样即可，排障够用）
            h, w = rgb.shape[:2]
            raw = b"".join(b"\x00" + rgb[y].tobytes() for y in range(h))

            def chunk(tag: bytes, data: bytes) -> bytes:
                return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

            png = (b"\x89PNG\r\n\x1a\n"
                   + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
                   + chunk(b"IDAT", zlib.compress(raw, 6))
                   + chunk(b"IEND", b""))
            (out / "full-window.png").write_bytes(png)
            lines = [{"len": len(x.text or ""), "box": [float(round(v, 1)) for v in x.box]}
                     for x in cv.screen.ocr(cv.screen.win)]
            (out / "lines.json").write_text(_json.dumps({"target_len": len(name), "lines": lines},
                                                        ensure_ascii=False, indent=1), encoding="utf-8")
            if extra:
                (out / "extra.json").write_text(_json.dumps(extra, ensure_ascii=False, indent=1),
                                                encoding="utf-8")
        except Exception:  # noqa: BLE001 - 排障落盘失败不影响主流程
            pass

    def _dump_verify_scene(self, typed: str, value_read: str, chat_read: str) -> None:
        """写入读回不一致时把现场落盘：这次打的原文、读回的原文、当时的整窗半尺寸截图。

        读回判定只存哈希（Tracer 的隐私设计），「61 字里多出来的 26 字是什么」就成了解不开的悬案
        （12-09 实证）。这里存原文+帧，本地临时目录，人自己看，下一个事故当场可判。"""
        try:
            import tempfile
            import zlib
            import struct
            import json as _json
            from pathlib import Path as _Path
            cv = self._cv(force=True)
            out = _Path(tempfile.gettempdir()) / f"deskop-verify-debug-{int(self._clock())}"
            out.mkdir(exist_ok=True)
            (out / "readback.json").write_text(_json.dumps(
                {"typed": typed, "value_read": value_read, "chat_read": chat_read,
                 "typed_len": len(typed), "value_len": len(value_read)},
                ensure_ascii=False, indent=1), encoding="utf-8")
            if cv is not None:
                rgb = cv.screen.pixels().astype("uint8")[::2, ::2]
                h, w = rgb.shape[:2]
                raw = b"".join(b"\x00" + rgb[y].tobytes() for y in range(h))

                def chunk(tag: bytes, data: bytes) -> bytes:
                    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

                png = (b"\x89PNG\r\n\x1a\n"
                       + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
                       + chunk(b"IDAT", zlib.compress(raw, 6))
                       + chunk(b"IEND", b""))
                (out / "full-window.png").write_bytes(png)
        except Exception:  # noqa: BLE001 - 排障落盘失败不影响主流程
            pass

    def _already_open(self, name: str) -> bool:
        """右侧标题带判定「已经开着」。

        标题带 OCR 会把名字截断（李四的大视频卡让标题只读出「王」）或暂时读空，单帧
        严格比对会把「开着」判成「没开」，白白走一遍几十秒的搜索（12-09 read 李四实证：
        已开着却搜索 47 秒后失败）。所以：强拍重读三轮扛重绘；读到目标名的非空前缀时，
        交叉查会话列表——可见行里没有别的行也叫这个前缀（排除「王」是另一位联系人的
        重名歧义），才认「已开着」；有歧义或看不见列表就不赌，走搜索（那条路自己会带
        全名别名核验）。"""
        self._last_title_read = ""
        for attempt in range(3):
            read = self._observe(force=not self._last_title_read)[1].chat_name or ""
            self._last_title_read = read
            if self.tracer is not None:
                self.tracer.log("wechat.gate-read", attempt=attempt, read=read)
            if self._target_matches(read, name, None):
                return True
            if self._cv_mode and self._row_selected(name):
                return True   # 行选中=右侧正开着它；标题 OCR 读不出也不影响这个判断
            if read and name.startswith(read) and self._prefix_owner_is_only_target(read, name):
                return True
            if read and not name.startswith(read):
                return False   # 读到的是别的完整名字：不是没读全，是真没开——切换路径不多等
            self._sleep(0.25)  # 空读/截断读才值得再等标题带重绘
        return False

    def _prefix_owner_is_only_target(self, read: str, name: str) -> bool:
        """这个前缀读法是不是只可能属于目标：可见会话行里没有别的行也以它开头。
        列表看不见时不赌（返回否，走搜索）。被选中的行始终可见（微信钉住选区），
        所以「真开的是王五、列表里只有李四」这种误判场景不会出现。"""
        cv = self._cv()
        if cv is None:
            return False
        for row in cv.session_rows():
            row_name = (row.name or "").strip()
            if not row_name or self._name_read_matches(row_name, name):
                continue   # 空行、目标自己的行都不算别的归属
            if row_name.startswith(read):
                return False
        return True

    def _row_selected(self, name: str) -> bool:
        """CV 档下目标行是不是选中态（绿底）。用缓存帧，不额外截图。"""
        if not self._cv_mode:
            return False
        cv = self._cv()
        if cv is None:
            return False
        for row in cv.session_rows():
            if self._name_read_matches(row.name, name):
                return row_selected(cv.screen, row.frame)
        return False

    def _wait_chat(self, name: str, *, timeout_s: float, alt: str | None = None) -> bool:
        """标题核验。alt=本次操作点中的联系人行识别文本：调用名是简称时（联系人→
        联系人张三三）标题读回的全名跟原名长度对不上，认原名或 alt 任一即过。
        alt 还认「读回是 alt 的非空前缀」：标题带 OCR 会把名字截断（12-09 李四轮实证——
        聊天里的大视频卡让标题只读出「王」一个字，长度门 1 vs 2 判假，会话其实早开成了）。
        邻名不会被误放：别的会话读出来的是它的全名，不是我们目标的前缀。"""
        start = self._clock()
        first = True
        grace = False   # 空读宽限只用一次：标题带重绘（12-09 李四轮实证，点击后空读能持续 1.5 秒以上）
        while True:
            # 头一读必须强拍：调用方刚点完，缓存里可能还是点击前的画面，拿旧帧核验等于没核
            read = self._observe(force=first)[1].chat_name
            if self._target_matches(read, name, alt):
                return True
            if self._cv_mode and self._row_selected(name):
                return True   # 行选中=开成了（标题 OCR 滞后/读不出都不算失败）
            first = False
            deadline = timeout_s + (1.5 if (not read and not grace) else 0.0)
            if not read:
                grace = True
            if self._clock() - start >= deadline:
                return False
            self._sleep(0.1)

    def _debug_shot(self, label: str) -> None:
        """设了 DESKOP_DEBUG_DIR 就把当前帧存成 PNG：人可以自己看每一步微信长什么样。"""
        root = os.environ.get("DESKOP_DEBUG_DIR")
        if not root:
            return
        try:
            frame = self.perceiver.frame(force=True, max_age_ms=0)
            from PIL import Image

            img = Image.fromarray(frame.pixels()[:, :, :3].astype("uint8"))
            path = Path(root) / f"{time.strftime('%H%M%S')}-{label}.png"
            path.parent.mkdir(parents=True, exist_ok=True)
            img.save(path)
            logger.info("调试截图 %s", path)
        except Exception:  # noqa: BLE001 - 调试截图永远不影响主流程
            pass

    def _give_back(self) -> None:
        if self._prev_front is not None and self._prev_front != self.pid:
            self.backend.give_back(self._prev_front)

    def _restore_front(self) -> None:
        """把发送期间拿走的前台还给原来的应用（12-09 定调：切回=切后台，不动微信会话）。"""
        if self._prev_front is not None and self._prev_front != self.pid:
            self.backend.give_back(self._prev_front)
            if self.tracer is not None:
                self.tracer.log("wechat.switch-back", ok=True, how="front-restored")
        elif self.tracer is not None:
            self.tracer.log("wechat.switch-back", ok=True, how="front-was-already-user-or-wechat")

    def release(self, *, force: bool = False) -> dict[str, Any]:
        """把我们切过去的会话切回用户原来开着的那个。用户自己已经换过会话时不动他的。

        force：跳过「等用户停手」那道门。发送成功后 2 秒的切回用它——那是定好的规矩
        （12-09：发完 2 秒切回），礼貌等待会让它静默落空。"""
        _, state = self._observe()
        current = state.chat_name
        # 门和全程核验同口径（_target_matches+行选中态）：标题带截断（李四读成王）
        # 或读到杂字时，严格比对会把「就是我们切的」误判成「不是」，切回静默落空
        if self._pinned is None or not (
                self._target_matches(current, self._pinned, None) or self._row_selected(self._pinned)):
            self._forget()
            return {"restored": False, "reason": "当前打开的不是我们切的会话，不动"}
        if not self._switched_by_us:
            self._forget()
            return {"restored": False, "reason": "这个会话本来就开着，不是我们切过去的，不用切回"}
        if self._prev_chat is None or self._name_read_matches(self._prev_chat, self._pinned):
            self._forget()
            return {"restored": False, "reason": "切之前微信没有打开任何会话，就让现在这个开着"}
        if not self.foreground.allowed:
            return {"restored": False, "reason": "不允许抢前台，晚些再切回"}
        if not force:
            waited = self.backend.wait_idle(timeout_s=10.0)
            if waited is None:
                return {"restored": False, "reason": "你正在用电脑，晚些再切回"}
        if self.backend.activate(self.pid) is None:
            return {"restored": False, "reason": "没能把微信提到前台"}
        try:
            self._sleep(0.25)
            if self._cv_mode:
                found = self._cv_row(self._prev_chat)
                row_box = found[0] if found else None
                ok = False
                if row_box is not None:
                    ok, _ = self._cv_click(centre(row_box))
            else:
                idx, _ = self._observe()
                row = self._row(idx, self._prev_chat)
                if row is not None:
                    ok, _ = self.backend.click(centre(self.perceiver.ax.frame(row)), expect_pid=self.pid)
                else:
                    ok, _ = self._open_by_search(idx, self._prev_chat)
            restored = ok and self._wait_chat(self._prev_chat, timeout_s=1.5)
        finally:
            self._give_back()
        self._forget()
        if self.tracer is not None:
            self.tracer.log("wechat.release", ok=restored)
        return {"restored": restored}

    def _forget(self) -> None:
        self._pinned = None
        self._prev_chat = None
        self._prev_front = None
        self._switched_by_us = False

    # ---- 动 ------------------------------------------------------------------------------

    def send_text(self, name: str, text: str, *, client_msg_id: str | None = None, keep_open: bool = True) -> SendResult:
        """往 name 发一条文字。返回三态：发出并核实了 / 确定没发出去 / 做了动作但核实不了。"""
        start = self._clock()
        steps: list[str] = []
        # 每步耗时记进 detail（step_seconds）：「为啥这么慢」从此有账可查，不用猜；
        # 每步落一条带墙钟时间戳的日志（卡在哪一步、卡了多久，账上直接看）
        marks: dict[str, float] = {}
        wall: dict[str, str] = {}
        timeline: list[dict[str, Any]] = []

        def mark(step: str) -> None:
            steps.append(step)
            marks[step] = round(self._clock() - start, 2)
            wall[step] = time.strftime("%H:%M:%S")
            timeline.append({"step": step, "at": wall[step], "elapsed_s": marks[step]})
            logger.info("send 步骤 %s 于 %s（+%.1fs）目标=%s", step, wall[step], marks[step], mask(name))
        self.stop.check()
        self.policy.check_send(name)
        if self._ensure_window_visible():
            mark("reposition")
        if not (text or "").strip():
            raise OperatorError("消息不能为空", code="empty_text")
        if client_msg_id:
            earlier = self.send_log.lookup(client_msg_id)
            if earlier is not None and earlier.get("state") in (SENT, UNKNOWN):
                return SendResult(state=str(earlier["state"]), chat=name, text=text, client_msg_id=client_msg_id,
                                  replayed=True, reason="这个 client_msg_id 之前已经发出过，不重复发",
                                  steps=["replayed"], detail={"chars": len(text), "first_seconds": earlier.get("seconds")})
        self.quota.check(name)
        if self._cv_last:
            idx = None   # CV 档：门里马上强拍新帧，这里再整读一遍是白拍（12-09 计时实证省 ~0.4s）
        else:
            idx, state = self._ensure_ax_tree(*self._observe())  # 先确认界面树活着，别在塌掉的树上找控件
        opened = self.open_chat(name)
        target = opened.resolved or name   # 简称搜索点中的是全名行，后续核验认全名（resolved）
        mark("open")
        try:
            idx, state = self._observe()
            if not self._target_matches(state.chat_name, target, opened.resolved) \
                    and not self._row_selected(name):
                raise WrongChat("要写入时，当前打开的不是指定的会话", detail={"chat": mask(name)})
            if "\n" in text or "\r" in text:
                raise OperatorError("消息里不能有换行：逐段输入会把回车当成发送", code="multiline_text")
            element = idx.get(SELECTORS["input"]) if idx is not None else None
            if self._cv_mode:
                # CV 档：没有树上的输入框元素，点一下输入框放焦点（等于人点输入框）
                self._ensure_front()
                ok, why = self._cv_click(self._cv_input_point())
                if not ok:
                    raise OperatorError(f"点输入框没点成：{why}", code="input_click_failed")
                self._sleep(0.2)
            elif not state.input_focused:
                self.writes.set_focused(element)
                self._sleep(0.15)
            # 发送前无条件清空输入框（见 _clear_input_box）：不读框里有什么再决定，
            # 幻影草稿读数本身不可靠，无条件清是唯一不受读数噪声影响的写法
            self._clear_input_box(element)
            mark("clear-input")
            self.quota.acquire(name)
            self._type_like_human(element, text, target, alt=opened.resolved)
            mark("write")
            self._sleep(0.6)   # 打字触发的全窗重绘先落定：等太短标题带常读到半绘杂字，
                               # 掉进行选中兜底再付一拍截图（19:30 李四轮 readback 后又 +11s 实证）
            # 读回要扛打字触发的全窗重绘：单帧会读到半绘的输入框（误报「读回不一致」，
            # 而此时 Return 还没按——报失败实际没发还算安全，但这条路径在 Return 之前）。
            # 强拍新帧重读三轮，任何一帧对上就继续。
            value_ok = False
            chat_ok = False
            for attempt in range(3):
                mark("readback")
                _round_at = self._clock()
                state = self._observe(force=True)[1]
                _read_at = self._clock()
                draft, trusted = (self._read_draft_via_clipboard() if self._cv_mode
                                  else (state.value or "", True))
                # 剪贴板读回＝字节级原文，精确比对（OCR 模糊匹配退役：错字漏行全是它的假阴性）
                value_ok = trusted and draft == text
                chat_ok = self._target_matches(state.chat_name, target, opened.resolved) \
                    or self._row_selected(name)   # 标题读到杂字/截断时，行选中态兜底
                if self.tracer is not None:
                    # 截屏耗时和判定耗时分开记（判定里若又拍了帧，verdict_seconds 会暴露）
                    self.tracer.log("wechat.readback-round", attempt=attempt,
                                    read_seconds=round(_read_at - _round_at, 2),
                                    verdict_seconds=round(self._clock() - _read_at, 2),
                                    value_ok=value_ok, chat_ok=chat_ok, chat=state.chat_name or "",
                                    clipboard_read=self._cv_mode,  # bool：tracer 掩一切 str，via 字串会被吃掉（12-09 同课）
                                    value_len=len(draft or ""), chat_len=len(state.chat_name or ""),
                                    alt_len=len(opened.resolved or ""))
                if value_ok and chat_ok:
                    break
                self._sleep(0.4)
            if not value_ok or not chat_ok:
                self._debug_shot("verify-fail")
                self._dump_verify_scene(text, state.value or "", state.chat_name or "")
                if (not trusted) or (not self._cv_mode and not state.value):
                    # 读不可靠（CV 档＝cmd+C 没落地，焦点不在输入框；树档＝读不到内容）。
                    # 12-10 同事机实弹：读取偏下一行漏掉第一行，
                    # 假阴性触发清框，把打对的字撤了）。验证不了≠没打上：不清框不重发，
                    # 留现场如实报；上层若重试，发送前的无条件清框自会了结残留。
                    raise VerificationFailed("读回读不到输入框内容（读不可靠，框内保留）", state=FAILED,
                                             detail={"chat": mask(name), "value_read": "", "reliable": False})
                self._clear_input(expected=text)
                raise VerificationFailed("写入后读回的不一致", state=FAILED,
                                         detail={"chat": mask(name), "value_read": mask(draft or ""),
                                                 "chat_read": mask(state.chat_name or "")})
            self.stop.check()  # 按发送键前的最后一道：此刻到按键之间只剩一次 AX 读的间隔
            mark("press-return")
            self.backend.post_key(self.pid, "return")
            cleared = self._wait_input_empty(timeout_s=2.5)
            if not cleared and self.send_policy.fallback_command_return:
                self.backend.post_key(self.pid, "return", ("cmd",))
                cleared = self._wait_input_empty(timeout_s=2.5)
                mark("return-cmd" if cleared else "return-cmd-no-effect")
            else:
                mark("return")
            state = "sent"
            reason = ""
            if not cleared:
                self._clear_input(expected=text)
                state, reason = FAILED, "按了发送键，输入框没有清空"
            # 事后不加读（12-10 zhp 定调：核对就两条——框里是原文、头顶是目标会话，
            # 都在 return 前核完）。输入框被微信自己清空＝应用亲口的回执，零成本。
            mark("verify")
            result = SendResult(state=state, chat=name, text=text, client_msg_id=client_msg_id or "", mode="silent",
                                seconds=self._clock() - start, reason=reason, steps=steps,
                                detail={"step_seconds": dict(marks), "steps": timeline, "resolved": target})
        except OperatorError as exc:
            detail = {"steps": timeline}
            if getattr(exc, "detail", None):
                detail["error"] = exc.detail   # 失败时的实际读回（value_read/chat_read 等）进账本
            self.send_log.record(chat=name, state=FAILED, client_msg_id=client_msg_id or "", text=text,
                                 seconds=self._clock() - start, reason=exc.code, mode="silent", steps=timeline,
                                 detail=detail)
            if "write" in steps and (getattr(exc, "detail", None) or {}).get("reliable", True):
                try:
                    # 这个会话这轮我们打过字，残留几乎必然是我们的：无条件清
                    # （12-09 定调「只要有残留就直接清」）；读数错也不留脏。
                    # 例外＝读不可靠（reliable=False）：读漏第一行这类假阴性不许撤字。
                    self._clear_input(expected=text)
                except OperatorError:
                    pass
            self._restore_front()   # 失败的发送也不许把前台留在微信（14:21 残留实证）
            if self.tracer is not None:
                self.tracer.log("wechat.send", ok=False, seconds=self._clock() - start, code=exc.code, chat=name, chars=len(text))
            raise
        self.send_log.record(chat=name, state=result.state, client_msg_id=client_msg_id or "", text=text,
                             seconds=result.seconds, reason=reason, mode=result.mode, steps=timeline)
        self.last_operation = self._clock()
        if self.tracer is not None:
            self.tracer.log("wechat.send", ok=result.state == SENT, seconds=result.seconds, state=result.state, chat=name, chars=len(text))
        if result.state == SENT:
            # 12-09 定调：切回=把微信切到后台（前台还给原来的应用），微信内部停在哪个会话不用动。
            # 点回原会话得再抢一次前台，正是闪来闪去的根源。切会话只留给显式的 deskop release。
            self._sleep(2.0)
            self._restore_front()
        return result

    def send_file(self, name: str, path: str, *, client_msg_id: str | None = None) -> SendResult:
        """往 name 发一个本地文件（图片也走这里：微信按内容自己定型）。

        粘贴大法（12-10 拍板，替掉「点文件按钮→打开面板→前往文件夹」的长链——那一路
        对前台竞态太敏感，步骤也多）：文件引用写进剪贴板 → 聊天框 ⌘V 成文件卡片 →
        回车发送 → 聊天区核验文件名。剪贴板用完即还：动它之前先拍照，发完（无论成败）
        按变更号还原，期间用户动过剪贴板就不碰。结果三态同 send_text；幂等键同
        client_msg_id——文件重发就是重复文件，同一个编号绝不发第二遍。"""
        start = self._clock()
        steps: list[str] = []
        marks: dict[str, float] = {}
        wall: dict[str, str] = {}
        timeline: list[dict[str, Any]] = []

        def mark(step: str) -> None:
            steps.append(step)
            marks[step] = round(self._clock() - start, 2)
            wall[step] = time.strftime("%H:%M:%S")
            timeline.append({"step": step, "at": wall[step], "elapsed_s": marks[step]})
            logger.info("send-file 步骤 %s 于 %s（+%.1fs）目标=%s", step, wall[step], marks[step], mask(name))

        self.stop.check()
        self.policy.check_send(name)
        target_path = Path(os.path.expanduser(str(path or "")))
        if not target_path.is_file():
            raise OperatorError(f"文件不存在或不是普通文件：{target_path.name}", code="file_missing")
        size_mb = target_path.stat().st_size / (1024 * 1024)
        limit_mb = float(self.send_policy.max_file_mb)
        if size_mb > limit_mb:
            raise OperatorError(f"文件 {size_mb:.1f}MB 超过上限 {limit_mb:g}MB", code="file_too_large")
        if client_msg_id:
            earlier = self.send_log.lookup(client_msg_id)
            if earlier is not None and earlier.get("state") in (SENT, UNKNOWN):
                return SendResult(state=str(earlier["state"]), chat=name, text=str(target_path),
                                  client_msg_id=client_msg_id, replayed=True,
                                  reason="这个 client_msg_id 之前已经发出过，不重复发",
                                  steps=["replayed"], detail={"file": target_path.name,
                                                              "first_seconds": earlier.get("seconds")})
        self.quota.check(name)
        opened = self.open_chat(name)
        target = opened.resolved or name
        mark("open")
        saved_clipboard = self.backend.pasteboard_save()
        try:
            idx, state = self._observe()
            if not self._target_matches(state.chat_name, target, opened.resolved) \
                    and not self._row_selected(name):
                raise WrongChat("要写入时，当前打开的不是指定的会话", detail={"chat": mask(name)})
            self._ensure_front()
            mark("front")
            if self._chat_blocked():
                raise ChatBlocked("聊天侧被内嵌面板盖住：粘贴进不去，核验也会读到面板")
            # 发送前无条件清空输入框（send_text 同款纪律）：最后那记 Return 发的是文件卡片，
            # 框里若留着人的草稿，卡片没插成时这记回车就会把草稿当消息发出去——先把纸擦干净。
            element = idx.get(SELECTORS["input"]) if idx is not None else None
            if self._cv_mode:
                ok, why = self._cv_click(self._cv_input_point())
                if not ok:
                    raise OperatorError(f"点输入框没点成：{why}", code="input_click_failed")
                self._sleep(0.2)
            elif not state.input_focused:
                self.writes.set_focused(element)
                self._sleep(0.15)
            self._clear_input_box(element)
            mark("clear-input")
            after_write = self.backend.pasteboard_write_file(str(target_path))
            # 还原凭据换成「我们自己写完之后」的变更号：还原守卫拿它对变更号，
            # 只在"我们写完之后没人动过"时还原——我们自己的写入不算"动过"。
            saved_clipboard = (after_write, saved_clipboard[1])
            mark("clipboard")
            self.quota.acquire(name)
            self.backend.post_key(self.pid, "v", ("cmd",))
            self._sleep(0.8)
            mark("paste")
            # 卡片进没进去得核实：AX 的 value 读不到文件卡片，认发送按钮——空框时它是不亮的。
            _idx, pasted = self._observe()
            if not pasted.send_enabled:
                self._debug_shot("paste-no-effect")
                raise OperatorError("⌘V 之后输入框还是空的：文件卡片没进去（前台或焦点被人动了），可以原样重试",
                                    code="paste_no_effect")
            self.stop.check()  # 按发送键前的最后一道：此刻到按键之间只剩一次系统动作的间隔
            mark("press-return")
            self.backend.post_key(self.pid, "return")
            self._sleep(0.6)
            mark("verify")
            state_ = UNKNOWN
            reason = "回车后聊天区没读到文件名气泡，会话行预览里也没有"
            for _ in range(3):
                seen = self._last_message()
                if seen is not None and self._file_seen(seen[0], target_path.name):
                    state_, reason = SENT, ""
                    break
                self._sleep(0.5)
            if state_ != SENT and self._row_carries_message(target, target_path.name):
                state_, reason = SENT, ""
                mark("verify-by-row")
            result = SendResult(state=state_, chat=name, text=str(target_path), client_msg_id=client_msg_id or "",
                                mode="file", seconds=self._clock() - start, reason=reason, steps=steps,
                                detail={"step_seconds": dict(marks), "steps": timeline, "resolved": target,
                                        "file": target_path.name, "size_mb": round(size_mb, 2)})
        except OperatorError as exc:
            detail: dict[str, Any] = {"steps": timeline}
            if getattr(exc, "detail", None):
                detail["error"] = exc.detail
            detail["clipboard_restored"] = self.backend.pasteboard_restore(saved_clipboard)
            self.send_log.record(chat=name, state=FAILED, client_msg_id=client_msg_id or "", text=str(target_path),
                                 seconds=self._clock() - start, reason=exc.code, mode="file", steps=timeline,
                                 detail=detail)
            self._restore_front()   # 失败的发送也不许把前台留在微信
            if self.tracer is not None:
                self.tracer.log("wechat.send-file", ok=False, seconds=self._clock() - start, code=exc.code, chat=name)
            raise
        except BaseException:
            # 预料之外的异常：剪贴板里是我们写的文件引用，一样要还（详细记录在 OperatorError 那条里）。
            self.backend.pasteboard_restore(saved_clipboard)
            raise
        self.send_log.record(chat=name, state=result.state, client_msg_id=client_msg_id or "", text=str(target_path),
                             seconds=result.seconds, reason=reason, mode="file", steps=timeline)
        result.detail["clipboard_restored"] = self.backend.pasteboard_restore(saved_clipboard)
        self.last_operation = self._clock()
        if self.tracer is not None:
            self.tracer.log("wechat.send-file", ok=result.state == SENT, seconds=result.seconds,
                            state=result.state, chat=name)
        if result.state == SENT:
            self._sleep(2.0)
            self._restore_front()
        return result

    @staticmethod
    def _file_seen(bubble: str, filename: str) -> bool:
        """文件气泡的读回判定：气泡里是文件名（可能带 [文件] 前缀/大小/时长），去空白包含即算。"""
        a = "".join((filename or "").split())
        b = "".join((bubble or "").split())
        return bool(a) and bool(b) and a in b

    def _row_carries_message(self, name: str, text: str) -> bool:
        """内嵌面板盖住聊天区时的替代核验：会话行在列表面板里永远看得见。

        发出去的行会带着这条消息的预览（或时间跳到刚刚）。预览在 watcher 那边量过会从
        邻行错拿，所以两头都要对得上才算：文本模糊匹配，退一步比时间。
        """
        cv = self._cv()
        if cv is None:
            return False
        now = time.strftime("%H:%M")
        prev_minute = time.strftime("%H:%M", time.localtime(time.time() - 60))
        wanted = (text or "").replace(" ", "")
        for row in cv.session_rows():
            if not self._name_read_matches(row.name or "", name):
                continue
            # 微信把长预览截成「前缀…」：去掉省略号后比前缀；OCR 也会掉字，两个方向都模糊兜一道
            preview = (row.preview or "").replace(" ", "").rstrip("…")
            if wanted and len(preview) >= 10 and wanted.startswith(preview):
                return True
            if wanted and wanted in preview:
                return True
            if self._value_matches(text, row.preview or ""):
                return True
            if row.time_text in (now, prev_minute):   # Return 跨分钟线时行还挂着上一分钟
                return True
            return False
        return False

    def _value_matches(self, expected: str, actual: str) -> bool:
        """CV 档的读回比对：本机识别对整段文字可能有字符级噪声，按序列相似度判等。

        长框会自动折行，折行符先去掉；长度门按长度缩放（长句容许掉一两个字）。
        树档永远用精确相等，不走这里。
        """
        import difflib

        actual = (actual or "").replace("\n", "")
        if not actual:
            return False
        if abs(len(actual) - len(expected)) > max(2, len(expected) // 10):
            return False
        return difflib.SequenceMatcher(None, expected, actual).ratio() >= 0.88

    def _wait_input_empty(self, *, timeout_s: float) -> bool:
        start = self._clock()
        first = True
        while True:
            # 头一读必须强拍：Return 前的帧里输入框还挂着刚打的字，拿旧帧会误判「没发出去」
            if not (self._observe(force=first)[1].value or "").strip():
                return True
            first = False
            if self._clock() - start >= timeout_s:
                return False
            self._sleep(0.1)

    def _last_message(self) -> tuple[str, str | None] | None:
        """列表末尾最后一条真消息的 (文字, 左右)。读不到返回 None。不截图（省一次截图）：左右多半是 None，核实用的是文字和顺序。"""
        result = self.perceiver.read_chat(limit=30, pixels=False)
        if not result.ok or result.data is None:
            return None
        real = [m for m in result.data.messages if not m.is_time_marker]
        return (real[-1].text or "", real[-1].role) if real else None

    def _clear_input_box(self, element: Any) -> None:
        """发送前把输入框无条件清空：框是我们这次操作的草稿纸。

        幻影草稿（OCR 噪字）、上次失败的残留、人没发完的半句都在这里一并了结，
        不再把 draft_conflict 漏给模型——清理是工具的内务，不是模型的事。
        调用前提：输入框已聚焦（CV 档刚点过输入框放焦）。守门与失败路径不走这里，
        那两处仍只清自己打的字（_clear_input），别人的草稿不动。"""
        if self._cv_mode:
            self.backend.post_key(self.pid, "a", ("cmd",))
            self._sleep(0.1)
            self.backend.post_key(self.pid, "delete")
        else:
            self.writes.set_value(element, "")
        self._sleep(0.15)

    def _clear_input(self, *, expected: str) -> None:
        """无条件清空（12-09 用户定调：只要有残留就直接清）。

        旧版要求读回能证明是我们打的（全文或前缀）才清——OCR 读错时（草稿重叠读、
        噪字）反而留脏。这一步只从失败路径调用：要么我们打了字（残留几乎必然是我们的），
        要么按了发送键没清空（框里就是没发出去的原文）。"""
        idx, state = self._observe()
        value = state.value or ""
        if True:
            if self._cv_mode:
                # CV 档没有可写的输入框元素：点进输入框，全选、删除
                self._ensure_front()
                self._cv_click(self._cv_input_point())
                self._sleep(0.15)
                self.backend.post_key(self.pid, "a", ("cmd",))
                self._sleep(0.1)
                self.backend.post_key(self.pid, "delete")
            else:
                self.writes.set_value(idx.get(SELECTORS["input"]), "")

    def _read_draft_via_clipboard(self) -> tuple[str, bool]:
        """CV 档读回不走 OCR：全选复制从剪贴板拿原文（12-10 zhp——OCR 把 cool 读成
        CoOI 这类字形混淆无法根治，字节级原文才配当核对依据；同事机假阴性撤字根因）。
        返回 (读到的内容, 是否可信)。可信=复制真的发生过（变更号前进）：焦点不在输入框
        时 cmd+C 落不了地，剪贴板里还是存档旧内容，绝不当草稿。剪贴板用完即还，
        凭据取复制之后的变更号（同 send_file 修法）。cmd+A 只选中不删，无副作用。"""
        saved = self.backend.pasteboard_save()
        self.backend.post_key(self.pid, "a", ("cmd",))
        self._sleep(0.05)
        self.backend.post_key(self.pid, "c", ("cmd",))
        self._sleep(0.15)
        after = self.backend.pasteboard_save()
        read = self.backend.clipboard_read()
        self.backend.pasteboard_restore((after[0], saved[1]))
        return read, after[0] > saved[0]

    def _type_like_human(self, element: Any, text: str, chat: str, alt: str | None = None) -> None:
        """按人的样子把 text 弄进输入框：逐段出现，偶尔退回几个字重打（human_typing）。

        首选真按键（定向投给微信进程）；读回对不上就改成分段写值，一次发送里自愈。
        急停在段与段之间生效：喊停时框里留下的是已打的前缀，由 send 的异常路径清掉。
        每段之间还盯着当前会话：用户中途切走就立刻停手（ChatChanged），
        落进别人输入框的字只清能整段对上的，混了别人草稿的一律不碰。
        """
        from desktop_operator.human_typing import Typist, plan

        if self._cv_mode:
            # 盲打（12-09 用户定调）：会话确认只放在打字前（开门/写目标两道门）和
            # 按发送键前（send 的读回门），打的过程不截图守门——守门是打字「看着卡住」
            # 的主要来源（每段一拍 0.2s+）。键盘定向投给微信进程（CGEventPostToPid），
            # 中途切到别的应用收不到；万一用户在微信内部点了别的会话，残留由失败路径
            # 的清理兜住。急停仍然每段都看：纯内存判断，零开销。
            rng = self._rng_factory()
            typed_at = self._clock()
            chunks = 0
            for kind, payload in plan(text, rng=rng):
                self.stop.check()
                chunks += 1
                if kind == "type":
                    self.backend.post_text(self.pid, str(payload))
                else:
                    self._post_delete_keys(int(payload))
                self._sleep(rng.uniform(0.02, 0.06))   # 段间小换气
            # 打字耗时单独落账（19.5s 死税事故的教训：clear→write 之间零事件查不了案）
            if self.tracer is not None:
                self.tracer.log("wechat.type", seconds=round(self._clock() - typed_at, 2),
                                chunks=chunks, chars=len(text))
            return

        typist = Typist(
            set_field=lambda value: self.writes.set_value(element, value),
            read_value=lambda: self.writes.read_value(element),
            type_chunk=lambda chunk: self.backend.post_text(self.pid, chunk),
            delete_chars=lambda n: self._post_delete_keys(n),
            sleep=self._sleep, check=self._typing_guard(chat, text, alt=alt), rng=self._rng_factory(),
        )
        typist.type_text(text)

    def _clear_ours(self, text: str) -> None:
        """只清我们自己打的字：整段对上、或打到一半的前缀（text 的开头）。

        服务于「打字途中会话被切走」场景：焦点落到的别的会话里可能是人正在打的草稿，
        读数对不上就绝不能动（宁留脏不误删）。我们自己那个会话的失败清空走
        _clear_input（无条件，12-09 定调）。"""
        idx, state = self._observe()
        value = (state.value or "").strip()
        if not value:
            return
        target = text.strip()
        if value != target and not target.startswith(value):
            return
        if self._cv_mode:
            self._ensure_front()
            ok, why = self._cv_click(self._cv_input_point())
            if not ok:
                return
            self._sleep(0.15)
            self.backend.post_key(self.pid, "a", ("cmd",))
            self._sleep(0.1)
            self.backend.post_key(self.pid, "delete")
        else:
            self.writes.set_value(idx.get(SELECTORS["input"]), "")

    def _typing_guard(self, chat: str, text: str, alt: str | None = None):
        """打字每段之间守门：先看急停，再看当前会话还是不是目标。

        被切走时按发送键是绝对禁止的——键盘投给进程，落到哪全看当时焦点。
        清理也只清自己：框里是全文或全文的前缀才清，混着别人草稿的原样保留。
        （CV 档盲打不守门，这段只有树写路活着时才用。）
        """

        def guard() -> None:
            self.stop.check()
            current = self._observe()[1].chat_name
            if self._target_matches(current, chat, alt):
                return
            # 打字触发全窗重绘，缓存帧/半绘帧的标题 OCR 会是空的：强拍新帧重读三轮，
            # 任何一帧对上都继续；三轮全不对才认「被切走」。
            for _ in range(3):
                self._sleep(0.4)
                current = self._observe(force=True)[1].chat_name
                if self._target_matches(current, chat, alt):
                    return
            self._clear_ours(text)
            if current:
                raise ChatChanged(
                    "发送途中会话被切走，已停手，没有按发送键。刚切到的会话输入框里若是我们打的字（整段或前缀）已顺手清掉；"
                    "混着别人草稿的不敢动。目标会话里可能留下没清干净的打字前缀，请人工看一眼。",
                    detail={"chat": mask(chat), "seen": mask(current), "reason": "chat_switched"},
                )
            # 读不出≠切走了：标题连续几帧强拍都空（重绘/遮挡），读不出就确认不了，同样不按发送键
            raise ChatChanged(
                "发送途中标题读不出来，会话确认不了，已停手，没有按发送键。"
                "目标会话输入框里可能留着打字前缀，请人工看一眼。",
                detail={"chat": mask(chat), "seen": None, "reason": "title_unreadable"},
            )

        return guard

    def _post_delete_keys(self, n: int) -> None:
        for _ in range(n):
            self.backend.post_key(self.pid, "delete")

    def read_tail(self, name: str, *, limit: int = 10, keep_open: bool = True, pixels: bool = True) -> dict[str, Any]:
        """读 name 末尾的几条消息。会先把这个会话打开（会清掉它的未读）。

        pixels 决定要不要截图来判左右。返回里的 framed 说这一回到底截没截到图：没截到时 role 全是 None。
        """
        self.policy.check_read(name)
        record = self.open_chat(name)
        if self._chat_blocked():
            raise ChatBlocked("微信内嵌面板（视频号/小程序）盖住聊天区，读到的消息会混入面板内容，请先关掉它")
        result = self.perceiver.read_chat(limit=limit, pixels=pixels)
        if not result.ok or result.data is None:
            raise OperatorError(result.error or "没读到消息", code="read_failed")
        messages = [
            {"role": m.role, "kind": getattr(m, "kind", "text"), "text": m.text or "", "clipped": bool(getattr(m, "clipped", False)),
             "role_source": "pixels" if m.role_source == "pixel" else m.role_source}
            for m in result.data.messages
        ]
        self.last_operation = self._clock()
        return {"chat": name, "messages": messages, "switched": record.switched, "how": record.how,
                "framed": "pixel:bubble_side" in result.fallbacks}

