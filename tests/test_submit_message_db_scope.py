"""通道统一入口 DB 作用域锁定（2026-11-06 跨库写入变体修复）。

submit_voice_channel_message 发消息给非 default 实例时，事件必须落在
该实例自己的 state.db——此前只设生命周期 channel var 不设
_instance_id_var，非 default 实例的消息静默写进 default 实例库。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest


@pytest.fixture()
def two_instances(tmp_path, monkeypatch):
    """造 default=i_alpha 与 i_beta 两个实例目录 + 注册表。"""
    import json

    import infrastructure.config as ic

    root = tmp_path
    for iid in ("i-alpha", "i-beta"):
        d = root / "apps" / iid / "data"
        d.mkdir(parents=True)
        (d / "state.db").touch()
    reg = root / "var" / "instances.json"
    reg.parent.mkdir(parents=True, exist_ok=True)
    reg.write_text(json.dumps({
        "i-alpha": {"display_name": "甲", "created_at": "2026-11-06T10:00:00"},
        "i-beta": {"display_name": "乙", "created_at": "2026-11-06T10:01:00"},
    }), encoding="utf-8")
    monkeypatch.setattr(ic, "get_project_root", lambda: root, raising=False)
    return root


def test_non_default_message_lands_in_own_db(two_instances, monkeypatch):
    import infrastructure.config as ic

    # default = 注册表第一个 = i-alpha；给 i-beta 发消息
    monkeypatch.setattr(ic, "_default_instance_id", lambda: "i-alpha", raising=False)
    monkeypatch.delenv("DIGITAL_LIFE_INSTANCE_ID", raising=False)
    monkeypatch.delenv("L4_AGENT_ID", raising=False)
    monkeypatch.delenv("DIGITAL_LIFE_EMPLOYEE_ID", raising=False)

    # record_voice_inbound 会写消息库——mock 掉，只测 emit 落库
    import domain.lifecycle.conversation_log as cl
    monkeypatch.setattr(cl, "record_voice_inbound",
                        lambda **kw: (1, True), raising=False)   # (row_id, inserted) 三态契约 12-08

    # 捕获 emit_event 时 infrastructure 解析到的 state.db
    captured = {}
    import domain.lifecycle.events as ev

    real_emit = ev.emit_event

    def spy_emit(kind, payload):
        captured["db"] = str(ic.get_app_instance_id())
        return real_emit(kind, payload)

    monkeypatch.setattr(ev, "emit_event", spy_emit, raising=False)

    cl.submit_voice_channel_message(
        instance_id="i-beta", text="你好", media="text",
        sender_id="zhp", sender_name="对方",
    )
    assert captured.get("db") == "i-beta", (
        f"事件落库解析到了 {captured.get('db')}——非 default 实例消息跨库")
