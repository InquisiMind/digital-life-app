"""端到端走一遍（模拟对方）：从微信会话行的一道未读，走到 agent 收到消息；agent 回一条，
再走回通知和审计，最后从审计反着走回消息来源。

这里没有真微信、没有真引擎，但两头之外全是真代码：
- 源头是「假微信」的一行会话（未读 + 预览）——这是模块能从微信拿到的最早信息；
- 出口是一个**真的本机 HTTP 假引擎**，照引擎的契约回话（401/403/409/201、instance 定向、
  event_id、订阅闸），扮演「那边有个收的 agent」；
- 中间是真 watcher、真收件箱、真 RoutedPusher、真 urllib、真 IPC、真发送队列、真审计。
"""

from __future__ import annotations

import http.server
import json
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from operator_helpers import FTS, OTHER_CHAT, World, fake_operator

from desktop_operator.config import Config, EventPolicy
from desktop_operator.events.gateway import Gateway
from desktop_operator.service import ipc
from desktop_operator.service.operator import AGENT, HUMAN

TOKEN = "dlk_e2e_token"
AUTHORIZED = {"deskop.wechat_message", "deskop.send_finished"}
SESSION = "s-e2e-1"
INBOUND_PREVIEW = "在吗？晚上吃饭吗"
OUTBOUND_TEXT = "收到，晚上八点见"
CLIENT_ID = "e2e-1"


class FakeEngine:
    """引擎的网关契约：令牌 → 授权 → 订阅闸 → 定向/广播 → event_id。收到的每条都记下来。"""

    def __init__(self) -> None:
        self.instances: dict[str, set[str]] = {"xiaoman": set(AUTHORIZED)}
        """活跃实例和它们订阅的事件类型。agent id 必须在这里面才收得到定向事件。"""
        self.events: list[dict[str, Any]] = []
        self.headers: list[str] = []
        self._seq = 0
        self.lock = threading.Lock()

    def handle(self, path: str, headers: dict[str, str], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if path != "/module-gateway/v1/events":
            return 404, {"ok": False, "error": "not_found"}
        token = str(headers.get("Authorization") or "")
        with self.lock:
            self.headers.append(token)
        if token != f"Bearer {TOKEN}":
            return 401, {"ok": False, "error": "invalid_token"}
        type_id = str(body.get("type") or "")
        if type_id not in AUTHORIZED:
            return 403, {"ok": False, "error": "type_not_authorized"}
        payload = body.get("payload") or {}
        requested = str(body.get("instance") or "").strip()
        if requested == "*":
            targets = [iid for iid in sorted(self.instances) if type_id in self.instances[iid]]
            if not targets:
                return 409, {"ok": False, "error": "no_subscribed_instance"}
            ids = {iid: self._emit(type_id, payload, iid) for iid in targets}
            return 201, {"ok": True, "instances": sorted(ids), "event_ids": ids}
        target = requested if requested in self.instances else next(
            (iid for iid in sorted(self.instances) if iid.startswith(requested)), None) if requested else None
        if target is None:
            return 409, {"ok": False, "error": "no_active_instance"}
        if type_id not in self.instances[target]:
            # 在线但没订阅：引擎的管道会静默拦下，模块必须留着游标
            return 409, {"ok": False, "error": "rejected_by_pipeline"}
        return 201, {"ok": True, "event_id": self._emit(type_id, payload, target), "instance": target}

    def _emit(self, type_id: str, payload: dict[str, Any], instance: str) -> int:
        with self.lock:
            self._seq += 1
            self.events.append({"event_id": self._seq, "type": type_id, "instance": instance,
                                "payload": payload, "at": time.time()})
            return self._seq

    def of(self, type_id: str) -> list[dict[str, Any]]:
        with self.lock:
            return [item for item in self.events if item["type"] == type_id]


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802 - http.server 的命名
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = {}
        status, answer = self.server.engine.handle(self.path, dict(self.headers), body)  # type: ignore[attr-defined]
        data = json.dumps(answer, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_: Any) -> None:  # 安静：这是测试
        pass


def wait_until(fn, timeout: float = 6.0, interval: float = 0.02) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if fn():
            return True
        time.sleep(interval)
    return fn()


@pytest.fixture
def engine():
    fake = FakeEngine()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.engine = fake  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, name="fake-engine", daemon=True)
    thread.start()
    try:
        yield fake, server.server_address[1], server
    finally:
        server.shutdown()
        server.server_close()


