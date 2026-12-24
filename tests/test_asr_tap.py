"""上行留底（asr_tap）：给到火山的音频原样落成 WAV，缺省不录。

两半：①AsrTap 本体（写进去的字节=发上去的字节、单份写满换下一份不丢音、
开关=系统设置且缺省关、录下的不自动删、出错不外抛）；②VolcSaucStream 的
接线（只有真正发上网络的帧入带——重连窗口里丢掉的不算；开关关着零影响；
留底出错不伤上行）。全部 tmp_path，不碰网络。
"""

from __future__ import annotations

import gzip
import os
import threading
import time
import wave
from pathlib import Path
from unittest.mock import patch

import pytest

import application.console.config_center as cc
from application.console.config_center import ConfigCenterWorkflow
from infrastructure.perception import asr_tap
from infrastructure.perception import volc_sauc as vs

_REPO = Path(__file__).resolve().parents[1]


def _pcm(seed: int, samples: int) -> bytes:
    return bytes((seed + i) % 256 for i in range(samples * 2))


def _wav_bytes(path) -> bytes:
    with wave.open(str(path)) as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, 16000)
        return w.readframes(w.getnframes())


@pytest.fixture
def root(tmp_path, monkeypatch):
    """数据根指到 tmp：留底目录、系统设置文件（config/local.yaml）都落在里面。"""
    monkeypatch.setattr(asr_tap, "get_project_root", lambda: tmp_path)
    monkeypatch.setattr(asr_tap, "get_system_config_path", lambda: tmp_path / "config" / "local.yaml")
    return tmp_path


@pytest.fixture
def set_switch(root):
    """写系统设置里的开关；返回 local.yaml 路径。"""
    def set(value) -> Path:
        path = root / "config" / "local.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "perception:\n  stream_asr:\n    provider: volc_sauc\n"
            f"    tap: {value}\n", encoding="utf-8")
        return path
    return set


@pytest.fixture
def tap_on(set_switch):
    set_switch("true")


# ── AsrTap 本体 ────────────────────────────────────────────────────────────

def test_tape_holds_exactly_what_was_sent_in_order(root):
    tap = asr_tap.AsrTap(asr_tap.tap_dir(), "a")
    first, second = _pcm(1, 1600), _pcm(90, 1600)
    tap.write(first)
    tap.write(second)
    tap.close()
    assert tap.path.name == "a-p001.wav"
    assert _wav_bytes(tap.path) == first + second
    assert tap.frames == 3200 and len(tap.paths) == 1


def test_tape_rolls_over_at_the_length_cap_and_carries_the_tail(root):
    """单份写满就换下一份：跨线那段里没写完的尾巴带过去，一个字节不丢。"""
    tap = asr_tap.AsrTap(asr_tap.tap_dir(), "a", max_seconds=1)
    first, rest, third = _pcm(1, 12000), _pcm(1, 12000), _pcm(200, 1600)   # 0.75 / 0.75 / 0.1s
    tap.write(first)
    tap.write(rest)                 # 第一份只收得下剩下的 0.25s，其余进第二份
    tap.write(third)
    head, part2 = asr_tap.tap_dir() / "a-p001.wav", asr_tap.tap_dir() / "a-p002.wav"
    assert tap.paths == [head, part2] and tap.path == part2       # path 永远指正在写的那份
    tap.close()
    split = asr_tap.RATE * 2 - len(first)                        # 第一份还收得下的字节数
    assert _wav_bytes(head) == first + rest[:split]
    assert _wav_bytes(part2) == rest[split:] + third
    assert tap.frames == 9600


def test_a_long_stream_is_recorded_end_to_end_in_time_order(root):
    """一次写进 11 秒（单份上限 1 秒）：切 11 份，按序拼回去就是发上去的全部字节；
    编号补了零，按文件名排序 = 时间先后（第 10 份不会排到第 2 份前面）。"""
    tap = asr_tap.AsrTap(asr_tap.tap_dir(), "long", max_seconds=1)
    sent = _pcm(7, 11 * asr_tap.RATE)
    tap.write(sent)
    tap.close()
    assert [p.name for p in tap.paths[:3]] == ["long-p001.wav", "long-p002.wav", "long-p003.wav"]
    assert tap.paths[-1].name == "long-p011.wav" and len(tap.paths) == 11
    assert sorted(asr_tap.tap_dir().glob("*.wav")) == tap.paths
    assert b"".join(_wav_bytes(p) for p in tap.paths) == sent


