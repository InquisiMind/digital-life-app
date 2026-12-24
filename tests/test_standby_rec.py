"""待机录音（StandbyRecorder，2026-12-19 zhp「待机要录音，只是不转写而已。
触发关键词就转写。转写的时候，基于前面的 vad 分段还是啥的做分割」）。

锁六件事：
  - 段规则：VAD 人声帧开段、静默满 0.25s 收段、段落盘 16k wav（与话语存档同格式）
  - 段内容：落盘字节 = 进段的帧原样拼接（不动音频）
  - 播报期弃权：小满在响的帧不进段并收掉在途段（防把自己的播报录进去）
  - 单段 60s 强制切；碎段（<0.3s）不落盘但账上记得（命中回放用）
  - 命中起点 hit_onset：在途段 → 段起点；刚收的段（≤2s）→ 段起点；更早/没有 → None
  - 绝不抛：喂坏帧 / 落盘失败都只少录音，不炸调用方
"""
from __future__ import annotations

import os
import time
import wave
from pathlib import Path

import pytest

from infrastructure.perception.audio_sense import standby_rec
from infrastructure.perception.audio_sense.standby_rec import StandbyRecorder

IID = "iid-x"
FRAME = b"\x01\x00" * 320            # 640 字节 = 20ms @16k/16bit（与线上帧同大小）


@pytest.fixture
def rec_dir(tmp_path, monkeypatch) -> Path:
    d = tmp_path / "perception"
    monkeypatch.setattr("infrastructure.perception.config.media_dir", lambda iid=None: d)
    return d


class _Mic:
    """虚拟麦克风：绝对位连续地按帧喂，模拟 feed_pcm 的账。"""

    def __init__(self) -> None:
        self.pos = 0

    def feed(self, rec: StandbyRecorder, n: int, vad: bool, tts: bool = False) -> None:
        for _ in range(n):
            rec.feed(FRAME, vad, tts, self.pos)
            self.pos += len(FRAME)


def _wavs(rec_dir: Path) -> list[Path]:
    return sorted((rec_dir / "standby_rec").rglob("*.wav"))


def _wav_bytes(p: Path) -> bytes:
    with wave.open(str(p), "rb") as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, 16000)
        return w.readframes(w.getnframes())


def test_a_voice_run_becomes_one_wav_with_the_original_bytes(rec_dir):
    rec = StandbyRecorder(IID)
    mic = _Mic()
    mic.feed(rec, 50, vad=True)                    # 1s 人声
    mic.feed(rec, 20, vad=False)                   # 0.4s 静默 → 收段
    files = _wavs(rec_dir)
    assert len(files) == 1
    assert _wav_bytes(files[0]) == FRAME * 50      # 落盘字节 = 进段帧原样
    assert rec.hit_onset() == 0                    # 刚收段 ≤2s：命中起点=段起点


def test_two_runs_with_a_pause_make_two_wavs(rec_dir):
    rec = StandbyRecorder(IID)
    mic = _Mic()
    mic.feed(rec, 50, vad=True)
    mic.feed(rec, 20, vad=False)                   # 收第一段
    second_start = mic.pos
    mic.feed(rec, 60, vad=True)                    # 第二段
    mic.feed(rec, 20, vad=False)
    files = _wavs(rec_dir)
    assert len(files) == 2
    assert rec.hit_onset() == second_start         # 在途段优先：第二段的起点


class _FrozenTime:
    """假钟：time() 恒定不动（两段落进同一毫秒），其余委托真钟。"""

    @staticmethod
    def time():
        return 1000000.0

    def __getattr__(self, name):
        return getattr(time, name)


def test_two_segments_closing_in_the_same_millisecond_both_survive(rec_dir, monkeypatch):
    """真机抓过的覆盖事故：两段在同一毫秒收段 → 文件名相同 → 后写把先写盖掉。
    撞名自增后缀，谁也不许盖谁。"""
    rec = StandbyRecorder(IID)
    mic = _Mic()
    monkeypatch.setattr(standby_rec, "time", _FrozenTime())
    mic.feed(rec, 50, vad=True)
    mic.feed(rec, 10, vad=True, tts=True)          # 同一毫秒收掉第一段
    mic.feed(rec, 30, vad=True)
    mic.feed(rec, 20, vad=False)                   # 第二段也同一毫秒收
    files = _wavs(rec_dir)
    assert len(files) == 2
    got = sorted(_wav_bytes(p) for p in files)
    assert got == [FRAME * 30, FRAME * 50]         # 两段都在、谁也没把谁盖掉


