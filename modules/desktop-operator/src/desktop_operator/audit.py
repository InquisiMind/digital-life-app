"""审计：一条链路一行。入站 → 投递 → 提交 → 执行 → 结果，靠 trace_id / msg_id 串起来。

和 inbox.jsonl / sends.jsonl / trace.jsonl 不重复：那三份各自记自己那一段，这里记的是
「谁的消息、投给了谁、谁要发、发成没成」这一整条。查的时候按 msg_id 或 trace_id 一拉就是一串。
正文默认只记长度和哈希（和 trace.jsonl 同一条纪律），privacy.trace_text 打开才记原文。
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from desktop_operator.safety.policy import mask, text_hash
from desktop_operator.safety.state import JsonlLog

MAX_LIMIT = 500


class Audit:
    """audit.jsonl 的追加写和查询。进程内多线程安全。"""

    def __init__(self, path: Path, *, include_text: bool = False, clock: Callable[[], float] = time.time) -> None:
        self.path = Path(path)
        self._log = JsonlLog(self.path)
        self._include_text = include_text
        self._clock = clock
        self._lock = threading.Lock()
        self._seq = 0
        for record in self._log.read():
            try:
                self._seq = max(self._seq, int(record.get("seq") or 0))
            except (TypeError, ValueError):
                continue

    @property
    def latest_seq(self) -> int:
        with self._lock:
            return self._seq

    def record(self, action: str, *, trace_id: str = "", msg_id: str = "", event_seq: int | None = None,
               agent: str = "", session: str = "", chat: str = "", state: str = "", seconds: float = 0.0,
               text: str = "", detail: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._lock:
            self._seq += 1
            entry: dict[str, Any] = {
                "ts": round(self._clock(), 3), "seq": self._seq, "action": action,
                "trace_id": trace_id, "msg_id": msg_id, "agent": agent, "session": session,
                "chat": mask(chat), "chat_name": chat,  # 文件名 0600；查询时按调用方身份决定给不给原文
                "state": state, "seconds": round(float(seconds), 2),
            }
            if event_seq is not None:
                entry["event_seq"] = int(event_seq)
            if text:
                entry["chars"] = len(text)
                entry["text_hash"] = text_hash(text)
                if self._include_text:
                    entry["text"] = text
            if detail:
                entry["detail"] = detail
            self._log.append(entry)
            return entry

    def query(self, *, trace_id: str = "", msg_id: str = "", since: int = 0, limit: int = 100,
              expose_names: bool = False) -> list[dict[str, Any]]:
        """按 trace_id / msg_id / 序号过滤。返回的是副本：原文名不暴露时换成掩码。"""
        limit = max(1, min(int(limit or 100), MAX_LIMIT))
        found = []
        for record in self._log.read():
            try:
                if int(record.get("seq") or 0) <= int(since or 0):
                    continue
            except (TypeError, ValueError):
                continue
            if trace_id and str(record.get("trace_id") or "") != trace_id:
                continue
            if msg_id and str(record.get("msg_id") or "") != msg_id:
                continue
            found.append(record)
        found = found[-limit:]
        if expose_names:
            return found
        return [{**item, "chat_name": ""} for item in found]
