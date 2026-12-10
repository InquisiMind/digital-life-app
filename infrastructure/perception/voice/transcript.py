"""转写账本（2026-12-06 语音栈重构 B2 迁入；2026-12-10 队列权威化改版）。

**队列权威化（2026-12-10 zhp 三拍板）**：
  - 「延迟可接受，插队/顺序断裂不可接受」→ 严格 FIFO，出队只从队首弹。
  - 「投出即终局」→ 条目被投出后不销毁，进已投滚动账；迟到的 definite
    只有补尾差权、无改写权（已投区间整段丢弃，哪怕更准也不要）。
  - 「确定了就提交；没确定但转不出字了也提交」→ 消费两意图：drain（投
    出去）与 discard（清而不投：注册期/静默关键词命中——扔也记账）。

三条结构不变量：
  1. 插队结构性不可能：consume 只从队首弹，触发器无选择权；未确认条目
     压着队首时后面的定稿条目跟着等（顺序神圣）。
  2. 漏投结构性不可能：条目未投完（text−delivered 有剩）就一直在队里。
  3. 重复对账走记账不走猜谜：每条目记 delivered（已投原文前缀），definite
     到达先走精确前缀对账；difflib 模糊对齐只兜底服务端改写（协议未给
     partial 区间，文本兜底是信息下限）——见模块尾注。

条目模型：definite（句级定稿全量）关闭条目（confirmed=True）；partial
（流级全量、句头起算）为活动条目（confirmed=False），未投视图 = text −
delivered；fragment 兜底投出后条目**保留为活动**（delivered 记账、不关闭）
——同句 partial 续流对齐已投前缀，live 只剩尾差（2026-11-06 三连劈句锁）。
key 变化（豆包开新句）：旧条目按未投增量去向归位——投讫进滚动账、有剩
入队（FIFO 顺位），迟到 definite 对它做精确对账归位确认。
"""
from __future__ import annotations

import difflib
import logging
import time
from collections import deque

logger = logging.getLogger(__name__)


class _Entry:
    """队列条目：一句转写（进行中或已定稿）+ 已投记账。"""

    __slots__ = ("text", "confirmed", "delivered")

    def __init__(self, text: str, confirmed: bool) -> None:
        self.text = text            # 最新全文（partial=句头起算全量；definite=权威）
        self.confirmed = confirmed  # definite 关闭；partial 进行中
        self.delivered = ""         # 已投原文前缀（""=未投过）


