"""唤醒「从看见事件到请求发出」的毫秒账（2026-12-23 zhp「毫秒级的账，没有日志没法去优化」）。

两种记法，按用处选：
  - `ledger.mark("chat")`：**打点**。相邻两个点之间的时长就是那一段的耗时，
    适合调度这条「一段接一段、中间没有返回值」的长流程；
  - `with ledger.leg("assemble"):`：**包段**。适合已知起止的局部（并行取料整体）；
  - `ledger.block(name, ms)`：并行池里每块的单独读数。

分段口径（点按这个顺序打；**点名 = 在这一刻刚刚干完的那件事**，时长 = 上一个点到它）：
    (queue)     事件落库 → WAKE_BEGIN（另起一行 wake legs queue=，墙钟差）
    ctx         WAKE_BEGIN → 开场杂项（init_db/backfill/reply context/心跳）
    begin       → 续接判定 + 唤醒提示词搭好（WAKE_PROMPT_BUILT）
    session     → 配置/provider/事务推进/会话与审计就绪（cfg,affair 细分点另列）
    assemble    → 前缀带并行取料（包段覆盖，另带每块单独读数）
    history     → 经历流拼好、历史与审计记录完毕
    pre         → 进 run_conversation 那一刻（≈0，作用是把上下两截切开）
    chat        → run_conversation 前置段（段号推进/装历史/落库/对账）走到首次 _chat 入口
    payload     → _chat 内部组装（注入/召回/压缩/清洗）走到 payload 成型并 dump
    post        → 从 payload 成型到请求真的发出去（时间轴终点；唤醒后面的工具轮不算）

只记数字，不记正文。哪个 wake 的账就挂在哪个 wake 上（contextvar），
wake 结束落一行、清账——下一次唤醒不会被上一次的读数污染。
"""
from __future__ import annotations

import contextvars
import logging
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)

_MAX_BLOCKS = 40
_CANONICAL = ("claim", "ctx", "begin", "session", "assemble", "history", "pre",
              "chat", "payload", "post")


class WakeLegs:
    """一次唤醒的毫秒账（线程安全：并行池的块会从别的线程往里记）。"""

    __slots__ = ("instance_id", "event_ids", "event_ts", "_t0", "_t0_wall", "_marks",
                 "_legs", "_blocks", "_lock", "_finished")

    def __init__(self, instance_id: str = "", event_ids: list | None = None,
                 event_ts: float = 0.0) -> None:
        self.instance_id = instance_id or ""
        self.event_ids = list(event_ids or [])
        # 事件落库时刻（unix 秒；有就多记一项「落库→醒」，没有就空着）
        self.event_ts = float(event_ts or 0.0)
        self._t0 = time.perf_counter()
        self._t0_wall = time.time()
        self._marks: list[tuple[str, float]] = []
        self._legs: dict[str, float] = {}
        self._blocks: dict[str, float] = {}
        self._lock = threading.Lock()
        self._finished = False

    # ── 记账 ──────────────────────────────────────────────────────
    def mark(self, name: str) -> None:
        """打一个点（同名重复打只留第一个：唤醒里同一段只关心第一次到）。"""
        if not name:
            return
        now = time.perf_counter()
        with self._lock:
            if any(n == name for n, _ in self._marks):
                return
            self._marks.append((name, now))

    def leg(self, name: str):
        """一段的上下文器：出块即累加毫秒（同名累加，可重复进入）。"""
        return _Leg(self, name)

    def block(self, name: str, ms: float) -> None:
        """记一块取料耗时（并行池调用；块名作键，同名累加）。"""
        if not name or ms < 0:
            return
        with self._lock:
            if len(self._blocks) < _MAX_BLOCKS or name in self._blocks:
                self._blocks[name] = self._blocks.get(name, 0.0) + float(ms)

    def note(self, name: str, ms: float) -> None:
        """直接记一段（从别处已经量好的毫秒，比如 agent 的 pre）。"""
        if not name or ms < 0:
            return
        with self._lock:
            self._legs[name] = self._legs.get(name, 0.0) + float(ms)

    # ── 出账 ──────────────────────────────────────────────────────
    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {"marks": list(self._marks), "legs": dict(self._legs),
                    "blocks": dict(self._blocks)}

    def _spans(self) -> dict[str, float]:
        """把打点折成「这一段花了多久」。**点名 = 这一段刚刚干完的事**：
        每个点是它前面那段工作的终点，所以相邻两点之差挂在**后一个点**名下，
        第一个点从开账时刻（WAKE_BEGIN）算起。

        点名可以带冒号细分（`begin:cont`）：细分读数额外单列一份，同时照旧
        累加进父段（`begin`）——总数不变，能看出父段里是哪一小段在吃时间。
        """
        with self._lock:
            marks = list(self._marks)
            prev_at = self._t0
        spans: dict[str, float] = {}
        for name, at in marks:
            dur = (at - prev_at) * 1000.0
            seg = name.split(":", 1)[0]      # 允许 "begin:after_consume" 这类细分点
            spans[seg] = spans.get(seg, 0.0) + dur
            if ":" in name:
                spans[name] = spans.get(name, 0.0) + dur
            prev_at = at
        with self._lock:
            for k, v in self._legs.items():        # 包段读数覆盖同名打点（更准）
                spans[k] = v
        return spans

    def finish(self) -> dict[str, Any] | None:
        """落一行 `wake legs`；同一份账只落一次（重复 finish 直接跳过）。

        总时长口径 = 开账 → **最后一个打点**（正常就是 `post`：请求真的发出去）。
        唤醒后面的工具轮、收尾都不算进来——这条账只量「事件到了到请求发出」。
        没有打点（早退/异常）就取到此刻，别空着。
        """
        with self._lock:
            if self._finished:
                return None
            self._finished = True
            marks = list(self._marks)
            blocks = dict(self._blocks)
            now = time.perf_counter()
            queue_ms = ((self._t0_wall - self.event_ts) * 1000.0
                        if self.event_ts > 0 else 0.0)
        total = ((marks[-1][1] - self._t0) * 1000.0) if marks else (now - self._t0) * 1000.0
        spans = self._spans()
        parts = [f"{k}={spans[k]:.0f}ms" for k in _CANONICAL if k in spans]
        parts += [f"{k}={v:.0f}ms" for k, v in spans.items() if k not in _CANONICAL]
        blocks_txt = " ".join(
            f"{k}={v:.0f}ms" for k, v in sorted(blocks.items(), key=lambda kv: -kv[1])
        )
        # queue=事件落库→本唤醒开始（墙钟差，跨进程也准）；total 从 WAKE_BEGIN 起算，
        # 两项相加才是「事件落库 → 请求发出」的全账。
        logger.info(
            "wake legs total=%.0fms events=%s ｜ %s%s",
            total,
            ",".join(str(e) for e in self.event_ids[:6]) or "-",
            " ".join(parts) or "(无分段读数)",
            f" ｜块 {blocks_txt}" if blocks_txt else "",
        )
        if queue_ms > 0:
            logger.info("wake legs queue=%.0fms events=%s",
                        queue_ms,
                        ",".join(str(e) for e in self.event_ids[:6]) or "-")
        return {"total": total, "spans": spans, "blocks": blocks}


