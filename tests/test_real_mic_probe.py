# -*- coding: utf-8 -*-
"""真机声纹体检（tools/voice-eval/real_mic_probe.py）纯函数单测（2026-12-16）。

只测不碰模型的纯函数：切句、成绩、不确定带、归堆、没录说话人身份句子的
分类、判读、音频进出。真实模型的跑法走命令行人工触发（见
tools/voice-eval/README.md），不在 CI 里跑。
"""
import importlib.util
import shutil
import sys
import wave
from pathlib import Path

import numpy as np
import pytest

_PATH = Path(__file__).resolve().parents[1] / "tools" / "voice-eval" / "real_mic_probe.py"
_spec = importlib.util.spec_from_file_location("real_mic_probe", _PATH)
probe = importlib.util.module_from_spec(_spec)
sys.modules["real_mic_probe"] = probe   # dataclass 解析注解要在 sys.modules 里找得到本模块
_spec.loader.exec_module(probe)


def _seg(role: str = "me", source: str = "f", index: int = 1, dur: float = 2.0) -> "probe.Segment":
    start = int((index - 1) * 10 * probe.SR)
    return probe.Segment(role=role, source=source, index=index, start=start,
                         end=start + int(dur * probe.SR), split=False)


def _scored(role: str, a: float, b: float, index: int = 1, dur: float = 2.0) -> "probe.Scored":
    return probe.Scored(_seg(role, index=index, dur=dur), a, b)


def _vec(*coords: float) -> np.ndarray:
    v = np.array(coords, dtype=np.float32)
    return v / np.linalg.norm(v)


# ── 切句 ──────────────────────────────────────────────────────────────────


def test_merge_regions_bridges_short_gaps_and_trims_trailing_silence() -> None:
    flags = np.array([True] * 30 + [False] * 10 + [True] * 30)
    assert probe.merge_regions(flags, gap=14) == [(0, 70)]
    assert probe.merge_regions(flags, gap=5) == [(0, 30), (40, 70)]
    assert probe.merge_regions(np.array([True] * 10 + [False] * 40), gap=3) == [(0, 10)]
    assert probe.merge_regions(np.zeros(20, dtype=bool), gap=3) == []


def test_cut_regions_drops_short_and_splits_long_evenly() -> None:
    out, dropped = probe.cut_regions([(0, 5), (100, 130), (200, 310)], min_len=10, max_len=40)
    assert dropped == 1
    # 110 帧的长段等分成三段（37/36/37），标 split；30 帧的原样保留
    assert out == [(100, 130, False), (200, 237, True), (237, 273, True), (273, 310, True)]


def test_frame_flags_is_one_decision_per_window() -> None:
    samples = np.zeros(probe.WINDOW * 3, dtype=np.int16)
    samples[probe.WINDOW:probe.WINDOW + 10] = 500

    def first_sample_loud(pcm: bytes) -> bool:
        return int(np.frombuffer(pcm, dtype=np.int16)[0]) > 100

    assert probe.frame_flags(samples, first_sample_loud).tolist() == [False, True, False]
    with pytest.raises(probe.ProbeError, match="语音检测不可用"):
        probe.frame_flags(samples, lambda pcm: None)


# ── 成绩 ──────────────────────────────────────────────────────────────────


def test_make_run_enrolls_first_k_and_scores_max_over_anchors() -> None:
    me = [probe.Embedded(_seg("me", index=i + 1), e)
          for i, e in enumerate([_vec(1, 0), _vec(1, 0.1), _vec(1, 0.2)])]
    other = [probe.Embedded(_seg("other", index=i + 1), e)
             for i, e in enumerate([_vec(0, 1), _vec(0.1, 1), _vec(-0.1, 1)])]

    run = probe.make_run(me, other, 1)
    assert run is not None and run.k == 1
    assert [len(run.test["me"]), len(run.test["other"])] == [2, 2]
    first = run.test["me"][0]
    assert first.seg.index == 2                       # 建档句不当考题
    assert first.a == pytest.approx(float(_vec(1, 0.1) @ _vec(1, 0)))
    assert first.b == pytest.approx(float(_vec(1, 0.1) @ _vec(0, 1)))
    # 用 2 句建档：考题只剩各 1 句，像我的程度取两条建档里更像的那条
    run2 = probe.make_run(me, other, 2)
    assert run2 is not None and [len(run2.test["me"]), len(run2.test["other"])] == [1, 1]
    assert run2.test["other"][0].a == pytest.approx(
        max(float(_vec(-0.1, 1) @ _vec(1, 0)), float(_vec(-0.1, 1) @ _vec(1, 0.1))))
    assert probe.make_run(me, other, 3) is None       # 没有剩余考题


