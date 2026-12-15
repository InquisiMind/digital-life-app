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


# ── 严格档（2026-12-12 zhp「你最好确实是能够转写出小满之后，你再进行切换」）：
# 值守本地检测器命中后的云端核对用它。检测器自己就是「听错」的来源（13 次
# 命中 5 次听错，听错的正是近音），核对再放宽鼻音尾就形同虚设。


def test_strict_keeps_literal_and_exact_homophone():
    """严格档：原字、声调不同的完全同音（小慢）照认。"""
    assert wake_hit_in_text("小满，在吗", ["小满"], strict=True) == "小满"
    assert wake_hit_in_text("小慢一点，别急", ["小满"], strict=True) == "小满"


def test_strict_rejects_coda_loss():
    """严格档：鼻音尾被吃掉的近音（小马/小妈/小码）不算——12-12 02:21 实锤，
    检测器把「小马」听成了「小满」。"""
    assert wake_hit_in_text("小马帮我看看日程", ["小满"], strict=True) is None
    assert wake_hit_in_text("喂，小妈，你在吗", ["小满"], strict=True) is None
    assert wake_hit_in_text("那个方案挺好的，小码你觉得呢", ["小满"], strict=True) is None


def test_strict_rejects_longer_word_trap():
    """严格档：含唤醒词音的更长词（小蚂蚁）也不算。"""
    assert wake_hit_in_text("小蚂蚁搬家了，好可爱", ["小满"], strict=True) is None


def test_strict_does_not_change_the_default():
    """缺省档原样：上面放宽的几条在非严格档照旧命中（聆听/回退路径的规矩没动）。"""
    assert wake_hit_in_text("小马帮我看看日程", ["小满"]) == "小满"
    assert wake_hit_in_text("小蚂蚁搬家了，好可爱", ["小满"]) == "小满"
