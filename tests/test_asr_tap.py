"""上行留底（asr_tap）：给到火山的音频原样落成 WAV，缺省不录。

两半：①AsrTap 本体（写进去的字节=发上去的字节、时长上限、过期清理、
开关文件不在=不录、出错不外抛）；②VolcSaucStream 的接线（只有真正发上
网络的帧入带——重连窗口里丢掉的不算；开关关着零影响；留底出错不伤上行）。
全部 tmp_path，不碰网络。
"""

from __future__ import annotations

import gzip
import os
import threading
import time
import wave
from unittest.mock import patch

import pytest

from infrastructure.perception import asr_tap
from infrastructure.perception import volc_sauc as vs


def _pcm(seed: int, samples: int) -> bytes:
    return bytes((seed + i) % 256 for i in range(samples * 2))


def _wav_bytes(path) -> bytes:
    with wave.open(str(path)) as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, 16000)
        return w.readframes(w.getnframes())


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(asr_tap, "get_project_root", lambda: tmp_path)
    return tmp_path


@pytest.fixture
def switch_on(root):
    asr_tap.switch_path().parent.mkdir(parents=True, exist_ok=True)
    asr_tap.switch_path().touch()
    return root


# ── AsrTap 本体 ────────────────────────────────────────────────────────────

def test_tape_holds_exactly_what_was_sent_in_order(root):
    tap = asr_tap.AsrTap(asr_tap.tap_dir() / "a.wav")
    first, second = _pcm(1, 1600), _pcm(90, 1600)
    tap.write(first)
    tap.write(second)
    tap.close()
    assert _wav_bytes(tap.path) == first + second
    assert tap.frames == 3200 and tap.capped is False


def test_tape_stops_at_the_length_cap(root):
    tap = asr_tap.AsrTap(asr_tap.tap_dir() / "a.wav", max_seconds=1)
    tap.write(_pcm(1, 12000))      # 0.75s
    tap.write(_pcm(1, 12000))      # 只收得下剩下的 0.25s
    tap.write(_pcm(1, 1600))       # 已封顶：不再写
    tap.close()
    assert tap.frames == asr_tap.RATE and tap.capped is True
    assert _wav_bytes(tap.path) == (_pcm(1, 12000) + _pcm(1, 12000))[:asr_tap.RATE * 2]


def test_tape_takes_whole_samples_only(root):
    tap = asr_tap.AsrTap(asr_tap.tap_dir() / "a.wav")
    tap.write(b"")                 # 尾包的空负载
    tap.write(b"\x01\x00\x02")     # 半个采样不入带
    tap.close()
    assert tap.frames == 1 and _wav_bytes(tap.path) == b"\x01\x00"


def test_start_is_off_without_the_switch_file(root):
    assert asr_tap.start() is None
    assert not asr_tap.tap_dir().exists()        # 不录 = 连目录都不建


def test_start_opens_one_file_per_stream_and_never_overwrites(switch_on):
    a, b = asr_tap.start(), asr_tap.start()
    try:
        assert a.path != b.path
        a.write(_pcm(1, 160))
        b.write(_pcm(200, 160))
    finally:
        a.close()
        b.close()
    assert _wav_bytes(a.path) == _pcm(1, 160)
    assert _wav_bytes(b.path) == _pcm(200, 160)


def test_start_clears_old_tapes_only(switch_on):
    directory = asr_tap.tap_dir()
    directory.mkdir(parents=True)
    stale, fresh, other = (directory / n for n in ("stale.wav", "fresh.wav", "notes.txt"))
    for p in (stale, fresh, other):
        p.write_bytes(b"x")
    old = time.time() - asr_tap.KEEP_SECONDS - 60
    os.utime(stale, (old, old))
    os.utime(other, (old, old))
    asr_tap.start().close()
    assert not stale.exists()                     # 过期的留底清掉
    assert fresh.exists() and other.exists()      # 新的、不是留底的，都不动


def test_start_never_raises(root, monkeypatch, caplog):
    asr_tap.switch_path().parent.mkdir(parents=True, exist_ok=True)
    asr_tap.switch_path().touch()

    def _boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(asr_tap, "AsrTap", _boom)
    with caplog.at_level("WARNING"):
        assert asr_tap.start() is None
    assert "sauc tap unavailable" in caplog.text


# ── VolcSaucStream 的接线 ──────────────────────────────────────────────────

