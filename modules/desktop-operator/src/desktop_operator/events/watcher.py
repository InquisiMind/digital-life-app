"""入站监听：隔一小会儿只读一次无障碍树，把变化收成事件。

只用无障碍树，不截图（不碰截图租约，一次 20~80 毫秒，没有副作用）。两类变化：

- 某一行的未读数增加了，或者一个原来不在可见列表里的行浮上来了 → 这个会话来了新消息。
  事件带发送者和开头一段。连续的变化合并 debounce_s 秒再发，免得连着几条拆成好几个事件。
  未读减少是有人把它读了；只有时间变了不算；预览变了但未读没增加，多半是你自己在别的设备上回了话。都不算。
- 当前打开的会话（而且在事件白名单里）的气泡列表尾巴上多了几条 → 带全文的事件。
  新消息来了列表不滚动，只在尾巴上加，所以拿上一轮的尾巴去对新一轮的开头，对上了才报，对不上就重新立基线。

自己刚发出去的消息也会改预览、也会出现在气泡列表里，要拿发件箱对一下，不当成入站。
新消息会让会话浮到列表顶部，所以只盯可见的这几行就够，不用滚动列表。
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Any

from desktop_operator.config import EventPolicy
from desktop_operator.events.inbox import MESSAGE, PREVIEW, InboundEvent, Inbox

SENDER_RE = re.compile(r"^\s*(.+?)\s*[:：]\s*(.*)$", re.S)
URL_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://")
OWN_WINDOW_S = 120.0


def split_sender(preview: str) -> tuple[str, str]:
    """把群消息的预览"发送者昵称： 内容"拆成 (发送者, 内容)。

    私聊的预览没有发送者前缀，内容里带冒号就会被拆错，所以调用方要同时留着原文（事件里的 preview）。
    整条是个链接的不拆：那个冒号是协议头里的。
    """
    text = (preview or "").strip()
    match = SENDER_RE.match(text)
    if not match or URL_RE.match(text):
        return "", text
    sender = match.group(1).strip()
    if not sender or len(sender) > 40:
        return "", text
    return sender, match.group(2).strip()


@dataclass(frozen=True)
class Poll:
    """一次读到的东西。"""

    rows: list[dict[str, Any]]
    chat: str | None = None
    messages: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class _Pending:
    chat: str
    unread: int
    delta: int
    preview: str
    time_text: str
    last_ts: float


def fresh_tail(previous: list[str], current: list[str]) -> int:
    """当前列表的开头有几条接得上上一轮的结尾（开头被挤掉的忽略）。0 表示对不上。"""
    for k in range(min(len(previous), len(current)), 0, -1):
        if current[:k] == previous[len(previous) - k:]:
            return k
    return 0


class SessionWatcher:
    """轮询线程。tick() 是一步，run() 是循环；测试里只调 tick()。"""

    def __init__(self, source: Callable[[], Poll | None], inbox: Inbox, *, policy: EventPolicy,
                 allowed: Callable[[str], bool], on_emit: Callable[[InboundEvent], None] | None = None,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
                 guard: Any = None, after_tick: Callable[[], None] | None = None,
                 interval: Callable[[], float] | None = None) -> None:
        self._source = source
        self._interval = interval
        self._guard = guard if guard is not None else nullcontext()
        self._after_tick = after_tick
        self.inbox = inbox
        self.policy = policy
        self._allowed = allowed
        self._on_emit = on_emit
        self._clock = clock
        self._sleep = sleep
        self._rows: dict[str, tuple[int, str, str]] = {}
        self._pending: dict[str, _Pending] = {}
        self._last_chat: str | None = None
        self._last_messages: list[str] = []
        self._outbox: list[tuple[str, str, float]] = []
        self._primed = False
        self._step: list[InboundEvent] | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.stats = {"ticks": 0, "errors": 0, "ignored_chats": 0, "self_filtered": 0, "resets": 0, "emitted": 0}

    # ---- 发件箱 ----------------------------------------------------------------------------

    def note_sent(self, chat: str, text: str) -> None:
        """记下我们自己发的一条。之后两分钟里，这个会话里和它一样的变化都不算入站。"""
        self._outbox.append((chat, text, self._clock()))
        cutoff = self._clock() - OWN_WINDOW_S
        self._outbox = [item for item in self._outbox if item[2] >= cutoff]

    def _is_own(self, chat: str, text: str) -> bool:
        now = self._clock()
        snippet = (text or "").strip()
        return any(
            c == chat and now - ts < OWN_WINDOW_S and (snippet == t.strip() or (len(snippet) >= 12 and t.strip().startswith(snippet)))
            for c, t, ts in self._outbox
        )

    # ---- 一步 ------------------------------------------------------------------------------

    def tick(self) -> list[InboundEvent]:
        """读一次，返回这一步里发出的事件（气泡的和过了去抖窗口的预览的，按先后）。"""
        out: list[InboundEvent] = []
        self._step = out
        try:
            poll = self._source()
            self.stats["ticks"] += 1
            if poll is not None:
                self._track_rows(poll.rows)
                self._track_messages(poll.chat, poll.messages)
            else:
                self.stats["errors"] += 1
            self._flush()
        finally:
            self._step = None
        return out

    def _track_rows(self, rows: list[dict[str, Any]]) -> None:
        if not rows and self._rows:
            return  # 读空了一次（窗口切换到一半、被遮住）：不动基线，不然回来时会把已有的未读全报一遍
        now = self._clock()
        for row in rows:
            name = str(row.get("name") or "")
            unread, preview, time_text = int(row.get("unread") or 0), str(row.get("preview") or ""), str(row.get("time_text") or "")
            key = (unread, preview, time_text)
            previous = self._rows.get(name)
            self._rows[name] = key
            if previous is None:
                delta = unread if self._primed else 0  # 第一次读到的样子是基线
            else:
                if previous == key:
                    continue
                delta = unread - previous[0]
            if delta <= 0:
                continue
            if not self._allowed(name):
                self.stats["ignored_chats"] += 1
                continue
            if self._is_own(name, split_sender(preview)[1]):
                self.stats["self_filtered"] += 1
                continue
            pending = self._pending.get(name)
            if pending is None:
                self._pending[name] = _Pending(chat=name, unread=unread, delta=delta, preview=preview, time_text=time_text, last_ts=now)
            else:
                pending.unread, pending.preview, pending.time_text, pending.last_ts = unread, preview, time_text, now
                pending.delta += delta
        self._primed = True

    def _track_messages(self, chat: str | None, messages: list[dict[str, Any]]) -> None:
        current = [str(m.get("text") or "") for m in messages]
        if chat != self._last_chat:
            self._last_chat, self._last_messages = chat, current
            return
        if current == self._last_messages or not current:
            return  # 没变；或者这一次读空了，不动基线
        kept = fresh_tail(self._last_messages, current)
        self._last_messages = current
        if kept == 0:
            self.stats["resets"] += 1  # 列表整个变了（滚动、重载）：重新立基线，不猜
            return
        if chat is None or not self._allowed(chat):
            return
        for message in messages[kept:]:
            if message.get("kind") not in ("text", "media"):
                continue
            text = str(message.get("text") or "")
            if self._is_own(chat, text):
                self.stats["self_filtered"] += 1
                continue
            self._emit(MESSAGE, chat=chat, text=text, role=message.get("role"), time_text=str(message.get("time_text") or ""),
                       preview=text)

    def _flush(self) -> None:
        """去抖窗口里没有再变化的会话，把攒下的事件发出去。"""
        now = self._clock()
        for name in [n for n, p in self._pending.items() if now - p.last_ts >= self.policy.debounce_s]:
            pending = self._pending.pop(name)
            sender, snippet = split_sender(pending.preview)
            self._emit(PREVIEW, chat=pending.chat, unread=pending.unread, unread_delta=pending.delta,
                       sender=sender, text=snippet, time_text=pending.time_text, preview=pending.preview)

    def _emit(self, kind: str, **fields: Any) -> InboundEvent:
        event = self.inbox.append(kind=kind, **fields)
        self.stats["emitted"] += 1
        if self._step is not None:
            self._step.append(event)
        if self._on_emit is not None:
            self._on_emit(event)
        return event

    # ---- 循环 ------------------------------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self.run, name="wechat-watcher", daemon=True)
        self._thread.start()

    def run(self) -> None:
        while not self._stop.is_set():
            started = self._clock()
            try:
                with self._guard:  # 和会动应用的操作排成一队，不在切换到一半的时候读
                    self.tick()
                    if self._after_tick is not None:
                        self._after_tick()
            except Exception:  # noqa: BLE001 - 监听不能因为一次读失败就死
                self.stats["errors"] += 1
            elapsed = self._clock() - started
            pause = self._interval() if self._interval is not None else self.policy.poll_interval_s
            self._stop.wait(max(0.05, pause - elapsed))

    def stop(self, *, timeout_s: float = 3.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout_s)
            self._thread = None
