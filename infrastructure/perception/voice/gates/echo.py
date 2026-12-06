"""回声门（2026-12-06 语音栈重构 B3）。

回声 = 与正在播或刚播完的文案逐字重合的转写——既不算对方拿到发言权，也不交付。
两个条件缺一不可：

  窗口   小满正在出声，或刚播完不久（尾巴余量 settings.ECHO_TAIL_S）
  文本   这句转写是已播文案的残段（逐字包含，或近逐字重集）

文本判据（norm_text / text_coverage / residue_hit）原在会话模块，原样搬入。
窗口判据是本批的变更：只认壳上报的播放区间，不再拿"下发 9s 内 / 2s 内有
信号 / 标记文件 / 队列播完点估算"几套近似取或——那几套在换音色、换语速后
各自失效，正是"改 A 坏 B"的来源。
"""
from __future__ import annotations

from collections import Counter

from infrastructure.perception.voice import settings


def norm_text(s: str) -> str:
    """剥标点/空白后的回声比对域：RTASR 意译主要丢标点，剥掉即对齐。"""
    return "".join(ch for ch in (s or "") if ch.isalnum())


def text_coverage(partial: str, recent: str) -> float:
    """回声得分：partial 与播报文本的"字符重集重叠"（意译容忍）。

    旧判别（最长连续匹配）对 RTASR 意译过的回声太弱："张总您好，今天北京"
    被转写成"张总您好今天北京"（丢标点）后连续匹配只剩一半 → 覆盖率 0.5
    撞阈值误杀播报。回声碎片即使语序/标点被改写，字符集合几乎不变——
    滑动窗口取 multiset 交并以 partial 长度归一，意译回声稳定 >0.8，
    真人插话（内容不同）<0.5，区分度远好于连续匹配。
    """
    partial = (partial or "").strip()
    recent = (recent or "")[-400:]
    if not partial or not recent:
        return 0.0
    pc = Counter(partial)
    w = min(len(recent), max(8, len(partial) + 4))
    best = 0.0
    i = 0
    while i + w <= len(recent) or (i < len(recent) and w == len(recent)):
        inter = sum((pc & Counter(recent[i:i + w])).values())
        best = max(best, inter / len(partial))
        if best >= 0.9:
            break
        i += 2
    return best


def residue_hit(text: str, recent: str, min_len: int = 6) -> bool:
    """真回声残段判据（2026-12-05 11:48 实弹改制）：剥标点后逐字包含，
    或近逐字重集（≥0.85 且 ≥10 字）。

    为什么裸 coverage 阈值退役：字符重集重叠对虚词中文系统性虚高——真人句
    「我想看一」（4 字全虚词）对任意 400 字播报文本都撞 0.75，句级闸直接
    误杀（实弹：整句只剩「好」入账）。逐字包含=真残段的唯一无歧义签名
    （残响就是播报文案的片段，意译差异主要是标点）；重集 0.85+ 且 10 字
    以上留作改序残响兜底。min_len 是包含判据的长度资格——真声短插话
    （好/嗯/对）哪怕撞上窗口同字也不该判死，宁可放过极短真残段。
    """
    t = norm_text(text)
    if len(t) < min_len:
        return False
    w = norm_text((recent or "")[-400:])
    if not w:
        return False
    if t in w:
        return True
    return len(t) >= 10 and text_coverage(text, recent) >= 0.85


def is_echo(text: str, played_text: str, *, playing: bool, since_playback_end: float | None,
            tail_s: float = settings.ECHO_TAIL_S) -> bool:
    """这句转写是不是回声。

    playing = 小满此刻在出声（壳上报）；since_playback_end = 最近一次播完
    至今的秒数（正在出声、或本会话没播过 = None）；played_text = 已起播
    的段的文本（扬声器收回来的只可能是这些话——还没出声的文字收不回来）。

    出声中用严格档：短到 1 字的原文残段也算（「地点」类残响实锤）；只在尾巴
    窗里用主档：≥6 字才够格当残段——刚播完时的短字更可能是真人在附和。
    """
    t = (text or "").strip()
    if not t or not played_text:
        return False
    if playing:
        return residue_hit(t, played_text, min_len=settings.ECHO_PLAYING_MIN_CHARS)
    if since_playback_end is not None and since_playback_end <= tail_s:
        return residue_hit(t, played_text, min_len=settings.ECHO_TAIL_MIN_CHARS)
    return False