class _SendWS:
    """只管发：记下发上去的每一帧（负载是 gzip 的，记的时候解开）。"""

    def __init__(self) -> None:
        self.frames: list[bytes] = []

    def send_binary(self, data: bytes) -> None:
        self.frames.append(gzip.decompress(data[8:]))

    def settimeout(self, _timeout) -> None:
        pass

    def ping(self) -> None:
        pass    # 保活探测的控制帧：留底只关心音频

    def close(self) -> None:
        pass

    def recv(self) -> bytes:
        raise ConnectionResetError("closed")


def _live_stream(tap=None):
    """一条「已建连」的流：发送侧只认 _ws 与 _started。"""
    s = vs.VolcSaucStream(app_id="a", access_key="k", pace_mode="off")
    s._ws = _SendWS()
    s._started.set()
    s._tap = tap
    return s


def test_stream_tapes_exactly_the_audio_that_reached_the_socket(switch_on):
    tap = asr_tap.start()
    s = _live_stream(tap)
    f1, f2, f3 = _pcm(1, 1600), _pcm(60, 1600), _pcm(120, 1600)
    assert s._send_audio(f1, last=False) and s._send_audio(f2, last=False)
    assert s._send_audio(f3, last=True)
    assert s._ws.frames == [f1, f2, f3]            # 网络上发了什么
    s._close_ws()
    assert _wav_bytes(tap.path) == f1 + f2 + f3    # 留底里就是什么


def test_stream_tape_skips_frames_dropped_in_a_reconnect_window(switch_on):
    s = vs.VolcSaucStream(app_id="a", access_key="k", pace_mode="off")
    s._tap = asr_tap.start()
    s._ws = None                                   # 重连窗口：帧被丢，不该入带
    s._started.set()
    assert s._send_audio(_pcm(1, 1600), last=False) is True
    s._ws = _SendWS()
    kept = _pcm(60, 1600)
    assert s._send_audio(kept, last=False)
    path = s._tap.path
    s._close_ws()
    assert _wav_bytes(path) == kept


def test_send_loop_tape_is_the_fed_audio_in_order(switch_on):
    """走真实发送线程：喂进去的 PCM 原样、按序进留底（含最后不足一帧的尾巴）。"""
    s = _live_stream(asr_tap.start())
    ws, path = s._ws, s._tap.path
    s._last_sent_at = time.time()                  # 压掉起步那帧保活静音，只看音频帧
    s._send_thread = threading.Thread(target=s._send_loop, daemon=True)
    s._send_thread.start()
    chunks = [_pcm(i * 7, 800) for i in range(7)]  # 7×50ms
    for chunk in chunks:
        s.feed(chunk)
    s._finished = True                             # 同 finish()，但不等服务端收尾
    s._send_queue.put(None)
    s._send_thread.join(timeout=5)
    assert not s._send_thread.is_alive()
    s._close_ws()
    assert _wav_bytes(path) == b"".join(chunks)
    c = chunks
    assert ws.frames == [c[0] + c[1], c[2] + c[3], c[4] + c[5], c[6]]   # 三整帧 + 尾巴


def test_stream_without_the_switch_file_records_nothing(root):
    s = _live_stream(asr_tap.start())
    assert s._tap is None
    assert s._send_audio(_pcm(1, 1600), last=False)
    assert not asr_tap.tap_dir().exists()


def test_tape_error_never_breaks_the_uplink(switch_on):
    class _Broken:
        def write(self, pcm: bytes) -> None:
            raise OSError("disk full")

        def close(self) -> None:
            pass

    s = _live_stream(_Broken())
    assert s._send_audio(_pcm(1, 1600), last=False) is True   # 上行照常
    assert len(s._ws.frames) == 1
    assert s._tap is None                                      # 留底自己关掉


def test_open_starts_a_tape_only_when_the_switch_is_on(root):
    """每条云端流建立时看一次开关：开=新的一份（时间轴跟这条流走），关=不录。"""
    for on in (False, True, False):
        if on:
            asr_tap.switch_path().parent.mkdir(parents=True, exist_ok=True)
            asr_tap.switch_path().touch()
        else:
            asr_tap.switch_path().unlink(missing_ok=True)
        s = vs.VolcSaucStream(app_id="a", access_key="k")
        with patch.object(vs.websocket, "create_connection", return_value=_SendWS()):
            assert s._open() is True
        if s._recv_thread is not None:
            s._recv_thread.join(timeout=2)
        assert (isinstance(s._tap, asr_tap.AsrTap)) is on
        s._close_ws()
