"""告警中心测试（2026-12-08 zhp：故障必须告出来——壳告警条数据面）。

覆盖：上报→聚合（同 kind 合并计数/取最新消息）、保留窗口、硬顶剪枝、
预算闸拒绝联动上报（拦了必须告出来的闭环）。
"""
from __future__ import annotations

import sqlite3
import time

import pytest


@pytest.fixture
def alert_db(tmp_path, monkeypatch):
    from infrastructure.observability import alerts
    db = tmp_path / "alerts.db"
    monkeypatch.setattr(alerts, "_db_path", lambda: db)
    return alerts


def test_report_and_recent_aggregates(alert_db):
    alert_db.report_alert("tts_failed", "合成炸了", "iid-1")
    time.sleep(0.01)
    alert_db.report_alert("tts_failed", "又炸了", "iid-1")
    time.sleep(0.01)
    alert_db.report_alert("budget_exhausted", "50.4M/50M", "iid-2")
    out = alert_db.recent_alerts(max_age_s=3600)
    kinds = {a["kind"]: a for a in out}
    assert kinds["tts_failed"]["count"] == 2
    assert kinds["tts_failed"]["last_message"] == "又炸了"
    assert kinds["budget_exhausted"]["count"] == 1
    assert out[0]["kind"] == "budget_exhausted"   # 按最近发生倒序


def test_hard_cap_prune(alert_db, monkeypatch):
    monkeypatch.setattr(alert_db, "_MAX_ROWS", 5)
    for i in range(8):
        alert_db.report_alert("llm_call_failed", f"m{i}")
    rows = alert_db.recent_alerts(max_age_s=3600)
    assert rows[0]["count"] == 5   # 硬顶剪枝：只留最近 5 条


def test_rows_outside_window_hidden(alert_db):
    alert_db.report_alert("asr_broken", "旧的")
    conn = sqlite3.connect(str(alert_db._db_path()))
    conn.execute("UPDATE alerts SET ts = ?", (time.time() - 7200,))
    conn.commit()
    conn.close()
    assert alert_db.recent_alerts(max_age_s=3600) == []
    assert alert_db.recent_alerts(max_age_s=10800)[0]["count"] == 1


def test_budget_refusal_reports_alert(alert_db, monkeypatch):
    """闸拒绝必须告出来（12-08 事故闭环：拒绝只写日志=人看不见）。"""
    from infrastructure.budget.budget_gate import BudgetState, should_allow_wake
    fake = BudgetState(
        hour_used=100_000, hour_limit=50_000,
        day_used=600_000_000, day_limit=500_000_000,
        hour_resets_at="x", day_resets_at="2026-12-09T00:00",
    )
    monkeypatch.setattr(
        "infrastructure.budget.budget_gate.get_budget_state",
        lambda instance_id="": fake)
    ok, reason, _ = should_allow_wake("timer", "iid-x")
    assert ok is False
    out = alert_db.recent_alerts(max_age_s=3600)
    assert out and out[0]["kind"] == "budget_exhausted"
    assert out[0]["instance_id"] == "iid-x"


def test_budget_bypass_does_not_report(alert_db, monkeypatch):
    """高优先级穿透不产生告警（放行不是拦截，无故障可言）。"""
    from infrastructure.budget.budget_gate import BudgetState, should_allow_wake
    fake = BudgetState(
        hour_used=100_000, hour_limit=50_000,
        day_used=600_000_000, day_limit=500_000_000,
        hour_resets_at="x", day_resets_at="x",
    )
    monkeypatch.setattr(
        "infrastructure.budget.budget_gate.get_budget_state",
        lambda instance_id="": fake)
    ok, _, _ = should_allow_wake("message", "iid-x")
    assert ok is True
    assert alert_db.recent_alerts(max_age_s=3600) == []


def test_test_run_never_writes_the_real_ledger(tmp_path, monkeypatch):
    """在真机数据根里跑测试（cwd = 真机根）时，假实例的告警不许进真实账本
    （2026-12-18 17:26：值守三类 16 条上了真机的告警条）。pytest 跑测试时
    自带 PYTEST_CURRENT_TEST，没指定 L4_HOME 就落临时目录。"""
    import os
    import sqlite3
    import tempfile
    from pathlib import Path

    from infrastructure.observability import alerts
    monkeypatch.delenv("L4_HOME", raising=False)
    monkeypatch.chdir(tmp_path)                       # 冒充「工作目录 = 数据根」
    assert os.environ.get("PYTEST_CURRENT_TEST")      # 这条测试本身就在 pytest 里
    assert not (tmp_path / "data" / "alerts.db").exists()

    kind = "tts_failed_from_test_run"
    alerts.report_alert(kind, "测试里造的告警", "iid-x")
    assert not (tmp_path / "data").exists()           # 工作目录下没被写
    out = [a for a in alerts.recent_alerts(max_age_s=60) if a["kind"] == kind]
    assert out and out[0]["instance_id"] == "iid-x"   # 落在临时账本里，读得到

    conn = sqlite3.connect(str(alerts._db_path()))
    conn.execute("DELETE FROM alerts WHERE kind = ?", (kind,))
    conn.commit()
    conn.close()
    assert alerts._db_path().is_relative_to(Path(tempfile.gettempdir()))


def test_ledger_location_outside_tests(tmp_path, monkeypatch):
    """不在测试里（或测试里指定了位置）时，账本位置和以前一样：
    L4_HOME 优先，其次工作目录。"""
    from infrastructure.observability import alerts
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("L4_HOME", raising=False)
    monkeypatch.chdir(tmp_path)
    assert alerts._db_path() == tmp_path / "data" / "alerts.db"
    monkeypatch.setenv("L4_HOME", str(tmp_path / "home"))
    assert alerts._db_path() == tmp_path / "home" / "data" / "alerts.db"
