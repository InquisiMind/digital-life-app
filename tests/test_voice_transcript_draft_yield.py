"""转写队列·草稿让位（2026-12-12 17:43「一句话投了三份」案）。

事实（数字取自线上日志，文本全部是合成字）：一句话说了 20 秒，草稿起点一直是
S1；定稿前 1 秒云端把这条草稿的起点挪了 0.68 秒（S2）；1 秒后定稿按**原起点
S1** 到达。队列把「起点变了」当成新的一句：旧草稿（106 字）留队、新草稿
（107 字）占活动位；定稿与两者都对不上 → 三份一起投（账本实锤 391 字）。

规则：草稿是同一段话的假设，定稿是这段话的权威——起点落在定稿区间内的未确认
草稿都归这份定稿：一个字没投过的让位（丢弃），投过前缀的按已投前缀对账。
"""
import logging

from infrastructure.perception.voice.transcript import UtteranceBuffer

# 线上原始区间（环绝对字节）：S1=原起点、S2=挪后的起点、E1=第一句终点
S1, S2, E1 = 8949184, 8970944, 9605504
S3, E2 = 9605504, 9961664          # 紧接着的第二句


def _synth(n: int, base: int = 0x4E00) -> str:
    """n 个互不相同的汉字（合成文本，片段内不自重复，重复检测才有意义）。"""
    return "".join(chr(base + i) for i in range(n))


DRAFT_A = _synth(106)              # 草稿#47（起点 S1）
DRAFT_B = _synth(106) + "乙"       # 草稿#48（起点挪到 S2，多认出一个字）
FINAL_1 = _synth(20) + _synth(86, 0x6000)   # 定稿：与草稿开头不同
FINAL_2 = _synth(68, 0x7000)       # 第二句定稿


def _longest_repeat(s: str) -> int:
    """剥标点后最长的不重叠重复子串长度。"""
    core = "".join(ch for ch in s if ch not in UtteranceBuffer._PUNCT)
    n = len(core)

    def has(L: int) -> bool:
        seen: dict[str, int] = {}
        for i in range(0, n - L + 1):
            g = core[i:i + L]
            j = seen.setdefault(g, i)
            if j != i and i - j >= L:
                return True
        return False

    lo, hi = 0, n // 2
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if has(mid):
            lo = mid
        else:
            hi = mid - 1
    return lo


def _incident(buf: UtteranceBuffer) -> None:
    buf.feed_partial(FINAL_1[:1], bg=S1)
    buf.feed_partial(DRAFT_A, bg=S1)
    buf.feed_partial(DRAFT_B, bg=S2)                 # 起点 S1 → S2
    buf.feed_sentence(FINAL_1, bg=S1, ed=E1)          # 定稿按原起点到
    buf.feed_partial(FINAL_2[:1], bg=S3)
    buf.feed_partial(FINAL_2[:-3], bg=S3)
    buf.feed_sentence(FINAL_2, bg=S3, ed=E2)


def test_start_shift_then_definite_delivers_the_sentence_once():
    """案发回放：这句话只投定稿一份（改前=草稿两份+定稿一份，386 字）。"""
    b = UtteranceBuffer()
    _incident(b)
    out = b.consume(force=True)
    assert out == FINAL_1 + FINAL_2
    assert _longest_repeat(out) == 0
    assert not b.pending_content()
    assert len(b._delivered_book) == 2      # 两个区间各入账一次


def test_yield_leaves_only_numbers_in_the_trace(caplog):
    """留痕只带条数（定稿那句话的内容不进这一行）。"""
    b = UtteranceBuffer()
    with caplog.at_level(logging.INFO, logger="infrastructure.perception.voice.transcript"):
        b.feed_partial(DRAFT_A, bg=S1)
        b.feed_partial(DRAFT_B, bg=S2)
        b.feed_sentence(FINAL_1, bg=S1, ed=E1)
    lines = [r.getMessage() for r in caplog.records if "草稿让位" in r.getMessage()]
    assert lines == ["[buf-trace] definite 草稿让位 dropped=1 live=True"]
    assert DRAFT_A[:6] not in lines[0] and FINAL_1[-6:] not in lines[0]


def test_same_start_definite_keeps_its_own_trace_names():
    """同起点的草稿确认不走让位（confirm-live / live-rewritten 留痕不变）。"""
    b = UtteranceBuffer()
    b.feed_partial("今天天气真不错", bg=S1)
    b.feed_sentence("今天天气真不错呀。", bg=S1, ed=E1)
    assert b.consume() == "今天天气真不错呀。"


