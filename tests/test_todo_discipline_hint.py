"""账本纪律提示契约（2026-12-01 zhp 任务2：todo 工具结果尾部动态提醒）。

数据依据（真库 93 条）：整月 in_progress=0——活全在 planned→done 直通，
中间态从不上账，唤醒一断在飞的活就丢。业界对齐（Claude Code TodoWrite）：
任意时刻恰好一个 in_progress。提示随每次成功的 todo 工具结果带出，纪律
在线时静默（不扰）。
"""
from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from interfaces.tools.registry import ToolRegistry


def _registry() -> ToolRegistry:
    reg = ToolRegistry()
    from domain.todos.tools import register_task_tools

    register_task_tools(registry=reg)
    return reg


def _tasks(*statuses: str) -> list[dict]:
    return [
        {"id": str(i), "title": f"任务{i}", "status": s}
        for i, s in enumerate(statuses)
    ]


def test_zero_in_progress_with_planned_hints_start():
    reg = _registry()
    with patch("domain.todos.tools.list_tasks",
               return_value=_tasks("planned", "done", "paused")):
        out = reg.dispatch("todo", {"action": "list"})
    data = json.loads(out)
    assert data["ok"] is True
    assert "没有任何 in_progress" in data["hint"]
    assert "start 成 in_progress" in data["hint"]


def test_exactly_one_in_progress_is_silent():
    """恰好一个 in_progress = 纪律在线，不带 hint（不扰）。"""
    reg = _registry()
    with patch("domain.todos.tools.list_tasks",
               return_value=_tasks("in_progress", "planned", "done")):
        out = reg.dispatch("todo", {"action": "list"})
    data = json.loads(out)
    assert data["ok"] is True
    assert "hint" not in data


def test_multiple_in_progress_hints_focus():
    """>1 个 in_progress = 同时挂多账没有真账 → 提醒收敛。"""
    reg = _registry()
    with patch("domain.todos.tools.list_tasks",
               return_value=_tasks("in_progress", "in_progress", "planned")):
        out = reg.dispatch("todo", {"action": "list"})
    data = json.loads(out)
    assert "同时挂" in data["hint"]
    assert "2 个 in_progress" in data["hint"]


def test_all_done_board_is_silent():
    """板上没活（全 done/cancelled）→ 不催开工。"""
    reg = _registry()
    with patch("domain.todos.tools.list_tasks",
               return_value=_tasks("done", "cancelled")):
        out = reg.dispatch("todo", {"action": "list"})
    data = json.loads(out)
    assert "hint" not in data


def test_error_reply_stays_clean():
    """错误回复不带 hint（保持干净）。"""
    reg = _registry()
    with patch("domain.todos.tools.list_tasks", return_value=[]):
        out = reg.dispatch("todo", {"action": "create"})
    data = json.loads(out)
    assert data["ok"] is False
    assert "hint" not in data