class _Leg:
    """`with ledger.leg("x"):` —— 出块把耗时记进账。"""

    __slots__ = ("_ledger", "_name", "_t0")

    def __init__(self, ledger: WakeLegs, name: str) -> None:
        self._ledger = ledger
        self._name = name
        self._t0 = 0.0

    def __enter__(self) -> "_Leg":
        self._t0 = time.perf_counter()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        try:
            ms = (time.perf_counter() - self._t0) * 1000.0
            self._ledger.note(self._name, ms)
        except Exception:
            pass
        return False     # 异常照旧往上抛（账不许吞错）


# ── 当前 wake 的账（contextvar）──────────────────────────────────
# 用 contextvar 不用 threading.local：唤醒的 agent 跑在 copy_context() 里
# （scheduler 显式拷贝上下文后 run），线程局部变量跟不过去，读数就断了。
# 账对象本身是共享的可变对象——拷贝的是引用，谁记都记到同一本账上。
_CURRENT: contextvars.ContextVar["WakeLegs | None"] = contextvars.ContextVar(
    "wake_legs_current", default=None)


def start(instance_id: str = "", *, event_ids: list | None = None,
          event_ts: float = 0.0) -> WakeLegs:
    """开一份新账并设为当前（同上下文内 for_current() / leg() 都取得到）。

    `event_ts`：最早一条待处理事件的落库时刻（unix 秒）——有就多记一行
    「事件落库→唤醒开始」的排队账；没有（定时/自驱唤醒）就不记。
    """
    ledger = WakeLegs(instance_id, event_ids, event_ts=event_ts)
    _CURRENT.set(ledger)
    return ledger


def for_current() -> WakeLegs | None:
    """当前唤醒的账（没有就 None——非唤醒路径静默跳过）。"""
    return _CURRENT.get()


def earliest_event_ts(events: list | None) -> float:
    """待处理事件里最早一条的落库时刻（unix 秒；created_at 是 ISO8601）。

    解析不出来就当没有（0）——账里那一行不记，绝不让观测代码把唤醒搞挂。
    """
    from datetime import datetime

    best = 0.0
    for e in events or []:
        if not isinstance(e, dict):
            continue
        raw = e.get("created_at")
        if not raw:
            continue
        try:
            ts = datetime.fromisoformat(str(raw)).timestamp()
        except Exception:
            continue
        if ts > 0 and (best <= 0 or ts < best):
            best = ts
    return best


def clear() -> None:
    _CURRENT.set(None)


def leg(name: str):
    """便捷入口：当前有账就记，没有就空转（`with leg("x")` 永远安全）。"""
    ledger = for_current()
    if ledger is None:
        return _NullLeg()
    return ledger.leg(name)


def mark(name: str) -> None:
    """便捷入口：当前有账就打个点，没有就空转。"""
    ledger = for_current()
    if ledger is not None:
        ledger.mark(name)


def block(name: str, ms: float) -> None:
    """便捷入口：当前有账就记一块的耗时。"""
    ledger = for_current()
    if ledger is not None:
        ledger.block(name, ms)


class _NullLeg:
    __slots__ = ()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False
