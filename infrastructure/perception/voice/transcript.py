"""转写账本（2026-12-06 语音栈重构 B2 迁入；2026-12-11 区间身份改版）。

**句子身份 = 音频区间（2026-12-11 zhp 拍板）**：ASR 给的 start_time/end_time
就是这句话的身份证，队列不再拿文本相似度猜「这是不是同一句」。今晚实锤
（12-11 00:23）：一句真话「OK，好的，行，我再继续测试」被旧模糊对齐判成
上一句的修订 → 整句吞掉；同一段文字又被模糊 delta 双计 → 尾巴重复。文本
会改写、会重复、会相似，它不配做身份。

三条结构不变量：
  1. 插队结构性不可能：consume 只从队首弹，触发器无选择权；未确认条目
     压着队首时后面的定稿条目跟着等（顺序神圣）。
  2. 漏投结构性不可能：条目未投完（text−delivered 有剩）就一直在队里。
  3. 单次投递（投出即终局）：一个区间最多投一次——
       - 同起点 + 区间变长 → 只补未投尾差（且必须精确前缀匹配）；
       - 区间重叠的其他情况（服务端改写/重发/重放）→ 整段丢弃；
       - 区间不重叠 → 新句，照常入队（哪怕文本和旧句高度相似）。
     跨区间永不比较文本：difflib 模糊对齐已整体退役。

条目模型：definite（句级定稿全量）关闭条目（confirmed=True）；partial
（流级全量、句头起算）为活动条目（confirmed=False），未投视图 = text −
delivered；fragment 兜底投出后条目**保留为活动**（delivered 记账、不关闭）
——同句 partial 续流对齐已投前缀，live 只剩尾差（2026-11-06 三连劈句锁）。
区间起点变化（ASR 开新句）：旧条目按未投增量去向归位——投讫进滚动账、
有剩入队（FIFO 顺位），迟到 definite 对它做区间/前缀对账归位确认。

无区间路径（bg=None：本地 ASR / 值守交棒投递）：同一时刻唯一写者，没有
"另一份结果来对账"，退化为纯精确前缀（不猜相似度）。
"""
from __future__ import annotations

import logging
import time
from collections import deque

logger = logging.getLogger(__name__)


class _Entry:
    """队列条目：一句转写（进行中或已定稿）+ 已投记账 + 音频区间身份。"""

    __slots__ = ("text", "confirmed", "delivered", "bg", "ed")

    def __init__(self, text: str, confirmed: bool,
                 bg: int | None = None, ed: int | None = None) -> None:
        self.text = text            # 最新全文（partial=句头起算全量；definite=权威）
        self.confirmed = confirmed  # definite 关闭；partial 进行中
        self.delivered = ""         # 已投原文前缀（""=未投过）
        self.bg = bg                # 区间起点（环绝对字节；None=无区间路径）
        self.ed = ed                # 区间终点（环绝对字节）

    def overlaps(self, bg: int | None, ed: int | None) -> bool:
        """本条目区间与 [bg, ed) 是否有重叠（任一侧无区间=不判重叠）。"""
        if self.bg is None or self.ed is None or bg is None or ed is None:
            return False
        return max(self.bg, bg) < min(self.ed, ed)


