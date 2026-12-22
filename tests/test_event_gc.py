"""历史事件清扫守护契约（2026-12-05 zhp「清理历史事件」固化）。

不变量：
  - 两代布局全覆盖（apps/<id>/data 与 apps/<def>/services/<sid>/data）
  - 只删「已消费且早于保留窗」；未消费的永不删（删了=丢活）
  - 保留窗 env EVENT_RETENTION_DAYS 可调（天，≥1）
  - 异常逐实例吞掉（清扫是维护任务）
"""
from __future__ import annotations

import sqlite3
from datetime import timedelta
from pathlib import Path

from infrastructure.scheduler.event_gc import (
    discover_state_dbs,
    sweep_app_events,
    sweep_instance_events,
)


def _mk_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # 日期一律相对 now 生成（2026-12-11 修日期炸弹：旧版写死 2026-12-04 当
    # "窗内"，今天正好满 7 天被判过期，断言 1 实际 2——测试自己会随时间烂掉）
    from domain.lifecycle.clock import now_dt

    now = now_dt()
    old = (now - timedelta(days=30)).isoformat(timespec="seconds")
    recent = (now - timedelta(days=2)).isoformat(timespec="seconds")
    ancient = (now - timedelta(days=60)).isoformat(timespec="seconds")
    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE IF NOT EXISTS events ("
        " event_id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " kind TEXT, channel TEXT, payload TEXT,"
        " created_at TEXT, fire_at TEXT, consumed_at TEXT)"
    )
    conn.executemany(
        "INSERT INTO events (kind, channel, payload, created_at, fire_at, consumed_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        [
            # 已消费且远超 7 天窗 → 删
            ("voice", "ch", "{}", old, old, old),
            # 已消费但在窗内 → 留
            ("voice", "ch", "{}", recent, recent, recent),
            # 未消费再老也不删
            ("routine", "ch", "{}", ancient, ancient, None),
        ],
    )
    conn.commit()
    conn.close()


def test_sweep_keeps_unconsumed_and_recent(tmp_path):
    db = tmp_path / "apps" / "iid" / "data" / "state.db"
    _mk_db(db)
    removed = sweep_instance_events(db, retention_days=7)
    assert removed == 1
    conn = sqlite3.connect(str(db))
    from domain.lifecycle.clock import now_dt
    cutoff = (now_dt() - timedelta(days=7)).isoformat(timespec="seconds")
    left = conn.execute(
        "SELECT COUNT(*) FROM events WHERE consumed_at IS NULL OR "
        "consumed_at >= ?",
        (cutoff,),
    ).fetchone()[0]
    total = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    conn.close()
    assert total == 2 and left == 2


def test_discover_covers_two_generation_layouts(tmp_path):
    _mk_db(tmp_path / "apps" / "a" / "data" / "state.db")
    _mk_db(tmp_path / "apps" / "svc" / "services" / "s1" / "data" / "state.db")
    _mk_db(tmp_path / "apps" / "b" / "data" / "other.db")   # 非 state.db 不收
    found = discover_state_dbs(tmp_path / "apps")
    names = sorted(str(p) for p in found)
    assert len(found) == 2 and "services" in names[1]


def test_sweep_app_events_swallows_per_instance_errors(tmp_path, monkeypatch):
    import infrastructure.scheduler.event_gc as eg

    good = tmp_path / "apps" / "good" / "data" / "state.db"
    bad = tmp_path / "apps" / "bad" / "data" / "state.db"
    _mk_db(good)
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text("not a db")

    def _boom(path, days):
        if "bad" in str(path):
            raise sqlite3.DatabaseError("boom")
        return sweep_instance_events(path, days)

    monkeypatch.setattr(eg, "sweep_instance_events", _boom)
    instances, removed = eg.sweep_app_events(tmp_path / "apps")
    assert instances == 1 and removed >= 1


def test_sweep_skips_db_without_events_table(tmp_path, caplog):
    """没有 events 表的库静默跳过——不该每轮抛一张 "no such table" 堆栈进日志。"""
    db = tmp_path / "apps" / "legacy" / "data" / "state.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, body TEXT)")
    conn.execute("INSERT INTO messages (body) VALUES ('keep')")
    conn.commit()
    conn.close()

    with caplog.at_level("WARNING", logger="scheduler.event_gc"):
        assert sweep_instance_events(db, retention_days=7) == 0
    assert caplog.text == ""
