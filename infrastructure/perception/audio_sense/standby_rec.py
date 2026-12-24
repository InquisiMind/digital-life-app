"""待机录音（2026-12-19 zhp：「待机要录音，只是不转写而已。触发关键词就转写。
转写的时候，基于前面的 vad 分段还是啥的做分割」）。

待机档（kws）不转写、不上云，此前连音频也不落盘——他说过的话只有成功唤醒
那一小段被云端转出来，其余全丢：既是「待机也记」的记录缺口（zhp 五条之①），
也是评检测器的数据盲区（手里只有成功唤醒的幸存者录音）。

StandbyRecorder 只做两件事，转写不归它：
1. 待机期把 VAD 切出的人声段落盘：apps/<实例>/data/perception/standby_rec/
   <YYYYMMDD>/<段起点时刻>.wav（16k/mono/s16le，与话语存档同格式）。
   不转写、不上云；按时间自动清（缺省留 12 小时，见下）。
2. 记段边界（采集环内绝对字节位）：命中回放的起点从「固定回看 2s」换成
   「这句话所在段的起点」——整句进云端核对，不再只有名字前两秒。音频本体
   仍走采集环（PCM_RING_MAX 120 秒，够），这里只记账、不搬音频。

段规则（与 vad-tl 语末断点同参数）：VAD 人声帧开段；静默满 SEG_QUIET_S 收段；
小满在响的帧不进段并收掉当前段（防把自己的播报录进去，与待机本地闸同口径）；
单段最长 SEG_MAX_S 强制切（VAD 卡死在开也只丢一个 60s 文件）；不足
MIN_SEG_S 的碎段不落盘（几帧的咔哒声没保留价值，账上也当没这段）。

按时间自动清（2026-12-21 zhp「待机的还是会自动删除的……待机的内容仅仅是一小段
有用而已」；同日再定「待机态，3个小时吧。这样我开个会，他还能帮我复盘呢」——
开会正落在待机期，留 3 小时够会中+会后复盘）：超过 KEEP_HOURS（缺省 3 小时，env
DIGITAL_LIFE_STANDBY_REC_KEEP_HOURS 可调，≥1）的 wav 删掉、空日期目录收走；
最多每 SWEEP_EVERY_S 扫一轮，逐项吞异常。
绝不抛：录音是旁路，出错只少一段录音，不碰语音链路（调用方另有兜底）。
"""
from __future__ import annotations

import logging
import os
import threading
import time
import wave
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

RATE = 16000
BYTES_PER_SAMPLE = 2
SEG_QUIET_S = 0.25      # 收段静默（与 vad-tl 语末断点同窗）
SEG_MAX_S = 60.0        # 单段强制切
MIN_SEG_S = 0.3         # 不足不落盘
RECENT_CLOSED_S = 2.0   # 命中前这么长时间内刚收的段还算「这句话」（检测器晚 0.3~0.6s 响）
KEEP_HOURS_DEFAULT = 3.0    # 待机录音保留时长（会后复盘够用，zhp 2026-12-21 定）
SWEEP_EVERY_S = 30 * 60     # 清账最多每半小时一轮


def keep_hours() -> float:
    """待机录音保留小时数：env DIGITAL_LIFE_STANDBY_REC_KEEP_HOURS（≥1），缺省 3。"""
    try:
        return max(1.0, float(os.getenv(
            "DIGITAL_LIFE_STANDBY_REC_KEEP_HOURS", str(KEEP_HOURS_DEFAULT))))
    except (TypeError, ValueError):
        return KEEP_HOURS_DEFAULT