def test_a_message_walks_the_whole_loop_both_ways(tmp_path, engine) -> None:
    fake, port, server = engine
    steps: list[str] = []

    def step(text: str) -> None:
        steps.append(text)

    config = Config(home=Path(tmp_path), events=EventPolicy(allowlist=(FTS,), poll_interval_s=0.05, debounce_s=0.2))
    world = World(current=OTHER_CHAT, visible=[FTS, OTHER_CHAT])
    operator, world, _, _ = fake_operator(config, world, watching=False, real_time=True)
    gateway = Gateway(url=f"http://127.0.0.1:{port}", token=TOKEN, origin="env")

    # 人先把 agent、放行、绑定都配好（真实用法的顺序）
    assert operator.dispatch("allow", {"chat": OTHER_CHAT}, caller=HUMAN)["ok"]
    created = operator.dispatch("agents", {"action": "add", "agent": "xiaoman", "chats": [OTHER_CHAT],
                                           "mode": "async"}, caller=HUMAN)["result"]
    key = created["key"]
    bound = operator.dispatch("bind", {"action": "add", "chat": OTHER_CHAT, "agent": "xiaoman",
                                       "session": SESSION}, caller=HUMAN)["result"]["binding"]
    step(f"0 准备：放行 {OTHER_CHAT}；agent xiaoman 只许发它；绑定 {bound['id']}：{OTHER_CHAT} → xiaoman/{SESSION}")

    # Unix 套接字路径有长度上限（~104 字节），pytest 的 tmp_path 太长：放到 /tmp 下的短目录
    short_dir = Path(tempfile.mkdtemp(prefix="dk-e2e-", dir="/tmp"))
    socket_path = short_dir / "d.sock"
    local_server = ipc.Server(operator, socket_path, shutdown_code=0)
    local_server.open()
    serving = threading.Thread(target=local_server.serve_forever, name="ipc-server", daemon=True)
    serving.start()

    try:
        started = operator.start(gateway=gateway)
        assert started["monitoring"] is True
        assert wait_until(lambda: operator.watcher.stats["ticks"] >= 1, timeout=3.0)  # 先读一遍基线
        assert wait_until(lambda: isinstance(operator._pusher, object) and operator._pusher.cursors, timeout=3.0)
        step("1 监控启动：监听线程建立基线；按绑定组装的定向推送线程就位（游标已初始化）")

        # —— 从头开始：微信会话行出现一道未读 + 预览（模块能拿到的最早信号）——
        world.unread = {OTHER_CHAT: 1, FTS: 0}
        world.previews = {OTHER_CHAT: INBOUND_PREVIEW}
        assert wait_until(lambda: fake.of("deskop.wechat_message"), timeout=6.0)
        inbound = fake.of("deskop.wechat_message")[0]
        step(f"2 信号进：假微信里 {OTHER_CHAT} 未读 1、预览「{INBOUND_PREVIEW}」→ 监听线程读到了")

        payload = inbound["payload"]
        assert inbound["instance"] == "xiaoman"  # 定向，不是广播
        assert payload["chat"] == OTHER_CHAT and payload["agent_id"] == "xiaoman" and payload["session_id"] == SESSION
        assert payload["text"] == INBOUND_PREVIEW and payload["kind"] == "preview"
        assert payload["seq"] >= 1
        step(f"3 投递：真 HTTP 到假引擎，instance=xiaoman（定向），payload 带占位符 "
             f"agent_id={payload['agent_id']} session_id={payload['session_id']}，event_id={inbound['event_id']}")

        # —— 那边假装有个 agent 收到了：从自己的「收件箱」读出来这行文字 ——
        assert any("Bearer " + TOKEN == h for h in fake.headers)  # 令牌真的带上了
        received = [e for e in fake.of("deskop.wechat_message") if e["instance"] == "xiaoman"]
        assert received and received[0]["payload"]["text"] == INBOUND_PREVIEW
        step("4 agent 收到：假引擎里 xiaoman 的收件箱有这条，正文与预览一致、令牌校验通过")

        # —— agent 回一条：经 IPC（就是 MCP 走的那条路）带身份提交，async 立刻回执 ——
        ack_started = time.perf_counter()
        ack = ipc.call(socket_path, "send_message",
                       {"chat": OTHER_CHAT, "text": OUTBOUND_TEXT, "client_msg_id": CLIENT_ID,
                        "agent": "xiaoman", "agent_key": key, "session": SESSION, "mode": "async"},
                       caller=AGENT, timeout_s=30.0)
        ack_seconds = time.perf_counter() - ack_started
        assert ack["ok"], ack
        job = ack["result"]
        assert job["state"] == "queued" and job["msg_id"].startswith("m") and job["trace_id"].startswith("t")
        assert job["note"] == "消息排队中，请稍等" and ack_seconds < 1.0
        step(f"5 提交：IPC 带 agent_key 入队，{ack_seconds:.3f}s 拿回 {job['state']} / {job['msg_id']} / trace {job['trace_id']}")

        # —— 队列 worker 真发（假微信里逐字打进去），发完通知投给 agent ——
        assert wait_until(lambda: any(e["payload"].get("msg_id") == job["msg_id"] for e in fake.of("deskop.send_finished")),
                          timeout=10.0)
        finished = [e for e in fake.of("deskop.send_finished") if e["payload"].get("msg_id") == job["msg_id"]][0]
        assert finished["instance"] == "xiaoman"
        assert finished["payload"]["state"] == "sent" and finished["payload"]["result_state"] == "sent"
        assert finished["payload"]["session_id"] == SESSION and finished["payload"]["agent_id"] == "xiaoman"
        assert world.chats[OTHER_CHAT][-1] == ("right", OUTBOUND_TEXT)
        step(f"6 发出：队列 worker 发送并核实，假微信里 {OTHER_CHAT} 末尾出现「{OUTBOUND_TEXT}」")
        step(f"7 回执到 agent：假引擎收到 send_finished（instance=xiaoman，event_id={finished['event_id']}，state=sent）")

        result = ipc.call(socket_path, "send_result", {"msg_id": job["msg_id"]}, caller=AGENT)["result"]
        assert result["state"] == "sent" and result["chat"] == OTHER_CHAT and result["pending"] is False
        step("8 查询：wechat_send_result 复核 sent、会话对得上、没有待办")

        # —— 从尾到头：从通知的 msg_id 走回消息来源 ——
        chain = ipc.call(socket_path, "audit", {"trace_id": job["trace_id"]}, caller=AGENT)["result"]["records"]
        actions = [item["action"] for item in chain]
        assert actions == ["submit", "start", "finish", "notify"], actions
        assert all(item["msg_id"] == job["msg_id"] for item in chain)
        notify = chain[-1]
        assert (notify.get("detail") or {}).get("answer", {}).get("ok") is True
        assert (notify.get("detail") or {}).get("answer", {}).get("event_id") == finished["event_id"]
        step(f"9 反向一：audit --trace {job['trace_id']} 串起 submit→start→finish→notify，通知送达（event_id={finished['event_id']}）")

        deliver = [item for item in ipc.call(socket_path, "audit", {"limit": 200}, caller=AGENT)["result"]["records"]
                   if item["action"] == "deliver" and item["agent"] == "xiaoman"]
        assert deliver, "投递记录应在审计里"
        event_seq = deliver[0]["event_seq"]
        assert deliver[0]["chat"].startswith("S(")  # 名单外会话名在审计里是掩码
        source = [event for event in operator.inbox.since(0) if event.seq == event_seq]
        assert source and source[0].chat == OTHER_CHAT and source[0].kind == "preview"
        assert source[0].text == INBOUND_PREVIEW
        step(f"10 反向二：审计 deliver.event_seq={event_seq} 回到收件箱，还原出「{source[0].text}」（{source[0].chat}，preview）")

        # —— 幂等：同一个 client_msg_id 再交一次，不再发、不再通知 ——
        before = len(fake.of("deskop.send_finished"))
        again = ipc.call(socket_path, "send_message",
                         {"chat": OTHER_CHAT, "text": OUTBOUND_TEXT, "client_msg_id": CLIENT_ID,
                          "agent": "xiaoman", "agent_key": key, "session": SESSION, "mode": "async"},
                         caller=AGENT)["result"]
        assert again["replayed"] is True and again["msg_id"] == job["msg_id"]
        time.sleep(0.4)
        assert len(fake.of("deskop.send_finished")) == before
        assert world.chats[OTHER_CHAT][-1] == ("right", OUTBOUND_TEXT)
        step("11 幂等：同 client_msg_id 再交，回 replayed，未重发、未重复通知")
    finally:
        operator.close()
        local_server.close()
        serving.join(timeout=2.0)
        shutil.rmtree(short_dir, ignore_errors=True)

    print("\n--- 走了一遍（头 → 尾 → 头）---")
    for line in steps:
        print(line)
    assert len(steps) == 12


