"""wake 失败释放后的重驱/退避决策（2026-11-12 61s 卡顿案收尾）。

病理：失败释放后 due 事件只能等 60s 网格 tick（当晚实锤——knock 早 tick
撞在锁释放前 2 秒上，zhp 的语音事件干等 61s 才被捞起），且每 60s 无退避
地重试（delay_pending_events 自 11-06 建成起生产零接线）。

覆盖 _redrive_or_backoff_after_failure 三分支：
  - 连败 <3 且有 due → 立即重驱（wake_digital_life，用户体感秒回）
  - 连败 ≥3 → delay_pending_events 指数退避（幻影机制接线落地）
  - 无 due → 什么都不做（网格照旧）
"""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _reset_streak():
    from domain.lifecycle.scheduler import _wake_fail_streak

    _wake_fail_streak.clear()
    yield
    _wake_fail_streak.clear()


def test_redrive_on_first_failure(monkeypatch):
    """首败 + 有 due：立即重驱，不退避。"""
    from domain.lifecycle import scheduler as sched

    due = [{"event_id": 1617, "kind": "perception_signal"}]
    calls: dict = {}

    monkeypatch.setattr("domain.lifecycle.events.pop_due_events", lambda limit: due)
    monkeypatch.setattr("domain.lifecycle.events.delay_pending_events",
                        lambda evs, **kw: (_ for _ in ()).throw(AssertionError("不应退避")))
    monkeypatch.setattr(sched, "wake_digital_life",
                        lambda affair_id, reason, pending_events: calls.update(
                            affair=affair_id, reason=reason, pending=pending_events))

    sched._redrive_or_backoff_after_failure("iid-1", "affair-1")
    assert calls == {"affair": "affair-1", "reason": "perception_signal", "pending": due}


def test_backoff_after_streak_exhausted(monkeypatch):
    """连败 ≥3：不再重驱，接线 delay_pending_events 指数退避。"""
    from domain.lifecycle import scheduler as sched

    sched._wake_fail_streak["iid-1"] = sched._WAKE_FAIL_REDRIIVE_MAX
    due = [{"event_id": 1618, "kind": "routine"}]
    delayed: list = []

    monkeypatch.setattr("domain.lifecycle.events.pop_due_events", lambda limit: due)
    monkeypatch.setattr("domain.lifecycle.events.delay_pending_events",
                        lambda evs, **kw: delayed.append(evs) or len(evs))
    monkeypatch.setattr(sched, "wake_digital_life",
                        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("超限不应重驱")))

    sched._redrive_or_backoff_after_failure("iid-1", "affair-1")
    assert delayed == [due]


def test_no_due_events_is_noop(monkeypatch):
    """无 due：两路都不动（网格照旧兜底）。"""
    from domain.lifecycle import scheduler as sched

    monkeypatch.setattr("domain.lifecycle.events.pop_due_events", lambda limit: [])
    monkeypatch.setattr("domain.lifecycle.events.delay_pending_events",
                        lambda evs, **kw: (_ for _ in ()).throw(AssertionError("无 due 不应退避")))
    monkeypatch.setattr(sched, "wake_digital_life",
                        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("无 due 不应重驱")))

    sched._redrive_or_backoff_after_failure("iid-1", "affair-1")  # 不抛即过


def test_scan_failure_swallowed(monkeypatch):
    """pop_due 自身异常被吞——失败处理绝不反过来炸掉释放路径。"""
    from domain.lifecycle import scheduler as sched

    def _boom(limit):
        raise RuntimeError("db locked")

    monkeypatch.setattr("domain.lifecycle.events.pop_due_events", _boom)
    sched._redrive_or_backoff_after_failure("iid-1", "affair-1")  # 不抛即过
