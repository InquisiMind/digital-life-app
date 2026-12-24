"""送去云端识别的音频留底（排障用，缺省关）。

「给到火山的音频」= 回声消除之后、过节拍闸、真正发上网络的那些帧。引擎
内存里只留几秒，出了「识别不准」没法回放——2026-12-07 zhp 要亲耳听
「给到火山的音频输入」时，一段都拿不出来。本模块把这些帧原样追加成 WAV
（16k / 16bit / 单声道，与上行一致）。保活静音帧同样入带：它们也推进
云端的时间轴，这样 WAV 的时间轴与云端返回的 bg/ed 毫秒数一一对上。

开关 = 系统设置「语音 · 上行音频留底」（config/local.yaml 的
perception.stream_asr.tap，设置页写、本模块读；缺省关 = 不录、零开销）。
每条云端流建立时看一次，改开关不用重启。它是常驻开关，不是排障期手工
建的临时开关文件（2026-12-16 zhp 定「录下的不自动删」；2026-12-24 zhp
补定保留期：留底只留 2 天，过期由 scheduler/retention_gc 定时删，口径
在本模块 prune_expired——排障窗口过了就不再占盘）。一条流开多久就录
多久：单份写满 MAX_SECONDS 换下一份，发上去的字节一个不丢；同一条流的
文件名共用开头的时间戳，后缀 -p001、-p002 … 是第几份（补零，按文件名
排序 = 时间先后）。录的是屋里所有人的声音，不用时关掉。任何出错只记
日志，不影响上行——留底是旁观者，不能反过来伤到识别。
"""

from __future__ import annotations

import logging
import stat
import time
import wave
from pathlib import Path
from typing import Any

import yaml

from infrastructure.config import get_project_root, get_system_config_path

logger = logging.getLogger(__name__)

RATE = 16000                 # 上行格式：16k / 16bit / 单声道
BYTES_PER_SAMPLE = 2
MAX_SECONDS = 600            # 单份最多 10 分钟（约 19MB），写满换下一份
_SUFFIX = ".wav"
_SWITCH_LEAF = ("perception", "stream_asr", "tap")   # config/local.yaml 里的叶子


def tap_dir() -> Path:
    return Path(get_project_root()) / "var" / "run" / "voice" / "asr_tap"


def enabled() -> bool:
    """系统设置的开关值。没配、读不了、写的是别的类型 → 关。"""
    try:
        path = get_system_config_path()
        if not path.exists():
            return False
        node: Any = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for key in _SWITCH_LEAF:
            node = node.get(key) if isinstance(node, dict) else None
        return node is True or str(node).strip().lower() in ("1", "true", "yes", "on")
    except Exception:
        logger.warning("sauc tap switch unreadable → off", exc_info=True)
        return False


def _part_path(directory: Path, stream: str, number: int) -> Path:
    return directory / f"{stream}-p{number:03d}{_SUFFIX}"


