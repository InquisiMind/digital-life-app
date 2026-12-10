"""测试替身：一台假的微信，带着前后台、输入框、会话列表和搜索。

几何取自真机（窗口 825 点高、会话行 65 点高），无障碍树的标识和角色照微信 4.2.0 的样子搭，
所以流程代码在测试里走的是和真机同一套选择器。不依赖任何 macOS 框架。
"""

from __future__ import annotations

import time
from collections.abc import Iterable
from typing import Any

from wechat_perception.ax_provider import AXIndex, AXProvider, ElementInfo
from wechat_perception.errors import FrameError
from wechat_perception.fusion import Perceiver
from wechat_perception.ocr_provider import OcrLine
from wechat_perception.trace import MemoryTrace
from wechat_perception.types import Box, WindowTarget

WX_PID = 769
OTHER_PID = 16744
FTS = "文件传输助手"
OTHER_CHAT = "张三"
HIDDEN_CHAT = "李四"


class FakeElement:
    def __init__(self, *, identifier: str | None = None, title: str | None = None, value: str | None = None,
                 role: str | None = None, frame: Box | None = None, enabled: bool | None = None,
                 children: list["FakeElement"] | None = None, focused: bool = False) -> None:
        self.identifier = identifier
        self.title = title
        self.value = value
        self.role = role
        self.frame = frame
        self.enabled = enabled
        self.focused = focused
        self.children = list(children or [])


def _row_frame(index: int) -> Box:
    top = 201 + 65 * index
    return (60.0, top, 397.0, top + 65)