class UtteranceBuffer:
    """转写队列（条目记账版，2026-12-10 队列权威化）。"""

    _PUNCT = "，。？！!?；、：: \n"
    _DELIVERED_BOOK_MAX = 16     # 已投条目滚动账上限（修订重发对账窗口）

    __slots__ = ("_done", "_live", "_delivered_book", "_delivered_tail",
                 "_live_view", "_live_key", "first_pending_at")

    def __init__(self) -> None:
        self._done: deque = deque()            # 待投条目（FIFO，consume 只从这弹）
        self._live: _Entry | None = None       # 活动句（partial 流写入目标）
        self._delivered_book: deque = deque()  # 已投条目滚动账（修订对账域）
        self._delivered_tail: str = ""         # 已投尾迹（剥标点滚动 240 字）——模糊兜底域
        self._live_view: str = ""              # 活动句未投增量（视图缓存，见 live_delta）
        self._live_key = ""                    # 活动句标识（partial 的 ASR key）
        self.first_pending_at: float = 0.0

    # ── 基础 ────────────────────────────────────────────────────────────

    @classmethod
    def _strip(cls, s: str) -> str:
        return "".join(ch for ch in s if ch not in cls._PUNCT)

    @classmethod
    def strip_punct(cls, s: str) -> str:
        """公开去标点（交棒 baseline 等外部判据用，与队列内对齐域同口径）。"""
        return cls._strip(s)

    @classmethod
    def offset_of(cls, text: str, stripped_len: int) -> int:
        """公开偏移换算：剥标点域第 N 字的原文尾部边界（交棒裁剪用）。"""
        return cls._offset_of(text, stripped_len)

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

    def _entry_pending(self, e: _Entry) -> str:
        """条目未投增量（text − delivered，剥标点域对齐换回原文）。"""
        ds = self._strip(e.delivered)
        if not ds:
            return e.text
        ts = self._strip(e.text)
        if not ts.startswith(ds):
            return e.text   # 修订对不齐：保守给全量（消费侧对账兜底）
        return e.text[self._offset_of(e.text, len(ds)):]

    def _sync_live_view(self) -> None:
        self._live_view = (self._entry_pending(self._live)
                           if self._live is not None else "")

    def _book_append(self, e: _Entry) -> None:
        self._delivered_book.append(e)
        while len(self._delivered_book) > self._DELIVERED_BOOK_MAX:
            self._delivered_book.popleft()

    # ── 视图 ────────────────────────────────────────────────────────────

    def pending_preview(self) -> str:
        """未投全文（逐条目 text−delivered 串联，含活动句）——页面草稿/守卫判据。"""
        parts = [self._entry_pending(e) for e in self._done]
        if self._live is not None:
            parts.append(self._entry_pending(self._live))
        return "".join(parts)

    def pending_content(self) -> bool:
        return bool(self._strip(self.pending_preview()))

    def has_confirmed(self) -> bool:
        """本轮已有条目在队（杂音守卫判据，旧语义=队列非空；含 key 切换
        遗留的 fragment——它也是"已入过账"的内容）。"""
        return bool(self._done)

    def has_unflushed(self) -> bool:
        """只看已定稿未投（归属判定用；live 进行中不算——11-07 归属死锁案）。"""
        return any(e.confirmed and self._strip(self._entry_pending(e))
                   for e in self._done)

    def is_fully_confirmed(self) -> bool:
        """队列无未确认内容（活动句无未投增量 且 队内条目全定稿）——
        出口①（确定道 0.5s）判据；未确认内容走出口②（闭嘴线/云字停）。"""
        if self._live is not None and self._strip(self._entry_pending(self._live)):
            return False
        return all(e.confirmed for e in self._done)

    def live_delta(self, *, whole: bool = False, confirmed_only: bool = False) -> str:
        """待投增量视图（兼容旧口径）：
        confirmed_only=True → 已定稿条目的未投增量串联；
        whole=True → 全部条目未投增量（含活动句）。
        """
        parts = []
        for e in self._done:
            if confirmed_only and not e.confirmed:
                continue
            parts.append(self._entry_pending(e))
        if whole and self._live is not None:
            parts.append(self._entry_pending(self._live))
        elif not confirmed_only and not whole:
            return self._live_view   # 缺省口径=未定稿视图（活动句未投增量）
        return "".join(parts)

    # ── 写入 ─────────────────────────────────────────────────────────────

    def feed_partial(self, text: str, key: str = "") -> None:
        """partial（豆包句级全量，句头起算）→ 活动条目更新。

        对齐域=活动条目已投前缀（delivered）：fragment 兜底投出后条目保留，
        后续 partial 对齐已投前缀，live 只剩尾差——劈多少段都不重复。
        key 变化 → 旧条目按未投增量归位（投讫进滚动账/有剩入队），新条目起。
        live 缺位时同样先走修订对账（2026-12-09 哎→买锁：definite 投递后
        服务端对同段缓冲出修订 partial，对已投尾迹 fuzzy 取增量，纯修订清空）。
        """
        t = (text or "").strip()
        if not t:
            return
        cur = self._live
        if key and self._live_key and key != self._live_key:
            # 豆包开新句：旧条目归位（投讫→滚动账；有剩→队尾 FIFO）
            if cur is not None:
                if self._strip(self._entry_pending(cur)):
                    self._done.append(cur)
                else:
                    self._book_append(cur)
            cur = None
            self._live = None
        if key:
            self._live_key = key
        if cur is None:
            cur = _Entry(t, confirmed=False)
            self._live = cur
        ps, ts = self._strip(cur.delivered), self._strip(t)
        if ts == ps:
            cur.text = t
            br = "equal"
        elif ps and ts.startswith(ps):
            cur.text = t
            br = "tail"
        else:
            delta = self._prev_definite_revision(ts)
            if delta is not None:
                cur.text = t
                cur.delivered = t[:self._offset_of(t, len(ts) - len(delta))] if delta else t
                br = "prev-definite-revision"
            else:
                # 句内回改且对不上已投域：保守整条重置（罕见；已投部分若有
                # 重复由 consume 侧滚动账对账兜底，宁可重不丢）
                cur.text = t
                cur.delivered = ""
                br = "reset"
        self._sync_live_view()
        logger.info(
            "[buf-trace] partial in=%r key=%s -> %s live=%r done=%d",
            t[:24], (key or "-")[-8:], br, self._live_view[:24], len(self._done),
        )
        self._touch()

    def feed_sentence(self, text: str) -> None:
        """definite（句级定稿全量）→ 对账后关闭/入队。

        对账顺序（zhp 12-10「投出即终局」）：①活动条目精确前缀（已投=尾差
        留条目 FIFO 续投；全投=零重投关闭）②已投前缀被服务端改写 → 活动
        条目按未投增量归位、definite 走记账④⑤（已投区间不改写）③未投过
        → 整条确认入队 ④已投滚动账精确前缀 ⑤模糊兜底 ⑥新句入队。
        """
        s = (text or "").strip()
        if not s:
            return
        ss = self._strip(s)
        cur = self._live
        br = ""
        if cur is not None:
            ds = self._strip(cur.delivered)
            if not ds:
                if ss.startswith(self._strip(cur.text)):
                    cur.text = s
                    cur.confirmed = True
                    self._done.append(cur)
                    self._close_live()
                    br = "confirm-live"
                else:
                    # 与活动条目对不上：可能是更早 fragment 的迟到章，也可能
                    # 是活动句被服务端改写。先走对账（队内/账本），对不上的
                    # 话按"活动句改写"收编（不新增条目——句数守恒）。
                    br = self._reconcile(s, ss, rewrite_target=cur)
                    self._close_live()
            elif ss == ds:
                # 活动句已完整投过（fragment 兜底交了全文）：关闭零重投
                cur.text = s
                cur.confirmed = True
                cur.delivered = s
                self._book_append(cur)
                self._close_live()
                br = "definite-fully-delivered"
            elif ss.startswith(ds):
                # 活动句投过前缀：确认关闭，未投尾差留条目（FIFO 顺位不破）
                cur.text = s
                cur.confirmed = True
                self._done.append(cur)
                self._close_live()
                br = "tail-extra"
            else:
                # 已投前缀被服务端改写（哎→买级）：已投区间不改写——活动条目
                # 按未投增量归位（有剩入队，无剩进账）；definite 走记账对账
                if self._strip(self._entry_pending(cur)):
                    self._done.append(cur)
                else:
                    self._book_append(cur)
                self._close_live()
                br = self._reconcile(s, ss)
        else:
            br = self._reconcile(s, ss)
        logger.info(
            "[buf-trace] definite in=%r -> %s queue=%r done=%d",
            s[:24], br, self.pending_preview()[-40:], len(self._done),
        )
        self._touch()

    def _reconcile(self, s: str, ss: str, rewrite_target: _Entry | None = None,
                   ) -> str:
        """definite 非精确前缀收口：②队内未确认条目 → ④已投滚动账精确前缀
        → ⑤模糊兜底（beats 改写）→ ⑥新句入队；rewrite_target 存在时，
        全部对不上=活动句被改写，收编进活动条目（不新增条目）。"""
        # ② key 切换遗留 fragment：definite 覆盖条目全文 → 归位确认
        for e in reversed(list(self._done)[-4:]):
            if e.confirmed:
                continue
            if ss.startswith(self._strip(e.text)):
                e.text = s
                e.confirmed = True
                return "confirm-pending"
            ed = self._strip(e.delivered)
            if ed and ss.startswith(ed):
                extra = s[self._offset_of(s, len(ed)):]
                e.text = s
                e.confirmed = True
                if self._strip(extra):
                    self._done.append(_Entry(extra, confirmed=True))
                    return "confirm-pending-tail"
                return "confirm-pending-fully-delivered"
        # ④ 已投滚动账精确前缀（投出即终局：已投区间丢弃/尾差补投）
        for e in reversed(self._delivered_book):
            es = self._strip(e.delivered or e.text)
            if es and ss.startswith(es):
                extra = s[self._offset_of(s, len(es)):]
                if self._strip(extra):
                    self._done.append(_Entry(extra, confirmed=True))
                    return "book-tail-extra"
                return "book-drop"
        # ⑤ 模糊兜底（服务端对已投句的改写重发，12-07/12-09 案形态）：
        # 短句门限的修订对齐优先（放行 8 字级实弹），长句对齐兜底。
        delta = self._prev_definite_revision(ss)
        if delta is None:
            delta = self._align_delivered(ss)
        if delta is not None:
            if not self._strip(delta):
                return "delivered-revision-drop"
            extra = s[self._offset_of(s, len(ss) - len(delta)):]
            if self._strip(extra):
                self._done.append(_Entry(extra, confirmed=True))
                return "delivered-revision-extra"
            return "delivered-revision-drop"
        # ⑥ 对不上：活动句被改写 → 收编（不新增条目）；否则真实新句入队
        if rewrite_target is not None:
            rewrite_target.text = s
            rewrite_target.confirmed = True
            self._done.append(rewrite_target)
            return "live-rewritten"
        self._done.append(_Entry(s, confirmed=True))
        return "enqueue"

    def _close_live(self) -> None:
        self._live = None
        self._live_view = ""
        self._live_key = ""

    # ── 模糊兜底（记账对不齐时的真修订场景，信息下限）────────────────────

    def _align_delivered(self, ss: str) -> str | None:
        """已投尾迹模糊对齐（difflib）：服务端对已投句的改写重发。覆盖
        ≥max(14, 0.6*来句) 返回增量；纯修订 ""；对不上 None（真实新句）。
        已知取舍：用户原样复读刚说过的话会被并入修订——重复的代价远大于漏。"""
        tail = self._delivered_tail
        if len(tail) < 24 or len(ss) < 12:
            return None
        window = tail[-160:]
        sm = difflib.SequenceMatcher(None, window, ss, autojunk=False)
        blocks = [b for b in sm.get_matching_blocks() if b.size >= 2]
        if not blocks:
            return None
        covered = sum(b.size for b in blocks)
        # 阈值分母=来句长度（2026-12-03 双交实锤：旧分母=窗口，短修订句
        # 永远够不到线）。覆盖够来句六成即视为同句。
        if covered < max(14, int(0.6 * len(ss))):
            return None
        last = blocks[-1]
        return ss[last.b + last.size:]

    def _prev_definite_revision(self, ts: str) -> str | None:
        """partial 对已投内容的修订对齐（fuzzy 兜底，2026-12-09 哎→买案）。
        阈值=覆盖 ≥ max(6, 0.6*来句)——6 字下限挡「嗯↔呢」级噪声，放行
        短句修订。返回剥标点域的增量（纯修订=""，非修订=None）。"""
        ps = self._delivered_tail[-240:]
        if not ps or not ts or ps == ts:
            return None
        sm = difflib.SequenceMatcher(None, ps, ts, autojunk=False)
        blocks = [b for b in sm.get_matching_blocks() if b.size >= 2]
        covered = sum(b.size for b in blocks)
        if covered < max(6, int(0.6 * len(ts))):
            return None
        last = blocks[-1]
        return ts[last.b + last.size:]

    # ── 消费（队列唯一出口；意图归调用方，数量与对账归队列）──────────────

    def stats(self) -> dict:
        """诊断快照（STUCK/取证日志用）：不暴露内部容器，结构改动不外溢。"""
        return {
            "pending": sum(1 for e in self._done
                           if self._strip(self._entry_pending(e))),
            "confirmed": sum(1 for e in self._done if e.confirmed),
            "book": len(self._delivered_book),
            "live": bool(self._live is not None
                         and self._strip(self._entry_pending(self._live))),
            "pending_chars": len(self.pending_preview()),
        }

    def consume(self, *, force: bool = False, with_unconfirmed: bool = False) -> str:
        """drain：从队首弹可投条目（严格 FIFO——插队结构性不可能）。

        已确认条目恒可投；未确认条目仅当调用方声明话轮终结意图
        （force/with_unconfirmed——时机判定在 deliver 门，这里只执行）。
        弹出条目按 text−delivered 出账、delivered 记满、入滚动账（投出即
        终局）。活动条目被投时 delivered 记账但**保留为活动**——同句
        partial 续流对齐已投前缀，live 只剩尾差。
        """
        parts: list[str] = []
        take_unconfirmed = force or with_unconfirmed
        while self._done:
            e = self._done[0]
            if not e.confirmed and not take_unconfirmed:
                break   # FIFO 硬界：未确认条目压着队首，后面的定稿跟着等
            delta = self._entry_pending(e)
            if self._strip(delta):
                parts.append(delta)
            e.delivered = e.text
            self._done.popleft()
            self._book_append(e)
        if take_unconfirmed and self._live is not None \
                and self._strip(self._entry_pending(self._live)):
            delta = self._entry_pending(self._live)
            parts.append(delta)
            self._live.delivered = self._live.text
        out = "".join(parts)
        if not out:
            return ""
        logger.info(
            "[buf-trace] consume force=%s unc=%s REMOVED=%r -> left done=%d live=%r",
            force, with_unconfirmed, out[:24], len(self._done),
            (self._entry_pending(self._live) if self._live else "")[:16],
        )
        self._delivered_tail = (self._delivered_tail + self._strip(out))[-240:]
        if not self.pending_content():
            self.first_pending_at = 0.0
        self._sync_live_view()
        return out

    def discard(self) -> None:
        """清而不投（注册期/静默关键词命中——内容已随其他通道交出或不应
        进对话）。扔也记账：条目 delivered 记满入滚动账，迟到的 definite
        对账弃掉，不会因清理而重投。"""
        n = 0
        while self._done:
            e = self._done.popleft()
            if self._strip(self._entry_pending(e)):
                n += 1
            e.delivered = e.text
            self._book_append(e)
        if self._live is not None and self._strip(self._entry_pending(self._live)):
            n += 1
            self._delivered_tail = (self._delivered_tail + self._strip(self._live.text))[-240:]
            self._live.delivered = self._live.text
            self._book_append(self._live)
        if n:
            logger.info("[buf-trace] discard cleared=%d done=0", n)
        self._close_live()
        self.first_pending_at = 0.0

