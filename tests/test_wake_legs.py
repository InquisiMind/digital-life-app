"""毫秒账行为锁（2026-12-23 zhp「毫秒级的账，没有日志没法去优化」）。

这条账量的是「事件到 → 请求发出」：全毫秒、只出数字、不记正文。
锁三件事：
  1. 打点折段对（相邻两点之差就是那一段），包段读数覆盖同名打点；
  2. 总时长以**最后一个点**为终点（唤醒后面的工具轮不算进这条账）；
  3. 没有账的时候所有入口都空转，绝不把唤醒搞挂。
"""
import time

import pytest

from domain.lifecycle import wake_legs as wl


@pytest.fixture(autouse=True)
def _clean_ledger():
    wl.clear()
    yield
    wl.clear()


def test_marks_fold_into_spans():
    """每个点是它前面那段工作的终点：点名的时长 = 从上一个点（或开账）到它。"""
    lg = wl.start("iid")
    time.sleep(0.02)
    lg.mark("begin")          # 开账→begin ≈ 20ms
    time.sleep(0.01)
    lg.mark("session")        # begin→session ≈ 10ms
    out = lg.finish()
    assert 15 <= out["spans"]["begin"] <= 200
    assert 5 <= out["spans"]["session"] <= 150
    assert out["blocks"] == {}


def test_first_mark_counts_from_wake_begin():
    """第一个点的时长从开账（WAKE_BEGIN）算起，不能从 0 算。"""
    lg = wl.start("iid")
    time.sleep(0.03)
    lg.mark("ctx")
    out = lg.finish()
    assert out["spans"]["ctx"] >= 20


def test_mark_is_first_wins_and_repeat_finish_is_noop():
    lg = wl.start("iid")
    lg.mark("chat")
    time.sleep(0.02)
    lg.mark("chat")          # 工具轮再进来：同一 wake 只认第一次（不重复记）
    lg.mark("payload")
    first = lg.finish()
    assert first["spans"]["chat"] < 15       # 第二次打点没被当真（chat 早早就结束了）
    assert lg.finish() is None               # 只落一次


def test_total_ends_at_last_mark_not_at_finish_call():
    """total 的是「事件到 → 请求发出」，唤醒后面的活儿不往里算。"""
    lg = wl.start("iid")
    lg.mark("begin")
    lg.mark("post")
    time.sleep(0.05)                         # finish 之前的等待（=后面的工具轮）
    out = lg.finish()
    assert out["total"] < 40


def test_leg_covers_same_named_mark_and_blocks_are_kept():
    lg = wl.start("iid")
    lg.mark("session")
    with lg.leg("assemble"):
        time.sleep(0.03)
    lg.block("skill_index", 12.0)
    lg.block("skill_index", 5.0)             # 同名累加
    out = lg.finish()
    assert out["spans"]["assemble"] >= 20     # 包段比打点准，覆盖之
    assert out["blocks"]["skill_index"] == pytest.approx(17.0)


def test_queue_line_uses_event_created_at():
    now = time.time()
    lg = wl.start("iid", event_ids=[7], event_ts=now - 0.4)
    lg.mark("post")
    out = lg.finish()
    assert out["total"] >= 0
    # created_at 解析：多事件取最早一条；坏行跳过
    ts = wl.earliest_event_ts([
        {"created_at": "2026-12-23T10:00:05+08:00"},
        {"created_at": "2026-12-23T10:00:00+08:00"},
        {"created_at": "not-a-time"},
        {},
    ])
    assert int(ts) == int(wl.earliest_event_ts([{"created_at": "2026-12-23T10:00:00+08:00"}]))
    assert wl.earliest_event_ts([]) == 0
    assert wl.earliest_event_ts(None) == 0


def test_null_safe_without_ledger():
    """非唤醒路径（没有账）：mark/leg/block 全部空转，不抛。"""
    assert wl.for_current() is None
    wl.mark("chat")
    with wl.leg("assemble"):
        pass
    wl.block("x", 1.0)
    assert wl.for_current() is None


def test_ledger_is_visible_through_copy_context():
    """agent 跑在 copy_context() 里——账要跟得过去（用 contextvar 不用线程局部）。"""
    import contextvars

    lg = wl.start("iid")
    seen = {}

    def _in_copy():
        seen["ledger"] = wl.for_current()

    contextvars.copy_context().run(_in_copy)
    assert seen["ledger"] is lg
