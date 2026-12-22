# -*- coding: utf-8 -*-
"""话语存档（标注用）契约测试（2026-12-17 zhp「说完话顺手标一下，后台自动加工」）。

不变量：
  1. 开关：系统设置 → 语音「话语存档」，落 config/local.yaml，默认关；关着不存音频，
     改了设置不用重启；读不了 = 关
  2. 存档：一行账本对应一个 WAV，内容与句切片逐字节一致 + 索引一行；绝不抛
  3. 标注：按账本行号存，永不自动删；空 = 取消；坏文件挪开留证不覆盖
  4. 成绩单：只出数字不改线上判断；分开 / 重叠 / 样本太少三种情形各自说清楚；
     判定只比声纹，音量只用来分档给人看
  5. 钩子：声纹关着（真机现状）也攒音频；整句不裁尾；静默期汇总行不收；
     旧 hover 标注不被带出来
  6. 三处对得上：登记的落盘位置 = 运行时读的叶子 = 页面回填/保存的键
  7. 定时：有新标注才算；出错只记警告不拖累别的实例
"""
from __future__ import annotations

import json
import math
import re
import threading
import time
import wave
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from infrastructure.perception import utterance_archive as ua

_REPO = Path(__file__).resolve().parents[1]
_AMP_DB = 20 * math.log10(6000 / math.sqrt(2) / 32768)   # _tone 缺省幅度的响度


def _tone(seconds: float, amp: int = 6000, tag: int = 1) -> bytes:
    """合成 16k s16le 正弦波；首个样本写成 tag（桩声纹靠它分「是谁」）。"""
    n = int(seconds * ua.RATE)
    x = (amp * np.sin(2 * math.pi * 220 * np.arange(n) / ua.RATE)).astype(np.int16)
    if n:
        x[0] = tag
    return x.tobytes()


@pytest.fixture
def root(tmp_path, monkeypatch):
    """数据根指到 tmp：存档目录、系统设置文件（config/local.yaml）都落在里面。"""
    monkeypatch.setattr(
        "infrastructure.config.get_project_root", lambda: tmp_path, raising=False)
    monkeypatch.setattr(ua, "get_system_config_path",
                        lambda: tmp_path / "config" / "local.yaml")
    ua._switch_cache.clear()
    yield tmp_path
    ua._switch_cache.clear()


@pytest.fixture
def set_switch(root):
    """写系统设置里的开关。"""
    def set(value) -> Path:
        path = root / "config" / "local.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "perception:\n  stream_asr:\n    provider: volc_sauc\n"
            f"    archive: {value}\n", encoding="utf-8")
        return path
    return set


@pytest.fixture
def on(set_switch):
    set_switch("true")
    return None


def _base(iid: str = "inst-arc") -> Path:
    return ua.archive_dir(iid)


def _frames(path: Path) -> bytes:
    with wave.open(str(path), "rb") as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, ua.RATE)
        return w.readframes(w.getnframes())


