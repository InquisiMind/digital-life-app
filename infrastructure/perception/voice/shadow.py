"""B1 影子对账（2026-12-06 语音栈重构；临时模块，B6 随旧核心删除）。

现行"在播"判定 `_tts_echo_suspect` = 标记文件 ∨ 播放信号 2s 内 ∨ 下发 9s 内
∨ 壳队列播完点估算；而标记文件在合成入队时就被写下，不是出声时刻。
本模块不改变任何判定，只做两件事：

  1. 把发生的事实喂进 `VoiceFacts`（会话里的钩子每个只有一行）；
  2. 把现行"在播"近似与播放器上报的真实播放区间逐帧对账，回答——
     · 现行判定认为"在播"的时间里，有多少落在真实出声之外：出声之前
       （合成期）多少、出声之后（余晖）多少？另有多少真实出声被漏判？
     · 播放结束之后，回声残片的转写还会迟到多久？（决定余晖窗该多长）

只记日志，不参与任何判定。
"""
from __future__ import annotations

import logging
import time
from collections import deque
from typing import Callable

from infrastructure.perception.voice.facts import VoiceFacts

logger = logging.getLogger(__name__)

# 对账分桶（按墙钟秒累计）：
#   both          真实出声 ∧ 现行判在播
#   suspect_pre   未出声 ∧ 现行判在播，且本批下发后还没出过声（合成期）
#   suspect_post  未出声 ∧ 现行判在播，且已经播过（余晖 / 段间 / 漏报）
#   playing_only  真实出声 ∧ 现行判没在播（漏判：回声闸在此失明）
#   neither       都否
BUCKETS = ("both", "suspect_pre", "suspect_post", "playing_only", "neither")


def _percentile(sorted_values: list[float], q: float) -> float:
    idx = min(len(sorted_values) - 1, int(round(q * (len(sorted_values) - 1))))
    return sorted_values[idx]


class FactsShadow:
    """事实层影子：会话钩子的唯一门面——喂事实 + 播放对账。"""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.time,
        report_every_s: float = 60.0,
    ) -> None:
        self.facts = VoiceFacts(clock)
        self._clock = clock
        self._report_every_s = float(report_every_s)
        self._last_at = clock()
        self._last_report_at = self._last_at
        self._window_active = False      # 本报告窗内出现过出声或"判在播"
        self._playback_seen_since_sent = False
        self.seconds: dict[str, float] = {k: 0.0 for k in BUCKETS}
        self.marker_only_s = 0.0         # 标记文件说在播、播放器没出声
        self.marker_miss_s = 0.0         # 播放器在出声、标记文件说没在播
        self._echo_tails: deque[float] = deque(maxlen=400)
        self.echo_partial_playing = 0    # 出声期间到达的回声残片转写数
        self.non_echo_partial_playing = 0
        self._ever_playing = False

    # ── 会话钩子 ──────────────────────────────────────────────────────────

    def frame(self, nbytes: int, speech: bool | None,
              suspect: bool, marker: bool) -> None:
        """一帧 PCM 入环：记人声区间，并对账一次"在播"。

        suspect = 现行 `_tts_echo_suspect` 的结论；marker = 播放标记文件。
        """
        self.facts.ingest_frame(nbytes, speech)
        now = self._clock()
        dt = max(0.0, now - self._last_at)
        self._last_at = now
        playing = self.facts.playing
        if playing and suspect:
            key = "both"
        elif suspect:
            key = "suspect_post" if self._playback_seen_since_sent else "suspect_pre"
        elif playing:
            key = "playing_only"
        else:
            key = "neither"
        self.seconds[key] += dt
        if marker and not playing:
            self.marker_only_s += dt
        elif playing and not marker:
            self.marker_miss_s += dt
        if playing:
            self._ever_playing = True
        if playing or suspect:
            self._window_active = True
        if now - self._last_report_at >= self._report_every_s:
            self.report("periodic")

    def segment_sent(self, seq: int, text: str) -> None:
        self._playback_seen_since_sent = False
        self.facts.note_segment_sent(seq, text)

    def playback(self, started: bool) -> None:
        if started:
            self._playback_seen_since_sent = True
            self._ever_playing = True
            self._window_active = True
        self.facts.note_playback(started)

    def partial(self, text: str, is_echo: bool) -> None:
        """一条增量转写；is_echo = 现行文本回声判据的结论（调用方给出）。"""
        self.facts.note_partial(text)
        if not text:
            return
        if self.facts.playing:
            if is_echo:
                self.echo_partial_playing += 1
            else:
                self.non_echo_partial_playing += 1
        elif is_echo:
            ended = self.facts.last_playback_end_at
            if ended is not None:
                self._echo_tails.append(max(0.0, self._clock() - ended))

    def sentence(self, text: str, bg_ms: int = 0, ed_ms: int = 0) -> None:
        self.facts.note_sentence(text, bg_ms, ed_ms)

    # ── 对账输出 ──────────────────────────────────────────────────────────

    def tail_stats(self) -> dict[str, float | int | None]:
        """播放结束后迟到回声的分布（秒）。没有样本时各项为 None。"""
        vals = sorted(self._echo_tails)
        if not vals:
            return {"n": 0, "p50": None, "p90": None, "max": None}
        return {
            "n": len(vals),
            "p50": round(_percentile(vals, 0.5), 2),
            "p90": round(_percentile(vals, 0.9), 2),
            "max": round(vals[-1], 2),
        }

    def report(self, reason: str) -> dict[str, object] | None:
        """输出一条对账日志，并清空"本窗有过活动"标记。

        periodic 只在本窗出现过出声或"判在播"时输出（空闲会话不刷屏）；
        其他原因只要本会话播过就输出。累计秒数不清零（反映整个会话）。
        """
        if reason == "periodic" and not self._window_active:
            self._last_report_at = self._clock()
            return None
        if reason != "periodic" and not self._ever_playing:
            return None
        self._window_active = False
        self._last_report_at = self._clock()
        summary: dict[str, object] = {
            "reason": reason,
            **{k: round(v, 1) for k, v in self.seconds.items()},
            "marker_only_s": round(self.marker_only_s, 1),
            "marker_miss_s": round(self.marker_miss_s, 1),
            "echo_partial_playing": self.echo_partial_playing,
            "non_echo_partial_playing": self.non_echo_partial_playing,
            "echo_tail": self.tail_stats(),
        }
        logger.info("[voice-facts] playback-vs-suspect %s", summary)
        return summary