def test_tape_takes_whole_samples_only(root):
    tap = asr_tap.AsrTap(asr_tap.tap_dir(), "a")
    tap.write(b"")                 # 尾包的空负载
    tap.write(b"\x01\x00\x02")     # 半个采样不入带
    tap.close()
    assert tap.frames == 1 and _wav_bytes(tap.path) == b"\x01\x00"


# ── 开关：系统设置里的常驻开关，缺省关 ──────────────────────────────────────

def test_switch_is_off_by_default_and_nothing_is_written(root):
    assert asr_tap.enabled() is False
    assert asr_tap.start() is None
    assert not asr_tap.tap_dir().exists()        # 不录 = 连目录都不建


def test_switch_is_the_system_setting_not_a_marker_file(root, set_switch):
    """排障期手工建的临时开关文件不再认：只看系统设置。"""
    legacy = root / "var" / "run" / "voice" / "asr_tap.on"
    legacy.parent.mkdir(parents=True)
    legacy.touch()
    assert asr_tap.start() is None
    set_switch("false")
    assert asr_tap.enabled() is False and asr_tap.start() is None
    assert not asr_tap.tap_dir().exists()


def test_switch_follows_the_settings_file_without_a_restart(root, set_switch):
    set_switch("true")
    assert asr_tap.enabled() is True
    tap = asr_tap.start()
    assert isinstance(tap, asr_tap.AsrTap) and tap.path.parent == asr_tap.tap_dir()
    tap.close()
    set_switch("false")
    assert asr_tap.enabled() is False and asr_tap.start() is None


def test_switch_accepts_hand_written_truthy_values(root, set_switch):
    for text in ("yes", "on", '"true"'):
        set_switch(text)
        assert asr_tap.enabled() is True, text


def test_unreadable_settings_file_means_off(root, caplog):
    path = root / "config" / "local.yaml"
    path.parent.mkdir(parents=True)
    path.write_text("perception: [unclosed", encoding="utf-8")
    with caplog.at_level("WARNING"):
        assert asr_tap.enabled() is False
        assert asr_tap.start() is None
    assert "sauc tap switch unreadable" in caplog.text


def test_settings_page_switch_reaches_the_tape(root, monkeypatch):
    """设置页拨一下（PATCH voice.asr_tap）→ 落 config/local.yaml → 留底模块读到，
    页面回填读的也是同一个值。"""
    monkeypatch.setattr(cc, "get_system_config_path", asr_tap.get_system_config_path)
    wf = ConfigCenterWorkflow()

    def page_value() -> bool:
        fields = {f["key"]: f for sec in wf.config(None).payload["sections"] for f in sec["fields"]}
        return fields["voice.asr_tap"]["value"]

    assert wf.update_config({"voice.asr_tap": True}, employee_id=None).status_code == 200
    assert asr_tap.enabled() is True and page_value() is True
    assert wf.update_config({"voice.asr_tap": False}, employee_id=None).status_code == 200
    assert asr_tap.enabled() is False and page_value() is False


def test_switch_is_registered_as_a_system_setting_and_wired_on_the_page():
    """三处对得上：登记的落盘位置 = 运行时读的叶子；页面的回填与保存走同一个键。"""
    field = {f.key: f for f in cc.FIELDS}["voice.asr_tap"]
    assert (field.source, field.value_type, field.default, field.restart_required) == (
        "sysyaml", "boolean", False, False)
    assert asr_tap._SWITCH_LEAF == tuple(field.path.split("."))
    html = (_REPO / "interfaces" / "web" / "app-shell" / "settings.html").read_text(encoding="utf-8")
    assert 'vals["voice.asr_tap"]' in html        # 打开设置页时回填现值
    assert '"voice.asr_tap":on' in html           # 拨一下立即保存


