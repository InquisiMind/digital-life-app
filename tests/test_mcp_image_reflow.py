"""MCP 工具结果图片回流——老七件套「截图直达」抽成桥层通用能力（2026-12-21）。

回归点：
1. 结果带 image_path → 落附件账 + emit screen_frame + 结果补 attachment_id；
2. 非 JSON / 无 image_path / 文件不存在 / 无实例上下文 → 原串透传什么都不做；
3. 脑子不具备视觉（should_inline=False）→ 不发 screen_frame，只补 attachment_id；
4. guard 风险表登记 mcp_desktopctl_*（未登记名按 L4 fail-closed，必须显式给档）。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest


@pytest.fixture()
def _fake_env(tmp_path, monkeypatch):
    """附件账与事件出口都换成替身，事件捕获到列表里。"""
    import domain.lifecycle.events as ev_mod
    import infrastructure.persistence.instance.attachments as att_mod

    captured: list[tuple[str, dict, str | None]] = []
    reg_calls: list[dict] = []

    def fake_register(**kw):
        reg_calls.append(kw)
        return type("A", (), {"attachment_id": f"{kw['source']}:{kw['source_key']}"})()

    monkeypatch.setattr(att_mod, "register_attachment", fake_register)

    def fake_dir(iid=None):
        d = tmp_path / "att" / str(iid)
        d.mkdir(parents=True, exist_ok=True)   # 与真 attachments_dir 同契约（自动创建）
        return d

    monkeypatch.setattr(att_mod, "attachments_dir", fake_dir)
    monkeypatch.setattr(
        ev_mod, "emit_event",
        lambda kind, payload=None, fire_at=None, channel=None:
        captured.append((kind, payload or {}, channel)) or 1)
    return captured, reg_calls, tmp_path


@pytest.fixture()
def _inst(tmp_path, monkeypatch):
    """实例上下文（infrastructure.config 的 ContextVar）+ 视觉判定放行。"""
    import infrastructure.ai.vision_inline as vi_mod
    import infrastructure.config as cfg_mod

    monkeypatch.setattr(vi_mod, "should_inline", lambda model, iid: True)
    token = cfg_mod.set_current_instance_id("inst-reflow-test")
    yield "inst-reflow-test"
    cfg_mod.reset_current_instance_id(token)


def _reflow(result: str) -> str:
    from interfaces.tools.mcp_tools import _reflow_tool_image

    return _reflow_tool_image("desktopctl", "screenshot", result)


def _png(tmp_path: Path) -> str:
    from PIL import Image

    p = tmp_path / "frame.png"
    Image.new("RGB", (8, 8), "#123456").save(p, format="PNG")
    return str(p)


def test_reflow_emits_screen_frame_with_attachment(_fake_env, _inst):
    captured, reg_calls, tmp_path = _fake_env
    img = _png(tmp_path)
    out = json.loads(_reflow(json.dumps({"ok": True, "image_path": img, "width": 8})))
    assert len(captured) == 1
    kind, payload, channel = captured[0]
    assert kind == "screen_frame" and channel == "instance:inst-reflow-test"
    assert payload["source"] == "mcp:desktopctl:screenshot"
    assert payload["media_path"] == img
    assert payload["attachments"][0]["attachment_id"].startswith("local:mcp:desktopctl")
    assert out["attachment_id"].startswith("local:mcp:desktopctl")
    assert out["frame_delivered"] is True
    assert len(reg_calls) == 1 and reg_calls[0]["instance_id"] == "inst-reflow-test"


def test_reflow_skips_non_json_and_plain_text(_fake_env, _inst):
    captured, _, _ = _fake_env
    assert _reflow("not json at all") == "not json at all"
    assert _reflow(json.dumps({"ok": True})) == json.dumps({"ok": True})
    assert _reflow(json.dumps({"image_path": ""})) == json.dumps({"image_path": ""})
    assert captured == []


def test_reflow_skips_missing_file(_fake_env, _inst):
    captured, _, _ = _fake_env
    _reflow(json.dumps({"ok": True, "image_path": "/no/such/frame.png"}))
    assert captured == []


def test_reflow_without_instance_context_passthrough(_fake_env, monkeypatch):
    import infrastructure.config as cfg_mod

    captured, reg_calls, tmp_path = _fake_env
    monkeypatch.setattr(cfg_mod, "get_app_instance_id", lambda explicit=None: "")
    img = _png(tmp_path)
    raw = json.dumps({"ok": True, "image_path": img})
    assert _reflow(raw) == raw            # 原串原样返回
    assert captured == [] and reg_calls == []


def test_reflow_register_failure_degrades_to_passthrough(_fake_env, _inst, monkeypatch):
    import infrastructure.persistence.instance.attachments as att_mod

    captured, _, tmp_path = _fake_env
    monkeypatch.setattr(att_mod, "register_attachment",
                        lambda **kw: (_ for _ in ()).throw(RuntimeError("db down")))
    img = _png(tmp_path)
    raw = json.dumps({"ok": True, "image_path": img})
    out = json.loads(_reflow(raw))
    assert out == json.loads(raw)         # 附件账挂了不破工具结果、不发事件
    assert captured == []


def test_guard_risk_table_covers_desktopctl():
    from infrastructure.security.guard import RISK_EXECUTE, RISK_READONLY, risk_of

    assert risk_of("mcp_desktopctl_click") == RISK_EXECUTE
    assert risk_of("mcp_desktopctl_type") == RISK_EXECUTE
    assert risk_of("mcp_desktopctl_key") == RISK_EXECUTE
    assert risk_of("mcp_desktopctl_scroll") == RISK_EXECUTE
    assert risk_of("mcp_desktopctl_activate_window") == RISK_EXECUTE
    assert risk_of("mcp_desktopctl_screenshot") == RISK_READONLY
    assert risk_of("mcp_desktopctl_list_windows") == RISK_READONLY
