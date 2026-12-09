"""像人一样打字：逐段输入，偶尔退回几个字重打。

把一段文字排成动作序列（plan，纯函数、可用种子复现）：type 一小段（一到三个字）、
偶尔 delete 几个字再由后面的段补回来。执行器（Typist）有两种落笔方式，同一次发送里可以自愈切换：

- 真按键：把每个字段当成一次字符键，定向投给微信进程（keys.SystemKeys.post_text，
  不经剪贴板、不经输入法，别的应用收不到）。
- 写值：把输入框的值直接写成"到这里应该有的内容"（框里的字分段长出来）。

首选真按键；第一个字段投进去后读回输入框验证，微信不认这种按键（或者框里不是这个内容）
就换写值——对外的可见效果一样：字是分几段出现的，中间偶尔还缩回去几个字再补上。
每一步之间可以喊停（急停在段与段之间生效），喊停时框里留下的是已打的前缀，由调用方清掉。
"""

from __future__ import annotations

import random
from collections.abc import Callable

from desktop_operator.errors import OperatorError


def plan(text: str, *, rng: random.Random, backtrack_p: float = 0.12, max_back: int = 3) -> list[tuple[str, object]]:
    """把 text 排成动作序列：("type", 一小段) / ("delete", 几个字)。

    delete 的语义是"退回重打"：位置跟着回退，后面的段把删掉的字重新打进去，
    所以整套动作打完，框里的内容一定还是原文。纯函数。
    """
    steps: list[tuple[str, object]] = []
    i = 0
    while i < len(text):
        size = rng.randint(2, 4)   # 盲打后每段开销只剩按键本身，段大一点打得更顺
        chunk = text[i:i + size]
        steps.append(("type", chunk))
        i += len(chunk)
        if rng.random() < backtrack_p:
            n = rng.randint(1, min(max_back, len(chunk), i))
            steps.append(("delete", n))
            i -= n
    return steps


class Typist:
    """把动作序列打到输入框里，一步一步读回核实。"""

    def __init__(self, *, set_field: Callable[[str], None], read_value: Callable[[], str],
                 sleep: Callable[[float], None], rng: random.Random | None = None,
                 check: Callable[[], None] | None = None,
                 type_chunk: Callable[[str], None] | None = None,
                 delete_chars: Callable[[int], None] | None = None,
                 type_pause: tuple[float, float] = (0.04, 0.11),
                 delete_pause: tuple[float, float] = (0.03, 0.06)) -> None:
        self._set_field = set_field
        self._read = read_value
        self._sleep = sleep
        self._rng = rng or random.Random()
        self._check = check or (lambda: None)
        self._type_chunk = type_chunk          # None = 没有真按键这条路，直接写值
        self._delete_chars = delete_chars
        self._type_pause = type_pause
        self._delete_pause = delete_pause

    def type_text(self, text: str) -> str:
        """把 text 打进输入框，返回最终落进去的内容。对不上劲就抛 OperatorError。"""
        typed = ""
        keystrokes = self._type_chunk is not None
        for kind, payload in plan(text, rng=self._rng):
            self._check()
            if kind == "type":
                target = typed + str(payload)
                if keystrokes:
                    self._type_chunk(str(payload))
                    self._pause(*self._type_pause)
                    if self._read() != target:
                        keystrokes = False     # 微信没认这种按键：换写值，把它该有的内容补齐
                        self._set_field(target)
                else:
                    self._set_field(target)
                typed = target
            else:
                n = int(payload)
                kept = typed[: len(typed) - n]
                if keystrokes:
                    self._delete_chars(n)
                    self._pause(*self._delete_pause)
                    if self._read() != kept:
                        keystrokes = False
                        self._set_field(kept)
                else:
                    self._set_field(kept)
                typed = kept
            self._pause(*self._type_pause)
        if self._read() != typed:
            raise OperatorError("打完之后输入框里的内容对不上", code="typed_mismatch")
        return typed

    def _pause(self, low: float, high: float) -> None:
        self._sleep(self._rng.uniform(low, high))
