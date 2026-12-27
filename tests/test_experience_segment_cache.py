"""经历流段正文保温行为锁（2026-12-25 zhp 点头「经历流改增量」）。

按段取料（12-23）之后，每次唤醒仍把窗里早已封口的段原样重取一遍（真机库拨回
12-24 20:00 重放：一次取 8,806 行，只有 ~320 行真进上下文）。现在封口段的正文
按段记住，段清单里的 (条数, 首行号, 末行号) 没变就直接用上次的。锁：
  1. 第二次渲染只重取还在长的当前段，输出与第一次逐字相同；
  2. 保温开着 / 关着输出逐字相同（开关只管快慢，不改结果）；
  3. 当前段长了个儿 → 只重取它，新行确实进了输出；
  4. 封口段的行被删 → 戳变 → 重取；
  5. 交出去的行与保温池脱钩（改输出不污染下一次渲染）；
  6. 一轮要保温的量超过上限 → 整轮不保温（不边放边挤）；
  7. 不再进上下文、闲置到点的段自动丢（内存不常驻）；
  8. 挂不上属性的库对象照常渲染，只是不保温；
  9. 保温池一个库一份；行与戳对不上不收。
"""
from __future__ import annotations

import json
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
            created_at REAL, fallback INTEGER DEFAULT 0,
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


def _db(tmp_path, name="state.db") -> SessionDB:
    return SessionDB(tmp_path / name)


def _fill(db: SessionDB, sid: str, *, wakes: int, per_wake: int, age_s: float) -> None:
    """造一场 session：wakes 个段、每段 per_wake 条（时间落在 age_s 之前）。"""
    db.create_session(sid, source="test")
    base = NOW - age_s
    for w in range(wakes):
        db.advance_segment(sid)
        for i in range(per_wake):
            db._conn.execute(
                "INSERT INTO messages (session_id, role, content, timestamp, segment_index) "
                "VALUES (?, ?, ?, ?, ?)",
                (sid, "user" if i % 2 == 0 else "assistant",
                 f"{sid} 段{w} 条{i} " + ("字" * 40), base + w * 600 + i, db._current_segment[sid]),
            )
    db._conn.commit()


def _spy(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int]]:
    """记下 get_segment_messages 每次取了哪个段。"""
    read: list[tuple[str, int]] = []
    real = SessionDB.get_segment_messages

    def wrapped(self, sid, idx):
        read.append((sid, idx))
        return real(self, sid, idx)

    monkeypatch.setattr(SessionDB, "get_segment_messages", wrapped)
    return read


def _no_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(R, "_segment_store", lambda _db: None)


def _canon(out) -> str:
    return json.dumps(out, ensure_ascii=False, sort_keys=True, default=str)


def _scenario(tmp_path) -> SessionDB:
    """fresh（T0 窗内 4 段，第 3 段还在长）+ old（6 小时前 8 段，最新 6 段是折叠原料）。"""
    db = _db(tmp_path)
    _fill(db, "fresh", wakes=4, per_wake=6, age_s=120)
    _fill(db, "old", wakes=8, per_wake=6, age_s=6 * 3600)
    return db


def test_second_render_refetches_only_open_segments(tmp_path, monkeypatch):
    db = _scenario(tmp_path)
    read = _spy(monkeypatch)
    first = R.render_experience_stream(db, "fresh", NOW)
    n_first = len(read)
    read.clear()
    second = R.render_experience_stream(db, "fresh", NOW)
    assert n_first > 2, "首渲染应把进上下文的段都取一遍"
    assert set(read) == {("fresh", 4), ("old", 8)}, f"第二次只该重取两场各自的当前段，实取 {read}"
    assert _canon(first) == _canon(second)
    assert first["raw_messages"]


def test_cache_on_and_off_render_identically(tmp_path, monkeypatch):
    db = _scenario(tmp_path)
    cached = R.render_experience_stream(db, "fresh", NOW)
    _no_cache(monkeypatch)
    plain = R.render_experience_stream(db, "fresh", NOW)
    assert cached["raw_messages"] and _canon(cached) == _canon(plain)