class World:
    """假的微信。front 是前台应用的 pid；chats 是每个会话的消息 [(左右, 文字)]。"""

    def __init__(self, *, current: str = OTHER_CHAT, front: int = OTHER_PID, visible: list[str] | None = None,
                 chats: dict[str, list[tuple[str, str]]] | None = None, input_value: str = "", search_results: bool = True,
                 keystrokes_work: bool = True,
                 user_busy: bool = False, return_sends: bool = True, collapsed: bool = False,
                 wake_fixes: bool = False) -> None:
        self.current = current
        self.front = front
        self.input = input_value
        self.keystrokes_work = keystrokes_work   # False = 这个"微信"不认投给它的字符键（测写值回落）
        self.search = ""
        self.focused: str | None = "input"
        self.visible = visible if visible is not None else [FTS, OTHER_CHAT]
        self.collapsed = collapsed   # True = 界面树没暴露，窗口只剩外壳按钮（2026-12-07 真实事故的样子）
        self.wake_fixes = wake_fixes  # True = 辅助客户端唤醒有效，设完标志树就回来了
        self.chats = chats if chats is not None else {FTS: [("right", "早"), ("left", "晚")], OTHER_CHAT: [("left", "在吗")]}
        self.search_results = search_results
        self.user_busy = user_busy
        self.unread: dict[str, int] = {}
        """每个会话行的未读数（写进行标题的"[N条]"）。"""
        self.previews: dict[str, str] = {}
        self.times: dict[str, str] = {}
        self.fail_activate = False
        self.return_sends = return_sends
        self.foreground_allowed = True
        self.clicks: list[tuple[float, float, tuple[str, ...] | None]] = []
        self.keys: list[tuple[str, tuple[str, ...]]] = []
        self.clipboard_file: str | None = None   # 剪贴板里现在放着哪个文件的引用
        self.clipboard_saves = 0                 # 发文件流程拍剪贴板现状的次数
        self.clipboard_restores = 0              # 发文件流程还剪贴板的次数
        self.clipboard_writes = 0                # 发文件流程写文件引用的次数
        self.clipboard_restore_token: tuple[int, list[tuple[str, bytes]]] | None = None
        self.texts: list[str] = []
        """投给「微信」的字符键（post_text）。"""
        self.activations = 0
        self.give_backs: list[int] = []

    # ---- 界面 ----------------------------------------------------------------------------

    def tree(self) -> FakeElement:
        if self.collapsed:  # 只剩窗口外壳和三个标题栏按钮，内容子树整个没有
            return FakeElement(
                role="AXWindow", title="微信",
                children=[FakeElement(role="AXButton"), FakeElement(role="AXButton"), FakeElement(role="AXButton")],
            )
        rows = [
            FakeElement(identifier=f"session_item_{name}", title=_row_title(self, name), role="AXStaticText", frame=_row_frame(i))
            for i, name in enumerate(self.visible)
        ]
        messages = self.chats.get(self.current, [])
        bubbles = [
            FakeElement(identifier="chat_bubble_item_view", title=text, role="AXStaticText",
                        frame=(400.0, 600.0 + 57 * i, 990.0, 657.0 + 57 * i))
            for i, (_, text) in enumerate(messages)
        ]
        search = FakeElement(title="搜索", role="AXTextArea", frame=(70.0, 170.0, 390.0, 197.0), value=self.search,
                             focused=self.focused == "search")
        popup = []
        if self.search and self.search_results and self.search in self.chats:
            popup = [FakeElement(title=self.search, role="AXStaticText", frame=(72.0, 235.0, 392.0, 299.0), value=None)]
        return FakeElement(
            role="AXWindow",
            children=[
                search,
                FakeElement(identifier="session_list", role="AXList", frame=(60.0, 201.0, 397.0, 985.0), children=rows),
                FakeElement(identifier="current_chat_name_label", role="AXStaticText", value=self.current, frame=(420.0, 170.0, 900.0, 197.0)),
                FakeElement(identifier="chat_message_list", role="AXList", frame=(400.0, 200.0, 1000.0, 800.0), children=[*bubbles, *popup]),
                FakeElement(identifier="chat_input_field", role="AXTextArea", value=self.input, frame=(400.0, 820.0, 1000.0, 900.0),
                            focused=self.focused == "input"),
                FakeElement(title="发送", role="AXButton", enabled=bool(self.input.strip()), frame=(940.0, 900.0, 995.0, 930.0)),
            ],
        )

    def element_at(self, point: tuple[float, float]) -> FakeElement | None:
        best: FakeElement | None = None
        stack = [self.tree()]
        while stack:
            el = stack.pop()
            box = el.frame
            if box and box[0] <= point[0] < box[2] and box[1] <= point[1] < box[3]:
                if best is None or _area(box) < _area(best.frame or box):
                    best = el
            stack.extend(el.children)
        return best

    def send_now(self) -> None:
        self.chats.setdefault(self.current, []).append(("right", self.input))
        self.input = ""


def _row_title(world: World, name: str) -> str:
    """会话行的标题，照微信 4.2.0 的样子：[N条]\n名称\n预览\n时间。"""
    lines = []
    unread = world.unread.get(name, 0)
    if unread:
        lines.append(f"[{unread}条]")
    lines.append(name)
    if world.previews.get(name):
        lines.append(world.previews[name])
    if world.times.get(name):
        lines.append(world.times[name])
    return "\n".join(lines)


def _area(box: Box) -> float:
    return max(0.0, box[2] - box[0]) * max(0.0, box[3] - box[1])


class FakeAX(AXProvider):
    """把 World 的界面当成无障碍树。每次建索引都按当时的状态重建。"""

    def __init__(self, world: World) -> None:
        self.world = world
        self.root: FakeElement | None = None
        self.reads = 0
        self.wakes = 0

    def wake(self) -> None:
        self.wakes += 1
        if self.world.wake_fixes:
            self.world.collapsed = False

    def index(self, root: Any = None) -> AXIndex:
        self.root = self.world.tree()
        entries: list[ElementInfo] = []
        queue = [self.root]
        while queue:
            el = queue.pop(0)
            self.reads += 1
            entries.append(ElementInfo(el, el.identifier, el.title, el.role))
            queue.extend(el.children)
        return AXIndex(entries)

    def _ensure(self) -> FakeElement:
        if self.root is None:
            self.root = self.world.tree()
        return self.root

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
        stack = [self._ensure()]
        while stack:
            el = stack.pop()
            if el.focused:
                return el
            stack.extend(el.children)
        return None

    @staticmethod
    def same(a: Any, b: Any) -> bool | None:
        return None if a is None or b is None else a is b


