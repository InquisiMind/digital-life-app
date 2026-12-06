"""语音事实层（2026-12-06 语音栈重构 B1）——只记不判。

一个语音会话一份 `VoiceFacts`。它只记录"发生了什么"，不回答"该怎么办"：
打断、插话失败、交付、云端流开合这些判定门只读这里，不再各自养时间锚
（此前每个补丁各加一个私有锚、各定一个窗口，同一个事实出现多套定义）。

时间轴
  位置（pos）：采集坐标——录音环的绝对字节位（16k/16bit 单声道 = 32 B/ms）。
    人声帧、转写区间天然落在这条轴上。播放器的播放起止上报与 PCM 走同一条
    WebSocket 且顺序保持，所以"收到上报时的环位"就是播放事件的位置。
  时刻（at）：墙钟秒，可注入（测试用假时钟）——只用于超时类窗口
    （"静默多久了""播完多久了"）。

边界：区间与文本记录都有界（环形 deque）。"已下发未开播的段"逐段记账
（队列被清空时整批销账），不用计数器相减推算——推算在停播后会留下永远
对不上的账。
"""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, replace
from typing import Callable

BYTES_PER_MS = 32  # 16000 Hz × 16 bit 单声道

# 回声比对的原文窗口：最近起播的这么多个段。转写比声音晚约 1s 到达，
# 一条回声可能跨段（上一段的尾巴 + 这一段的开头）。
STARTED_TEXT_SEGMENTS = 4


@dataclass(frozen=True)
class Span:
    """一段区间：起止的采集位置与对应时刻；end 为 None = 尚未结束。"""

    start_pos: int
    start_at: float
    end_pos: int | None = None
    end_at: float | None = None

    @property
    def open(self) -> bool:
        return self.end_pos is None

    def duration_ms(self) -> float:
        if self.end_pos is None:
            return 0.0
        return (self.end_pos - self.start_pos) / BYTES_PER_MS


@dataclass(frozen=True)
class SentSegment:
    """一段已下发给播放器的语音。"""

    seq: int
    text: str
    at: float
    pos: int
    duration_s: float


