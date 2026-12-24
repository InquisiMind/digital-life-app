"""LLM 调用看护的契约（2026-12-24 zhp「改看护职责」）。

病灶：看护只打一枪就走——枪打在连接建好之前（请求刚发出的几十毫秒）够不着，
之后还顺手关连接池，把在飞连接从池里摘走 → 请求干等到 60 秒读超时才重发
（2026-12-24 19:30 实弹；12-17 起同样卡法 11 次，每次整 60 秒）。

契约（infrastructure/ai/llm_call_guard.py）：有人在叫，这次在飞调用必须结束——
打空就等连接建好接着掐，打空不动连接池；发包前主人再看一眼队列。

两层验证：
  A. 看护部件本身（真 httpx 客户端 + 本机真服务器；「连接还没建好」用 httpcore 的
     network_backend 注入点复现——真连接之前先睡一会儿）；
  B. 穿过 AIAgent._chat 的整链（发包前丢弃 / 在飞掐断 / 打空后连接建好就掐）。
"""
from __future__ import annotations

import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpcore
import httpx
import pytest

from domain.lifecycle.session_events import fire_arrival
from infrastructure.ai.llm_call_guard import PreemptGuard, shutdown_inflight_sockets

_IID = "test-preempt-guard"
_NET_ERRORS = {"RemoteProtocolError", "ReadError", "WriteError", "ConnectError", "ReadTimeout"}
_CUT_ERRORS = _NET_ERRORS - {"ReadTimeout"}


# ── 服务器 ────────────────────────────────────────────────────────────────

class _Base(BaseHTTPRequestHandler):
    def log_message(self, *a):  # 静默测试输出
        pass

    def _take(self):
        n = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(n)
        self.server.requests.append(time.monotonic())
        self.server.got.set()


class _Hang(_Base):
    """收到请求后一直不回（挂在等响应头上）。"""

    def do_POST(self):  # noqa: N802
        self._take()
        self.server.release.wait(30)


class _Reply(_Base):
    """收到请求立刻回一包 JSON。"""

    def do_POST(self):  # noqa: N802
        self._take()
        body = json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _ReplyStream(_Base):
    """收到请求立刻回一段 SSE 流（流式路的健康响应）。"""

    def do_POST(self):  # noqa: N802
        self._take()
        chunks = [
            'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'.encode(),
            "data: [DONE]\n\n".encode(),
        ]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(sum(len(c) for c in chunks)))
        self.end_headers()
        for c in chunks:
            self.wfile.write(c)


def _serve(handler):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    srv.daemon_threads = True
    srv.requests = []
    srv.got = threading.Event()
    srv.release = threading.Event()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


@pytest.fixture
def hang():
    srv = _serve(_Hang)
    yield srv
    srv.release.set()
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def reply():
    srv = _serve(_Reply)
    yield srv
    srv.shutdown()
    srv.server_close()


class _SlowConnectBackend(httpcore.SyncBackend):
    """建连慢：真连接之前先睡一会儿——复现「请求刚发出、连接还没建好」的窗口。

    连接对象要等 TCP 建完才挂出来，所以这整段时间看护都摸不到 socket。
    """

    def __init__(self, delay: float) -> None:
        super().__init__()
        self._delay = delay
        self.entered = threading.Event()

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.entered.set()
        time.sleep(self._delay)
        return super().connect_tcp(
            host, port, timeout=timeout, local_address=local_address,
            socket_options=socket_options,
        )


def _client(backend=None) -> httpx.Client:
    """真 httpx 客户端，连接池换成（可选的）自定义网络后端。"""
    transport = httpx.HTTPTransport()
    transport._pool.close()
    transport._pool = httpcore.ConnectionPool(network_backend=backend)
    return httpx.Client(transport=transport, timeout=httpx.Timeout(10.0))


