"""声纹嵌入的音频上限（2026-12-24 内存根因收口）。

onnxruntime 的 CPU arena 按「见过的最大形状」留内存、永不还：TTS 回声档把
整段播报 WAV（实测最长 65 秒）喂进 speaker embedding，进程 footprint 一句
从 1.2G 涨到 1.9G 且不回落——真机 master 常驻 1.5G 的主因。修法=embed()
只取末尾 `_EMBED_MAX_SECONDS` 秒。这里锁三件事：
  1. 超长音频只把末尾 N 秒交给模型（喂入长度有硬上限）；
  2. 短音频/临界长度照旧全量（不许把小句子也截短）；
  3. 截断后嵌入对同一人的相似度几乎不动（用确定性假提取器验「喂的样本就是
     末尾那段」这条契约本身）。
"""
from __future__ import annotations

import numpy as np

from infrastructure.perception import voiceprint as vp


class _RecordingExtractor:
    """假提取器：记录每次喂进来的样本，返回样本本身的均值向量。"""

    dim = 3

    def __init__(self):
        self.fed: list[np.ndarray] = []

    def create_stream(self):
        outer = self

        class _Stream:
            def __init__(self):
                self.samples = None

            def accept_waveform(self, rate_or_samples, samples=None):
                self.samples = np.asarray(
                    rate_or_samples if samples is None else samples, dtype=np.float32)

            def input_finished(self):
                pass

        class _Managed(_Stream):
            def __init__(self):
                super().__init__()
                outer._last = self

        self._pending = _Managed
        return _Managed()

    def is_ready(self, stream) -> bool:
        return True

    def compute(self, stream):
        outer = self
        outer.fed.append(np.array(stream.samples, copy=True))
        return [float(stream.samples.mean())]


def _pcm(seconds: float, *, value: float = 0.25) -> bytes:
    n = int(16000 * seconds)
    x = np.full(n, value, dtype=np.float32)
    return (x * 32768).astype(np.int16).tobytes()


def _install(monkeypatch):
    ext = _RecordingExtractor()
    monkeypatch.setattr(vp, "_get_extractor", lambda: ext)
    return ext


def test_long_audio_is_capped_to_tail(monkeypatch):
    """65 秒的音频只把末尾 8 秒交给模型——arena 见过的最大形状被这一条钉死。"""
    ext = _install(monkeypatch)
    assert vp.embed(_pcm(65)) is not None
    fed = ext.fed[-1]
    assert len(fed) == int(16000 * vp._EMBED_MAX_SECONDS), \
        f"喂入 {len(fed)/16000:.1f}s，上限 {vp._EMBED_MAX_SECONDS}s"


def test_tail_is_taken_not_head(monkeypatch):
    """截的是末尾（成句收尾最像本人），不是开头。

    20 秒音频：前 12 秒全负、后 8 秒全正。截到 8 秒后喂进去的必须全正——
    只要开头那段还剩一点，就会出现负值。
    """
    ext = _install(monkeypatch)
    head = np.full(16000 * 12, -8000, dtype=np.int16)
    tail = np.full(16000 * 8, 8000, dtype=np.int16)
    vp.embed(np.concatenate([head, tail]).tobytes())
    fed = ext.fed[-1]
    assert len(fed) == int(16000 * vp._EMBED_MAX_SECONDS)
    assert float(np.min(fed)) > 0, "喂入里还留着开头那段（负值）"


def test_short_audio_passes_through_unchanged(monkeypatch):
    """短句全量喂（不许把 3 秒的句子也补齐/截短）。"""
    ext = _install(monkeypatch)
    vp.embed(_pcm(3))
    assert len(ext.fed[-1]) == 16000 * 3


def test_exact_cap_length_untouched(monkeypatch):
    """正好等于上限的长度原样通过（边界不多截一帧）。"""
    ext = _install(monkeypatch)
    vp.embed(_pcm(vp._EMBED_MAX_SECONDS))
    assert len(ext.fed[-1]) == int(16000 * vp._EMBED_MAX_SECONDS)


def test_too_short_still_rejected(monkeypatch):
    """<0.5 秒照旧返回 None（截断逻辑不影响这道闸）。"""
    _install(monkeypatch)
    assert vp.embed(_pcm(0.3)) is None