def test_disc_stats_counts_errors_per_side_and_ties_lose() -> None:
    me = [_scored("me", 0.6, 0.5, 1), _scored("me", 0.3, 0.4, 2), _scored("me", 0.5, 0.5, 3)]
    other = [_scored("other", 0.2, 0.7, 1), _scored("other", 0.6, 0.5, 2)]
    disc = probe.disc_stats(me, other)
    assert (disc["n_me"], disc["n_other"], disc["err_me"], disc["err_other"]) == (3, 2, 2, 1)
    # 对的那一侧为正：平局是 0
    assert disc["margins"] == pytest.approx([0.1, -0.1, 0.0, 0.5, -0.1])


def test_verification_stats_strict_line_is_highest_impostor() -> None:
    me = [_scored("me", a, 0.1, i + 1) for i, a in enumerate([0.8, 0.5, 0.3])]
    other = [_scored("other", a, 0.9, i + 1) for i, a in enumerate([0.4, 0.6, 0.2])]
    ver = probe.verification_stats(me, other)
    assert ver["strict_threshold"] == pytest.approx(0.6)
    assert ver["me_blocked_strict"] == 2                  # 0.5、0.3 低于最严线
    assert (ver["far_product"], ver["frr_product"]) == (1, 1)   # 产品旧线 0.45：0.6 误收，0.3 被拦
    assert ver["eer"] is not None and 0.0 <= ver["eer"] <= 1.0


def test_margin_bands_reports_covered_errors_and_uncertain_share() -> None:
    rows = probe.margin_bands([0.3, -0.02, 0.08, 0.0, 0.5], bands=(0.05, 0.10))
    assert [(r["errors_covered"], r["uncertain"]) for r in rows] == [(2, 2), (2, 3)]


def test_unlabeled_counts_margin_first_then_how_well_it_matches() -> None:
    rows = [
        _scored("turns", 0.90, 0.20, 1),   # 更像我，像得正常
        _scored("turns", 0.20, 0.85, 2),   # 更像旁人，像得正常
        _scored("turns", 0.50, 0.55, 3),   # 和两个人分数差不多
        _scored("turns", 0.40, 0.10, 4),   # 更像我，但像得比平时差
        _scored("turns", 0.05, 0.20, 5),   # 更像旁人，但连最严线都没过
    ]
    counts = probe.unlabeled_counts(rows, strict_me=0.3, strict_other=0.3,
                                    me_low=0.8, other_low=0.8)
    assert counts == {"uncertain": 1, "me": 1, "me_degraded": 1, "me_neither": 0,
                      "other": 1, "other_degraded": 0, "other_neither": 1}


# ── 归堆 ──────────────────────────────────────────────────────────────────


def _two_groups_interleaved() -> list[np.ndarray]:
    a = [_vec(1, y) for y in (0.0, 0.1, -0.1, 0.05)]
    b = [_vec(y, 1) for y in (0.0, 0.1, -0.1, 0.05)]
    return [v for pair in zip(a, b, strict=True) for v in pair]


def test_cluster_ahc_separates_two_groups_and_numbers_by_first_appearance() -> None:
    embs = _two_groups_interleaved()
    labeled = ["me", "other"] * 4
    assign = probe.cluster_ahc(embs, theta=0.5)
    assert assign == [1, 2] * 4
    assert probe.cluster_purity(assign, labeled) == pytest.approx(1.0)
    assert probe.cluster_ahc(embs, theta=0.0) == [1] * 8    # 线压到 0：两堆整体有点像就并
    assert probe.cluster_ahc([], theta=0.5) == []


