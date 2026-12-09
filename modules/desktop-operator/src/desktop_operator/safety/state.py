"""急停令牌、幂等记录、独占锁、轨迹。都是落在状态目录里的小文件，人和程序都看得懂。"""

from __future__ import annotations

import fcntl
import json
import os
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from desktop_operator.errors import Busy, Stopped
from desktop_operator.safety.policy import mask, text_hash


class StopToken:
    """急停：状态目录里有个叫 STOP 的文件，所有会动应用的操作都停，只读的照常。文件内容是原因。"""

    def __init__(self, path: Path) -> None:
        self.path = path

    def requested(self) -> bool:
        return self.path.is_file()

    def reason(self) -> str:
        try:
            return self.path.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def check(self) -> None:
        if self.requested():
            reason = self.reason()
            raise Stopped("急停中：状态目录里有 STOP 文件" + (f"（{reason}）" if reason else ""), detail={"reason": reason})

    def request(self, reason: str = "") -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(reason or "", encoding="utf-8")

    def clear(self) -> None:
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass


class JsonlLog:
    """追加写的 JSON 行文件。一个进程内多线程安全；文件坏了的行跳过。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def append(self, record: dict[str, Any]) -> None:
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")

    def read(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        out = []
        with self._lock:
            for raw in self.path.read_text(encoding="utf-8").splitlines():
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    record = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(record, dict):
                    out.append(record)
        return out


class SendLog:
    """发过的每一条都记一行。两个用处：同一个 client_msg_id 不发第二遍；服务重启后配额从这儿恢复。"""

    def __init__(self, path: Path, *, clock: Callable[[], float] = time.time) -> None:
        self._log = JsonlLog(path)
        self._clock = clock
        self._by_id: dict[str, dict[str, Any]] = {}
        for record in self._log.read():
            if record.get("client_msg_id"):
                self._by_id[str(record["client_msg_id"])] = record

    def lookup(self, client_msg_id: str | None) -> dict[str, Any] | None:
        return self._by_id.get(client_msg_id or "") or None

    def record(self, *, chat: str, state: str, client_msg_id: str = "", text: str = "", seconds: float = 0.0,
               reason: str = "", mode: str = "", now: float | None = None,
               steps: list[dict] | None = None, detail: dict | None = None) -> dict[str, Any]:
        entry = {
            "ts": self._clock() if now is None else now,
            "chat": mask(chat),
            "chat_name": chat,  # 原名只为了服务重启后按会话恢复配额；能发得出去的会话都在名单里
            "state": state,
            "client_msg_id": client_msg_id,
            "text_hash": text_hash(text),
            "chars": len(text),
            "seconds": round(seconds, 2),
            "reason": reason,
            "mode": mode,
        }
        if steps:
            entry["steps"] = steps   # 每步的墙钟时间戳和累计耗时：卡在哪一步账上直接看
        if detail:
            entry["detail"] = detail
        self._log.append(entry)
        if client_msg_id:
            self._by_id[client_msg_id] = entry
        return entry

    def sent(self, *, since: float = 0.0) -> list[dict[str, Any]]:
        return [r for r in self._log.read() if r.get("state") == "sent" and float(r.get("ts") or 0) >= since]

    def sent_hashes(self, *, since: float = 0.0) -> dict[str, float]:
        """近一阵子发出去（或结果不明）的正文哈希 → 最后一次的时间。不截图判不出左右时，至少认得出哪些是我们发的。"""
        out: dict[str, float] = {}
        for record in self._log.read():
            if record.get("state") not in ("sent", "unknown") or not record.get("text_hash"):
                continue
            ts = float(record.get("ts") or 0)
            if ts >= since and ts > out.get(str(record["text_hash"]), 0.0):
                out[str(record["text_hash"])] = ts
        return out

    def stamps(self) -> tuple[list[float], dict[str, float]]:
        """(所有发送的时间戳, 每个会话最后一次发送的时间)。给配额恢复用。"""
        records = self._log.read()
        last: dict[str, float] = {}
        stamps = []
        for record in records:
            ts = float(record.get("ts") or 0)
            if record.get("state") != "sent":
                continue
            stamps.append(ts)
            name = str(record.get("chat_name") or "")
            if ts > last.get(name, 0.0):
                last[name] = ts
        return stamps, last


class ExclusiveLock:
    """跨进程的独占锁：全机同一时间只能有一个进程在动这个应用。fcntl 的文件锁，进程退出时系统自动放掉。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fh = None

    @property
    def held(self) -> bool:
        return self._fh is not None

    def acquire(self, *, wait_s: float = 0.0, sleep: Callable[[float], None] = time.sleep,
                clock: Callable[[], float] = time.monotonic) -> float:
        if self.held:
            return 0.0
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+")  # noqa: SIM115 - 要一直开着才持着锁
        start = clock()
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if clock() - start >= wait_s:
                    fh.close()
                    holder = _holder_name(self.path)
                    raise Busy("另一个进程正占着这个应用" + (f"（{holder}）" if holder else "")
                               + "。常驻服务在跑时用客户端模式，或者先停掉它。", detail={"lock": str(self.path)})
                sleep(0.05)
        fh.seek(0)
        fh.truncate()
        fh.write(json.dumps({"pid": os.getpid(), "since": time.time()}) + "\n")
        fh.flush()
        self._fh = fh
        return clock() - start

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            fcntl.flock(self._fh, fcntl.LOCK_UN)
        except OSError:
            pass
        self._fh.close()
        self._fh = None

    @contextmanager
    def holding(self, *, wait_s: float = 0.0) -> Iterator[None]:
        self.acquire(wait_s=wait_s)
        try:
            yield
        finally:
            self.release()


def _holder_name(path: Path) -> str:
    """谁持着锁。写锁文件时还没拿到锁的那一下可能被别人盖掉，所以读不出来就算了。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8").strip() or "{}")
    except (OSError, ValueError):
        return ""
    pid = data.get("pid")
    if not pid:
        return ""
    try:
        import subprocess

        return subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True, timeout=5, check=False).stdout.strip()[:80]
    except (OSError, subprocess.SubprocessError):
        return f"pid {pid}"


class Tracer:
    """轨迹：每一步一行，只有掩码和计数。要不要记原文由配置决定，默认不记。"""

    def __init__(self, path: Path, *, include_text: bool = False, clock: Callable[[], float] = time.time) -> None:
        self._log = JsonlLog(path)
        self._include_text = include_text
        self._clock = clock

    def log(self, action: str, *, ok: bool = True, seconds: float = 0.0, **fields: Any) -> dict[str, Any]:
        record = {"ts": round(self._clock(), 3), "action": action, "ok": ok, "seconds": round(seconds, 3)}
        for key, value in fields.items():
            record[key] = value if self._include_text or key in ("code", "state", "mode", "how", "chars", "count", "pid", "name", "waited") else mask(str(value)) if isinstance(value, str) else value
        self._log.append(record)
        return record