def test_open_segment_growth_refetches_only_it(tmp_path, monkeypatch):
    db = _scenario(tmp_path)
    read = _spy(monkeypatch)
    first = R.render_experience_stream(db, "fresh", NOW)
    read.clear()
    seg = db._current_segment["fresh"]
    base = NOW - 120 + 3 * 600 + 100
    for i in range(3):
        db._conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp, segment_index) "
            "VALUES (?, 'user', ?, ?, ?)",
            ("fresh", f"当前段新来的第{i}句 " + "字" * 40, base + i, seg),
        )
    db._conn.commit()
    second = R.render_experience_stream(db, "fresh", NOW)
    assert set(read) == {("fresh", 4), ("old", 8)}
    _no_cache(monkeypatch)
    plain = R.render_experience_stream(db, "fresh", NOW)
    assert _canon(second) == _canon(plain), "长了个儿的当前段必须重取"
    assert _canon(second) != _canon(first), "新行要真的进输出"


def test_rows_deleted_from_closed_segment_refetch_it(tmp_path, monkeypatch):
    db = _scenario(tmp_path)
    read = _spy(monkeypatch)
    first = R.render_experience_stream(db, "fresh", NOW)
    read.clear()
    db._conn.execute(
        "DELETE FROM messages WHERE id = (SELECT MIN(id) FROM messages "
        "WHERE session_id = 'fresh' AND segment_index = 2)"
    )
    db._conn.commit()
    second = R.render_experience_stream(db, "fresh", NOW)
    assert ("fresh", 2) in read, "封口段的行被删了，戳变，必须重取"
    _no_cache(monkeypatch)
    plain = R.render_experience_stream(db, "fresh", NOW)
    assert _canon(second) == _canon(plain)
    assert _canon(second) != _canon(first)


def test_output_rows_are_detached_from_the_cache(tmp_path, monkeypatch):
    db = _scenario(tmp_path)
    db._conn.execute(
        "INSERT INTO messages (session_id, role, content, tool_calls, timestamp, segment_index) "
        "VALUES (?, 'assistant', '', ?, ?, ?)",
        ("fresh", json.dumps([{"id": "call_c1", "type": "function",
                               "function": {"name": "lookup", "arguments": "{\"q\": 1}"}}]),
         NOW - 120 + 600 + 50, 2),
    )
    db._conn.execute(
        "INSERT INTO messages (session_id, role, content, tool_call_id, tool_name, timestamp, "
        "segment_index) VALUES (?, 'tool', '查询结果', 'call_c1', 'lookup', ?, ?)",
        ("fresh", NOW - 120 + 600 + 50.5, 2),
    )
    db._conn.commit()
    first = R.render_experience_stream(db, "fresh", NOW)
    with_calls = [m for m in first["raw_messages"] if isinstance(m, dict) and m.get("tool_calls")]
    assert with_calls, "输出里应有一条带 tool_calls 的话（封口段 1 里那条）"
    with_calls[0]["tool_calls"][0]["function"]["name"] = "hacked"       # 就地改嵌套结构
    with_calls[0]["tool_calls"].append({"id": "extra"})
    with_calls[0]["content"] = "hacked"
    second = R.render_experience_stream(db, "fresh", NOW)
    _no_cache(monkeypatch)
    plain = R.render_experience_stream(db, "fresh", NOW)
    assert _canon(second) == _canon(plain), "改过的输出不许漏回保温池"
    assert "hacked" not in _canon(second)