def _fake_embed(pcm: bytes) -> np.ndarray:
    """桩声纹：首个样本=1 归一伙、=2 归另一伙，第二维随长度微动。"""
    tag = int(np.frombuffer(pcm[:2], dtype=np.int16)[0])
    v = np.zeros(8)
    v[0] = 1.0 if tag == 1 else -1.0
    v[1] = ((len(pcm) // 3200) % 7 - 3) * 0.1
    return v / np.linalg.norm(v)


def _fill_two_speakers(iid: str = "inst-arc", n: int = 10,
                       other_tags: tuple[int, ...] | None = None) -> None:
    """n 句「是我」+ n 句「不是我」，都带音频、都标好。行号：我 1..n，不是我 n+1..2n。

    other_tags：每句「不是我」音频里的 tag（缺省全是 2=另一伙；混进一个 1 =
    有一句旁人的话听起来像「我」）。
    """
    for i in range(1, n + 1):
        ua.capture(iid, i, f"我的第{i}句。", "说话人",
                   _tone(2.5 + 0.1 * (i % 7), tag=1), at=1_700_000_000 + i * 60)
        ua.set_label(iid, i, "me")
    tags = other_tags or (2,) * n
    for j in range(1, n + 1):
        rid = n + j
        ua.capture(iid, rid, f"旁人的第{j}句。", "说话人",
                   _tone(2.5 + 0.1 * (j % 5), tag=tags[j - 1]),
                   at=1_700_000_000 + (n + j) * 60)
        ua.set_label(iid, rid, "other")


# ── 1. 开关 ─────────────────────────────────────────────────────────────


def test_switch_off_by_default_writes_nothing(root):
    assert ua.capturing() is False
    assert ua.capture("inst-arc", 1, "你好。", "说话人", _tone(3.0)) is False
    assert not (root / "apps").exists()   # 关着连目录都不建


def test_switch_follows_the_settings_file_without_restart(root, set_switch):
    set_switch("false")
    assert ua.capturing() is False
    set_switch("true")
    assert ua.capturing() is True          # 没重启，只改了文件
    set_switch("yes")
    assert ua.capturing() is True
    set_switch("false")
    assert ua.capturing() is False
    (root / "config" / "local.yaml").unlink()
    assert ua.capturing() is False         # 文件没了 = 关


def test_switch_unreadable_is_off(root, set_switch, caplog):
    path = set_switch("true")
    path.write_text("perception: [unclosed", encoding="utf-8")
    with caplog.at_level("WARNING"):
        assert ua.capturing() is False
        assert ua.capture("inst-arc", 1, "你好。", "说话人", _tone(3.0)) is False
    assert caplog.text.count("utterance archive switch unreadable") == 1   # 按文件版本只报一次


# ── 2. 存档 ─────────────────────────────────────────────────────────────


def test_capture_wav_is_byte_exact_and_indexed(root, on):
    pcm = _tone(1.5)
    assert ua.capture("inst-arc", 7, "帮我查个东西。", "说话人", pcm,
                      at=1_700_000_000.0) is True
    base = _base()
    wav = base / "audio" / "7.wav"
    assert _frames(wav) == pcm              # 录进去的就是送进去的，一个字节不差
    assert [p.name for p in (base / "audio").iterdir()] == ["7.wav"]   # 不留临时文件
    lines = (base / "index.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec == {
        "row_id": 7, "ts": 1_700_000_000.0, "text": "帮我查个东西。", "speaker": "说话人",
        "dur": 1.5, "db": pytest.approx(_AMP_DB, abs=0.2), "quality": "short",
    }
    assert ua.load_index("inst-arc") == {7: rec}


def test_capture_keeps_the_first_audio_for_a_row(root, on):
    ua.capture("inst-arc", 7, "第一遍。", "说话人", _tone(2.5))
    ua.capture("inst-arc", 7, "又来一遍。", "说话人", _tone(3.5))
    assert len(_frames(_base() / "audio" / "7.wav")) == int(2.5 * 32000)
    assert ua.load_index("inst-arc")[7]["text"] == "又来一遍。"   # 索引取最后一次


def test_capture_rejects_bad_input(root, on):
    pcm = _tone(2.5)
    assert ua.capture("inst-arc", None, "x", "", pcm) is False
    assert ua.capture("inst-arc", 0, "x", "", pcm) is False
    assert ua.capture("inst-arc", -3, "x", "", pcm) is False
    assert ua.capture("", 5, "x", "", pcm) is False
    assert ua.capture("inst-arc", 5, "x", "", b"") is False
    assert ua.capture("inst-arc", "abc", "x", "", pcm) is False
    assert not (ua.archive_dir("inst-arc") / "index.jsonl").exists()
    # 奇数个字节：去掉落单的半个采样再存
    assert ua.capture("inst-arc", 5, "x", "", pcm + b"\x01") is True
    assert len(_frames(_base() / "audio" / "5.wav")) == len(pcm)


def test_capture_never_breaks_the_voice_path(root, on, caplog):
    with patch.object(ua, "archive_dir", side_effect=OSError("disk full")):
        with caplog.at_level("WARNING"):
            assert ua.capture("inst-arc", 5, "x", "", _tone(2.5)) is False
    assert "utterance archive capture failed" in caplog.text


def test_load_index_skips_a_half_written_line(root, on):
    ua.capture("inst-arc", 5, "完整的。", "说话人", _tone(2.5))
    with (_base() / "index.jsonl").open("a", encoding="utf-8") as f:
        f.write('{"row_id": 6, "text": "写到一')   # 崩在半路的一行
    assert set(ua.load_index("inst-arc")) == {5}
    assert ua.load_index("nobody") == {}


# ── 3. 标注 ─────────────────────────────────────────────────────────────


def test_label_set_get_clear_by_ledger_row(root, on):
    assert ua.set_label("inst-arc", 42, "me", text="你好。") is True
    got = ua.labels_for("inst-arc")
    assert got[42]["label"] == "me" and got[42]["text"] == "你好。" and got[42]["at"] > 0
    assert ua.set_label("inst-arc", 42, "mixed") is True      # 再点一下换标签
    assert ua.set_label("inst-arc", "43", "other") is True
    assert {k: v["label"] for k, v in ua.labels_for("inst-arc").items()} == {42: "mixed", 43: "other"}
    assert {k: v["label"] for k, v in ua.labels_for("inst-arc", row_ids=[43, 44, "x"]).items()} == {43: "other"}
    assert ua.set_label("inst-arc", 42, "") is True           # 空串 = 取消这一行
    assert set(ua.labels_for("inst-arc")) == {43}
    assert ua.labels_for("") == {} and ua.labels_for("inst-arc", row_ids=[]) == {}


def test_label_rejects_bad_input_and_writes_nothing(root, on):
    assert ua.set_label("inst-arc", 0, "me") is False
    assert ua.set_label("inst-arc", "x", "me") is False
    assert ua.set_label("", 42, "me") is False
    assert ua.set_label("inst-arc", None, "") is False
    assert ua.set_label("inst-arc", 42, "A" * 41) is False      # 名字超长
    assert ua.set_label("inst-arc", 42, "两\n行") is False       # 名字带换行
    assert not (_base() / "labels.json").exists()


def test_label_takes_member_names(root, on):
    """2026-12-21 zhp「标注应该是这个人是声纹的某个人」：标注值可以是成员名，
    原样存（不大小写归一）；保留值 me/mixed/other 大小写归一成小写。"""
    assert ua.set_label("inst-arc", 42, "张三") is True
    assert ua.labels_for("inst-arc")[42]["label"] == "张三"
    assert ua.set_label("inst-arc", 43, "Zhang") is True
    assert ua.labels_for("inst-arc")[43]["label"] == "Zhang"    # 名字不变小写
    assert ua.set_label("inst-arc", 44, "Mixed") is True
    assert ua.labels_for("inst-arc")[44]["label"] == "mixed"    # 保留值归一
    assert ua.set_label("inst-arc", 42, "") is True             # 取消这一行
    assert 42 not in ua.labels_for("inst-arc")


def test_reading_labels_creates_nothing(root, on):
    """历史投影每几秒来问一次标注：只读不能在 apps/ 下造目录（实例目录是扫出来的）。"""
    assert ua.labels_for("nobody") == {} and ua.labels_for("nobody", row_ids=[1, 2]) == {}
    assert not (root / "apps").exists()
    # 只读路径和真存档位置是同一个地方
    assert ua._readonly_dir("inst-arc") == ua.archive_dir("inst-arc")
    ua.set_label("inst-arc", 5, "me")
    assert ua._readonly_dir("inst-arc").joinpath("labels.json").is_file()


def test_labels_work_with_the_switch_off_and_are_never_deleted(root, set_switch):
    set_switch("false")
    assert ua.set_label("inst-arc", 42, "me") is True      # 关着照样能标
    assert ua.capture("inst-arc", 1, "x", "", _tone(2.5)) is False   # 开关关着：不存音频
    for _ in range(3):
        ua.capture("inst-arc", 1, "x", "", _tone(2.5))
        ua.load_index("inst-arc")
    assert ua.labels_for("inst-arc")[42]["label"] == "me"


def test_corrupt_labels_file_is_kept_aside_not_overwritten(root, on, caplog):
    ua.set_label("inst-arc", 1, "me")
    (_base() / "labels.json").write_text("{ not json", encoding="utf-8")
    with caplog.at_level("WARNING"):
        assert ua.set_label("inst-arc", 2, "other") is True
    assert "utterance labels unreadable" in caplog.text
    kept = list(_base().glob("labels.corrupt-*.json"))
    assert len(kept) == 1 and kept[0].read_text(encoding="utf-8") == "{ not json"
    assert set(ua.labels_for("inst-arc")) == {2}


def test_concurrent_label_clicks_do_not_lose_one_another(root, on):
    threads = [threading.Thread(target=ua.set_label, args=("inst-arc", i, "me"))
               for i in range(1, 13)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert set(ua.labels_for("inst-arc")) == set(range(1, 13))


# ── 4. 成绩单 ───────────────────────────────────────────────────────────


def test_separability_when_the_two_sides_are_apart():
    st = ua.separability([0.90, 0.80, 0.85], [0.30, 0.20, 0.40])
    assert (st["errors"], st["err_me"], st["err_other"], st["blocked"]) == (0, 0, 0, 0)
    assert st["strict"] == 0.40 and 0.40 < st["line"] < 0.80   # 线落在两类之间
    assert st["eer"] == 0.0


def test_separability_when_the_sides_overlap():
    st = ua.separability([0.90, 0.50, 0.85], [0.30, 0.60, 0.40])   # 0.50（我）掉到 0.60（不是我）之下
    assert st["errors"] == 1 and st["err_me"] + st["err_other"] == 1
    assert st["strict"] == 0.60 and st["blocked"] == 1           # 最严线下漏掉 1 句我的话
    assert 0 < st["eer"] < 0.5


def test_separability_needs_both_sides():
    st = ua.separability([0.9, 0.8], [])
    assert st["n_me"] == 2 and st["n_other"] == 0
    assert st["errors"] is None and st["line"] is None and st["blocked"] is None
    assert st["eer"] is None
    assert ua.verdict(st).startswith("样本太少")


@pytest.mark.parametrize("n_me,n_other,errors,blocked,want", [
    (10, 10, 1, 1, "分得开"),       # 判错 5% / 被拦 10%
    (10, 10, 2, 3, "勉强"),         # 判错 10% / 被拦 30%
    (10, 10, 3, 2, "勉强"),         # 判错 15%
    (10, 10, 4, 0, "分不开"),       # 判错 20%
    (10, 10, 0, 2, "勉强"),         # 判错 0 但被拦 20%
    (10, 10, 0, 4, "分不开"),       # 判错 0 但被拦 40%
    (9, 10, 0, 0, "样本太少"),
])
def test_verdict_rules_match_the_probe(n_me, n_other, errors, blocked, want):
    assert ua.verdict({"n_me": n_me, "n_other": n_other, "errors": errors, "blocked": blocked}).startswith(want)


def test_report_numbers_when_apart(root, on):
    _fill_two_speakers()
    with patch("infrastructure.perception.voiceprint.embed", _fake_embed):
        text = ua.report("inst-arc")
    assert text is not None
    assert "只给人看，不改线上的任何判断" in text
    assert "已标注 20 句：是我 10 / 混 0 / 不是我 10" in text
    assert "够长能算的（2 秒以上、提出了指纹）：是我 10 / 不是我 10；太短没算 0 句" in text
    assert "按声音分不分得开：分得开" in text
    assert "判错 0 句（是我 0 / 不是我 0）" in text
    assert "我的话有 0 句掉到线以下" in text
    assert "等错误率）0%" in text
    assert "≥ -30dB（响）    是我 10   不是我 10   混 0   判错 0" in text
    # 落盘：reports/latest.txt 就是返回的那份；音频、索引、标注一个没动
    assert (_base() / "reports" / "latest.txt").read_text(encoding="utf-8") == text
    assert len(list((_base() / "audio").glob("*.wav"))) == 20
    assert len(ua.load_index("inst-arc")) == 20 and len(ua.labels_for("inst-arc")) == 20


def test_report_numbers_when_one_other_sounds_like_me(root, on):
    _fill_two_speakers(other_tags=(2, 2, 2, 2, 1, 2, 2, 2, 2, 2))   # 第 5 句旁人的话像「我」
    with patch("infrastructure.perception.voiceprint.embed", _fake_embed):
        text = ua.report("inst-arc")
    assert "按声音分不开" not in text
    assert "按声音分不分得开：分不开" in text          # 判错只有 5%，但最严线把我自己拦掉一大半
    assert "判错 1 句（是我 0 / 不是我 1）" in text
    blocked = int(re.search(r"我的话有 (\d+) 句掉到线以下", text).group(1))
    assert blocked >= 5                                 # 那句旁人的话比我大半的话都像我


def test_report_says_too_few_samples_and_counts_the_rest(root, on):
    ua.capture("inst-arc", 1, "太短的一句。", "说话人", _tone(1.0), at=1_700_000_000)
    ua.set_label("inst-arc", 1, "me")
    ua.capture("inst-arc", 2, "够长。", "说话人", _tone(3.0), at=1_700_000_060)
    ua.set_label("inst-arc", 2, "mixed")
    ua.set_label("inst-arc", 3, "other", text="开关关着时说的。")   # 没有音频
    with patch("infrastructure.perception.voiceprint.embed", _fake_embed):
        text = ua.report("inst-arc")
    assert "已标注 3 句：是我 1 / 混 1 / 不是我 1" in text
    assert "另有 1 句标了但没有音频（说的时候存档开关是关的）" in text
    assert "太短没算 1 句" in text
    assert "按声音分不分得开：样本太少，不下结论" in text
    assert "判错" not in text.split("按声音分不分得开")[1]   # 样本太少就不报判错数
    assert "「混」1 句" in text


def test_report_when_the_embedder_is_missing(root, on):
    _fill_two_speakers()
    with patch("infrastructure.perception.voiceprint.embed", lambda pcm: None):
        text = ua.report("inst-arc")
    assert text is not None
    assert "按声音分不分得开：算不了" in text      # 模型都没起来，不赖样本少
    assert "声纹模型没装或没加载起来" in text
    assert "判错" not in text and "样本太少" not in text


def test_report_buckets_by_loudness(root, on):
    # 两句响的「是我」（留一法至少要两句）+ 一句轻的「不是我」
    for rid in (1, 2):
        ua.capture("inst-arc", rid, "凑数的。", "说话人", _tone(2.5, tag=1), at=1_700_000_000 + rid)
        ua.set_label("inst-arc", rid, "me")
    ua.capture("inst-arc", 3, "离得远的一句。", "说话人", _tone(2.5, amp=60, tag=2), at=1_700_000_060)
    ua.set_label("inst-arc", 3, "other")
    with patch("infrastructure.perception.voiceprint.embed", _fake_embed):
        text = ua.report("inst-arc")
    assert text is not None
    assert "≥ -30dB（响）    是我 2   不是我 0   混 0   判错 0" in text
    assert "< -40dB（轻）    是我 0   不是我 1   混 0   判错 0" in text
    assert "-30 ~ -40dB" not in text          # 没句子的档不列


def test_report_without_labels_writes_nothing(root, on):
    ua.capture("inst-arc", 1, "没人标。", "说话人", _tone(2.5))
    assert ua.report("inst-arc") is None
    assert not (_base() / "reports").exists()


# ── 5. 钩子（声纹关着 = 真机现状）────────────────────────────────────────


@pytest.fixture
def session(root, monkeypatch):
    """裸会话（跳过 ASR 连接）；声纹强制关；pushed 收下行帧。"""
    from infrastructure.perception import web_voice
    from infrastructure.perception.config import PerceptionConfig

    monkeypatch.setattr(web_voice, "_project_root_for_test", root, raising=False)
    monkeypatch.setenv("DL_VOICEPRINT_OFF", "1")
    pushed: list[dict] = []
    with patch.object(web_voice.WebVoiceSession, "start", return_value=True):
        s = web_voice.WebVoiceSession(
            "inst-arc", push_client=pushed.append,
            config=PerceptionConfig(enabled=True, asr_provider="glm",
                                    stream_asr_provider="volc_sauc"))
    yield s, pushed


def _ring(s, seconds: float = 20.0) -> bytes:
    """环里放 seconds 秒音频，连接零点在环首。"""
    pcm = _tone(seconds)
    s._pcm_ring = bytearray(pcm)
    s._pcm_dropped = 0
    s._stream_zero_ring_byte = 0
    return pcm


def _say(s, pushed, text: str, bg_ms: int, ed_ms: int, row_id: int) -> dict:
    """一句话成句 → 出队 → 落账（桩：行号=row_id）。返回 event_sent 帧。"""
    from infrastructure.perception import web_voice

    with patch("domain.lifecycle.voice_channel.submit_voice_channel_message",
               lambda **k: {"inserted": True, "event_id": 7, "row_id": row_id}), \
         patch.object(web_voice, "is_tts_active", return_value=False):
        s._on_sentence(text, bg_ms=bg_ms, ed_ms=ed_ms)
        s._flush_pending(force=True)
    return next(m for m in pushed if m.get("type") == "event_sent")


def test_sentence_audio_is_archived_with_its_ledger_row(session, on):
    s, pushed = session
    pcm = _ring(s)
    ev = _say(s, pushed, "帮我查个东西。", bg_ms=1000, ed_ms=4000, row_id=42)
    assert ev["row_id"] == 42
    assert set(ua.load_index("inst-arc")) == {42}
    assert _frames(_base() / "audio" / "42.wav") == pcm[1000 * 32: 4000 * 32]   # 正是这一句那 3 秒
    rec = ua.load_index("inst-arc")[42]
    assert rec["text"] == "帮我查个东西。" and rec["speaker"] == "说话人" and rec["dur"] == 3.0
    assert s._archive_chunks == []                  # 交出去就清


def test_whole_sentence_is_kept_not_just_the_last_four_seconds(session, on):
    s, pushed = session
    pcm = _ring(s, 30.0)
    _say(s, pushed, "这一句说得特别长。", bg_ms=2000, ed_ms=8000, row_id=7)   # 6 秒
    assert len(_frames(_base() / "audio" / "7.wav")) == 6 * 32000
    assert _frames(_base() / "audio" / "7.wav") == pcm[2000 * 32: 8000 * 32]


def test_two_rows_get_their_own_audio(session, on):
    s, pushed = session
    pcm = _ring(s, 30.0)
    _say(s, pushed, "第一句。", bg_ms=1000, ed_ms=3000, row_id=1)
    _say(s, pushed, "第二句。", bg_ms=5000, ed_ms=8000, row_id=2)
    assert _frames(_base() / "audio" / "1.wav") == pcm[1000 * 32: 3000 * 32]
    assert _frames(_base() / "audio" / "2.wav") == pcm[5000 * 32: 8000 * 32]   # 没把上一句带上


def test_switch_off_keeps_voice_unchanged(session, set_switch):
    set_switch("false")
    s, pushed = session
    _ring(s)
    ev = _say(s, pushed, "帮我查个东西。", bg_ms=1000, ed_ms=4000, row_id=42)
    assert ev["row_id"] == 42                      # 话照常落账
    assert s._archive_chunks == [] and ua.load_index("inst-arc") == {}
    assert not (_base() / "audio").exists()


def test_hook_does_not_wake_the_old_voiceprint_annotate_ui(session, on):
    """只加不改：声纹分支照旧不跑——aid=0、标注环空、旧累积槽没人碰。"""
    s, pushed = session
    _ring(s)
    ev = _say(s, pushed, "帮我查个东西。", bg_ms=1000, ed_ms=4000, row_id=42)
    assert ev["aid"] == 0 and s._annotatables == {} and s._utt_pcm_chunks == []


def test_queue_refused_sentence_is_not_archived(session, on, monkeypatch):
    """队列不收的重发/重叠句：不往存档里塞（省得一句音频里混两句）。"""
    from infrastructure.perception import web_voice

    s, pushed = session
    _ring(s)
    monkeypatch.setattr(type(s._buf), "accepts_sentence",
                        lambda self, text, bg=None, ed=None: False)   # 冻结的 dataclass：只能改类
    monkeypatch.setattr(s, "_floor_source", lambda: "queue")
    with patch("domain.lifecycle.voice_channel.submit_voice_channel_message",
               lambda **k: {"inserted": True, "event_id": 7, "row_id": 1}), \
         patch.object(web_voice, "is_tts_active", return_value=False):
        s._on_sentence("重叠的旧话。", bg_ms=1000, ed_ms=3000)
    assert s._archive_chunks == []


def test_silent_summary_row_is_not_archived(session, on):
    s, _pushed = session
    s._archive_chunks = [_tone(3.0)]
    s._archive_utterance("（静默期汇总）", "说话人", 9, silent=True)
    assert s._archive_chunks == [] and ua.load_index("inst-arc") == {}


def test_archive_failure_never_breaks_delivery(session, on):
    s, pushed = session
    _ring(s)
    with patch.object(ua, "capture", side_effect=RuntimeError("boom")):
        ev = _say(s, pushed, "帮我查个东西。", bg_ms=1000, ed_ms=4000, row_id=42)
    assert ev["row_id"] == 42                      # 话照样落账、照样下发
    assert s._archive_chunks == []                 # 攒的也清了，不会滚到下一行


def _ledgered_stream(runs):
    """一条「记着账」的云流（真 VolcSaucStream，账本直接写）：
    runs=[(云端起 ms, 环起 ms, 长 ms)]。"""
    from infrastructure.perception import volc_sauc as vs

    st = vs.VolcSaucStream(api_key="k", pace_mode="off")
    for pos_ms, ring_ms, n_ms in runs:
        st._note_ring(pos_ms * 32, ring_ms * 32, n_ms * 32)
    return st


def test_slice_follows_what_was_actually_uploaded_not_a_straight_line(session, on):
    """12-17 真机实锤的形状：环里 [第 1 句 2s][门关着没上传的安静 3s][第 2 句 2s]，
    云端看到的是连着的 4s，第 2 句 bg/ed=2000–4000。按账对账 = 环里 5–7s；
    此前的直线换算 = 环里 2–4s（那 3s 安静的前半）——真机上存下来的就是它。"""
    s, pushed = session
    first, quiet, second = _tone(2.0, tag=1), bytes(3 * 32000), _tone(2.0, tag=3)
    s._pcm_ring = bytearray(first + quiet + second)
    s._pcm_dropped = 0
    s._stream_zero_ring_byte = 0
    s._stream = _ledgered_stream([(0, 0, 2000), (2000, 5000, 2000)])
    _say(s, pushed, "第二句。", bg_ms=2000, ed_ms=4000, row_id=2)
    assert _frames(_base() / "audio" / "2.wav") == second
    rec = ua.load_index("inst-arc")[2]
    assert rec["dur"] == 2.0 and rec["db"] > -60          # 是有声的那 2 秒，不是安静
    assert s._archive_chunks == []


def test_slice_that_cannot_be_reconciled_is_skipped_but_delivery_goes_on(session, on):
    """对不上账（云端位置离账本太远）→ 这一行的音频宁缺毋滥，话照常送到。"""
    s, pushed = session
    _ring(s, 10.0)
    s._stream = _ledgered_stream([(0, 0, 2000)])          # 账本只到云端 2000ms
    ev = _say(s, pushed, "对不上账的一句。", bg_ms=5000, ed_ms=8000, row_id=9)
    assert ev["row_id"] == 9
    assert ua.load_index("inst-arc") == {} and not (_base() / "audio").exists()


def test_slice_keeps_the_old_straight_line_for_streams_without_a_ledger(session, on):
    """不记账的流（本地档/替身）行为同旧：连接零点 + 位置。"""
    s, pushed = session
    pcm = _ring(s, 10.0)

    class _Plain:
        accepts_replay = True

    s._stream = _Plain()
    _say(s, pushed, "第一句。", bg_ms=1000, ed_ms=3000, row_id=1)
    assert _frames(_base() / "audio" / "1.wav") == pcm[1000 * 32: 3000 * 32]


def test_stop_clears_pending_archive_chunks(session, on):
    s, _pushed = session
    s._archive_chunks = [_tone(3.0)]
    try:
        s.stop()
    except Exception:
        pass
    assert s._archive_chunks == []


# ── 6. 开关登记：设置页 → local.yaml → 运行时 ───────────────────────────


def test_settings_page_switch_reaches_the_archive(root, set_switch, monkeypatch):
    from application.console import config_center as cc
    from application.console.config_center import ConfigCenterWorkflow

    set_switch("false")
    monkeypatch.setattr(cc, "get_system_config_path", ua.get_system_config_path)
    wf = ConfigCenterWorkflow()

    def page_value() -> bool:
        fields = {f["key"]: f for sec in wf.config(None).payload["sections"] for f in sec["fields"]}
        return fields["voice.utterance_archive"]["value"]

    assert page_value() is False and ua.capturing() is False
    assert wf.update_config({"voice.utterance_archive": True}, employee_id=None).status_code == 200
    assert ua.capturing() is True and page_value() is True
    assert wf.update_config({"voice.utterance_archive": False}, employee_id=None).status_code == 200
    assert ua.capturing() is False and page_value() is False


def test_switch_is_registered_as_a_system_setting_and_wired_on_the_page():
    from application.console import config_center as cc

    field = {f.key: f for f in cc.FIELDS}["voice.utterance_archive"]
    assert (field.source, field.value_type, field.default, field.restart_required) == (
        "sysyaml", "boolean", False, False)
    assert ua._SWITCH_LEAF == tuple(field.path.split("."))
    html = (_REPO / "interfaces" / "web" / "app-shell" / "settings.html").read_text(encoding="utf-8")
    assert 'vals["voice.utterance_archive"]' in html        # 打开设置页时回填现值
    assert '"voice.utterance_archive":on' in html           # 拨一下立即保存


# ── 7. 定时成绩单 ───────────────────────────────────────────────────────


def test_refresh_recomputes_only_when_labels_change(root, on):
    from infrastructure.scheduler import utterance_report as ur

    _fill_two_speakers()
    with patch("infrastructure.perception.voiceprint.embed", _fake_embed):
        assert ur.refresh_all() == {"done": ["inst-arc"], "unchanged": 0, "failed": 0}
        assert (_base() / "reports" / "latest.txt").exists()
        assert ur.refresh_all() == {"done": [], "unchanged": 1, "failed": 0}   # 没新标注：不算
        ua.set_label("inst-arc", 1, "mixed")                                     # 点了一下
        assert ur.refresh_all()["done"] == ["inst-arc"]
        assert ur.refresh_all(force=True)["done"] == ["inst-arc"]
        text = (_base() / "reports" / "latest.txt").read_text(encoding="utf-8")
    assert "混 1" in text


def test_refresh_with_nothing_labelled_touches_nothing(root, on):
    from infrastructure.scheduler import utterance_report as ur

    ua.capture("inst-arc", 1, "没人标。", "说话人", _tone(2.5))
    assert ur.refresh_all() == {"done": [], "unchanged": 0, "failed": 0}
    assert not (_base() / "reports").exists()
    assert ur.refresh_all() == {"done": [], "unchanged": 0, "failed": 0}   # 连 apps 都没有也行


def test_refresh_failure_is_contained_per_instance(root, on, caplog):
    from infrastructure.scheduler import utterance_report as ur

    ua.set_label("inst-a", 1, "me")
    ua.set_label("inst-z", 1, "me")

    def _report(iid: str):
        if iid == "inst-a":
            raise RuntimeError("boom")
        return "ok"

    with caplog.at_level("WARNING"), patch.object(ua, "report", _report):
        out = ur.refresh_all()
    assert out == {"done": ["inst-z"], "unchanged": 0, "failed": 1}   # 一个坏了不挡另一个
    assert "utterance report failed: inst-a" in caplog.text


def test_daemon_thread_sweeps_and_stops(root, monkeypatch):
    from infrastructure.scheduler import utterance_report as ur

    calls: list[dict] = []
    monkeypatch.setattr(ur, "refresh_all",
                        lambda **k: calls.append(k) or {"done": [], "unchanged": 0, "failed": 0})
    stop = threading.Event()
    t = ur.start_utterance_report_daemon(stop, interval_s=60, first_delay_s=0)
    deadline = time.time() + 2
    while not calls and time.time() < deadline:
        time.sleep(0.01)
    assert calls == [{}] and t.daemon and t.name == "utterance-report"
    stop.set()
    t.join(timeout=2)
    assert not t.is_alive()


def test_daemon_survives_a_failing_sweep(root, monkeypatch):
    from infrastructure.scheduler import utterance_report as ur

    state = {"n": 0}
    stop = threading.Event()

    def _flaky(**k):
        state["n"] += 1
        if state["n"] == 1:
            raise RuntimeError("boom")
        stop.set()
        return {"done": [], "unchanged": 0, "failed": 0}

    monkeypatch.setattr(ur, "refresh_all", _flaky)
    t = ur.start_utterance_report_daemon(stop, interval_s=0.05, first_delay_s=0)
    t.join(timeout=5)
    assert not t.is_alive() and state["n"] == 2
