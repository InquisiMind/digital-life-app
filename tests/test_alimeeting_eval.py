# -*- coding: utf-8 -*-
"""公开数据集基准（tools/voice-eval/alimeeting_eval.py）单测（2026-12-18）。

测不碰模型的部分：标注解析、片段挑选、打分与统计的纯函数、结果能不能写成 json，
再用一套造出来的小数据（每个人一种音高、近讲和远场两路录音）把整个流程走通——
提指纹换成按频段取特征的假函数，不加载真实模型；真实模型的跑法见
tools/voice-eval/README.md，不在 CI 里跑。
"""
from __future__ import annotations

import importlib.util
import json
import logging
import sys
import wave
from pathlib import Path

import numpy as np
import pytest

_PATH = Path(__file__).resolve().parents[1] / "tools" / "voice-eval" / "alimeeting_eval.py"
_spec = importlib.util.spec_from_file_location("alimeeting_eval", _PATH)
ev = importlib.util.module_from_spec(_spec)
sys.modules["alimeeting_eval"] = ev
_spec.loader.exec_module(ev)
logging.disable(logging.NOTSET)   # 工具一导入就全局关日志，别带进别的测试

SR = ev.SR


def _vec(*coords: float) -> np.ndarray:
    v = np.array(coords, dtype=np.float64)
    return v / np.linalg.norm(v)


def _person(n_near: int, n_far: int, base: np.ndarray, seed: int = 0) -> dict:
    """一个人的各类句子：base 方向加一点抖动；db_ 类是音量。"""
    rng = np.random.default_rng(seed)
    rec: dict = {}
    for key, n in (("near", n_near), ("far", n_far), ("mixed_near", 0), ("mixed_far", 0)):
        embs = [_vec(*(base + rng.normal(0, 0.05, base.size))) for _ in range(n)]
        rec[key], rec[f"db_{key}"] = embs, [-30.0 - 8 * (key.endswith("far"))] * n
    return rec


# ── 标注解析、片段挑选 ────────────────────────────────────────────────────


def test_parse_tg_keeps_times_only_and_drops_empty_or_tiny_intervals(tmp_path: Path) -> None:
    tg = tmp_path / "R1_M1.TextGrid"
    tg.write_text(
        'File type = "ooTextFile"\nObject class = "TextGrid"\n\nxmin = 0\nxmax = 12\ntiers? <exists>\n'
        'size = 2\nitem []\n'
        '    item [1]:\n        class = "IntervalTier"\n        name = "N_SPK1"\n        xmin = 0\n        xmax = 12\n'
        '        intervals: size = 3\n'
        '        intervals [1]:\n            xmin = 0\n            xmax = 1.0\n            text = ""\n'
        '        intervals [2]:\n            xmin = 1.0\n            xmax = 5.5\n            text = "占位甲"\n'
        '        intervals [3]:\n            xmin = 5.5\n            xmax = 6.0\n            text = "<eps>"\n'
        '    item [2]:\n        class = "IntervalTier"\n        name = "N_SPK2"\n        xmin = 0\n        xmax = 12\n'
        '        intervals: size = 2\n'
        '        intervals [1]:\n            xmin = 5.5\n            xmax = 5.65\n            text = "占位乙"\n'
        '        intervals [2]:\n            xmin = 6\n            xmax = 9\n            text = "占位丙"\n',
        encoding="utf-8",
    )
    tiers = ev.parse_tg(tg)
    assert tiers == {"N_SPK1": [(1.0, 5.5)], "N_SPK2": [(6.0, 9.0)]}   # 空的、<eps>、不到 0.2 秒的都不要


def test_free_and_overlap_ranges_split_a_turn_around_other_speakers() -> None:
    mine = [(0.0, 12.0), (20.0, 21.5)]
    others = [(3.0, 4.0), (8.0, 13.0)]
    # 0~12 这段被别人切成三截，中间那截（4~8）和头一截（0~3）够长，尾一截不够；20~21.5 不到 3 秒
    assert ev.free_ranges(mine, others) == [(0.0, 3.0), (4.0, 8.0)]
    assert ev.overlap_ranges(mine, others) == [(8.0, 12.0)]           # 同时说够 3 秒的只有 8~12；3~4 那下不够
    assert ev.overlap_ranges(mine, [(2.0, 5.0)]) == [(2.0, 5.0)]        # 正好 3 秒算；再短一点（2.5 秒）不算
    assert ev.overlap_ranges(mine, [(2.0, 4.5)]) == []
    assert ev.free_ranges([(0.0, 5.0)], []) == [(0.0, 5.0)]