def test_render_over_cap_skips_cache_instead_of_thrashing(tmp_path, monkeypatch):
    db = _scenario(tmp_path)
    read = _spy(monkeypatch)
    monkeypatch.setattr(R, "SEGMENT_CACHE_MAX_ROWS", 10)      # 封口段共 9 段 × 6 行，超了
    first = R.render_experience_stream(db, "fresh", NOW)
    n_first = len(read)
    read.clear()
    second = R.render_experience_stream(db, "fresh", NOW)
    assert db._experience_segment_store.rows_cached() == 0, "超量的一轮不保温"
    assert len(read) == n_first, "不保温就老老实实每段都取，别边放边挤"
    assert _canon(first) == _canon(second)
    monkeypatch.setattr(R, "SEGMENT_CACHE_MAX_ROWS", 100000)
    read.clear()
    R.render_experience_stream(db, "fresh", NOW)
    read.clear()
    R.render_experience_stream(db, "fresh", NOW)
    assert db._experience_segment_store.rows_cached() > 0
    assert set(read) == {("fresh", 4), ("old", 8)}, "上限放开后下一轮就该命中"


def test_idle_segments_are_dropped(tmp_path, monkeypatch):
    class _Clock:
        t = 100.0

        @classmethod
        def monotonic(cls) -> float:
            return cls.t

    monkeypatch.setattr(R, "time", _Clock)
    db = _scenario(tmp_path)
    _fill(db, "gone", wakes=3, per_wake=6, age_s=300)
    R.render_experience_stream(db, "fresh", NOW)
    store = db._experience_segment_store
    rows_before = store.rows_cached()
    assert rows_before > 0
    # gone 整场挪到 10 小时前：不进上下文，也挤不进「最新 6 条折叠」（old 的 8 段都比它新）
    db._conn.execute("UPDATE messages SET timestamp = timestamp - 36000 WHERE session_id = 'gone'")
    db._conn.commit()
    _Clock.t += R.SEGMENT_CACHE_IDLE_S + 1
    R.render_experience_stream(db, "fresh", NOW)
    assert store.rows_cached() == rows_before - 12, "gone 的两个封口段（各 6 行）闲置到点，应被丢掉"


def test_db_object_without_attrs_renders_without_cache(tmp_path, monkeypatch):
    class _Slotted:
        __slots__ = ("_inner",)

        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

    db = _scenario(tmp_path)
    proxy = _Slotted(db)
    read = _spy(monkeypatch)
    a = R.render_experience_stream(proxy, "fresh", NOW)
    n_a = len(read)
    read.clear()
    b = R.render_experience_stream(proxy, "fresh", NOW)
    assert n_a > 2 and len(read) == n_a, "挂不上保温池的库对象每次都重取"
    _no_cache(monkeypatch)
    plain = R.render_experience_stream(db, "fresh", NOW)
    assert _canon(a) == _canon(b) == _canon(plain)


def test_store_is_per_db_and_rejects_mismatched_rows(tmp_path, monkeypatch):
    st = R._SegmentStore()
    rows = [{"id": 5, "content": "甲"}, {"id": 9, "content": "乙"}]
    assert st.put(("s", 1), (2, 5, 9), rows, 1.0) is True
    assert [r["id"] for r in st.get(("s", 1), (2, 5, 9), 2.0)] == [5, 9]
    assert st.get(("s", 1), (3, 5, 9), 2.0) is None, "条数变了就不是同一段"
    assert st.put(("s", 2), (2, 5, 10), rows, 1.0) is False, "末行号对不上不收"
    assert st.put(("s", 2), (3, 5, 9), rows, 1.0) is False, "条数对不上不收"
    assert st.put(("s", 2), (2, 5, 9), [{"content": "没有行号"}] * 2, 1.0) is False
    assert st.rows_cached() == 2

    # 一个库一份：另一个库对象即使内容一样也要自己取
    db1 = _scenario(tmp_path)
    db2 = _db(tmp_path, "state2.db")
    _fill(db2, "fresh", wakes=4, per_wake=6, age_s=120)
    _fill(db2, "old", wakes=8, per_wake=6, age_s=6 * 3600)
    read = _spy(monkeypatch)
    R.render_experience_stream(db1, "fresh", NOW)
    R.render_experience_stream(db1, "fresh", NOW)
    read.clear()
    R.render_experience_stream(db2, "fresh", NOW)
    assert ("fresh", 1) in read and ("fresh", 2) in read, "另一个库是冷的，封口段也要取"
