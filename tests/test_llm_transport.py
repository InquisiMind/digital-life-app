"""模型连接保温行为锁（2026-12-25，zhp 点头的两件工程改动之一）。

以前 `_chat` 每次调用新建 httpx.Client，每次都付一遍 TCP + TLS 握手（真机
130 毫秒）。现在一次调用借一条连接、用完健康才还（infrastructure/ai/llm_transport
三条规矩）。锁：
  1. 连着两次借用走同一条连接；借出期间互不相同（独占）；
  2. 出错 / 被强制关掉 / 对端已关 / 闲置过期 / fork 之后的连接不还、不借；
  3. 池有上限；替身永不入池；开关关掉回到每次新建；
  4. 「热连接被对端收走」的判据：连接层面的失败 + 对端还没开始回；
  5. `_chat` 端到端：两次调用一条连接；还没开始回就断 → 当场重发一次、
     不退避（流式/非流式、直接关/重置都一样）；回了一半才断或新连接也死 →
     回到原来的退避重试。
"""
from __future__ import annotations

import json
import os
import socket
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from infrastructure.ai import llm_transport as T

_SSE_TAIL = (
    b'data: {"choices":[{"delta":{"content":"%s"},"finish_reason":null}]}\n\n'
    b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
    b'data: [DONE]\n\n'
)


class _Server:
    """本机 HTTP/1.1 长连接服务器：数连接、数请求。

    ``drop_on`` = {第 n 个请求: "fin" | "rst"}：收下请求、一个字节不回就断（直接关 / 重置）。
    ``reset_mid`` = {第 n 个请求, ...}：回了响应头和半截正文，再重置（回了一半才断）。
    ``sse``：按 SSE 流式回（给走流式路的 agent 用）。
    """

    def __init__(self, *, drop_on=None, reset_mid=(), close_after_response: bool = False,
                 sse: bool = False):
        self.connections = 0
        self.requests = 0
        self.drop_on = dict(drop_on or {})
        self.reset_mid = set(reset_mid)
        self.close_after_response = close_after_response
        self.sse = sse
        state = self

        class _H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self):
                super().setup()
                state.connections += 1

            def _rst_and_close(self):
                self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                                           struct.pack("ii", 1, 0))
                self.close_connection = True
                self.connection.close()

            def do_POST(self):  # noqa: N802
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                state.requests += 1
                n = state.requests
                how = state.drop_on.get(n)
                if how:
                    if how == "rst":
                        self._rst_and_close()
                    else:
                        self.close_connection = True
                        self.connection.close()
                    return
                if n in state.reset_mid:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", "400")
                    self.end_headers()
                    self.wfile.write(_SSE_TAIL[:60])
                    self.wfile.flush()
                    self._rst_and_close()
                    return
                if state.sse:
                    body = _SSE_TAIL % f"ok{n}".encode()
                    ctype = "text/event-stream"
                else:
                    body = json.dumps(
                        {"choices": [{"message": {"role": "assistant", "content": f"ok{n}"}}]}
                    ).encode()
                    ctype = "application/json"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                if state.close_after_response:
                    self.close_connection = True

            def log_message(self, *a):
                pass

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
        self._srv.daemon_threads = True
        threading.Thread(target=self._srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self._srv.server_address[1]}/v1/chat/completions"

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()


