"""vision_follow 注册工具回归（2026-12-23 zhp：常驻状态做成注册工具，不走 CLI）。

唯一写口 set_follow_mode；实例 ID 走 get_app_instance_id（registry-first 兜底，
不能用 current_instance_id——另一套 ContextVar，两次栽过的坑）。"""
from __future__ import annotations

import json

import interfaces.tools.vision_follow_tool as vt


def _patch(monkeypatch, iid="inst-1", calls=None):
    def fake_set(iid_, enabled, source=None):
        calls.append((iid_, enabled, source))
        return True, "视觉跟随已开启（源：desktop）" if enabled else "视觉跟随已关闭。"

    monkeypatch.setattr(vt, "get_app_instance_id", lambda: iid)
    return fake_set


def test_on_calls_unique_write_port(monkeypatch):
    calls: list = []
    monkeypatch.setattr("infrastructure.ai.vision_inline.set_follow_mode",
                        _patch(monkeypatch, calls=calls))
    out = json.loads(vt._handle_vision_follow({"enabled": True}))
    assert out["ok"] is True and out["enabled"] is True
    assert calls == [("inst-1", True, None)]


def test_off_and_source(monkeypatch):
    calls: list = []
    monkeypatch.setattr("infrastructure.ai.vision_inline.set_follow_mode",
                        _patch(monkeypatch, calls=calls))
    out = json.loads(vt._handle_vision_follow({"enabled": False, "source": "desktop"}))
    assert out["ok"] is True and out["enabled"] is False
    assert calls == [("inst-1", False, "desktop")]


def test_no_instance_reports_cleanly(monkeypatch):
    monkeypatch.setattr("infrastructure.ai.vision_inline.set_follow_mode",
                        _patch(monkeypatch, iid=""))
    out = json.loads(vt._handle_vision_follow({"enabled": True}))
    assert out["ok"] is False and out["error"] == "no_instance"


def test_registered_in_actions_toolset():
    from interfaces.tools.registry import registry
    from interfaces.tools.toolsets import TOOLSETS

    assert "vision_follow" in TOOLSETS["actions"]["tools"]
    assert registry.get_schema("vision_follow") is not None
