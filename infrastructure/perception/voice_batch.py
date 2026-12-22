# -*- coding: utf-8 -*-
"""别人话的攒批（2026-12-21 zhp「避免形成多个事件，最好多句话能说在一起」）。

她在对话里时，旁人聊天一句一个事件连珠打进对话——把「确定认不出是谁」的话
先攒着，安静一阵 / 攒太久 / 点了名 / 换成认得出的人说话，再合成**一个事件**
送出。规则全部配在「类」上，不认人名（声纹注册表见 speaker_tag）：

  KNOWN   认出的注册成员（who=me）      → 永不攒，秒到；顺手把积压冲出去
  MIXED   混（who=mixed）               → 同上（他在说话的权重最高）
  GRAY    灰区（who=other 但 ≥ 灰区下限）→ 同上（可能是他离远的软话，宁可多送）
  UNKNOWN 认不出（other 且 < 灰区下限）、判不了的短句 → 攒

点名（文本带唤醒词）的话从不攒——别人使唤她的通道保留。分段投递的 in_progress
半截句不归这里管（调用方只把成句送来）。

开关：perception.stream_asr.batch_unknown（默认关）；说话人标注关着时整个旁路
（分不出类就一个都不攒——没注册表就不该有攒批这个行为）。

并发口径：锁内只动账（收条/清账/排定时器），emit 一律在锁外、挂着重入闸发——
合条投递会再走一遍投递口，那里看到闸就直通，不会死锁也不会被自己攒回去。
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

logger = logging.getLogger(__name__)

HOLD_GAP_S = 3.0    # 积压安静这么久：合成一条送出
HOLD_MAX_S = 60.0   # 攒满这么久：不管还在说不说话，先送（防会议里越滚越大）
KNOWN, MIXED, GRAY, UNKNOWN = "known", "mixed", "gray", "unknown"
_SWITCH_LEAF = ("perception", "stream_asr", "batch_unknown")


def on(instance_id: str) -> bool:
    """攒批开关（系统设置 → 语音，默认关）。"""
    from infrastructure.perception import utterance_archive as ua

    return ua.switch_on(_SWITCH_LEAF, what="voice batch")


def classify(tag: dict[str, Any] | None) -> str | None:
    """一句话按声纹结论归类；None = 没有结论（调用方决定兜不兜 UNKNOWN）。"""
    from infrastructure.perception import speaker_tag as st

    if not tag:
        return None
    who = tag.get("who")
    if who == st.ME:
        return KNOWN
    if who == "mixed":
        return MIXED
    if who == st.OTHER:
        score = tag.get("score")
        if isinstance(score, (int, float)) and score >= st.PLAYBACK_MAYBE_ME:
            return GRAY
        return UNKNOWN
    return None      # 判不了（who 空）：攒不攒由调用方按语境兜


class BatchQueue:
    """一个会话一个。线程安全（冲水的定时器在别的线程跑）。

    emit(kwargs) 是调用方给的投递出口（合条时回调）；kwargs 是投递口的形参
    字典，合并规则：文本按序换行拼接，其余形参取第一条（攒的都是同一类旁人话，
    出口形态一致）。
    """

    def __init__(self, emit: Callable[[dict[str, Any]], None], *,
                 clock: Callable[[], float] = time.monotonic,
                 merge: Callable[[list[dict[str, Any]]], dict[str, Any]] | None = None) -> None:
        self._emit = emit
        self._clock = clock
        self._merge = merge or self._default_merge
        self._lock = threading.Lock()
        self._items: list[dict[str, Any]] = []
        self._first_at: float | None = None
        self._last_at: float | None = None
        self._timer: threading.Timer | None = None
        self._bypass = False           # 重入闸：合条投递期间一律直通

    @staticmethod
    def _default_merge(held: list[dict[str, Any]]) -> dict[str, Any]:
        return {"text": "\n".join(str(h.get("text") or "").strip()
                                  for h in held if str(h.get("text") or "").strip())}

    # ── 入口 ────────────────────────────────────────────────────────────
    def offer(self, verdict: str | None, *, named: bool,
              kwargs: dict[str, Any]) -> bool:
        """一句话问攒不攒。

        返回 True=攒下了（调用方别再送）；False=立即送——若当时有积压，
        合条已经交给 emit（先于这一句送出，顺序不乱）。
        绝不抛（攒批是旁路，坏了只退化为逐句投递）。
        """
        try:
            merged = None
            with self._lock:
                if self._bypass:
                    return False
                instant = (verdict in (KNOWN, MIXED, GRAY)
                           or (verdict == UNKNOWN and named))
                if not instant:
                    self._hold_locked(kwargs)
                    return True
                held = list(self._items)
                if held:
                    merged = self._pop_locked(held, "recognized")
            if merged is not None:
                self._emit_bypassed(merged)
            return False
        except Exception:
            logger.warning("voice batch offer failed", exc_info=True)
            return False

    def take(self) -> list[dict[str, Any]]:
        """取走全部积压原样（不合并、不投递——调用方自己处置）。"""
        with self._lock:
            items, self._items = self._items, []
            self._first_at = self._last_at = None
            self._disarm_locked()
            return items

    def pending(self) -> int:
        with self._lock:
            return len(self._items)

    def bypassed(self) -> bool:
        with self._lock:
            return self._bypass

    # ── 冲水 ────────────────────────────────────────────────────────────
    def flush(self, reason: str) -> bool:
        """把积压合成一条交给 emit。有积压才 True。绝不抛。"""
        try:
            with self._lock:
                held = list(self._items)
                if not held:
                    return False
                merged = self._pop_locked(held, reason)
            self._emit_bypassed(merged)
            return True
        except Exception:
            logger.warning("voice batch flush failed", exc_info=True)
            return False

    # ── 内部（_locked = 持锁调用；只动账，不碰 emit）───────────────────
    def _hold_locked(self, kwargs: dict[str, Any]) -> None:
        now = self._clock()
        self._items.append(dict(kwargs))
        if self._first_at is None:
            self._first_at = now
        self._last_at = now
        self._arm_locked(now)

    def _pop_locked(self, held: list[dict[str, Any]], reason: str) -> dict[str, Any]:
        self._items = []
        self._first_at = self._last_at = None
        self._disarm_locked()
        merged = dict(held[0])
        merged.update(self._merge(held))
        logger.info("voice batch: %d utterance(s) merged as one (%s)", len(held), reason)
        return merged

    def _emit_bypassed(self, merged: dict[str, Any]) -> None:
        self._bypass = True
        try:
            self._emit(merged)
        finally:
            self._bypass = False

    def _arm_locked(self, now: float) -> None:
        """重排冲水定时器：静默满 HOLD_GAP_S 或攒满 HOLD_MAX_S，取先到的。"""
        if self._timer is not None:
            self._timer.cancel()
        first = self._first_at or now
        delay = max(0.05, min(HOLD_GAP_S, HOLD_MAX_S - (now - first)))
        t = threading.Timer(delay, self._on_timer)
        t.daemon = True
        self._timer = t
        t.start()

    def _disarm_locked(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _on_timer(self) -> None:
        try:
            merged = None
            with self._lock:
                held = list(self._items)
                if not held:
                    return
                now = self._clock()
                first = self._first_at or now
                quiet = now - (self._last_at or now)
                if now - first >= HOLD_MAX_S - 0.05:
                    reason = "max-hold"
                elif quiet >= HOLD_GAP_S - 0.05:
                    reason = "quiet"
                else:
                    self._arm_locked(now)      # 还在连续说：重排，等下一个节点
                    return
                merged = self._pop_locked(held, reason)
            if merged is not None:
                self._emit_bypassed(merged)
        except Exception:
            logger.warning("voice batch timer flush failed", exc_info=True)


__all__ = ["BatchQueue", "classify", "on",
           "KNOWN", "MIXED", "GRAY", "UNKNOWN",
           "HOLD_GAP_S", "HOLD_MAX_S"]
