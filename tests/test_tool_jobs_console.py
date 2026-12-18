"""执行过程抽屉的数据面（spec 008 第二步，界面三态 + 设置页开关）。

- 接口 GET /sessions/{id}/tool-jobs：这个会话里转到后台的工具任务及其结局。
  对话记录里那次调用的答复停在「执行中」回执上（给模型看的历史，不改），结局按
  回执里的任务号来这里对。只读；老库没有这张表就是没有后台任务。
- 设置项 response_policy.tool_yield（boolean，缺省开，不用重启）：设置页的开关写进
  实例的 app.yaml，引擎下一次醒来读到的就是它；同一份配置里的别的键不动。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from application.console.session import JOB_RESULT_HEAD, SessionConsoleWorkflow
from infrastructure.ai.session_db import SessionDB

IID = "emp-1"


def _job(db, job_id, *, session_id="s1", status=None, payload=None, event_id=None,
         tool="terminal", started=1000.0):
    db.insert_tool_job(
        job_id=job_id, instance_id=IID, session_id=session_id, tool_name=tool,
        tool_call_id=f"call-{job_id}", started_at=started, deadline_at=started + 1800,
        arguments_json='{"cmd": "x"}',
    )
    if status:
        db.finish_tool_job(
            job_id, status=status,
            payload_json=json.dumps(payload, ensure_ascii=False) if payload is not None else None,
        )
    if event_id is not None:
        db.set_tool_job_event(job_id, event_id)


@pytest.fixture
def console(tmp_path, monkeypatch):
    db_path = tmp_path / "state.db"
    monkeypatch.setattr("application.console.session.get_runtime_state_db_path", lambda: db_path)
    return SimpleNamespace(root=tmp_path, db_path=db_path, wf=SessionConsoleWorkflow())


# ── 接口：会话的后台任务 ────────────────────────────────────────────────


def test_jobs_of_a_session_come_back_with_their_outcomes(console):
    db = SessionDB(console.db_path)
    _job(db, "tj_run", started=3000.0)                               # 还在后台跑
    _job(db, "tj_ok", status="ok", event_id=6865, started=2000.0, payload={
        "status_label": "成功", "duration_s": 40, "queue_wait_s": 0,
        "result": '{"output": "", "exit_code": 0}', "truncated": False,
    })
    _job(db, "tj_cut", status="interrupted", event_id=-1, started=1000.0, payload={
        "status_label": "被重启打断，没有结果", "result": "",
        "result_block": "（引擎在它跑完前重启，没有结果）",
    })
    _job(db, "tj_elsewhere", session_id="s2", status="ok")            # 别的会话的，不带

    result = console.wf.tool_jobs("s1")

    assert result.status_code == 200 and result.payload["session_id"] == "s1"
    running, ok, cut = result.payload["jobs"]
    assert [j["job_id"] for j in (running, ok, cut)] == ["tj_run", "tj_ok", "tj_cut"]   # 新的在前
    assert running["status"] == "running" and running["status_label"] == "执行中"
    assert running["result"] == "" and running["delivered"] is False
    assert running["started_at"] == 3000.0 and running["tool"] == "terminal"
    assert ok["status_label"] == "成功" and ok["duration_s"] == 40
    assert ok["result"] == '{"output": "", "exit_code": 0}' and ok["delivered"] is True
    assert ok["tool_call_id"] == "call-tj_ok" and ok["truncated"] is False
    assert cut["status_label"] == "被重启打断，没有结果"
    assert cut["result"] == "（引擎在它跑完前重启，没有结果）" and cut["delivered"] is True


def test_a_long_result_is_cut_and_says_so(console):
    db = SessionDB(console.db_path)
    _job(db, "tj_long", status="ok", event_id=1, payload={
        "status_label": "成功", "result": "x" * 4000, "truncated": False})

    (job,) = console.wf.tool_jobs("s1").payload["jobs"]

    assert len(job["result"]) == JOB_RESULT_HEAD and job["truncated"] is True


def test_a_broken_payload_row_still_comes_back(console):
    db = SessionDB(console.db_path)
    _job(db, "tj_bad", status="ok", event_id=1)
    with sqlite3.connect(console.db_path) as raw:
        raw.execute("UPDATE tool_jobs SET payload_json='not json' WHERE job_id='tj_bad'")

    (job,) = console.wf.tool_jobs("s1").payload["jobs"]

    assert job["status"] == "ok" and job["status_label"] == "ok" and job["result"] == ""


def test_a_database_predating_the_table_has_no_jobs(console):
    with sqlite3.connect(console.db_path) as raw:                    # 老库：没有 tool_jobs 表
        raw.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT)")

    result = console.wf.tool_jobs("s1")

    assert result.status_code == 200 and result.payload["jobs"] == []


def test_reading_leaves_the_database_untouched(console):
    db = SessionDB(console.db_path)
    _job(db, "tj_1", status="ok", event_id=1, payload={"result": "done"})
    before = hashlib.sha256(console.db_path.read_bytes()).hexdigest()

    console.wf.tool_jobs("s1")

    assert hashlib.sha256(console.db_path.read_bytes()).hexdigest() == before


def test_missing_database_is_reported_not_raised(tmp_path, monkeypatch):
    monkeypatch.setattr("application.console.session.get_runtime_state_db_path",
                        lambda: tmp_path / "nope.db")
    assert SessionConsoleWorkflow().tool_jobs("s1").status_code == 500


# ── 路由 ────────────────────────────────────────────────────────────────


def test_handler_passes_the_session_id_to_the_workflow():
    from application.api import employee_console_routes as routes

    seen: list[str] = []
    service = SimpleNamespace(
        sessions=SimpleNamespace(tool_jobs=lambda sid: seen.append(sid) or _ok({"jobs": []})),
        _response=routes.EmployeeConsoleAPIService._response,
    )
    request = SimpleNamespace(match_info={"session_id": "sess-1", "employee_id": IID})

    response = asyncio.run(routes.EmployeeConsoleAPIService._handle_console_tool_jobs(service, request))

    assert response.status == 200 and json.loads(response.text) == {"jobs": []}
    assert seen == ["sess-1"]


@pytest.mark.parametrize("bad", ["a/b", "a\\b"])
def test_handler_rejects_path_like_session_ids(bad):
    from application.api import employee_console_routes as routes

    def _must_not_run(sid):
        raise AssertionError("带了路径分隔符的会话号不该走到工作流")

    service = SimpleNamespace(sessions=SimpleNamespace(tool_jobs=_must_not_run))
    request = SimpleNamespace(match_info={"session_id": bad, "employee_id": IID})

    response = asyncio.run(routes.EmployeeConsoleAPIService._handle_console_tool_jobs(service, request))

    assert response.status == 400


def _ok(payload):
    from application.contracts import UseCaseResult

    return UseCaseResult(payload)


# ── 设置页开关 ──────────────────────────────────────────────────────────


@pytest.fixture
def config_root(tmp_path, monkeypatch):
    """实例配置指到临时数据根；引擎读策略也从这个根读。"""
    yaml_path = tmp_path / "apps" / IID / "config" / "app.yaml"
    yaml_path.parent.mkdir(parents=True)
    env_path = tmp_path / "apps" / IID / "secrets.env"
    monkeypatch.setattr("application.console.config_center.get_instance_config_path",
                        lambda employee_id=None: yaml_path)
    monkeypatch.setattr("application.console.config_center.get_instance_env_path",
                        lambda employee_id=None: env_path)
    monkeypatch.setattr("infrastructure.config.get_project_root", lambda: tmp_path)
    monkeypatch.setattr("infrastructure.persistence.services_registry.resolve_service_def",
                        lambda _id: None)
    return yaml_path


def _switch(payload):
    tasks = next(s for s in payload["sections"] if s["key"] == "tasks")
    return next(f for f in tasks["fields"] if f["key"] == "response_policy.tool_yield")


def test_the_switch_is_registered_on_and_needs_no_restart(config_root):
    from application.console.config_center import ConfigCenterWorkflow

    field = _switch(ConfigCenterWorkflow().config(IID).payload)

    assert field["type"] == "boolean" and field["value"] is True
    assert field["origin"] == "default" and field["configured"] is True
    assert field["restart_required"] is False and field["readonly"] is False
    assert field["label"] == "慢工具让路"


def test_turning_it_off_writes_the_instance_config_and_the_engine_reads_it(config_root):
    from application.console.config_center import ConfigCenterWorkflow
    from domain.lifecycle.response_policy import load_tool_yield_policy

    config_root.write_text(
        "display_name: 小王\n"
        "response_policy:\n"
        "  preempt_kinds: [message, perception_signal]\n"
        "  tool_yield:\n"
        "    grace_s: 2\n",
        encoding="utf-8",
    )
    assert load_tool_yield_policy(IID).enabled is True            # 没写开关 = 开

    result = ConfigCenterWorkflow().update_config({"response_policy.tool_yield": False}, IID)

    assert result.status_code == 200
    written = yaml.safe_load(config_root.read_text(encoding="utf-8"))
    assert written["display_name"] == "小王"                      # 别的键不动
    assert written["response_policy"]["preempt_kinds"] == ["message", "perception_signal"]
    assert written["response_policy"]["tool_yield"] == {"grace_s": 2, "enabled": False}
    field = _switch(result.payload)
    assert field["value"] is False and field["origin"] == "app.yaml"
    policy = load_tool_yield_policy(IID)                          # 引擎下一次醒来读到的
    assert policy.enabled is False and policy.active is False and policy.grace_s == 2.0


def test_turning_it_back_on_restores_default_behaviour(config_root):
    from application.console.config_center import ConfigCenterWorkflow
    from domain.lifecycle.response_policy import load_tool_yield_policy

    config_root.write_text(
        "response_policy:\n  preempt_kinds: [message]\n  tool_yield:\n    enabled: false\n",
        encoding="utf-8",
    )
    assert load_tool_yield_policy(IID).active is False

    assert ConfigCenterWorkflow().update_config({"response_policy.tool_yield": True}, IID).status_code == 200

    assert load_tool_yield_policy(IID).active is True


def test_a_non_boolean_value_is_refused(config_root):
    from application.console.config_center import ConfigCenterWorkflow

    result = ConfigCenterWorkflow().update_config({"response_policy.tool_yield": "maybe"}, IID)

    assert result.status_code == 400
    assert not config_root.exists()
