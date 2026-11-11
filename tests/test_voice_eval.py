# -*- coding: utf-8 -*-
"""声纹评测集纯函数单测（2026-11-02 zhp"要评测集区分效果"）。

只测纯函数（SNR 混合精度/切句兜底/指标计算/WAV 重采样）——评测流程
需要真实模型与 TTS 凭据，走页面入口人工触发，不在 CI 里跑。
"""
import io
import math
import struct
import wave

import numpy as np
import pytest

from infrastructure.perception import voice_eval as ve


def _pcm(samples: np.ndarray) -> bytes:
    return samples.astype(np.int16).tobytes()


def _sin(seconds: float, freq: float = 220.0, amp: float = 8000.0) -> np.ndarray:
    t = np.arange(int(seconds * 16000)) / 16000.0
    return (amp * np.sin(2 * np.pi * freq * t)).astype(np.float32)


class TestMixNoise:
    def test_snr_accuracy(self):
        """混合后实测 SNR 与目标差 < 1dB（语音/噪声都取稳定幅度的正弦）。"""
        speech = _sin(2.0, 220.0, 8000.0)
        noise = _sin(2.0, 907.0, 2000.0)   # 异频避免拍频干扰能量
        for target_db in (20.0, 10.0, 5.0, 0.0):
            mixed = np.frombuffer(
                ve.mix_noise(_pcm(speech), _pcm(noise), target_db), dtype=np.int16
            ).astype(np.float32)
            ps = float(np.mean(speech ** 2))
            pn = float(np.mean((mixed - speech) ** 2))
            got_db = 10 * math.log10(ps / pn)
            assert abs(got_db - target_db) < 1.0, (target_db, got_db)

    def test_noise_loops_short_and_no_clip(self):
        """噪声比语音短 → 循环铺满；混合不削波（|sample| ≤ 32767）。"""
        speech = _sin(1.5, 220.0, 30000.0)
        noise = _sin(0.3, 500.0, 30000.0)
        mixed = np.frombuffer(
            ve.mix_noise(_pcm(speech), _pcm(noise), 0.0), dtype=np.int16)
        assert mixed.size == speech.size
        assert int(np.max(np.abs(mixed.astype(np.int32)))) <= 32767

    def test_empty_inputs_passthrough(self):
        speech = _pcm(_sin(0.5))
        assert ve.mix_noise(speech, b"", 10.0) == speech
        assert ve.mix_noise(b"", b"\x00\x01", 10.0) == b""


class TestMetrics:
    def test_rate_at(self):
        assert ve.rate_at([0.5, 0.44, 0.3], 0.45) == pytest.approx(1 / 3)
        assert ve.rate_at([], 0.45) == 0.0
        assert ve.rate_at([0.45, 0.45], 0.45) == 1.0  # 边界含等于

    def test_cosine(self):
        a = np.zeros(8, dtype=np.float32); a[0] = 1.0
        b = np.zeros(8, dtype=np.float32); b[1] = 1.0
        assert ve.cosine(a, a) == pytest.approx(1.0)
        assert ve.cosine(a, b) == pytest.approx(0.0)
        assert ve.cosine(a, np.zeros(8)) == 0.0


