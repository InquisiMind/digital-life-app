"""打断门（2026-12-06 语音栈重构 B3）——对方想说话时：这句转写要不要停小满。

与插话失败门（speak）是两道门，共用同一份事实（发言权），各自独立判定：
  打断       小满正拿着发言权，对方拿到了发言权 → 停
  插话失败   对方拿着发言权，小满要开口 → 不播

把两者写成一道门，就会长出"扣住等对方说完再播"——那是补播，迟到的播报
和对方新补充的事件对不上（zhp：插话失败不是打断）。

本门只出判决：停播、清队列、作废回复都是会话适配器按判决执行的动作。
不自动续播——发言权模型的打断只由"得出字"的转写触发，没有假打断。

打断只在对方**拿到**发言权的那一刻发生，一个话轮最多一次：同一句话的
后续转写（发言权已经在对方手里）不再重复触发。
"""
from __future__ import annotations

from dataclasses import dataclass

from infrastructure.perception.voice import keywords


@dataclass(frozen=True)
class Verdict:
    interrupt: bool
    reason: str     # floor / stop-command / no-floor


def decide(text: str, *, floor_taken: bool, from_agent: bool) -> Verdict:
    """floor_taken = 这次转写让对方拿到了发言权；from_agent = 是从小满
    手里拿的（小满正在说）。小满没在说时对方开口是正常说话，不是打断。"""
    if not floor_taken:
        return Verdict(False, "no-floor")
    if keywords.is_stop_command(text):
        return Verdict(True, "stop-command")
    if not from_agent:
        return Verdict(False, "no-floor")
    return Verdict(True, "floor")
