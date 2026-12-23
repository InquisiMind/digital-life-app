"""task_skill 按需注入改制锁形（2026-12-03 zhp：方法论全文不每 wake 平摊）。

改制终态：T0 独立指针块退役，skill 名并入待办块（进行中条目行内一笔带过）；
方法论全文挂 todo start 返回与 task_skill 工具（开工那一刻才是生效时刻）。
"""
import json

import pytest

from domain.todos import crud


@pytest.fixture(autouse=True)
def _real_face():
    from interfaces.tools import ensure_loaded
    ensure_loaded()
    yield


def test_skill_name_resolves_from_real_mapping():
    """research → todo_execution（真实 task_types.yaml，note 暂用不拦）。"""
    assert crud.skill_name_for_task_type("research") == "todo_execution"
    assert crud.skill_name_for_task_type("") == ""
    assert crud.skill_name_for_task_type("no_such_type") == ""


def test_board_row_carries_skill_name(tmp_path, monkeypatch):
    """待办块进行中条目行内一笔带过方法论名（独立 T0 块已退役）。"""
    import sqlite3
    from datetime import datetime, timezone
    db_path = tmp_path / "todos.db"
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE todos (
            id TEXT PRIMARY KEY, title TEXT, description TEXT,
            acceptance_criteria TEXT DEFAULT '', status TEXT DEFAULT 'idea',
            priority TEXT DEFAULT 'medium', deadline TEXT, tags TEXT DEFAULT '[]',
            project_id TEXT DEFAULT '', assignee_instance TEXT DEFAULT '',
            assignee_kind TEXT DEFAULT '', parent_id TEXT DEFAULT '',
            linked_deliverable_id TEXT, type TEXT DEFAULT '',
            has_workspace INTEGER DEFAULT 0, source TEXT DEFAULT 'personal',
            origin_instance TEXT DEFAULT '', created_at TEXT, updated_at TEXT
        );
        CREATE TABLE todo_plans (
            id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, content TEXT,
            deadline TEXT, status TEXT DEFAULT 'pending',
            order_num INTEGER DEFAULT 0, created_at TEXT, completed_at TEXT
        );
        CREATE TABLE todo_notes (
            id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, content TEXT,
            created_at TEXT
        );
        CREATE TABLE todo_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, session_id TEXT,
            digest TEXT, started_at TEXT, ended_at TEXT
        );
        CREATE TABLE todo_triggers (
            id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT,
            assignee TEXT DEFAULT '', content TEXT,
            trigger_type TEXT DEFAULT 'time', due_at TEXT,
            trigger_condition TEXT DEFAULT '', status TEXT DEFAULT 'pending',
            assignee_text TEXT DEFAULT '', note TEXT DEFAULT '',
            created_at TEXT, updated_at TEXT
        );
    """)
    conn.execute(
        "INSERT INTO todos (id, title, description, status, type, "
        "assignee_instance, created_at, updated_at) "
        "VALUES ('t1', '每日 AI 技术报', '早报调研', 'in_progress', 'research', "
        "'alpha', '2026-12-01T00:00:00+00:00', '2026-12-02T00:00:00+00:00')")
    conn.commit()
    conn.close()

    def _fake_get_db():
        c = sqlite3.connect(str(db_path))
        c.row_factory = sqlite3.Row
        return c

    import domain.todos._infra as infra
    import domain.todos.board as board
    monkeypatch.setattr(infra, "get_db", _fake_get_db)
    monkeypatch.setattr(board, "get_db", _fake_get_db)

    from domain.todos.board import render_my_board
    now = datetime(2026, 12, 3, 10, 0, 0, tzinfo=timezone.utc)
    text = render_my_board("alpha", now)
    assert "方法论:todo_execution" in text
    assert "每日 AI 技术报" in text
    # 详情/标准/笔记全文不再进面板
    assert "💭" not in text
    assert "✅" not in text


def _skill_task_cmd():
    """2026-12-23 task_skill 工具转 dl-cap skill-task CLI——同一逻辑测 CLI 函数。"""
    from domain.capability.cli import cmd_skill_task

    return cmd_skill_task


def test_task_skill_tool_returns_methodology(monkeypatch, capsys):
    import domain.todos as dt
    monkeypatch.setattr(dt, "list_tasks", lambda status_filter=None, **kw: (
        [{"title": "技术报", "type": "research", "status": "in_progress"}]))
    monkeypatch.setattr(dt, "resolve_skill_for_task_type",
                        lambda t: "## 研究方法论\n先立产出标准。")
    import argparse

    rc = _skill_task_cmd()(argparse.Namespace(todo_id=""))
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["ok"] is True
    assert "先立产出标准" in out["methodology"]


def test_task_skill_tool_by_todo_id(monkeypatch, capsys):
    import domain.todos as dt
    monkeypatch.setattr(dt, "get_task",
                        lambda tid: {"type": "development"} if tid == "t1" else None)
    monkeypatch.setattr(dt, "resolve_skill_for_task_type", lambda t: "开发方法论占位")
    import argparse

    rc = _skill_task_cmd()(argparse.Namespace(todo_id="t1"))
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["ok"] is True and "开发方法论" in out["methodology"]
    _skill_task_cmd()(argparse.Namespace(todo_id="nope"))
    miss = json.loads(capsys.readouterr().out)
    assert miss["ok"] is False


def test_todo_start_returns_methodology(monkeypatch, tmp_path):
    """开工时刻注入：todo start 返回带 methodology 全文。"""
    import domain.todos.tools as tt
    monkeypatch.setattr(tt, "get_task",
                        lambda tid: {"id": "t1", "title": "活", "type": "research"}
                        if tid == "t1" else None)
    monkeypatch.setattr(tt, "update_task",
                        lambda tid, **kw: {"ok": True})
    monkeypatch.setattr(tt, "list_tasks", lambda *a, **kw: [])
    import domain.todos as dt
    monkeypatch.setattr(dt, "resolve_skill_for_task_type", lambda t: "开工方法论全文")
    from interfaces.tools.registry import registry as _reg
    out = json.loads(_reg._tools["todo"].handler({"action": "start", "todo_id": "t1"}))
    assert out["ok"] is True
    assert out["methodology"] == "开工方法论全文"
