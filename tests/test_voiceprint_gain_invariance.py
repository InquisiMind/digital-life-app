"""声纹增益链不变式（2026-11-12 根修锁定）。

壳 AEC3 换掉 VPIO 后 AGC 消失，实时电平漂移曾令实时嵌入与注册锚系统性
脱锚（本人 sim 0.69~0.94 → 0.27~0.46，attention 门吞句）。_normalize_gain
是修复点：embed() 唯一入口处归一电平，同内容不同增益必须得到同一嵌入
输入——注册/实时/吸锚三方同受益。
"""
import numpy as np
import pytest

from infrastructure.perception.voiceprint import (
    _EMBED_MAX_GAIN,
    _EMBED_TARGET_RMS,
    _normalize_gain,
)


def _speech(rms: float, n: int = 16000) -> np.ndarray:
    rng = np.random.default_rng(7)
    x = rng.standard_normal(n).astype(np.float32)
    return x * (rms / float(np.sqrt(np.mean(x**2))))


def test_gain_invariance():
    """同一段话小声说/大声说，归一后逐样本一致。"""
    loud = _speech(0.30)
    quiet = loud * 0.2
    out = _normalize_gain(loud)
    out_quiet = _normalize_gain(quiet)
    assert np.allclose(out, out_quiet, atol=1e-5)


def test_target_level():
    """归一后 RMS 收敛到目标电平（不超 +20dB 时）。"""
    out = _normalize_gain(_speech(0.01))
    got = float(np.sqrt(np.mean(np.square(out))))
    assert got == pytest.approx(_EMBED_TARGET_RMS, rel=1e-3)


def test_max_gain_cap():
    """极小声最多抬 +20dB（增益上限），不为纯静音抬噪声底。"""
    out = _normalize_gain(_speech(0.001))
    got = float(np.sqrt(np.mean(np.square(out))))
    assert got <= _EMBED_TARGET_RMS * _EMBED_MAX_GAIN * 1.01


def test_near_silence_passthrough():
    """近静音原样返回（放大只抬噪声底）。"""
    silent = np.zeros(16000, dtype=np.float32)
    assert _normalize_gain(silent) is silent


def test_no_clip_distortion():
    """响声衰减不削顶（gain<1 路径无 clip 触发）。"""
    x = _speech(0.5)
    assert float(np.max(np.abs(_normalize_gain(x)))) <= 1.0
    assert np.isclose(
        float(np.sqrt(np.mean(np.square(_normalize_gain(x))))),
        _EMBED_TARGET_RMS, rtol=1e-3,
    )