class FakeBackend:
    """真的后台、前台、点击、按键的替身，按 World 的界面行事。"""

    pid = WX_PID

    def __init__(self, world: World) -> None:
        self.world = world

    def front_pid(self) -> int | None:
        return self.world.front

    def activate(self, pid: int) -> float | None:
        self.world.activations += 1
        if self.world.fail_activate:
            return None
        self.world.front = pid
        return 0.03

    def give_back(self, pid: int) -> bool:
        self.world.give_backs.append(pid)
        self.world.front = pid
        return True

    def wait_idle(self, *, timeout_s: float) -> float | None:
        return None if self.world.user_busy else 0.0

    def click(self, point: tuple[float, float], *, expect_pid: int, expect_roles: Iterable[str] | None = None) -> tuple[bool, str]:
        self.world.clicks.append((point[0], point[1], tuple(expect_roles) if expect_roles else None))
        if self.world.front != expect_pid:
            return False, "目标应用不在前台"
        el = self.world.element_at(point)
        if el is None:
            return False, "这个位置上没有可点的元素"
        if expect_roles is not None and (el.role or "") not in tuple(expect_roles):
            return False, f"这个位置上的控件类型不对（{el.role}）"
        if (el.identifier or "").startswith("session_item_"):
            self.world.current = el.identifier[len("session_item_"):]
        elif el.title == "搜索":
            self.world.focused = "search"
        elif el.frame and el.frame[1] == 235.0:
            self.world.current = el.title or ""
            self.world.search = ""
        return True, ""

    def post_click(self, point: tuple[float, float]) -> None:
        """无守卫投递：CV 档用。效果同 click，只是没有 AX 命中检查。"""
        self.world.clicks.append((point[0], point[1], None))
        el = self.world.element_at(point)
        if el is None:
            return
        if (el.identifier or "").startswith("session_item_"):
            self.world.current = el.identifier[len("session_item_"):]
        elif el.title == "搜索":
            self.world.focused = "search"
        elif el.frame and el.frame[1] == 235.0:
            self.world.current = el.title or ""
            self.world.search = ""

    def pasteboard_save(self) -> tuple[int, list[tuple[str, bytes]]]:
        self.world.clipboard_saves += 1
        return (0, [])

    def pasteboard_write_file(self, path: str) -> int:
        self.world.clipboard_file = path
        self.world.clipboard_writes += 1
        return 100 + self.world.clipboard_writes  # 写完后的变更号

    def pasteboard_restore(self, token: tuple[int, list[tuple[str, bytes]]]) -> bool:
        self.world.clipboard_restores += 1
        self.world.clipboard_restore_token = token
        self.world.clipboard_file = None
        return True

    def post_key(self, pid: int, key: str, mods: Iterable[str] = ()) -> None:
        self.world.keys.append((key, tuple(mods)))
        if key == "v" and tuple(mods) == ("cmd",) and self.world.clipboard_file:
            # 模拟微信收到 ⌘V：剪贴板里有文件引用就把它变成输入框里的文件卡片
            from pathlib import Path as _P
            self.world.input = f"[文件] {_P(self.world.clipboard_file).name}"
        if key == "return" and self.world.focused == "input" and self.world.input and self.world.return_sends:
            self.world.send_now()
        elif key == "delete" and self.world.focused == "input" and self.world.input:
            self.world.input = self.world.input[:-1]

    def post_text(self, pid: int, text: str) -> None:
        """模拟"微信收到定向投来的字符键"：认就落进输入框，不认就当没收到。"""
        self.world.texts.append(text)
        if self.world.keystrokes_work and self.world.focused == "input":
            self.world.input += text