def _post_in_thread(client: httpx.Client, url: str) -> tuple[threading.Thread, dict]:
    out: dict = {"done": threading.Event()}

    def _run():
        try:
            client.post(url, json={"m": 1})
            out["result"] = "ok"
        except Exception as e:  # noqa: BLE001 —— 测试要的就是异常类名
            out["exc"] = type(e).__name__
        finally:
            out["done"].set()

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    return thread, out


def _guard(flag: threading.Event, cancelled=lambda: False) -> PreemptGuard:
    return PreemptGuard(instance_id=_IID, cancelled=cancelled, has_new_event=flag.is_set)


# ── A. 看护部件 ───────────────────────────────────────────────────────────

def test_shot_lands_when_the_connection_is_up(hang):
    """连接建好后有人在叫：掐连接，在飞读立刻以网络异常收场。"""
    flag = threading.Event()
    client = _client()
    guard = _guard(flag)
    guard.start(client)
    t0 = time.monotonic()
    thread, out = _post_in_thread(client, f"http://127.0.0.1:{hang.server_address[1]}/v1")
    try:
        assert hang.got.wait(5), "服务器没收到请求"
        called_at = time.monotonic()
        flag.set()
        fire_arrival(_IID)
        assert out["done"].wait(3), "在飞调用没被掐断"
        assert out.get("exc") in _CUT_ERRORS, out
        assert time.monotonic() - called_at < 1.0, "门铃即醒，掐断不该拖过 1 秒"
        assert guard.abort
    finally:
        guard.finish()
        guard.join(3)
        client.close()
    assert time.monotonic() - t0 < 6


def test_missed_shot_waits_for_the_connection_then_lands(hang, caplog):
    """本次病灶：枪打在连接建好之前 → 等它建好接着掐，不许等读超时。"""
    caplog.set_level(logging.INFO, logger="infrastructure.ai.llm_call_guard")
    flag = threading.Event()
    flag.set()                       # 请求起跑前就有人在叫：看护一睁眼就开枪 → 必然打空
    backend = _SlowConnectBackend(0.6)
    client = _client(backend)
    guard = _guard(flag)
    guard.start(client)
    t0 = time.monotonic()
    thread, out = _post_in_thread(client, f"http://127.0.0.1:{hang.server_address[1]}/v1")
    try:
        assert out["done"].wait(6), "打空后调用一直没结束（老行为：干等到读超时）"
        took = time.monotonic() - t0
        assert out.get("exc") in _CUT_ERRORS, out
        assert 0.5 <= took < 3.0, f"应当在连接建好（0.6s）后立刻掐断，实际 {took:.2f}s"
        assert "first shot missed" in caplog.text and "landed after" in caplog.text
    finally:
        guard.finish()
        guard.join(3)
        client.close()


def test_missed_shot_leaves_the_pool_and_the_connection_alone(hang):
    """打空时不动连接池：池没关、那条在建的连接还在池里——不然它从此找不到。"""
    flag = threading.Event()
    flag.set()
    backend = _SlowConnectBackend(1.2)
    client = _client(backend)
    guard = _guard(flag)
    guard.start(client)
    thread, out = _post_in_thread(client, f"http://127.0.0.1:{hang.server_address[1]}/v1")
    try:
        assert backend.entered.wait(3)
        time.sleep(0.4)              # 看护已经开过枪（打空）、连接还在建
        assert guard.abort
        pool = client._transport._pool
        # httpcore 的 pool.close() 不留「已关」标记，它的效果就是把连接全摘走
        # （_connections 清空）——所以断言的是：在建的那条连接还留在池里。
        assert pool._connections, "打空不该清连接池：在建的那条连接得还在池里，否则以后再也找不到"
        assert pool._connections[0]._connection is None, "此刻确实还在建连（看护够不着的阶段）"
        assert not client.is_closed, "打空不该关 client"
        assert not out["done"].is_set()
    finally:
        guard.finish()
        guard.join(3)
        client.close()


