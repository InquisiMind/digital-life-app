"""事件投递（FR-045 错峰 / 边缘「被拒补发不丢」）：收件箱逐条发、失败留队。

投递循环由 __main__ 的 ticker 驱动：每隔 STAGGER_SECONDS 取一条收件箱，
成功即删，失败留下次再试；用户当面发言走 send_now 即时投递（FR-023）。
"""

from __future__ import annotations

import logging
import time

import town.config as config
import town.world.events as events
from town.engine.http import EngineError, gateway_event

logger = logging.getLogger("town.gateway")

STAGGER_SECONDS = 20.0     # 同一时段事件错峰投递的间隔（FR-045）
RATE_WAIT_SECONDS = 60.0   # 被频控后的等待


def send_now(iid: str, payload: dict) -> tuple[bool, str]:
    """即时投递一次。返回 (ok, 错误说明)。频控不算永久失败。"""
    token = _token()
    if not token:
        return False, "模块未注册（无 token）"
    try:
        gateway_event(token, events.EVENT_TYPE, payload, iid)
        return True, ""
    except EngineError as exc:
        msg = str(exc)
        if "429" in msg or "rate_limited" in msg:
            return False, "rate_limited"
        return False, msg


def _token() -> str:
    try:
        return config.token_path().read_text(encoding="utf-8").strip()
    except OSError:
        return ""


class Deliverer:
    """收件箱错峰投递器：由 ticker 每 tick 调一次 pump(now)。"""

    def __init__(self, store, interval: float = STAGGER_SECONDS):
        self.store = store
        self.interval = interval
        self._last_sent = 0.0
        self._rate_blocked_until = 0.0

    def pump(self, now: float) -> None:
        """取一条收件箱投递；失败留在队列（补发不丢）。"""
        if now < self._rate_blocked_until:
            return
        if now - self._last_sent < self.interval:
            return
        item = self.store.pop_inbox()
        if item is None:
            return
        rid, payload = item
        iid = self.store.resident_iid(rid)
        if not iid:
            return  # 居民已不在（解散竞态）——丢弃
        ok, err = send_now(iid, payload)
        if ok:
            self._last_sent = now
            return
        if err == "rate_limited":
            self._rate_blocked_until = now + RATE_WAIT_SECONDS
        logger.warning("event delivery failed rid=%s err=%s（留队补发）", rid, err[:120])
        self.store.push_inbox(rid, payload, front=True)
        self._last_sent = now
