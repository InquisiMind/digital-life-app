"""经历流按段取料行为锁（2026-12-23 zhp「组装 0.5 秒以内都不可接受」）。

以前每醒都「列出窗内 session → 每场全量拉正文」（真机 36h = 26 场 / 1.7 万条，
离线 95ms，真机随负载 130~460ms），而绝大多数段只折成一句话。现在先查段清单，
只取**要进上下文**的段正文（T0 窗内 + 最新 ≤6 条折叠段 + 巨石段）。锁：
  1. 渲染结果与旧路径**逐字相同**（同段、同预算）；
  2. 只读该读的段（全量路径读 1.7 万行，选择性路径读几百行）；
  3. 巨石段仍被虚拟切段（单段跨时长 + wake_signal 锚点）；
  4. 取料失败退回旧全量路径（never-throw 兜底）。
"""
from __future__ import annotations

import sqlite3
import time

import pytest

from domain.memory.memory.experience import renderer as R
from infrastructure.ai.session_db import SessionDB


@pytest.fixture(autouse=True)
def _no_thought(monkeypatch: pytest.MonkeyPatch):
    from domain.memory.memory.consciousness import runtime as consciousness

    monkeypatch.setattr(consciousness, "read_last_thought", lambda: "")


@pytest.fixture(autouse=True)
def _layers_db(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """memory_layers（段叙事/slot/day）指向临时空库。"""
    from domain.memory.memory.summaries import consolidation_runtime as cons

    db_path = tmp_path / "memory_layers.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS memory_layers (
            id INTEGER PRIMARY KEY, layer TEXT NOT NULL, period TEXT NOT NULL,
            digest TEXT NOT NULL, llm_summary TEXT, tool_summary TEXT,
            start_time REAL, end_time REAL, parent_ids TEXT,
            created_at REAL NOT NULL, fallback INTEGER DEFAULT 0,
            UNIQUE(layer, period));
    """)
    conn.commit()
    conn.close()

    def _open():
        c = sqlite3.connect(str(db_path))
        c.row_factory = sqlite3.Row
        return c

    monkeypatch.setattr(cons, "_get_db", _open)
    monkeypatch.setattr(cons, "load_segment_narrative", lambda sid, idx: None)
    return db_path


NOW = time.time()


def _db(tmp_path) -> SessionDB:
    return SessionDB(tmp_path / "state.db")


def _fill(db: SessionDB, sid: str, *, wakes: int, per_wake: int, age_s: float,
          rest_text: str = "") -> None:
    """造一场 session：wakes 个段、每段 per_wake 条（时间落在 age_s 之前）。"""
    db.create_session(sid, source="test")
    base = NOW - age_s
    for w in range(wakes):
        db.advance_segment(sid)
        for i in range(per_wake):
            ts = base + w * 600 + i
            db._conn.execute(
                "INSERT INTO messages (session_id, role, content, timestamp, segment_index) "
                "VALUES (?, ?, ?, ?, ?)",
                (sid, "user" if i % 2 == 0 else "assistant",
                 f"{sid} 段{w} 条{i} " + ("字" * 40), ts, db._current_segment[sid]),
            )
        if rest_text:
            db._conn.execute(
                "INSERT INTO messages (session_id, role, content, tool_name, timestamp, segment_index) "
                "VALUES (?, 'tool', ?, 'rest', ?, ?)",
                (sid, '{"mental_context": "%s 段%d"}' % (rest_text, w),
                 base + w * 600 + per_wake, db._current_segment[sid]),
            )
    db._conn.commit()


def _out(db, sid, collector=None):
    orig = R._collect_segments
    if collector is not None:
        R._collect_segments = collector
    try:
        return R.render_experience_stream(db, sid, NOW)
    finally:
        R._collect_segments = orig


def test_selective_matches_full_render_verbatim(tmp_path):
    """结果逐字相同：同一批段、同一套预算，只是不再读无关段的正文。"""
    db = _db(tmp_path)
    _fill(db, "old-a", wakes=8, per_wake=6, age_s=6 * 3600, rest_text="甲")
    _fill(db, "old-b", wakes=5, per_wake=5, age_s=3 * 3600, rest_text="乙")
    _fill(db, "fresh", wakes=2, per_wake=4, age_s=120, rest_text="丙")
    _fill(db, "ancient", wakes=4, per_wake=4, age_s=60 * 3600)   # 窗外：不参与
    sel = _out(db, "fresh")
    full = _out(db, "fresh", collector=R._collect_segments_full)
    assert sel["raw_messages"] == full["raw_messages"]
    assert sel["sys_blocks"] == full["sys_blocks"]
    assert sel["raw_messages"], "新段的原文必须还在"


def test_selective_reads_only_segments_in_context(tmp_path, monkeypatch):
    """只读该读的段：T0 窗内的段 + 最新 ≤6 条折叠段，其余整段不碰正文。"""
    db = _db(tmp_path)
    _fill(db, "many", wakes=40, per_wake=5, age_s=20 * 3600, rest_text="多")
    _fill(db, "fresh", wakes=1, per_wake=3, age_s=60)
    read: list[tuple[str, int]] = []
    real = SessionDB.get_segment_messages

    def spy(self, sid, idx):
        read.append((sid, idx))
        return real(self, sid, idx)

    monkeypatch.setattr(SessionDB, "get_segment_messages", spy)
    R.render_experience_stream(db, "fresh", NOW)
    assert len(read) <= R.T1_MAX_ITEMS + 4, f"读了 {len(read)} 段（应只读进上下文的十几段）"
    assert all(sid in ("fresh", "many") for sid, _ in read)


def test_monolith_segment_still_virtually_split(tmp_path):
    """巨石段防御还在：单段、>12 条、跨 >30 分钟 → 按 wake_signal/间隙虚拟切段。"""
    db = _db(tmp_path)
    db.create_session("mono", source="test")
    db.advance_segment("mono")
    base = NOW - 5 * 3600
    for k in range(4):                       # 4 个子块（每块 8 条、块间 gap 20 分钟）
        for i in range(8):
            ts = base + k * 1200 + i
            db._conn.execute(
                "INSERT INTO messages (session_id, role, content, timestamp, segment_index) "
                "VALUES (?, 'user', ?, ?, ?)",
                ("mono", f"巨石块{k}条{i}", ts, db._current_segment["mono"]),
            )
    db._conn.commit()
    segs = R._collect_segments(db, "mono", NOW)
    assert len(segs) > 1, "巨石段没有被切段"
    out = _out(db, "mono")
    full = _out(db, "mono", collector=R._collect_segments_full)
    assert out["sys_blocks"] == full["sys_blocks"]


def test_falls_back_to_full_when_segment_api_missing(tmp_path, monkeypatch):
    """取料接口不可用（老库/假库）→ 退回旧全量路径，渲染照常出结果。"""
    db = _db(tmp_path)
    _fill(db, "s", wakes=2, per_wake=4, age_s=120, rest_text="退")
    _fill(db, "old", wakes=3, per_wake=6, age_s=6 * 3600, rest_text="旧")
    monkeypatch.setattr(SessionDB, "get_segment_messages",
                        lambda self, sid, idx: (_ for _ in ()).throw(RuntimeError("no api")))
    out = _out(db, "s")
    full = _out(db, "s", collector=R._collect_segments_full)
    assert out["raw_messages"], "兜底路径也得渲染出原文"
    assert out["raw_messages"] == full["raw_messages"]
    assert out["sys_blocks"] == full["sys_blocks"] and out["sys_blocks"]
