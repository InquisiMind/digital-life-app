"""监控：谁开的、盯什么、怎么推给引擎、引擎拒收怎么办。底下是假的微信和假的引擎，不碰网络。"""

from __future__ import annotations

import io
import json
import threading
import time
import urllib.error
from pathlib import Path

import pytest
from operator_helpers import FTS, OTHER_CHAT, World, fake_operator

from desktop_operator.config import Config, EventPolicy
from desktop_operator.service.operator import Operator
from desktop_operator.events import engine as gateway, pusher as pusher_module
from desktop_operator.events.engine import Gateway, Rejected, Unreachable
from desktop_operator.events.inbox import InboundEvent, Inbox
from desktop_operator.events.pusher import EventPusher, load_cursor, payload_of
from desktop_operator.service import operator as operator_module
from desktop_operator.service.operator import AGENT, HUMAN

ENGINE = Gateway(url="http://127.0.0.1:8642", token="dlk_secret", origin="env")
NOW = time.time()


def wait_until(fn, timeout=5.0, interval=0.02) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if fn():
            return True
        time.sleep(interval)
    return fn()


def standby(home, **extra):
    """一个待命的 Operator：没带凭据、用真时钟（去抖要真的过），推事件的口子换成记在 sent 里。"""
    sent: list[dict] = []
    config = Config(home=Path(home), events=EventPolicy(poll_interval_s=0.05, debounce_s=0.2))
    operator, world, clock, _ = fake_operator(config, World(current=OTHER_CHAT, visible=[FTS, OTHER_CHAT]), watching=False, real_time=True,
                                              send_event=lambda g, p: sent.append(p) or {"ok": True}, **extra)
    operator.sent, operator.world, operator.clock = sent, world, clock
    return operator


@pytest.fixture(autouse=True)
def brisk(monkeypatch):
    """后台循环都调快，测试不用真等。"""
    monkeypatch.setattr(operator_module, "MAINTENANCE_S", 0.05)
    monkeypatch.setattr(pusher_module, "IDLE_S", 0.02)


# ---- 凭据 ------------------------------------------------------------------------------------


def test_credentials_in_the_environment_mean_monitoring() -> None:
    assert gateway.from_env({}) is None and gateway.from_env({"DL_GATEWAY_URL": "http://x:1"}) is None  # 没令牌 = 待命
    assert gateway.from_env({"DL_MODULE_TOKEN": " t ", "DL_GATEWAY_URL": "http://127.0.0.1:9000/"}) == Gateway("http://127.0.0.1:9000", "t", "env")
    assert gateway.from_env({"DL_MODULE_TOKEN": "t"}).url == gateway.DEFAULT_GATEWAY
    assert gateway.normalize_url("127.0.0.1:8642/x/") == "http://127.0.0.1:8642/x" and gateway.normalize_url("  ") == ""


def test_saved_credentials_are_private_and_survive_a_restart(tmp_path) -> None:
    assert gateway.load_sink(tmp_path) is None
    gateway.save_sink(tmp_path, Gateway("http://127.0.0.1:8642", "secret", "manual"))
    assert (tmp_path / "gateway.json").stat().st_mode & 0o777 == 0o600
    assert gateway.load_sink(tmp_path) == Gateway("http://127.0.0.1:8642", "secret", "manual")
    gateway.clear_sink(tmp_path)
    gateway.clear_sink(tmp_path)  # 已经没了也不报错
    assert gateway.load_sink(tmp_path) is None
    (tmp_path / "gateway.json").write_text("{bad", encoding="utf-8")
    assert gateway.load_sink(tmp_path) is None
    assert Gateway.from_dict({"url": "x"}) is None  # 没令牌的记录不算数


# ---- 推事件 ----------------------------------------------------------------------------------