class StandbyRecorder:
    def __init__(self, instance_id: str) -> None:
        self._iid = instance_id
        self._lock = threading.Lock()
        self._seg: list[bytes] = []
        self._seg_start_abs: int | None = None    # 当前段首字节的环绝对位
        self._seg_started_at: float = 0.0         # 当前段起点的墙钟（做文件名）
        self._seg_bytes = 0
        self._last_voice_tail_abs: int | None = None  # 最近人声帧尾的环绝对位
        self._last_closed_start_abs: int | None = None
        self._last_closed_at: float = 0.0
        self._next_sweep_at: float = 0.0
        self._seq = 0

    # ── 帧级喂入（feed_pcm 每帧调；vad=本帧是否人声；abs=本帧首字节环绝对位）──
    def feed(self, pcm: bytes, vad: bool, tts_active: bool, abs_pos: int) -> None:
        try:
            now = time.time()
            with self._lock:
                if now >= self._next_sweep_at:      # 清账搭帧的便车，最多半小时一轮
                    self._next_sweep_at = now + SWEEP_EVERY_S
                    self._sweep_locked(now)
                if tts_active:
                    # 小满在响：这段不是他说的。收掉在途段（防混进播报），帧不进。
                    if self._seg_start_abs is not None:
                        self._close_locked()
                    return
                if vad:
                    if self._seg_start_abs is None:
                        self._seg_start_abs = abs_pos
                        self._seg_started_at = time.time()
                    self._seg.append(pcm)
                    self._seg_bytes += len(pcm)
                    self._last_voice_tail_abs = abs_pos + len(pcm)
                    if self._seg_bytes >= int(SEG_MAX_S * RATE * BYTES_PER_SAMPLE):
                        self._close_locked()   # 卡死的 VAD：60s 一切，别养巨文件
                    return
                # 静默帧：够 SEG_QUIET_S 就收段（按字节算，不依赖墙钟节拍）
                if (self._seg_start_abs is not None
                        and self._last_voice_tail_abs is not None
                        and abs_pos + len(pcm) - self._last_voice_tail_abs
                        >= int(SEG_QUIET_S * RATE * BYTES_PER_SAMPLE)):
                    self._close_locked()
        except Exception:
            logger.warning("standby recorder feed failed", exc_info=True)
            try:
                with self._lock:
                    self._seg = []
                    self._seg_start_abs = None
                    self._seg_bytes = 0
            except Exception:
                pass

    # ── 命中回放起点：这句话所在段的起点；没有段账回 None（调用方退固定回看）──
    def hit_onset(self) -> int | None:
        with self._lock:
            if self._seg_start_abs is not None:
                return self._seg_start_abs
            if (self._last_closed_start_abs is not None
                    and time.time() - self._last_closed_at <= RECENT_CLOSED_S):
                return self._last_closed_start_abs
            return None

    # ── 内部：收段落盘 ────────────────────────────────────────────────
    def _close_locked(self) -> None:
        start_abs, started = self._seg_start_abs, self._seg_started_at
        pcm = b"".join(self._seg)
        self._seg = []
        self._seg_start_abs = None
        self._seg_started_at = 0.0
        self._seg_bytes = 0
        self._last_voice_tail_abs = None
        if start_abs is None:
            return
        self._last_closed_start_abs = start_abs
        self._last_closed_at = time.time()
        if len(pcm) < int(MIN_SEG_S * RATE * BYTES_PER_SAMPLE):
            return   # 碎段：不落盘，账照记（命中回放用它没问题——音频在环里）
        try:
            day = time.strftime("%Y%m%d", time.localtime(started))
            stem = time.strftime("%H%M%S", time.localtime(started)) \
                + f".{int(started * 1000) % 1000:03d}"
            d = self._dir() / day
            d.mkdir(parents=True, exist_ok=True)
            path = d / f"{stem}.wav"
            n = 1
            while path.exists():           # 两段同一毫秒收段：别把上一段盖掉
                path = d / f"{stem}.{n}.wav"
                n += 1
            with wave.open(str(path), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(BYTES_PER_SAMPLE)
                w.setframerate(RATE)
                w.writeframes(pcm)
            self._seq += 1
            logger.debug("standby rec: %s (%.1fs)", path.name, len(pcm) / (RATE * BYTES_PER_SAMPLE))
        except Exception:
            logger.warning("standby recorder write failed", exc_info=True)

    def _dir(self) -> Path:
        from infrastructure.perception.config import media_dir

        return media_dir(self._iid) / "standby_rec"

    # ── 内部：按时间清旧录音（zhp 2026-12-21：待机录音只一小段有用，留 3 小时够会后复盘）──
    def _sweep_locked(self, now: float) -> None:
        cutoff = now - keep_hours() * 3600.0
        removed = 0
        try:
            days = sorted(self._dir().iterdir())
        except OSError:
            return
        for day in days:
            try:
                if not day.is_dir():
                    continue
                for p in day.iterdir():
                    if p.suffix != ".wav":
                        continue
                    try:
                        if p.stat().st_mtime < cutoff:
                            p.unlink()
                            removed += 1
                    except OSError:
                        pass
                try:
                    day.rmdir()   # 只空得掉才删得掉；还有文件就留着
                except OSError:
                    pass
            except OSError:
                pass
        if removed:
            logger.debug("standby rec sweep: removed %d (keep %.0fh)", removed, keep_hours())


__all__ = ["StandbyRecorder"]
