"""送去云端识别的音频留底（排障用，缺省关）。

「给到火山的音频」= 回声消除之后、过节拍闸、真正发上网络的那些帧。引擎
内存里只留几秒，出了「识别不准」没法回放——2026-12-07 zhp 要亲耳听
「给到火山的音频输入」时，一段都拿不出来。本模块把这些帧原样追加成 WAV
（16k / 16bit / 单声道，与上行一致）。保活静音帧同样入带：它们也推进
云端的时间轴，这样 WAV 的时间轴与云端返回的 bg/ed 毫秒数一一对上。

开关 = 开关文件存在（switch_path）；缺省不存在 = 不录、零开销。开关在
每条云端流建立时看一次，改开关不用重启。录的是对方的声音：只在排障
期间打开，用完删掉开关文件；留底到期自动清。任何出错只记日志，不影响
上行——留底是旁观者，不能反过来伤到识别。
"""

from __future__ import annotations

import logging
import time
import wave
from pathlib import Path

from infrastructure.config import get_project_root

logger = logging.getLogger(__name__)

RATE = 16000                 # 上行格式：16k / 16bit / 单声道
BYTES_PER_SAMPLE = 2
MAX_SECONDS = 600            # 一条流最多留 10 分钟（约 19MB）
KEEP_SECONDS = 6 * 3600      # 留底最多留 6 小时
_SUFFIX = ".wav"


def tap_dir() -> Path:
    return Path(get_project_root()) / "var" / "run" / "voice" / "asr_tap"


def switch_path() -> Path:
    return Path(get_project_root()) / "var" / "run" / "voice" / "asr_tap.on"


class AsrTap:
    """一条云端流 = 一个 WAV 文件。只在一个发送线程里用，不加锁。"""

    def __init__(self, path: Path, *, max_seconds: int = MAX_SECONDS) -> None:
        self.path = path
        self.frames = 0            # 已写入的采样数（16k：毫秒数 = frames // 16）
        self.capped = False        # 写到时长上限，之后不再写
        self._limit = RATE * max_seconds
        path.parent.mkdir(parents=True, exist_ok=True)
        self._file = wave.open(str(path), "wb")
        self._file.setnchannels(1)
        self._file.setsampwidth(BYTES_PER_SAMPLE)
        self._file.setframerate(RATE)

    def write(self, pcm: bytes) -> None:
        """追加一段已经发上网络的上行 PCM。wave 模块每次写完都回填文件头，
        进程中途被杀，已落盘的部分仍是一段能播的 WAV。"""
        if self.capped or not pcm:
            return
        room = (self._limit - self.frames) * BYTES_PER_SAMPLE
        if room <= 0:
            self.capped = True
            logger.info("sauc tap capped at %ds: %s", self._limit // RATE, self.path)
            return
        chunk = pcm if len(pcm) <= room else pcm[:room]
        chunk = chunk[:len(chunk) // BYTES_PER_SAMPLE * BYTES_PER_SAMPLE]   # 半个采样不入带
        self._file.writeframes(chunk)
        self.frames += len(chunk) // BYTES_PER_SAMPLE

    def close(self) -> None:
        try:
            self._file.close()
        except Exception:
            logger.debug("sauc tap close failed", exc_info=True)


def _drop_stale(directory: Path, *, keep_seconds: int = KEEP_SECONDS) -> int:
    """删掉过期的留底，返回删了几个。"""
    cutoff = time.time() - keep_seconds
    removed = 0
    for old in directory.glob(f"*{_SUFFIX}"):
        try:
            if old.stat().st_mtime < cutoff:
                old.unlink()
                removed += 1
        except OSError:
            continue   # 已被删、或正被别的流写着：不管
    return removed


def start() -> AsrTap | None:
    """开关文件在 → 为一条新起的云端流开一份留底；不在 → None（不录）。"""
    try:
        if not switch_path().exists():
            return None
        directory = tap_dir()
        directory.mkdir(parents=True, exist_ok=True)
        _drop_stale(directory)
        stamp = f"{time.strftime('%Y%m%d-%H%M%S')}-{int(time.time() * 1000) % 1000:03d}"
        path = directory / f"{stamp}{_SUFFIX}"
        n = 1
        while path.exists():          # 同一毫秒里连开两条流：别让后者覆盖前者
            n += 1
            path = directory / f"{stamp}-{n}{_SUFFIX}"
        tap = AsrTap(path)
        logger.info("sauc tap on: %s", tap.path)
        return tap
    except Exception:
        logger.warning("sauc tap unavailable (switch is on but no file is being written)",
                       exc_info=True)
        return None