class UtteranceBuffer:
    """转写队列（区间身份版，2026-12-11）。"""

    _PUNCT = "，。？！!?；、：: \n"
    _DELIVERED_BOOK_MAX = 16     # 已投条目滚动账上限（区间重叠对账窗口）

    __slots__ = ("_done", "_live", "_delivered_book",
                 "_live_view", "_live_bg", "first_pending_at")

    def __init__(self) -> None:
        self._done: deque = deque()            # 待投条目（FIFO，consume 只从这弹）
        self._live: _Entry | None = None       # 活动句（partial 流写入目标）
        self._delivered_book: deque = deque()  # 已投条目滚动账（区间对账域）
        self._live_view: str = ""              # 活动句未投增量（视图缓存，见 live_delta）
        self._live_bg: int | None = None       # 活动句区间起点（无区间路径=None）
        self.first_pending_at: float = 0.0

    # ── 基础 ────────────────────────────────────────────────────────────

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

    def _is_delivered_interval(self, bg: int) -> bool:
        """该区间起点是否已有投出的条目（同起点=同一句）。"""
        return any(e.bg is not None and e.bg == bg for e in self._delivered_book)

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
        """本轮已有条目在队（杂音守卫判据，旧语义=队列非空；含区间切换
        遗留的条目——它也是"已入过账"的内容）。"""
        return bool(self._done)

    def has_unflushed(self) -> bool:
        """只看已定稿未投（归属判定用；live 进行中不算——11-07 归属死锁案）。"""
        return any(e.confirmed and self._strip(self._entry_pending(e))
                   for e in self._done)

    def is_fully_confirmed(self) -> bool:
        """队列无未确认内容（活动句无未投增量 且 队内条目全定稿）——
        出口①（确定道 0.5s）判据；未确认内容走出口②（云字停）。"""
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

    def feed_partial(self, text: str, bg: int | None = None) -> None:
        """partial（ASR 句级全量，句头起算）→ 活动条目更新。

        区间身份：bg（环绝对字节）等于活动条目 bg = 同句续写；变了 = ASR
        开了新句，旧条目按未投增量归位（投讫进滚动账/有剩入队），新条目起。
        bg=None（无区间路径）：退化为同一活动句续写（唯一写者，无对账需要）。

        对齐域=活动条目已投前缀（delivered）：fragment 兜底投出后条目保留，
        后续 partial 对齐已投前缀，live 只剩尾差——劈多少段都不重复。
        """
        t = (text or "").strip()
        if not t:
            return
        cur = self._live
        if bg is not None and self._live_bg is not None and bg != self._live_bg:
            # 新句开始：旧条目归位（投讫→滚动账；有剩→队尾 FIFO）
            if cur is not None:
                if self._strip(self._entry_pending(cur)):
                    self._done.append(cur)
                else:
                    self._book_append(cur)
            cur = None
            self._live = None
        if bg is not None:
            self._live_bg = bg
        if cur is None and bg is not None and self._is_delivered_interval(bg):
            # 已投区间的新识别（服务端修订 partial）：投出即终局 → 丢弃，
            # 不建活动句（否则后续同区间定稿会把改写内容当"新尾巴"投出去）
            logger.info(
                "[buf-trace] partial in=%r bg=%s -> interval-drop（已投区间重识别）",
                t[:24], bg,
            )
            return
        if cur is None:
            cur = _Entry(t, confirmed=False, bg=bg)
            self._live = cur
        elif bg is not None:
            cur.bg = bg
        ps, ts = self._strip(cur.delivered), self._strip(t)
        if ts == ps:
            cur.text = t
            br = "equal"
        elif ps and ts.startswith(ps):
            cur.text = t
            br = "tail"
        elif ps:
            # 同区间但已投前缀对不上=服务端改写。区间身份=同一句，投出即
            # 终局：改写内容不再投——text 钉在已投文本上（未投增量归零），
            # 之后到达的同区间定稿按「已完整投递」关闭零重投。
            br = "rewrite-keep-delivered"
        else:
            cur.text = t
            br = "reset"
        self._sync_live_view()
        logger.info(
            "[buf-trace] partial in=%r bg=%s -> %s live=%r done=%d",
            t[:24], bg, br, self._live_view[:24], len(self._done),
        )
        self._touch()

    def feed_sentence(self, text: str, bg: int | None = None,
                      ed: int | None = None) -> None:
        """definite（句级定稿全量）→ 区间对账后关闭/入队。

        对账顺序（2026-12-11 区间身份；投出即终局）：
          ① 区间重叠（已投滚动账）→ 整段丢弃（改写重发/跨连接重放）
          ② 活动条目：同起点（或本条无区间）→ 精确前缀对账
               - 未投过 → 整条确认入队
               - 已投完整 → 零重投关闭
               - 已投前缀 → 尾差留条目（FIFO 顺位不破）
               - 已投前缀被改写 → 已投区间不改写：按未投增量归位
          ③ 活动条目区间重叠但起点不同 → 丢弃
          ④ 本条无区间（本地/交棒路径）→ 活动句改写收编或新句入队
          ⑤ 都不匹配 → 新句入队
        """
        s = (text or "").strip()
        if not s:
            return
        ss = self._strip(s)
        cur = self._live
        br = ""
        # ① 已投区间重叠（2026-12-11 区间身份）：
        #    同起点 + 区间变长 + 精确前缀 → 只补未投尾差（唯一允许的延长）；
        #    其余重叠（改写/重发/重放）→ 整段丢弃（投出即终局）。
        hit = None
        if bg is not None:
            for e in reversed(self._delivered_book):
                if (e.bg is not None and e.bg == bg) or e.overlaps(bg, ed):
                    hit = e
                    break
        if hit is not None:
            _hit_s = self._strip(hit.text)
            if (hit.bg == bg and _hit_s and ss.startswith(_hit_s)
                    and (hit.ed is None or (ed is not None and ed > hit.ed))):
                extra = s[self._offset_of(s, len(_hit_s)):]
                if self._strip(extra):
                    self._done.append(_Entry(extra, confirmed=True, bg=bg, ed=ed))
                    if ed is not None and hit.ed is not None:
                        hit.ed = ed
                    self._touch()
                    logger.info(
                        "[buf-trace] definite in=%r -> book-tail-extra（同起点变长）",
                        s[:24],
                    )
                    return "book-tail-extra"
                self._touch()
                return "book-drop"
            logger.info(
                "[buf-trace] definite in=%r -> interval-drop（与已投区间重叠 "
                "bg=%s ed=%s book_bg=%s book_ed=%s）", s[:24], bg, ed, hit.bg, hit.ed,
            )
            self._close_live_if_covered(bg, ed)
            self._touch()
            return
        if cur is not None and cur.overlaps(bg, ed) and cur.bg != bg:
            # ③ 与活动句区间重叠但起点不同（ASR 重切/重发）：丢弃
            logger.info(
                "[buf-trace] definite in=%r -> interval-drop-active（bg=%s ed=%s "
                "live_bg=%s live_ed=%s）", s[:24], bg, ed, cur.bg, cur.ed,
            )
            self._touch()
            return
        if cur is not None:
            if bg is not None and cur.ed is not None and ed is not None \
                    and ed < cur.ed:
                # 区间回退（同起点但更短）：不覆盖已见内容
                ed = cur.ed
            ds = self._strip(cur.delivered)
            if not ds:
                if ss.startswith(self._strip(cur.text)):
                    cur.text = s
                    cur.confirmed = True
                    cur.bg = bg if bg is not None else cur.bg
                    cur.ed = ed if ed is not None else cur.ed
                    self._done.append(cur)
                    self._close_live()
                    br = "confirm-live"
                else:
                    # 与活动条目对不上：ASR 把活动句改写了（同区间）或新句。
                    # 同区间 → 改写收编；区间不同/无区间 → 新句入队。
                    if bg is not None and cur.bg is not None and bg != cur.bg:
                        self._done.append(cur) if self._strip(
                            self._entry_pending(cur)) else self._book_append(cur)
                        self._close_live()
                        self._done.append(_Entry(s, confirmed=True, bg=bg, ed=ed))
                        br = "enqueue-overlap-rewrite"
                    else:
                        cur.text = s
                        cur.confirmed = True
                        cur.bg = bg if bg is not None else cur.bg
                        cur.ed = ed if ed is not None else cur.ed
                        self._done.append(cur)
                        self._close_live()
                        br = "live-rewritten"
            elif ss == ds:
                # 活动句已完整投过：关闭零重投
                cur.text = s
                cur.confirmed = True
                cur.delivered = s
                cur.bg = bg if bg is not None else cur.bg
                cur.ed = ed if ed is not None else cur.ed
                self._book_append(cur)
                self._close_live()
                br = "definite-fully-delivered"
            elif ss.startswith(ds):
                # 活动句投过前缀：确认关闭，未投尾差留条目（FIFO 顺位不破）
                cur.text = s
                cur.confirmed = True
                cur.bg = bg if bg is not None else cur.bg
                cur.ed = ed if ed is not None else cur.ed
                self._done.append(cur)
                self._close_live()
                br = "tail-extra"
            elif bg is not None and cur.bg is not None and bg == cur.bg:
                # 同区间、已投前缀被服务端改写：投出即终局 → 整段丢弃
                if self._strip(self._entry_pending(cur)):
                    self._done.append(cur)
                else:
                    self._book_append(cur)
                self._close_live()
                br = "interval-rewrite-drop"
            else:
                # 不同区间/无区间：活动条目按未投增量归位；定稿走对账
                if self._strip(self._entry_pending(cur)):
                    self._done.append(cur)
                else:
                    self._book_append(cur)
                self._close_live()
                br = self._reconcile(s, ss, bg, ed)
        else:
            br = self._reconcile(s, ss, bg, ed)
        logger.info(
            "[buf-trace] definite in=%r bg=%s ed=%s -> %s queue=%r done=%d",
            s[:24], bg, ed, br, self.pending_preview()[-40:], len(self._done),
        )
        self._touch()

    def _close_live_if_covered(self, bg: int | None, ed: int | None) -> None:
        """被丢的定稿覆盖了活动句区间且活动句无未投内容 → 关闭（已投记账）。"""
        cur = self._live
        if cur is None or not cur.overlaps(bg, ed):
            return
        if self._strip(self._entry_pending(cur)):
            return   # 活动句还有未投内容：不许因别处的重放而丢
        self._book_append(cur)
        self._close_live()

    def _reconcile(self, s: str, ss: str, bg: int | None, ed: int | None) -> str:
        """definite 无活动条目可对：队内未确认条目的精确前缀 → 新句入队。"""
        # ② 区间切换遗留条目：definite 覆盖条目全文 → 归位确认
        for e in reversed(list(self._done)[-4:]):
            if e.confirmed:
                continue
            if ss.startswith(self._strip(e.text)):
                e.text = s
                e.confirmed = True
                e.bg = bg if bg is not None else e.bg
                e.ed = ed if ed is not None else e.ed
                return "confirm-pending"
            edel = self._strip(e.delivered)
            if edel and ss.startswith(edel):
                extra = s[self._offset_of(s, len(edel)):]
                e.text = s
                e.confirmed = True
                e.bg = bg if bg is not None else e.bg
                e.ed = ed if ed is not None else e.ed
                if self._strip(extra):
                    self._done.append(_Entry(extra, confirmed=True, bg=bg, ed=ed))
                    return "confirm-pending-tail"
                return "confirm-pending-fully-delivered"
        if bg is None and ed is None:
            # 无区间路径（本地/交棒唯一写者）：只做**全等**去重——同一条
            # 定稿重复到达（discard 后迟到/重放）不再投；不做前缀模糊
            # （「OK」与「OK，好的」是两句，前缀判据会误吞）。
            for e in reversed(self._delivered_book):
                if self._strip(e.delivered or e.text) == ss:
                    return "duplicate-drop"
        # ⑤ 真实新句入队
        self._done.append(_Entry(s, confirmed=True, bg=bg, ed=ed))
        return "enqueue"

    def _close_live(self) -> None:
        self._live = None
        self._live_view = ""
        self._live_bg = None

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
            self._live.delivered = self._live.text
            self._book_append(self._live)
        if n:
            logger.info("[buf-trace] discard cleared=%d done=0", n)
        self._close_live()
        self.first_pending_at = 0.0
