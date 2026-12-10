"""绑定、定向投递、agent 名单、发送队列、审计：四件事一个专题的测试。

底下是假的微信和假的引擎，不碰网络；队列的 worker 在测试里手动跑（run_one/pump），时钟用测试时钟。
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest
from operator_helpers import FTS, OTHER_CHAT, World, fake_operator

from desktop_operator.config import Config, EventPolicy
from desktop_operator.errors import NotAllowed, OperatorError
from desktop_operator.queue.agents import AgentStore, hash_key
from desktop_operator.queue.send_queue import QUEUED, SENT, UNKNOWN, SendQueue
from desktop_operator.routing.bindings import BindingStore
from desktop_operator.routing.delivery import RoutedPusher, Target
from desktop_operator.service.operator import AGENT, HUMAN

ENGINE = None


def make(tmp_path, world=None, *, real_time=False, **extra):
    from desktop_operator.events.gateway import Gateway

    config = Config(home=Path(tmp_path), events=EventPolicy(allowlist=(FTS,)))
    operator, world, clock, _ = fake_operator(config, world or World(current=FTS), real_time=real_time, **extra)
    operator.test_gateway = Gateway(url="http://127.0.0.1:8642", token="dlk_secret", origin="env")
    return operator, world, clock


# ---- 绑定 ------------------------------------------------------------------------------------


def test_bindings_match_exactly_and_persist(tmp_path) -> None:
    store = BindingStore(tmp_path / "bindings.json")
    binding = store.add(chat="张三", agent="xiaoman", session="s-7f3a")
    assert binding.id.startswith("b") and binding.chat == "张三" and binding.agent == "xiaoman"
    assert (tmp_path / "bindings.json").stat().st_mode & 0o777 == 0o600
    again = BindingStore(tmp_path / "bindings.json")
    assert [item.to_dict() for item in again.all()] == [binding.to_dict()]
    # 全匹配：多一个字、少一个字都不算
    assert again.targets_for("张三") and not again.targets_for("张三丰") and not again.targets_for("张")
    with pytest.raises(OperatorError) as duplicate:
        again.add(chat="张三", agent="xiaoman", session="s-7f3a")
    assert duplicate.value.code == "already_bound"
    same_chat_other_agent = again.add(chat="张三", agent="other")
    assert len(again.targets_for("张三")) == 2  # 一个会话可以绑多个 agent：各收一份
    again.remove(same_chat_other_agent.id)
    assert len(again.targets_for("张三")) == 1
    again.remove("张三")
    assert again.all() == []


def test_bad_bindings_are_refused(tmp_path) -> None:
    store = BindingStore(tmp_path / "bindings.json")
    for kwargs in ({"chat": "", "agent": "a"}, {"chat": "张三", "agent": ""}, {"chat": "张三", "agent": "a b"},
                   {"chat": "张三", "agent": "a", "mode": "later"}):
        with pytest.raises(OperatorError) as bad:
            store.add(**kwargs)
        assert bad.value.code == "bad_params"


# ---- 定向投递 --------------------------------------------------------------------------------


def inbox_at(path: Path, *texts: str, chat: str = FTS) -> "Inbox":
    from desktop_operator.events.inbox import Inbox

    inbox = Inbox(path)
    for text in texts:
        inbox.append(kind="preview", chat=chat, text=text, preview=text, ts=1_700_000_000.0)
    return inbox


def test_bound_chats_go_to_their_agent_with_placeholders(tmp_path) -> None:
    bindings = BindingStore(tmp_path / "bindings.json")
    bindings.add(chat=FTS, agent="xiaoman", session="s-1")
    inbox = inbox_at(tmp_path / "inbox.jsonl", "旧")
    sent: list[tuple[str, dict]] = []

    def send_to(gateway, payload, instance, *, type_id=""):
        sent.append((instance, payload))
        return {"ok": True, "event_id": 7, "instance": instance}

    pusher = RoutedPusher(inbox, _gateway(), bindings, send_to=send_to, send=lambda g, p: {"ok": True, "event_id": 1},
                          clock=lambda: 1_700_000_000.0, state_path=tmp_path / "deliveries.json")
    assert pusher.pump() is True and sent == []  # 第一次：从末尾起步
    inbox.append(kind="preview", chat=FTS, text="在吗", preview="在吗", ts=1_700_000_000.0)
    assert pusher.pump() is True
    assert sent == [("xiaoman", {"kind": "preview", "chat": FTS, "sender": "", "text": "在吗", "preview": "在吗",
                                 "seq": 2, "ts": 1_700_000_000.0, "agent_id": "xiaoman", "session_id": "s-1"})]
    assert json.loads((tmp_path / "deliveries.json").read_text(encoding="utf-8"))["cursors"] == {"xiaoman": 2, "*": 2}


def test_two_agents_get_their_own_chats_and_progress_is_per_agent(tmp_path) -> None:
    bindings = BindingStore(tmp_path / "bindings.json")
    bindings.add(chat=FTS, agent="xiaoman")
    bindings.add(chat=OTHER_CHAT, agent="other")
    inbox = inbox_at(tmp_path / "inbox.jsonl")
    sent: list[str] = []
    down = {"other": True}

    def send_to(gateway, payload, instance, *, type_id=""):
        sent.append(f"{instance}:{payload['text']}")
        if instance == "other" and down["other"]:
            raise _unreachable()
        return {"ok": True, "event_id": 3}

    pusher = RoutedPusher(inbox, _gateway(), bindings, send_to=send_to, send=lambda g, p: {"ok": True},
                          clock=lambda: 1_700_000_000.0, state_path=tmp_path / "deliveries.json")
    pusher.pump()
    inbox.append(kind="preview", chat=FTS, text="给小明", preview="给小明", ts=1_700_000_000.0)
    inbox.append(kind="preview", chat=OTHER_CHAT, text="给另一个", preview="给另一个", ts=1_700_000_000.0)
    assert pusher.pump() is False  # other 连不上：这一轮不算清空
    assert "xiaoman:给小明" in sent and "other:给另一个" in sent
    assert pusher.cursors["xiaoman"] == 1 and pusher.cursors["other"] == 0  # 只卡住掉线的那个
    down["other"] = False
    assert pusher.pump() is True
    assert sent.count("other:给另一个") == 2 and pusher.cursors["other"] == 2

def test_a_known_agent_that_does_not_subscribe_keeps_the_cursor(tmp_path) -> None:
    """引擎对没订阅的实例回 409 rejected_by_pipeline：不能当送到，留游标等它订阅。"""
    bindings = BindingStore(tmp_path / "bindings.json")
    bindings.add(chat=FTS, agent="xiaoman")
    inbox = inbox_at(tmp_path / "inbox.jsonl")
    answers = {"xiaoman": {"ok": False, "error": "rejected_by_pipeline"}}
    seen: list[Target] = []

    def send_to(gateway, payload, instance, *, type_id=""):
        seen.append(instance)
        return answers["xiaoman"]

    pusher = RoutedPusher(inbox, _gateway(), bindings, send_to=send_to, send=lambda g, p: {"ok": True},
                          clock=lambda: 1_700_000_000.0, state_path=tmp_path / "deliveries.json",
                          on_undelivered=lambda event, target, answer: None)
    pusher.pump()
    inbox.append(kind="preview", chat=FTS, text="一", preview="一", ts=1_700_000_000.0)
    assert pusher.pump() is False and pusher.cursors["xiaoman"] == 0 and pusher.undelivered == 1
    answers["xiaoman"] = {"ok": True, "event_id": 9}
    assert pusher.pump() is True and pusher.cursors["xiaoman"] == 1


def test_an_agent_that_is_offline_is_skipped_like_before(tmp_path) -> None:
    bindings = BindingStore(tmp_path / "bindings.json")
    bindings.add(chat=FTS, agent="xiaoman")
    inbox = inbox_at(tmp_path / "inbox.jsonl")
    pusher = RoutedPusher(inbox, _gateway(), bindings,
                          send_to=lambda g, p, i, **k: {"ok": False, "error": "no_active_instance"},
                          send=lambda g, p: {"ok": True}, clock=lambda: 1_700_000_000.0,
                          state_path=tmp_path / "deliveries.json")
    pusher.pump()
    inbox.append(kind="preview", chat=FTS, text="一", preview="一", ts=1_700_000_000.0)
    assert pusher.pump() is True and pusher.cursors["xiaoman"] == 1 and pusher.stats["dropped"] == 1


def test_unbound_chats_still_broadcast(tmp_path) -> None:
    bindings = BindingStore(tmp_path / "bindings.json")
    bindings.add(chat=OTHER_CHAT, agent="other")
    inbox = inbox_at(tmp_path / "inbox.jsonl")
    broadcast: list[dict] = []
    pusher = RoutedPusher(inbox, _gateway(), bindings, send=lambda g, p: broadcast.append(p) or {"ok": True, "event_id": 1},
                          send_to=lambda g, p, i, **k: {"ok": True, "event_id": 2}, clock=lambda: 1_700_000_000.0,
                          state_path=tmp_path / "deliveries.json")
    pusher.pump()
    inbox.append(kind="preview", chat=FTS, text="没绑的会话", preview="没绑的会话", ts=1_700_000_000.0)
    assert pusher.pump() is True
    assert broadcast and broadcast[0]["chat"] == FTS and "agent_id" not in broadcast[0]


# ---- agent 名单 ------------------------------------------------------------------------------


def test_agent_keys_are_hashed_and_verified(tmp_path) -> None:
    store = AgentStore(tmp_path / "agents.json")
    record, key = store.add("xiaoman", chats=(FTS,), mode="async", per_minute=2)
    assert key.startswith("dk_") and record.key_sha256 == hash_key(key)
    raw = (tmp_path / "agents.json").read_text(encoding="utf-8")
    assert key not in raw and "key_sha256" in raw  # 盘上没有明文钥匙
    assert (tmp_path / "agents.json").stat().st_mode & 0o777 == 0o600
    assert store.verify("xiaoman", key).id == "xiaoman"
    with pytest.raises(NotAllowed) as wrong:
        store.verify("xiaoman", "dk_wrong")
    assert wrong.value.code == "bad_key"
    with pytest.raises(NotAllowed) as nobody:
        store.verify("nobody", key)
    assert nobody.value.code == "unknown_agent"
    rotated, fresh = store.rotate("xiaoman")
    assert fresh != key and store.verify("xiaoman", fresh).id == "xiaoman"
    with pytest.raises(NotAllowed):
        store.verify("xiaoman", key)  # 旧钥匙立刻失效


# ---- 发送队列（单独） ------------------------------------------------------------------------


def queue_at(tmp_path, executor, *, clock=None, on_finished=None, wait_s=1.0):
    return SendQueue(tmp_path / "queue.jsonl", executor=executor, clock=clock or (lambda: 1_700_000_000.0),
                     on_finished=on_finished, sync_wait_s=wait_s)


def test_the_queue_runs_one_at_a_time_and_keeps_a_ledger(tmp_path) -> None:
    done: list[str] = []

    def executor(job):
        done.append(job.msg_id)
        return {"state": "sent", "reason": "", "steps": ["open", "verify"]}

    queue = queue_at(tmp_path, executor)
    first, replayed = queue.submit(chat=FTS, text="一", client_msg_id="c1")
    assert replayed is False and first.state == QUEUED and queue.pending() == 1
    same, replayed = queue.submit(chat=FTS, text="一", client_msg_id="c1")
    assert replayed is True and same.msg_id == first.msg_id and queue.pending() == 1  # 同编号不重复入队
    second, _ = queue.submit(chat=FTS, text="二")
    queue.start()
    assert queue.wait(first.msg_id, timeout_s=5.0).state == SENT
    assert queue.wait(second.msg_id, timeout_s=5.0).state == SENT
    queue.stop()
    assert done == [first.msg_id, second.msg_id]
    record = queue.get(second.msg_id)
    assert record.steps == ["open", "verify"] and record.result_state == "sent"
    disk = (tmp_path / "queue.jsonl").read_text(encoding="utf-8")
    assert "二" not in disk  # 正文不落盘
    assert json.loads(disk.splitlines()[-1])["chat"] == FTS  # 会话名记着（重启要按它恢复）


def test_a_restart_marks_unfinished_jobs_unknown_and_never_resends(tmp_path) -> None:
    ran: list[str] = []
    queue = queue_at(tmp_path, lambda job: ran.append(job.msg_id) or {"state": "sent"})
    job, _ = queue.submit(chat=FTS, text="发到一半", client_msg_id="c9")
    queue2 = queue_at(tmp_path, lambda job: ran.append(job.msg_id) or {"state": "sent"})
    revived = queue2.get(job.msg_id)
    assert revived.state == UNKNOWN and not revived.text and "不要直接重发" in revived.reason
    assert ran == []  # 重启不自动重发


def test_sync_wait_gives_up_and_says_where_it_is(tmp_path) -> None:
    gate = threading.Event()

    def slow(job):
        gate.wait(3.0)
        return {"state": "sent"}

    queue = queue_at(tmp_path, slow, wait_s=0.05)
    job, _ = queue.submit(chat=FTS, text="慢的", mode="sync")
    queue.start()
    seen = queue.wait(job.msg_id, timeout_s=0.2)
    assert seen is not None and seen.state in (QUEUED, "running")
    gate.set()
    assert queue.wait(job.msg_id, timeout_s=3.0).state == SENT
    queue.stop()


def test_executor_errors_land_as_failed_jobs(tmp_path) -> None:
    def boom(job):
        raise OperatorError("微信没在运行", code="host_unavailable")

    results = []
    queue = queue_at(tmp_path, boom, on_finished=lambda job, result: results.append((job.state, job.reason)))
    job, _ = queue.submit(chat=FTS, text="发不出去")
    queue.start()
    assert queue.wait(job.msg_id, timeout_s=5.0).state == "failed"
    queue.stop()
    assert results and results[0][0] == "failed" and "微信没在运行" in results[0][1]


# ---- 整条链：operator 视角 ------------------------------------------------------------------


def test_an_async_send_acks_queued_and_finishes_with_an_event(tmp_path) -> None:
    operator, world, clock = make(tmp_path)
    operator.agent_store.add("xiaoman", chats=(FTS,), mode="async")
    key = operator.agent_store.rotate("xiaoman")[1]
    pushed: list[tuple[str, dict]] = []
    operator._send_to = lambda gateway, payload, instance, **kwargs: pushed.append((instance, payload)) or {"ok": True, "event_id": 11}
    operator._gateway = operator.test_gateway
    try:
        operator.start()
        response = operator.dispatch("send_message", {"chat": FTS, "text": "排队一条", "agent": "xiaoman", "agent_key": key,
                                                      "session": "s-2"}, caller=AGENT)
        assert response["ok"], response
        result = response["result"]
        assert result["state"] == "queued" and result["agent"] == "xiaoman" and result["mode"] == "async"
        assert result["msg_id"].startswith("m") and result["trace_id"].startswith("t") and result["note"] == "消息排队中，请稍等"
        assert operator.send_queue.wait(result["msg_id"], timeout_s=5.0).state == "sent"
        assert world.chats[FTS][-1] == ("right", "排队一条")
        # 发完的通知：定向推给提交者，带上 msg_id / session
        assert pushed and pushed[-1][0] == "xiaoman" and pushed[-1][1]["msg_id"] == result["msg_id"]
        assert pushed[-1][1]["state"] == "sent"
        # 审计串起来了：submit → start → finish → notify 都在同一个 trace_id / msg_id 下
        chain = operator.dispatch("audit", {"trace_id": result["trace_id"]}, caller=AGENT)["result"]["records"]
        actions = [item["action"] for item in chain]
        assert actions[:3] == ["submit", "start", "finish"] and "notify" in actions
        assert all(item["msg_id"] == result["msg_id"] for item in chain)
        assert operator.dispatch("send_result", {"msg_id": result["msg_id"]}, caller=AGENT)["result"]["state"] == "sent"
        assert operator.dispatch("status", caller=AGENT)["result"]["queue"]["stats"]["sent"] == 1
    finally:
        operator.close()


def test_a_sync_send_waits_for_the_real_outcome(tmp_path) -> None:
    operator, world, clock = make(tmp_path)
    operator.agent_store.add("xiaoman", chats=(FTS,), mode="async")
    key = operator.agent_store.rotate("xiaoman")[1]
    try:
        operator.start()
        result = operator.dispatch("send_message", {"chat": FTS, "text": "同步一条", "agent": "xiaoman",
                                                    "agent_key": key, "mode": "sync"}, caller=AGENT)["result"]
        assert result["state"] == "sent" and result["result_state"] == "sent" and result["finished"] is True
        assert result["note"] == "发完了"
        assert world.chats[FTS][-1] == ("right", "同步一条")
    finally:
        operator.close()


def test_an_agent_cannot_send_outside_its_chats(tmp_path) -> None:
    operator, world, clock = make(tmp_path)
    operator.agent_store.add("xiaoman", chats=(FTS,))
    key = operator.agent_store.rotate("xiaoman")[1]
    try:
        operator.start()
        response = operator.dispatch("send_message", {"chat": OTHER_CHAT, "text": "越界", "agent": "xiaoman",
                                                      "agent_key": key}, caller=AGENT)
        assert response["ok"] is False and response["error"]["code"] == "chat_not_granted"
        assert world.chats[OTHER_CHAT] == [("left", "在吗")]
        bad = operator.dispatch("send_message", {"chat": FTS, "text": "x", "agent": "xiaoman", "agent_key": "dk_nope"}, caller=AGENT)
        assert bad["error"]["code"] == "bad_key"
        lonely = operator.dispatch("send_message", {"chat": FTS, "text": "x", "agent_key": "dk_nope"}, caller=AGENT)
        assert lonely["error"]["code"] == "bad_params"
    finally:
        operator.close()


def test_agent_quotas_are_enforced_at_submission(tmp_path) -> None:
    operator, world, clock = make(tmp_path)
    operator.agent_store.add("xiaoman", chats=(FTS,), per_minute=1)
    key = operator.agent_store.rotate("xiaoman")[1]
    try:
        operator.start()
        first = operator.dispatch("send_message", {"chat": FTS, "text": "一", "agent": "xiaoman", "agent_key": key}, caller=AGENT)
        assert first["ok"]
        second = operator.dispatch("send_message", {"chat": FTS, "text": "二", "agent": "xiaoman", "agent_key": key}, caller=AGENT)
        assert second["ok"] is False and second["error"]["code"] == "quota_exceeded"
    finally:
        operator.close()


def test_a_binding_pulls_its_chat_into_the_event_list_and_reroutes(tmp_path) -> None:
    operator, world, clock = make(tmp_path)
    try:
        operator.start(gateway=operator.test_gateway)
        operator._pusher.stop()  # 推送线程先停：只验装配
        assert not operator.policy.allows_events(OTHER_CHAT)
        response = operator.dispatch("bind", {"action": "add", "chat": OTHER_CHAT, "agent": "xiaoman"}, caller=HUMAN)
        assert response["ok"] and response["result"]["binding"]["agent"] == "xiaoman"
        assert operator.policy.allows_events(OTHER_CHAT)  # 绑了就收它的消息
        assert isinstance(operator._pusher, RoutedPusher)
        operator.dispatch("bind", {"action": "rm", "ref": response["result"]["binding"]["id"]}, caller=HUMAN)
        assert not operator.policy.allows_events(OTHER_CHAT)
    finally:
        operator.close()


def test_only_people_manage_bindings_and_agents(tmp_path) -> None:
    operator, _, _ = make(tmp_path)
    for method, params in (("bind", {"action": "add", "chat": FTS, "agent": "a"}),
                           ("agents", {"action": "add", "agent": "a"})):
        assert operator.dispatch(method, params, caller=AGENT)["error"]["code"] == "not_allowed"
    listing = operator.dispatch("bind", {"action": "list"}, caller=HUMAN)["result"]
    assert listing == {"bindings": []}
    operator.agent_store.add("a")
    agent_list = operator.dispatch("agents", {"action": "list"}, caller=HUMAN)["result"]["agents"]
    assert agent_list and "key_sha256" not in agent_list[0] and agent_list[0]["key_set"] is True


def _gateway():
    from desktop_operator.events.gateway import Gateway

    return Gateway(url="http://127.0.0.1:8642", token="dlk_secret", origin="env")


def _unreachable():
    from desktop_operator.events.gateway import Unreachable

    return Unreachable("连不上")
