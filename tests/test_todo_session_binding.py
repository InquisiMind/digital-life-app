"""session↔todo 绑定必须按实例过滤（2026-12-28 真机数据实锤）。

病理：global_todos.db 全实例共享，on_session_end 取「全局最新 in_progress」
没有 assignee_instance 过滤——小满的 routine session tx_routine_1228_1003_500227
被绑到小力（d77b628f）的 14faa4fd，只因绑定那一刻它是全局最新的 in_progress。
execution_context 的 past_progress（最近 3 条 digest）由此读到别的实例/别的
任务的会话摘要，「上次干到哪」失真。

口径：绑定范围=assignee 是我，或 origin 是我（我创建派给他人的监管账仍可绑）。
"""
from __future__ import annotations

import sqlite3

import pytest

@pytest.fixture
def todos_env(tmp_path, monkeypatch):
    """隔离的 global_todos 夹具：todos + todo_sessions 两表，实例上下文可注入。"""
    import domain.todos._infra as infra
    import domain.todos.session_tracking as st

    db_path = tmp_path / "global_todos.db"
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS todos (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'idea',
            assignee_instance TEXT DEFAULT '',
            origin_instance TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS todo_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL,
            session_id TEXT,
            digest TEXT,
            started_at TEXT NOT NULL,
            ended_at TEXT
        );
    """)

    def _seed(tid, *, assignee, origin="", updated="2026-12-28T09:00:00"):
        conn.execute(
            "INSERT INTO todos (id, title, status, assignee_instance, origin_instance, created_at, updated_at) "
            "VALUES (?, ?, 'in_progress', ?, ?, ?, ?)",
            (tid, f"task-{tid}", assignee, origin, "2026-12-28T08:00:00", updated),
        )
        conn.commit()

    state = {"seed": _seed, "conn": conn}
    conn.commit()

    def _fake_get_db():
        c = sqlite3.connect(str(db_path))
        c.row_factory = sqlite3.Row
        return c

    monkeypatch.setattr(infra, "get_db", _fake_get_db)
    monkeypatch.setattr(st, "get_db", _fake_get_db)

    yield state
    conn.close()


def test_binds_my_todo_not_global_latest(todos_env, monkeypatch):
    """别家实例的 in_progress 更晚更新，也不能绑走我的 session。"""
    todos_env["seed"]("mine", assignee="inst-a", updated="2026-12-28T09:00:00")
    todos_env["seed"]("theirs", assignee="inst-b", updated="2026-12-28T11:00:00")
    monkeypatch.setattr("infrastructure.config.get_app_instance_id",
                        lambda instance_id=None: "inst-a")

    from domain.todos import session_tracking as st
    st.on_session_end("sess-1", "digest")

    rows = todos_env["conn"].execute("SELECT task_id FROM todo_sessions").fetchall()
    assert [r[0] for r in rows] == ["mine"]


def test_binds_todo_i_created_for_others(todos_env, monkeypatch):
    """我创建、派给他人的监管账（origin=me）仍可被我的 session 绑定；
    即使别家实例有更新的 in_progress（老代码会绑走它）。"""
    todos_env["seed"]("delegated", assignee="inst-b", origin="inst-a",
                      updated="2026-12-28T11:00:00")
    todos_env["seed"]("theirs", assignee="inst-b", updated="2026-12-28T11:30:00")
    monkeypatch.setattr("infrastructure.config.get_app_instance_id",
                        lambda instance_id=None: "inst-a")

    from domain.todos import session_tracking as st
    st.on_session_end("sess-1", "digest")

    rows = todos_env["conn"].execute("SELECT task_id FROM todo_sessions").fetchall()
    assert [r[0] for r in rows] == ["delegated"]


def test_binds_nothing_when_all_todos_are_other_instances(todos_env, monkeypatch):
    """本实例没有任何可绑账 → 不绑（宁缺勿错，跨实例噪音正是本次病灶）。"""
    todos_env["seed"]("theirs", assignee="inst-b", updated="2026-12-28T11:00:00")
    monkeypatch.setattr("infrastructure.config.get_app_instance_id",
                        lambda instance_id=None: "inst-a")

    from domain.todos import session_tracking as st
    st.on_session_end("sess-1", "digest")

    rows = todos_env["conn"].execute("SELECT task_id FROM todo_sessions").fetchall()
    assert rows == []
