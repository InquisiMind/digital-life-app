"""后台工具任务管理器与会话库账本（spec 008 工具节点抢占）。

钉住的事（data-model.md「不变式」与「并发协议」）：
- 一个任务从 running 出发只走到一个终态，终态不回退；
- 让路判定与结果到达互斥（同一把锁下二选一）；
- 收口顺序：先写结局行 → 再发 tool_result 事件 → 最后回填事件号；
- 到最长运行时间按超时收口，迟到结果丢弃；
- 醒来对账：死 running 补「被重启打断」、结局未送达的补送、已送达的不动；
- 后台名额满了不挡：排队等空位、先来的先上；排到截止仍没轮到 → 按超时收口、不派发；
- 实例停机后收口拿到「失败」→ 按「被重启打断」记账、不发事件，下次唤醒对账补送；
- 后台线程与看门狗都带得走上下文（实例身份、事件通道）；
- 给界面的事件（第二步）：工具步骤事件带任务号，让路 / 收口各发一条 tool_job，
  停机收口不发；测试里只记录、不发（不碰网络）。
"""
import json
import re
import threading
import time

import pytest

import interfaces.tools  # noqa: F401  — 包 __init__ 把 registry 子模块影子成实例
from domain.lifecycle.events import (
    reset_instance_context,
    set_instance_context,
)
from domain.lifecycle.response_policy import ToolYieldPolicy
from domain.lifecycle.runtime_context import get_current_tool_job_id
from infrastructure.ai import tool_jobs
from infrastructure.ai.session_db import SessionDB
from infrastructure.config import (
    get_app_instance_id,
    reset_current_instance_id,
    set_current_instance_id,
)
from interfaces.tools.registry import registry as tool_registry

IID = "t-tool-jobs"


