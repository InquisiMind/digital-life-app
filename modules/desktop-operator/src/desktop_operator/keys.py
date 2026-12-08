"""定向按键：直接投给某个进程，不经过前台，别的应用收不到。

实测（微信 4.2.0）：字符键和回车会进入该进程里聚焦的控件；应用级快捷键（⌘F）在后台不触发；定向的鼠标点击不被接收。
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable

from desktop_operator.errors import OperatorError, Unsupported

KEYCODES: dict[str, int] = {
    "return": 36, "enter": 76, "tab": 48, "space": 49, "escape": 53, "delete": 51, "forward_delete": 117,
    "up": 126, "down": 125, "left": 123, "right": 124, "home": 115, "end": 119, "page_up": 116, "page_down": 121,
    "a": 0, "s": 1, "d": 2, "f": 3, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9,
}
COMMAND = 1 << 20
SHIFT = 1 << 17
OPTION = 1 << 19
CONTROL = 1 << 18
MODIFIERS = {"cmd": COMMAND, "shift": SHIFT, "option": OPTION, "alt": OPTION, "ctrl": CONTROL, "control": CONTROL}


def keycode(name: str) -> int:
    key = KEYCODES.get(name.lower())
    if key is None:
        raise Unsupported(f"不认识的按键：{name}")
    return key


def key_flags(mods: Iterable[str]) -> int:
    flags = 0
    for mod in mods:
        if mod.lower() not in MODIFIERS:
            raise Unsupported(f"不认识的修饰键：{mod}")
        flags |= MODIFIERS[mod.lower()]
    return flags


def parse_key(spec: str) -> tuple[int, int]:
    """"cmd+return" 这样的写法 → (键码, 修饰键位)。"""

    parts = [part for part in spec.lower().split("+") if part]
    if not parts:
        raise Unsupported("按键不能为空")
    return keycode(parts[-1]), key_flags(parts[:-1])


class SystemKeys:
    """往目标进程投按键。"""

    def __init__(self, *, sleep: Callable[[float], None] = time.sleep) -> None:
        self._sleep = sleep

    def post(self, pid: int, key: str, mods: Iterable[str] = (), *, hold_s: float = 0.05) -> None:
        import Quartz

        code, flags = keycode(key), key_flags(mods)
        down = Quartz.CGEventCreateKeyboardEvent(None, code, True)
        up = Quartz.CGEventCreateKeyboardEvent(None, code, False)
        if flags:
            Quartz.CGEventSetFlags(down, flags)
            Quartz.CGEventSetFlags(up, flags)
        Quartz.CGEventPostToPid(pid, down)
        self._sleep(hold_s)
        Quartz.CGEventPostToPid(pid, up)

    def post_text(self, pid: int, text: str, *, hold_s: float = 0.05) -> None:
        """把一段文字当成一次字符键投给目标进程：不经剪贴板、不经输入法，别的应用收不到。

        应用认不认这种事件各不相同（微信 4.2.0 待真机核实），调用方要读回核实，
        没落上去就走别的路（human_typing.Typist 自带这条退路）。
        """
        import Quartz

        for key_down in (True, False):
            event = Quartz.CGEventCreateKeyboardEvent(None, 0, key_down)
            Quartz.CGEventKeyboardSetUnicodeString(event, len(text), text)
            Quartz.CGEventPostToPid(pid, event)
            if key_down:
                self._sleep(hold_s)

    def clipboard_write(self, text: str) -> None:
        """把纯文本写进系统剪贴板。粘贴大法：整串一次到位，不依赖逐键事件被不被应用认。"""
        from AppKit import NSPasteboard

        board = NSPasteboard.generalPasteboard()
        board.clearContents()
        board.setString_forType_(text, "public.utf8-plain-text")

    def clipboard_read(self) -> str:
        """读系统剪贴板里的纯文本；空剪贴板或不是文本时返回空串。"""
        from AppKit import NSPasteboard

        return NSPasteboard.generalPasteboard().stringForType_("public.utf8-plain-text") or ""


def send(key_sink: Callable[..., None], pid: int, key: str, mods: Iterable[str] = ()) -> None:
    """把按键发出去，并把系统的失败转成带原因的错误。"""
    try:
        key_sink(pid, key, mods)
    except OperatorError:
        raise
    except Exception as exc:  # noqa: BLE001 - 框架层的异常种类多，统一收口
        raise OperatorError(f"按键投递失败：{exc}", code="key_error") from exc
