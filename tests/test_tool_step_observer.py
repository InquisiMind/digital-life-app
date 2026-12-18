"""工具派发的「执行过程」观测在后台任务线程里让位（spec 008 第二步，界面三态）。

界面按任务号认步：任务线程里的步骤事件由后台任务管理器发（带任务号），
``registry.dispatch`` 自己的观测看到「当前线程在跑后台任务」就不发——否则同一步会
画出两行、结局落不到对应的那一行上。实例号照旧留给安全守卫：观测让位不等于守卫失明。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from domain.lifecycle.runtime_context import get_current_tool_job_id, set_current_tool_job_id
from infrastructure.config import reset_current_instance_id, set_current_instance_id
from interfaces.tools.registry import ToolRegistry

IID = "t-step-observer"


@pytest.fixture
def observed(monkeypatch):
    """独立的 registry + 一个桩语音中心：记下派发观测发了什么、守卫拿到了哪个实例号。"""
    import infrastructure.perception.web_voice as wv
    import infrastructure.security.guard as guard_mod

    calls: list[tuple[str, str, str]] = []
    guarded: list[str] = []

    class _Hub:
        def notify_tool_event(self, instance_id, name, phase, args=None, result=None):
            calls.append((instance_id, name, phase))

    monkeypatch.setattr(wv, "get_web_voice_hub", lambda: _Hub())
    monkeypatch.setattr(guard_mod, "guard_tool_call",
                        lambda name, args, iid, **kw: guarded.append(iid) or None)
    token = set_current_instance_id(IID)
    reg = ToolRegistry()
    reg.register(
        name="probe", toolset="probe", schema={"name": "probe"},
        handler=lambda payload=None, **kw: "DONE",
    )
    try:
        yield SimpleNamespace(reg=reg, calls=calls, guarded=guarded)
    finally:
        reset_current_instance_id(token)


def test_dispatch_outside_a_job_reports_start_and_end(observed):
    assert "DONE" in observed.reg.dispatch("probe", {"x": 1})
    assert observed.calls == [(IID, "probe", "start"), (IID, "probe", "end")]
    assert observed.guarded == [IID]


def test_dispatch_inside_a_background_job_stays_silent_and_keeps_the_guard_informed(observed):
    set_current_tool_job_id("tj_abc")
    try:
        assert "DONE" in observed.reg.dispatch("probe", {"x": 1})
    finally:
        set_current_tool_job_id("")
    assert observed.calls == []                       # 步骤事件由任务管理器发（带任务号）
    assert observed.guarded == [IID]                  # 安全守卫照旧拿到实例号


def test_intercepted_call_inside_a_job_reports_nothing_either(observed, monkeypatch):
    """被安全守卫拦下的调用：外面照旧是「起跑 + 结束」两条；任务线程里一条都不报。"""
    import infrastructure.security.guard as guard_mod

    monkeypatch.setattr(guard_mod, "guard_tool_call",
                        lambda *a, **kw: {"ok": False, "reason": "blocked", "level": "deny", "risk": "high"})
    assert "安全守卫" in observed.reg.dispatch("probe", {"x": 1})
    assert observed.calls == [(IID, "probe", "start"), (IID, "probe", "end")]

    set_current_tool_job_id("tj_abc")
    try:
        assert "安全守卫" in observed.reg.dispatch("probe", {"x": 1})
    finally:
        set_current_tool_job_id("")
    assert observed.calls == [(IID, "probe", "start"), (IID, "probe", "end")]


def test_the_job_marker_is_empty_by_default():
    assert get_current_tool_job_id() == ""
