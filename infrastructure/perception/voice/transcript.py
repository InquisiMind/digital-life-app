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
  4. 草稿让位（2026-12-12）：草稿是同一段话的假设，定稿是权威——起点落在
     定稿区间内的未确认草稿都归这份定稿：一个字没投过的让位（丢弃），
     投过前缀的按已投前缀对账。句子在途时云端会微调起点，旧草稿被「起点
     变了」当成另一句留队、新草稿占着活动位，定稿一到谁也对不上 → 一句投
     三份（12-12 17:43 实锤）。上一句的章迟到时排在下一句草稿前面，不把
     下一句的草稿压进队列（否则草稿和它的章各投一份）。

条目模型：definite（句级定稿全量）关闭条目（confirmed=True）；partial
（流级全量、句头起算）为活动条目（confirmed=False），未投视图 = text −
delivered；fragment 兜底投出后条目**保留为活动**（delivered 记账、不关闭）
——同句 partial 续流对齐已投前缀，live 只剩尾差（2026-11-06 三连劈句锁）。
区间起点变化（ASR 开新句）：旧条目按未投增量去向归位——投讫进滚动账、
有剩入队（FIFO 顺位），迟到 definite 对它做区间/前缀对账归位确认。

无区间路径（bg=None：本地 ASR / 待机交棒投递）：同一时刻唯一写者，没有
"另一份结果来对账"，退化为纯精确前缀（不猜相似度）。
"""
from __future__ import annotations

import copy
import logging
import time
from collections import deque
from collections.abc import Callable

logger = logging.getLogger(__name__)


class _Entry:
    """队列条目：一句转写（进行中或已定稿）+ 已投记账 + 音频区间身份。"""

    __slots__ = ("text", "confirmed", "delivered", "bg", "ed", "gen")

    def __init__(self, text: str, confirmed: bool,
                 bg: int | None = None, ed: int | None = None,
                 gen: int = 0) -> None:
        self.text = text            # 最新全文（partial=句头起算全量；definite=权威）
        self.confirmed = confirmed  # definite 关闭；partial 进行中
        self.delivered = ""         # 已投原文前缀（""=未投过）
        self.bg = bg                # 区间起点（环绝对字节；None=无区间路径）
        self.ed = ed                # 区间终点（环绝对字节）
        self.gen = gen              # 云端连接代（2026-12-23）：跨代坐标不通用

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
                 "_live_view", "_live_bg", "first_pending_at", "_muted",
                 "_mute_drop_ed", "_mute_drop_until", "_gen")

    def __init__(self) -> None:
        self._done: deque = deque()            # 待投条目（FIFO，consume 只从这弹）
        self._live: _Entry | None = None       # 活动句（partial 流写入目标）
        self._delivered_book: deque = deque()  # 已投条目滚动账（区间对账域）
        self._live_view: str = ""              # 活动句未投增量（视图缓存，见 live_delta）
        self._live_bg: int | None = None       # 活动句区间起点（无区间路径=None）
        self.first_pending_at: float = 0.0
        self._muted = False                    # 只读预演的副本：不留 [buf-trace] 痕
        self._mute_drop_ed: int | None = None  # 静音丢弃水位（arm_mute_discard）
        self._mute_drop_until = 0.0            # 水位窗口截止时刻
        self._gen = 0                          # 云端连接代（重连 +1）

    def set_generation(self, gen: int | None) -> None:
        """云端换了一条连接（内部重连/换对象）：坐标从 0 重算，旧账的区间不再
        可比。2026-12-23 zhp「我明显是新说的一句话，不可能会有坐标差」——跨代
        的两条即使坐标相同也绝不当成同一句。"""
        if gen is None or gen == self._gen:
            return
        self._gen = int(gen)
        logger.info("[buf-trace] generation -> %s（旧账区间自此不再参与重叠对账）", gen)

    # ── 基础 ────────────────────────────────────────────────────────────
    def _trace(self, msg: str, *args: object) -> None:
        """[buf-trace] 留痕。预演副本静音——预演不是真写入，不许留双份痕。"""
        if not self._muted:
            logger.info(msg, *args)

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

    # 两段话「像同一句」的线：服务端小改字/补标点的真实修订落在 0.8 以上
    # （2026-12-23 拿真机日志量过：哎→买 0.87、补两个字 0.92），完全另一段话
    # 在 0.3 以下。取 0.6 留足两侧余量。
    _SAME_UTTERANCE_RATIO = 0.6

    @classmethod
    def _same_utterance(cls, a: str, b: str) -> bool:
        """去标点后两段话有多像（0~1）——用来区分「同一句被服务端改写」和
        「根本是另一段话撞了坐标」。任一为空 → 不判（保守当不同）。"""
        import difflib

        if not a or not b:
            return False
        return difflib.SequenceMatcher(None, a, b).ratio() >= cls._SAME_UTTERANCE_RATIO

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
        if self._mute_drop_check(bg):
            self._trace(
                "[buf-trace] partial in=%r bg=%s -> mute-drop（静音前区间）",
                t, bg,
            )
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
            self._trace(
                "[buf-trace] partial in=%r bg=%s -> interval-drop（已投区间重识别）",
                t, bg,
            )
            return
        if cur is None:
            cur = _Entry(t, confirmed=False, bg=bg, gen=self._gen)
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
        self._trace(
            "[buf-trace] partial in=%r bg=%s -> %s live=%r done=%d",
            t[:24], bg, br, self._live_view[:24], len(self._done),
        )
        self._touch()

    def feed_sentence(self, text: str, bg: int | None = None,
                      ed: int | None = None) -> None:
        """definite（句级定稿全量）→ 区间对账后关闭/入队。

        对账顺序（2026-12-11 区间身份；投出即终局）：
          ① 区间重叠（已投滚动账）→ 整段丢弃（改写重发/跨连接重放）
          ② 定稿认领区间内起步的草稿（2026-12-12）：起点落在 [bg, ed) 的
             未确认草稿都是这段话的假设——一个字没投过的让位（丢弃），
             投过前缀的队内草稿留给 _reconcile 按已投前缀对账
          ③ 活动句起步在本条终点之后（上一句的章迟到、下一句已开口）→
             本条对账后排在活动句前面，活动句不动
          ④ 活动条目：同起点（或本条无区间）→ 精确前缀对账
               - 未投过 → 整条确认入队
               - 已投完整 → 零重投关闭
               - 已投前缀 → 尾差留条目（FIFO 顺位不破）
               - 已投前缀被改写 → 已投区间不改写：按未投增量归位
          ⑤ 活动句起步在本条之前（更早的话、没等到自己的章）→ 归位入队，
             本条排它后面
          ⑥ 本条无区间（本地/交棒路径）→ 活动句改写收编或新句入队
          ⑦ 都不匹配 → 新句入队
        """
        s = (text or "").strip()
        if not s:
            return
        if self._mute_drop_check(bg):
            self._trace(
                "[buf-trace] definite in=%r bg=%s ed=%s -> mute-drop（静音前区间）",
                s, bg, ed,
            )
            return
        ss = self._strip(s)
        # ② 定稿认领区间内起步的草稿（2026-12-12 17:43 一句投三份案）。
        #    草稿是同一段话的假设，定稿是这段话的权威。句子在途时云端会微调
        #    起点（实测挪 0.04~0.68 秒）：旧草稿被「起点变了」当成另一句留队，
        #    新草稿占着活动位；定稿按原起点一到，谁也对不上 → 草稿两份+定稿
        #    一起投。起点落在定稿区间 [bg, ed) 内的未确认草稿都归这份定稿：
        #    一个字没投过 → 让位（丢弃：不投、不入账，定稿就是它的成品）；
        #    投过前缀的留给下面的已投前缀对账（投出即终局）。
        if bg is not None and ed is not None:
            self._yield_covered_drafts(bg, ed)
        cur = self._live
        br = ""
        # ① 已投区间重叠（2026-12-11 区间身份）：
        #    同起点 + 区间变长 + 精确前缀 → 只补未投尾差（唯一允许的延长）；
        #    其余重叠（改写/重发/重放）→ 整段丢弃（投出即终局）。
        hit = None
        if bg is not None:
            for e in reversed(self._delivered_book):
                if getattr(e, "gen", 0) != self._gen:
                    continue          # 上一代连接的话：坐标不通用，永不判重复
                if (e.bg is not None and e.bg == bg) or e.overlaps(bg, ed):
                    hit = e
                    break
        if hit is not None:
            _hit_s = self._strip(hit.text)
            if (hit.bg == bg and _hit_s and ss.startswith(_hit_s)
                    and (hit.ed is None or (ed is not None and ed > hit.ed))):
                extra = s[self._offset_of(s, len(_hit_s)):]
                if self._strip(extra):
                    self._done.append(_Entry(extra, confirmed=True, bg=bg, ed=ed, gen=self._gen))
                    if ed is not None and hit.ed is not None:
                        hit.ed = ed
                    self._touch()
                    self._trace(
                        "[buf-trace] definite in=%r -> book-tail-extra（同起点变长）",
                        s,
                    )
                    return "book-tail-extra"
                self._touch()
                return "book-drop"
            # 坐标撞了、但文字是另一段话 → 不许当成重复丢掉（2026-12-23 zhp「它
            # 重复个毛啊，一点都没重复」）：坐标只用来「找对照」，是否重复由文字
            # 定。对照对象=所有与这条区间重叠的已投条目的并集（跨句修订重发的
            # 真实形状：一条定稿覆盖前面好几句，和并集高度相似 → 丢）；完全另一
            # 段话相似度很低 → 照常投。重连后云端坐标从 0 重算撞上旧账，就是靠
            # 这一条救回来。
            _cov = "".join(
                self._strip(e.text) for e in self._delivered_book
                if e.overlaps(bg, ed)
            )
            if not self._same_utterance(_cov or _hit_s, ss):
                self._trace(
                    "[buf-trace] definite in=%r -> interval-overlap-new（坐标撞了、"
                    "文字对不上，按新句投）bg=%s ed=%s book_bg=%s book_ed=%s 已投=%r",
                    s, bg, ed, hit.bg, hit.ed, hit.text,
                )
                self._done.append(_Entry(s, confirmed=True, bg=bg, ed=ed, gen=self._gen))
                self._touch()
                return "interval-overlap-new"
            self._trace(
                "[buf-trace] definite in=%r -> interval-drop（与已投区间重叠 "
                "bg=%s ed=%s book_bg=%s book_ed=%s）已投=%r", s, bg, ed, hit.bg, hit.ed, hit.text,
            )
            self._close_live_if_covered(bg, ed)
            self._touch()
            return
        if (cur is not None and bg is not None and ed is not None
                and cur.bg is not None and cur.bg >= ed):
            # ③ 活动句起步在本条终点之后：本条是更早的话（上一句的章迟到，
            #    下一句的草稿已经开口）。本条对账后排在活动句前面，活动句原样
            #    留着继续长——把它压进队列，下一句的草稿和它的章会各投一份。
            br = self._reconcile(s, ss, bg, ed) + "（章迟到，活动句不动）"
        elif cur is not None and cur.overlaps(bg, ed) and cur.bg != bg:
            # 与活动句区间重叠但起点不同（ASR 重切/重发）：丢弃
            self._trace(
                "[buf-trace] definite in=%r -> interval-drop-active（bg=%s ed=%s "
                "live_bg=%s live_ed=%s）活动句=%r", s, bg, ed, cur.bg, cur.ed, cur.text,
            )
            self._touch()
            return
        elif cur is not None:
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
                    # （区间不同=活动句起步更早、没等到自己的章：走到这里的
                    #   只剩这一种——区间内起步的已在上面让位，起步更晚的走③）
                    if bg is not None and cur.bg is not None and bg != cur.bg:
                        self._done.append(cur) if self._strip(
                            self._entry_pending(cur)) else self._book_append(cur)
                        self._close_live()
                        self._done.append(_Entry(s, confirmed=True, bg=bg, ed=ed, gen=self._gen))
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
        self._trace(
            "[buf-trace] definite in=%r bg=%s ed=%s -> %s queue=%r done=%d",
            s, bg, ed, br, self.pending_preview(), len(self._done),
        )
        self._touch()

    def _yield_covered_drafts(self, bg: int, ed: int) -> None:
        """定稿区间 [bg, ed) 内起步、一个字没投过的未确认草稿 → 让位（丢弃）。

        队内条目与活动句都算（活动句与定稿同起点的除外——那是同一条目的
        确认，走同起点对账，留痕不变）。投过前缀的不动：投出即终局，交给
        已投前缀对账。只留一行痕，带条数。
        """
        drop = [
            e for e in self._done
            if not e.confirmed and not self._strip(e.delivered)
            and getattr(e, "gen", 0) == self._gen
            and e.bg is not None and bg <= e.bg < ed
        ]
        cur = self._live
        live_drop = (
            cur is not None and cur.bg is not None and cur.bg != bg
            and bg <= cur.bg < ed and not self._strip(cur.delivered)
        )
        if not drop and not live_drop:
            return
        if drop:
            self._done = deque(e for e in self._done if all(e is not d for d in drop))
        if live_drop:
            self._close_live()
        self._trace("[buf-trace] definite 草稿让位 dropped=%d live=%s",
                    len(drop), bool(live_drop))

    # ── 只读预演（判定门的「这句你收不收」，2026-12-11）──────────────────
    # 发言权/打断/插话只认落到实处的队列：云端返回的那一条先在这里问一句
    # 「写进来队列的未投内容变不变」，变了才算对方有没投递的新话。判定在
    # 入口、入队在门链之后（被声纹/注意力门丢弃的不占队列），所以是预演：
    # 在副本上用同一个写入函数真写一遍——判定口径与入队口径是同一份代码，
    # 不另抄一套对账规则。预演与稍后的真写入之间队列可能被投递线程改动，
    # 但只会朝「更多内容已投出」变：预演说不收的，真写入添不出新内容。

    def _accepts(self, write: Callable[[UtteranceBuffer], object]) -> bool:
        try:
            probe = copy.deepcopy(self)
        except Exception:
            # 预演是旁观者，绝不许它炸成句链路：复制时队列正被投递线程改动
            # （容器迭代中变异）或队列日后添了复制不了的东西——这一条都按
            # 「收下」处理，判定门退回不预演的旧行为，宁可多判一条不漏判真话。
            logger.debug("buf probe copy failed → judged as accepted", exc_info=True)
            return True
        probe._muted = True
        before = probe.pending_preview()
        write(probe)
        return probe.pending_preview() != before

    def accepts_partial(self, text: str, bg: int | None = None) -> bool:
        """这条草稿写进来，队列的未投内容会不会变。

        不变=没给队列添任何没投递的字：已投区间的重识别、与已投内容全等、
        已投前缀对不上的服务端改写（text 钉在已投文本上）。"""
        return self._accepts(lambda probe: probe.feed_partial(text, bg=bg))

    def accepts_sentence(self, text: str, bg: int | None = None,
                         ed: int | None = None) -> bool:
        """这条定稿写进来，队列的未投内容会不会变。

        不变=重发/迟到/已投区间的重叠、活动句已完整投过、已投前缀被改写
        ——投出即终局，它们进不了队列，也就不该再算一次新发言。同起点变长
        的尾差、真新句照常算「收下」。"""
        return self._accepts(lambda probe: probe.feed_sentence(text, bg=bg, ed=ed))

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
                    self._done.append(_Entry(extra, confirmed=True, bg=bg, ed=ed, gen=self._gen))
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
        self._done.append(_Entry(s, confirmed=True, bg=bg, ed=ed, gen=self._gen))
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
        self._trace(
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
            self._trace("[buf-trace] discard cleared=%d done=0", n)
        self._close_live()
        self.first_pending_at = 0.0

    def pending_bg(self) -> int | None:
        """在等的这几句里最早一句的区间起点（环绝对字节）；无区间路径=None。

        给「投出去那一刻判是谁」切这段音频、认结果是不是同一句的（2026-12-23
        草稿路补声纹标注）：起点相同=同一段在等的话。
        """
        starts = [e.bg for e in self._done if e.bg is not None]
        if self._live is not None and self._live_bg is not None:
            starts.append(self._live_bg)
        return min(starts) if starts else None

    # ── 静音丢弃水位（2026-12-14 zhp 拍板：静音时在途半句直接丢弃）────────

    def arm_mute_discard(self, window_s: float = 20.0) -> int:
        """静音瞬间收口：记丢弃水位 + 清在途（不投递），返回清掉的条数。

        为什么是水位而不是会话标志：静音后仍投出的尾巴全是静音前已上行的
        音频（12-14 字节账实证），云端按自己的断句节奏把残段晚到 1~18s
        滴漏。账本本来就用环绝对字节记身份——静音时刻的流末端字节是一条
        天然分界线：窗口内 bg ≤ 水位=静音前区间，丢；bg > 水位=静音后新话
        （上行字节只增不回退），照常走且顺手摘除水位。先走 discard() 清
        在途（清而不投+滚动账记账=已投区间重识别/重叠对账天然弃掉），再由
        _mute_drop_check 接住对账盖不住的「全新区间」残片。窗口封两个尾险：
        静音中流 churn 重开导致字节零点漂移（新话 bg 变小被误判）、残留
        语义过期。无区间路径（bg=None）水位管不着——本地/交棒路径没有
        云端滴漏问题。
        """
        bounds = [b for e in (list(self._done) + list(self._delivered_book))
                  for b in (e.bg, e.ed) if b is not None]
        if self._live_bg is not None:
            bounds.append(self._live_bg)
        self._mute_drop_ed = max(bounds) if bounds else None
        self._mute_drop_until = time.time() + max(0.0, window_s)
        dropped = sum(1 for e in self._done
                      if self._strip(self._entry_pending(e)))
        if self._live is not None \
                and self._strip(self._entry_pending(self._live)):
            dropped += 1
        self.discard()
        self._trace("[buf-trace] mute-discard ARM ed=%s window=%.0fs cleared=%d",
                    self._mute_drop_ed, window_s, dropped)
        return dropped

    def _mute_drop_check(self, bg: int | None) -> bool:
        """喂入路径第一道闸：True=静音前区间，调用方丢弃。

        bg=None 不判（无区间路径）；窗口过了、或见到静音后新话（bg > 水位）
        都摘除水位——之后一切退化回现状，宁可漏丢不可错丢新话。
        """
        ed = self._mute_drop_ed
        if ed is None or bg is None:
            return False
        if time.time() > self._mute_drop_until:
            self._mute_drop_ed = None
            return False
        if bg > ed:
            self._mute_drop_ed = None
            return False
        return True
