"""工具节点让路（spec 008 第一步）：会话循环里的行为。

钉住的事（spec FR-001 ~ FR-008）：
- 没人叫 → 等工具自己返回，行为与改动前逐字一致（多慢都等）；
- 有人叫 → 从第一条新事件起再给一段宽限，仍未返回才让路：工具转后台，
  对话记录里这次调用的答复是一张「执行中」回执；
- 有人叫、工具没返回 → 直接转后台：缺省免宽限线是 0，刚起步也不例外
  （zhp 2026-12-21「时效性最重要」；宽限机制保留为按实例配置的旋钮）；
- 等待门铃化：工具完成与「有人叫」两个源都即醒，轮询超时只作丢铃兜底；
- 宽限内返回 → 拿到真结果，不留任何痕迹；
- 宽限只从第一条事件算起，后来的事件不延长；
- 清单外的事件、本醒已注入过的事件、工具起跑前的旧抢占标记都不算「有人叫」；
- 发消息（预读路径）同样走这条规则——不设豁免（zhp 2026-12-17）；
- 后台名额缺省不止一个：先后撞上有人叫的几个慢工具都能转后台；名额满了也不卡人——
  再来的慢工具排队等空位（回执写明在排队），没人叫就排在队里等、轮到了自己跑；
- 一轮里让路次数用尽后，再来的慢工具照常在前台等（不报错、不算超时）——防来回重发的刹车；
- 回执 + 稍后送达的结局在对话记录里配对不坏（发 wire 前的清洗/修复不删不乱）；
- 结局作为「会话中途送达」的 user 行进对话，同一个结局只送一次；
- 醒来对账：重启前让了路的调用在这里收尾，对账失败不影响唤醒。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from types import SimpleNamespace

import pytest

import infrastructure.ai.agent as agent_mod
import interfaces.tools  # noqa: F401  — 包 __init__ 把 registry 子模块影子成实例
from domain.lifecycle import events as ev
from domain.lifecycle import runtime_context as rc
from domain.lifecycle.events import reset_instance_context, set_instance_context
from domain.lifecycle.response_policy import ToolYieldPolicy
from domain.lifecycle.session_events import (
    consume_signalled_events,
    fire_arrival,
    signal_new_events,
)
from infrastructure.ai import tool_jobs
from infrastructure.ai.agent import (
    AIAgent,
    _render_signal_message,
    _repair_unanswered_tool_calls,
    _sanitize_payload_messages,
)
from infrastructure.ai.session_db import SessionDB
from infrastructure.config import reset_current_instance_id, set_current_instance_id
from interfaces.tools.registry import registry as tool_registry

IID = "t-tool-yield"
REAL = '{"rows": 42, "ok": true}'
REST_RESULT = '{"__l4_block__": true, "set_alarm": false}'
GRACE = 0.4
POLL = 0.05                       # 巡视间隔调细：时间断言才有分辨力（生产 0.2）


def _wait(cond, timeout: float = 5.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


def _queue_unseen_event(kind: str = "message") -> int:
    """跨进程模拟：别的进程只把事件落库（本进程的铃收不到 fire），再补一记
    到达铃（真机上由 knock_executor 的敲门触发）。队列即事实的判定就吃这行。"""
    try:
        eid = ev._event_bus.emit_event(kind=kind, payload={"summary": "系统测试"},
                                       channel=f"instance:{IID}")
    except Exception as exc:
        with open("/tmp/ty-flake.log", "a") as f:
            f.write(f"helper EMIT-RAISED t={time.time():.3f}: {type(exc).__name__}: {exc}\n")
        fire_arrival(instance_id=IID)
        return -1
    fire_arrival(instance_id=IID)
    return eid


def _msg_event(eid: int = 9001, kind: str = "message") -> dict:
    return {"event_id": eid, "kind": kind, "payload": {"text": "主人有新话", "chat_id": "c1"}}


def _reply(name: str, tid: str, arguments: dict | None = None) -> dict:
    return {"raw": {}, "message": {"role": "assistant", "content": "", "tool_calls": [
        {"id": tid, "type": "function",
         "function": {"name": name, "arguments": json.dumps(arguments or {"cmd": "x"})}},
    ]}}


def _rows(db) -> dict[str, dict]:
    return {r["job_id"]: dict(r) for r in db._conn.execute("SELECT * FROM tool_jobs")}


@pytest.fixture
def loop(tmp_path, monkeypatch):
    """真实 AIAgent.run_conversation；LLM/事件总线/落库钩子换桩，工具走可编排的慢工具。

    state.gate：工具的放行闸，clear() 后工具卡在闸上（state.gates[<cmd>] 可按
    参数另立一闸；收尾用的 rest 永不卡闸）。state.on_start(name)：慢工具起跑
    那一刻在后台线程里执行（用来模拟「主人此时开口」）。
    .after(秒, 函数)：延时动作，夹具收尾时一律取消——不许漏给后面的用例。
    .run(*replies)：每次 LLM 调用的答复，用完后默认 rest 收尾。
    """
    from domain.lifecycle.affairs import runtime

    real_emit, real_pop, real_unconsume = ev.emit_event, ev.pop_due_events, ev.unconsume_events
    # 与生产唤醒线程同款：实例身份 + 事件通道两个上下文都设，数据根指向临时目录
    monkeypatch.setattr("infrastructure.config.get_project_root", lambda: tmp_path)
    monkeypatch.setattr("infrastructure.config.get_runtime_home",
                        lambda: tmp_path / "runtime")        # 跨进程抢占标记落这里
    token = set_current_instance_id(IID)
    ctx_token = set_instance_context(IID)
    monkeypatch.setenv("DIGITAL_LIFE_INSTANCE_ID", IID)
    monkeypatch.setattr(ev, "pop_due_events", lambda *a, **k: [])
    monkeypatch.setattr(ev, "list_unconsumed_backlog", lambda *a, **k: [])
    monkeypatch.setattr("domain.lifecycle.alarms.set_alarm", lambda *a, **k: None)
    monkeypatch.setattr("domain.lifecycle.affairs.runtime.update_affair", lambda *a, **k: None)
    monkeypatch.setattr("domain.lifecycle.affairs.runtime.clear_wait_intent", lambda *a, **k: None)
    monkeypatch.setattr("domain.lifecycle.runtime_context.get_current_affair", lambda: None)
    monkeypatch.setattr("domain.tool_visibility.grant_wake", lambda *a, **k: None)
    revokes: list[tuple] = []
    monkeypatch.setattr("domain.tool_visibility.revoke",
                        lambda rid, source=None, **k: revokes.append((rid, source)))
    monkeypatch.setattr(
        "domain.memory.memory.recall.unified.features_lane.spawn_query_features_if_enabled",
        lambda *a, **k: None,
    )
    monkeypatch.setattr(agent_mod, "TOOL_YIELD_POLL_S", POLL)

    db = SessionDB(tmp_path / "state.db")
    # 事件表也在同一个 state.db 里（生产如此）：结局送达时的原子消费要用
    saved_hook = runtime._db_path_hook
    runtime.configure_runtime_hooks(db_path=tmp_path / "state.db")
    runtime.init_db()

    emitted: list[tuple[str, dict]] = []
    appends: list[dict] = []

    def _fake_emit(kind, payload=None, **kwargs):
        emitted.append((kind, payload))
        return 500 + len(emitted)

    monkeypatch.setattr(ev, "emit_event", _fake_emit)

    state: dict = {
        "gate": threading.Event(), "gates": {}, "fast": {"rest"}, "on_start": None,
        "script": [], "dispatches": [], "results": {"rest": REST_RESULT},
        "payloads": [], "calls": 0, "timers": [],
    }
    state["gate"].set()

    def _fake_dispatch(name, arguments, session_id=""):
        entry = {"name": name, "arguments": arguments, "session_id": session_id,
                 "thread": threading.current_thread().name}
        entry["prespeak_at_entry"] = rc.get_voice_prespeak_offset()
        if name not in state["fast"]:
            if state["on_start"]:
                state["on_start"](name)
            gate = state["gates"].get((arguments or {}).get("cmd"), state["gate"])
            if not gate.wait(10):
                return json.dumps({"error": "test gate timeout"})
        entry["prespeak_at_end"] = rc.get_voice_prespeak_offset()
        state["dispatches"].append(entry)
        return state["results"].get(name, REAL)

    monkeypatch.setattr(tool_registry, "dispatch", _fake_dispatch)

    # 给界面的事件只记录、不发：测试里不碰网络（spec 008 第二步）；顺序在这里断言。
    page_events: list[dict] = []
    monkeypatch.setattr(tool_jobs, "_push_page_event",
                        lambda iid, event: page_events.append({"instance": iid, **event}))

    ag = AIAgent(
        model="test-model",
        base_url="http://127.0.0.1:9/v1",
        api_key="k",
        logs_dir=tmp_path / "sessions",
        instance_id=IID,
        session_id="s-yield",
    )
    ag.session_db = db
    ag.audit_ctx = None
    # 免宽限线显式给 1 秒：下面的宽限时序测试钉的是「旋钮」的机制；缺省值
    # （0 = 一叫就让）的钉子单独放在 TestNoGraceFloor。
    ag.tool_yield_policy = ToolYieldPolicy(
        kinds=("message",), grace_s=GRACE, no_grace_after_s=1.0, max_runtime_s=60.0)
    ag.max_iterations = 6
    ag._append_message = lambda sid, role, content, **k: appends.append(
        {"role": role, "content": content, "at": time.time(), **k})
    ag._write_log = lambda *a, **k: None
    ag._dump_llm_input = lambda *a, **k: None
    ag._dump_llm_payload = lambda *a, **k: None
    ag._record_token_usage = lambda *a, **k: None
    ag._note_tool_usage = lambda *a, **k: None
    ag._spawn_refiner_if_needed = lambda *a, **k: None
    ag._has_uninjected_signalled_events = lambda: False
    ag._inject_signalled_events = lambda m: False
    ag._inject_due_db_events = lambda m: False
    ag._inject_entity_recall = lambda m: None
    ag._prune_orphan_recalls = lambda m: None

    def _fake_chat(messages):
        state["calls"] += 1
        state["payloads"].append(list(messages))
        if state["script"]:
            return state["script"].pop(0)
        return _reply("rest", "c{}".format(state["calls"]))     # 剧本用完 → rest 收尾

    ag._chat = _fake_chat

    def _run(*replies, history=None):
        state["script"] = list(replies)
        token = rc.set_model_context("", ())
        try:
            return ag.run_conversation("干个活", conversation_history=history or [])
        finally:
            rc.reset_model_context(token)

    def _after(seconds: float, fn, *args) -> threading.Timer:
        timer = threading.Timer(seconds, fn, args)
        timer.start()
        state["timers"].append(timer)
        return timer

    try:
        yield SimpleNamespace(ag=ag, db=db, run=_run, state=state, after=_after,
                              appends=appends, payloads=state["payloads"],
                              emitted=emitted, dispatches=state["dispatches"],
                              page_events=page_events,
                              revokes=revokes, results=state["results"],
                              real_emit=real_emit, real_pop=real_pop,
                              real_unconsume=real_unconsume)
    finally:
        state["gate"].set()
        for gate in state["gates"].values():
            gate.set()
        for timer in state["timers"]:
            timer.cancel()
        deadline = time.time() + 2
        while time.time() < deadline and tool_jobs._live.get(IID):   # 等后台线程（含排队的）收尾
            time.sleep(0.02)
        consume_signalled_events(instance_id=IID)
        tool_jobs._jobs.clear()
        tool_jobs._live.clear()
        runtime._db_path_hook = saved_hook
        rc.reset_voice_prespeak_offset()
        reset_instance_context(ctx_token)
        reset_current_instance_id(token)


def _tool_rows(loop) -> list[dict]:
    return [a for a in loop.appends if a["role"] == "tool"]


def _dispatches_of(loop, name: str) -> list[dict]:
    return [d for d in loop.dispatches if d["name"] == name]


def _receipt(content: str) -> dict:
    data = json.loads(content)
    assert data["status"] == "running"
    return data


def _say(_name=None) -> None:
    """工具起跑那一刻「主人开口」——一条清单内的消息事件进信号池。"""
    signal_new_events([_msg_event()], instance_id=IID)


def _hold_background(loop) -> list:
    """把后台名额占满：起满额度的慢任务并让路（都卡在 bg 闸上）。调用方最后要开闸。"""
    loop.state["gates"]["bg"] = threading.Event()
    policy = loop.ag.tool_yield_policy
    held = []
    for i in range(policy.max_background):
        job = tool_jobs.start_job(
            instance_id=IID, session_id="s-other", tool_name="terminal",
            tool_call_id=f"c0-{i}", arguments={"cmd": "bg"},
            started_at=time.time(), db=loop.db, policy=policy,
        )
        assert tool_jobs.claim_yield(job, policy=policy) is True
        held.append(job)
    return held


# ── 没人叫：一切照旧 ──────────────────────────────────────────────────


class TestNobodyCalls:
    def test_slow_tool_is_waited_for_however_long(self, loop):
        """没新事件就不让路——工具 0.8 秒才返回（是宽限的两倍），照常拿到真结果。"""
        loop.state["gate"].clear()
        loop.after(0.8, loop.state["gate"].set)
        out = loop.run(_reply("terminal", "c1"))
        assert out["status"] == "blocked"
        rows = _tool_rows(loop)
        assert len(rows) == 2 and rows[0]["content"] == REAL      # 真结果，不是回执
        assert rows[0]["tool_name"] == "terminal" and rows[0]["tool_call_id"] == "c1"
        assert _rows(loop.db) == {} and loop.emitted == []
        assert loop.ag._tool_yield_streak == 0

    def test_fast_tool_result_is_identical_to_direct_dispatch(self, loop):
        loop.run(_reply("terminal", "c1"))
        rows = _tool_rows(loop)
        assert rows[0]["content"] == REAL
        assert _dispatches_of(loop, "terminal")[0]["arguments"] == {"cmd": "x"}
        assert _dispatches_of(loop, "terminal")[0]["session_id"] == "s-yield"
        assert _rows(loop.db) == {} and loop.emitted == []


# ── 有人叫：宽限后让路 ────────────────────────────────────────────────


class TestSomebodyCalls:
    def test_yield_after_grace_and_receipt_becomes_the_tool_row(self, loop):
        loop.state["gate"].clear()
        loop.state["on_start"] = lambda name: _say(name)
        started = time.time()
        out = loop.run(_reply("terminal", "c1"))
        assert out["status"] == "blocked"

        tool_row = _tool_rows(loop)[0]
        assert tool_row["at"] - started >= GRACE          # 宽限给足了才让
        receipt = _receipt(tool_row["content"])
        assert receipt["tool"] == "terminal" and receipt["job_id"].startswith("tj_")
        assert tool_row["tool_name"] == "terminal" and tool_row["tool_call_id"] == "c1"

        # 模型下一轮看到的就是这张回执（作为 c1 的答复）
        seen = loop.payloads[1]
        assert next(m for m in seen if m.get("role") == "tool")["content"] == tool_row["content"]

        row = _rows(loop.db)[receipt["job_id"]]
        assert row["status"] == "running" and row["event_id"] is None
        assert row["session_id"] == "s-yield" and row["instance_id"] == IID
        assert loop.ag._tool_yield_streak == 1
        assert tool_jobs.background_count(IID) == 1

        # 后台跑完 → 结局作为 tool_result 事件回来
        loop.state["gate"].set()
        assert _wait(lambda: loop.emitted)
        kind, payload = loop.emitted[0]
        assert kind == "tool_result" and payload["result"] == REAL
        assert payload["job_id"] == receipt["job_id"] and payload["tool_call_id"] == "c1"
        # 收口三步走完（结局行 → 事件 → 回填事件号）且后台名额已释放
        assert _wait(lambda: _rows(loop.db)[receipt["job_id"]]["event_id"] == 501
                     and tool_jobs.background_count(IID) == 0)
        assert len(_dispatches_of(loop, "terminal")) == 1     # 只派发了一次，没有重复

        # 给界面的事件（第二步）：这次调用从起跑 → 让路 → 结束，都指向同一个任务号
        # （后面那次「休息」是另一个任务，有自己的号）
        mine = [e for e in loop.page_events if e["job_id"] == receipt["job_id"]]
        notes = [e for e in mine if e["type"] == "tool_job"]
        assert _wait(lambda: [n["phase"] for n in notes] == ["yield", "end"])
        assert [s["phase"] for s in mine if s["type"] == "agent_step"] == ["start", "end"]
        assert all(e["instance"] == IID for e in mine)
        assert notes[0]["queued"] is False
        assert notes[1]["status"] == "ok" and notes[1]["summary"] == REAL

    def test_returning_within_grace_leaves_no_trace(self, loop):
        """宽限内返回 → 真结果；没落账、没回执、没事件。"""
        loop.state["gate"].clear()

        def _say_then_finish(name):
            _say(name)
            loop.after(0.1, loop.state["gate"].set)

        loop.state["on_start"] = _say_then_finish
        out = loop.run(_reply("terminal", "c1"))
        assert out["status"] == "blocked"
        assert _tool_rows(loop)[0]["content"] == REAL
        assert _rows(loop.db) == {} and loop.emitted == []
        assert loop.ag._tool_yield_streak == 0

    def test_grace_is_counted_from_the_first_event_only(self, loop):
        """第二条事件在 0.25 秒时到——不把宽限重新往后推（推了就是 0.65 秒起才让）。"""
        loop.state["gate"].clear()

        def _two_calls(name):
            _say(name)
            loop.after(0.25, lambda: signal_new_events(
                [_msg_event(eid=9002)], instance_id=IID))

        loop.state["on_start"] = _two_calls
        started = time.time()
        loop.run(_reply("terminal", "c1"))
        waited = _tool_rows(loop)[0]["at"] - started
        assert GRACE <= waited < 0.55                       # 实际 0.40~0.46 秒

    def test_unlisted_event_kind_does_not_count_as_a_call(self, loop):
        loop.state["gate"].clear()
        loop.state["on_start"] = lambda name: signal_new_events(
            [_msg_event(eid=9003, kind="timer")], instance_id=IID)
        loop.after(0.9, loop.state["gate"].set)
        loop.run(_reply("terminal", "c1"))
        assert _tool_rows(loop)[0]["content"] == REAL
        assert _rows(loop.db) == {} and loop.ag._tool_yield_streak == 0

    def test_event_already_injected_this_wake_does_not_count(self, loop):
        loop.state["gate"].clear()
        loop.ag._injected_signal_event_ids.add(9001)
        loop.state["on_start"] = lambda name: _say(name)
        loop.after(0.9, loop.state["gate"].set)
        loop.run(_reply("terminal", "c1"))
        assert _tool_rows(loop)[0]["content"] == REAL
        assert _rows(loop.db) == {}

    def test_unconsumed_event_from_another_process_counts_as_a_call(self, loop):
        """队列即事实（zhp 2026-12-21）：事件在别的进程只落库，本进程查队列
        「未消费、从未展示」就算有人叫——不依赖标记文件。"""
        loop.state["gate"].clear()
        loop.state["on_start"] = lambda name: _queue_unseen_event()
        loop.run(_reply("terminal", "c1"))
        _receipt(_tool_rows(loop)[0]["content"])
        assert len(_rows(loop.db)) == 1

    def test_unconsumed_event_from_before_the_tool_start_still_yields(self, loop):
        """2026-12-21 11:54 实弹回归：事件插在「上次扫队列」之后、「工具起点」
        之前——旧规则拿标记 mtime 对工具起点比，判成旧账两头不认，事件在队列
        里躺了 9 秒。队列语义下没消费就算数，工具起跑即让。"""
        eid = _queue_unseen_event()
        time.sleep(0.05)
        loop.state["gate"].clear()
        loop.after(0.9, loop.state["gate"].set)
        loop.run(_reply("terminal", "c1"))
        _receipt(_tool_rows(loop)[0]["content"])       # 让路发生（回执上屏）
        assert len(_rows(loop.db)) == 1
        ev._event_bus.consume_event(eid)               # 收尾：别污染别的用例

    def test_consumed_event_does_not_count_even_if_recent(self, loop):
        """防连环打断：事件被消费（投进对话）= 模型见过，哪怕一分钟内落的
        也不再触发让路/断流——否则同一个事件会把重拼烧到永远。"""
        eid = _queue_unseen_event()
        try:
            assert ev._event_bus.consume_event(eid) is True
            started = time.time()
            assert loop.ag._yield_signalled_since(
                started, frozenset({"message"})) is None
            assert loop.ag._oldest_unseen_preempt_event(
                frozenset({"message"})) is None
        finally:
            pass

    def test_unseen_event_signal_time_is_its_created_at(self, loop):
        """让路的宽限账拿事件的 created_at 当信号时刻（老规则拿标记 mtime，
        语义相同）；工具起点之后的钳位在调用方做。"""
        before = time.time()
        eid = _queue_unseen_event()
        try:
            sig = loop.ag._oldest_unseen_preempt_event(frozenset({"message"}))
            assert sig is not None and before - 1 <= sig <= time.time() + 1
            assert loop.ag._yield_signalled_since(
                time.time(), frozenset({"message"})) == sig
        finally:
            ev._event_bus.consume_event(eid)


# ── 缺省一叫就让 + 门铃（zhp 2026-12-21：交互侧时效压倒一切）──────────


class TestNoGraceFloor:
    def test_default_policy_yields_even_for_a_fresh_tool(self, loop):
        """缺省免宽限线 0：工具刚跑 0.25 秒就有人叫 → 立即转，不等 1 秒宽限。"""
        loop.state["gate"].clear()
        loop.ag.tool_yield_policy = ToolYieldPolicy(
            kinds=("message",), max_runtime_s=60.0)   # 全缺省：grace 1.0 / floor 0
        started = time.time()
        loop.after(0.25, lambda: _queue_unseen_event())
        loop.after(3.0, loop.state["gate"].set)   # 失败时别吊满 10 秒闸
        loop.run(_reply("terminal", "c1"))
        waited = _tool_rows(loop)[0]["at"] - started
        _receipt(_tool_rows(loop)[0]["content"])
        assert waited < 0.8                        # 等满宽限要 1.25 秒开外
        assert len(_rows(loop.db)) == 1

    def test_tool_already_well_running_yields_without_grace(self, loop):
        """工具已磨着时事件到达 → 宽限跳过、立即转。宽限故意调到 5 秒：
        等满它要 6 秒开外；事件 1.15 秒到，让路必须马上发生。"""
        loop.state["gate"].clear()
        loop.ag.tool_yield_policy = ToolYieldPolicy(
            kinds=("message",), grace_s=5.0, max_runtime_s=60.0)
        started = time.time()
        loop.after(1.15, lambda: _queue_unseen_event())
        loop.after(3.0, loop.state["gate"].set)   # 失败时别吊满 10 秒闸
        loop.run(_reply("terminal", "c1"))
        waited = _tool_rows(loop)[0]["at"] - started
        _receipt(_tool_rows(loop)[0]["content"])
        assert waited < 2.0
        assert len(_rows(loop.db)) == 1

    def test_explicit_floor_still_grants_grace_for_fresh_tools(self, loop):
        """旋钮仍在：显式配 no_grace_after_s=0.5 → 刚起步的调用照旧拿宽限搭便车。"""
        loop.state["gate"].clear()
        loop.ag.tool_yield_policy = ToolYieldPolicy(
            kinds=("message",), grace_s=5.0, no_grace_after_s=0.5, max_runtime_s=60.0)
        loop.after(0.2, lambda: _queue_unseen_event())
        loop.after(0.5, loop.state["gate"].set)   # 0.5 秒返回：在宽限内
        out = loop.run(_reply("terminal", "c1"))
        assert out["status"] == "blocked"
        assert _tool_rows(loop)[0]["content"] == REAL
        assert _rows(loop.db) == {} and loop.ag._tool_yield_streak == 0

    def test_arrival_bell_wakes_the_yield_wait_without_polling(self, loop, monkeypatch):
        """门铃化：标记落完 fire_arrival，等待循环即醒——轮询间隔调到 5 秒也秒让
        （没有门铃的话要等满一拍才看得见标记）。标记落时工具已磨过免宽限线，
        门铃一响立刻转，不等宽限。"""
        monkeypatch.setattr(agent_mod, "TOOL_YIELD_POLL_S", 5.0)
        # 本条测的是「铃即醒」不是宽限线——显式钉 floor=0，免得标记时刻和
        # 工具起点恰差免宽限线整 1 秒、机器抖一下就滑进宽限侧（2026-12-21 实测抖）。
        loop.ag.tool_yield_policy = ToolYieldPolicy(
            kinds=("message",), grace_s=5.0, no_grace_after_s=0.0, max_runtime_s=60.0)
        loop.state["gate"].clear()
        started = time.time()

        def _mark_and_ring():
            _queue_unseen_event()
            fire_arrival(IID)                     # 生产链：knock → worker 收铃 → fire_arrival

        loop.after(1.15, _mark_and_ring)
        loop.after(3.0, loop.state["gate"].set)
        loop.run(_reply("terminal", "c1"))
        waited = _tool_rows(loop)[0]["at"] - started
        _receipt(_tool_rows(loop)[0]["content"])
        assert waited < 2.0


# ── 名额与上限 ────────────────────────────────────────────────────────


class TestBudgets:
    def test_yield_streak_limit_falls_back_to_direct_dispatch(self, loop):
        ag, policy = loop.ag, loop.ag.tool_yield_policy
        ag._tool_yield_streak = policy.max_yields
        result, yielded = ag._run_tool("terminal", {"cmd": "a"}, "s-yield", "c1")
        assert (result, yielded) == (REAL, False)
        assert loop.dispatches[-1]["thread"] == threading.current_thread().name   # 同步派发
        assert _rows(loop.db) == {}

    def test_full_background_still_yields_into_the_queue(self, loop):
        """名额占满也不卡人（zhp 2026-12-17）：再来的慢工具照样让路，回执写明在排队；
        等有空位它自己开跑，结局照常回来。"""
        held = _hold_background(loop)
        loop.after(0.1, _say)                                 # 它在排队，没有「起跑那一刻」可用
        result, yielded = loop.ag._run_tool("terminal", {"cmd": "fg"}, "s-yield", "c1")
        assert yielded and _receipt(result)["queued"] is True
        assert loop.ag._tool_yield_streak == 1
        assert len(_rows(loop.db)) == len(held) + 1           # 多了这一条 running
        assert tool_jobs.background_count(IID) == len(held)    # 排队的不占名额
        assert loop.emitted == []

        loop.state["gates"]["bg"].set()                       # 有空位了
        assert _wait(lambda: len(loop.emitted) == len(held) + 1)
        payload = next(p for _kind, p in loop.emitted if p["tool_call_id"] == "c1")
        assert payload["status"] == "ok" and payload["result"] == REAL
        waited = payload["queue_wait_s"]                     # 排了半秒多：取整成 0 或 1
        assert waited <= 1
        assert ("其中排队" in payload["when_block"]) == (waited > 0)

    def test_full_background_with_nobody_calling_waits_in_line_then_runs(self, loop):
        """名额占满、没人叫：排在队里等，轮到了自己跑完——不留任何痕迹，结果照旧。"""
        held = _hold_background(loop)
        loop.after(0.3, loop.state["gates"]["bg"].set)
        result, yielded = loop.ag._run_tool("terminal", {"cmd": "fg"}, "s-yield", "c1")
        assert (result, yielded) == (REAL, False)
        assert loop.ag._tool_yield_streak == 0
        assert set(_rows(loop.db)) == {job.job_id for job in held}
        assert {p["tool_call_id"] for _kind, p in loop.emitted} == {j.tool_call_id for j in held}
        assert loop.dispatches[-1]["thread"] != threading.current_thread().name

    def test_several_slow_tools_can_all_be_in_the_background(self, loop):
        """zhp 2026-12-17：工具执行「几个都好，比如五六个」——缺省名额不止一个。
        第一个已转后台还没完，第二个慢工具又撞上有人叫，照样转后台。"""
        loop.state["gates"]["a"] = threading.Event()
        loop.state["gates"]["b"] = threading.Event()
        loop.state["on_start"] = lambda name: _say(name)
        first, yielded = loop.ag._run_tool("terminal", {"cmd": "a"}, "s-yield", "c1")
        assert yielded and _receipt(first)["status"] == "running"

        loop.ag._injected_signal_event_ids.add(9001)          # 第一条「有人叫」已带进对话
        loop.state["on_start"] = lambda name: signal_new_events(
            [_msg_event(eid=9002)], instance_id=IID)
        second, yielded = loop.ag._run_tool("terminal", {"cmd": "b"}, "s-yield", "c2")
        assert yielded and _receipt(second)["status"] == "running"

        assert loop.ag._tool_yield_streak == 2
        rows = _rows(loop.db)
        assert tool_jobs.background_count(IID) == 2 == len(rows)
        assert {r["tool_call_id"] for r in rows.values()} == {"c1", "c2"}

    def test_max_yields_zero_switches_yielding_off(self, loop):
        loop.ag.tool_yield_policy = ToolYieldPolicy(kinds=("message",), max_yields=0, grace_s=0.2)
        loop.state["gate"].clear()
        loop.state["on_start"] = lambda name: _say(name)
        loop.after(0.7, loop.state["gate"].set)
        loop.run(_reply("terminal", "c1"))
        assert _tool_rows(loop)[0]["content"] == REAL
        assert _rows(loop.db) == {}

    def test_no_policy_means_direct_dispatch(self, loop):
        loop.ag.tool_yield_policy = None
        loop.run(_reply("terminal", "c1"))
        assert _tool_rows(loop)[0]["content"] == REAL
        assert _dispatches_of(loop, "terminal")[0]["thread"] == threading.current_thread().name

    def test_disabled_policy_means_direct_dispatch(self, loop):
        loop.ag.tool_yield_policy = ToolYieldPolicy(kinds=("message",), enabled=False)
        loop.run(_reply("terminal", "c1"))
        assert _tool_rows(loop)[0]["content"] == REAL
        assert _dispatches_of(loop, "terminal")[0]["thread"] == threading.current_thread().name


# ── 发消息不豁免 ──────────────────────────────────────────────────────


class TestSendMessageIsNotExempt:
    def test_prespeak_send_message_goes_through_the_same_rule(self, loop):
        loop.state["gate"].clear()
        loop.state["on_start"] = lambda name: _say(name)
        loop.ag._voice_prespeak_chars = 3
        out = loop.run(_reply("send_message", "c1", {"text": "在的"}))
        assert out["status"] == "blocked"
        receipt = _receipt(_tool_rows(loop)[0]["content"])
        assert receipt["tool"] == "send_message"
        assert rc.get_voice_prespeak_offset() == 0          # 预读偏移用完即清
        loop.state["gate"].set()
        assert _wait(lambda: loop.emitted)
        assert len(_dispatches_of(loop, "send_message")) == 1     # 只派发一次，没有重复

    def test_job_thread_sees_the_prespeak_offset_set_at_dispatch(self, loop):
        """预读偏移是 ContextVar：派发那一刻拷进后台线程，主线程随后清掉也不影响。"""
        loop.state["gate"].clear()
        loop.state["on_start"] = lambda name: _say(name)
        rc.set_voice_prespeak_offset(7)
        try:
            _result, yielded = loop.ag._run_tool("send_message", {"text": "在的"}, "s-yield", "c1")
            assert yielded is True
        finally:
            rc.reset_voice_prespeak_offset()                # 主循环拿到回执后照常清偏移
        loop.state["gate"].set()
        assert _wait(lambda: _dispatches_of(loop, "send_message"))
        sent = _dispatches_of(loop, "send_message")[0]
        assert sent["prespeak_at_entry"] == 7 and sent["prespeak_at_end"] == 7


# ── 对话记录里的配对 ──────────────────────────────────────────────────


class TestPairing:
    def _history(self, result_row_role: str) -> list[dict]:
        receipt = json.dumps({"status": "running", "job_id": "tj_1", "tool": "terminal"})
        history = [
            {"role": "user", "content": "唤醒提示"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "type": "function",
                 "function": {"name": "terminal", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "name": "terminal", "content": receipt},
        ]
        text = _render_signal_message({"event_id": 7, "kind": "tool_result", "payload": {
            "job_id": "tj_1", "tool": "terminal", "tool_call_id": "c1", "status": "ok",
            "result": "真结果", "started_at": 1_700_000_000.0}})
        late = {"role": result_row_role, "content": text}
        if result_row_role == "tool":
            late.update({"tool_call_id": "c1", "name": "terminal"})
        history.append(late)
        return history

    def test_receipt_then_result_survive_wire_time_pairing_rules(self):
        history = self._history("user")
        assert _repair_unanswered_tool_calls(history) == 0       # 回执就是 c1 的答复，不补占位
        _sanitize_payload_messages(history)
        assert [m["role"] for m in history] == ["user", "assistant", "tool", "user"]
        assert json.loads(history[2]["content"])["status"] == "running"
        assert history[3]["content"].startswith("[#7 · 会话中途送达]")

    def test_why_the_result_must_not_be_a_second_tool_row(self):
        """同一个调用标识的第二条 tool 行会被当孤儿删掉——结局只能走 user 行。"""
        history = self._history("tool")
        _sanitize_payload_messages(history)
        assert [m["role"] for m in history] == ["user", "assistant", "tool"]
        assert json.loads(history[2]["content"])["status"] == "running"


# ── 结局送达 ──────────────────────────────────────────────────────────


@pytest.fixture
def real_bus(loop, monkeypatch):
    """把夹具换掉的事件总线函数换回真的（同一个临时 state.db）。"""
    monkeypatch.setattr(ev, "emit_event", loop.real_emit)
    monkeypatch.setattr(ev, "pop_due_events", loop.real_pop)
    monkeypatch.setattr(ev, "unconsume_events", loop.real_unconsume)
    monkeypatch.setattr(ev, "_wake_or_inject", lambda eid: None)
    return loop


def _emit_result(loop, *, job_id="tj_inject", result="合计 42 行") -> int:
    eid = ev.emit_event("tool_result", tool_jobs.build_payload(
        job_id=job_id, tool="terminal", tool_call_id="c1", session_id="s-yield",
        started_at=time.time() - 3, status="ok", result=result,
        arguments=tool_jobs.arguments_text({"command": "sleep 5"})))
    assert eid > 0
    signal_new_events(ev.pop_due_events(), instance_id=IID)
    return eid


def _signal_rows(messages: list[dict]) -> list[dict]:
    return [m for m in messages if m.get("tool_name") == "wake_signal"]


class TestResultDelivery:
    def test_result_event_is_injected_as_a_wake_signal_user_row(self, real_bus):
        eid = _emit_result(real_bus)
        messages: list[dict] = [{"role": "user", "content": "唤醒提示"}]
        assert AIAgent._inject_signalled_events(real_bus.ag, messages) is True
        row = _signal_rows(messages)[0]
        assert row["role"] == "user"
        lines = row["content"].split("\n")
        # 头 + 只说事实的五段（调用时间 / 调用入参 / 返回）——zhp 2026-12-18 定的格式
        assert lines[0] == f"[#{eid} · 会话中途送达]"
        assert lines[1] == "后台工具调用结果返回了"
        assert lines[2].startswith("调用时间：20")
        assert lines[3:6] == ["调用入参：", "command: sleep 5", "返回："]
        assert lines[6] == "合计 42 行"
        # 没有提示层：除了这条结局消息，不再多出任何指导模型怎么做的话
        assert not any("不是新任务" in str(m.get("content")) for m in messages[1:])
        # write-then-show：库里已有这条送达（去重钥匙）、事件已消费、信号池已清
        assert real_bus.db.count_event_deliveries("s-yield", eid) == 1
        assert ev.peek_unconsumed_event(eid) is None
        assert eid in real_bus.ag._injected_signal_event_ids

    def test_result_is_not_delivered_twice_after_a_rollback(self, real_bus):
        """wake 失败回滚会把已投递的事件反消费重排队：下一醒看到它已送过 → 只补消费。"""
        eid = _emit_result(real_bus)
        messages: list[dict] = []
        AIAgent._inject_signalled_events(real_bus.ag, messages)
        assert len(_signal_rows(messages)) == 1

        ev.unconsume_events([eid])                           # 回滚：事件重新待处理
        signal_new_events([{"event_id": eid, "kind": "tool_result", "payload": {}}],
                          instance_id=IID)
        real_bus.ag._injected_signal_event_ids.clear()       # 新的一醒：模型侧去重集是新的
        AIAgent._inject_signalled_events(real_bus.ag, messages)
        assert len(_signal_rows(messages)) == 1             # 没有第二行
        assert ev.peek_unconsumed_event(eid) is None        # 但账上消费掉了


# ── 唤醒对账 ──────────────────────────────────────────────────────────


def _signal_appends(loop) -> list[dict]:
    return [a for a in loop.appends if a.get("tool_name") == "wake_signal"]


class TestReconcileOnWake:
    def test_dead_running_job_is_closed_out_at_wake_start(self, loop):
        loop.db.insert_tool_job(
            job_id="tj_dead", instance_id=IID, session_id="s-old", tool_name="terminal",
            tool_call_id="c_old", started_at=time.time() - 600, deadline_at=time.time() + 1200,
            arguments_json='{"command": "sleep 5"}',      # 库里是入参原文
        )
        loop.run(_reply("terminal", "c1"))
        delivered = [a for a in _signal_appends(loop) if "引擎在它跑完前重启" in a["content"]]
        assert len(delivered) == 1
        # 只说事实：标题 / 调用时间 / 调用入参 / 返回——没有「被重启打断」这类标签话
        lines = delivered[0]["content"].split("\n")       # 对账直接送进对话，没有中途送达的头
        assert delivered[0]["role"] == "user" and lines[0] == "后台工具调用结果返回了"
        assert lines[2:5] == ["调用入参：", "command: sleep 5", "返回："]
        assert any("引擎在它跑完前重启" in str(m.get("content"))
                   for m in loop.payloads[0])                    # 模型这一醒第一轮就看到
        assert _rows(loop.db)["tj_dead"]["event_id"] == -1

    def test_finished_but_undelivered_result_is_delivered_at_wake_start(self, loop):
        payload = tool_jobs.build_payload(
            job_id="tj_lost", tool="terminal", tool_call_id="c_lost", session_id="s-old",
            started_at=time.time() - 60, status="ok", result="丢了半路的结局")
        loop.db.insert_tool_job(
            job_id="tj_lost", instance_id=IID, session_id="s-old", tool_name="terminal",
            tool_call_id="c_lost", started_at=time.time() - 60, deadline_at=time.time() + 1200,
        )
        loop.db.finish_tool_job("tj_lost", status="ok",
                                payload_json=json.dumps(payload, ensure_ascii=False))
        loop.run()
        delivered = [a for a in _signal_appends(loop) if "丢了半路的结局" in a["content"]]
        assert len(delivered) == 1 and delivered[0]["content"].endswith("返回：\n丢了半路的结局")
        assert _rows(loop.db)["tj_lost"]["event_id"] == -1

    def test_reconcile_failure_does_not_break_the_wake(self, loop, monkeypatch):
        def _boom(self):
            raise RuntimeError("database is locked")

        monkeypatch.setattr(SessionDB, "list_open_tool_jobs", _boom)
        out = loop.run(_reply("terminal", "c1"))
        assert out["status"] == "blocked"
        assert _tool_rows(loop)[0]["content"] == REAL

    def test_no_session_db_or_id_means_no_reconcile(self, loop):
        for partial in ({"session_db": None}, {"instance_id": ""}, {"session_id": ""}):
            agent = SimpleNamespace(session_db=loop.db, instance_id=IID, session_id="s")
            vars(agent).update(partial)
            assert AIAgent._reconcile_tool_jobs(agent, []) == 0


# ── 派发后钩子 ────────────────────────────────────────────────────────


class TestPostDispatchHooks:
    def test_reveal_revoke_is_skipped_for_a_receipt(self, loop):
        """让路回执不带 preview——不能被当「预览消失」把本轮授权收回去。"""
        tool_registry._tools["reveal_tool"] = SimpleNamespace(reveals_tools_on=("secret_tool",))
        try:
            loop.state["gate"].clear()
            loop.state["on_start"] = lambda name: _say(name)
            loop.results["reveal_tool"] = '{"preview": true}'
            loop.run(_reply("reveal_tool", "c1"))
            assert _receipt(_tool_rows(loop)[0]["content"])["tool"] == "reveal_tool"
            assert "preview:reveal_tool" not in [r[1] for r in loop.revokes]
            loop.state["gate"].set()
            assert _wait(lambda: loop.emitted)
        finally:
            tool_registry._tools.pop("reveal_tool", None)

    def test_reveal_revoke_still_runs_for_a_real_result(self, loop):
        """对照：没让路时原逻辑不变——结果里 preview 没了就收回。"""
        tool_registry._tools["reveal_tool"] = SimpleNamespace(reveals_tools_on=("secret_tool",))
        try:
            loop.results["reveal_tool"] = '{"preview": false}'
            loop.run(_reply("reveal_tool", "c1"))
            assert _rows(loop.db) == {}
            assert "preview:reveal_tool" in [r[1] for r in loop.revokes]
        finally:
            tool_registry._tools.pop("reveal_tool", None)


# ── 巡视异常退回照常等 ────────────────────────────────────────────────


class TestWaitLoopRobustness:
    def test_thread_start_failure_falls_back_to_direct_dispatch(self, loop, monkeypatch, caplog):
        """后台线程起不来 = 工具还没执行：直接派发一次，不重复、不崩唤醒。"""

        def _cannot_start(**kwargs):
            raise RuntimeError("can't start new thread")

        monkeypatch.setattr(tool_jobs, "start_job", _cannot_start)
        loop.state["on_start"] = lambda name: _say(name)
        with caplog.at_level(logging.WARNING, logger="infrastructure.ai.agent"):
            out = loop.run(_reply("terminal", "c1"))
        assert out["status"] == "blocked"
        assert _tool_rows(loop)[0]["content"] == REAL
        assert len(_dispatches_of(loop, "terminal")) == 1
        assert _dispatches_of(loop, "terminal")[0]["thread"] == threading.current_thread().name
        assert _rows(loop.db) == {}
        assert any("TOOL_YIELD_START_FAILED" in r.message for r in caplog.records)

    def test_watch_failure_falls_back_to_waiting_for_the_result(self, loop, caplog):
        def _boom(started, kinds):
            raise RuntimeError("peek failed")

        loop.ag._yield_signalled_since = _boom
        loop.state["gate"].clear()
        loop.state["on_start"] = lambda name: _say(name)
        loop.after(0.7, loop.state["gate"].set)
        with caplog.at_level(logging.WARNING, logger="infrastructure.ai.agent"):
            loop.run(_reply("terminal", "c1"))
        assert _tool_rows(loop)[0]["content"] == REAL
        assert _rows(loop.db) == {} and loop.emitted == []
        assert any("TOOL_YIELD_WAIT_FAILED" in r.message for r in caplog.records)


# ── 停机登记 ──────────────────────────────────────────────────────────


class TestShutdownWiring:
    def test_instance_signal_handler_notes_stopping_before_stopping(self):
        """实例进程一收到停止信号就先登记停机（gateway 信号处理器 → tool_jobs）。

        2026-12-18 真机实测：整机停机把后台命令一并掐掉，不登记就会记成「工具失败」。
        登记必须在 ``stop_event.set()`` 之前——收尾一启动，工具子进程就可能已经返回。
        """
        import inspect

        from infrastructure.http import server

        source = inspect.getsource(server.run_instance_gateway)
        handler = source.split("def _signal_handler", 1)[1].split("stop_event.set()", 1)[0]
        assert "note_instance_stopping(instance_id)" in handler


# ── 不动系统提示 ──────────────────────────────────────────────────────


class TestSystemPromptUntouched:
    """这个功能不往系统提示里塞东西（zhp 2026-12-18「不要啥都往系统提示词塞」）：
    回执和结局消息自己说清楚，系统提示一个字都不多。"""

    def test_no_model_note_anywhere(self):
        import domain.identity.system_prompts as sp
        import domain.lifecycle.scheduler as scheduler_mod

        assert not hasattr(sp, "TOOL_YIELD_PROMPT")
        assert not hasattr(scheduler_mod, "_append_tool_yield_prompt")

    def test_wake_assembly_reads_the_policy_but_leaves_the_system_prompt_alone(self):
        import inspect

        from domain.lifecycle import scheduler as scheduler_mod

        source = inspect.getsource(scheduler_mod._wake_digital_life_inner_safe)
        assert "TOOL_YIELD" not in source and "_append_tool_yield" not in source
        # 策略照旧读出来交给 agent（让路靠它），只是不再拿它去改系统提示
        assert "load_tool_yield_policy" in source and "tool_yield_policy=_tool_yield_policy" in source