# ── start() ────────────────────────────────────────────────────────────────

def test_start_opens_one_file_per_stream_and_never_overwrites(tap_on):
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


def test_two_streams_in_the_same_millisecond_never_share_a_file(tap_on, monkeypatch):
    """文件名开头是开始时间：同一毫秒连开两条流，后者让一位，先来的不被覆盖。"""
    moment = 1_700_000_000

    class _FrozenClock:
        def time(self) -> float:
            return moment + 0.5

        def strftime(self, fmt: str) -> str:
            return time.strftime(fmt, time.localtime(moment))

    monkeypatch.setattr(asr_tap, "time", _FrozenClock())
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(moment)) + "-500"
    a, b = asr_tap.start(), asr_tap.start()
    a.close()
    b.close()
    assert a.path.name == f"{stamp}-p001.wav" and b.path.name == f"{stamp}-2-p001.wav"


def test_start_never_deletes_old_tapes(tap_on):
    """start() 自己不删任何留底（2026-12-16 zhp：排查期事后要能回放）；
    保留期删除走 scheduler/retention_gc（2026-12-24 zhp 定：留 2 天），
    写方永不顺手删。"""
    directory = asr_tap.tap_dir()
    directory.mkdir(parents=True)
    ancient = directory / "ancient.wav"
    ancient.write_bytes(b"x")
    year_ago = time.time() - 400 * 24 * 3600
    os.utime(ancient, (year_ago, year_ago))
    asr_tap.start().close()
    assert ancient.read_bytes() == b"x"


def test_start_never_raises(tap_on, monkeypatch, caplog):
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
    s = vs.VolcSaucStream(api_key="k", pace_mode="off")
    s._ws = _SendWS()
    s._started.set()
    s._tap = tap
    return s


def test_stream_tapes_exactly_the_audio_that_reached_the_socket(tap_on):
    tap = asr_tap.start()
    s = _live_stream(tap)
    f1, f2, f3 = _pcm(1, 1600), _pcm(60, 1600), _pcm(120, 1600)
    assert s._send_audio(f1, last=False) and s._send_audio(f2, last=False)
    assert s._send_audio(f3, last=True)
    assert s._ws.frames == [f1, f2, f3]            # 网络上发了什么
    s._close_ws()
    assert _wav_bytes(tap.path) == f1 + f2 + f3    # 留底里就是什么


def test_stream_tape_skips_frames_dropped_in_a_reconnect_window(tap_on):
    s = vs.VolcSaucStream(api_key="k", pace_mode="off")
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


def test_send_loop_tape_is_the_fed_audio_in_order(tap_on):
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


def test_stream_with_the_switch_off_records_nothing(root):
    s = _live_stream(asr_tap.start())
    assert s._tap is None
    assert s._send_audio(_pcm(1, 1600), last=False)
    assert not asr_tap.tap_dir().exists()


def test_tape_error_never_breaks_the_uplink(tap_on):
    class _Broken:
        def write(self, pcm: bytes) -> None:
            raise OSError("disk full")

        def close(self) -> None:
            pass

    s = _live_stream(_Broken())
    assert s._send_audio(_pcm(1, 1600), last=False) is True   # 上行照常
    assert len(s._ws.frames) == 1
    assert s._tap is None                                      # 留底自己关掉


def test_open_starts_a_tape_only_when_the_switch_is_on(root, set_switch):
    """每条云端流建立时看一次开关：开=新的一份（时间轴跟这条流走），关=不录。"""
    for on in (False, True, False):
        set_switch("true" if on else "false")
        s = vs.VolcSaucStream(api_key="k")
        with patch.object(vs.websocket, "create_connection", return_value=_SendWS()):
            assert s._open() is True
        if s._recv_thread is not None:
            s._recv_thread.join(timeout=2)
        assert (isinstance(s._tap, asr_tap.AsrTap)) is on
        s._close_ws()