def _wait(cond, timeout: float = 5.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


@pytest.fixture
def env(tmp_path, monkeypatch):
    """临时数据根 + 实例上下文；派发与发事件换成可编排的桩。

    state.gate：桩派发的放行闸。clear() 后派发阻塞在闸上（模拟慢工具），
    set() 放行。start() 返回时已放行（快工具）。
    """
    monkeypatch.setattr("infrastructure.config.get_project_root", lambda: tmp_path)
    # 与生产唤醒线程同款（events._bg_wake）：实例身份 + 事件通道两个上下文都设
    token = set_current_instance_id(IID)
    ctx_token = set_instance_context(IID)
    db = SessionDB(tmp_path / "state.db")
    emitted: list[tuple[str, dict]] = []
    state = {
        "emit_raises": False,
        "next_eid": 100,
        "gate": threading.Event(),
        "thread_ids": [],
        "names": [],
        "emit_channels": [],
    }
    state["gate"].set()
    result_text: dict[str, str] = {}

    def _fake_dispatch(name, arguments, session_id=""):
        state["thread_ids"].append(get_app_instance_id())
        state["names"].append(name)
        if not state["gate"].wait(10):
            return json.dumps({"error": "test gate timeout"})
        return result_text.get("text", json.dumps({"ok": True, "tool": name}, ensure_ascii=False))

    def _fake_emit(kind, payload=None, **kwargs):
        from domain.lifecycle.events import _get_instance_channel

        state["emit_channels"].append(_get_instance_channel())
        if state["emit_raises"]:
            raise RuntimeError("emit down")
        state["next_eid"] += 1
        emitted.append((kind, payload))
        return state["next_eid"]

    monkeypatch.setattr(tool_registry, "dispatch", _fake_dispatch)
    monkeypatch.setattr("domain.lifecycle.events.emit_event", _fake_emit)
    # 给界面的事件只记录、不发（spec 008 第二步）：测试不碰网络，顺序在这里断言
    state["page_events"] = []
    monkeypatch.setattr(tool_jobs, "_push_page_event",
                        lambda iid, event: state["page_events"].append({"instance": iid, **event}))
    try:
        yield {"db": db, "emitted": emitted, "state": state, "root": tmp_path,
               "result_text": result_text, "page_events": state["page_events"]}
    finally:
        state["gate"].set()
        deadline = time.time() + 2                     # 等这一轮的后台线程（含排队的）都收尾
        while time.time() < deadline and tool_jobs._live.get(IID):
            time.sleep(0.02)
        tool_jobs._jobs.clear()
        tool_jobs._live.clear()
        reset_instance_context(ctx_token)
        reset_current_instance_id(token)


def _policy(**over) -> ToolYieldPolicy:
    base = {"kinds": ("message",), "grace_s": 0.5, "max_runtime_s": 60.0}
    base.update(over)
    return ToolYieldPolicy(**base)


def _start(env, *, tool="terminal", policy=None, db="use-default", **kw):
    """起一个任务；db 传 None 表示没有会话库的临时会话。"""
    return tool_jobs.start_job(
        instance_id=IID, session_id=kw.get("session_id", "s1"), tool_name=tool,
        tool_call_id=kw.get("tool_call_id", "call_1"), arguments={"cmd": "x"},
        started_at=time.time(),
        db=(env["db"] if db == "use-default" else db),
        policy=policy or _policy(),
    )


def _wait_dispatched(env, before: int, n: int = 1) -> None:
    """等 n 个任务真的开始派发。拿到名额和开始派发之间有一小段空当（机器忙时线程会被
    挂起几十毫秒），不等它，「后面排队的在等、前面占位的已经开跑」这类断言就没有着落
    （2026-12-18 全量里撞上一次）。"""
    assert _wait(lambda: len(env["state"]["thread_ids"]) >= before + n), "任务没开始派发"


def _start_blocked(env, **kw):
    """起一个卡在闸上的慢工具并让路——返回 (job, policy)。调用方最后要 gate.set()。"""
    env["state"]["gate"].clear()
    policy = _policy(max_runtime_s=kw.pop("max_runtime_s", 60.0))
    n0 = len(env["state"]["thread_ids"])
    job = _start(env, policy=policy, **kw)
    assert tool_jobs.claim_yield(job, policy=policy) is True
    _wait_dispatched(env, n0)
    return job, policy


def _rows(env):
    return {r["job_id"]: dict(r) for r in env["db"]._conn.execute("SELECT * FROM tool_jobs")}


def _closed(env, job_id: str) -> bool:
    """收口三步（写结局行 → 发事件 → 回填事件号）走完、后台名额已释放。

    结局行先于事件落盘——只等行变成终态就去取事件会抢跑。
    """
    row = _rows(env).get(job_id)
    return (bool(env["emitted"]) and row is not None and row["event_id"] is not None
            and tool_jobs.background_count(IID) == 0)


# ── 生命周期 ──────────────────────────────────────────────────────────


class TestJobLifecycle:
    def test_complete_without_yield_leaves_no_trace(self, env):
        job = _start(env)
        assert job.done.wait(5)
        assert job.result is not None and job.yielded is False
        assert _rows(env) == {}
        assert env["emitted"] == []
        assert tool_jobs.background_count(IID) == 0

    def test_yielded_job_finishes_row_then_event_then_event_id(self, env):
        job, _ = _start_blocked(env)
        rows = _rows(env)
        assert rows[job.job_id]["status"] == "running" and rows[job.job_id]["event_id"] is None
        assert rows[job.job_id]["tool_name"] == "terminal"
        assert rows[job.job_id]["tool_call_id"] == "call_1"
        assert rows[job.job_id]["deadline_at"] - rows[job.job_id]["started_at"] == pytest.approx(60.0)
        assert tool_jobs.background_count(IID) == 1

        env["state"]["gate"].set()
        assert _wait(lambda: _closed(env, job.job_id))

        row = _rows(env)[job.job_id]
        assert row["status"] == "ok"
        kind, payload = env["emitted"][0]
        assert kind == "tool_result"
        assert json.loads(row["payload_json"]) == payload
        assert payload["job_id"] == job.job_id and payload["tool"] == "terminal"
        assert payload["tool_call_id"] == "call_1" and payload["session_id"] == "s1"
        assert payload["status"] == "ok" and payload["status_label"] == "成功"
        assert payload["result"].startswith('{"ok"') and payload["truncated"] is False
        # 用时是取整秒的数：机器忙时可能是 1 秒而不是 0 秒，只断言格式
        assert payload["when_block"].startswith("开始于 ") and re.search(r"用时 \d+ 秒", payload["when_block"])
        # 给模型看的只有调用时间 / 调用入参 / 返回（zhp 2026-12-18 定的格式），只说事实
        assert payload["arguments"] == "cmd: x"
        assert payload["result_block"] == payload["result"]
        assert payload["reason"] == "terminal 执行完毕（成功）"
        assert row["event_id"] == 101                      # 事件号回填
        assert tool_jobs.background_count(IID) == 0

    def test_mutex_result_first_means_no_yield(self, env):
        """工具先返回 → 再 claim：不让路、不落行（二者互斥）。"""
        job = _start(env)
        assert job.done.wait(5)
        assert tool_jobs.claim_yield(job, policy=_policy()) is False
        assert job.yielded is False
        assert _rows(env) == {} and env["emitted"] == []

    def test_mutex_claim_first_means_result_goes_to_event(self, env):
        """先让路 → 工具随后返回：结果走事件，主循环手里只有回执。"""
        job, _ = _start_blocked(env)
        env["state"]["gate"].set()
        assert job.done.wait(5)
        assert _wait(lambda: len(env["emitted"]) == 1)
        assert _rows(env)[job.job_id]["status"] == "ok"

    def test_error_result_is_classified(self, env):
        env["result_text"]["text"] = json.dumps({"error": "boom"}, ensure_ascii=False)
        job, _ = _start_blocked(env)
        env["state"]["gate"].set()
        assert _wait(lambda: _closed(env, job.job_id))
        payload = env["emitted"][0][1]
        assert payload["status_label"] == "失败" and "boom" in payload["result"]

    def test_claim_fails_when_persist_fails(self, env, monkeypatch):
        timers: list[threading.Timer] = []

        class _SpyTimer(threading.Timer):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                timers.append(self)

        class _Broken:
            def insert_tool_job(self, **kw):
                raise RuntimeError("disk full")

        monkeypatch.setattr(threading, "Timer", _SpyTimer)
        env["state"]["gate"].clear()
        job = _start(env, db=_Broken())
        assert tool_jobs.claim_yield(job, policy=_policy()) is False
        assert job.no_yield is True and job.yielded is False and job.timer is None
        assert timers[0].finished.is_set()               # 看门狗已撤，不会空转到点
        assert job.job_id not in tool_jobs._jobs.get(IID, {})    # 没让成：不进「已让路」的账
        env["state"]["gate"].set()
        assert job.done.wait(5)
        assert tool_jobs.background_count(IID) == 0     # 跑完名额就还回去了
        assert env["emitted"] == []          # 没让路 → 不发事件

    def test_watchdog_start_failure_leaves_no_trace(self, env, monkeypatch):
        """看门狗线程起不来：不让路、不落行、不留注册——调用方照常等结果。"""

        def _cannot_start(self):
            raise RuntimeError("can't start new thread")

        monkeypatch.setattr(threading.Timer, "start", _cannot_start)
        env["state"]["gate"].clear()
        job = _start(env)
        assert tool_jobs.claim_yield(job, policy=_policy()) is False
        assert job.yielded is False and job.no_yield is True and job.timer is None
        assert _rows(env) == {} and job.job_id not in tool_jobs._jobs.get(IID, {})
        env["state"]["gate"].set()
        assert job.done.wait(5)
        assert tool_jobs.background_count(IID) == 0
        assert env["emitted"] == []

    def test_claim_without_db_still_yields(self, env):
        job, _ = _start_blocked(env, db=None)
        env["state"]["gate"].set()
        assert job.done.wait(5)
        assert _wait(lambda: len(env["emitted"]) == 1)

    def test_crashing_handler_still_closes(self, env, monkeypatch):
        def _boom(name, arguments, session_id=""):
            env["state"]["thread_ids"].append(get_app_instance_id())   # 同标准桩：起跑即记账
            env["state"]["gate"].wait(10)
            raise KeyboardInterrupt("stop")

        monkeypatch.setattr(tool_registry, "dispatch", _boom)
        job, _ = _start_blocked(env)
        env["state"]["gate"].set()
        assert _wait(lambda: _closed(env, job.job_id))
        assert "KeyboardInterrupt" in env["emitted"][0][1]["result"]

    def test_receipt_text_shape(self, env):
        job = _start(env)
        raw = tool_jobs.receipt_text(job)
        receipt = json.loads(raw)
        assert receipt["status"] == "running" and receipt["job_id"] == job.job_id
        assert receipt["tool"] == "terminal" and len(receipt["started_at"]) == 19
        # 说明只说事实（zhp 2026-12-18 定的措辞）；行为指导在系统提示里，回执不重复
        assert receipt["note"] == (
            "本次调用耗时超过阈值，已转为后台继续执行，执行完成后系统会告知你。")
        assert "不要重复发起" not in raw and "主人" not in raw
        # 派发后钩子靠这些键判断——回执一个都不能带
        for forbidden in ("preview", "sent", "__l4_block__", "resting"):
            assert forbidden not in raw

    @pytest.mark.parametrize("result,expected", [
        ('{"ok": true}', "ok"),
        ('{"error": "x"}', "error"),
        ('{"error": null, "out": 1}', "ok"),
        ('{"status": "timeout"}', "error"),
        ("not json at all", "ok"),
        ("[1, 2]", "ok"),
    ])
    def test_classify_result(self, result, expected):
        assert tool_jobs.classify_result(result) == expected


class TestTimeout:
    def test_deadline_closes_job_and_discards_late_result(self, env):
        job, _ = _start_blocked(env, max_runtime_s=1.0)
        assert _wait(lambda: _closed(env, job.job_id), timeout=6)   # 收口三步走完、名额已释放
        assert len(env["emitted"]) == 1
        payload = env["emitted"][0][1]
        assert payload["status"] == "timeout" and payload["status_label"] == "超时未结束"
        assert payload["result"] == "" and payload["duration_s"] == 1
        assert "最长运行时间 1 秒" in payload["when_block"]
        assert "没有结果" in payload["result_block"]
        # 看门狗在自己的上下文副本里发事件：通道仍是让路发生的那条实例通道
        assert env["state"]["emit_channels"] == [f"instance:{IID}"]

        env["state"]["gate"].set()                        # 迟到结果到达
        assert job.done.wait(5)
        time.sleep(0.2)
        assert len(env["emitted"]) == 1                   # 不发第二条
        assert _rows(env)[job.job_id]["status"] == "timeout"

    def test_deadline_does_nothing_if_result_already_in(self, env):
        job = _start(env)
        assert job.done.wait(5)
        tool_jobs._on_deadline(job)
        assert job.closed is False and env["emitted"] == []

    def test_watchdog_runs_in_its_own_context_copy(self, env):
        """看门狗发事件不依赖调用线程当下的上下文（Timer 线程本来就没有）。"""
        from domain.lifecycle.events import _get_instance_channel

        job, _ = _start_blocked(env)
        expected_channel = _get_instance_channel()
        tok = set_instance_context("someone-else")        # 当前线程换到别的实例通道
        try:
            job.ctx_timer.run(tool_jobs._on_deadline, job)   # 模拟看门狗在拷贝的上下文里触发
        finally:
            reset_instance_context(tok)
        assert env["state"]["emit_channels"] == [expected_channel]
        assert env["emitted"][0][1]["status"] == "timeout"


class TestQueue:
    """后台名额满了不挡（zhp 2026-12-17）：排队等空位，先来的先上，到截止仍没轮到就不派发。"""

    @pytest.fixture(autouse=True)
    def fast_poll(self, monkeypatch):
        monkeypatch.setattr(tool_jobs, "SLOT_POLL_S", 0.02)

    @staticmethod
    def _hold(env, cap=1):
        """把后台名额占满：起 cap 个卡在闸上的任务并让路。调用方最后要 gate.set()。"""
        env["state"]["gate"].clear()
        policy = _policy(max_background=cap)
        held = []
        n0 = len(env["state"]["thread_ids"])
        for i in range(cap):
            job = _start(env, policy=policy, tool_call_id=f"c0-{i}")
            assert tool_jobs.claim_yield(job, policy=policy) is True
            held.append(job)
        _wait_dispatched(env, n0, cap)   # 等它们都真占住名额，后面的「排队」才有对照
        return policy, held

    def test_waiter_does_not_dispatch_until_a_slot_frees(self, env):
        policy, held = self._hold(env)
        waiter = _start(env, policy=policy, tool_call_id="c1")
        assert _wait(lambda: tool_jobs.is_waiting(waiter))
        assert len(env["state"]["thread_ids"]) == 1             # 排着队，没派发
        assert tool_jobs.background_count(IID) == 1             # 排队的不占名额
        receipt = json.loads(tool_jobs.receipt_text(waiter))
        assert receipt["status"] == "running" and receipt["queued"] is True
        assert receipt["note"] == (
            "后台名额已满，这次调用已排队，等有空位会自动开始执行；执行完成后系统会告知你。")
        assert "queued" not in json.loads(tool_jobs.receipt_text(held[0]))

        env["state"]["gate"].set()                               # 有空位了
        assert waiter.done.wait(5)
        assert waiter.result is not None and waiter.yielded is False
        assert len(env["state"]["thread_ids"]) == 2
        assert set(_rows(env)) == {held[0].job_id}               # 没让路的排队任务不留痕
        assert _wait(lambda: tool_jobs.background_count(IID) == 0)

    def test_waiters_go_in_the_order_they_arrived(self, env):
        policy, _ = self._hold(env)
        first = _start(env, tool="first", policy=policy, tool_call_id="c1")
        time.sleep(0.05)
        second = _start(env, tool="second", policy=policy, tool_call_id="c2")
        assert _wait(lambda: tool_jobs.is_waiting(first) and tool_jobs.is_waiting(second))

        env["state"]["gate"].set()
        assert _wait(lambda: len(env["state"]["names"]) == 3)
        assert env["state"]["names"] == ["terminal", "first", "second"]

    def test_waiter_past_deadline_closes_without_dispatching(self, env):
        _, _ = self._hold(env)
        tight = _policy(max_background=1, max_runtime_s=1.0)
        waiter = _start(env, policy=tight, tool_call_id="c1")
        assert tool_jobs.claim_yield(waiter, policy=tight) is True
        assert _wait(lambda: waiter.closed, timeout=5)          # 看门狗到点（最短 1 秒）

        assert _wait(lambda: (_rows(env).get(waiter.job_id) or {}).get("event_id"))
        assert len(env["state"]["thread_ids"]) == 1             # 排队的那次从没派发
        payload = env["emitted"][0][1]
        assert payload["status"] == "timeout"
        assert payload["reason"] == "terminal 排队超时，没有执行"
        assert payload["queue_wait_s"] == 1 and "没有执行" in payload["result_block"]
        assert tool_jobs.background_count(IID) == 1             # 占着名额的那个还在跑

    def test_result_says_how_long_it_waited_in_line(self, env):
        policy, _ = self._hold(env)
        waiter = _start(env, policy=policy, tool_call_id="c1")
        assert tool_jobs.claim_yield(waiter, policy=policy) is True
        time.sleep(1.1)                                          # 排队满 1 秒才进得了文案
        env["state"]["gate"].set()
        assert _wait(lambda: (_rows(env).get(waiter.job_id) or {}).get("event_id"))
        payload = next(p for _kind, p in env["emitted"] if p["job_id"] == waiter.job_id)
        assert payload["status"] == "ok" and payload["queue_wait_s"] == 1
        assert "其中排队 1 秒" in payload["when_block"]
        assert _wait(lambda: tool_jobs.background_count(IID) == 0)


class TestContext:
    def test_job_thread_sees_instance_identity(self, env):
        _start(env)
        assert _wait(lambda: env["state"]["thread_ids"])
        assert env["state"]["thread_ids"] == [IID]


class TestSpill:
    def test_large_result_spills_to_file(self, env, monkeypatch):
        monkeypatch.setattr(tool_jobs, "RESULT_INLINE_MAX", 50)
        big = "x" * 500
        env["result_text"]["text"] = big
        job, _ = _start_blocked(env)
        env["state"]["gate"].set()
        assert job.done.wait(5)
        assert _wait(lambda: env["emitted"])
        payload = env["emitted"][0][1]
        assert payload["truncated"] is True and payload["result"].startswith("x" * 50)
        assert "500 字符" in payload["result"]
        path = env["root"] / "apps" / IID / "data" / "tool_results" / f"{job.job_id}.txt"
        assert payload["result_file"] == str(path) and path.read_text(encoding="utf-8") == big
        assert str(path) in payload["result_block"]

    def test_short_result_not_spilled(self, env):
        job = _start(env)
        payload = tool_jobs.build_result_payload(job, "ok", '{"ok": true}')
        assert payload["truncated"] is False and payload["result_file"] == ""
        assert not (env["root"] / "apps" / IID / "data" / "tool_results").exists()


# ── 对账 ──────────────────────────────────────────────────────────────


def _insert_running(env, job_id, started=None):
    started = started or (time.time() - 600)
    env["db"].insert_tool_job(
        job_id=job_id, instance_id=IID, session_id="s0", tool_name="terminal",
        tool_call_id="call_old", started_at=started, deadline_at=started + 1800,
        arguments_json='{"command": "sleep 5"}',
    )


class TestReconcile:
    def test_dead_running_row_gets_interrupted(self, env):
        """进程被硬杀：行里只有账，入参原文是落库时一起存的——补送时再简化，带得上。"""
        _insert_running(env, "tj_dead")
        delivered: list[str] = []
        assert tool_jobs.reconcile_tool_jobs(env["db"], deliver=delivered.append) == 1
        assert len(delivered) == 1
        lines = delivered[0].split("\n")
        assert lines[0] == "后台工具调用结果返回了" and lines[2] == "调用入参："
        assert lines[3] == "command: sleep 5"
        assert lines[4:] == ["返回：", "（引擎在它跑完前重启，没有结果）"]
        row = _rows(env)["tj_dead"]
        assert row["status"] == "interrupted" and row["event_id"] == -1
        assert json.loads(row["payload_json"])["status"] == "interrupted"
        # 再对一次：不重复补
        assert tool_jobs.reconcile_tool_jobs(env["db"], deliver=delivered.append) == 0
        assert len(delivered) == 1
        assert env["emitted"] == []       # 被重启打断不走事件，直接送达

    def test_live_running_job_is_left_alone(self, env):
        job, _ = _start_blocked(env)
        delivered: list[str] = []
        assert tool_jobs.reconcile_tool_jobs(env["db"], deliver=delivered.append) == 0
        assert delivered == [] and _rows(env)[job.job_id]["status"] == "running"
        env["state"]["gate"].set()

    def test_delivered_row_is_left_alone(self, env):
        _insert_running(env, "tj_dead")
        env["db"].finish_tool_job("tj_dead", status="ok", payload_json="{}")
        env["db"].set_tool_job_event("tj_dead", 55)
        delivered: list[str] = []
        assert tool_jobs.reconcile_tool_jobs(env["db"], deliver=delivered.append) == 0
        assert delivered == []

    def test_finished_undelivered_row_is_delivered_inline(self, env):
        """进程在「写结局行」与「发事件」之间退出：下次唤醒直接把结局送进对话。"""
        _insert_running(env, "tj_dead")
        payload = tool_jobs.build_payload(
            job_id="tj_dead", tool="terminal", tool_call_id="call_old", session_id="s0",
            started_at=time.time() - 60, status="ok", result="hello result",
        )
        env["db"].finish_tool_job(
            "tj_dead", status="ok", payload_json=json.dumps(payload, ensure_ascii=False))
        delivered: list[str] = []
        assert tool_jobs.reconcile_tool_jobs(env["db"], deliver=delivered.append) == 1
        assert delivered[0].split("\n")[0] == "后台工具调用结果返回了"
        assert delivered[0].endswith("hello result")
        assert _rows(env)["tj_dead"]["event_id"] == -1

    def test_finished_row_without_payload_still_gets_a_closure(self, env):
        _insert_running(env, "tj_dead")
        env["db"].finish_tool_job("tj_dead", status="ok", payload_json=None)
        delivered: list[str] = []
        assert tool_jobs.reconcile_tool_jobs(env["db"], deliver=delivered.append) == 1
        assert delivered[0].endswith("返回：\n（结局内容没有留住）")

    def test_one_bad_row_does_not_block_the_rest_and_self_heals(self, env):
        now = time.time()
        _insert_running(env, "tj_a", started=now - 20)
        _insert_running(env, "tj_b", started=now - 10)
        calls: list[str] = []

        def _deliver(text):
            calls.append(text)
            if len(calls) == 1:
                raise RuntimeError("deliver failed on first")

        # 第一条（tj_a）投递抛异常：行已是 interrupted 但没记送达；第二条照常收尾
        assert tool_jobs.reconcile_tool_jobs(env["db"], deliver=_deliver) == 1
        assert len(calls) == 2
        rows = _rows(env)
        assert rows["tj_a"]["status"] == "interrupted" and rows["tj_a"]["event_id"] is None
        assert rows["tj_b"]["status"] == "interrupted" and rows["tj_b"]["event_id"] == -1
        # 下次对账把 tj_a 当「结局未送达」补上——不会永久悬着
        again: list[str] = []
        assert tool_jobs.reconcile_tool_jobs(env["db"], deliver=again.append) == 1
        assert len(again) == 1 and _rows(env)["tj_a"]["event_id"] == -1

    def test_emit_failure_then_reconcile_redelivers(self, env):
        """投递失败：结局行已写、事件号空 → 对账补送（FR-006 结果不丢）。"""
        env["state"]["emit_raises"] = True
        job, _ = _start_blocked(env)
        env["state"]["gate"].set()
        assert job.done.wait(5)
        assert _wait(lambda: _rows(env)[job.job_id]["status"] == "ok")
        assert _rows(env)[job.job_id]["event_id"] is None
        delivered: list[str] = []
        assert tool_jobs.reconcile_tool_jobs(env["db"], deliver=delivered.append) == 1
        assert '"ok"' in delivered[0]
        assert _rows(env)[job.job_id]["event_id"] == -1

    def test_list_failure_returns_zero(self, env):
        class _Broken:
            def list_open_tool_jobs(self):
                raise RuntimeError("locked")

        assert tool_jobs.reconcile_tool_jobs(_Broken(), deliver=lambda _t: None) == 0


# ── 停机 ──────────────────────────────────────────────────────────────


class TestShutdown:
    """实例进程停机：收口时拿到「失败」不算工具失败（2026-12-18 真机实测补的钉）。

    整机停机给实例整组进程发停止信号，后台命令和实例同一瞬间被掐；照实回流就成了
    「失败、退出码 -15」，模型只好瞎猜原因。登记停机后按「被重启打断」记账、不发事件。
    """

    @pytest.fixture(autouse=True)
    def _clear_stopping(self):
        try:
            yield
        finally:
            tool_jobs._stopping.discard(IID)

    def test_failure_while_stopping_is_interrupted_without_event(self, env):
        job, _ = _start_blocked(env)
        tool_jobs.note_instance_stopping(IID)
        assert tool_jobs.is_instance_stopping(IID) is True
        env["result_text"]["text"] = json.dumps(
            {"output": "", "exit_code": -15, "error": "Command exited with code -15"})
        env["state"]["gate"].set()
        assert job.done.wait(5)
        assert _wait(lambda: job.job_id not in tool_jobs._jobs.get(IID, {}))
        row = _rows(env)[job.job_id]
        assert row["status"] == "interrupted" and row["event_id"] is None
        payload = json.loads(row["payload_json"])
        assert payload["status_label"] == "被重启打断，没有结果" and payload["result"] == ""
        assert "-15" not in row["payload_json"]            # 不把「被掐」包装成工具失败
        assert env["emitted"] == []                        # 不在快退的进程里发事件
        assert tool_jobs.background_count(IID) == 0

    def test_interrupted_by_shutdown_is_delivered_at_next_wake(self, env):
        job, _ = _start_blocked(env)
        tool_jobs.note_instance_stopping(IID)
        env["result_text"]["text"] = json.dumps({"error": "killed"})
        env["state"]["gate"].set()
        assert job.done.wait(5)
        assert _wait(lambda: _rows(env)[job.job_id]["status"] == "interrupted")
        tool_jobs._jobs.clear()                            # 新进程里没有活任务
        tool_jobs._stopping.clear()
        delivered: list[str] = []
        assert tool_jobs.reconcile_tool_jobs(env["db"], deliver=delivered.append) == 1
        assert delivered[0].endswith("返回：\n（引擎在它跑完前重启，没有结果）")
        # 停机前落账的是入参原文；对账补送时简化成「键: 开头」给模型看
        assert _rows(env)[job.job_id]["arguments_json"] == '{"cmd": "x"}'
        assert "\n调用入参：\ncmd: x\n" in delivered[0]
        assert _rows(env)[job.job_id]["event_id"] == -1

    def test_success_while_stopping_still_closes_normally(self, env):
        """停机前刚好跑完的是真结果：照常收口、照常发事件。"""
        job, _ = _start_blocked(env)
        tool_jobs.note_instance_stopping(IID)
        env["result_text"]["text"] = json.dumps({"output": "done", "exit_code": 0})
        env["state"]["gate"].set()
        assert job.done.wait(5)
        assert _wait(lambda: _closed(env, job.job_id))
        assert _rows(env)[job.job_id]["status"] == "ok"
        assert env["emitted"] and env["emitted"][0][0] == "tool_result"

    def test_failure_without_stopping_is_still_a_tool_failure(self, env):
        job, _ = _start_blocked(env)
        env["result_text"]["text"] = json.dumps({"error": "boom"})
        env["state"]["gate"].set()
        assert job.done.wait(5)
        assert _wait(lambda: _closed(env, job.job_id))
        assert _rows(env)[job.job_id]["status"] == "error"
        assert json.loads(env["emitted"][0][1]["result"]) == {"error": "boom"}

    def test_stopping_is_per_instance_and_ignores_empty_ids(self):
        tool_jobs.note_instance_stopping("t-other-instance")
        assert tool_jobs.is_instance_stopping(IID) is False
        tool_jobs.note_instance_stopping("")
        assert tool_jobs.is_instance_stopping("") is False


# ── 文案 ──────────────────────────────────────────────────────────────


class TestRender:
    def test_render_uses_yaml_template(self):
        payload = tool_jobs.build_payload(
            job_id="tj_x", tool="terminal", tool_call_id="call_x", session_id="s",
            started_at=time.time() - 3, status="ok", result="out",
            arguments=tool_jobs.arguments_text({"command": "sleep 5"}),
        )
        text = tool_jobs.render_result_text(payload)
        assert text.split("\n") == [
            "后台工具调用结果返回了",
            f"调用时间：{payload['started_at']}",
            "调用入参：",
            "command: sleep 5",
            "返回：",
            "out",
        ]

    def test_render_fallback_when_template_unavailable(self, monkeypatch):
        def _boom(*a, **k):
            raise RuntimeError("registry not loaded")

        monkeypatch.setattr("domain.lifecycle.heartbeat.render_event_facts", _boom)
        payload = tool_jobs.build_payload(
            job_id="tj_x", tool="terminal", tool_call_id="c", session_id="s",
            started_at=time.time(), status="interrupted", result=None,
        )
        lines = tool_jobs.render_result_text(payload).split("\n")
        assert lines[0] == "后台工具调用结果返回了" and lines[2] == "调用入参："
        assert lines[-1] == "（引擎在它跑完前重启，没有结果）"

    def test_arguments_keep_the_head_of_each_value_on_one_line(self):
        """入参是模型认出「哪次调用」的依据（调用编号它读不到，2026-12-18 实测）：
        每个参数「键: 开头」、压成一行；全文在它自己那条调用记录里，不重复贴。"""
        assert tool_jobs.arguments_text({"command": "sleep 5"}) == "command: sleep 5"
        assert tool_jobs.arguments_text({"to": "小王", "text": "下午三点开会"}) == (
            "to: 小王；text: 下午三点开会"
        )
        assert tool_jobs.arguments_text({"code": "import os\nimport sys\n\n\nprint(1)"}) == (
            "code: import os import sys print(1)"
        )
        assert tool_jobs.arguments_text({"count": 3, "flag": True}) == "count: 3；flag: true"
        assert tool_jobs.arguments_text(None) == "（无）"
        assert tool_jobs.arguments_text({}) == "（无）"

    def test_arguments_are_capped_and_say_so(self):
        long = tool_jobs.arguments_text({"content": "x" * (tool_jobs.ARGS_VALUE_HEAD + 500)})
        assert long.startswith("content: " + "x" * tool_jobs.ARGS_VALUE_HEAD)
        assert long.endswith("…（后面的内容已省略）")
        assert "\n" not in long
        # 没省略就不注明
        exact = tool_jobs.arguments_text({"content": "y" * tool_jobs.ARGS_VALUE_HEAD})
        assert exact == "content: " + "y" * tool_jobs.ARGS_VALUE_HEAD
        assert "已省略" not in exact
        # 每个参数都没到自己的上限、合起来超了整条的上限：也注明
        three = tool_jobs.arguments_text({"a": "x" * 300, "b": "y" * 300, "c": "z" * 300})
        assert three.startswith("a: xxx") and "；b: yyy" in three and "c:" not in three
        assert three.endswith("…（后面的内容已省略）")
        assert len(three) <= tool_jobs.ARGS_INLINE_MAX + 20 and "\n" not in three

    def test_stored_arguments_are_raw_json_and_simplified_only_when_rendered(self):
        """库里存原文，给模型看的那一刻才简化——以后要让入参写详细些，只改展示、不动数据。"""
        raw = tool_jobs.dump_arguments({"command": "sleep 5", "code": "a\nb"})
        assert raw == '{"command": "sleep 5", "code": "a\\nb"}'
        assert tool_jobs.load_arguments(raw) == {"command": "sleep 5", "code": "a\nb"}
        assert tool_jobs.arguments_text(tool_jobs.load_arguments(raw)) == "command: sleep 5；code: a b"
        assert tool_jobs.load_arguments("坏数据") is None and tool_jobs.load_arguments(None) is None
        assert tool_jobs.load_arguments("[1, 2]") is None
        assert tool_jobs.dump_arguments(None) == "{}"


# ── 会话库 ────────────────────────────────────────────────────────────


class TestSessionDB:
    def test_table_exists_on_fresh_database(self, tmp_path):
        db = SessionDB(tmp_path / "new.db")
        cols = {r[1] for r in db._conn.execute("PRAGMA table_info(tool_jobs)")}
        assert {"job_id", "instance_id", "session_id", "tool_name", "tool_call_id",
                "started_at", "deadline_at", "status", "payload_json", "arguments_json",
                "event_id"} <= cols

    def test_arguments_column_is_added_to_a_table_predating_it(self, tmp_path):
        """入参列是后加的（2026-12-18）：真机的表早于它，打开时补列，旧行的入参读出来是空。"""
        import sqlite3

        path = tmp_path / "state.db"
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE tool_jobs (job_id TEXT PRIMARY KEY, instance_id TEXT NOT NULL,"
            " session_id TEXT NOT NULL, tool_name TEXT NOT NULL, tool_call_id TEXT,"
            " started_at REAL NOT NULL, deadline_at REAL NOT NULL, status TEXT NOT NULL,"
            " payload_json TEXT, event_id INTEGER)"
        )
        conn.execute(
            "INSERT INTO tool_jobs VALUES"
            " ('tj_old','i','s','terminal','c1',1.0,2.0,'running',NULL,NULL)"
        )
        conn.commit()
        conn.close()
        db = SessionDB(path)
        cols = {r[1] for r in db._conn.execute("PRAGMA table_info(tool_jobs)").fetchall()}
        assert "arguments_json" in cols
        assert db.list_open_tool_jobs()[0]["arguments_json"] is None

    def test_table_appears_when_a_database_predating_it_opens(self, tmp_path):
        """真机上小满的 state.db 早于这张表：升级后第一次打开就得把表补出来。"""
        path = tmp_path / "state.db"
        db = SessionDB(path)
        db._conn.execute("DROP TABLE tool_jobs")
        db._conn.commit()
        db._conn.close()
        reopened = SessionDB(path)
        assert reopened.list_open_tool_jobs() == []       # 能查 = 表已补出来

    def test_crud_roundtrip(self, tmp_path):
        db = SessionDB(tmp_path / "state.db")
        assert db.list_open_tool_jobs() == []
        db.insert_tool_job(
            job_id="tj_1", instance_id="i", session_id="s", tool_name="terminal",
            tool_call_id="c1", started_at=100.0, deadline_at=1900.0,
            arguments_json='{"cmd": "x"}',
        )
        db.insert_tool_job(
            job_id="tj_2", instance_id="i", session_id="s", tool_name="execute_code",
            tool_call_id=None, started_at=50.0, deadline_at=1850.0,
        )
        rows = db.list_open_tool_jobs()
        assert [r["job_id"] for r in rows] == ["tj_2", "tj_1"]       # 按 started_at 升序
        assert rows[0]["status"] == "running" and rows[0]["event_id"] is None
        assert rows[0]["tool_call_id"] is None and rows[0]["arguments_json"] is None
        assert rows[1]["arguments_json"] == '{"cmd": "x"}'

        db.finish_tool_job("tj_1", status="ok", payload_json='{"a": 1}')
        db.set_tool_job_event("tj_1", 77)
        assert [r["job_id"] for r in db.list_open_tool_jobs()] == ["tj_2"]

        db.finish_tool_job("tj_2", status="interrupted", payload_json=None)
        assert [r["job_id"] for r in db.list_open_tool_jobs()] == ["tj_2"]   # 结局未送达仍算未了结
        db.set_tool_job_event("tj_2", -1)
        assert db.list_open_tool_jobs() == []

    def test_duplicate_job_id_is_rejected(self, tmp_path):
        import sqlite3

        db = SessionDB(tmp_path / "state.db")
        row = {"job_id": "tj_dup", "instance_id": "i", "session_id": "s", "tool_name": "t",
               "tool_call_id": None, "started_at": 1.0, "deadline_at": 2.0}
        db.insert_tool_job(**row)
        with pytest.raises(sqlite3.IntegrityError):
            db.insert_tool_job(**row)

    def test_finish_unknown_job_is_silent(self, tmp_path):
        db = SessionDB(tmp_path / "state.db")
        db.finish_tool_job("nope", status="ok", payload_json=None)
        db.set_tool_job_event("nope", 1)
        assert db.list_open_tool_jobs() == []


# ── 给界面的事件（spec 008 第二步：界面按任务号认步）────────────────────


def _of(env, typ) -> list[dict]:
    return [e for e in env["page_events"] if e["type"] == typ]


class TestPageEvents:
    """工具步骤事件从任务线程发出、带任务号；让路和收口各发一条 tool_job。"""

    def test_tool_steps_carry_the_job_id_in_order(self, env):
        """没让路的调用：起跑、结束两条步骤事件，都带任务号；没有任务事件。"""
        job = _start(env)
        assert job.done.wait(5)
        assert _wait(lambda: [s["phase"] for s in _of(env, "agent_step")] == ["start", "end"])
        start, end = _of(env, "agent_step")
        assert start["instance"] == IID and end["instance"] == IID
        assert start["job_id"] == end["job_id"] == job.job_id
        assert start["name"] == end["name"] == "terminal"
        assert start["args"] == '{"cmd": "x"}' and start["result"] == ""
        assert end["args"] == "" and end["result"] == '{"ok": true, "tool": "terminal"}'
        assert start["ts"] > 0 and end["ts"] >= start["ts"]
        assert _of(env, "tool_job") == []

    def test_yield_is_announced_and_the_end_says_how_it_went(self, env):
        job, _ = _start_blocked(env)
        assert _wait(lambda: _of(env, "tool_job"))             # 让路通知在守护线程里发
        note = _of(env, "tool_job")[0]
        assert note["phase"] == "yield" and note["job_id"] == job.job_id
        assert note["tool"] == "terminal" and note["args"] == '{"cmd": "x"}'
        assert note["queued"] is False and note["instance"] == IID
        assert note["started_at"] == job.started_at

        env["state"]["gate"].set()
        assert _wait(lambda: _closed(env, job.job_id))
        end = _of(env, "tool_job")[-1]
        assert end["phase"] == "end" and end["status"] == "ok" and end["label"] == "成功"
        assert end["job_id"] == job.job_id and end["tool"] == "terminal"
        assert end["summary"] == '{"ok": true, "tool": "terminal"}'
        # 用时取整秒：不断言「0 秒」（机器忙时可能过一秒），只断言和任务账里记的是同一个数
        assert end["duration_s"] == json.loads(_rows(env)[job.job_id]["payload_json"])["duration_s"]
        steps = _of(env, "agent_step")
        assert [(s["phase"], s["job_id"]) for s in steps] == [
            ("start", job.job_id), ("end", job.job_id)]

    def test_a_failed_job_is_announced_as_failed(self, env):
        env["result_text"]["text"] = json.dumps({"error": "boom"}, ensure_ascii=False)
        job, _ = _start_blocked(env)
        env["state"]["gate"].set()
        assert _wait(lambda: _closed(env, job.job_id))
        end = _of(env, "tool_job")[-1]
        assert end["status"] == "error" and end["label"] == "失败" and "boom" in end["summary"]

    def test_a_timed_out_job_is_announced_and_the_late_result_stays_quiet(self, env):
        job, _ = _start_blocked(env, max_runtime_s=1.0)
        assert _wait(lambda: _closed(env, job.job_id), timeout=6)
        end = _of(env, "tool_job")[-1]
        assert end["status"] == "timeout" and end["label"] == "超时未结束"
        assert end["summary"] == "（超过最长运行时间 1 秒仍未结束，没有结果）"   # 没有结果：摘要是一句原因
        assert end["duration_s"] == 1
        env["state"]["gate"].set()                            # 迟到结果到达
        assert job.done.wait(5)
        time.sleep(0.2)
        assert [s["phase"] for s in _of(env, "agent_step")] == ["start"]   # 不再报「结束」

    def test_a_queued_yield_says_it_is_waiting_in_line(self, env, monkeypatch):
        monkeypatch.setattr(tool_jobs, "SLOT_POLL_S", 0.02)
        env["state"]["gate"].clear()
        policy = _policy(max_background=1)
        n0 = len(env["state"]["thread_ids"])
        holder = _start(env, policy=policy, tool_call_id="c0")
        assert tool_jobs.claim_yield(holder, policy=policy) is True
        _wait_dispatched(env, n0)   # 等占位的真开跑，再来那条才是「排队」
        waiter = _start(env, policy=policy, tool_call_id="c1")
        assert _wait(lambda: tool_jobs.is_waiting(waiter))
        assert tool_jobs.claim_yield(waiter, policy=policy) is True
        assert _wait(lambda: len(_of(env, "tool_job")) == 2)
        notes = {n["job_id"]: n for n in _of(env, "tool_job")}
        assert notes[holder.job_id]["queued"] is False
        assert notes[waiter.job_id]["queued"] is True
        assert [s["job_id"] for s in _of(env, "agent_step")] == [holder.job_id]   # 排队的还没起跑
        env["state"]["gate"].set()

    def test_shutdown_close_is_not_announced(self, env):
        """实例停机时按「被重启打断」收口、不发结局通知（进程马上要退）。"""
        env["result_text"]["text"] = json.dumps({"error": "exit -15"}, ensure_ascii=False)
        job, _ = _start_blocked(env)
        tool_jobs.note_instance_stopping(IID)
        try:
            env["state"]["gate"].set()
            assert _wait(lambda: _rows(env)[job.job_id]["status"] == "interrupted")
            assert [n for n in _of(env, "tool_job") if n["phase"] == "end"] == []
        finally:
            tool_jobs._stopping.discard(IID)

    def test_step_brief_keeps_the_head_and_marks_the_cut(self):
        assert tool_jobs._page_brief("abc") == "abc"
        assert tool_jobs._page_brief("x" * 200) == "x" * 140 + "…"
        assert tool_jobs._page_brief({"a": 1}, 10) == '{"a": 1}'

    def test_job_thread_announces_its_job_id_in_its_own_context(self, env, monkeypatch):
        """任务线程里「当前任务号」是它自己（派发自己的步骤观测据此让位）；别的线程不受影响。"""
        seen: list[str] = []

        def _dispatch(name, arguments, session_id=""):
            seen.append(get_current_tool_job_id())
            return "{}"

        monkeypatch.setattr(tool_registry, "dispatch", _dispatch)
        job = _start(env)
        assert job.done.wait(5)
        assert seen == [job.job_id]
        assert get_current_tool_job_id() == ""               # 主线程看不到任务线程的标记