class _Reply(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def fake_engine(monkeypatch, answers):
    """假的 urllib：一个请求一个回话，按顺序来。answers 是 (地址里该有的片段, 状态码, 回话)，状态码 0 表示连不上。"""
    seen: list[dict] = []

    def urlopen(request, timeout=None):
        where, status, answer = answers.pop(0)
        assert where in request.full_url, (where, request.full_url)
        seen.append({"url": request.full_url, "method": request.get_method(), "auth": request.get_header("Authorization"),
                     "body": json.loads(request.data) if request.data else None, "timeout": timeout})
        if status == 0:
            raise urllib.error.URLError("connection refused")
        if status >= 400:
            raise urllib.error.HTTPError(request.full_url, status, "err", {}, io.BytesIO(json.dumps(answer).encode()))
        return _Reply(json.dumps(answer).encode())

    monkeypatch.setattr(gateway.urllib.request, "urlopen", urlopen)
    return seen


def test_an_event_goes_to_the_gateway_with_the_token_for_every_instance(monkeypatch) -> None:
    seen = fake_engine(monkeypatch, [("/module-gateway/v1/events", 201, {"ok": True, "instance": "*", "instances": ["a"]})])
    answer = gateway.push_event(ENGINE, {"kind": "preview", "chat": FTS, "text": "早"})
    assert answer["ok"] is True and answer["instances"] == ["a"]
    request = seen[0]
    assert request["url"] == "http://127.0.0.1:8642/module-gateway/v1/events" and request["method"] == "POST"
    assert request["auth"] == "Bearer dlk_secret" and request["timeout"] == 10.0
    assert request["body"] == {"type": "deskop.wechat_message", "payload": {"kind": "preview", "chat": FTS, "text": "早"}, "instance": "*"}


@pytest.mark.parametrize("status,answer,kind", [
    (401, {"ok": False, "error": "invalid_token"}, Rejected),
    (403, {"ok": False, "error": "module_disabled"}, Rejected),
    (404, {"ok": False, "error": "unknown_type"}, Rejected),
    (422, {"ok": False, "error": "payload_invalid"}, Rejected),
    (429, {"ok": False, "error": "rate_limited"}, Unreachable),
    (503, {}, Unreachable),
    (0, None, Unreachable),
])
def test_what_the_engine_says_decides_whether_to_try_again(monkeypatch, status, answer, kind) -> None:
    fake_engine(monkeypatch, [("/events", status, answer)])
    with pytest.raises(kind) as caught:
        gateway.push_event(ENGINE, {"kind": "preview"})
    assert "dlk_secret" not in str(caught.value)  # 令牌不进任何报错
    assert ("引擎拒收" in str(caught.value)) is (kind is Rejected)


def test_nobody_listening_is_not_a_failure(monkeypatch) -> None:
    fake_engine(monkeypatch, [("/events", 409, {"ok": False, "error": "no_subscribed_instance"})])
    assert gateway.push_event(ENGINE, {"kind": "preview"}) == {"ok": False, "error": "no_subscribed_instance"}


# ---- 自管监控：向引擎登记 ----------------------------------------------------------------------


def test_self_managed_monitoring_rotates_when_the_engine_already_knows_the_module(monkeypatch) -> None:
    seen = fake_engine(monkeypatch, [("/api/modules", 200, {"ok": True, "modules": [{"id": "town"}, {"id": "deskop"}]}),
                                     ("/api/modules/deskop/rotate", 200, {"ok": True, "token": "fresh"})])
    assert gateway.register("127.0.0.1:8642") == Gateway("http://127.0.0.1:8642", "fresh", "manual")
    assert [(s["method"], s["url"].rsplit("/", 1)[-1], s["body"]) for s in seen] == [("GET", "modules", None), ("POST", "rotate", None)]


def test_self_managed_monitoring_registers_when_the_engine_does_not_know_the_module_yet(monkeypatch) -> None:
    seen = fake_engine(monkeypatch, [("/api/modules", 200, {"ok": True, "modules": [{"id": "town"}]}),
                                     ("/api/modules", 201, {"ok": True, "token": "first"})])
    assert gateway.register("http://127.0.0.1:9000").token == "first"
    body = seen[1]["body"]
    assert body["name"] == "deskop" and body["rate_limit"] == 240 and "Mac 微信操作" in body["description"]
    assert [event["id"] for event in body["events"]] == ["deskop.wechat_message", "deskop.send_finished"]
    assert body["events"][0]["wake_prompt"] == "微信「{chat}」来消息了：{text}"  # 和模块目录里的 events.yaml 是同一份


def test_when_the_engine_cannot_register_the_reason_comes_back(monkeypatch) -> None:
    fake_engine(monkeypatch, [("/api/modules", 0, None)])
    with pytest.raises(Unreachable) as away:
        gateway.register("http://127.0.0.1:1")
    assert "http://127.0.0.1:1" in str(away.value)
    fake_engine(monkeypatch, [("/api/modules", 200, {"ok": True, "modules": [{"id": "deskop"}]}), ("/rotate", 200, {"ok": True})])
    with pytest.raises(gateway.GatewayError) as no_token:  # 引擎没给令牌
        gateway.register("http://127.0.0.1:1")
    assert no_token.value.code == "no_token"


def test_the_declaration_comes_from_the_module_files(monkeypatch) -> None:
    declaration = gateway.declaration()
    assert declaration["name"] == "deskop" and declaration["version"] and declaration["author"]
    assert set(declaration["events"][0]["payload_schema"]) == {"kind", "chat", "sender", "text", "preview", "seq", "ts",
                                                            "agent_id", "session_id", "account"}
    assert declaration["events"][1]["id"] == "deskop.send_finished"
    monkeypatch.setattr(gateway, "_yaml", lambda path: {})
    assert gateway.declaration()["events"] == [gateway.FALLBACK_EVENT]  # 找不到模块目录时退到内置的那一份


# ---- 推送线程 --------------------------------------------------------------------------------


def inbox_at(path: Path, *texts: str, ts: float = NOW) -> Inbox:
    """一个落了盘的收件箱。事件时间按 NOW 算，配下面 clock=lambda: NOW 的推送线程。"""
    inbox = Inbox(path)
    for text in texts:
        inbox.append(kind="preview", chat=FTS, text=text, preview=text, ts=ts)
    return inbox


def pusher_for(inbox: Inbox, send, **kwargs) -> EventPusher:
    return EventPusher(inbox, ENGINE, send=send, clock=lambda: NOW, **kwargs)


def test_the_first_push_starts_at_the_end_and_then_follows_in_order(tmp_path) -> None:
    inbox = inbox_at(tmp_path / "inbox.jsonl", "旧的")
    sent: list[dict] = []
    pusher = pusher_for(inbox, lambda g, p: sent.append(p) or {"ok": True}, state_path=tmp_path / "push.json")
    assert pusher.pump() is True and sent == [] and pusher.cursor == 1  # 第一次：从末尾起步，不翻旧账
    inbox.append(kind="message", chat=FTS, text="新的", ts=NOW + 1)
    inbox.append(kind="preview", chat=FTS, text="更新", sender="张三", preview="张三: 更新", unread=3, unread_delta=1, ts=NOW + 2)
    assert pusher.pump() is True
    assert sent == [
        {"kind": "message", "chat": FTS, "sender": "", "text": "新的", "preview": "", "seq": 2, "ts": round(NOW + 1, 3)},
        {"kind": "preview", "chat": FTS, "sender": "张三", "text": "更新", "preview": "张三: 更新", "seq": 3, "ts": round(NOW + 2, 3)},
    ]
    assert load_cursor(tmp_path / "push.json") == 3 and pusher.stats["pushed"] == 2
    assert "dlk_secret" not in repr(pusher)


def test_an_event_that_arrives_between_start_and_the_first_push_is_not_lost(tmp_path) -> None:
    """监控刚开的那一瞬：监听线程可能抢先产出一条真正新发生的事件，第一次推不能把它当旧账跳掉。"""
    inbox = inbox_at(tmp_path / "inbox.jsonl", "旧的")
    sent: list[str] = []
    pusher = pusher_for(inbox, lambda g, p: sent.append(p["text"]) or {"ok": True}, state_path=tmp_path / "push.json")
    inbox.append(kind="preview", chat=FTS, text="刚发生", ts=NOW)  # 构造之后、第一次 pump 之前进了收件箱
    assert pusher.pump() is True and sent == []  # 第一次 pump 只落起步点（起推锚=构造时的末尾 1）
    assert pusher.pump() is True  # 第二次推就该把它带出去，而不是当成旧账跳过
    assert sent == ["刚发生"] and load_cursor(tmp_path / "push.json") == 2


def test_a_restart_resumes_where_it_stopped_and_leaves_what_got_stale(tmp_path) -> None:
    inbox = inbox_at(tmp_path / "inbox.jsonl", "一", "二")
    now = NOW + pusher_module.CATCHUP_S + 1
    inbox.append(kind="preview", chat=FTS, text="新的", ts=now - 1)
    (tmp_path / "push.json").write_text(json.dumps({"pushed_seq": 1}), encoding="utf-8")  # 上次推到「一」
    sent: list[str] = []
    pusher = EventPusher(inbox, ENGINE, send=lambda g, p: sent.append(p["text"]) or {"ok": True}, clock=lambda: now,
                         state_path=tmp_path / "push.json")
    assert pusher.pump() is True and sent == ["新的"]  # 「二」落下太久了：陈账，跳过
    assert pusher.stats == {"pushed": 1, "dropped": 0, "failed": 0, "skipped": 1} and pusher.cursor == 3


def test_while_the_engine_is_away_events_wait_and_are_not_lost(tmp_path) -> None:
    inbox = inbox_at(tmp_path / "inbox.jsonl", "一")
    sent, away = [], [True]

    def send(gateway_, payload):
        sent.append(payload["text"])
        if away[0]:
            raise Unreachable("连不上")
        return {"ok": True}

    pusher = pusher_for(inbox, send, state_path=tmp_path / "push.json")
    pusher.pump()
    inbox.append(kind="preview", chat=FTS, text="二", ts=NOW + 1)
    inbox.append(kind="preview", chat=FTS, text="三", ts=NOW + 2)
    assert pusher.pump() is False and sent == ["二"] and pusher.cursor == 1 and pusher.stats["failed"] == 1
    away[0] = False
    assert pusher.pump() is True and sent == ["二", "二", "三"] and pusher.cursor == 3
    assert load_cursor(tmp_path / "push.json") == 3 and pusher.stats["failed"] == 1


def test_a_rejection_stops_the_pusher_and_tells_why(tmp_path) -> None:
    inbox = inbox_at(tmp_path / "inbox.jsonl", "一")
    notes: list[str] = []

    def send(gateway_, payload):
        raise Rejected("引擎拒收：令牌无效（HTTP 401 invalid_token）")

    pusher = pusher_for(inbox, send, on_rejected=notes.append)
    pusher.pump()
    inbox.append(kind="preview", chat=FTS, text="二")
    assert pusher.pump() is False and pusher.cursor == 1  # 这一条不算推过去
    assert pusher.rejected == "引擎拒收：令牌无效（HTTP 401 invalid_token）" and notes == [pusher.rejected]
    assert pusher.stats["failed"] == 1


def test_events_nobody_receives_are_skipped_not_retried(tmp_path) -> None:
    inbox = inbox_at(tmp_path / "inbox.jsonl")
    replies = iter([{"ok": False, "error": "no_subscribed_instance"}, {"ok": True}])
    pusher = pusher_for(inbox, lambda g, p: next(replies))
    pusher.pump()
    inbox.append(kind="preview", chat=FTS, text="一")
    inbox.append(kind="preview", chat=FTS, text="二")
    assert pusher.pump() is True and pusher.cursor == 2
    assert pusher.stats == {"pushed": 1, "dropped": 1, "failed": 0, "skipped": 0}


def test_long_text_is_cut_to_size() -> None:
    event = InboundEvent(seq=7, ts=1.5, kind="message", chat=FTS, text="长" * 1000, preview="长" * 1000)
    payload = payload_of(event)
    assert len(payload["text"]) == len(payload["preview"]) == pusher_module.TEXT_LIMIT
    assert payload["kind"] == "message" and payload["seq"] == 7 and payload["ts"] == 1.5


def test_the_thread_stops_promptly_and_never_pushes_after_that(tmp_path) -> None:
    inbox = inbox_at(tmp_path / "inbox.jsonl")
    sent: list[str] = []
    pusher = pusher_for(inbox, lambda g, p: sent.append(p["text"]) or {"ok": True})
    pusher.start()
    inbox.append(kind="preview", chat=FTS, text="一")
    assert wait_until(lambda: len(sent) == 1, timeout=2.0)
    pusher.stop()
    inbox.append(kind="preview", chat=FTS, text="二")
    time.sleep(0.15)
    assert pusher._thread is None and sent == ["一"]


# ---- 常驻服务：待命还是监控 --------------------------------------------------------------------


def test_a_standby_service_does_not_even_look_at_wechat(tmp_path) -> None:
    """被工具调用拉起来的待命服务：不读微信的会话列表，不盯消息。"""
    operator = standby(tmp_path)
    try:
        assert operator.start() == {"monitoring": False, "origin": "", "gateway": "", "note": operator_module.STANDBY_NOTE}
        time.sleep(0.2)
        assert operator.watcher.stats["ticks"] == 0 and operator.watcher._thread is None
        assert operator._driver is None and operator.sent == []
        facts = operator.dispatch("status", caller=AGENT)["result"]["monitor"]
        assert facts["watching"] is False and "deskop monitor on" in facts["note"]
    finally:
        operator.close()
    assert operator._keeper is None and operator.lock.held is False


def test_with_credentials_the_service_watches_and_pushes_what_comes_in(tmp_path) -> None:
    operator = standby(tmp_path)
    world = operator.world
    try:
        started = operator.start(sink=ENGINE)
        assert started == {"monitoring": True, "origin": "env", "kind": "engine", "gateway": ENGINE.url,
                           "event_type": "deskop.wechat_message", "chats": [FTS]}
        assert wait_until(lambda: operator.watcher.stats["ticks"] >= 1, timeout=2.0)  # 第一次读是基线
        world.unread.update({FTS: 2, OTHER_CHAT: 1})
        assert wait_until(lambda: len(operator.sent) == 1, timeout=3.0)
        assert operator.sent[0]["kind"] == "preview" and operator.sent[0]["chat"] == FTS  # 张三那行不在事件名单里，只计数
        assert operator.watcher.stats["ignored_chats"] == 1
        facts = operator.dispatch("status", caller=AGENT)["result"]["monitor"]
        assert facts["watching"] is True and facts["origin"] == "env" and facts["pusher"]["pushed"] == 1
        # 推送线程先记内存里的游标、再落盘；刚推完的那一瞬，盘上可能还差一次写。
        # 等它落完再比，别把「正在写」当成「没写」（12-11 实测的偶发就这一瞬）。
        assert wait_until(lambda: load_cursor(tmp_path / "push.json") == operator.inbox.latest_seq, timeout=2.0)
        assert facts["pushed_seq"] == operator.inbox.latest_seq
        assert "dlk_secret" not in json.dumps(operator.dispatch("status", caller=AGENT))  # 令牌不进给智能体看的东西

        assert operator.dispatch("monitor_off", {}, caller=HUMAN)["result"]["changed"] is True
        assert wait_until(lambda: operator.watcher._thread is None, timeout=2.0)
        world.unread[FTS] = 9
        time.sleep(0.3)
        assert len(operator.sent) == 1 and operator.dispatch("events", caller=AGENT)["result"]["watching"] is False
    finally:
        operator.close()


def test_monitor_on_without_a_token_asks_the_engine_and_remembers_it(tmp_path) -> None:
    operator = standby(tmp_path)
    asked: list[str] = []

    def registrar(url):
        asked.append(url)
        return Gateway(url, "from-engine", "manual")

    operator._registrar = registrar
    try:
        result = operator.dispatch("monitor_on", {"url": "127.0.0.1:9000"}, caller=HUMAN)
        assert result["ok"] and result["result"]["origin"] == "manual" and asked == ["http://127.0.0.1:9000"]
        assert gateway.load_sink(tmp_path) == operator._gateway == Gateway("http://127.0.0.1:9000", "from-engine", "manual")  # 人开的：重启后接着监控
        for method in ("monitor_on", "monitor_off"):
            assert operator.dispatch(method, {"url": "x", "token": "y"}, caller=AGENT)["error"]["code"] == "not_allowed"
        assert operator.dispatch("monitor_off", {}, caller=HUMAN)["result"] == {"monitoring": False, "changed": True, "origin": ""}
        assert operator.watcher._thread is None and gateway.load_sink(tmp_path) is None  # 人说了停：服务重启后不要自己再开
    finally:
        operator.close()
    assert operator.dispatch("monitor_on", {"url": "x", "token": "y", "extra": 1}, caller=HUMAN)["error"]["code"] == "bad_params"
    assert operator.dispatch("status", caller=AGENT)["result"]["monitor"] == {
        "watching": False, "origin": "", "gateway": "", "event_type": "deskop.wechat_message", "pushed_seq": None,
        "pusher": {"pushed": 0, "dropped": 0, "failed": 0, "skipped": 0}, "note": "监控没开：不盯微信消息。"}


def test_when_the_engine_cannot_be_reached_monitoring_does_not_start(tmp_path) -> None:
    operator = standby(tmp_path)

    def registrar(url):
        raise Unreachable(f"连不上引擎（{url}）：refused")

    operator._registrar = registrar
    response = operator.dispatch("monitor_on", {}, caller=HUMAN)
    assert response["ok"] is False and response["error"]["code"] == "gateway_unavailable"
    assert "http://127.0.0.1:8642" in response["error"]["message"] and "refused" in response["error"]["message"]
    assert operator._watching is False and operator.watcher._thread is None and gateway.load_sink(tmp_path) is None


def test_the_handover_payload_with_kind_and_secret_passes_validation(tmp_path) -> None:
    """交接口信（_hand_over 发的）带 kind/secret，必须登记在工具参数表里。

    12-11 实证：解耦加了订阅方种类却没登记参数表，交接全被 bad_params 拒——
    托管服务杀了之后监控再也交不回来。"""
    operator = standby(tmp_path)
    try:
        hand = {"kind": "engine", "url": ENGINE.url, "origin": "handover", "token": ENGINE.token, "secret": ""}
        result = operator.dispatch("monitor_on", hand, caller=HUMAN)
        assert result["ok"] and result["result"]["origin"] == "handover"
        assert operator.dispatch("monitor_off", {}, caller=HUMAN)["ok"]
        hook = dict(hand, kind="webhook", url="http://127.0.0.1:9000/hook", secret="k")
        result = operator.dispatch("monitor_on", hook, caller=HUMAN)
        assert result["ok"] and result["result"]["kind"] == "webhook"
    finally:
        operator.close()


def test_a_managed_service_refuses_a_handover_and_a_keeper_only_takes_back_its_own(tmp_path) -> None:
    operator = standby(tmp_path)
    hand = {"url": ENGINE.url, "token": "other", "origin": "handover"}
    try:
        operator.start(sink=ENGINE)
        assert operator.dispatch("monitor_on", hand, caller=HUMAN)["error"]["code"] == "already_managed"
        operator.monitor_off()
        assert operator.dispatch("monitor_on", hand, caller=HUMAN)["result"]["origin"] == "handover"
        assert gateway.load_sink(tmp_path) is None  # 转交来的不记盘：跟着引擎走，引擎说停就停
        assert operator.dispatch("monitor_off", {"origin": "env"}, caller=HUMAN)["result"] == {"monitoring": True, "changed": False, "origin": "handover"}
        assert operator._watching is True
        assert operator.dispatch("monitor_off", {"origin": "handover"}, caller=HUMAN)["result"] == {"monitoring": False, "changed": True, "origin": ""}
        assert operator._watching is False and operator.dispatch("monitor_off", {}, caller=HUMAN)["result"]["changed"] is False
    finally:
        operator.close()


def test_when_the_engine_rejects_our_events_the_watching_stops_and_says_why(tmp_path) -> None:
    operator = standby(tmp_path)

    def send(gateway_, payload):
        raise Rejected("引擎拒收：令牌无效，被撤销或轮换过了（HTTP 401 invalid_token）")

    operator._send_event = send
    try:
        operator.start(sink=ENGINE)
        assert wait_until(lambda: operator.watcher.stats["ticks"] >= 1, timeout=2.0)
        operator.world.unread[FTS] = 2
        assert wait_until(lambda: operator._monitor_origin == "", timeout=4.0)  # 拒收 → 监听停 → 后台循环收干净
        facts = operator.dispatch("status", caller=AGENT)["result"]["monitor"]
        assert facts["watching"] is False and facts["gateway"] == "" and facts["origin"] == ""
        assert facts["note"] == "监控已停，引擎拒收：令牌无效，被撤销或轮换过了（HTTP 401 invalid_token）"
        assert facts["pusher"]["failed"] == 1 and operator.watcher._thread is None
    finally:
        operator.close()


def test_turning_monitoring_off_is_not_blocked_by_an_operation_in_flight(tmp_path) -> None:
    """一次发送可能占着大锁等用户停手几十秒。开关监控不能排在它后面。"""
    operator = standby(tmp_path)
    holding, release = threading.Event(), threading.Event()

    def busy():
        with operator._op:
            holding.set()
            release.wait(5.0)

    worker = threading.Thread(target=busy, daemon=True)
    try:
        operator.start(sink=ENGINE)
        worker.start()
        assert holding.wait(2.0)
        answers: list[dict] = []
        caller = threading.Thread(target=lambda: answers.append(operator.dispatch("monitor_off", caller=HUMAN)), daemon=True)
        caller.start()
        caller.join(1.5)
        assert answers and answers[0]["ok"] and answers[0]["result"]["monitoring"] is False
    finally:
        release.set()
        worker.join(2.0)
        operator.close()


def test_switching_to_another_engine_replaces_the_monitoring(tmp_path) -> None:
    operator = standby(tmp_path)
    try:
        operator.start(sink=ENGINE)
        other = Gateway("http://127.0.0.1:9000", "another", "manual")
        assert operator.dispatch("monitor_on", {"url": other.url, "token": other.token}, caller=HUMAN)["result"]["gateway"] == other.url
        facts = operator.dispatch("status", caller=AGENT)["result"]["monitor"]
        assert facts["origin"] == "manual" and facts["gateway"] == other.url
        assert operator._pusher.sink == other and operator.watcher._thread is not None
        assert gateway.load_sink(tmp_path) == other
    finally:
        operator.close()
    assert operator._pusher is None and operator.watcher._thread is None and operator._keeper is None


def test_unread_signal_uses_counts_when_the_tree_gives_them_and_dot_otherwise() -> None:
    """CV 档没有未读条数：红点从无到有就是 1，红点一直在不重复触发；树档永远用条数。"""
    from types import SimpleNamespace

    signal = Operator._unread_signal
    assert signal(SimpleNamespace(unread=3, flags=())) == 3
    assert signal(SimpleNamespace(unread=None, flags=("unread-dot",))) == 1
    assert signal(SimpleNamespace(unread=None, flags=())) == 0
