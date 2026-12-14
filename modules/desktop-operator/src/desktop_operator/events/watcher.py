"""入站监听：隔一小会儿只读一次无障碍树，把变化收成事件。

只用无障碍树，不截图（不碰截图租约，一次 20~80 毫秒，没有副作用）。两类变化：

- 某一行的未读数增加了，或者一个原来不在可见列表里的行浮上来了 → 这个会话来了新消息。
  事件带发送者和开头一段。连续的变化合并 debounce_s 秒再发，免得连着几条拆成好几个事件。
  未读减少是有人把它读了；只有时间变了不算；预览变了但未读没增加，多半是你自己在别的设备上回了话。都不算。
- 当前打开的会话（而且在事件白名单里）的气泡列表尾巴上多了几条 → 带全文的事件。
  新消息来了列表不滚动，只在尾巴上加，所以拿上一轮的尾巴去对新一轮的开头，对上了才报，对不上就重新立基线。

「这条字是谁的」和「这条字是不是新来的」分开判。谁的是台账问题（SentLedger，按会话
记我们发过的每条字，无时间窗）：自家刚发的会改预览、也会出现在气泡列表里，查到台账
就不当入站；盲区（窗口被盖住/锁屏）会跨过自家发送，行状态停在发送之前，恢复可读的
第一拍会把自家旧消息当新动静——按时间过期的短窗拦不住（12-11 实证：02:47 自家测试
消息，10:25 被当 preview 叫醒了 agent）。是不是新的归结构信号（角标增量、气泡尾巴、
时间列），台账不掺和：收到的消息不按"见过就不报"去重，同文发两遍会吞掉真的第二条。
新消息会让会话浮到列表顶部，所以只盯可见的这几行就够，不用滚动列表。
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from desktop_operator.config import EventPolicy
from desktop_operator.events.inbox import MESSAGE, PREVIEW, InboundEvent, Inbox
from desktop_operator.events.ledger import SentLedger
from wechat_perception.objc_pool import autorelease

logger = logging.getLogger(__name__)

SENDER_RE = re.compile(r"^\s*(.+?)\s*[:：]\s*(.*)$", re.S)
URL_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://")
BASELINE_MAX_AGE_S = 86400.0
"""消息基线最多接续一天。超过就当全新开始：多天前的尾巴接着比，会把几天前的旧消息当新报。"""


def _load_baseline(path: Path | None) -> tuple[str | None, list[str]]:
    """换防接续：上次看到的打开会话和它的消息尾巴。进程重启不当这些没发生过——
    盲区（窗口不可见）或换防期间到的消息，眼睛一恢复才能被认出来，而不是被当成基线吞掉。"""
    if path is None:
        return None, []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if time.time() - float(data.get("saved_at") or 0) > BASELINE_MAX_AGE_S:
            return None, []
        chat = str(data.get("chat") or "") or None
        texts = [str(t) for t in (data.get("texts") or [])]
        return chat, texts
    except (OSError, ValueError, TypeError):
        return None, []


_UI_BADGES = ("微信电脑版", "微信手机版")


def _badge_noise(text: str) -> bool:
    """文件卡片上的客户端徽标（「•微信电脑版」）被 OCR 成文字气泡——不是消息
    （12-10 深夜：FTZ 里反复叫醒小满的就是它，role 识别不出 + 宁滥勿缺放行 +
    每帧抖出变体被基线比对当成新消息）。去掉装饰符后整串等于徽标才算，
    正常聊天里提到这几个字的真消息不受影响。"""
    stripped = re.sub(r"[•·.。:：,，、|\r\n\s]+", "", text or "")
    return stripped in _UI_BADGES


def _time_like(text: str) -> bool:
    """像不像一个"最新消息时间"：HH:MM、昨天/前天、周X/星期X。挡识别噪声用。"""
    if not text:
        return False
    if re.fullmatch(r"\d{1,2}:\d{2}", text):
        return True
    return text in ("昨天", "前天") or text.startswith(("星期", "周"))


def _time_forward(old: str, new: str) -> bool:
    """时间列是否前进：前进了就是这条会话有了新动静。

    HH:MM 必须变晚；昨天/星期X/空 进到 HH:MM 是"今天来了消息"；HH:MM 退到昨天
    是午夜翻日，往回走是识别抖动，都不算。"""
    if not _time_like(new) or old == new:
        return False
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", new)
    if match is None:
        return False  # 新时间是"昨天"类：从 HH:MM 退回去只可能是翻日
    new_t = (int(match.group(1)), int(match.group(2)))
    old_match = re.fullmatch(r"(\d{1,2}):(\d{2})", old or "")
    if old_match is None:
        return True
    return new_t > (int(old_match.group(1)), int(old_match.group(2)))


def split_sender(preview: str) -> tuple[str, str]:
    """把群消息的预览"发送者昵称： 内容"拆成 (发送者, 内容)。

    私聊的预览没有发送者前缀，内容里带冒号就会被拆错，所以调用方要同时留着原文（事件里的 preview）。
    整条是个链接的不拆：那个冒号是协议头里的。
    """
    text = (preview or "").strip()
    match = SENDER_RE.match(text)
    if not match or URL_RE.match(text):
        return "", text
    sender = match.group(1).strip()
    if not sender or len(sender) > 40:
        return "", text
    return sender, match.group(2).strip()


@dataclass(frozen=True)
class Poll:
    """一次读到的东西。"""

    rows: list[dict[str, Any]]
    chat: str | None = None
    messages: list[dict[str, Any]] = field(default_factory=list)
    blocked: bool = False


@dataclass
class _Pending:
    chat: str
    unread: int
    delta: int
    preview: str
    time_text: str
    last_ts: float
    texts: list[str] = field(default_factory=list)   # 打开会话那条路读到的消息全文；发事件时优先带全文
    role: str | None = None


def fresh_tail(previous: list[str], current: list[str]) -> int:
    """当前列表的开头有几条接得上上一轮的结尾（开头被挤掉的忽略）。0 表示对不上。"""
    for k in range(min(len(previous), len(current)), 0, -1):
        if current[:k] == previous[len(previous) - k:]:
            return k
    return 0


class SessionWatcher:
    """轮询线程。tick() 是一步，run() 是循环；测试里只调 tick()。"""

    def __init__(self, source: Callable[[], Poll | None], inbox: Inbox, *, policy: EventPolicy,
                 allowed: Callable[[str], bool], on_emit: Callable[[InboundEvent], None] | None = None,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
                 guard: Any = None, after_tick: Callable[[], None] | None = None,
                 interval: Callable[[], float] | None = None,
                 baseline_path: Path | None = None,
                 ledger: SentLedger | None = None) -> None:
        self._source = source
        self._interval = interval
        self._guard = guard if guard is not None else nullcontext()
        self._after_tick = after_tick
        self.inbox = inbox
        self.policy = policy
        self._allowed = allowed
        self._on_emit = on_emit
        self._clock = clock
        self._sleep = sleep
        self._rows: dict[str, tuple[int, str, str]] = {}
        self._pending: dict[str, _Pending] = {}
        self._emitted: dict[str, list[str]] = {}
        self._baseline_path = baseline_path
        self._last_chat, self._last_messages = _load_baseline(baseline_path)
        self._ledger = ledger if ledger is not None else SentLedger(None)
        self._primed = False
        self._step: list[InboundEvent] | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.stats = {"ticks": 0, "errors": 0, "ignored_chats": 0, "self_filtered": 0, "resets": 0, "emitted": 0}

    # ---- 台账（自家发送） --------------------------------------------------------------------

    def note_sent(self, chat: str, text: str) -> None:
        """记下我们自己发的一条。台账按会话记发过的每条字，没有时间窗：这个会话里
        同样的字从此都不算入站，盲区（窗口被盖住/锁屏）跨多久都认得——旧发件箱按
        时间过期，窗比盲区短就拦不住（12-11 实证：隔夜 7.6 小时自家消息被当 preview
        叫醒了 agent）。落盘见 SentLedger：服务重拉不丢（12-10 T4 实证的另一半）。"""
        self._ledger.add(chat, text)

    def _is_own(self, chat: str, text: str) -> bool:
        """这段字是这个会话里我们发过的吗。比对规则在 ledger.texts_match。"""
        return self._ledger.has(chat, text)

    # ---- 基线 ------------------------------------------------------------------------------

    def _set_baseline(self, chat: str | None, texts: list[str]) -> None:
        self._last_chat, self._last_messages = chat, texts
        if self._baseline_path is None:
            return
        try:
            self._baseline_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._baseline_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps({"chat": chat, "texts": texts, "saved_at": time.time()},
                                      ensure_ascii=False) + "\n", encoding="utf-8")
            tmp.replace(self._baseline_path)
        except OSError:
            logger.warning("记不下消息基线：%s", self._baseline_path, exc_info=True)

    # ---- 一步 ------------------------------------------------------------------------------

    def tick(self) -> list[InboundEvent]:
        """读一次，返回这一步里发出的事件（气泡的和过了去抖窗口的预览的，按先后）。"""
        out: list[InboundEvent] = []
        self._step = out
        try:
            poll = self._source()
            self.stats["ticks"] += 1
            if poll is not None:
                self._track_rows(poll.rows)          # 行在列表面板里，遮挡不影响
                if poll.blocked:
                    self.stats["blocked_skips"] += 1  # 聊天侧被内嵌面板盖住：消息混着面板文字，基线也不许动
                else:
                    self._track_messages(poll.chat, poll.messages)
            else:
                self.stats["errors"] += 1
            self._flush()
        finally:
            self._step = None
        return out

    def _track_rows(self, rows: list[dict[str, Any]]) -> None:
        if not rows and self._rows:
            return  # 读空了一次（窗口切换到一半、被遮住）：不动基线，不然回来时会把已有的未读全报一遍
        now = self._clock()
        for row in rows:
            name = str(row.get("name") or "")
            unread, preview, time_text = int(row.get("unread") or 0), str(row.get("preview") or ""), str(row.get("time_text") or "")
            key = (unread, preview, time_text)
            previous = self._rows.get(name)
            self._rows[name] = key
            if previous is None:
                delta = unread if self._primed else 0  # 第一次读到的样子是基线
                time_forward = False
            else:
                if previous == key:
                    continue
                delta = unread - previous[0]
                time_forward = _time_forward(previous[2], time_text)
            # 角标没涨也可能来了新消息：手机上正开着这个会话发消息时，已读同步会把角标
            # 清在出生之前。判据落在时间列上——它短、稳、有方向：HH:MM 变晚、或
            # 昨天/星期X 进到今天，都是真动静；HH:MM 变昨天是午夜翻日，不算。预览列
            # 不参与判据：行的预览会从邻行错拿（带内取最长），拿不准就不拿它当门。
            if delta <= 0 and not time_forward:
                continue
            sender, snippet = split_sender(preview)
            if delta <= 0 and sender == "我":
                continue
            if delta <= 0 and preview and sum(1 for r in rows if str(r.get("preview") or "") == preview) > 1:
                continue  # 同一拍里两行带着同一条预览：邻行渗漏（列表移位错位），不是本行的动静
            if not self._allowed(name):
                self.stats["ignored_chats"] += 1
                continue
            # 自己消息的行预览不一定带「我：」（FTZ 实测不带），split_sender 剁开的碎尾巴
            # 对不上原文；整段原始预览也送进台账比对一遍（12-09 seq123-125 三条全从这漏）。
            # 台账说发过就是自家回声，角标涨也不放行——群里自己发的也可能计数（12-09 实测）。
            # 行路宁可漏一次同文真消息（气泡路 left 会兜住），不可把自家回声广播给所有 agent。
            if self._is_own(name, snippet) or self._is_own(name, preview):
                self.stats["self_filtered"] += 1
                continue
            if _badge_noise(snippet) or _badge_noise(preview):
                self.stats["badge_filtered"] = self.stats.get("badge_filtered", 0) + 1
                continue
            pending = self._pending.get(name)
            if pending is None:
                self._pending[name] = _Pending(chat=name, unread=unread, delta=max(delta, 0), preview=preview, time_text=time_text, last_ts=now)
            else:
                pending.unread, pending.preview, pending.time_text, pending.last_ts = unread, preview, time_text, now
                pending.delta += max(delta, 0)
        self._primed = True

    def _track_messages(self, chat: str | None, messages: list[dict[str, Any]]) -> None:
        current = [str(m.get("text") or "") for m in messages]
        if chat != self._last_chat:
            self._set_baseline(chat, current)
            return
        if current == self._last_messages or not current:
            return  # 没变；或者这一次读空了，不动基线
        prev = self._last_messages
        kept = fresh_tail(prev, current)
        self._set_baseline(chat, current)
        fresh: list[dict[str, Any]] = []
        if kept == 0:
            self.stats["resets"] += 1  # 尾巴对不上（滚动、重载、CV 识别噪声）：先当基线重建
            # CV 档的本机识别每帧有字符级噪声，长尾巴精确对不上是常态。退一步只认
            # "最后一条真消息是全新内容"：模糊比对上一轮、滚动翻出来的旧消息不报。
            if not prev:
                return  # 没有基线（刚切会话、读过空的）不推断新消息，历史不许从这条路漏进来
            last = next((m for m in reversed(messages) if m.get("kind") in ("text", "media")), None)
            if last is None or chat is None or not self._allowed(chat):
                return
            text = str(last.get("text") or "")
            if not text or _fuzzy_in(text, prev) or _fuzzy_in(text, self._emitted.get(chat, [])):
                return  # 对不上上一帧多半是 OCR 噪声（12-14 双报实证：同一条 307 字长文
                #          隔 10 秒又出树一遍）——报过的（本会话最近 8 条出树文本）不再报，
                #          和台账同一个无时间窗的身份逻辑
            fresh = [last]
        else:
            fresh = messages[kept:]
        if chat is None or not self._allowed(chat):
            return
        texts: list[str] = []
        role = None
        time_text = ""
        for message in fresh:
            if message.get("kind") not in ("text", "media"):
                continue
            text = str(message.get("text") or "")
            if message.get("kind") == "text" and not text:
                continue  # 文字类的空行是识别噪声；media 空文本是张图，要报
            if len(text) <= 10 and _time_like(text):
                continue  # 时间分隔条被分类成文本气泡（16:09 那次）：纯时间串永远不是消息
            if _badge_noise(text):
                self.stats["badge_filtered"] = self.stats.get("badge_filtered", 0) + 1
                continue  # 文件卡片的客户端徽标（「•微信电脑版」），OCR 抖出的变体也不是消息
            # 台账说发过 + 不是明确的对方（right 或判不出）= 自家气泡的回声；明确是 left
            # 就是别人发了同样的话，照报（台账只答"是谁的"，不吞别人的字）
            if self._is_own(chat, text) and message.get("role") != "left":
                self.stats["self_filtered"] += 1
                continue
            # 监控要的是别人的消息：本账号发的（right，任何来源——人手打、手机、
            # 小满、其他设备）一律不叫醒。曾给 FTS 留过「测试通道」例外（人手打的字
            # 照常叫醒），12-14 实证它是持续的噪声源：自己发的三条长文被当事件重复
            # 推给 agent。识别不出的（role=None）宁滥勿缺，照报。
            if message.get("role") == "right":
                self.stats["own_bubble_filtered"] = self.stats.get("own_bubble_filtered", 0) + 1
                continue
            texts.append(text)
            role = message.get("role")
            time_text = str(message.get("time_text") or "")
        if not texts:
            return
        # 出口归一：和行路径进同一个去抖队列，每个会话每个静默窗口只出一条事件
        pending = self._pending.get(chat)
        if pending is None:
            self._pending[chat] = _Pending(chat=chat, unread=0, delta=0, preview="", time_text=time_text,
                                           last_ts=self._clock(), texts=texts, role=role)
        else:
            pending.texts = (pending.texts + texts)[-8:]
            pending.role = role or pending.role
            if time_text:
                pending.time_text = time_text
            pending.last_ts = self._clock()

    def _flush(self) -> None:
        """去抖窗口里没有再变化的会话，把攒下的事件发出去。

        两条感知路（行、打开会话的消息）在这里汇成一条：同一会话同一静默窗口只出
        一条事件，读到消息全文就发 message（行信息捎带上），只有行变化就发 preview。
        """
        now = self._clock()
        for name in [n for n, p in self._pending.items() if now - p.last_ts >= self.policy.debounce_s]:
            pending = self._pending.pop(name)
            if pending.texts:
                seen = self._emitted.setdefault(pending.chat, [])
                seen.extend(pending.texts)
                self._emitted[pending.chat] = seen[-8:]
                self._emit(MESSAGE, chat=pending.chat, text="\n".join(pending.texts), role=pending.role,
                           time_text=pending.time_text, preview=pending.texts[-1],
                           unread=pending.unread, unread_delta=pending.delta)
            else:
                sender, snippet = split_sender(pending.preview)
                self._emit(PREVIEW, chat=pending.chat, unread=pending.unread, unread_delta=pending.delta,
                           sender=sender, text=snippet, time_text=pending.time_text, preview=pending.preview)

    def _emit(self, kind: str, **fields: Any) -> InboundEvent:
        event = self.inbox.append(kind=kind, **fields)
        self.stats["emitted"] += 1
        if self._step is not None:
            self._step.append(event)
        if self._on_emit is not None:
            self._on_emit(event)
        return event

    # ---- 循环 ------------------------------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self.run, name="wechat-watcher", daemon=True)
        self._thread.start()

    def run(self) -> None:
        while not self._stop.is_set():
            started = self._clock()
            entered = False
            try:
                # 每轮一个 ObjC 自动释放池：监听线程长活，pyobjc 对象（CGImage/
                # Vision 请求）没有池就压到线程结束才放，footprint 一路涨
                # （12-10 事故：0.5s 一轮，10 分钟 2.9GB）。池和操作锁在同一层。
                if not self._enter_guard():
                    break  # 等锁期间被要求停：这一轮不读，直接收摊
                entered = True
                with autorelease():
                    self.tick()
                    if self._after_tick is not None:
                        self._after_tick()
            except Exception:  # noqa: BLE001 - 监听不能因为一次读失败就死
                self.stats["errors"] += 1
            finally:
                if entered:
                    self._leave_guard()
            elapsed = self._clock() - started
            pause = self._interval() if self._interval is not None else self.policy.poll_interval_s
            self._stop.wait(max(0.05, pause - elapsed))

    def _enter_guard(self) -> bool:
        """拿操作锁，等锁期间可以被 stop 打断：每 50ms 看一次停止旗。

        一次发送可能占着这把锁十几秒；停监控不该陪着等（12-11：monitor_off 实测被
        拖到 3 秒，正是 stop() join 上限）。等不到锁就不读这一轮——下一轮会再来。
        """
        acquire = getattr(self._guard, "acquire", None)
        if acquire is None:  # 不是锁（nullcontext 之类）：没有可等的东西
            return True
        while not self._stop.is_set():
            if acquire(timeout=0.05):
                return True
        return False

    def _leave_guard(self) -> None:
        release = getattr(self._guard, "release", None)
        if release is not None:
            release()

    def stop(self, *, timeout_s: float = 3.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout_s)
            self._thread = None

_NOISE = str.maketrans("", "", " \t\n·.,，。:：;；!！?？()（）\'""\'』」【】[]、")


def _fuzzy_same(a: str, b: str) -> bool:
    """CV 识别的字符级噪声容差：大小写、空白、标点先抹掉再比（12-14 实证噪声形态
    就是这些——Codex 读成 Cadex/Coslex、aihubmix 读成 aihuomix、点号逗号乱插），
    长度门放宽到 15%、序列相似度 0.85：长气泡每帧的行切分和边缘杂字都在抖。"""
    import difflib

    a, b = a.translate(_NOISE).casefold(), b.translate(_NOISE).casefold()
    if not a or not b:
        return a == b
    if abs(len(a) - len(b)) > max(2, max(len(a), len(b)) // 7):
        return False
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.85


def _fuzzy_in(text: str, texts: list[str]) -> bool:
    return any(_fuzzy_same(text, t) for t in texts)
