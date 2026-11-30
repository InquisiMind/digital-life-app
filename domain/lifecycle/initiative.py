"""主动探索（initiative）——空闲太久时自己找事做。

2026-11-27 从精力系统迁出（原 domain.vital.simulation.energy_events，随精力系统
一并拆除）。精力里挂着的只有这一件事，判定却带着一个精力门槛：实测 65 次触发时
精力最低 82（门槛 50），从没起过作用。现在只看三件事：

  1. 生命事务处于 BLOCKED（没在干活）；
  2. 不在静默时段（作息配置里的睡眠时间不触发）；
  3. 距上次活动已超过 ``INITIATIVE_IDLE_HOURS``。

「上次活动」= 生命事务最近一次状态变化的时间：醒来（→RUNNING）和休息
（→BLOCKED）都会刷新 ``affairs.updated_at``，不另设字段。队列里已有未消费的
initiative 事件时不重复发。

静默时段必须按北京时间取小时：``get_quiet_hours()`` 返回的是 routines.yaml 里的
北京作息小时，而 ``now_dt()`` 默认 UTC——曾因时区不一致导致 initiative 在北京
半夜集中误触发。
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Optional

logger = logging.getLogger("domain.lifecycle.initiative")

INITIATIVE_IDLE_HOURS = 2.0  # 空闲超过 2 小时触发（2026-07-18 从 1.0 提到 2.0，减少打扰）


def in_quiet_hours(now: Optional[datetime] = None) -> bool:
    """当前是否处于作息配置的静默时段。读不到作息时按"不在静默"处理并留 warning。"""
    from domain.lifecycle.clock import BEIJING, now_dt

    try:
        from domain.lifecycle.routine_scheduler import get_quiet_hours

        quiet_start, quiet_end = get_quiet_hours()
    except Exception as exc:
        # 原本是静默吞掉——"只要异常就放行"的 BUG 不可见。放行但打 warning。
        logger.warning("initiative quiet-hours unavailable (allowing trigger): %s", exc)
        return False
    hour = (now or now_dt()).astimezone(BEIJING).hour
    if quiet_start >= quiet_end:  # 跨午夜，如 21 → 8
        return hour >= quiet_start or hour < quiet_end
    return quiet_start <= hour < quiet_end


def idle_hours(affair: Any, *, now: Optional[datetime] = None) -> Optional[float]:
    """距上次活动的小时数；没有可用的时间锚时返回 None（不触发）。"""
    from domain.lifecycle.clock import now_dt, parse_iso

    anchor = getattr(affair, "updated_at", None) or getattr(affair, "created_at", None)
    if not anchor:
        return None
    try:
        last = parse_iso(anchor)
    except Exception as exc:
        logger.warning("initiative idle anchor unreadable (%r): %s", anchor, exc)
        return None
    return max(0.0, ((now or now_dt()) - last).total_seconds() / 3600.0)


def check_initiative(affair: Any, *, now: Optional[datetime] = None) -> Optional[dict[str, Any]]:
    """每个 cron tick（生命事务 BLOCKED 时）调用；满足条件则发 initiative 事件。

    返回事件摘要；不满足或被去重时返回 None。
    """
    from domain.lifecycle.clock import now_dt
    from domain.lifecycle.events import emit_event, pop_due_events
    from domain.lifecycle.state_machine import AffairStatus

    if affair is None or _status_value(affair.status) != AffairStatus.BLOCKED.value:
        return None
    now = now or now_dt()
    if in_quiet_hours(now):
        return None
    elapsed_h = idle_hours(affair, now=now)
    if elapsed_h is None or elapsed_h < INITIATIVE_IDLE_HOURS:
        return None
    # 去重：队列里已有未消费的 initiative 事件则不再发（pop_due_events 只读不消费）
    try:
        if any(e.get("kind") == "initiative" for e in pop_due_events(limit=20)):
            return None
    except Exception as exc:
        logger.warning("initiative dedupe check failed (skipping this tick): %s", exc)
        return None

    payload = {"hours_idle": round(elapsed_h, 1)}
    emit_event("initiative", payload)
    logger.info("initiative emitted: idle %.1fh", elapsed_h)
    return {"kind": "initiative", **payload}


def _status_value(status: Any) -> str:
    return status.value if hasattr(status, "value") else str(status)


__all__ = ["INITIATIVE_IDLE_HOURS", "in_quiet_hours", "idle_hours", "check_initiative"]