def test_pick_spreads_over_time_and_truncates_each_to_seg_s() -> None:
    ranges = [(i * 10, i * 10 + 9) for i in range(9)]
    got = ev.pick(ranges, 3, 4.0)
    assert got == [(0, 4), (30, 34), (60, 64)]                       # 摊开取，每段只留前 4 秒
    assert ev.pick(ranges, 100, 4.0) == [(a, a + 4) for a, _b in ranges]
    assert ev.pick([], 3, 4.0) == []


def test_level_db_is_rms_relative_to_full_scale() -> None:
    assert ev.level_db(np.array([32767, -32767] * 8, dtype=np.int16)) == pytest.approx(0.0, abs=0.01)
    assert ev.level_db(np.array([3277, -3277] * 8, dtype=np.int16)) == pytest.approx(-20.0, abs=0.05)
    assert ev.level_db(np.zeros(8, dtype=np.int16)) < -90


# ── 统计的纯函数 ──────────────────────────────────────────────────────────


def _three_people_two_rooms() -> dict:
    a, b, c, d = _vec(1, 0, 0, 0), _vec(0, 1, 0, 0), _vec(0, 0, 1, 0), _vec(0, 0, 0, 1)
    return {("R1_M1", "N_SPK1"): _person(6, 6, a, 1), ("R1_M1", "N_SPK2"): _person(6, 6, b, 2),
            ("R1_M2", "N_SPK3"): _person(6, 6, c, 3), ("R1_M2", "N_SPK4"): _person(2, 2, d, 4)}


def test_build_rows_counts_every_class_and_never_compares_a_sentence_to_itself() -> None:
    per = _three_people_two_rooms()
    rows = ev.build_rows(per, "near+far")
    counts: dict = {}
    for r in rows:
        counts[r["cls"]] = counts.get(r["cls"], 0) + 1
    assert counts == {"me_near": 20, "me_far": 20, "other_near": 20, "other_far": 20}   # 6+6+6+2 句，各有近、远两路
    assert all(r["score"] is not None for r in rows)
    # 声音互相垂直的人：我 ≥ 0.95、别人 ≈ 0
    assert min(r["score"] for r in rows if r["cls"].startswith("me_")) > 0.95
    assert max(abs(r["score"]) for r in rows if r["cls"].startswith("other_")) < 0.2
    # 近讲不到两句话的人，声纹只用近讲建时进不了表；近讲 + 远场一起建能进（同场没有别人，只有「我」的 4 句）
    tiny = {("R1_M1", "N_SPK1"): _person(1, 3, _vec(1, 0, 0, 0))}
    assert ev.build_rows(tiny, "near") == [] and len(ev.build_rows(tiny, "near+far")) == 4


def test_one_vs_all_and_identify_separate_distinct_voices_and_stay_json_writable() -> None:
    per = _three_people_two_rooms()
    one = ev.one_vs_all(per)
    assert [r["who"] for r in one] == ["N_SPK1", "N_SPK2", "N_SPK3", "N_SPK4"]
    assert all(r["errors"] == 0 and r["me_min"] > 0.9 and r["other_max"] < 0.3 for r in one)
    assert all(a[1] == 0 and a[3] == 0 for r in one for a in r["at"])      # 三条线下我漏 0、别人进 0
    # 别人 = 除他以外的所有人（不分会议）：SPK1 看到 12 + 12 + 4 = 28 句
    assert one[0]["n_other"] == 28 and one[0]["n_me"] == 12

    ident = ev.identify(per)
    assert ident["people"] == 3                                   # 近讲不到 4 句的那个人不进这项
    assert ident["skipped"] == [{"m": "R1_M2", "who": "N_SPK4", "near": 2, "far": 2}]
    assert ident["near"]["correct"] == ident["near"]["n"] == 18   # 3 个人 × 6 句，每句都被认一次
    assert ident["far"]["correct"] == ident["far"]["n"] == 18
    assert all(a == b for pp in ident["per_person"].values() for a, b in pp.values())
    json.dumps({"one": one, "identify": ident, "enroll": ev.enroll_size(per, draws=2)})   # 键都得是字符串


def test_identify_reports_who_was_mistaken_for_whom() -> None:
    same = _vec(0.7, 0.7, 0, 0)
    per = {("R1_M1", "N_SPK1"): _person(6, 6, same, 5), ("R1_M1", "N_SPK2"): _person(6, 6, same, 5),
           ("R1_M1", "N_SPK3"): _person(6, 6, _vec(0, 0, 1, 0), 6)}
    ident = ev.identify(per)
    wrong = sum(v[0] for pp in ident["per_person"].values() for v in pp.values())
    assert ident["near"]["n"] == 18 and ident["near"]["correct"] + ident["far"]["correct"] == wrong
    # 两个声音一样的人：每次都被归到编号靠后的那个（分数打平按名字排）；第三个人全对
    assert set(ident["confusion"]) == {"N_SPK1→N_SPK2"}
    assert ident["per_person"]["N_SPK3"] == {"near": [6, 6], "far": [6, 6]}