def test_a_bound_agent_that_was_not_subscribed_yet_gets_it_after_it_subscribes(tmp_path, engine) -> None:
    """那边在线但还没订阅：不能当送到。游标留着，等它订阅了，同一条补投过去。"""
    fake, port, server = engine
    fake.instances = {"xiaoman": set()}  # 在线（实例 id 对得上），但什么事件都没订阅
    config = Config(home=Path(tmp_path), events=EventPolicy(allowlist=(FTS,), poll_interval_s=0.05, debounce_s=0.2))
    operator, world, _, _ = fake_operator(config, World(current=OTHER_CHAT, visible=[FTS, OTHER_CHAT]),
                                          watching=False, real_time=True)
    gateway = Gateway(url=f"http://127.0.0.1:{port}", token=TOKEN, origin="env")
    try:
        assert operator.dispatch("allow", {"chat": OTHER_CHAT}, caller=HUMAN)["ok"]
        operator.dispatch("agents", {"action": "add", "agent": "xiaoman", "chats": [OTHER_CHAT]}, caller=HUMAN)
        operator.dispatch("bind", {"action": "add", "chat": OTHER_CHAT, "agent": "xiaoman", "session": SESSION}, caller=HUMAN)
        operator.start(gateway=gateway)
        assert wait_until(lambda: operator.watcher.stats["ticks"] >= 1, timeout=3.0)  # 基线先读一遍
        assert wait_until(lambda: operator._pusher.cursors, timeout=3.0)
        world.unread = {OTHER_CHAT: 1}
        world.previews = {OTHER_CHAT: INBOUND_PREVIEW}
        # 订阅闸拦下：409 rejected_by_pipeline → 不算送到，游标停在原地，延迟计数加一
        assert wait_until(lambda: operator._pusher.undelivered >= 1, timeout=6.0)
        assert fake.of("deskop.wechat_message") == []
        stuck = operator._pusher.cursors["xiaoman"]
        assert stuck == 0
        # 审计写在计数之后（同一轮里）：等它落，别把「还没写」当「没写」
        assert wait_until(lambda: any(item["action"] == "deliver_undelivered" and item["chat"].startswith("S(")
                                      for item in ipc_records(operator)), timeout=3.0)

        # 那边订阅上：同一条事件补投过去，游标前进
        fake.instances["xiaoman"] = set(AUTHORIZED)
        assert wait_until(lambda: fake.of("deskop.wechat_message"), timeout=6.0)
        got = fake.of("deskop.wechat_message")[0]
        assert got["instance"] == "xiaoman" and got["payload"]["text"] == INBOUND_PREVIEW
        assert operator._pusher.cursors["xiaoman"] >= 1
        # 投递顺序是「先推、再推进游标、后写审计」：游标到位时审计可能还差那一次写，等它落
        assert wait_until(lambda: any(item["action"] == "deliver" and item["agent"] == "xiaoman"
                                      for item in ipc_records(operator)), timeout=3.0)
    finally:
        operator.close()


def ipc_records(operator) -> list[dict[str, Any]]:
    return operator.dispatch("audit", {"limit": 200}, caller=AGENT)["result"]["records"]
