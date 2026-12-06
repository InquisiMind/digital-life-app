"""云端流的纯计算部分（2026-12-06 语音栈重构 B2：自会话类剥出，逻辑不动）。

流的开合判定与线程/锁/生命周期仍留在会话类——那部分与十几个会话属性缠在
一起，随 B3 的流开合门和事实层一起重写；这里只收不碰会话状态的算术。
"""
from __future__ import annotations

# 预滚缓冲上限：门关期间攒 32 B/ms × 400ms；云端流缺位期放大到 3s
# （重开握手 0.3~1s 期间的句首也要保住）
PREROLL_B = 12800
PREROLL_LAZY_B = 96000


def preroll_cap(*, lazy: bool, stream_absent: bool) -> int:
    """预滚缓冲此刻的容量（字节）。"""
    return PREROLL_LAZY_B if (lazy and stream_absent) else PREROLL_B


def frame_dbfs(pcm: bytes) -> float:
    """帧能量（dBFS）。16k/16bit/mono。"""
    import numpy as _np

    samples = _np.frombuffer(pcm, dtype=_np.int16)
    if samples.size == 0:
        return -100.0
    rms = float(_np.sqrt(_np.mean((samples.astype(_np.float32) / 32768.0) ** 2)))
    return 20.0 * _np.log10(max(rms, 1e-6))


def replay_start(onset_b: int, margin_b: int, dropped_b: int,
                 consumed_hi_b: int) -> tuple[int, int]:
    """环账回放的起点坐标换算。

    返回 (回放起点的环内字节偏移, 已消费水位的环内字节偏移)。起点="断流期
    首次人声锚 - 余量"；环已淘汰锚点前内容时归 0（整环尽力回放）。只做
    算术，不碰会话状态——裁不裁由调用方按账本模式决定。
    """
    start_b = max(0, onset_b - margin_b) - dropped_b
    if start_b < 0:
        start_b = 0
    return start_b, consumed_hi_b - dropped_b
