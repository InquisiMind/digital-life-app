"""影子对账（2026-12-06 语音栈重构；临时模块，B6 随旧核心删除）。

只记日志，不参与任何判定。两本账：

一、播放对账（B1）
  现行"在播"判定 `_tts_echo_suspect` = 标记文件 ∨ 播放信号 2s 内 ∨ 下发 9s 内
  ∨ 壳队列播完点估算；而标记文件在合成入队时就被写下，不是出声时刻。
  逐帧对账现行近似与播放器上报的真实播放区间——现行判定认为"在播"的时间
  里，多少落在真实出声之外（出声前/出声后）？多少真实出声被漏判？播放结束
  之后回声残片还会迟到多久（决定尾巴窗该多长）。

二、判定门分歧账（B3，gates=shadow）
  旧门照常执行，新门（voice/core）同步算一遍，逐项对账：
    echo_partial / echo_sentence  这条转写是不是回声（丢弃 vs 不丢）
    interrupt   一个话轮里两边各有没有停播（新门在 3 个字时就停、旧门多在
                成句时停，所以按话轮聚合——逐条比会记出一对互相抵消的假分歧）
    play        一段语音起播那一刻播了没有（旧：扣住/放行；新：让/等/播）
    play_start_blocked  壳上报起播时发言权在对方（旧门从不管这一刻）
    stream_close  旧规则关流的那一刻，新规则同不同意（回复进行中不关流）

事实由 voice/core 记（会话适配器逐点喂），本模块不另存一份。
"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from typing import Any, Callable

from infrastructure.perception.voice.floor import Holder
from infrastructure.perception.voice.gates import speak, stream

logger = logging.getLogger(__name__)

# 对账分桶（按墙钟秒累计）：
#   both          真实出声 ∧ 现行判在播
#   suspect_pre   未出声 ∧ 现行判在播，且本批下发后还没出过声（合成期）
#   suspect_post  未出声 ∧ 现行判在播，且已经播过（余晖 / 段间 / 漏报）
#   playing_only  真实出声 ∧ 现行判没在播（漏判：回声闸在此失明）
#   neither       都否
BUCKETS = ("both", "suspect_pre", "suspect_post", "playing_only", "neither")

# 播放结束后迟到回声的取样窗（秒）：只统计文本残段判据（不看时间窗），
# 否则用带窗的结论去定窗是循环论证。
_ECHO_TAIL_SAMPLE_S = 30.0

_DIFFER_LOG_MIN_INTERVAL_S = 2.0


def _percentile(sorted_values: list[float], q: float) -> float:
    idx = min(len(sorted_values) - 1, int(round(q * (len(sorted_values) - 1))))
    return sorted_values[idx]


class FactsShadow:
    """影子对账：播放对账 + 判定门分歧账。"""

    def __init__(
        self,
        core: Any,
        *,
        clock: Callable[[], float] = time.time,
        report_every_s: float = 60.0,
    ) -> None:
        self.core = core
        self._clock = clock
        self._report_every_s = float(report_every_s)
        self._last_at = clock()
        self._last_report_at = self._last_at
        self._window_active = False      # 本报告窗内出现过出声、"判在播"或判定门对账
        self._playback_seen_since_sent = False
        self.seconds: dict[str, float] = {k: 0.0 for k in BUCKETS}
        self.marker_only_s = 0.0         # 标记文件说在播、播放器没出声
        self.marker_miss_s = 0.0         # 播放器在出声、标记文件说没在播
        self._echo_tails: deque[float] = deque(maxlen=400)
        self.echo_partial_playing = 0    # 出声期间到达的回声残片转写数
        self.non_echo_partial_playing = 0
        self._ever_playing = False
        # 判定门分歧账：kind → {"agree"|"differ"|"unresolved": n}，组合 → n
        self.gate_stats: dict[str, dict[str, int]] = {}
        self.gate_combos: dict[str, dict[str, int]] = {}
        self._last_differ_log_at = 0.0
        # 话轮聚合（interrupt）：对方拿到发言权 = 话轮开始，归还 = 结束
        self._turn_open = False
        self._turn_new: str | None = None
        self._turn_legacy: str | None = None
        # 分歧账从两个线程写（feed_pcm 线程的周期上报、ASR 接收线程的对账）
        self._gate_lock = threading.RLock()

    @property
    def facts(self) -> Any:
        """事实层（只读访问，对账用）。"""
        return self.core.facts

    # ── 播放对账（B1）─────────────────────────────────────────────────────

    def frame(self, nbytes: int, speech: bool | None,
              suspect: bool, marker: bool) -> None:
        """一帧 PCM：对账一次"在播"。事实入账由会话适配器直接喂核心。

        suspect = 现行 `_tts_echo_suspect` 的结论；marker = 播放标记文件。
        """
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

    def partial(self, text: str, is_echo: bool) -> None:
        """一条增量转写；is_echo = 现行文本残段判据的结论（不带时间窗）。"""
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
                tail = max(0.0, self._clock() - ended)
                if tail <= _ECHO_TAIL_SAMPLE_S:
                    self._echo_tails.append(tail)

    # ── 判定门分歧账（B3）─────────────────────────────────────────────────

    def compare_echo(self, level: str, legacy_dropped: bool, new_echo: bool, text: str) -> None:
        """回声：旧门丢没丢 vs 新门判不判回声（level = partial / sentence）。"""
        with self._gate_lock:
            self._gate(f"echo_{level}", "drop" if legacy_dropped else "keep",
                       "drop" if new_echo else "keep", agree=legacy_dropped == new_echo,
                       text=text[:30])

    def compare_play(self, legacy_played: bool, new: speak.Decision, **detail: Any) -> None:
        """插话失败门：旧=播了 / 扣住，新=播 / 让 / 等（"等"=此刻未决）。"""
        legacy = "played" if legacy_played else "held"
        with self._gate_lock:
            if new is speak.Decision.WAIT:
                self._gate("play", legacy, new.value, agree=None, **detail)
            else:
                self._gate("play", legacy, new.value,
                           agree=legacy_played == (new is speak.Decision.PLAY), **detail)

    def compare_stream_close(self, **detail: Any) -> None:
        """旧规则决定关流：新规则此刻同不同意。"""
        new = self.core.stream_decision()
        with self._gate_lock:
            self._gate("stream_close", "close", new.value,
                       agree=new is stream.Verdict.CLOSE, **detail)

    def note_play_start_blocked(self, seq: int, text: str) -> None:
        """壳上报起播时发言权在对方：新门挡、旧门从不看这一刻。"""
        with self._gate_lock:
            self._gate("play_start_blocked", "allowed", "blocked", agree=False, seq=seq,
                       text=(text or "")[:30])

    def note_legacy_stop(self, level: str) -> None:
        """旧门执行了停播（level = partial / sentence）。按话轮聚合：
        新门的话轮开着就并入话轮，否则单独记一条"只有旧门停"。"""
        with self._gate_lock:
            if self._turn_open:
                self._turn_legacy = self._turn_legacy or level
            else:
                self._gate("interrupt", level, "none", agree=False)

    def observe(self, method: str, result: Any, **ctx: Any) -> None:
        """新核心每次出判决后同步一眼：更新播放对账的状态位与话轮。

        segment_sent / playback 只写 feed 线程与推流线程各自己独有的状态位，
        实际上没有并发写；话轮状态归分歧账的锁管。
        """
        if method == "segment_sent":
            self._playback_seen_since_sent = False
        elif method == "playback":
            if ctx.get("started"):
                self._playback_seen_since_sent = True
                self._ever_playing = True
                self._window_active = True
        elif method == "transcript":
            with self._gate_lock:
                h = getattr(result, "handover", None)
                if h is not None and h.holder is Holder.OTHER:
                    self._turn_open = True
                    self._turn_new = None
                    self._turn_legacy = None
                if getattr(result, "interrupt", False):
                    self._turn_new = "sentence" if ctx.get("final") else "partial"
        elif method in ("other_done", "frame"):
            h = getattr(result, "holder", None)
            if h is Holder.NOBODY:
                with self._gate_lock:
                    self._close_turn()

    def _close_turn(self) -> None:
        """话轮收口结账（调用方持 _gate_lock）。"""
        if not self._turn_open:
            return
        self._turn_open = False
        if self._turn_new is not None or self._turn_legacy is not None:
            legacy, new = self._turn_legacy or "none", self._turn_new or "none"
            # 两边都有没有停过才算一致；谁先停（3 字 vs 成句）是设计差异，不是分歧
            self._gate("interrupt", legacy, new, agree=(legacy == "none") == (new == "none"))
        self._turn_new = None
        self._turn_legacy = None

    def _gate(self, kind: str, legacy: Any, new: Any, *, agree: bool | None,
              **detail: Any) -> None:
        """记一次对账（调用方持 _gate_lock）。agree=None 表示新门此刻给不出
        结论（如"再等等"）。

        分歧逐条落日志（限频），明细只带短语。
        """
        key = f"{legacy}|{new}"
        combos = self.gate_combos.setdefault(kind, {})
        combos[key] = combos.get(key, 0) + 1
        stats = self.gate_stats.setdefault(kind, {"agree": 0, "differ": 0, "unresolved": 0})
        self._window_active = True
        if agree is None:
            stats["unresolved"] += 1
            return
        stats["agree" if agree else "differ"] += 1
        if not agree:
            now = self._clock()
            if now - self._last_differ_log_at >= _DIFFER_LOG_MIN_INTERVAL_S:
                self._last_differ_log_at = now
                brief = {k: (v[:30] if isinstance(v, str) else v) for k, v in detail.items()}
                logger.info("[voice-gates] differ kind=%s legacy=%s new=%s %s",
                            kind, legacy, new, brief)

    # ── 输出 ──────────────────────────────────────────────────────────────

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

    def gate_ledger(self) -> dict[str, dict[str, int]]:
        """判定门分歧账：每类门的 一致/分歧/未决 计数与组合分布。"""
        with self._gate_lock:
            self._close_turn()   # 未收口的话轮先结账
            return {kind: {**stats, **self.gate_combos.get(kind, {})}
                    for kind, stats in self.gate_stats.items()}

    def report(self, reason: str) -> dict[str, object] | None:
        """输出对账日志，并清空"本窗有过活动"标记。

        periodic 只在本窗出现过出声、"判在播"或判定门对账时输出（空闲会话
        不刷屏）；其他原因只要本会话播过或对过账就输出。累计数不清零。
        """
        ledger = self.gate_ledger()
        if reason == "periodic" and not self._window_active:
            self._last_report_at = self._clock()
            return None
        if reason != "periodic" and not (self._ever_playing or ledger):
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
        if ledger:
            logger.info("[voice-gates] ledger %s", ledger)
            summary["gates"] = ledger
        return summary