class AsrTap:
    """一条云端流 = 一串首尾相接的 WAV 文件。只在一个发送线程里用，不加锁。"""

    def __init__(self, directory: Path, stream: str, *, max_seconds: int = MAX_SECONDS) -> None:
        self._directory = directory
        self._stream = stream                 # 文件名开头：这条流的开始时间
        self.paths = [_part_path(directory, stream, 1)]   # 这一串文件，按时间先后
        self.frames = 0            # 当前这份里已写入的采样数（16k：毫秒数 = frames // 16）
        self._limit = RATE * max(max_seconds, 1)   # 上限为 0 会让 write 里换份换不完
        self._file = self._open(self.paths[0])

    @property
    def path(self) -> Path:
        """当前正在写的那一份。"""
        return self.paths[-1]

    @staticmethod
    def _open(path: Path) -> wave.Wave_write:
        path.parent.mkdir(parents=True, exist_ok=True)
        file = wave.open(str(path), "wb")
        file.setnchannels(1)
        file.setsampwidth(BYTES_PER_SAMPLE)
        file.setframerate(RATE)
        return file

    def write(self, pcm: bytes) -> None:
        """追加一段已经发上网络的上行 PCM。当前这份写满了就换下一份，这段
        没写完的尾巴带过去。wave 模块每次写完都回填文件头，进程中途被杀，
        已落盘的部分仍是一段能播的 WAV。"""
        while pcm:
            room = (self._limit - self.frames) * BYTES_PER_SAMPLE
            if room <= 0:
                self._roll()
                continue
            chunk = pcm[:room]
            chunk = chunk[:len(chunk) // BYTES_PER_SAMPLE * BYTES_PER_SAMPLE]   # 半个采样不入带
            if not chunk:
                return
            self._file.writeframes(chunk)
            self.frames += len(chunk) // BYTES_PER_SAMPLE
            pcm = pcm[len(chunk):]

    def _roll(self) -> None:
        """当前这份写满：关掉，接着录进下一份。"""
        self._file.close()
        path = _part_path(self._directory, self._stream, len(self.paths) + 1)
        file = self._open(path)
        self.paths.append(path)
        self.frames = 0
        self._file = file
        logger.info("sauc tap rolled over: %s", path)

    def close(self) -> None:
        try:
            self._file.close()
        except Exception:
            logger.debug("sauc tap close failed", exc_info=True)


def prune_expired(
    directory: Path | None = None,
    *,
    max_age_s: float,
    now: float | None = None,
    min_age_s: float = 60,
) -> tuple[int, int]:
    """删掉过保留窗的留底 WAV，返回 (删除份数, 释放字节)。绝不抛。

    时间判定用文件 mtime：写线程一直在往「当前这份」追加字节，mtime = 这份
    最后落字节的时间——正在录的那份 mtime ≈ 现在，天然落在保留窗内，不会
    误删在录的文件。min_age_s 是第二道保险丝：新落盘的文件绝不碰，时钟略
    歪（mtime 在未来）也不误删。只认本目录直层的 *.wav 普通文件（本模块
    只写这种名字），不递归、不碰别的名字——目录穿越无从谈起。删失败（被
    占用等）只记日志，留着下轮再试。
    """
    d = directory if directory is not None else tap_dir()
    now_ts = time.time() if now is None else now
    removed, freed = 0, 0
    try:
        entries = sorted(d.iterdir())
    except FileNotFoundError:
        return 0, 0   # 还没录过：常态，不是故障
    except OSError:
        logger.warning("sauc tap prune: dir unreadable: %s", d, exc_info=True)
        return 0, 0
    for p in entries:
        if not p.name.endswith(_SUFFIX):
            continue
        try:
            st = p.stat()
            if not stat.S_ISREG(st.st_mode):
                continue
            age = now_ts - st.st_mtime
            if age < max_age_s or age < min_age_s:
                continue
            size = st.st_size
            p.unlink()
        except OSError:
            logger.warning("sauc tap prune failed: %s", p, exc_info=True)
            continue
        removed += 1
        freed += size
    return removed, freed


def start() -> AsrTap | None:
    """开关开 → 为一条新起的云端流开一份留底；关 → None（不录）。"""
    try:
        if not enabled():
            return None
        directory = tap_dir()
        directory.mkdir(parents=True, exist_ok=True)
        stamp = f"{time.strftime('%Y%m%d-%H%M%S')}-{int(time.time() * 1000) % 1000:03d}"
        stream, n = stamp, 1
        while _part_path(directory, stream, 1).exists():   # 同一毫秒里连开两条流：别让后者覆盖前者
            n += 1
            stream = f"{stamp}-{n}"
        tap = AsrTap(directory, stream)
        logger.info("sauc tap on: %s", tap.path)
        return tap
    except Exception:
        logger.warning("sauc tap unavailable (switch is on but no file is being written)",
                       exc_info=True)
        return None
