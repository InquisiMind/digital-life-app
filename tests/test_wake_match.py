"""唤醒同音网测试（2026-12-09 zhp 定调两层模型：热词表管转写偏置、
唤醒判定管转写后同音识别——「热词表里只需有小满，但唤醒词要包含它的
同音词」）。

容差设计：音节去调 + 容忍一次鼻音尾丢失（man→ma，即「小满」被 ASR
误写成「小马」的形态）；mang 不在容差内（「有点小忙」是真实常用语，
纳入会高频误醒）。含「小马声」的更长词（小蚂蚁）按宁误醒原则接受。
"""
from __future__ import annotations

from infrastructure.perception.voice_router import wake_hit_in_text


def test_exact_substring():
    assert wake_hit_in_text("小满帮我看看今天的日程", ["小满"]) == "小满"


def test_homophone_coda_loss():
    """小马/小妈/小码——mǎn 尾鼻音被 ASR 吃掉的高频误写，要认出来。"""
    assert wake_hit_in_text("小马帮我看看日程", ["小满"]) == "小满"
    assert wake_hit_in_text("喂，小妈，你在吗", ["小满"]) == "小满"
    assert wake_hit_in_text("那个方案挺好的，小码你觉得呢", ["小满"]) == "小满"


def test_toneless_match():
    """声调不同（小慢 màn）但音节相同——去调后字面即中。"""
    assert wake_hit_in_text("小慢一点，别急", ["小满"]) == "小满"


def test_no_false_positive_common_phrases():
    assert wake_hit_in_text("这台车的马力真不错", ["小满"]) is None
    assert wake_hit_in_text("今天有点小忙，晚点聊", ["小满"]) is None
    assert wake_hit_in_text("帮我订一个明早八点的闹钟", ["小满"]) is None
    assert wake_hit_in_text("今天天气真不错啊", ["小满"]) is None


def test_trap_longer_word_accepted_wake():
    """「小蚂蚁」含小马音——宁误醒不漏醒（12-03 定调），接受误触发。"""
    assert wake_hit_in_text("小蚂蚁搬家了，好可爱", ["小满"]) == "小满"


def test_single_char_keyword_literal_only():
    """单字关键词不走拼音网（伪触发面太大），只吃字面。"""
    assert wake_hit_in_text("喂，你好", ["喂"]) == "喂"
    assert wake_hit_in_text("为 everyone 干杯", ["喂"]) is None


def test_multi_keyword_first_hit_wins():
    assert wake_hit_in_text("小力，去看一下那个", ["小满", "小力"]) == "小力"
    assert wake_hit_in_text("小马你去休息吧", ["小满", "小力"]) == "小满"


def test_empty_inputs():
    assert wake_hit_in_text("", ["小满"]) is None
    assert wake_hit_in_text("小满", []) is None
    assert wake_hit_in_text("小满", [None, ""]) is None