@pytest.fixture(autouse=True)
def _clean_pool(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("DIGITAL_LIFE_LLM_CONN_REUSE", raising=False)
    monkeypatch.delenv("DIGITAL_LIFE_LLM_KEEPALIVE_S", raising=False)
    # 系统代理免疫：到 127.0.0.1 的请求别被 Clash 之类改道
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    T.reset()
    yield
    T.reset()


@pytest.fixture
def srv():
    s = _Server()
    yield s
    s.close()


def _make() -> httpx.Client:
    return httpx.Client(timeout=5.0, limits=T.limits())


def test_second_lease_reuses_the_warm_connection(srv):
    with T.lease(_make) as a:
        assert a.reused is False
        assert a.client.post(srv.url, json={}).status_code == 200
    with T.lease(_make) as b:
        assert b.reused is True, "上一次用完还回来的连接应该被这一次借到"
        assert b.client is a.client
        b.client.post(srv.url, json={})
    with T.lease(_make) as c:
        assert c.reused is True, "还回去还能接着借"
        c.client.post(srv.url, json={})
    assert srv.requests == 3 and srv.connections == 1, "三次请求应走同一条连接"


def test_concurrent_leases_are_distinct(srv):
    with T.lease(_make) as a, T.lease(_make) as b:
        assert a.client is not b.client, "借出期间必须独占"
        assert b.reused is False
        a.client.post(srv.url, json={})
        b.client.post(srv.url, json={})
    assert srv.connections == 2


@pytest.mark.parametrize("case", ["drop", "force_close", "server_closes", "expired"])
def test_unhealthy_connections_are_never_returned_or_taken(srv, monkeypatch, case):
    if case == "server_closes":
        srv.close_after_response = True
    if case == "expired":
        monkeypatch.setenv("DIGITAL_LIFE_LLM_KEEPALIVE_S", "0.05")
    with T.lease(_make) as a:
        assert a.reused is False
        if case == "drop":
            srv.drop_on = {1: "fin"}
            with pytest.raises(httpx.RemoteProtocolError):
                a.client.post(srv.url, json={})
        else:
            a.client.post(srv.url, json={})
            if case == "force_close":
                from infrastructure.ai.agent import _force_close_client

                _force_close_client(a.client)       # 墙钟看门狗干的就这件事
    if case == "expired":
        time.sleep(0.12)
    if case == "server_closes":
        time.sleep(0.05)                            # 等 FIN 到
    with T.lease(_make) as b:
        assert b.reused is False, f"{case}：坏连接不许再借出去"
        assert b.client is not a.client
        b.client.post(srv.url, json={})
    assert srv.connections == 2


def test_pid_change_reaps_the_pool(srv, monkeypatch):
    with T.lease(_make) as a:
        a.client.post(srv.url, json={})
    assert T.warm_count() == 1
    old = T._warm[0]
    real_pid = os.getpid()
    monkeypatch.setattr(os, "getpid", lambda: real_pid + 1)   # fork 出来的子进程
    with T.lease(_make) as l:
        assert l.reused is False, "子进程手里的 socket 是父进程的，不能接着用"
        l.client.post(srv.url, json={})
    assert old.is_closed
    assert srv.connections == 2


def test_warm_pool_is_capped(srv):
    with T.lease(_make) as a, T.lease(_make) as b, T.lease(_make) as c:
        for l in (a, b, c):
            assert l.reused is False
            l.client.post(srv.url, json={})
    assert T.warm_count() == T.WARM_MAX == 2
    assert sum(1 for l in (a, b, c) if l.client.is_closed) == 1, "多出来的那个关掉"


def test_fakes_are_never_pooled(srv):
    class _Fake:
        closed = False

        def close(self):
            self.closed = True

    class _Angry:
        def close(self):
            raise RuntimeError("替身不肯关")

    fake = _Fake()
    with T.lease(lambda: fake) as l:
        assert l.client is fake and l.reused is False
    assert fake.closed and T.warm_count() == 0
    with T.lease(lambda: _Angry()) as l:
        pass
    assert T.warm_count() == 0


def test_switch_off_makes_every_connection_new(srv, monkeypatch):
    monkeypatch.setenv("DIGITAL_LIFE_LLM_CONN_REUSE", "0")
    for _ in range(2):
        with T.lease(_make) as l:
            assert l.reused is False
            l.client.post(srv.url, json={})
    assert srv.connections == 2 and T.warm_count() == 0


def test_dead_keepalive_needs_connection_failure_before_any_response():
    mark = "Server disconnected without sending a response."
    reset = httpx.ReadError("[Errno 54] Connection reset by peer")
    assert T.is_dead_keepalive(httpx.RemoteProtocolError(mark))
    assert T.is_dead_keepalive(reset), "裸 HTTP 下重置报的是 ReadError，也是没开始回就断"
    assert T.is_dead_keepalive(httpx.ConnectError("Connection was closed by the server"))
    assert not T.is_dead_keepalive(httpx.RemoteProtocolError(mark), responding=True)
    assert not T.is_dead_keepalive(reset, responding=True), "回了一半才被重置不算"
    assert not T.is_dead_keepalive(httpx.RemoteProtocolError(
        "peer closed connection without sending complete message body (incomplete chunked read)"))
    assert not T.is_dead_keepalive(httpx.ReadTimeout("timed out")), "超时不算：对端可能正在生成"
    assert not T.is_dead_keepalive(httpx.RemoteProtocolError(mark[:30]))


def _stub_agent(monkeypatch, tmp_path, url: str, *, stream: bool):
    """只验证网络层的 AIAgent：端点指到本机服务器，无实例身份（不落任何账）。"""
    monkeypatch.setenv("DIGITAL_LIFE_LLM_STREAM", "1" if stream else "0")
    monkeypatch.setenv("DIGITAL_LIFE_API_READ_TIMEOUT", "30")
    monkeypatch.setattr("infrastructure.config.get_app_instance_id", lambda instance_id=None: "")
    monkeypatch.setattr("domain.lifecycle.events.pop_due_events", lambda *a, **k: [])
    monkeypatch.setattr("domain.lifecycle.events.list_unconsumed_backlog", lambda *a, **k: [])
    from infrastructure.ai.agent import AIAgent

    ag = AIAgent(model="test-model", base_url=url.rsplit("/chat/completions", 1)[0],
                 api_key="k", session_id="conn-test", logs_dir=tmp_path / "sessions")
    monkeypatch.setattr(ag._provider, "supports_stream", stream, raising=False)
    ag._inject_signalled_events = lambda m: False
    ag._inject_due_db_events = lambda m: False
    ag._inject_entity_recall = lambda m: None
    ag._prune_orphan_recalls = lambda m: None
    return ag


def _chat(ag) -> str:
    return ag._chat([{"role": "user", "content": "hi"}])["message"]["content"]


def test_chat_reuses_one_connection_across_calls(srv, monkeypatch, tmp_path):
    ag = _stub_agent(monkeypatch, tmp_path, srv.url, stream=False)
    assert _chat(ag) == "ok1"
    assert _chat(ag) == "ok2"
    assert srv.requests == 2 and srv.connections == 1, "两次模型调用应走同一条连接"


@pytest.mark.parametrize("stream,how", [(False, "fin"), (False, "rst"), (True, "fin"), (True, "rst")])
def test_chat_resends_at_once_when_nothing_came_back(srv, monkeypatch, tmp_path, stream, how):
    srv.sse = stream
    srv.drop_on = {2: how}
    monkeypatch.setattr(time, "sleep",
                        lambda s: pytest.fail(f"还没开始回就断不该退避，却睡了 {s}s"))
    ag = _stub_agent(monkeypatch, tmp_path, srv.url, stream=stream)
    assert _chat(ag) == "ok1"
    t0 = time.monotonic()
    assert _chat(ag) == "ok3", "热连接被收走后应换新连接当场重发"
    assert time.monotonic() - t0 < 3.0
    assert srv.requests == 3 and srv.connections == 2


def test_chat_falls_back_to_backoff_when_the_fresh_connection_dies_too(srv, monkeypatch, tmp_path):
    srv.drop_on = {2: "fin", 3: "fin"}
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    ag = _stub_agent(monkeypatch, tmp_path, srv.url, stream=False)
    assert _chat(ag) == "ok1"
    assert _chat(ag) == "ok4"
    assert sleeps == [10.0], "新连接也死 = 真网络故障，回到原来的退避重试（10/20/40）"
    assert srv.requests == 4 and srv.connections == 3


def test_chat_does_not_resend_at_once_when_cut_mid_response(srv, monkeypatch, tmp_path):
    srv.sse = True
    srv.reset_mid = {2}
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    ag = _stub_agent(monkeypatch, tmp_path, srv.url, stream=True)
    assert _chat(ag) == "ok1"
    assert _chat(ag) == "ok3"
    assert sleeps == [10.0], "回了一半才断：内容可能已经出声，走原来的退避重试"
    assert srv.requests == 3
