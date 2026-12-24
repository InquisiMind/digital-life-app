"""转写队列的只读预演（2026-12-11 zhp「以落到实处的队列为唯一事实源」）。

打断/插话只认队列收下的内容：判定门在入口先问「这条写进来，队列的未投内容
变不变」。预演在副本上用同一个写入函数真写一遍——这里钉的是：
  1. 不算新话的（重发、迟到、已投区间的重识别、已投前缀被改写）→ 不收；
  2. 真新话（新句、同起点变长的尾差、草稿续写）→ 收；
  3. 预演不留 [buf-trace] 痕、不动真队列；
  4. 复制失败（撞上投递线程 / 队列里有复制不了的东西）→ 按「收下」处理
     （退回不预演的旧行为，不漏判真话）。预演是旁观者，不许它炸成句链路。
"""
from __future__ import annotations

import logging

import pytest

from infrastructure.perception.voice import transcript as tx
from infrastructure.perception.voice.transcript import UtteranceBuffer

B0, E0 = 0, 3000 * 32          # 第一句的区间（环绝对字节）
B1, E1 = 90000 * 32, 96000 * 32   # 第二句的区间


def _delivered(buf: UtteranceBuffer, text: str, bg: int, ed: int) -> None:
    """一句话入队并投出。"""
    buf.feed_sentence(text, bg=bg, ed=ed)
    assert buf.consume(force=True) == text


# ── 1. 不算新话的 → 不收 ──────────────────────────────────────────────────


def test_resent_definite_on_delivered_interval_is_not_accepted():
    buf = UtteranceBuffer()
    _delivered(buf, "好的没问题", B0, E0)
    assert buf.accepts_sentence("好的没问题", B0, E0) is False        # 去标点重发
    assert buf.accepts_sentence("好的没有问题", B0, E0) is False       # 服务端改了字


def test_late_definite_after_fallback_delivery_is_not_accepted():
    """草稿被兜底投出后定稿才到（「说了没回应」那一案）。"""
    buf = UtteranceBuffer()
    buf.feed_partial("我想问一下今天天气", bg=1000)
    assert buf.consume(force=True) == "我想问一下今天天气"
    assert buf.accepts_sentence("我想问一下今天天气", 1000, 5000) is False


def test_definite_equal_to_undelivered_draft_is_not_a_second_take():
    """草稿已经在队列里、发言权已在对方：同文定稿没有添新话。"""
    buf = UtteranceBuffer()
    buf.feed_partial("我想问一下今天天气", bg=1000)
    assert buf.accepts_sentence("我想问一下今天天气", 1000, 5000) is False


@pytest.mark.parametrize(
    "text",
    ["已经投出去的那句话改了几个字", "已经投出去的那句话"],
)
def test_partial_on_delivered_interval_is_not_accepted(text):
    buf = UtteranceBuffer()
    _delivered(buf, "已经投出去的那句话", B0, E0)
    assert buf.accepts_partial(text, bg=B0) is False


def test_partial_rewriting_delivered_prefix_is_not_accepted():
    """草稿投过前缀后，服务端把已投部分改写：text 钉在已投文本上，不添新字。"""
    buf = UtteranceBuffer()
    buf.feed_partial("这句话是原始的草稿", bg=2000)
    assert buf.consume(force=True) == "这句话是原始的草稿"
    assert buf.accepts_partial("这句号是原始的草稿", bg=2000) is False


# ── 2. 真新话 → 收 ────────────────────────────────────────────────────────


def test_new_sentence_is_accepted():
    buf = UtteranceBuffer()
    _delivered(buf, "好的没问题", B0, E0)
    assert buf.accepts_sentence("明天几点出发", B1, E1) is True


def test_longer_definite_on_same_start_is_accepted_as_tail():
    buf = UtteranceBuffer()
    buf.feed_partial("我想问一下今天天气", bg=1000)
    assert buf.consume(force=True) == "我想问一下今天天气"
    assert buf.accepts_sentence("我想问一下今天天气怎么样", 1000, 6000) is True


def test_draft_growth_and_new_draft_are_accepted():
    buf = UtteranceBuffer()
    assert buf.accepts_partial("我想问一下", bg=1000) is True
    buf.feed_partial("我想问一下", bg=1000)
    assert buf.accepts_partial("我想问一下今天", bg=1000) is True        # 续写
    assert buf.accepts_partial("另一句话", bg=50000) is True              # 新句


def test_no_interval_path_follows_the_same_rule():
    """无区间（本地 ASR / 交棒）：同一活动句续写算收，全等不算。"""
    buf = UtteranceBuffer()
    assert buf.accepts_partial("只有半句") is True
    buf.feed_partial("只有半句")
    assert buf.accepts_partial("只有半句") is False
    assert buf.accepts_partial("只有半句话") is True


# ── 3. 预演不碰真队列、不留痕 ────────────────────────────────────────────


def test_probe_leaves_the_real_queue_untouched_and_logs_nothing(caplog):
    buf = UtteranceBuffer()
    buf.feed_partial("我想问一下今天天气", bg=1000)
    assert buf.consume(force=True) == "我想问一下今天天气"
    before = buf.stats()
    with caplog.at_level(logging.INFO, logger=tx.logger.name):
        buf.accepts_sentence("我想问一下今天天气", 1000, 5000)
        buf.accepts_sentence("帮我查一下明天天气", B1, E1)
        buf.accepts_partial("新的草稿", bg=70000)
    assert "[buf-trace]" not in caplog.text
    assert buf.stats() == before and buf.pending_preview() == ""
    # 真写入照常留痕（预演没把真队列的静音开关带回来）
    with caplog.at_level(logging.INFO, logger=tx.logger.name):
        buf.feed_sentence("帮我查一下明天天气", bg=B1, ed=E1)
    assert "[buf-trace] definite" in caplog.text


# ── 4. 撞上投递线程 → 退回旧行为（按收下处理） ───────────────────────────


@pytest.mark.parametrize("exc", [
    RuntimeError("deque mutated during iteration"),      # 复制时投递线程在改队列
    TypeError("cannot pickle '_thread.lock' object"),    # 队列日后添了复制不了的东西
])
def test_probe_copy_failure_falls_back_to_accepted(monkeypatch, exc):
    def _boom(_obj: object) -> object:
        raise exc

    monkeypatch.setattr(tx.copy, "deepcopy", _boom)
    buf = UtteranceBuffer()
    _delivered(buf, "好的没问题", B0, E0)
    assert buf.accepts_sentence("好的没问题", B0, E0) is True
    assert buf.accepts_partial("好的没问题", bg=B0) is True


def test_a_rewritten_sentence_is_still_dropped_after_delivery():
    """投出后服务端小改字重发（哎→买 这一案）仍是同一句 → 照旧整条丢，不二投。"""
    buf = UtteranceBuffer()
    _delivered(buf, "哎，小满，现在几点了？", B0, E0)
    assert buf.accepts_sentence("买小满，现在几点了？", B0, E0) is False
    buf.feed_sentence("买小满，现在几点了？", bg=B0, ed=E0)
    assert buf.consume() == ""


def test_another_sentence_on_a_reused_coordinate_is_delivered():
    """坐标撞了、但根本是另一段话（重连后云端坐标从 0 重算）→ 必须照常投，
    不许当成重复吞掉（2026-12-23 zhp「它重复个毛啊，一点都没重复」）。"""
    buf = UtteranceBuffer()
    _delivered(buf, "帮我看一下今天的行情怎么样", B0, E0)
    buf.feed_sentence("那个事儿你后来到底办没办成", bg=B0, ed=E0)
    assert "办没办成" in buf.consume()