def test_stale_before_send_drops_the_call_without_touching_the_network(hang):
    """发包前最后一眼：有人在叫 → 不发这一包，服务器一条请求都收不到。"""
    flag = threading.Event()
    flag.set()
    client = _client()
    guard = _guard(flag)
    guard.start(client)
    try:
        assert guard.stale_before_send() is True
        assert guard.abort
        time.sleep(0.1)
        assert hang.requests == []
        assert not client.is_closed, "看护不关 client（开关归调用的主人）"
    finally:
        guard.finish()
        guard.join(3)
        client.close()
    assert not guard._thread.is_alive()


def test_nobody_calls_the_call_runs_untouched(reply):
    """没人叫：看护不立契、不碰连接，调用照常完成。"""
    flag = threading.Event()
    client = _client()
    guard = _guard(flag)
    guard.start(client)
    thread, out = _post_in_thread(client, f"http://127.0.0.1:{reply.server_address[1]}/v1")
    try:
        assert out["done"].wait(5) and out.get("result") == "ok", out
        assert guard.abort is False
        assert not client.is_closed
        assert guard.stale_before_send() is False
    finally:
        guard.finish()
        guard.join(3)
        client.close()
    assert not guard._thread.is_alive()


def test_cancel_flag_cuts_the_in_flight_call(hang):
    """进程内取消（同一条契约的另一个入口）：立契并掐断。"""
    cancel = threading.Event()
    client = _client()
    guard = _guard(threading.Event(), cancelled=cancel.is_set)
    guard.start(client)
    thread, out = _post_in_thread(client, f"http://127.0.0.1:{hang.server_address[1]}/v1")
    try:
        assert hang.got.wait(5)
        cancel.set()
        fire_arrival(_IID)
        assert out["done"].wait(3) and out.get("exc") in _CUT_ERRORS, out
        assert guard.abort
    finally:
        guard.finish()
        guard.join(3)
        client.close()


def test_missed_bell_is_caught_by_the_poll(hang):
    """门铃丢了只退回一个轮询周期：不按铃也该在 1 秒内掐断。"""
    flag = threading.Event()
    client = _client()
    guard = _guard(flag)
    guard.start(client)
    thread, out = _post_in_thread(client, f"http://127.0.0.1:{hang.server_address[1]}/v1")
    try:
        assert hang.got.wait(5)
        called_at = time.monotonic()
        flag.set()                   # 故意不按铃
        assert out["done"].wait(3) and out.get("exc") in _CUT_ERRORS, out
        assert time.monotonic() - called_at < 1.5
    finally:
        guard.finish()
        guard.join(3)
        client.close()


def test_shutdown_reports_whether_it_reached_a_socket(hang, reply):
    """掐连接原语：没连接 / 已收走 → 0；连接建好 → ≥1。None 也不炸。"""
    assert shutdown_inflight_sockets(None) == 0
    client = _client()
    assert shutdown_inflight_sockets(client) == 0
    port = hang.server_address[1]
    thread, out = _post_in_thread(client, f"http://127.0.0.1:{port}/v1")
    try:
        assert hang.got.wait(5)
        assert shutdown_inflight_sockets(client) >= 1
        assert out["done"].wait(3) and out.get("exc") in _CUT_ERRORS, out
    finally:
        client.close()
    assert shutdown_inflight_sockets(client) == 0


def test_guard_that_breaks_leaves_a_trace_and_the_call_alone(reply, caplog):
    """看护自己是旁路：它的「有人在叫」查询炸了，只留痕，不拖累在飞调用。"""
    caplog.set_level(logging.WARNING, logger="infrastructure.ai.llm_call_guard")

    def _boom():
        raise RuntimeError("queue unavailable")

    client = _client()
    guard = PreemptGuard(instance_id=_IID, cancelled=lambda: False, has_new_event=_boom)
    guard.start(client)
    thread, out = _post_in_thread(client, f"http://127.0.0.1:{reply.server_address[1]}/v1")
    try:
        assert out["done"].wait(5) and out.get("result") == "ok", out
        guard.join(3)
        assert "LLM preempt guard failed" in caplog.text
        assert guard.abort is False
    finally:
        guard.finish()
        client.close()


