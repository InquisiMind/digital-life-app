"""成员运行态标签测试——防「PM 把睡死判成正在干」（2026-12-23 实案）。

背景：12-23 v2 项目里，方案细化分析师拿着 T4 in_progress 干了十分钟平台核查，
然后 `rest(silent=true, wake_at=null)` 睡死；PM 读到的待办看板上只有
「[in_progress] T4 — 方案细化分析师」，判成「他正在执行」，把看门狗预警记成
误报。根子是信息不全：看板只列「谁有什么活」，不列「他现在动没动」。

本测试锁三件事：
  1. 有活 + 不在干活 + 没闹钟 → 标出来（不是「待命」）
  2. 有活 + 睡了但有闹钟 → 显示醒来的时间（不算异常）
  3. 没活 + 没闹钟 → 干净「待命」（不冤枉等客户答复的卡点）
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _patch_status(monkeypatch, table: dict):
    import business.consulting.status as status_mod

    monkeypatch.setattr(
        status_mod, "service_runtime_status",
        lambda sid: table.get(sid, {"state": "idle", "detail": ""}))
    return status_mod


def test_busy_without_alarm_is_flagged(monkeypatch):
    _patch_status(monkeypatch, {"svc-a": {"state": "idle", "detail": "待命"}})
    import business.consulting.team_context as tc

    monkeypatch.setattr(tc, "_has_future_alarm", lambda sid: False)
    labels = tc.member_state_labels(["svc-a"], busy_ids={"svc-a"})
    assert "没设闹钟" in labels["svc-a"], labels


def test_busy_with_alarm_is_not_flagged(monkeypatch):
    _patch_status(monkeypatch, {"svc-a": {"state": "idle", "detail": "待命"}})
    import business.consulting.team_context as tc

    monkeypatch.setattr(tc, "_has_future_alarm", lambda sid: True)
    labels = tc.member_state_labels(["svc-a"], busy_ids={"svc-a"})
    assert "没设闹钟" not in labels["svc-a"], labels
    assert "有闹钟" in labels["svc-a"], labels


def test_resting_shows_wake_time(monkeypatch):
    _patch_status(monkeypatch, {
        "svc-a": {"state": "resting", "detail": "休息至 19:40·T1 等回件"}})
    import business.consulting.team_context as tc

    monkeypatch.setattr(tc, "_has_future_alarm", lambda sid: True)
    labels = tc.member_state_labels(["svc-a"], busy_ids={"svc-a"})
    assert "19:40" in labels["svc-a"], labels
    assert "没设闹钟" not in labels["svc-a"], labels


def test_idle_without_work_is_plain_idle(monkeypatch):
    """等客户答复的卡点：手上可能有 in_progress 但本来就没闹钟——

    这里守的是口径边界：只有 busy_ids 里的才标「没设闹钟」，普通空闲不打扰。
    """
    _patch_status(monkeypatch, {"svc-a": {"state": "idle", "detail": "待命"}})
    import business.consulting.team_context as tc

    monkeypatch.setattr(tc, "_has_future_alarm", lambda sid: False)
    labels = tc.member_state_labels(["svc-a"], busy_ids=set())
    assert labels["svc-a"] == "待命", labels


def test_working_is_reported(monkeypatch):
    _patch_status(monkeypatch, {
        "svc-a": {"state": "working", "detail": "生成中 · 0:07"}})
    import business.consulting.team_context as tc

    labels = tc.member_state_labels(["svc-a"], busy_ids={"svc-a"})
    assert "生成中" in labels["svc-a"], labels
