"""事件先落盘再投递。进程崩了，事件还在文件里，按序号接着取。"""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from desktop_operator.safety.state import JsonlLog

PREVIEW = "preview"
"""会话行的预览变了：这个会话来了新消息。带的是发送者和开头一段，不是全文。"""

MESSAGE = "message"
"""当前打开的会话里出现了新气泡。带全文。"""


@dataclass(frozen=True)
class InboundEvent:
    seq: int
    ts: float
    kind: str
    chat: str
    unread: int = 0
    unread_delta: int = 0
    sender: str = ""
    text: str = ""
    role: str | None = None
    time_text: str = ""
    preview: str = ""
    """原文。群消息的预览是"发送者： 内容"，私聊的没有前缀，sender/text 是按冒号猜着拆的，以这个为准。"""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class Inbox:
    """事件的序号、内存里的最近一批、磁盘上的全部。"""

    def __init__(self, path: Path, *, max_pending: int = 500, clock: Callable[[], float] = time.time) -> None:
        self.path = path
        self._log = JsonlLog(path)
        self._clock = clock
        self._lock = threading.Lock()
        self._seq = 0
        self._events: deque[InboundEvent] = deque(maxlen=max_pending)
        for record in self._log.read():
            try:
                self._events.append(_from_record(record))
                self._seq = max(self._seq, int(record.get("seq") or 0))
            except (KeyError, TypeError, ValueError):
                continue

    @property
    def latest_seq(self) -> int:
        return self._seq

    def append(self, *, kind: str, chat: str, unread: int = 0, unread_delta: int = 0, sender: str = "", text: str = "",
               role: str | None = None, time_text: str = "", preview: str = "", ts: float | None = None) -> InboundEvent:
        with self._lock:
            self._seq += 1
            event = InboundEvent(seq=self._seq, ts=self._clock() if ts is None else ts, kind=kind, chat=chat, unread=unread,
                                 unread_delta=unread_delta, sender=sender, text=text, role=role, time_text=time_text,
                                 preview=preview)
            self._log.append(event.to_dict())
            self._events.append(event)
            return event

    def since(self, seq: int, *, limit: int = 50) -> list[InboundEvent]:
        """序号大于 seq 的事件，按序号升序。"""
        with self._lock:
            return [e for e in self._events if e.seq > seq][:limit]


def _from_record(record: dict[str, Any]) -> InboundEvent:
    return InboundEvent(
        seq=int(record["seq"]), ts=float(record["ts"]), kind=str(record["kind"]), chat=str(record["chat"]),
        unread=int(record.get("unread") or 0), unread_delta=int(record.get("unread_delta") or 0),
        sender=str(record.get("sender") or ""), text=str(record.get("text") or ""), role=record.get("role"),
        time_text=str(record.get("time_text") or ""), preview=str(record.get("preview") or ""),
    )
