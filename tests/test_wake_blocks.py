"""并行取料器行为锁（2026-12-23 zhp「很多查询可以并行去查，查完一起组装」）。

老写法是「登记一块算一块」，总耗时=各块相加。这里锁四件事：
  1. 真并行：两块各 150ms，总耗时≈150ms 而不是 300ms；
  2. 顺序稳定：结果按声明顺序返回（=注入顺序=前缀缓存稳定性），
     跟哪块先跑完无关；
  3. 一块炸只丢自己，其余照常，且注记 ok=False；
  4. 线程里实例身份跟得过去（copy_context），否则会去查别人家的库。
"""
import os
import time

from domain.lifecycle import wake_blocks as wb


def _ctx(**kw):
    return wb.BlockContext(**kw)


def test_blocks_run_in_parallel_not_serially():
    def _slow(_c):
        time.sleep(0.15)
        return "slow"

    def _also_slow(_c):
        time.sleep(0.15)
        return "also"

    t0 = time.perf_counter()
    out = wb.run_blocks([wb.Block(tag="a", render=_slow),
                         wb.Block(tag="b", render=_also_slow)], _ctx())
    elapsed = time.perf_counter() - t0
    assert [r.body for r in out] == ["slow", "also"]
    assert elapsed < 0.26, f"看起来还是串行：{elapsed:.3f}s"


def test_results_keep_declaration_order_even_when_finish_order_differs():
    def _fast(_c):
        return "fast"

    def _slow(_c):
        time.sleep(0.08)
        return "slow"

    # 声明顺序 slow 在前、fast 在后——fast 先跑完也不能顶位
    out = wb.run_blocks([wb.Block(tag="s", render=_slow),
                         wb.Block(tag="f", render=_fast)], _ctx())
    assert [r.tag for r in out] == ["s", "f"]
    assert [r.body for r in out] == ["slow", "fast"]


def test_one_block_blowing_up_only_loses_itself():
    def _boom(_c):
        raise RuntimeError("坏了一块")

    out = wb.run_blocks([wb.Block(tag="ok1", render=lambda _c: "a"),
                         wb.Block(tag="boom", render=_boom),
                         wb.Block(tag="ok2", render=lambda _c: "b")], _ctx())
    by_tag = {r.tag: r for r in out}
    assert by_tag["ok1"].body == "a" and by_tag["ok1"].ok
    assert by_tag["ok2"].body == "b" and by_tag["ok2"].ok
    assert by_tag["boom"].ok is False and by_tag["boom"].body == ""


def test_untagged_blocks_keyed_by_note():
    """经历流这类「只取料不注入」的块没有 tag，用 note 认。"""
    out = wb.run_blocks([wb.Block(note="experience_stream",
                                 render=lambda _c: {"raw_messages": [1]})], _ctx())
    assert out[0].note == "experience_stream"
    assert out[0].body == {"raw_messages": [1]}


def test_block_context_identity_survives_into_worker_threads():
    """线程里必须看到派发时的实例身份（copy_context），否则查错库。"""
    import contextvars

    iid = contextvars.ContextVar("test_iid", default="")
    iid.set("inst-under-test")

    def _render(_c):
        return iid.get()

    out = wb.run_blocks([wb.Block(tag="x", render=_render),
                         wb.Block(tag="y", render=lambda _c: iid.get())], _ctx())
    assert [r.body for r in out] == ["inst-under-test"] * 2


def test_slow_block_times_out_without_holding_the_wake():
    def _stuck(_c):
        time.sleep(0.6)
        return "too late"

    t0 = time.perf_counter()
    out = wb.run_blocks([wb.Block(tag="stuck", render=_stuck),
                         wb.Block(tag="fast", render=lambda _c: "ok")],
                        _ctx(), wait_s=0.2)
    elapsed = time.perf_counter() - t0
    by_tag = {r.tag: r for r in out}
    assert by_tag["fast"].body == "ok"
    assert by_tag["stuck"].ok is False and by_tag["stuck"].body == ""
    assert elapsed < 0.45, f"没按 wait_s 放手：{elapsed:.3f}s"


def test_ledger_records_each_block_ms():
    from domain.lifecycle import wake_legs as wl

    lg = wl.start("iid")
    try:
        wb.run_blocks([wb.Block(tag="a", render=lambda _c: "x"),
                       wb.Block(tag="b", render=lambda _c: "y")],
                      _ctx(), ledger=lg)
        snap = lg.snapshot()
        assert set(snap["blocks"]) == {"a", "b"}
        assert all(v >= 0 for v in snap["blocks"].values())
    finally:
        wl.clear()


def test_blocks_from_specs_keeps_order_and_ignores_ctx():
    out = wb.run_blocks(wb.blocks_from_specs([("one", lambda: "1"),
                                              ("two", lambda: "2")]), _ctx())
    assert [(r.tag, r.body) for r in out] == [("one", "1"), ("two", "2")]