def test_enroll_size_covers_every_n_and_reports_both_sides() -> None:
    res = ev.enroll_size(_three_people_two_rooms(), draws=3)
    assert [r["n"] for r in res] == list(ev.ENROLL_NS)
    assert res[0]["people"] == 3 and res[0]["draws"] == 3                   # 近讲、远场各够 6 句的三个人
    for r in res:
        for t in ev.MAIN_LINES:
            cell = r["cells"][str(t)]
            assert set(cell) == {"me_near", "me_far", "other_near", "other_far"}
            assert cell["me_near"][0] == cell["me_far"][0] == 0            # 我漏 0
            assert cell["other_near"][1] > 0 and cell["other_far"][1] > 0  # 同场别人的句子进了考题
    assert ev.summarize_enroll([]) is None and ev.summarize_enroll([{"people": 0}]) is None


def test_main_without_arguments_prints_the_manual() -> None:
    assert ev.main(["alimeeting_eval.py"]) == 2


def test_extract_says_which_directory_or_file_is_missing(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="没找到"):
        ev.extract(tmp_path, 12, 6.0, 0, tmp_path / "c.npz")
    far, near = tmp_path / "S" / "S_far" / "audio_dir", tmp_path / "S" / "S_near" / "audio_dir"
    far.mkdir(parents=True)
    with pytest.raises(SystemExit, match="近讲录音目录"):
        ev.extract(tmp_path, 12, 6.0, 0, tmp_path / "c.npz")
    near.mkdir(parents=True)
    _write_wav(far / "R1_M1_MS1.wav", [np.zeros(SR)])
    (far.parent / "textgrid_dir").mkdir()
    (far.parent / "textgrid_dir" / "R1_M1.TextGrid").write_text(
        _textgrid({"N_SPK1": [(0.0, 1.0)]}, 1.0), encoding="utf-8")
    with pytest.raises(SystemExit, match="R1_M1 里 N_SPK1 的近讲录音"):
        ev.extract(tmp_path, 12, 6.0, 0, tmp_path / "c.npz")
    assert not (tmp_path / "c.npz").exists()                       # 出错时不留半截缓存


# ── 整个流程走通（假数据 + 假指纹） ────────────────────────────────────────

def _tone(freq: float, seconds: float, amp: float, noise: float, rng: np.random.Generator) -> np.ndarray:
    t = np.arange(int(seconds * SR)) / SR
    x = amp * np.sin(2 * np.pi * freq * t) + 0.2 * amp * np.sin(4 * np.pi * freq * t)
    return (x + rng.normal(0, noise, t.size)).astype(np.float64)


def _write_wav(path: Path, channels: list[np.ndarray]) -> None:
    data = np.stack(channels, axis=1)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(len(channels))
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(np.clip(data, -32768, 32767).astype(np.int16).tobytes())


def _textgrid(speech: dict[str, list[tuple[float, float]]], end: float) -> str:
    head = 'File type = "ooTextFile"\nObject class = "TextGrid"\n\nxmin = 0\nxmax = {end}\ntiers? <exists>\n' \
           'size = {n}\nitem []\n'
    parts = [head.format(end=end, n=len(speech))]
    for i, (who, ivs) in enumerate(speech.items(), 1):
        parts.append(f'    item [{i}]:\n        class = "IntervalTier"\n        name = "{who}"\n'
                     f'        xmin = 0\n        xmax = {end}\n        intervals: size = {len(ivs) + 1}\n')
        for j, (a, b) in enumerate(ivs, 1):
            parts.append(f"        intervals [{j}]:\n            xmin = {a}\n            xmax = {b}\n            text = \"占位\"\n")
        parts.append(f"        intervals [{len(ivs) + 1}]:\n            xmin = {ivs[-1][1]}\n            xmax = {end}\n            text = \"\"\n")
    return "".join(parts)


def _fake_embed(pcm: bytes) -> np.ndarray | None:
    """假指纹：9 个频段的能量取对数再归一——音高不同的人互相垂直，近讲/远场同一个人方向相同。"""
    x = np.frombuffer(pcm, dtype=np.int16).astype(np.float64)
    if x.size < SR // 4 or float(np.sqrt(np.mean(x * x))) < 50:
        return None
    spec = np.abs(np.fft.rfft(x * np.hanning(x.size)))
    freqs = np.fft.rfftfreq(x.size, 1 / SR)
    bands = np.array([spec[(freqs >= lo) & (freqs < lo + 100)].sum() for lo in range(100, 1000, 100)])
    return bands / np.linalg.norm(bands)