# ── B. 穿过 AIAgent._chat 的整链 ──────────────────────────────────────────

@pytest.fixture(autouse=True)
def _clean_circuit_gate(monkeypatch):
    """账号熔断闸短路（真实配置读盘不进测试）。"""
    monkeypatch.setattr(
        "infrastructure.budget.circuit_breaker.is_tripped",
        lambda key: (False, {}),
    )


def _stub_agent(monkeypatch, tmp_path, port: str):
    """只验证网络层的 AIAgent：注入链打桩，端点指到本机测试服务器；
    抢占清单非空、有人在叫的查询换成一个开关。"""
    monkeypatch.setenv("DIGITAL_LIFE_API_READ_TIMEOUT", "30")
    monkeypatch.setenv("DIGITAL_LIFE_LLM_CALL_MAX_DURATION", "60")
    monkeypatch.setenv("DIGITAL_LIFE_LLM_STREAM", "0")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    from infrastructure.config import set_current_instance_id

    token = set_current_instance_id(_IID)
    monkeypatch.setattr(
        "infrastructure.config.get_app_instance_id", lambda instance_id=None: _IID
    )
    from infrastructure.ai.agent import AIAgent

    ag = AIAgent(
        model="test-model",
        base_url=f"http://127.0.0.1:{port}/v1",
        api_key="k",
        session_id="pg-test",
        logs_dir=tmp_path / "sessions",
    )
    ag._inject_signalled_events = lambda m: False
    ag._inject_due_db_events = lambda m: False
    ag._inject_entity_recall = lambda m: None
    ag._prune_orphan_recalls = lambda m: None
    ag.preempt_kinds = ["perception_signal"]
    ag.instance_id = _IID
    ag._cancel_event = threading.Event()
    flag = threading.Event()
    ag._oldest_unseen_preempt_event = lambda kinds: (1.0 if flag.is_set() else None)
    try:
        yield ag, flag
    finally:
        # yield 后置语句在 close()/GC 时会被 GeneratorExit 跳过——ContextVar
        # 复位必须放进生成器内 try/finally（见 test_llm_call_watchdog）。
        from infrastructure.config import reset_current_instance_id

        reset_current_instance_id(token)


def _chat_in_thread(ag) -> tuple[threading.Thread, dict]:
    out: dict = {"done": threading.Event()}

    def _run():
        try:
            out["result"] = ag._chat([{"role": "user", "content": "hi"}])
        except Exception as e:  # noqa: BLE001
            out["exc"] = e
        finally:
            out["done"].set()

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    return thread, out


def test_chat_cuts_the_in_flight_call_when_someone_calls(hang, monkeypatch, tmp_path):
    ag_gen = _stub_agent(monkeypatch, tmp_path, str(hang.server_address[1]))
    try:
        ag, flag = next(ag_gen)
        thread, out = _chat_in_thread(ag)
        assert hang.got.wait(8), "服务器没收到请求"
        called_at = time.monotonic()
        flag.set()
        fire_arrival(_IID)
        assert out["done"].wait(4), "在飞调用没被掐断"
        from infrastructure.ai.agent import ChatCancelled

        assert isinstance(out["exc"], ChatCancelled), out.get("exc") or out.get("result")
        assert time.monotonic() - called_at < 2.0
    finally:
        ag_gen.close()


