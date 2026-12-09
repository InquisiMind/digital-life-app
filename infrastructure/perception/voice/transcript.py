"""转写账本（2026-12-06 语音栈重构 B2：自 web_voice 原样迁入，逻辑不动）。

会话层只经它读"定了哪些句、还剩多少没消费"；对齐、剔重、修订容忍都在这。
"""
from __future__ import annotations

import difflib
import logging
import time

logger = logging.getLogger(__name__)


class UtteranceBuffer:
    """转写队列（2026-11-06 队列化重构，zhp"这就是一个队列"定稿）。

    豆包语义的正解映射：
      - definite（句级定稿全量）= 队列元素：逐句 append，句本身就是天然
        队列边界——出队即移除，无偏移算术、无对齐分支、无 compact。
      - partial（流级全量）= 字幕：feed_partial 时对齐"已消费+已定稿"
        前缀（豆包流全量的前缀=已说内容，稳定可靠），live 槽只存未消费
        增量——终断尾巴 = live 整条出队。
      - 唯一的对齐点在 feed_partial 的前缀比对；对不齐（ASR 回改已定稿，
        罕见）保守存整条 t，由 consume 整条出队——失败模式安全。

    对外接口与旧实现签名一致：feed_partial / feed_sentence / live_delta /
    consume / pending_content / is_fully_confirmed / compact / _strip /
    _touch / first_pending_at / live_key。session 层零改动。
    """

    _SENT_END = "。？！!?；\n"
    _PUNCT = "，。？！!?；、：: \n"

    __slots__ = ("_done", "_sent_consumed", "_sent_base", "live", "live_key",
                 "first_pending_at", "_delivered_tail")

    def __init__(self) -> None:
        from collections import deque

        self._done: deque = deque()        # 已定稿句（原文含标点），待消费
        self._sent_consumed: str = ""      # 当前豆包句内已出队原文（partial 对齐域）
        self._sent_base: str = ""          # 当前豆包句级全量最新态（live 的切分基准）
        self.live: str = ""                # 当前句未出队增量
        self.live_key = ""                 # 活动句标识（ASR 句时间区间）
        self.first_pending_at: float = 0.0
        self._delivered_tail: str = ""     # 已投递尾迹（剥标点，滚动 240 字）——跨句修订对齐域

    @classmethod
    def _strip(cls, s: str) -> str:
        return "".join(ch for ch in s if ch not in cls._PUNCT)

    @classmethod
    def _offset_of(cls, text: str, stripped_len: int) -> int:
        """原文中"剥标点后第 stripped_len 个字符"的尾部边界位置。"""
        n = 0
        for i, ch in enumerate(text):
            if ch not in cls._PUNCT:
                n += 1
                if n == stripped_len:
                    return i + 1
        return len(text)

    def _touch(self) -> None:
        if not self.first_pending_at and self.pending_content():
            self.first_pending_at = time.time()

    # ── 视图（供 session 层展示/判据）───────────────────────────────────

    def pending_preview(self) -> str:
        """未消费全文（定稿句串联 + live）——页面草稿/守卫判据用。"""
        return "".join(self._done) + self.live


    def has_confirmed(self) -> bool:
        """本轮已有定稿句（杂音守卫：无定稿句 + 活动句过短 = 抖动不成段）。"""
        return bool(self._done)

    # ── 写入 ─────────────────────────────────────────────────────────────

    def feed_partial(self, text: str, key: str = "") -> None:
        """partial（豆包**句级**全量，句头起算）→ 对齐句内已出队前缀后覆盖 live。

        对齐域=当前豆包句已出队的原文（_sent_consumed）：终断劈句时句已
        部分出队，后续 partial 仍从句头全量——对齐后 live 只剩未出队增量，
        劈多少段都不重复（2026-11-06 00:25 三连劈句根治）。豆包开新句
        （key 变化）→ 句消费域清零、旧 live 残余保字入队。
        """
        t = (text or "").strip()
        if not t:
            return
        if key and self.live_key and key != self.live_key:
            # 豆包开新句：旧句 live 残余（未定稿未出队）保字入队
            if self._strip(self.live):
                self._done.append(self.live)
            self._sent_consumed = ""
            self._sent_base = ""
            self.live = ""
        if key:
            self.live_key = key
        ps, ts = self._strip(self._sent_consumed), self._strip(t)
        self._sent_base = t               # 句级全量基准（live 消费时句域推进到此）
        if ts == ps:
            self.live = ""          # 与句内已出队一致（重复报全量）
            br = "equal"
        elif ps and ts.startswith(ps):
            self.live = t[self._offset_of(t, len(ps)):]
            br = "tail"
        else:
            # 句内回改（ASR 中段修订）：与旧 live 对齐取整条最新；再不行保守整条
            delta = self._prev_definite_revision(ts)
            if delta is not None:
                # 上一句定稿的修订重发（2026-12-09 实弹：definite「哎，小满，
                # 现在几点了？」已投递，服务端对同段缓冲出修订 partial
                # 「买小满，现在几点了」——key 未变、域对齐失效，整条落 live
                # 被停吐 flush 二次投递，TA 答两遍）。只补增量，纯修订清空。
                self.live = t[self._offset_of(t, len(ts) - len(delta)):] if delta else ""
                br = "prev-definite-revision"
            else:
                self.live = t
                br = "reset"
        logger.info(
            "[buf-trace] partial in=%r key=%s consumed=%r -> %s live=%r done=%d",
            t[:24], (key or "-")[-8:], self._sent_consumed[:24],
            br, self.live[:24], len(self._done),
        )
        self._touch()

    def feed_sentence(self, text: str) -> None:
        """definite（句级定稿全量）→ 定稿句入队。

        对齐域=句内已出队（_sent_consumed）：定稿超出部分（尾差）入队；
        前缀失配但出队域大半能在定稿尾部复现 → 同句头尾修订，不重发；
        其余（新句）→ 定稿权威整句入队。
        """
        s = (text or "").strip()
        if not s:
            return
        ss = self._strip(s)
        # 同句定稿（豆包 definite=该句权威全量）：句内已出队内容不重推。
        # 尾差=definite 超出句内已出队的部分；头尾修订（前缀失配）用最长
        # 公共后缀判定——出队域大半复现即视为已投递。
        # 对齐基准=句内已出队（_sent_consumed），与 live 无关：
        # live 是未投递增量，definite 权威定稿直接覆盖它。
        scs = self._strip(self._sent_consumed)
        if scs and ss.startswith(scs):
            extra = s[self._offset_of(s, len(scs)):]
            br = "tail-extra"
            if self._strip(extra):
                self._done.append(extra)
        elif len(scs) >= 12:
            # 头尾修订（"啊？…听得"→"是啊，…听得到"）：逐位后缀比较会被
            # 尾字修订打断，改找"已出队域的最长连续后缀仍出现在定稿中"
            #（容忍头尾各漂几字）。出队域大半复现 = 同句修订而非新句：
            # 页面已展示 partial 现场，残余 ≤3 字是修订噪声不重发；
            # 残余 >3 字是真实新增，只补匹配点之后的增量。
            found, match_end = 0, 0
            for k in range(len(scs), 0, -1):
                pos = ss.rfind(scs[-k:])
                if pos >= 0:
                    found = k
                    match_end = pos + k
                    break
            if found >= len(scs) - 6:
                rest = ss[match_end:]
                if 0 < len(rest) <= 3:
                    br = "revision-drop"     # 视为已投递，仅句域以定稿为准
                else:
                    extra = s[self._offset_of(s, match_end):]
                    br = "revision-extra"
                    if self._strip(extra):
                        self._done.append(extra)
            else:
                br = self._enqueue_unmatched(s, ss)
        else:
            br = self._enqueue_unmatched(s, ss)
        self._sent_consumed = s     # 句定稿=权威，句消费域重置为整句
        self._sent_base = s
        self.live = ""
        self.live_key = ""
        logger.info(
            "[buf-trace] definite in=%r consumed=%r -> %s queue=%r done=%d",
            s[:24], self._sent_consumed[:24], br,
            "".join(self._done)[-40:], len(self._done),
        )
        self._touch()

    def _align_delivered(self, ss: str) -> str | None:
        """已投递修订对齐（2026-11-07 偶发重复根治）：豆包对早前已投递句子
        的修订重发（新句 key，句域对齐域已失效）会整段重入队——同一句话
        两次进对话、TA 答两遍。用已投递尾迹做模糊对齐（difflib），覆盖
        ≥max(14, 0.6*窗口) 时返回公共块之后的剥标点增量；纯修订返回 ""；
        对不上（真实新句）返回 None。已知取舍：用户原样复读刚说过的话会被
        并入修订——重复的代价远大于漏。"""
        tail = self._delivered_tail
        if len(tail) < 24 or len(ss) < 12:
            return None
        window = tail[-160:]
        sm = difflib.SequenceMatcher(None, window, ss, autojunk=False)
        blocks = [b for b in sm.get_matching_blocks() if b.size >= 2]
        if not blocks:
            return None
        covered = sum(b.size for b in blocks)
        # 阈值分母=来句长度（2026-12-03 15:23:30/32 双交实锤）：旧分母=窗口
        # 160 字，短修订句（33 字）永远够不到 0.6*160=96 线 → 同句修订整句
        # 重交。覆盖够到来句六成即视为同句（既有取舍不变：漏<重复）。
        if covered < max(14, int(0.6 * len(ss))):
            return None
        last = blocks[-1]
        return ss[last.b + last.size:]

    def _prev_definite_revision(self, ts: str) -> str | None:
        """partial 对**上一句定稿**的修订对齐（2026-12-09 实弹新案）。

        definite 投递后服务端对同段缓冲出修订 partial（key 未变、解码细化
        「哎→买」），域对齐域（_sent_consumed=该定稿全文）仍有效但分支走
        reset——整条修订落 live，停吐 flush 二次投递，TA 答两遍。对齐域取
        _sent_consumed（上一句定稿，投递后仍持有，feed_partial 不动它），
        阈值=覆盖 ≥ max(6, 0.6*来句)——6 字下限挡「嗯↔呢」级噪声，放行
        短句修订（_align_delivered 的 12 字门槛罩不住 8 字实弹案）。

        返回剥标点空格域的增量（纯修订=""，非修订=None）。已知取舍与
        _align_delivered 同：用户原样复读刚说过的短句会被并入修订——
        重复的代价远大于漏。"""
        ps = self._strip(self._sent_consumed)
        if not ps or not ts or ps == ts:
            return None
        sm = difflib.SequenceMatcher(None, ps, ts, autojunk=False)
        blocks = [b for b in sm.get_matching_blocks() if b.size >= 2]
        covered = sum(b.size for b in blocks)
        if covered < max(6, int(0.6 * len(ts))):
            return None
        last = blocks[-1]
        return ts[last.b + last.size:]

    def _enqueue_unmatched(self, s: str, ss: str) -> str:
        """句域对齐失败/无出队域的 definite 收口：先试跨句修订对齐——
        已投递尾迹大半复现 = 旧句修订，只补增量；对不上 = 真实新句整句入队。
        （增量换算：_done 存原空间文本，_align_delivered 返回剥标点空间的
        尾巴长度，用 _offset_of 换回原句偏移。）"""
        delta = self._align_delivered(ss)
        if delta is None:
            self._done.append(s)
            return "enqueue"
        extra = ""
        if self._strip(delta):
            extra = s[self._offset_of(s, len(ss) - len(delta)):]
        if self._strip(extra):
            self._done.append(extra)
            return "delivered-revision-extra"
        return "delivered-revision-drop"

    # ── 消费 ─────────────────────────────────────────────────────────────

    def pending_content(self) -> bool:
        return bool(self._strip("".join(self._done)) or self._strip(self.live))

    def has_unflushed(self) -> bool:
        """只看已定稿未消费（done）——归属判定用。

        pending_content 含 live（进行中转写）：连续说话时 live 几乎恒有
        内容，以它做"新 utterance 起点"判据=归属更新死锁（2026-11-07 实测
        五连命中 zhp 全标占位名（当时措辞"未知说话人"）：owner set 永不触发，flush 恒用初始
        值）。utterance 归属只关心上一段定稿是否还没 flush。"""
        return bool(self._strip("".join(self._done)))

    def is_fully_confirmed(self) -> bool:
        """无进行中转写（live 空）——终断升级判据用。"""
        return not self._strip(self.live)

    def live_delta(self, *, whole: bool = False, confirmed_only: bool = False,
                   keep_last_sentence: bool = False) -> str:
        """待消费增量（兼容旧口径）：
        confirmed_only=True（默认消费边界）→ 已定稿句串联；
        whole=True → 定稿句 + live 尾巴。
        """
        done = "".join(self._done)
        if confirmed_only:
            return done
        if whole:
            return done + self.live
        # 未定稿视图（旧实现按句末标点切——现 live 即未定稿增量，整条返回）
        return self.live

    def consume(self, *, force: bool = False, with_unconfirmed: bool = False) -> str:
        """出队即移除：弹走全部定稿句；force（会话停/显式终断）或
        with_unconfirmed（静默兜底）连 live 尾巴一起带走。"""
        parts: list[str] = []
        while self._done:
            parts.append(self._done.popleft())
        if (force or with_unconfirmed) and self._strip(self.live):
            parts.append(self.live)
            self.live = ""
        delta = "".join(parts)
        if not delta:
            return ""
        logger.info(
            "[buf-trace] consume force=%s unc=%s REMOVED=%r -> left live=%r done=%d",
            force, with_unconfirmed, delta[:24], self.live[:24], len(self._done),
        )
        # 已投递尾迹滚动（跨句修订对齐域，2026-11-07 偶发重复根治）
        self._delivered_tail = (self._delivered_tail + self._strip(delta))[-240:]
        if self._strip(self.live) == "" and self._sent_base:
            # live 已随本次出队（或本就为空）→ 当前句级全量整体视为已消费
            self._sent_consumed = self._sent_base
        if not self.pending_content():
            self.first_pending_at = 0.0
        return delta

    def compact(self) -> None:
        """队列天然有界（出队即移除）——保留空实现兼容旧调用。"""
        return