def _make_dataset(root: Path) -> None:
    rng = np.random.default_rng(7)
    meetings = {
        "R1_M1": {"N_SPK1": 150.0, "N_SPK2": 350.0, "N_SPK3": 550.0},
        "R1_M2": {"N_SPK4": 750.0, "N_SPK5": 950.0},
    }
    for m, speakers in meetings.items():
        speech: dict[str, list[tuple[float, float]]] = {}
        cur = 1.0
        for who in speakers:                                   # 每人 4 段 3.5 秒的干净片段，首尾不挨着
            speech[who] = [(cur + k * 4.5, cur + k * 4.5 + 3.5) for k in range(4)]
            cur += 4 * 4.5 + 1
        if len(speakers) == 3:                                 # 第一场末尾：头两个人同时说 4 秒
            a, b = list(speakers)[:2]
            for who in (a, b):
                speech[who].append((cur, cur + 4.0))
            cur += 5.0
        end = cur
        far = root / "Set" / "Set_far" / "audio_dir"
        near = root / "Set" / "Set_near" / "audio_dir"
        far.mkdir(parents=True, exist_ok=True)
        near.mkdir(parents=True, exist_ok=True)
        _textgrid_path = root / "Set" / "Set_far" / "textgrid_dir" / f"{m}.TextGrid"
        _textgrid_path.parent.mkdir(parents=True, exist_ok=True)
        _textgrid_path.write_text(_textgrid(speech, end), encoding="utf-8")
        far_mix = np.zeros(int(end * SR))
        for who, freq in speakers.items():
            own = np.zeros(int(end * SR))
            for a, b in speech[who]:
                i, n = int(a * SR), int((b - a) * SR)
                own[i:i + n] += _tone(freq, b - a, 8000, 30, rng)
                far_mix[i:i + n] += _tone(freq, b - a, 3000, 300, rng)
            _write_wav(near / f"{m}_{who}.wav", [own])            # 近讲文件名 = 会议_N_SPKx，和标注里的名字对得上
        _write_wav(far / f"{m}_MS1.wav", [far_mix, far_mix])   # 远场两个通道，取第 1 个


def test_whole_run_on_a_made_up_dataset_then_reuses_the_cache(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr("infrastructure.perception.voiceprint.embed", _fake_embed)
    data, out = tmp_path / "data", tmp_path / "result.json"
    _make_dataset(data)

    assert ev.main(["alimeeting_eval.py", str(data), str(out), "12", "6", "0"]) == 0
    text = capsys.readouterr().out
    assert "R1_M1: 3 人" in text and "R1_M2: 2 人" in text and "占位" not in text
    cache = out.with_suffix(".n12-s6-c0.npz")
    assert cache.exists()
    first = json.loads(out.read_text(encoding="utf-8"))
    assert first["meetings"] == 2 and first["people"] == 5
    for mode in ev.REF_MODES:
        assert all(st["errors"] == 0 for st in first[mode]["stats"].values())
    assert first["one_vs_all"]["clean"] == 5
    assert first["identify"]["near"]["correct"] == first["identify"]["near"]["n"] == 20   # 5 个人 × 4 句
    assert first["identify"]["far"]["correct"] == 20 and first["identify"]["skipped"] == []
    # 同时说的片段（头两个人各一段）：近讲各录各的、仍然很像；远场两路混在一起、没那么像
    rows = first["near+far"]["rows"]
    mixed = {c: [r["score"] for r in rows if r["cls"] == c] for c in ("mixed_near", "mixed_far")}
    assert len(mixed["mixed_near"]) == 2 and min(mixed["mixed_near"]) > 0.95
    assert len(mixed["mixed_far"]) == 2 and max(mixed["mixed_far"]) < 0.9 < min(mixed["mixed_near"])
    assert [r["n"] for r in first["enroll"]] == [2, 4, 6, 8, 12]

    # 第二遍直接用缓存，数字一样（随机抽的种子固定；指纹从缓存读回后末位会差 1e-16，只比到小数点后 9 位）
    assert ev.main(["alimeeting_eval.py", str(data), str(out), "12", "6", "0"]) == 0
    assert "用缓存" in capsys.readouterr().out
    second = json.loads(out.read_text(encoding="utf-8"))
    tally = lambda r: (r["who"], r["errors"], r["at"])   # noqa: E731
    assert [tally(r) for r in second["one_vs_all"]["rows"]] == [tally(r) for r in first["one_vs_all"]["rows"]]
    for key in ("near", "far", "per_person", "skipped", "confusion"):
        assert second["identify"][key] == first["identify"][key]
    assert second["enroll"] == first["enroll"]
    score = lambda r: (r["who"], r["cls"], round(r["score"], 9))   # noqa: E731
    assert [score(r) for r in second["near+far"]["rows"]] == [score(r) for r in first["near+far"]["rows"]]
