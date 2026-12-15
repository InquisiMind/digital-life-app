"""执行过程会话明细接口（GET /sessions/{id}/full）存档路径的字段回归。

2026-12-11 zhp「执行过程看不到思考」：会话存档一落盘，接口改读存档 JSON，
逐行归一化时漏带 assistant 行的 reasoning——DB 回落路径（session_detail）有、
存档路径没有。执行过程抽屉的「思考」行只认 m.reasoning，于是存档会话整段
没有思考，只有存档尚未写出的在飞会话才看得到。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


def _full(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, archive: dict) -> dict:
    """存档已落盘时调一次 /full；落到 DB 回落路径即判失败（测的是存档路径）。"""
    from application.api import employee_console_routes as routes

    employee_id = "emp-1"
    sessions_dir = tmp_path / "apps" / employee_id / "data" / "sessions"
    sessions_dir.mkdir(parents=True)
    (sessions_dir / "sess-1.json").write_text(json.dumps(archive), encoding="utf-8")
    monkeypatch.setattr(routes, "ROOT_DIR", tmp_path)

    def _no_fallback(session_id: str):
        raise AssertionError("存档存在时不应回落 DB")

    service = SimpleNamespace(sessions=SimpleNamespace(session_detail=_no_fallback))
    request = SimpleNamespace(match_info={"session_id": "sess-1", "employee_id": employee_id})
    response = asyncio.run(
        routes.EmployeeConsoleAPIService._handle_console_session_full(service, request)
    )
    return json.loads(response.text)


def test_archive_path_carries_assistant_reasoning(tmp_path, monkeypatch):
    archive = {"messages": [
        {"role": "user", "content": "在吗", "timestamp": 1796966950.5},
        {"role": "assistant", "content": None, "reasoning": "先看一下上下文\n再决定",
         "tool_calls": [{"id": "c1", "type": "function",
                         "function": {"name": "terminal", "arguments": "{}"}}],
         "timestamp": 1796966951.18},
        {"role": "tool", "tool_call_id": "c1", "name": "terminal",
         "content": "ok", "timestamp": 1796966952.0},
        {"role": "assistant", "content": "在的", "reasoning": "", "tool_calls": [],
         "timestamp": 1796966953.2},
    ]}

    payload = _full(tmp_path, monkeypatch, archive)

    assert payload["session_id"] == "sess-1"
    rows = payload["messages"]
    assert [r["role"] for r in rows] == ["user", "assistant", "tool", "assistant"]
    # 思考字段：有的原样带出，没有的不造空串（与存档行同形）
    assert rows[1]["reasoning"] == "先看一下上下文\n再决定"
    assert "reasoning" not in rows[2]
    assert "reasoning" not in rows[3]


def test_archive_path_keeps_existing_fields(tmp_path, monkeypatch):
    calls = [{"id": "c1", "type": "function", "function": {"name": "rest", "arguments": "{}"}}]
    archive = {"messages": [
        {"role": "assistant", "content": "好", "reasoning": "想一想",
         "tool_calls": calls, "timestamp": 1796966951.18},
        {"role": "tool", "tool_call_id": "c1", "name": "rest",
         "content": "__l4_block__{}", "timestamp": 1796966952.0},
    ]}

    rows = _full(tmp_path, monkeypatch, archive)["messages"]

    assert rows[0]["content"] == "好"
    assert rows[0]["ts"] == pytest.approx(1796966951.18)
    assert rows[0]["tool_calls"] == calls
    assert rows[0]["reasoning"] == "想一想"
    assert rows[1]["tool_call_id"] == "c1"
    assert rows[1]["tool_name"] == "rest"
    assert "reasoning" not in rows[1]