def test_old_recordings_are_swept_after_the_keep_window(rec_dir):
    """zhp 2026-12-21「待机的还是会自动删除的……待机的内容仅仅是一小段有用而已」
    「待机态，3个小时吧。这样我开个会，他还能帮我复盘呢」：过保留窗（缺省 3h）
    的录音删掉，新的留着。"""
    rec = StandbyRecorder(IID)
    mic = _Mic()
    mic.feed(rec, 50, vad=True)
    mic.feed(rec, 20, vad=False)                   # 落一段
    old = _wavs(rec_dir)[0]
    past = time.time() - 4 * 3600                  # 4h 前：过了 3 小时线
    os.utime(old, (past, past))
    rec._next_sweep_at = 0.0                       # 别等半小时，下一帧就清
    mic.feed(rec, 30, vad=True)
    mic.feed(rec, 20, vad=False)
    files = _wavs(rec_dir)
    assert len(files) == 1
    assert _wav_bytes(files[0]) == FRAME * 30      # 留下的是新段
    # 旧段没了按内容认：同一毫秒收段时新段可能复用刚腾出来的文件名，
    # 路径还在不代表旧段还在
    assert all(_wav_bytes(p) != FRAME * 50 for p in files)


def test_sweep_takes_the_empty_day_directory_with_it(rec_dir):
    rec = StandbyRecorder(IID)
    d = rec_dir / "standby_rec" / "20260101"
    d.mkdir(parents=True)
    old = d / "010101.000.wav"
    old.write_bytes(b"xx")
    past = time.time() - 4 * 3600                  # 4h 前：过了 3 小时线
    os.utime(old, (past, past))
    rec._next_sweep_at = 0.0
    _Mic().feed(rec, 1, vad=False)                 # 一帧触发清账
    assert not old.exists() and not d.exists()     # 文件和空日期目录一起走


def test_keep_hours_env_override(monkeypatch):
    monkeypatch.setenv("DIGITAL_LIFE_STANDBY_REC_KEEP_HOURS", "6")
    assert standby_rec.keep_hours() == 6.0
    monkeypatch.setenv("DIGITAL_LIFE_STANDBY_REC_KEEP_HOURS", "垃圾")
    assert standby_rec.keep_hours() == 3.0         # 坏值回落缺省
    monkeypatch.setenv("DIGITAL_LIFE_STANDBY_REC_KEEP_HOURS", "0")
    assert standby_rec.keep_hours() == 1.0         # 夹下限 ≥1


def test_tts_frames_are_excluded_and_close_the_open_segment(rec_dir):
    rec = StandbyRecorder(IID)
    mic = _Mic()
    mic.feed(rec, 50, vad=True)
    mic.feed(rec, 10, vad=True, tts=True)          # 她在响：不进段、收掉在途段
    assert len(_wavs(rec_dir)) == 1                # 在途段已按 50 帧落盘
    mic.feed(rec, 30, vad=True)                    # 播报后的人声：新段
    mic.feed(rec, 20, vad=False)                   # 收掉，才能看见它
    files = _wavs(rec_dir)
    assert len(files) == 2
    # 按内容对账不按文件名排序（同毫秒撞名时后缀文件反而排前）
    assert sorted(_wav_bytes(p) for p in files) == [FRAME * 30, FRAME * 50]


def test_a_long_run_is_split_every_sixty_seconds(rec_dir):
    rec = StandbyRecorder(IID)
    mic = _Mic()
    mic.feed(rec, 3000 + 30, vad=True)             # 60s(3000帧) + 0.6s：满 60s 强制切
    mic.feed(rec, 20, vad=False)                   # 把尾巴收掉
    files = _wavs(rec_dir)
    assert len(files) == 2
    # 按内容对账不按文件名排序（同毫秒撞名时后缀文件反而排前）
    assert sorted(_wav_bytes(p) for p in files) == [FRAME * 30, FRAME * 3000]
    assert rec.hit_onset() is not None             # 账上还有刚收的段


def test_a_sliver_is_not_written_but_still_counts_for_the_onset(rec_dir):
    rec = StandbyRecorder(IID)
    mic = _Mic()
    mic.feed(rec, 5, vad=True)                     # 0.1s：碎段
    mic.feed(rec, 20, vad=False)
    assert _wavs(rec_dir) == []                    # 不落盘
    assert rec.hit_onset() == 0                    # 账上记得（音频在环里，回放够得着）


def test_hit_onset_gives_up_on_an_old_closed_segment(rec_dir):
    rec = StandbyRecorder(IID)
    mic = _Mic()
    mic.feed(rec, 50, vad=True)
    mic.feed(rec, 20, vad=False)
    time.sleep(2.05)                               # 过了 2s 宽限：不是「这句话」了
    assert rec.hit_onset() is None
    mic.feed(rec, 30, vad=True)
    assert rec.hit_onset() == mic.pos - 30 * len(FRAME)   # 在途段照常给


def test_an_untouched_recorder_knows_nothing(rec_dir):
    rec = StandbyRecorder(IID)
    assert rec.hit_onset() is None
    assert _wavs(rec_dir) == []
    assert not (rec_dir / "standby_rec").exists()  # 没喂过帧：不建目录


def test_feeding_garbage_never_raises(rec_dir):
    rec = StandbyRecorder(IID)
    rec.feed(b"", True, False, 0)                  # 空帧
    rec.feed(None, True, False, 0)                 # type 错了也不许炸
    _Mic().feed(rec, 3, vad=False)
    assert isinstance(rec.hit_onset(), int) or rec.hit_onset() is None
