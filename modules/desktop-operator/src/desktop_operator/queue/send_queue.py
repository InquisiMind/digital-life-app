"""发送队列：入队立刻回执，单 worker 按提交顺序一条条发，发完通知提交者。

三条纪律：
- 一条消息只发一次：同一个 client_msg_id 在队列里只留一条；服务重启时队列里没发完的标成
  unknown（不是 failed、更不是 sent），绝不自动重发——先 read_chat 看一眼，这是驱动层三态的延续。
- 消息正文只留在内存里：队列日志落盘的是长度和哈希。重启后没法补发，也不需要正文。
- 谁提交的、发到哪个会话、发成没成，都进审计（audit.jsonl），一条链路一个 trace_id。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from desktop_operator.errors import OperatorError
from desktop_operator.safety.policy import text_hash
from desktop_operator.safety.state import JsonlLog

logger = logging.getLogger(__name__)

QUEUED, RUNNING, SENT, FAILED, UNKNOWN, CANCELED, REJECTED = "queued", "running", "sent", "failed", "unknown", "canceled", "rejected"
TERMINAL = (SENT, FAILED, UNKNOWN, CANCELED, REJECTED)
QUEUED_STATES = (QUEUED, RUNNING)

SYNC_WAIT_S = 110.0
"""同步模式最多等这么久。IPC 的 150 秒总超时够，留出回话的余量。"""
MAX_PENDING = 100
"""队列里最多攒这么多条没发完的；再多就拒收（调用方歇一歇）。"""
MAX_TEXT = 20000


@dataclass
class Job:
    msg_id: str
    trace_id: str
    agent: str
    session: str
    chat: str
    text: str
    client_msg_id: str = ""
    mode: str = "async"
    kind: str = "text"
    path: str = ""
    state: str = QUEUED
    created_ts: float = 0.0
    started_ts: float = 0.0
    finished_ts: float = 0.0
    seconds: float = 0.0
    result_state: str = ""
    """驱动的三态 sent/failed/unknown（state 是队列自己的状态，两回事）。"""
    reason: str = ""
    steps: list[str] = field(default_factory=list)
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self, *, expose_text: bool = False) -> dict[str, Any]:
        out = {
            "msg_id": self.msg_id, "trace_id": self.trace_id, "agent": self.agent, "session": self.session,
            "chat": self.chat, "kind": self.kind, "mode": self.mode, "state": self.state,
            "client_msg_id": self.client_msg_id, "chars": len(self.text or ""),
            "created_ts": self.created_ts, "started_ts": self.started_ts, "finished_ts": self.finished_ts,
            "seconds": round(self.seconds, 2), "result_state": self.result_state, "reason": self.reason,
            "steps": list(self.steps),
        }
        if self.path:
            out["path"] = self.path
        if self.detail:
            out["detail"] = self.detail
        if expose_text and self.text:
            out["text"] = self.text
        return out

    def persisted(self) -> dict[str, Any]:
        """落盘的形状：正文只留长度和哈希。"""
        record = self.to_dict()
        if self.text:
            record["text_hash"] = text_hash(self.text)
        return record


class SendQueue:
    """单 worker 的发送队列。executor 干实际的活（返回驱动的结果字典），由装配方注入。"""

    def __init__(self, path: Path, *, executor: Callable[[Job], dict[str, Any]],
                 clock: Callable[[], float] = time.time,
                 on_finished: Callable[[Job, dict[str, Any]], None] | None = None,
                 on_state: Callable[[Job, str], None] | None = None,
                 sync_wait_s: float = SYNC_WAIT_S, max_pending: int = MAX_PENDING) -> None:
        self.path = Path(path)
        self._log = JsonlLog(self.path)
        self._executor = executor
        self._clock = clock
        self._on_finished = on_finished
        self._on_state = on_state
        self._sync_wait_s = sync_wait_s
        self._max_pending = max_pending
        self._lock = threading.RLock()
        self._jobs: dict[str, Job] = {}
        self._order: list[str] = []
        self._by_client: dict[str, str] = {}
        self._events: dict[str, threading.Event] = {}
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._seq = 0
        self.stats = {"submitted": 0, "sent": 0, "failed": 0, "unknown": 0, "replayed": 0, "rejected": 0}
        self._restore()

    # ---- 落盘与恢复 ---------------------------------------------------------------------------

    def _restore(self) -> None:
        """把日志重放成最新的每一条；重启时队列里没发完的标 unknown（不自动重发）。"""
        latest: dict[str, dict[str, Any]] = {}
        for record in self._log.read():
            msg_id = str(record.get("msg_id") or "")
            if msg_id:
                latest[msg_id] = record
                try:
                    self._seq = max(self._seq, int(record.get("qseq") or 0))
                except (TypeError, ValueError):
                    continue
        for record in sorted(latest.values(), key=lambda item: int(item.get("qseq") or 0)):
            state = str(record.get("state") or "")
            msg_id = str(record["msg_id"])
            if state in QUEUED_STATES:
                job = Job(msg_id=msg_id, trace_id=str(record.get("trace_id") or ""), agent=str(record.get("agent") or ""),
                          session=str(record.get("session") or ""), chat=str(record.get("chat_name") or record.get("chat") or ""),
                          text="", client_msg_id=str(record.get("client_msg_id") or ""), mode=str(record.get("mode") or "async"),
                          kind=str(record.get("kind") or "text"), path=str(record.get("path") or ""),
                          state=UNKNOWN, created_ts=float(record.get("created_ts") or 0.0),
                          result_state=UNKNOWN, reason="服务重启时这条还没发完，结果不明；先 read_chat 看一眼，不要直接重发")
                self._jobs[msg_id] = job
                self._log.append({**job.persisted(), "qseq": self._next_seq()})
                if self._on_state is not None:
                    try:
                        self._on_state(job, UNKNOWN)
                    except Exception:  # noqa: BLE001 - 恢复期的回调不能把服务拖垮
                        logger.exception("恢复队列时记状态出错")
                continue
            self._jobs[msg_id] = Job(
                msg_id=msg_id, trace_id=str(record.get("trace_id") or ""), agent=str(record.get("agent") or ""),
                session=str(record.get("session") or ""), chat=str(record.get("chat_name") or record.get("chat") or ""),
                text="", client_msg_id=str(record.get("client_msg_id") or ""), mode=str(record.get("mode") or "async"),
                kind=str(record.get("kind") or "text"), path=str(record.get("path") or ""), state=state,
                created_ts=float(record.get("created_ts") or 0.0), started_ts=float(record.get("started_ts") or 0.0),
                finished_ts=float(record.get("finished_ts") or 0.0), seconds=float(record.get("seconds") or 0.0),
                result_state=str(record.get("result_state") or ""), reason=str(record.get("reason") or ""))
            if self._jobs[msg_id].client_msg_id:
                self._by_client[self._jobs[msg_id].client_msg_id] = msg_id

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _persist(self, job: Job) -> None:
        self._log.append({**job.persisted(), "qseq": self._next_seq()})

    # ---- 提交 ---------------------------------------------------------------------------------

    def submit(self, *, chat: str, text: str = "", kind: str = "text", path: str = "", agent: str = "",
               session: str = "", mode: str = "async", client_msg_id: str = "", trace_id: str = "",
               detail: dict[str, Any] | None = None) -> tuple[Job, bool]:
        """入队。第二个返回值表示这是不是重放（同 client_msg_id 已经收过）。"""
        if not (chat or "").strip():
            raise OperatorError("要发到哪个会话：chat 不能空", code="bad_params")
        if kind == "text" and not (text or "").strip():
            raise OperatorError("消息不能为空", code="empty_text")
        if len(text or "") > MAX_TEXT:
            raise OperatorError(f"消息太长了（{len(text)} 字），超过 {MAX_TEXT}", code="text_too_long")
        if mode not in ("sync", "async"):
            raise OperatorError("mode 只能是 sync 或 async", code="bad_params")
        with self._lock:
            if client_msg_id:
                earlier = self._by_client.get(client_msg_id)
                if earlier is not None:
                    self.stats["replayed"] += 1
                    return self._jobs[earlier], True
            pending = sum(1 for item in self._jobs.values() if item.state in QUEUED_STATES)
            if pending >= self._max_pending:
                self.stats["rejected"] += 1
                raise OperatorError(f"队列满了（{pending} 条没发完），等一等再交", code="queue_full",
                                    detail={"pending": pending})
            now = self._clock()
            job = Job(msg_id="m" + format(int(now * 1000), "x") + format(self._seq + 1, "03x"),
                      trace_id=trace_id or "", agent=agent, session=session, chat=chat.strip(),
                      text=text or "", client_msg_id=client_msg_id, mode=mode, kind=kind, path=path,
                      created_ts=now, detail=dict(detail or {}))
            self._jobs[job.msg_id] = job
            self._order.append(job.msg_id)
            if client_msg_id:
                self._by_client[client_msg_id] = job.msg_id
            self.stats["submitted"] += 1
            self._persist(job)
            self._wake.set()
        if self._on_state is not None:
            try:
                self._on_state(job, QUEUED)
            except Exception:  # noqa: BLE001
                logger.exception("记入队状态出错")
        return job, False

    def wait(self, msg_id: str, *, timeout_s: float | None = None) -> Job | None:
        """等一条发完。发完了（或本来就已经完）立刻返回；超时返回当时的状态。"""
        deadline = self._clock() + (self._sync_wait_s if timeout_s is None else timeout_s)
        with self._lock:
            job = self._jobs.get(msg_id)
            if job is None:
                return None
            if job.state in TERMINAL:
                return job
            event = self._events.setdefault(msg_id, threading.Event())
        remaining = max(0.0, deadline - self._clock())
        event.wait(remaining)
        with self._lock:
            return self._jobs.get(msg_id)

    def get(self, msg_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(msg_id)

    def position(self, msg_id: str) -> int:
        """排在第几位（1 是下一个）。不在队列里返回 0。"""
        with self._lock:
            ahead = 0
            for key in self._order:
                job = self._jobs.get(key)
                if job is None or job.state not in QUEUED_STATES:
                    continue
                ahead += 1
                if key == msg_id:
                    return ahead
            return 0

    def pending(self) -> int:
        with self._lock:
            return sum(1 for item in self._jobs.values() if item.state in QUEUED_STATES)

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            jobs = [self._jobs[key] for key in self._order if key in self._jobs][-max(1, int(limit or 20)):]
            return [item.to_dict() for item in reversed(jobs)]

    def count_since(self, agent: str, seconds: float) -> int:
        """某个 agent 这么久以内进了多少条（配额用）。"""
        now = self._clock()
        with self._lock:
            return sum(1 for item in self._jobs.values()
                       if item.agent == agent and item.created_ts and now - item.created_ts < seconds)

    # ---- worker -------------------------------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self.run, name="deskop-send-queue", daemon=True)
        self._thread.start()

    def stop(self, *, timeout_s: float = 2.0) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=timeout_s)
        self._thread = None

    def run(self) -> None:
        while not self._stop.is_set():
            job = self._take()
            if job is None:
                self._wake.wait(0.5)
                self._wake.clear()
                continue
            try:
                self._run_one(job)
            except Exception:  # noqa: BLE001 - worker 不能死
                logger.exception("队列执行出了意外")
                self._finish(job, UNKNOWN, {"state": "unknown", "reason": f"队列内部异常：{type(__import__('sys').exc_info()[1]).__name__}"})

    def _take(self) -> Job | None:
        with self._lock:
            for key in self._order:
                job = self._jobs.get(key)
                if job is not None and job.state == QUEUED:
                    job.state = RUNNING
                    job.started_ts = self._clock()
                    self._persist(job)
                    return job
            return None

    def _run_one(self, job: Job) -> None:
        if self._on_state is not None:
            try:
                self._on_state(job, RUNNING)
            except Exception:  # noqa: BLE001
                logger.exception("记开始状态出错")
        try:
            result = self._executor(job)
        except OperatorError as exc:
            self._finish(job, REJECTED if exc.code in ("stopped", "not_allowed", "needs_confirmation", "quota_exceeded") else FAILED,
                         {"state": FAILED, "reason": str(exc), "detail": {"code": exc.code}})
            return
        except Exception as exc:  # noqa: BLE001 - 执行方的任何异常都要落成一条结果
            self._finish(job, FAILED, {"state": FAILED, "reason": f"{type(exc).__name__}: {exc}"})
            return
        state = str(result.get("state") or "")
        if state == SENT:
            self._finish(job, SENT, result)
        elif state == UNKNOWN:
            self._finish(job, UNKNOWN, result)
        else:
            self._finish(job, FAILED, result)

    def _finish(self, job: Job, state: str, result: dict[str, Any]) -> None:
        with self._lock:
            job.state = state
            job.finished_ts = self._clock()
            job.seconds = job.finished_ts - (job.started_ts or job.created_ts or job.finished_ts)
            job.result_state = str(result.get("state") or state)
            job.reason = str(result.get("reason") or "")
            job.steps = [str(step) for step in (result.get("steps") or [])]
            if isinstance(result.get("detail"), dict):
                job.detail = {**job.detail, **result["detail"]}
            self._persist(job)
            event = self._events.pop(job.msg_id, None)
            key = state if state in ("sent", "unknown") else "failed"
            if key in self.stats:
                self.stats[key] += 1
        if self._on_state is not None:
            try:
                self._on_state(job, state)
            except Exception:  # noqa: BLE001
                logger.exception("记完成状态出错")
        if event is not None:
            event.set()
        if self._on_finished is not None:
            try:
                self._on_finished(job, result)
            except Exception:  # noqa: BLE001 - 通知发不出去不影响这条消息本身的结果
                logger.exception("发送完成通知出错")


def load_jobs(path: Path) -> list[dict[str, Any]]:
    """给查看用的只读投影：日志里每个 msg_id 的最后一条。"""
    latest: dict[str, dict[str, Any]] = {}
    if not Path(path).is_file():
        return []
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            record = json.loads(raw)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("msg_id"):
            latest[str(record["msg_id"])] = record
    return sorted(latest.values(), key=lambda item: int(item.get("qseq") or 0))
