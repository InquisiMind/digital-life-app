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
    # 字母/数字按 kVK 常量补全（2026-12-10 实弹：driver 内务 cmd+w 收搜索小窗撞上表里没 W，
    # unsupported 断在关窗那步）。数字键码跟着 kVK 表的原始顺序走，看着乱是表本身那样，别重排。
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9,
    "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17,
    "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23, "9": 25, "7": 26, "8": 28, "0": 29,
    "o": 31, "u": 32, "i": 34, "p": 35, "l": 37, "j": 38, "k": 39, "n": 45, "m": 46,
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

    def pasteboard_save(self) -> tuple[int, list[tuple[str, bytes]]]:
        """拍下剪贴板现状（变更号 + 能读出字节的所有条目），供发完文件后还原。

        发文件的粘贴要占用户的剪贴板：用完必须还。承诺型条目（读不出字节的）跳过，
        还原时少它一个类型，正文内容不丢。"""
        from AppKit import NSPasteboard

        board = NSPasteboard.generalPasteboard()
        items: list[tuple[str, bytes]] = []
        for uti in board.types() or ():
            try:
                data = board.dataForType_(uti)
            except Exception:
                continue
            if data is not None:
                items.append((str(uti), bytes(data)))
        return board.changeCount(), items

    def pasteboard_write_file(self, path: str) -> int:
        """把一个本地文件写成剪贴板里的文件引用（Finder ⌘C 的同款语义）。

        微信聊天框 ⌘V 它，得到的是文件卡片。返回写完后的变更号——还剪贴板的凭据
        要用「我们自己写完之后」的变更号（12-10 实弹：拿写之前拍的号去还，
        变更号必然对不上，用户的剪贴板就被文件引用一直占着）。"""
        from AppKit import NSPasteboard
        from Foundation import NSURL

        url = NSURL.fileURLWithPath_(path)
        board = NSPasteboard.generalPasteboard()
        board.clearContents()
        if not board.writeObjects_([url]):
            raise RuntimeError("剪贴板不收这个文件引用")
        return board.changeCount()

    def pasteboard_restore(self, token: tuple[int, list[tuple[str, bytes]]]) -> bool:
        """还剪贴板。期间用户动过剪贴板（变更号变了）就不动它——那是用户新放的东西。返回是否还原了。"""
        from AppKit import NSPasteboard

        count, items = token
        board = NSPasteboard.generalPasteboard()
        if board.changeCount() != count or not items:
            return False
        board.clearContents()
        for uti, data in items:
            board.setData_forType_(data, uti)
        return True


def send(key_sink: Callable[..., None], pid: int, key: str, mods: Iterable[str] = ()) -> None:
    """把按键发出去，并把系统的失败转成带原因的错误。"""
    try:
        key_sink(pid, key, mods)
    except OperatorError:
        raise
    except Exception as exc:  # noqa: BLE001 - 框架层的异常种类多，统一收口
        raise OperatorError(f"按键投递失败：{exc}", code="key_error") from exc
