"""slow_ctx 审计双写后台化行为锁（2026-12-23 zhp「0.5 秒以内都不可接受」）。

唤醒装历史时每个 sys 块要往审计库写一行 slow_ctx（injection 表，真机 4.4 万行，
每行一次 DELETE+INSERT+commit，最新一页不在页缓存时实测冷 420ms）。审计是
旁路账本——模型读不到、唤醒不等它。锁三件事：
  1. `audit_async=True` 立刻返回（不在调用线程里写库）；
  2. 后台真的写进去了：每个 sys 块一行、`injected_before_call` = 提交时刻的调用序号
     （后台线程晚跑、llm_call_seq 已推进也不许写错）；
  3. 默认（其它调用点）仍是同步语义。
"""
from __future__ import annotations

import time

from infrastructure.ai import agent as agent_mod
from infrastructure.ai.agent import AIAgent
from infrastructure.persistence.instance.runtime_log import RuntimeLogDB


def _drain(timeout=5.0):
    deadline = time.time() + timeout
    while not agent_mod._AUDIT_Q.empty() and time.time() < deadline:
        time.sleep(0.01)


class _Audit:
    """最小审计替身：记录每次 inject 的参数（真实 RuntimeLogDB 由 test_inject_row 覆盖）。"""

    def __init__(self):
        self.wake_id = 1
        self.wake_seq = 1
        self.session_id = "s"
        self.llm_call_seq = 0
        self.rows = []

        class _Db:
            def __init__(self, outer):
                self._outer = outer

            def inject(self, **kw):
                self._outer.rows.append(kw)
                return len(self._outer.rows)

        self.audit = _Db(self)

    def slow_ctx(self, sys_tool, content, **kw):
        return self.audit.inject(wake_id=self.wake_id, wake_seq=self.wake_seq,
                                 sys_tool=sys_tool, content=content,
                                 scope_id="*", injected_before_call=self.llm_call_seq,
                                 session_id=self.session_id)


def _agent(audit):
    ag = object.__new__(AIAgent)
    ag.audit_ctx = audit
    ag._sys_tool_counter = 0
    return ag


_HIST = [
    {"role": "user", "content": "块一", "_sys_tool": "experience_stream"},
    {"role": "user", "content": "事件"},
    {"role": "user", "content": "块二", "_sys_tool": "schedule"},
]


def test_async_returns_immediately_and_writes_in_background():
    audit = _Audit()
    ag = _agent(audit)
    t0 = time.perf_counter()
    out = ag._convert_user_to_tool(_HIST, audit_async=True)
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.05
    assert audit.rows == []            # 还没写
    assert len(out) == 5               # 两个 sys 块 → 各一对；事件行原样未动
    _drain()
    assert [r["sys_tool"] for r in audit.rows] == ["experience_stream", "schedule"]


def test_before_call_is_snapshot_not_late_read():
    """后台写晚于 next_call()：injected_before_call 仍是提交时刻的值。"""
    audit = _Audit()
    ag = _agent(audit)
    ag._convert_user_to_tool(_HIST, audit_async=True)
    audit.llm_call_seq = 7             # 模拟后台线程还没跑，主线程已推进调用序号
    _drain()
    assert {r["injected_before_call"] for r in audit.rows} == {0}


def test_default_still_synchronous():
    audit = _Audit()
    ag = _agent(audit)
    ag._convert_user_to_tool(_HIST)
    assert [r["sys_tool"] for r in audit.rows] == ["experience_stream", "schedule"]


def test_real_audit_row_lands(tmp_path):
    """真实 RuntimeLogDB：后台写完后 in这行真的在库里，content 完整。"""
    db = RuntimeLogDB(db_path=tmp_path / "runtime_log.db", instance_id="probe")
    w = type("W", (), {})()
    w.audit = db
    w.wake_id = db.create_wake(meta={"t": 1}, session_id="s")
    w.wake_seq = db.get_wake(w.wake_id)["wake_seq"]
    w.session_id = "s"
    w.llm_call_seq = 0
    w.slow_ctx = lambda sys_tool, content, **kw: db.inject(
        wake_id=w.wake_id, wake_seq=w.wake_seq, sys_tool=sys_tool, content=content,
        scope_id="*", injected_before_call=w.llm_call_seq, session_id=w.session_id)
    ag = _agent(w)
    ag._convert_user_to_tool(_HIST, audit_async=True)
    _drain()
    rows = db.list_injections(w.wake_id, before_call=0)
    assert [r["sys_tool"] for r in rows] == ["experience_stream", "schedule"]
    assert rows[0]["content"] == "块一"
    db.close()