class VoiceFacts:
    """一个语音会话的事实记录。所有 note_* 只记录，不做任何判断。"""

    def __init__(
        self,
        clock: Callable[[], float] = time.time,
        *,
        max_spans: int = 4000,
        max_texts: int = 300,
        max_started: int = STARTED_TEXT_SEGMENTS,
    ) -> None:
        self._clock = clock
        self.pos = 0                      # 采集位置：最近一帧写完后的环绝对位
        self.voice: deque[Span] = deque(maxlen=max_spans)
        self.playback: deque[Span] = deque(maxlen=max_spans)
        self.sent: deque[SentSegment] = deque(maxlen=max_texts)
        self.partials: deque[tuple[float, str]] = deque(maxlen=max_texts)
        self.sentences: deque[tuple[float, str, int, int]] = deque(maxlen=max_texts)
        self.submissions: deque[tuple[float, str]] = deque(maxlen=max_texts)
        # 播放器按下发顺序起播：已下发未开播的段逐段排队，起播即出队
        self._unstarted: deque[SentSegment] = deque()
        self.started: deque[str] = deque(maxlen=max_started)   # 最近起播的段文本
        self._current: SentSegment | None = None               # 正在播的段
        self._voice_open: Span | None = None
        self._playback_open: Span | None = None
        self._last_playback_end_at: float | None = None
        self._last_voice_end_at: float | None = None
        self._last_transcript_at: float | None = None

    # ── 记录 ──────────────────────────────────────────────────────────────

    def ingest_frame(self, nbytes: int, speech: bool | None) -> None:
        """一帧 PCM 写入录音环，连同 VAD 对这一帧的判定。

        speech=True：人声帧开/续人声区间；False 或 None（VAD 不可用，无证据）：
        关闭进行中的人声区间。区间起止都落在帧边界上。
        """
        at = self._clock()
        if speech:
            if self._voice_open is None:
                self._voice_open = Span(self.pos, at)
                self.voice.append(self._voice_open)
        elif self._voice_open is not None:
            self._close(self._voice_open, self.voice)
            self._voice_open = None
            self._last_voice_end_at = at
        self.pos += max(0, int(nbytes))

    def note_playback(self, started: bool) -> Span | None:
        """播放器上报：一段语音开始出声 / 本段播完或被打断。

        起播 = 队首的未开播段出队（播放器按序播）；返回本次被关闭的播放
        区间（started=True 或没有进行中的区间时为 None）。上一次的结束
        上报丢失时（播放器中途换段），新开始先把旧区间按现在封口。
        """
        at = self._clock()
        if started:
            if self._playback_open is not None:
                self._seal(self._playback_open, self.playback, at)
            self._playback_open = Span(self.pos, at)
            self.playback.append(self._playback_open)
            self._current = self._unstarted.popleft() if self._unstarted else None
            if self._current is not None and self._current.text:
                self.started.append(self._current.text)
            return None
        if self._playback_open is None:
            return None
        closed = self._seal(self._playback_open, self.playback, at)
        self._playback_open = None
        self._current = None
        self._last_playback_end_at = at
        return closed

    def note_segment_sent(self, seq: int, text: str, duration_s: float = 0.0) -> None:
        """一段语音下发给播放器（排进待播队列）。"""
        seg = SentSegment(int(seq), (text or "").strip(), self._clock(), self.pos,
                          float(duration_s))
        self.sent.append(seg)
        self._unstarted.append(seg)

    def note_queue_cleared(self) -> None:
        """播放队列被清空（停播 / 打断 / 关闭）：未开播的段全部作废。"""
        self._unstarted.clear()

    def note_partial(self, text: str) -> None:
        """转写流吐出一条增量字幕（流级累积全量）。"""
        t = (text or "").strip()
        if t:
            self.partials.append((self._clock(), t))
            self._last_transcript_at = self._clock()

    def note_sentence(self, text: str, bg_ms: int = 0, ed_ms: int = 0) -> None:
        """转写流确认一句话（含流内起止毫秒）。"""
        t = (text or "").strip()
        if t:
            self.sentences.append((self._clock(), t, int(bg_ms), int(ed_ms)))
            self._last_transcript_at = self._clock()

    def note_submission(self, text: str) -> None:
        """一段对方的话成句提交（交给 agent）。"""
        self.submissions.append((self._clock(), (text or "").strip()))

    # ── 查询 ──────────────────────────────────────────────────────────────

    @property
    def playing(self) -> bool:
        """播放器此刻正在出声（以播放器上报为准）。"""
        return self._playback_open is not None

    @property
    def voice_active(self) -> bool:
        """VAD 此刻判为人声。"""
        return self._voice_open is not None

    @property
    def last_playback_end_at(self) -> float | None:
        return self._last_playback_end_at

    @property
    def current_segment(self) -> SentSegment | None:
        """播放器正在播的段（以起播上报为准；没在播 = None）。"""
        return self._current

    @property
    def pending_segments(self) -> int:
        """已下发但还没开播的段数。"""
        return len(self._unstarted)

    def since_playback_end(self) -> float | None:
        """最近一次播放结束至今的秒数。正在出声或本会话从未播过 = None。"""
        if self._playback_open is not None or self._last_playback_end_at is None:
            return None
        return max(0.0, self._clock() - self._last_playback_end_at)

    def since_voice_end(self) -> float | None:
        """最近一次人声结束至今的秒数。人声进行中或从未有过 = None。"""
        if self._voice_open is not None or self._last_voice_end_at is None:
            return None
        return max(0.0, self._clock() - self._last_voice_end_at)

    def since_transcript(self) -> float | None:
        """最近一条转写（增量或成句）到达至今的秒数。从未有过 = None。"""
        if self._last_transcript_at is None:
            return None
        return max(0.0, self._clock() - self._last_transcript_at)

    def played_text(self) -> str:
        """已起播的段的文本串联——扬声器收回来的只可能是这些话。

        还没出声的段不算（下发 ≠ 出声）；只留最近几段，早先播完的文字
        不会被当成回声的原文。
        """
        return "\n".join(self.started)

    def snapshot(self) -> dict[str, object]:
        """当前状态的紧凑投影（日志/调试用）。"""
        return {
            "pos_ms": self.pos // BYTES_PER_MS,
            "playing": self.playing,
            "voice_active": self.voice_active,
            "pending_segments": self.pending_segments,
            "since_playback_end": self.since_playback_end(),
            "since_voice_end": self.since_voice_end(),
            "since_transcript": self.since_transcript(),
        }

    # ── 内部 ──────────────────────────────────────────────────────────────

    def _seal(self, span: Span, store: deque[Span], at: float) -> Span:
        """把进行中的区间按给定时刻封口，并写回它所在的队列。"""
        closed = replace(span, end_pos=self.pos, end_at=at)
        if store and store[-1] is span:
            store[-1] = closed
        return closed

    def _close(self, span: Span, store: deque[Span]) -> Span:
        return self._seal(span, store, self._clock())
