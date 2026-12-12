"""本地语音引擎（local_speech.py，2026-11-07 接入）。

覆盖三件事：
1. ``qwen3:`` 前缀路由：不可用时走既有降级链（kokoro→say），可用时直出 WAV；
2. LocalQwen3TTS / LocalSenseVoiceASR 的 available() 门（依赖/模型缺失 = False，
   引擎环境没装依赖时行为与没有本模块完全一致——解耦红线）；
3. LocalSenseVoiceASR.transcribe 失败返回空串 + 熔断。

选型与实测数据（RTF 0.51 / 0.03）见 specs/voice-base-mechanism.md。
全部 monkeypatch，绝不触碰真实缓存与网络。
"""

from __future__ import annotations

import sys

import pytest

import infrastructure.perception.local_speech as ls
import infrastructure.perception.voice_output as vo

# 终点兜底配音（/usr/bin/say）只有 macOS 有：Windows/Linux 上 kokoro 未起时
# 降级链终点直接抛错（设计如此——宁可该段可观测失败，不静默无声）。
say_fallback_only = pytest.mark.skipif(
    sys.platform != "darwin", reason="本机兜底配音=say 仅 macOS（Windows 无等价物，见 docs/porting）")


# ────────────────────────── available() 门 ──────────────────────────

def test_tts_unavailable_without_mlx(monkeypatch):
    """没装 mlx-audio → available False，synthesize 抛错。"""
    import builtins
    real_import = builtins.__import__

    def fake_import(name, *a, **k):
        if name == "mlx_audio" or name.startswith("mlx_audio."):
            raise ImportError("no mlx-audio")
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    monkeypatch.setattr(ls, "_QWEN3_TTS_REPO", "fake/repo")   # glob 必空 → 模型缺失
    tts = ls.LocalQwen3TTS()
    assert not tts.available()
    # available False 时 synthesize 直接抛（调用方降级），不触模型加载
    try:
        tts.synthesize("hi")
        raised = False
    except RuntimeError:
        raised = True
    assert raised


def test_tts_available_but_repo_missing(monkeypatch):
    """装了 mlx-audio 但模型缓存缺失 → available False。"""
    monkeypatch.setattr(ls, "_QWEN3_TTS_REPO", "fake/repo-not-exist")
    assert not ls.LocalQwen3TTS().available()


def test_asr_unavailable(monkeypatch):
    """sherpa 模型 glob 落空 → available False，transcribe 返回空串。"""
    monkeypatch.setattr(ls, "_SENSE_VOICE_GLOB", "~/.cache/definitely-not-exist/*")
    asr = ls.LocalSenseVoiceASR()
    assert not asr.available()
    assert asr.transcribe(b"\x00\x00", 16000) == ""


# ────────────────────────── qwen3: 路由与降级链 ──────────────────────────

class _FakeTTS:
    def __init__(self, data: bytes = b"RIFF-fake"):
        self._data = data

    def available(self) -> bool:
        return True

    def synthesize(self, text: str, speaker: str = "vivian", lang: str = "zh") -> bytes:
        return self._data


def test_synth_one_qwen3_route(monkeypatch):
    """qwen3:<speaker> 可用 → 直出封装 WAV，speaker 透传。"""
    seen = {}

    def fake_synth(text, speaker="vivian", lang="zh"):
        seen["speaker"] = speaker
        return b"RIFF-qwen3"

    fake = _FakeTTS()
    monkeypatch.setattr(fake, "synthesize", fake_synth)
    monkeypatch.setattr(ls, "get_local_tts", lambda: fake)
    data, ext = vo._synth_one("在呢", "qwen3:uncle_fu", "", "iid-x")
    assert (data, ext) == (b"RIFF-qwen3", "wav")
    assert seen["speaker"] == "uncle_fu"


@say_fallback_only
def test_synth_one_qwen3_fallback_when_unavailable(monkeypatch):
    """qwen3 不可用 → kokoro/say 降级链，不炸、发回退提示。"""
    class _No:
        def available(self):
            return False

    monkeypatch.setattr(ls, "get_local_tts", lambda: _No())
    monkeypatch.setattr(vo, "_notify_engine_fallback", lambda iid, eng: None)
    monkeypatch.setattr(vo, "_ensure_kokoro_server", lambda: False)
    monkeypatch.setattr(vo, "_say_synth", lambda text, v: b"RIFF-say")
    data, ext = vo._synth_one("在呢", "qwen3:vivian", "", "iid-x")
    assert (data, ext) == (b"RIFF-say", "wav")


@say_fallback_only
def test_synth_one_qwen3_broken_engine_fallback(monkeypatch):
    """available True 但 synthesize 抛（模型加载失败等）→ 降级链兜住。"""
    class _Broken:
        def available(self):
            return True

        def synthesize(self, *a, **k):
            raise RuntimeError("model load failed")

    monkeypatch.setattr(ls, "get_local_tts", lambda: _Broken())
    monkeypatch.setattr(vo, "_notify_engine_fallback", lambda iid, eng: None)
    monkeypatch.setattr(vo, "_ensure_kokoro_server", lambda: False)
    monkeypatch.setattr(vo, "_say_synth", lambda text, v: b"RIFF-say")
    data, ext = vo._synth_one("在呢", "qwen3:", "", "iid-x")
    assert (data, ext) == (b"RIFF-say", "wav")
