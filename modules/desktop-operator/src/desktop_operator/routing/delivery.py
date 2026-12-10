"""把收件箱里的事件按绑定投给对应的 agent。

没有绑定（默认）时就是老行为：一条事件广播给所有订阅的实例。配了绑定之后，一条事件只投给
这个会话绑定的那个 agent（引擎按实例 id 定向），payload 里带上 agent_id / session_id 占位符。

每条目标各自记推进到哪儿（deliveries.json）：一个 agent 掉线只卡它自己，不影响别的 agent 收消息。
投递结果不靠「201 就算送到」判断——引擎对没订阅这个类型的实例会回 409 rejected_by_pipeline，
得看回话里的 ok 和 event_id：没送到就不推进游标（等它订阅了再投），只有「这个实例不在线」才翻篇。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from desktop_operator.events.gateway import Gateway, Rejected, Unreachable, push_event, push_event_to
from desktop_operator.events.inbox import InboundEvent, Inbox
from desktop_operator.events.pusher import BATCH, CATCHUP_S, IDLE_S, MAX_BACKOFF_S, payload_of
from desktop_operator.routing.bindings import BindingStore, binding_payload

logger = logging.getLogger(__name__)

DEFAULT_TARGET = "*"
"""没有绑定时的收件人：广播（和老行为一样）。"""


@dataclass(frozen=True)
class Target:
    key: str
    """游标的名字。绑定投递就是 agent id；广播是 *。"""
    instance: str
    extra: dict[str, Any]


class RoutedPusher:
    """按绑定投递的推送线程。接口和 EventPusher 一样（pump/start/stop/stats/cursor/rejected）。"""

    def __init__(self, inbox: Inbox, gateway: Gateway, bindings: BindingStore, *,
                 send: Callable[..., dict[str, Any]] = push_event,
                 send_to: Callable[..., dict[str, Any]] = push_event_to,
                 clock: Callable[[], float] = time.time,
                 on_rejected: Callable[[str], None] | None = None,
                 on_delivered: Callable[[InboundEvent, Target], None] | None = None,
                 on_undelivered: Callable[[InboundEvent, Target, dict[str, Any]], None] | None = None,
                 catchup_s: float = CATCHUP_S, state_path: Path | None = None) -> None:
        self.inbox, self.gateway, self.bindings = inbox, gateway, bindings
        self._send, self._send_to, self._clock = send, send_to, clock
        self._on_rejected, self._on_delivered, self._on_undelivered = on_rejected, on_delivered, on_undelivered
        self._catchup_s = catchup_s
        self._state_path = state_path
        self.cursors: dict[str, int] = {}
        # 新目标的起步点：构造那一刻收件箱的末尾（不是第一次 pump 那一刻——监听线程可能
        # 抢先产出一条刚发生的事件，那样它会被当成旧账永久跳过；12-11 实测偶发）
        self._anchor = inbox.latest_seq
        self.rejected = ""
        self.undelivered = 0
        """投给在线的实例但被订阅闸/管道拦下的条数（不算进 stats：status 的 pusher 形状保持不变）。"""
        self.stats = {"pushed": 0, "dropped": 0, "failed": 0, "skipped": 0}
        self._load_cursors()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ---- 游标 --------------------------------------------------------------------------------

    def _load_cursors(self) -> None:
        if self._state_path is None:
            return
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        cursors = data.get("cursors") if isinstance(data, dict) else None
        if not isinstance(cursors, dict):
            return
        for key, value in cursors.items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                self.cursors[str(key)] = int(value)

    def _save(self, target: str, seq: int) -> None:
        self.cursors[target] = seq
        if self._state_path is None:
            return
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_name(self._state_path.name + ".tmp")
            tmp.write_text(json.dumps({"cursors": self.cursors, "gateway": self.gateway.url}) + "\n", encoding="utf-8")
            tmp.replace(self._state_path)
        except OSError:
            logger.warning("记不下投递进度：%s", self._state_path, exc_info=True)

    @property
    def cursor(self) -> int | None:
        """所有目标里最落后的那个（status 显示用）；还没有目标时就是收件箱的末尾。"""
        return min(self.cursors.values()) if self.cursors else self.inbox.latest_seq

    # ---- 投递 --------------------------------------------------------------------------------

    def targets_for(self, event: InboundEvent) -> list[Target]:
        targets = self.bindings.targets_for(event.chat)
        if not targets:
            return [Target(key=DEFAULT_TARGET, instance=DEFAULT_TARGET, extra={})]
        return [Target(key=item.agent, instance=item.agent, extra=binding_payload(item)) for item in targets]

    def _known_targets(self) -> list[str]:
        keys = [item.agent for item in self.bindings.all()]
        keys.append(DEFAULT_TARGET)  # 没绑定的会话走广播，也得有个游标
        seen: list[str] = []
        for key in keys:
            if key not in seen:
                seen.append(key)
        return seen

    def pump(self) -> bool:
        """推一轮，返回积压是不是清空了。"""
        now = self._clock()
        for key in self._known_targets():
            if key not in self.cursors:
                # 这个目标第一次投：从构造时的末尾起步，不翻旧账
                self._save(key, self._anchor)
        base = min(self.cursors.values()) if self.cursors else self._anchor
        events = self.inbox.since(base, limit=BATCH)
        blocked: set[str] = set()
        clean = True
        for event in events:
            for target in self.targets_for(event):
                if target.key in blocked:
                    clean = False
                    continue
                known = self.cursors.get(target.key)
                if known is None:
                    self._save(target.key, self._anchor)
                    continue
                if event.seq <= known:
                    continue
                if now - event.ts > self._catchup_s:
                    self._save(target.key, event.seq)
                    self.stats["skipped"] += 1
                    continue
                try:
                    answer = self._deliver(target, event)
                except Unreachable:
                    self.stats["failed"] += 1
                    blocked.add(target.key)
                    clean = False
                    continue
                except Rejected as exc:
                    self._reject(str(exc))
                    return False
                except Exception as exc:  # noqa: BLE001 - 别的错也算拒收：停下来，留着力气给人看原因
                    self._reject(f"{type(exc).__name__}: {exc}")
                    return False
                if _delivered(answer):
                    self.stats["pushed"] += 1
                    self._save(target.key, event.seq)
                    self._note_delivered(event, target)
                elif _nobody(answer):
                    self.stats["dropped"] += 1
                    self._note_undelivered(event, target, answer)
                    self._save(target.key, event.seq)  # 这个实例不在线：这一条翻篇（和广播的老行为一致）
                else:
                    # 在线的实例没收到（订阅闸拦下、管道拒收）：留着游标，等它订阅了再投
                    self.undelivered += 1
                    self._note_undelivered(event, target, answer)
                    blocked.add(target.key)
                    clean = False
            # 这条事件的会话有绑定：它永远不会投给广播，广播游标跟着翻篇
            # （不翻的话 broadcast 会一直落后，每轮从它往后重扫，白算）
            if self.bindings.has(event.chat) and "*" in self.cursors and self.cursors["*"] < event.seq:
                self._save("*", event.seq)
        return clean and not blocked

    def _deliver(self, target: Target, event: InboundEvent) -> dict[str, Any]:
        payload = payload_of(event, target.extra)
        if target.instance == DEFAULT_TARGET:
            return self._send(self.gateway, payload)
        return self._send_to(self.gateway, payload, target.instance)

    def _note_delivered(self, event: InboundEvent, target: Target) -> None:
        if self._on_delivered is None:
            return
        try:
            self._on_delivered(event, target)
        except Exception:  # noqa: BLE001
            logger.exception("记投递成功出错")

    def _note_undelivered(self, event: InboundEvent, target: Target, answer: dict[str, Any]) -> None:
        if self._on_undelivered is None:
            return
        try:
            self._on_undelivered(event, target, answer)
        except Exception:  # noqa: BLE001
            logger.exception("记投递失败出错")

    def _reject(self, reason: str) -> None:
        self.rejected = self.rejected or reason
        self.stats["failed"] += 1
        if self._on_rejected is not None:
            try:
                self._on_rejected(self.rejected)
            except Exception:  # noqa: BLE001
                logger.exception("拒收之后收监控出错")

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
        self._stop.set()
        self._wake.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=timeout_s)
        self._thread = None

    def __repr__(self) -> str:  # 给日志用的：不带令牌
        return f"RoutedPusher(cursors={self.cursors}, {self.stats})"


def _delivered(answer: dict[str, Any]) -> bool:
    """引擎收下了：ok 不是 False，且（有的）event_id 非零。"""
    if answer.get("ok") is False:
        return False
    event_id = answer.get("event_id")
    return not (isinstance(event_id, (int, float)) and event_id == 0)


def _nobody(answer: dict[str, Any]) -> bool:
    """没有这个实例在线（409）。这一条按老行为翻篇，不重试。"""
    error = str(answer.get("error") or "")
    return answer.get("ok") is False and error in ("no_active_instance", "no_subscribed_instance")