def test_cluster_online_opens_a_new_pile_when_not_similar_enough() -> None:
    embs = _two_groups_interleaved()
    assert probe.cluster_online(embs, theta=0.5) == [1, 2] * 4
    # 平均指纹会随入堆的句子漂：(1,0)+(1,1) 之后堆的平均方向约 (0.92,0.38)，
    # (0,1) 和它像到 0.38——线放低到这以下就被并进去
    chain = [_vec(1, 0), _vec(1, 1), _vec(0, 1)]
    assert probe.cluster_online(chain, theta=0.6) == [1, 1, 2]
    assert probe.cluster_online(chain, theta=0.3) == [1, 1, 1]


def test_cluster_purity_ignores_unlabeled_and_handles_empty() -> None:
    assert probe.cluster_purity([1, 1, 2, 2], ["me", "me", "other", "other"]) == pytest.approx(1.0)
    assert probe.cluster_purity([1, 1, 1], ["me", "other", None]) == pytest.approx(0.5)
    assert probe.cluster_purity([1, 1], [None, None]) is None


# ── 判读 / 跨文件 ─────────────────────────────────────────────────────────


def test_verdict_follows_the_stated_reading_lines() -> None:
    def disc(err_me: int, err_other: int, n_me: int = 10) -> dict:
        return {"n_me": n_me, "n_other": 10, "err_me": err_me, "err_other": err_other}

    assert probe.verdict(disc(0, 1), {"me_blocked_strict": 1}) == probe.VERDICT_CLEAR
    assert probe.verdict(disc(2, 0), {"me_blocked_strict": 3}) == probe.VERDICT_FAIR
    assert probe.verdict(disc(4, 0), {"me_blocked_strict": 0}) == probe.VERDICT_POOR
    assert probe.verdict(disc(0, 0), {"me_blocked_strict": 5}) == probe.VERDICT_POOR
    assert probe.verdict(disc(0, 0, n_me=5), {"me_blocked_strict": 0}).startswith("样本太少")
    assert probe.verdict(disc(0, 0), {"me_blocked_strict": None}).startswith("样本太少")


def test_cross_file_rows_examines_only_later_files() -> None:
    me = [probe.Embedded(_seg("me", source=s, index=i + 1), _vec(1, 0.05 * i))
          for i, s in enumerate(["a", "a", "a", "b", "b"])]
    other = [probe.Embedded(_seg("other", source="o", index=i + 1), _vec(0.05 * i, 1))
             for i in range(4)]
    run = probe.make_run(me, other, 3)
    assert run is not None
    rows = probe._cross_file_rows(run, {"me": me, "other": other}, 0.3, 0.3)
    # 旁人只有一个文件：不出这一行；我只考第二个文件的 2 句，全对
    assert [(r["role"], r["file"], r["n"], r["errors"], r["blocked"]) for r in rows] == [
        ("me", "a", 2, 0, 0)]


# ── 音频进出 / 排版 ───────────────────────────────────────────────────────


def _write_wav(path: Path, samples: np.ndarray, *, rate: int = probe.SR, channels: int = 1) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(samples.astype(np.int16).tobytes())


def test_expand_paths_sorts_by_name_and_rejects_missing(tmp_path: Path) -> None:
    _write_wav(tmp_path / "2.wav", np.zeros(probe.SR, dtype=np.int16))
    _write_wav(tmp_path / "1.wav", np.zeros(probe.SR, dtype=np.int16))
    (tmp_path / "notes.txt").write_text("不是音频", encoding="utf-8")
    assert [p.name for p in probe.expand_paths([str(tmp_path)])] == ["1.wav", "2.wav"]
    assert [p.name for p in probe.expand_paths([str(tmp_path / "2.wav")])] == ["2.wav"]
    with pytest.raises(probe.ProbeError, match="找不到音频文件"):
        probe.expand_paths([str(tmp_path / "nope.wav")])
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(probe.ProbeError, match="目录里没有音频文件"):
        probe.expand_paths([str(empty)])


