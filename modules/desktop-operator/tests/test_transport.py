"""事件订阅的中立契约：webhook 订阅方、三态回话、凭据落盘按 kind 分流。"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from operator_helpers import FTS

from desktop_operator.events.engine import Gateway, load_sink, save_sink
from desktop_operator.events.transport import EVENT_TYPE, EVENT_TYPE_SEND, Rejected, Unreachable, WebhookSink


class _Hook(HTTPServer):
    """一个最小收事件点：记下请求，按预设回状态码。"""

    def __init__(self, *statuses: int) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.requests: list[dict] = []
        self.statuses = list(statuses) or [200]

    def answer(self) -> int:
        return self.statuses[min(len(self.requests), len(self.statuses)) - 1]


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802 - http.server 的命名
        hook: _Hook = self.server
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        hook.requests.append({"auth": self.headers.get("Authorization"), "body": body})
        self.send_response(hook.answer())
        self.end_headers()

    def log_message(self, *_args) -> None:
        pass


def _serve(*statuses: int) -> _Hook:
    hook = _Hook(*statuses)
    threading.Thread(target=hook.serve_forever, daemon=True).start()
    return hook


def test_a_webhook_subscription_receives_metadata() -> None:
    hook = _serve(200)
    sink = WebhookSink(f"http://127.0.0.1:{hook.server_port}/hook", secret="s3cret")
    answer = sink.push({"kind": "preview", "chat": FTS, "sender": "", "text": "早", "seq": 1, "ts": 1.0})
    assert answer == {"ok": True, "status": 200}
    seen = hook.requests[0]
    assert seen["auth"] == "Bearer s3cret"
    body = seen["body"]
    assert body["type"] == EVENT_TYPE and body["target"] == "*"
    assert body["payload"]["chat"] == FTS and body["payload"]["text"] == "早"


def test_targeted_delivery_carries_the_type_and_target() -> None:
    hook = _serve(200)
    sink = WebhookSink(f"http://127.0.0.1:{hook.server_port}/hook")
    answer = sink.push_to({"msg_id": "m1"}, "agentA", type_id=EVENT_TYPE_SEND)
    assert answer["ok"] is True
    body = hook.requests[0]["body"]
    assert body["type"] == EVENT_TYPE_SEND and body["target"] == "agentA" and body["payload"] == {"msg_id": "m1"}


def test_outcomes_map_by_status() -> None:
    # 404/410 = 没人收：ok=False 不抛；401/403 = 拒收：抛；5xx/连不上 = 稍后重试：抛 Unreachable
    hook = _serve(404)
    sink = WebhookSink(f"http://127.0.0.1:{hook.server_port}/hook")
    assert sink.push({}) == {"ok": False, "status": 404, "error": "nobody"}

    hook = _serve(403)
    sink = WebhookSink(f"http://127.0.0.1:{hook.server_port}/hook")
    try:
        sink.push({})
        raise AssertionError("应当抛 Rejected")
    except Rejected:
        pass

    hook = _serve(503)
    sink = WebhookSink(f"http://127.0.0.1:{hook.server_port}/hook")
    try:
        sink.push({})
        raise AssertionError("应当抛 Unreachable")
    except Unreachable:
        pass

    sink = WebhookSink("http://127.0.0.1:1/hook")  # 没有服务在听
    try:
        sink.push({})
        raise AssertionError("应当抛 Unreachable")
    except Unreachable:
        pass


def test_sink_persistence_roundtrips_by_kind(tmp_path) -> None:
    save_sink(tmp_path, WebhookSink("http://127.0.0.1:9000/hook", secret="k", origin="manual"))
    loaded = load_sink(tmp_path)
    assert isinstance(loaded, WebhookSink) and loaded.url == "http://127.0.0.1:9000/hook"
    assert loaded.secret == "k" and loaded.origin == "manual" and loaded.kind == "webhook"

    save_sink(tmp_path, Gateway("http://127.0.0.1:8642", "tok", "manual"))
    loaded = load_sink(tmp_path)
    assert isinstance(loaded, Gateway) and loaded.token == "tok" and loaded.kind == "engine"


def test_old_gateway_json_still_loads_as_engine(tmp_path) -> None:
    import json as _json

    (tmp_path / "gateway.json").write_text(
        _json.dumps({"url": "http://127.0.0.1:8642", "token": "t", "origin": "manual"}), encoding="utf-8")
    loaded = load_sink(tmp_path)  # 没有 kind 字段的老文件：按引擎凭据读
    assert isinstance(loaded, Gateway) and loaded.token == "t"


def test_pusher_works_against_a_webhook_sink(tmp_path) -> None:
    """推送线程对订阅方一无所知：换一个 webhook 订阅方，照样把事件推出去。"""
    from desktop_operator.events.inbox import Inbox
    from desktop_operator.events.pusher import EventPusher

    hook = _serve(200)
    tmp = tmp_path / "push.json"
    inbox = Inbox(tmp, clock=lambda: 1_700_000_000.0)
    sink = WebhookSink(f"http://127.0.0.1:{hook.server_port}/hook")
    pusher = EventPusher(inbox, sink, send=lambda s, p: s.push(p), clock=lambda: 1_700_000_000.0)
    inbox.append(kind="preview", chat=FTS, sender="", text="早", preview="早", unread=1, unread_delta=1, time_text="12:00")
    pusher.cursor = 0
    assert pusher.pump() is True and pusher.stats["pushed"] == 1
    assert hook.requests[0]["body"]["payload"]["text"] == "早"
    tmp.unlink(missing_ok=True)