class FakeWrites:
    def __init__(self, world: World) -> None:
        self.world = world

    def set_value(self, element: Any, text: str) -> None:
        if (element.identifier or "") == "chat_input_field":
            self.world.input = text
        elif element.title == "搜索":
            self.world.search = text

    def set_focused(self, element: Any, focused: bool = True) -> None:
        if focused:
            self.world.focused = "input" if (element.identifier or "") == "chat_input_field" else "search"

    def read_value(self, element: Any) -> str:
        if (element.identifier or "") == "chat_input_field":
            return self.world.input
        return ""

    def find_titled(self, title: str) -> list[tuple[str, Any]]:
        return [("", el) for el in self.world.tree().children[3].children if el.title == title and el.frame and el.frame[1] == 235.0]


class _Frames:
    """一个截不到图的帧源（没有录屏权限的样子），配的是 helper：常驻服务就该这样配。"""

    def __init__(self) -> None:
        self.captures = 0
        self.last = None

    def describe(self) -> dict[str, Any]:
        return {"capture": "helper", "mode": "helper", "helper": "/Users/someone/Library/Caches/wechat-perception/capture-0123456789ab",
                "helper_built": True}

    def capture(self, target: WindowTarget, *, max_age_ms: int | None = None, force: bool = False):
        self.captures += 1
        raise FrameError("测试里没有截图")


def make_perceiver(world: World) -> Perceiver:
    """一个真的感知服务，底下是假的树和永远截不到图的帧源。"""
    target = WindowTarget(pid=WX_PID, bundle_id="com.tencent.xinWeChat", app_name="微信", window_id=1, title="",
                          bounds=(0.0, 160.0, 1000.0, 985.0), scale=2.0, on_screen=True)
    return Perceiver(target=target, frames=_Frames(), ax=FakeAX(world), ocr=_OCR(), trace=MemoryTrace(),
                     refresher=lambda t: t, screen_locked=lambda: False)


class _OCR:
    def recognize(self, frame: Any, box: Box) -> list[OcrLine]:
        return []

    def read_text(self, frame: Any, box: Box) -> str:
        return ""


class Clock:
    """墙上时钟和单调时钟一起走：流程按单调时钟计时，配额和记录按墙上时钟。"""

    def __init__(self) -> None:
        self.wall = 1_700_000_000.0
        self.mono = 50.0

    def __call__(self) -> float:
        return self.wall

    def advance(self, seconds: float) -> None:
        self.wall += seconds
        self.mono += seconds


def fake_operator(config, world: World | None = None, *, running: bool = True,
                  facts: dict | None = None, read_idle=None, real_time: bool = False,
                  **extra) -> tuple[Any, World, Clock, list]:
    """一个真的 Operator，底下是假的微信、假的机器事实。第四个返回值记着流程对象被装配了几次。"""
    from desktop_operator.config import ForegroundPolicy, SendPolicy
    from desktop_operator.errors import HostUnavailable
    from desktop_operator.service.operator import Operator
    from desktop_operator.apps.wechat.driver import WeChatDriver

    world = world if world is not None else World(current=FTS)
    clock = Clock()
    builds: list = []

    def factory(policy, quota, stop, send_log, tracer):
        builds.append(1)
        if not running:
            raise HostUnavailable("微信没有在运行")
        return WeChatDriver(make_perceiver(world), FakeBackend(world), FakeWrites(world), policy=policy, quota=quota, stop=stop,
                            send_log=send_log, foreground=ForegroundPolicy(), send_policy=SendPolicy(), tracer=tracer,
                            sleep=clock.advance, clock=lambda: clock.mono)

    operator = Operator(config, driver_factory=factory,
                        facts=facts if facts is not None else (lambda: {"wechat_pid": WX_PID, "wechat_version": "4.2.0", "front_app": "ZCode"}),
                        read_idle=read_idle or (lambda: (99.0, 99.0)),
                        clock=time.time if real_time else clock, **extra)
    return operator, world, clock, builds