def test_load_16k_mono_reads_canonical_wav_and_rejects_tiny_audio(tmp_path: Path) -> None:
    _write_wav(tmp_path / "ok.wav", np.zeros(probe.SR, dtype=np.int16))
    assert probe.load_16k_mono(tmp_path / "ok.wav").size == probe.SR
    _write_wav(tmp_path / "tiny.wav", np.zeros(probe.SR // 2, dtype=np.int16))
    with pytest.raises(probe.ProbeError, match="音频太短"):
        probe.load_16k_mono(tmp_path / "tiny.wav")


def _speech_then_silence(speech_s: float, silence_s: float = 1.0) -> np.ndarray:
    return np.concatenate([np.full(int(speech_s * probe.SR), 1000, dtype=np.int16),
                           np.zeros(int(silence_s * probe.SR), dtype=np.int16)])


def _loud_first_sample(pcm: bytes) -> bool:
    return bool(np.frombuffer(pcm, dtype=np.int16)[0])


def test_collect_roles_leaves_unrecorded_optional_roles_empty(tmp_path: Path) -> None:
    """只给「我」「旁人」是最常用法：没录的轮流/同时说是留空，不是报错。"""
    _write_wav(tmp_path / "1-me.wav", _speech_then_silence(2.0))
    _write_wav(tmp_path / "1-other.wav", _speech_then_silence(1.5))
    segs, audio, inputs = probe.collect_roles(
        {"me": [str(tmp_path / "1-me.wav")], "other": [str(tmp_path / "1-other.wav")]},
        _loud_first_sample, gap_s=0.45, min_s=0.6, max_s=8.0)
    assert [len(segs[role]) for role in probe.ROLES] == [1, 1, 0, 0]
    assert segs["me"][0].duration == pytest.approx(2.0, abs=0.05)
    assert inputs["turns"] == {"files": 0, "seconds": 0.0, "segments": 0, "dropped_short": 0}
    assert set(audio) == {("me", "1-me"), ("other", "1-other")}


def test_collect_roles_rejects_missing_and_speechless_recordings(tmp_path: Path) -> None:
    _write_wav(tmp_path / "1-me.wav", _speech_then_silence(2.0))
    _write_wav(tmp_path / "1-other.wav", np.zeros(probe.SR * 3, dtype=np.int16))
    with pytest.raises(probe.ProbeError, match="「旁人」的录音里没切出句子"):
        probe.collect_roles(
            {"me": [str(tmp_path / "1-me.wav")], "other": [str(tmp_path / "1-other.wav")]},
            _loud_first_sample, gap_s=0.45, min_s=0.6, max_s=8.0)
    with pytest.raises(probe.ProbeError, match="必须给"):
        probe.collect_roles({"me": [str(tmp_path / "1-me.wav")]},
                            _loud_first_sample, gap_s=0.45, min_s=0.6, max_s=8.0)


@pytest.mark.skipif(shutil.which("afconvert") is None, reason="需要 macOS 自带的 afconvert")
def test_load_16k_mono_converts_other_formats(tmp_path: Path) -> None:
    t = np.arange(44100) / 44100.0
    stereo = np.stack([np.sin(2 * np.pi * 220 * t)] * 2, axis=1) * 3000
    src = tmp_path / "stereo.wav"
    _write_wav(src, stereo, rate=44100, channels=2)
    out = probe.load_16k_mono(src)
    assert out.size == pytest.approx(probe.SR, abs=probe.SR * 0.02)


def test_cell_pads_by_display_width() -> None:
    assert probe._cell("我", 4) == "我  "            # 中文占两格
    assert probe._cell("ab", 4, right=True) == "  ab"
    assert probe._cell("三个人", 4) == "三个人"       # 超宽不截断