def test_start_shift_with_consistent_text_delivers_once():
    """定稿开头与新草稿一致、只是起点不同：同样只投一份（改前两份）。"""
    b = UtteranceBuffer()
    b.feed_partial(DRAFT_A, bg=S1)
    b.feed_partial(DRAFT_A + "乙", bg=S2)
    b.feed_sentence(DRAFT_A + "乙丙。", bg=S1, ed=E1)
    assert b.consume(force=True) == DRAFT_A + "乙丙。"
    assert not b.pending_content()


def test_only_drafts_starting_inside_the_definite_yield():
    """更早那一句的草稿（起点在定稿之前）照旧留队排前面；后面一句不受影响。"""
    b = UtteranceBuffer()
    b.feed_partial("更早的句子草稿", bg=500)
    b.feed_partial("这句话草稿", bg=1000)             # 更早那句留队
    b.feed_partial("这句草稿起点挪了", bg=1400)       # 这句留队、活动句起点挪到 1400
    b.feed_sentence("这句话定稿。", bg=1000, ed=8000)
    assert b.consume(force=True) == "更早的句子草稿这句话定稿。"
    b.feed_partial("后面的话", bg=9000)
    b.feed_sentence("后面的话定稿。", bg=9000, ed=12000)
    assert b.consume(force=True) == "后面的话定稿。"


def test_partly_delivered_draft_reconciles_by_delivered_prefix():
    """投过前缀的草稿不让位：已投即终局，只补定稿里没投过的尾差（改后再投
    一次会让新草稿整句重投）。"""
    b = UtteranceBuffer()
    b.feed_partial("今天天气真不错呀", bg=1000)
    assert b.consume(force=True) == "今天天气真不错呀"          # 兜底投出草稿版
    b.feed_partial("今天天气真不错呀，适合出去玩", bg=1200)     # 起点挪了
    b.feed_sentence("今天天气真不错呀，适合出去玩。", bg=1000, ed=18000)
    assert b.consume(force=True) == "，适合出去玩。"
    assert b.consume(force=True) == ""                          # 没有第二份


def test_late_definite_goes_before_the_live_sentence():
    """上一句的章迟到、下一句已开口：章排在前句草稿…排在新句前面，新句草稿
    原样留着（改前=下一句草稿被压进队列，和它的章各投一份：
    「第一句草稿第二句草稿第一句定稿。第二句定稿。」）。"""
    b = UtteranceBuffer()
    b.feed_partial("第一句草稿", bg=1000)
    b.feed_partial("第二句草稿", bg=9000)             # 第一句草稿留队
    b.feed_sentence("第一句定稿。", bg=1000, ed=8000)  # 第一句的章迟到
    assert b.pending_preview() == "第一句定稿。第二句草稿"
    b.feed_partial("第二句草稿续", bg=9000)
    b.feed_sentence("第二句定稿。", bg=9000, ed=15000)
    assert b.consume(force=True) == "第一句定稿。第二句定稿。"


def test_late_definite_force_flush_midway_keeps_order_and_no_duplicate():
    """章迟到后被强制出队（话轮收尾）：投「章 + 新句手里的草稿」，之后定稿
    只按已投前缀对账，不重投。"""
    b = UtteranceBuffer()
    b.feed_partial("第一句草稿", bg=1000)
    b.feed_partial("第二句草稿", bg=9000)
    b.feed_sentence("第一句定稿。", bg=1000, ed=8000)
    assert b.consume(force=True) == "第一句定稿。第二句草稿"
    b.feed_partial("第二句草稿续", bg=9000)
    b.feed_sentence("第二句定稿。", bg=9000, ed=15000)
    assert b.consume(force=True) == "续"                 # 草稿尾差；章已投区间不改写


def test_definite_for_later_audio_keeps_unfinalized_draft_ahead():
    """活动句是更早的话、没等到自己的章：它归位入队排前面，本条排它后面。"""
    b = UtteranceBuffer()
    b.feed_partial("前一句草稿", bg=1000)
    b.feed_sentence("后一句定稿。", bg=9000, ed=15000)
    assert b.consume(force=True) == "前一句草稿后一句定稿。"


def test_probe_accepts_definite_after_start_shift():
    """只读预演与真写入同口径：让位后的定稿算「收下」（未投内容变了）。"""
    b = UtteranceBuffer()
    b.feed_partial(DRAFT_A, bg=S1)
    b.feed_partial(DRAFT_B, bg=S2)
    assert b.accepts_sentence(FINAL_1, bg=S1, ed=E1) is True
    assert b.pending_preview() == DRAFT_A + DRAFT_B     # 预演不写真队列


def test_no_interval_path_untouched():
    """无区间路径（本地/交棒，唯一写者）：没有「定稿区间」就没有让位。"""
    b = UtteranceBuffer()
    b.feed_partial("甲乙丙")
    b.feed_sentence("甲乙丙。")
    assert b.consume(force=True) == "甲乙丙。"
    assert b.consume(force=True) == ""
