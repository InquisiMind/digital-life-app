"""记忆巩固内部串行（2026-12-11 zhp：巩固内部串行，但不与对话串行）。

背景：编码套餐的 429/1302 限的是「同一时刻在处理的请求数」（账号+模型）。
巩固的分块小结曾 3 路并行，叠加对话主调用后一个实例峰值 4~5 路——当天下午
19 次被拒里 15 次出自巩固。zhp 的标准：对话 1 路 + 巩固 1 路可以接受。

这里锁四件事：巩固拿到的模型调用出口同一时刻只放一个请求（多线程并发调、
分块小结整条管线）；底层调用抛异常不卡闸；拿不到底层调用时照旧返回 None；
闸只属于巩固，公共通道（对话侧的辅助调用也走它）不带闸。
"""
from __future__ import annotations

import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from domain.memory.memory.summaries import consolidation_runtime as cons


class _Tracker:
    """假的底层模型调用：记「同一时刻在飞几个」的峰值、每次的入参。"""

    def __init__(self, *, hold_s: float = 0.03, fail_on: str | None = None) -> None:
        self._lock = threading.Lock()
        self.inflight = 0
        self.peak = 0
        self.calls: list[tuple[str, dict]] = []
        self.hold_s = hold_s
        self.fail_on = fail_on

    def __call__(self, prompt: str, **kwargs):
        with self._lock:
            self.inflight += 1
            self.peak = max(self.peak, self.inflight)
            self.calls.append((prompt, kwargs))
        try:
            time.sleep(self.hold_s)
            if self.fail_on is not None and self.fail_on in prompt:
                raise RuntimeError("boom")
            return f"小结:{prompt[:6]}"
        finally:
            with self._lock:
                self.inflight -= 1


def test_consolidation_calls_are_serial(monkeypatch):
    """8 个线程同时经巩固入口发 12 个请求：同一时刻在飞的最多 1 个。"""
    tracker = _Tracker(hold_s=0.03)
    monkeypatch.setattr(cons, "_llm_call_hook", tracker)
    llm_call = cons._resolve_llm_call()
    with ThreadPoolExecutor(max_workers=8) as pool:
        outs = list(pool.map(lambda i: llm_call(f"提示{i}", timeout=5), range(12)))
    assert tracker.peak == 1
    assert len(tracker.calls) == 12 and len(outs) == 12
    assert outs[0] == "小结:提示0"                     # 返回值原样透传
    assert all(kwargs == {"timeout": 5} for _p, kwargs in tracker.calls)   # 入参原样透传


def test_full_conversation_summary_runs_serially(monkeypatch):
    """多块素材走分块小结 → 归并：每块都小结到、归并在全部小结之后、全程 1 路。"""
    tracker = _Tracker(hold_s=0.01)
    monkeypatch.setattr(cons, "_llm_call_hook", tracker)
    markers = [f"块{i}号" for i in range(6)]
    conversation = "\n".join(m + "甲" * 9000 for m in markers)   # 每行自成一块
    assert len(cons._split_conversation_chunks(conversation)) == len(markers)

    out = cons._summarize_full_conversation(
        conversation, cons._resolve_llm_call(),
        single_prompt_builder=lambda chunk: f"单趟:{chunk[:6]}",
        reduce_prompt_builder=lambda merged: f"归并:{merged[:30]}",
        timeout=5,
    )

    assert tracker.peak == 1
    kinds = ["归并" if prompt.startswith("归并") else "小结" for prompt, _kw in tracker.calls]
    assert kinds == ["小结"] * len(markers) + ["归并"]
    for m in markers:                                   # 每块恰好被小结一次
        assert sum(m in prompt for prompt, _kw in tracker.calls) == 1
    assert tracker.calls[-1][0].startswith("归并:")
    assert out == "小结:" + tracker.calls[-1][0][:6]    # 最终摘要=归并结果（未掉到拼接兜底）


def test_single_chunk_summary_is_one_call(monkeypatch):
    """素材不超一块：单趟直出，1 次调用，不多打。"""
    tracker = _Tracker(hold_s=0.0)
    monkeypatch.setattr(cons, "_llm_call_hook", tracker)
    out = cons._summarize_full_conversation(
        "短对话", cons._resolve_llm_call(),
        single_prompt_builder=lambda chunk: f"单趟:{chunk}",
        reduce_prompt_builder=lambda merged: f"归并:{merged}",
        timeout=5,
    )
    assert [prompt for prompt, _kw in tracker.calls] == ["单趟:短对话"]
    assert out == "小结:单趟:短对话"


def test_gate_released_after_failure(monkeypatch):
    """底层调用抛异常：闸照常释放，后面的调用（含别的线程）不被卡死。"""
    tracker = _Tracker(hold_s=0.0, fail_on="坏")
    monkeypatch.setattr(cons, "_llm_call_hook", tracker)
    llm_call = cons._resolve_llm_call()
    with pytest.raises(RuntimeError):
        llm_call("坏请求")
    assert llm_call("好请求") == "小结:好请求"
    with ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(llm_call, "另一线程").result(timeout=5) == "小结:另一线程"


def test_returns_none_when_underlying_call_unavailable(monkeypatch):
    """底层调用拿不到：照旧返回 None（调用方各自走兜底），不抛。"""
    monkeypatch.setattr(cons, "_llm_call_hook", None)
    monkeypatch.setitem(sys.modules, "infrastructure.ai.llm", None)   # import 直接失败
    assert cons._resolve_llm_call() is None


def test_gate_belongs_to_consolidation_only():
    """闸只属于巩固：公共通道 infrastructure.ai.llm 不持有同一把闸——
    巩固内部串行，不与对话串行（对话侧的辅助调用也走公共通道，不能被巩固堵住）。"""
    from infrastructure.ai import llm as ai_llm

    assert not any(value is cons._LLM_CALL_GATE for value in vars(ai_llm).values())
    assert not cons._LLM_CALL_GATE.locked()
