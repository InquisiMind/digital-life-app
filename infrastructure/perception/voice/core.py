"""语音核心（2026-12-06 语音栈重构 B3）——每个语音会话一个。

事实层与发言权共用一把锁：每道判定门读到的"事实 + 发言权"都是同一瞬间
的快照，不存在"读事实的时候发言权刚换人"的缝。本模块只出判决，不做任何
动作——停播、下发、记账都在会话适配器（web_voice），按判决执行。

会话适配器的接线点，一处一行：
  frame            一帧 PCM 入环（含 VAD 判定）
  segment_sent     一段语音下发给播放器
  playback         播放器上报起播 / 播完
  transcript       转写到达（增量 partial 或成句）
  other_done       对方的话出队
  note_submission  对方的话落库
  agent_voided     播放被停 / 队列被清
  speak_decision / wait_for_other    插话失败门（一段语音要起播那一刻）
  stream_decision  云端流开合

参数只有一份（CoreParams，取值来自 voice/settings），改参数 = configure。
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, replace
from typing import Callable

from infrastructure.perception.voice import keywords, settings
from infrastructure.perception.voice.facts import VoiceFacts
from infrastructure.perception.voice.floor import Floor, FloorParams, Handover, Holder, qualifies
from infrastructure.perception.voice.gates import echo, interrupt, speak, stream


@dataclass(frozen=True)
class CoreParams:
    min_chars: int = settings.FLOOR_MIN_CHARS
    keywords: tuple[str, ...] = ()
    barge_in: bool = True
    echo_tail_s: float = settings.ECHO_TAIL_S
    play_wait_s: float = settings.PLAY_WAIT_S
    heard_grace_s: float = settings.HEARD_GRACE_S
    stale_s: float = settings.FLOOR_STALE_S
    stream_idle_s: float = settings.STREAM_IDLE_CLOSE_S


@dataclass(frozen=True)
class TranscriptVerdict:
    """一条转写的判决。回声既不算发言权也不交付。"""

    echo: bool
    took_floor: bool          # 这次转写让对方拿到了发言权
    interrupt: bool           # 该执行打断动作
    reason: str
    handover: Handover | None


@dataclass(frozen=True)
class PlayResult:
    blocked: bool             # 这次起播被挡（发言权在对方）
    handover: Handover | None


class VoiceCore:
    """事实 + 发言权 + 判决。所有方法线程安全。"""

    def __init__(self, params: CoreParams | None = None, *,
                 clock: Callable[[], float] = time.time) -> None:
        self.params = params or CoreParams()
        self.facts = VoiceFacts(clock)
        self.floor = Floor()
        self._clock = clock
        self._lock = threading.RLock()
        self._changed = threading.Condition(self._lock)   # 发言权换人时唤醒等待者
        self.blocked_starts = 0       # 起播被挡的次数
        self.quiet_releases = 0       # 话轮超时被收回的次数（异常路径计数）

    def __repr__(self) -> str:  # 调试/日志
        with self._lock:
            return (f"VoiceCore({self.floor.holder.value}, playing={self.facts.playing}, "
                    f"pending={self.facts.pending_segments})")

    def configure(self, **changes: object) -> None:
        with self._lock:
            self.params = replace(self.params, **changes)
            self._changed.notify_all()

    # ── 发生的事 ──────────────────────────────────────────────────────────

    def frame(self, nbytes: int, speech: bool | None) -> Handover | None:
        """一帧 PCM 入环；顺带看对方的话轮是不是迟迟不出队。"""
        with self._lock:
            self.facts.ingest_frame(nbytes, speech)
            if self.floor.holder is Holder.OTHER:
                h = self.floor.other_went_quiet(
                    at=self._clock(), voice_active=self.facts.voice_active,
                    quiet_s=self._quiet_s(), stale_s=self.params.stale_s,
                )
                if h is not None:
                    self.quiet_releases += 1
                    self._changed.notify_all()
                return h
            return None

    def segment_sent(self, seq: int, text: str) -> None:
        with self._lock:
            self.facts.note_segment_sent(seq, text)

    def playback(self, started: bool) -> PlayResult:
        """播放器上报起播 / 播完。blocked = 起播被挡（调用方立即停播）。"""
        with self._lock:
            at = self._clock()
            if not started:
                self.facts.note_playback(False)
                return PlayResult(False, self.floor.agent_segment_ended(
                    at=at, has_pending=self.facts.pending_segments > 0,
                ))
            blocked = self.floor.holder is Holder.OTHER
            self.facts.note_playback(True)
            if blocked:
                # 这一段刚出声就被停：区间当场封口，发言权不动（在对方手里）
                self.facts.note_playback(False)
                self.blocked_starts += 1
                return PlayResult(True, None)
            seg = self.facts.current_segment
            return PlayResult(False, self.floor.agent_started(at=at, text=seg.text if seg else ""))

    def transcript(self, text: str, *, final: bool, other_allowed: bool = True) -> TranscriptVerdict:
        """一条转写到达。final=True 成句，False 增量字幕。

        other_allowed=False：说话人没有打断资格（声纹明确不是关注的人）
        ——转写照记，但不改变发言权。
        """
        with self._lock:
            t = (text or "").strip()
            is_echo = echo.is_echo(
                t, self.facts.played_text(),
                playing=self.facts.playing,
                since_playback_end=self.facts.since_playback_end(),
                tail_s=self.params.echo_tail_s,
            )
            if final:
                self.facts.note_sentence(text)
            else:
                self.facts.note_partial(text)
            handover = None
            stop_command = bool(t) and keywords.is_stop_command(t)
            if (
                t and not is_echo and other_allowed
                and qualifies(t, FloorParams(self.params.min_chars, self.params.keywords))
                # 打断总开关只管"出字抢话"；喊停指令零门槛，不受它管
                and (self.params.barge_in or stop_command
                     or self.floor.holder is not Holder.AGENT)
            ):
                handover = self.floor.other_spoke(t, at=self._clock())
            if handover is not None:
                self._changed.notify_all()
            verdict = interrupt.decide(
                t, floor_taken=handover is not None,
                from_agent=handover is not None and handover.prev is Holder.AGENT,
            )
            return TranscriptVerdict(
                echo=is_echo, took_floor=handover is not None,
                interrupt=verdict.interrupt, reason=verdict.reason, handover=handover,
            )

    def other_done(self) -> Handover | None:
        """对方的话出队：发言权归还。"""
        with self._lock:
            h = self.floor.other_done(at=self._clock())
            if h is not None:
                self._changed.notify_all()
            return h

    def note_submission(self, text: str) -> None:
        with self._lock:
            self.facts.note_submission(text)

    def agent_voided(self) -> Handover | None:
        """播放被停 / 队列被清：未开播的段作废，小满的发言权收回。"""
        with self._lock:
            self.facts.note_queue_cleared()
            return self.floor.agent_voided(at=self._clock())

    # ── 判决 ──────────────────────────────────────────────────────────────

    @property
    def holder(self) -> Holder:
        with self._lock:
            return self.floor.holder

    @property
    def agent_busy(self) -> bool:
        """小满的回复进行中：有待播或在播的段，或小满正拿着发言权。"""
        with self._lock:
            return (self.floor.holder is Holder.AGENT
                    or self.facts.pending_segments > 0)

    def speak_decision(self) -> speak.Decision:
        """插话失败门：这段语音现在播不播。"""
        with self._lock:
            return speak.decide(
                holder=self.floor.holder,
                voice_active=self.facts.voice_active,
                since_voice_end=self.facts.since_voice_end(),
                wait_s=self.params.play_wait_s,
                heard_grace_s=self.params.heard_grace_s,
            )

    def wait_for_other(self, timeout_s: float) -> bool:
        """起播等待：最多等 timeout_s 秒，看对方会不会拿到发言权。

        返回此刻发言权是否在对方手里。等待用单调钟，不受墙钟调整影响。
        """
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        with self._changed:
            while self.floor.holder is not Holder.OTHER:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._changed.wait(remaining)
            return True

    def stream_decision(self) -> stream.Verdict:
        """云端流开合门：现在能不能关流。"""
        with self._lock:
            return stream.decide(
                agent_busy=self.agent_busy,
                voice_active=self.facts.voice_active,
                since_voice_end=self.facts.since_voice_end(),
                since_transcript=self.facts.since_transcript(),
                idle_s=self.params.stream_idle_s,
            )

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            return {
                "holder": self.floor.holder.value,
                "floor_text": self.floor.current_text[:24],
                **self.facts.snapshot(),
                "blocked_starts": self.blocked_starts,
                "quiet_releases": self.quiet_releases,
            }

    # ── 内部 ──────────────────────────────────────────────────────────────

    def _quiet_s(self) -> float:
        """对方安静了多久：距最近一次人声结束与最近一条转写的较小值。"""
        quiet = float("inf")
        since_voice = self.facts.since_voice_end()
        if since_voice is not None:
            quiet = min(quiet, since_voice)
        since_text = self.facts.since_transcript()
        if since_text is not None:
            quiet = min(quiet, since_text)
        return quiet
