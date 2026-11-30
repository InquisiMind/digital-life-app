"""Regression: initiative / 主动探索 —— 静默时段的时区 + 空闲锚。

历史 BUG A — 时区不一致：
  get_quiet_hours() 返回北京作息小时（routines.yaml 是北京时间），判定却拿
  ``_now().hour``（UTC）去比 → 北京半夜 00:00-05:00 完全不在静默段判定内，
  initiative 半夜集中误触发。

历史 BUG B — 空闲锚与数据库不同步：
  空闲锚曾放在精力引擎单例的内存里，醒来时只改库不同步内存 → 早起挤压、
  initiative 与晨间 routine 重复。

现在的实现（``domain.lifecycle.initiative``，2026-11-27 随精力系统拆除迁出）：
静默时段按北京时间取小时；空闲锚直接读生命事务的 ``updated_at``（醒来、休息
都会刷新），没有内存态，B 类问题从结构上消失。判定不再看精力值。
"""

from __future__ import annotations

import datetime as dt
import logging
from types import SimpleNamespace

import pytest

BJ = dt.timezone(dt.timedelta(hours=8))
NOON = dt.datetime(2026, 6, 10, 12, 5, tzinfo=BJ)  # 北京中午：不在静默段


def _affair(status, hours_idle, now=NOON):
    return SimpleNamespace(
        status=status,
        created_at=(now - dt.timedelta(days=30)).isoformat(timespec="seconds"),
        updated_at=(now - dt.timedelta(hours=hours_idle)).isoformat(timespec="seconds"),
    )


def test_quiet_hours_uses_beijing_hour():
    """北京半夜必须静默——把 UTC 小时喂给北京小时的判断是曾经的根因。

    get_quiet_hours() 的起止由 routines.yaml 推导，测试不写死具体值。
    """
    from domain.lifecycle.initiative import in_quiet_hours
    from domain.lifecycle.routine_scheduler import get_quiet_hours

    qs, qe = get_quiet_hours()
    assert qs >= qe, f"静默段应跨午夜，got qs={qs} qe={qe}"

    # 北京 02:00 == UTC 18:00。修复前用 UTC hour=18：18>=21 假、18<8 假 → 放行（BUG）。
    assert in_quiet_hours(dt.datetime(2026, 6, 10, 18, 5, tzinfo=dt.timezone.utc)), "北京 02:00 必须静默"
    # 北京中午 12:00 == UTC 04:00，应放行
    assert not in_quiet_hours(NOON), "北京 12:00 必须放行"


def test_quiet_hours_failure_is_visible_and_fails_open(monkeypatch, caplog):
    from domain.lifecycle import routine_scheduler
    from domain.lifecycle.initiative import in_quiet_hours

    def _boom():
        raise RuntimeError("routines.yaml unreadable")

    monkeypatch.setattr(routine_scheduler, "get_quiet_hours", _boom)
    with caplog.at_level(logging.WARNING, logger="domain.lifecycle.initiative"):
        assert in_quiet_hours(NOON) is False
    assert any("quiet-hours unavailable" in r.getMessage() for r in caplog.records), "不能静默吞掉"


def test_idle_anchor_is_the_affairs_last_transition():
    """空闲从事务最近一次状态变化起算，与更早的 created_at 无关；没有锚就不触发。"""
    from domain.lifecycle.initiative import idle_hours

    assert idle_hours(_affair("BLOCKED", 2.5), now=NOON) == pytest.approx(2.5)
    assert idle_hours(SimpleNamespace(status="BLOCKED", updated_at="not-a-date"), now=NOON) is None
    assert idle_hours(SimpleNamespace(status="BLOCKED"), now=NOON) is None


def test_check_initiative_emits_once_idle_threshold_is_reached(monkeypatch):
    from domain.lifecycle import events
    from domain.lifecycle.initiative import INITIATIVE_IDLE_HOURS, check_initiative
    from domain.lifecycle.state_machine import AffairStatus

    emitted: list[tuple] = []
    monkeypatch.setattr(events, "emit_event", lambda kind, payload, **kw: emitted.append((kind, payload)))
    monkeypatch.setattr(events, "pop_due_events", lambda limit=50, fresh_only=False: [])

    # 还在干活 / 空闲不够久 / 静默时段：都不发
    assert check_initiative(_affair(AffairStatus.RUNNING, 5.0), now=NOON) is None
    assert check_initiative(_affair(AffairStatus.BLOCKED, INITIATIVE_IDLE_HOURS - 0.1), now=NOON) is None
    two_am = dt.datetime(2026, 6, 10, 2, 5, tzinfo=BJ)
    assert check_initiative(_affair("BLOCKED", 5.0, now=two_am), now=two_am) is None
    assert emitted == []

    out = check_initiative(_affair(AffairStatus.BLOCKED, INITIATIVE_IDLE_HOURS), now=NOON)
    assert out == {"kind": "initiative", "hours_idle": INITIATIVE_IDLE_HOURS}
    assert emitted == [("initiative", {"hours_idle": INITIATIVE_IDLE_HOURS})]


def test_check_initiative_dedupes_against_a_pending_event(monkeypatch):
    from domain.lifecycle import events
    from domain.lifecycle.initiative import check_initiative

    emitted: list[tuple] = []
    monkeypatch.setattr(events, "emit_event", lambda kind, payload, **kw: emitted.append((kind, payload)))
    monkeypatch.setattr(
        events, "pop_due_events",
        lambda limit=50, fresh_only=False: [{"kind": "message"}, {"kind": "initiative"}],
    )

    assert check_initiative(_affair("BLOCKED", 3.0), now=NOON) is None
    assert emitted == [], "队列里已有未消费的 initiative 时不重复发"
