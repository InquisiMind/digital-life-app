"""本地轨迹记录：每个感知调用的来源、耗时、是否升级。只写本机。"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Protocol


class TraceSink(Protocol):
    def record(self, event: dict) -> None: ...


class MemoryTrace:
    """放在内存里的轨迹，测试和自检用。"""

    def __init__(self, limit: int = 2000) -> None:
        self.events: list[dict] = []
        self._limit = limit

    def record(self, event: dict) -> None:
        self.events.append(event)
        if len(self.events) > self._limit:
            del self.events[: len(self.events) - self._limit]


class JsonlTrace:
    """逐行追加到文件的轨迹。"""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)

    def record(self, event: dict) -> None:
        with self._path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")


def trace_event(op: str, **fields) -> dict:
    event = {"ts": time.time(), "op": op}
    event.update(fields)
    return event
