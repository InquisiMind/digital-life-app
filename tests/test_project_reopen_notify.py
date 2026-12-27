"""上游重开通知 + 看板"在等谁"（2026-12-25 zhp：下游可以先看，但上游一动必须知道）。

两条契约：
  C1 update_project_todo 把 done 改回非 done → 沿 depends_on 传递闭包找下游：
     · 正在跑（open/in_progress）的：告诉它「输入变了」
     · **已经交了（done）的：告诉它「结论可能过时」**——并行编排里下游不等
       上游，上游一动，已交的下游必须自己确认重开，否则「先做」变成「先做错」
     · 还锁着（blocked）的：本来就在等，不发
     通知失败不拦更新。
  C2 待办看板 blocked 项写「等 X（角色）」，只列尚未 done 的前置。
"""
from __future__ import annotations

import json

import pytest


@pytest.fixture
def reg(tmp_path, monkeypatch):
    monkeypatch.setenv("DIGITAL_LIFE_PROJECTS_DB", str(tmp_path / "projects.db"))
    from business.consulting import projects_registry

    # _ensure_schema 有模块级就绪位：每个用例换库必须把它清掉，否则第二个用例
    # 拿到的是一张空库（只有 env 指向新文件，表没建）
    monkeypatch.setattr(projects_registry, "_SCHEMA_READY", False)
    projects_registry._ensure_schema()
    return projects_registry


@pytest.fixture
def sent(monkeypatch):
    calls: list[tuple[str, str, dict]] = []

    def fake_emit(service_id: str, event_type: str, payload: dict):
        calls.append((service_id, event_type, payload))
        return {"ok": True}

    import domain.service as ds
    monkeypatch.setattr(ds, "emit_to_service", fake_emit, raising=False)
    # _notify_reopened 在函数内 import，patch 模块属性即可命中
    return calls


def _mk(reg, pid, title, status, assignee="", deps=None):
    t = reg.create_project_todo(pid, title, assignee_id=assignee,
                               depends_on=deps, status=status)
    return t["todo_id"]


def test_reopen_notifies_unlocked_downstream_only(reg, sent):
    pid = "prj-test-reopen"
    a = _mk(reg, pid, "A 分析", "open", "svc-a")
    b = _mk(reg, pid, "B 设计", "open", "svc-b", deps=["A 分析"])       # 已解锁
    c = _mk(reg, pid, "C 撰稿", "blocked", "svc-c", deps=["B 设计"])    # 还锁着
    # A 先完成再被重开
    reg.update_project_todo(a, status="done", actor="svc-a")
    sent.clear()
    reg.update_project_todo(a, status="in_progress", actor="svc-qc")

    targets = {s for s, _, _ in sent}
    assert "svc-b" in targets, sent              # 已解锁的直接下游收到
    assert "svc-c" not in targets, sent          # 还 blocked 的透过 B 也不该报（B 已是中间层）
    payload = next(p for s, _, p in sent if s == "svc-b")
    assert payload["action"].startswith("上游「A 分析」被重开")
    assert payload["todo_id"] == b


def test_reopen_reaches_already_delivered_downstream(reg, sent):
    """下游不等上游，所以上游一动，**已经交出去的下游**也必须知道——
    它的结论可能过时了，要自己确认重开或声明不受影响。"""
    pid = "prj-test-done-downstream"
    a = _mk(reg, pid, "A 业务分析", "open", "svc-ba")
    s = _mk(reg, pid, "S 落地设计", "open", "svc-sa", deps=["A 业务分析"])
    reg.update_project_todo(a, status="done", actor="svc-ba")
    reg.update_project_todo(s, status="done", actor="svc-sa")   # 下游先交稿了
    sent.clear()
    reg.update_project_todo(a, status="in_progress", actor="svc-pm")

    payload = next((p for t, _, p in sent if t == "svc-sa"), None)
    assert payload is not None, sent
    assert "可能过时" in payload["action"], payload["action"]
    assert payload["todo_id"] == s


def test_reopen_transitive_closure(reg, sent):
    pid = "prj-test-trans"
    a = _mk(reg, pid, "A1", "open", "svc-a")
    b = _mk(reg, pid, "B1", "open", "svc-b", deps=["A1"])
    c = _mk(reg, pid, "C1", "open", "svc-c", deps=["B1"])   # 也 open（人为预先解锁）
    reg.update_project_todo(a, status="done", actor="svc-a")
    sent.clear()
    reg.update_project_todo(a, status="in_progress", actor="svc-qc")
    targets = {s for s, _, _ in sent}
    assert {"svc-b", "svc-c"} <= targets, targets


def test_reopen_without_downstream_sends_nothing(reg, sent):
    pid = "prj-test-none"
    a = _mk(reg, pid, "solo", "open", "svc-a")
    reg.update_project_todo(a, status="done", actor="svc-a")
    sent.clear()
    reg.update_project_todo(a, status="open", actor="svc-x")
    assert sent == []


def test_notify_failure_does_not_block_update(reg, monkeypatch):
    pid = "prj-test-fail"
    a = _mk(reg, pid, "A2", "open", "svc-a")
    _mk(reg, pid, "B2", "open", "svc-b", deps=["A2"])
    import domain.service as ds

    def boom(*_a, **_k):
        raise RuntimeError("bus down")

    monkeypatch.setattr(ds, "emit_to_service", boom, raising=False)
    reg.update_project_todo(a, status="done", actor="svc-a")
    ok = reg.update_project_todo(a, status="in_progress", actor="svc-qc")
    assert ok is True
    assert (reg.get_project_todo(a) or {})["status"] == "in_progress"


def test_board_shows_who_blocked_is_waiting_for():
    from business.consulting import team_context

    todos = [
        {"title": "T1 轻扫", "status": "in_progress", "assignee_id": "svc-ba"},
        {"title": "T1q 质检", "status": "open", "assignee_id": "svc-qc",
         "depends_on": '["T1 轻扫"]'},
        {"title": "T2 问客户", "status": "blocked", "assignee_id": "svc-pm",
         "depends_on": '["T1q 质检"]'},
        {"title": "T3 深度分析", "status": "done", "assignee_id": "svc-ba"},
        {"title": "T4 方案设计", "status": "blocked", "assignee_id": "svc-sa",
         "depends_on": '["T3 深度分析", "T1q 质检"]'},
    ]
    roles = {"svc-ba": "业务分析师", "svc-qc": "质量检查者", "svc-pm": "SRS 项目经理",
             "svc-sa": "方案细化分析师"}
    lines = team_context._render_board_lines(
        project_name="测试项目", todos=todos,
        open_todos=[t for t in todos if t["status"] != "done"],
        roles=roles, states={},
    )
    text = "\n".join(lines)
    # 只有未 done 的前置才进「等」；T3 已 done 不进
    assert "等 T1q 质检（质量检查者）" in text
    assert "T3 深度分析" not in text.split("T4 方案设计")[1].split("\n")[0]
    # 未阻塞的不带「等」
    t1_line = next(l for l in lines if "T1 轻扫" in l)
    assert "等" not in t1_line
