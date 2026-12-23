"""内部事件口子的实例上下文回归（2026-12-24 小满验帧时实锤）。

emit_event 的落库读 config 层自己的 ContextVar（get_app_instance_id，
registry-first 兜底）——events 的 channel var 管不到它。路由只设 events 层时，
非兜底实例的事件会写进别人库（给小满发的消息落进操作员 state.db）。
回归钉住：路由在 emit 时两层上下文都必须已指向目标实例。
"""
import asyncio
import json


def test_internal_emit_sets_both_context_layers(monkeypatch):
    from application.api import internal_event_routes as routes
    from domain.lifecycle import events as lifecycle_events
    from infrastructure.config import current_instance_id

    captured: dict = {}

    class _Req:
        async def json(self):
            return {"instance": "iid-target", "kind": "message",
                    "payload": {"text": "t"}}

    def fake_emit(kind, payload, fire_at=None, channel=None):
        # emit 在路由的上下文里执行：此刻两层 ContextVar 都该指向目标实例
        captured["config_layer"] = current_instance_id()
        captured["events_channel"] = lifecycle_events._instance_channel_var.get()
        return 123

    monkeypatch.setattr(lifecycle_events, "emit_event", fake_emit)
    # 环境兜底清干净，确保断言的是路由设置的上下文而不是环境变量
    monkeypatch.delenv("DIGITAL_LIFE_INSTANCE_ID", raising=False)
    monkeypatch.delenv("L4_INSTANCE_ID", raising=False)
    monkeypatch.delenv("DIGITAL_LIFE_EMPLOYEE_ID", raising=False)
    monkeypatch.delenv("L4_AGENT_ID", raising=False)

    resp = asyncio.run(routes._handle_internal_emit(_Req()))
    body = json.loads(resp.body)
    assert body["ok"] is True and body["event_id"] == 123
    # events 层（channel）路由一直设得到
    assert captured["events_channel"] == "instance:iid-target"
    # config 层（落库/叫醒读这层）2026-12-24 起路由也必须设到
    assert captured["config_layer"] == "iid-target"


def test_internal_emit_requires_instance_and_kind():
    from application.api import internal_event_routes as routes

    class _Req:
        async def json(self):
            return {"instance": "iid-x", "kind": ""}

    resp = asyncio.run(routes._handle_internal_emit(_Req()))
    assert resp.status == 400
    assert json.loads(resp.body)["reason"] == "instance/kind required"