class TestWavToPcm16k:
    def test_resample_24k_to_16k(self):
        """24k WAV → 16k PCM：样本数精确缩比、长度保真。"""
        x = _sin(1.0)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(24000)
            w.writeframes(_pcm(np.resize(x, 24000)))
        out = ve.wav_to_pcm16k(buf.getvalue())
        assert abs(len(out) // 2 - 16000) <= 2  # 1s → 16000 样本


class TestSplitSentences:
    def test_too_short_returns_empty(self):
        assert ve.split_sentences(b"\x00" * 16000) == []

    def test_fallback_fixed_windows_without_vad(self, monkeypatch):
        """VAD 不可用 → 固定 3s 窗兜底（不空转）。"""
        from infrastructure.perception import vad as vad_mod

        class _DeadVAD:
            available = False

            def feed(self, pcm):
                return None

        monkeypatch.setattr(vad_mod, "SpeechVAD", _DeadVAD)
        pcm = _pcm(_sin(7.0))
        segs = ve.split_sentences(pcm)
        assert len(segs) == 2  # 7s / 3s 窗
        assert all(len(s) == 3 * 16000 * 2 for s in segs)


class TestComputeEER:
    def test_perfect_separation(self):
        """同人全 0.8+、异人全 0.2 → EER=0。"""
        scores = [0.9, 0.85, 0.8, 0.2, 0.15]
        labels = [1, 1, 1, 0, 0]
        eer, th = ve.compute_eer(scores, labels)
        assert eer == 0.0 and th >= 0.8

    def test_fully_overlapped(self):
        """同人异人同分布 → EER≈0.5。"""
        scores = [0.5, 0.5, 0.5, 0.5]
        labels = [1, 1, 0, 0]
        eer, _ = ve.compute_eer(scores, labels)
        assert abs(eer - 0.5) < 1e-6

    def test_known_crossing(self):
        """手工构造交点：4v4，FAR=FRR=0.25 处相交（1 异人过线 ∩ 1 同人被拒）。"""
        scores = [0.9, 0.9, 0.9, 0.4,   # 同人 ×4
                  0.8, 0.3, 0.3, 0.3]   # 异人 ×4
        labels = [1, 1, 1, 1, 0, 0, 0, 0]
        eer, th = ve.compute_eer(scores, labels)
        assert eer == pytest.approx(0.25)
        assert 0.4 <= th <= 0.8

    def test_empty_and_one_sided(self):
        assert ve.compute_eer([], []) == (None, 0.0)
        assert ve.compute_eer([0.5, 0.6], [1, 1]) == (None, 0.0)


class TestStandardTrials:
    def test_missing_dir_returns_none(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "infrastructure.config.get_project_root", lambda: tmp_path
        )
        assert ve.run_standard_trials("iid") is None


class TestLabelFeedback:
    def test_add_and_aggregate(self, tmp_path, monkeypatch):
        """标注回流：写入 → online_feedback 聚合（误拦/误放/sim 均值）。"""
        monkeypatch.setattr(
            "infrastructure.config.get_project_root", lambda: tmp_path
        )
        assert ve.add_label({"text": "", "is_user": True}) is False   # 空文本拒收
        ve.add_label({"text": "被拦的我的话", "sim": 0.38, "judged": "blocked", "is_user": True})
        ve.add_label({"text": "被拦的旁人话", "sim": 0.20, "judged": "blocked", "is_user": False})
        ve.add_label({"text": "进对话未认出我的话", "sim": 0.30, "judged": "passed_unknown", "is_user": True})
        sec = ve._online_feedback_section()
        assert sec["n_labeled"] == 3
        assert sec["wrongly_blocked"] == 1
        assert sec["wrongly_blocked_rate"] == pytest.approx(0.5)
        assert sec["user_unrecognized"] == 1
        assert sec["user_unrecognized_rate"] == pytest.approx(1.0)
        assert sec["user_sim_mean"] == pytest.approx(0.34)
        assert sec["other_sim_mean"] == pytest.approx(0.20)

    def test_no_labels_returns_none(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "infrastructure.config.get_project_root", lambda: tmp_path
        )
        assert ve._online_feedback_section() is None


class TestEvaluatorGuard:
    def test_missing_profile_and_sample_raise(self, tmp_path, monkeypatch):
        """缺档案/缺本人样本 → 明确报错（不是静默空报告）。"""
        monkeypatch.setattr(
            "infrastructure.config.get_project_root", lambda: tmp_path
        )
        # 冒充者合成 mock 掉（测试环境无 TTS 凭据，真实合成要分钟级）
        monkeypatch.setattr(ve, "_synth_impostors",
                            lambda iid, prog: [])
        ev = ve.VoiceprintEvaluator("iid-eval")
        # 无档案：直接抛（不产生半截报告）
        with pytest.raises(RuntimeError, match="档案"):
            ev._run_inner(regenerate=False)
        # 有档案（锚点就绪）但无本人样本 → 报"缺本人样本"。
        # 注意必须走 get_speaker_registry 单例——直接 new 的注册表不在
        # 评测流程的缓存里（单例按 instance_id 缓存）
        from infrastructure.perception.speaker_registry import get_speaker_registry

        get_speaker_registry("iid-eval").enroll_user(
            np.ones(16, dtype=np.float32), label="测试")
        with pytest.raises(RuntimeError, match="本人样本"):
            ev._run_inner(regenerate=False)