def test_chat_drops_before_send_when_someone_is_already_waiting(hang, monkeypatch, tmp_path):
    """拼上下文那零点几秒里来的事件不在这包里：发包前发现有人在叫 → 不发。"""
    ag_gen = _stub_agent(monkeypatch, tmp_path, str(hang.server_address[1]))
    try:
        ag, flag = next(ag_gen)
        flag.set()                     # 不按铃：主人自己在发包前看队列
        thread, out = _chat_in_thread(ag)
        assert out["done"].wait(4), "发包前该直接放弃，不该把请求发出去等掐"
        from infrastructure.ai.agent import ChatCancelled

        assert isinstance(out["exc"], ChatCancelled), out.get("exc") or out.get("result")
        time.sleep(0.2)
        assert hang.requests == [], "这一包不该发出去"
    finally:
        ag_gen.close()


def test_chat_stream_path_drops_before_send_too(hang, monkeypatch, tmp_path):
    """流式路的发包点是另一处，同样过这一眼。"""
    monkeypatch.setenv("DIGITAL_LIFE_LLM_STREAM", "1")
    ag_gen = _stub_agent(monkeypatch, tmp_path, str(hang.server_address[1]))
    try:
        ag, flag = next(ag_gen)
        monkeypatch.setattr(type(ag._provider), "supports_stream", True, raising=False)
        flag.set()
        thread, out = _chat_in_thread(ag)
        assert out["done"].wait(4)
        from infrastructure.ai.agent import ChatCancelled

        assert isinstance(out["exc"], ChatCancelled), out.get("exc") or out.get("result")
        time.sleep(0.2)
        assert hang.requests == []
    finally:
        ag_gen.close()


def test_chat_missed_shot_ends_as_soon_as_the_connection_is_up(hang, monkeypatch, tmp_path):
    """整链复现本次病灶：事件落在「包已发出、连接还没建好」的缝里 → 连接一建好就掐。"""
    backend = _SlowConnectBackend(0.5)
    original = httpx.Client._init_transport

    def _slow(self, *args, **kwargs):
        transport = original(self, *args, **kwargs)
        transport._pool.close()
        transport._pool = httpcore.ConnectionPool(network_backend=backend)
        return transport

    monkeypatch.setattr(httpx.Client, "_init_transport", _slow)
    ag_gen = _stub_agent(monkeypatch, tmp_path, str(hang.server_address[1]))
    try:
        ag, flag = next(ag_gen)

        def _call_mid_connect():
            backend.entered.wait(5)
            flag.set()                 # 不按铃也行：看护 0.2s 轮询兜底
            fire_arrival(_IID)

        threading.Thread(target=_call_mid_connect, daemon=True).start()
        t0 = time.monotonic()
        thread, out = _chat_in_thread(ag)
        assert out["done"].wait(8), "打空后调用一直没结束（老行为：干等到读超时）"
        took = time.monotonic() - t0
        from infrastructure.ai.agent import ChatCancelled

        assert isinstance(out["exc"], ChatCancelled), out.get("exc") or out.get("result")
        assert took < 3.0, f"应在连接建好（0.5s）后立刻掐断，实际 {took:.2f}s"
    finally:
        ag_gen.close()


def test_chat_with_nobody_calling_is_untouched(reply, monkeypatch, tmp_path):
    from infrastructure.ai.agent import ChatCancelled

    ag_gen = _stub_agent(monkeypatch, tmp_path, str(reply.server_address[1]))
    try:
        ag, flag = next(ag_gen)
        out = ag._chat([{"role": "user", "content": "hi"}])
        assert out["message"]["content"] == "ok"
        assert not isinstance(out, ChatCancelled)
        assert len(reply.requests) == 1
    finally:
        ag_gen.close()


def test_watchdog_hard_close_still_works(hang):
    """墙钟看门狗那条出口没被动到：预算耗尽照样连池一起收。"""
    from infrastructure.ai.agent import _force_close_client

    client = _client()
    thread, out = _post_in_thread(client, f"http://127.0.0.1:{hang.server_address[1]}/v1")
    try:
        assert hang.got.wait(5)
        _force_close_client(client)
        assert out["done"].wait(3) and out.get("exc") in _CUT_ERRORS, out
        assert client.is_closed
    finally:
        client.close()
