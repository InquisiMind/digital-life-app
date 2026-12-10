"""把收件箱里的事件推给引擎。后台线程；测试里只调 pump()。

事件先落盘（收件箱）再推：引擎不在就攒着，回来后按序号补推。推进到哪儿记在状态目录的 push.json 里，
服务重启后接着推，不重发。攒得太久的（超过 catchup_s）是陈账，跳过：叫醒实例去看几小时前的消息没有意义。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from desktop_operator.events.gateway import Gateway, Rejected, Unreachable, push_event
from desktop_operator.events.inbox import InboundEvent, Inbox

logger = logging.getLogger(__name__)

CATCHUP_S = 600.0
"""落下的事件只补推这么多秒内的。"""
TEXT_LIMIT = 500
"""推给引擎的一段文字最多这么长。消息全文很长时只带开头，实例要全文可以自己 read_chat。"""
IDLE_S = 0.5
"""没积压时隔多久看一眼收件箱。"""
MAX_BACKOFF_S = 30.0
BATCH = 100


def payload_of(event: InboundEvent, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """推给引擎的内容。字段和 events.yaml 的 payload_schema 一一对应。

    extra 是定向投递时附的占位符（agent_id / session_id / account）：收件方靠它知道这条投给谁。
    """
    payload = {
        "kind": event.kind, "chat": event.chat, "sender": event.sender,
        "text": (event.text or "")[:TEXT_LIMIT], "preview": (event.preview or "")[:TEXT_LIMIT],
        "seq": event.seq, "ts": round(float(event.ts), 3),
    }
    if extra:
        payload.update({key: value for key, value in extra.items() if value not in (None, "")})
    return payload


class EventPusher:
    """一轮一轮推（pump），或者起线程不停地推（start）。

    send 和 clock 是留给测试换的。rejected 非空表示引擎拒收过：线程自己退出，监控由常驻服务收掉。
    """

    def __init__(self, inbox: Inbox, gateway: Gateway, *, send: Callable[..., dict[str, Any]] = push_event,
                 on_rejected: Callable[[str], None] | None = None, clock: Callable[[], float] = time.time,
                 catchup_s: float = CATCHUP_S, state_path: Path | None = None) -> None:
        self.inbox, self.gateway = inbox, gateway
        self._send, self._on_rejected, self._clock = send, on_rejected, clock
        self._catchup_s = catchup_s
        self._state_path = state_path
        self.cursor: int | None = load_cursor(state_path)
        # 第一次推的起步点：构造那一刻的末尾。不能取「第一次 pump 那一刻」——
        # 监听线程可能比推送线程先跑一步、已经产出一条刚发生的事件，那样它会被当成
        # 旧账永久跳过（12-11 全量测试实测偶发：监控刚开，第一条消息没推出去）。
        self._anchor = inbox.latest_seq
        self.rejected = ""
        self.stats = {"pushed": 0, "dropped": 0, "failed": 0, "skipped": 0}
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def pump(self) -> bool:
        """推一轮，返回积压是不是清空了。"""
        if self.cursor is None:
            self._save(self._anchor)  # 第一次推：从构造时的末尾起步，不翻旧账
            return True
        now = self._clock()
        events = self.inbox.since(self.cursor, limit=BATCH)
        for event in events:
            if now - event.ts > self._catchup_s:
                self._save(event.seq)
                self.stats["skipped"] += 1
                continue
            try:
                answer = self._send(self.gateway, payload_of(event))
            except Unreachable:
                self.stats["failed"] += 1
                return False
            except Rejected as exc:
                self._reject(str(exc))
                return False
            except Exception as exc:  # noqa: BLE001 - 别的错也算拒收：停下来，留着力气给人看原因
                self._reject(f"{type(exc).__name__}: {exc}")
                return False
            if answer.get("ok") is False:
                self.stats["dropped"] += 1  # 没人收：这一条过去了
            else:
                self.stats["pushed"] += 1
            self._save(event.seq)
        return len(events) < BATCH

    def _reject(self, reason: str) -> None:
        self.rejected = self.rejected or reason
        self.stats["failed"] += 1
        if self._on_rejected is not None:
            try:
                self._on_rejected(self.rejected)
            except Exception:  # noqa: BLE001
                logger.exception("拒收之后收监控出错")

    def _save(self, seq: int) -> None:
        self.cursor = seq
        if self._state_path is None:
            return
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps({"pushed_seq": seq, "gateway": self.gateway.url}) + "\n", encoding="utf-8")
            tmp.replace(self._state_path)
        except OSError:
            logger.warning("记不下推送进度：%s", self._state_path, exc_info=True)

    # ---- 线程 --------------------------------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self.run, name="deskop-pusher", daemon=True)
        self._thread.start()

    def run(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            try:
                clear = self.pump()
            except Exception:  # noqa: BLE001 - 推送线程不能死
                logger.exception("推送事件出了意外")
                clear = False
            if self.rejected:
                break
            self._wake.wait(IDLE_S if clear else backoff)
            self._wake.clear()
            backoff = 1.0 if clear else min(backoff * 2, MAX_BACKOFF_S)

    def stop(self, *, timeout_s: float = 1.0) -> None:
        """请线程退出。在它自己的线程里调时只登记不停等。"""
        self._stop.set()
        self._wake.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=timeout_s)
        self._thread = None

    def __repr__(self) -> str:  # 给日志用的：不带令牌
        return f"EventPusher(cursor={self.cursor}, {self.stats})"


def load_cursor(path: Path | None) -> int | None:
    if path is None:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    seq = data.get("pushed_seq") if isinstance(data, dict) else None
    return int(seq) if isinstance(seq, (int, float)) and not isinstance(seq, bool) else None
