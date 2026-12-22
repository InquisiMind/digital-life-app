# -*- coding: utf-8 -*-
"""云端位置 ↔ 采集环位置 对账（2026-12-17 根修，真机实证）。

上行是挑着发的：VAD 门关着的帧不进云流、保活静音垫在中间，而 definite 的
bg/ed 是「真正发出去的音频」里的位置。web_voice 此前按「连接零点 + 位置」
直线换算成采集环位置——同一个连接里第 2/3/4 句偏早 1.4s/10s/20s，切到的
全是静音或别处（12-17 23:47–23:49 四句实锤；上行留底里同样的位置全是人声）。

这里锁住：流自己按「真正发出去的每一段」记账，ring_abs_at 把云端位置对回
采集环位置。除注明外都走真实发送线程。"""
from __future__ import annotations

import struct
import threading
import time
from unittest.mock import patch

import pytest
import websocket

import infrastructure.perception.volc_sauc as vs

FRAME = vs.FRAME_SIZE            # 3200 字节 = 100ms
SEC = 32000                      # 16k/16bit 单声道：1 秒


def _pcm(tag: int, n: int = FRAME) -> bytes:
    return struct.pack("<H", tag) * (n // 2)


class _WS:
    def __init__(self) -> None:
        self.frames: list[bytes] = []

    def send_binary(self, data: bytes) -> None:
        self.frames.append(data)

    def ping(self) -> None:
        pass

    def settimeout(self, _t) -> None:
        pass

    def close(self) -> None:
        pass


def _live(pace_mode: str = "off") -> vs.VolcSaucStream:
    """一条「已建连」的流：发送侧只认 _ws 与 _started。"""
    s = vs.VolcSaucStream(api_key="k", pace_mode=pace_mode)
    s._ws = _WS()
    s._started.set()
    return s


def _drain(s, feeds, pause=None) -> None:
    """起真实发送线程，按序喂完、收尾。feeds=[(pcm, feed 关键字参数)]；
    pause=(第几项之后, 秒数)=喂到那儿停一下（给节拍闸回血）。"""
    s._last_sent_at = time.time()                  # 压掉起步那帧保活静音
    t = threading.Thread(target=s._send_loop, daemon=True)
    t.start()
    for i, (pcm, kw) in enumerate(feeds):
        s.feed(pcm, **kw)
        if pause and pause[0] == i:
            time.sleep(pause[1])
    s._finished = True                             # 同 finish()，但不等服务端收尾
    s._send_queue.put(None)
    t.join(timeout=5)
    assert not t.is_alive()


def _speech(ring_sec: float, frames: int, tag: int = 1) -> list[tuple[bytes, dict]]:
    """环里 ring_sec 起连续 frames 帧带坐标的活帧（= 门开着、上传了的一段）。"""
    return [(_pcm(tag), {"ring_abs": int(ring_sec * SEC) + i * FRAME}) for i in range(frames)]


def test_contiguous_live_frames_map_linearly():
    s = _live()
    _drain(s, [(_pcm(1, 320), {"ring_abs": 100_000 + i * 320}) for i in range(30)])   # 30×10ms
    assert s._epoch_fed == 9600
    assert s._ring_map == [[0, 100_000, 9600]]
    assert s.ring_abs_at(0) == 100_000
    assert s.ring_abs_at(150) == 100_000 + 150 * 32
    assert s.ring_abs_at(299) == 100_000 + 299 * 32


def test_frames_the_gate_did_not_send_do_not_shift_later_sentences():
    """12-17 真机的形状：说了 2s（上传）→ 门关 3s（没上传）→ 又说 2s（上传）。
    云端看到的是连着的 4s；直线换算会把第 2 句的中点对到环里 2.5s——那 3s
    安静的正中间。"""
    s = _live()
    _drain(s, _speech(0, 20, tag=1) + _speech(5, 20, tag=2))
    assert s._epoch_fed == 4 * SEC
    assert s._ring_map == [[0, 0, 2 * SEC], [2 * SEC, 5 * SEC, 2 * SEC]]
    assert s.ring_abs_at(2500) == int(5.5 * SEC)
    assert s.ring_abs_at(1999) == 1999 * 32 and s.ring_abs_at(2000) == 5 * SEC


def test_position_in_an_unrecorded_hole_takes_the_nearer_boundary():
    s = _live()
    _drain(s, _speech(0, 20)                                    # 云端 0–2000ms ↔ 环 0–2000ms
           + [(_pcm(9), {})]                                    # 没带坐标的 100ms：占位 2000–2100
           + _speech(10, 20, tag=2))                            # 云端 2100–4100ms ↔ 环 10–12s
    assert s.ring_abs_at(2020) == 2 * SEC            # 离前一段的尾近（20ms vs 80ms）
    assert s.ring_abs_at(2090) == 10 * SEC           # 离后一段的头近
    assert s.ring_abs_at(3000) == 10 * SEC + 900 * 32


def test_replay_carries_its_own_ring_position_and_is_never_paced():
    s = _live(pace_mode="enforce")
    data = b"\x01\x02" * (5 * SEC // 2)               # 开流回放 5s：环里 50–55s 那一段
    _drain(s, [(data, {"replay": True, "ring_abs": 50 * SEC})])
    assert s._epoch_fed == 5 * SEC and s._pace_dropped_total == 0
    assert s.ring_abs_at(0) == 50 * SEC
    assert s.ring_abs_at(4999) == 50 * SEC + 4999 * 32


def test_over_speed_frames_dropped_by_the_pace_guard_leave_no_hole():
    s = _live(pace_mode="enforce")
    base = 1_000_000
    feeds = _speech(base / SEC, 60)                   # 6s 一口气灌：超出 1× 实时的被闸丢掉
    feeds += _speech(base / SEC + 6, 5, tag=2)        # 停 1.2s 后再来的 5 帧：紧跟在已发的后面
    _drain(s, feeds, pause=(59, 1.2))
    dropped = s._pace_dropped_total
    assert 1 <= dropped <= 29, dropped
    kept = 60 - dropped
    assert s._epoch_fed == (kept + 5) * FRAME
    assert s.ring_abs_at((kept - 1) * 100) == base + (kept - 1) * FRAME
    assert s.ring_abs_at(kept * 100) == base + 60 * FRAME          # 丢掉的那几帧不占云端位置
    assert s.ring_abs_at((kept + 4) * 100) == base + 64 * FRAME


def test_keepalive_silence_takes_stream_positions_but_has_no_ring_position():
    s = _live()
    _drain(s, _speech(0, 20))
    s._finished = False
    s._last_sent_at = time.time() - 5.0              # 上一帧之后「过了 5s」→ 循环下一轮补发保活静音
    t = threading.Thread(target=s._send_loop, daemon=True)
    t.start()
    deadline = time.time() + 3
    while s._epoch_fed < 2 * SEC + FRAME and time.time() < deadline:
        time.sleep(0.02)
    for pcm, kw in _speech(8, 10, tag=2):            # 保活之后再说 1s：环里 8–9s
        s.feed(pcm, **kw)
    s._finished = True
    s._send_queue.put(None)
    t.join(timeout=5)
    assert not t.is_alive()
    assert s._epoch_fed == 2 * SEC + FRAME + SEC      # 2s 人声 + 1 帧静音 + 1s 人声
    assert s.ring_abs_at(2100) == 8 * SEC            # 静音占了 2000–2100ms，人声从 2100 起
    assert s.ring_abs_at(3000) == 8 * SEC + 900 * 32
    assert s.ring_abs_at(1500) == 1500 * 32


def test_ring_coordinates_start_where_the_tag_says_even_after_untagged_leftovers():
    s = _live()
    base = 777_000
    _drain(s, [(_pcm(9, FRAME // 2), {})]             # 没带坐标的半帧（50ms）
           + _speech(base / SEC, 10))                 # 带坐标：从缓冲第 50ms 处起生效
    assert s.ring_abs_at(100) == base + FRAME // 2
    assert s.ring_abs_at(200) == base + FRAME // 2 + FRAME
    assert s.ring_abs_at(50) is None                  # 头 50ms 没坐标，对不上就是对不上


def test_positions_the_ledger_cannot_answer_are_unknown():
    s = _live()
    assert s.ring_abs_at(0) is None                   # 还什么都没发
    _drain(s, _speech(9, 20))                         # 云端 0–2000ms ↔ 环 9–11s
    assert s.ring_abs_at(2500) == 11 * SEC            # 尾巴上垫了保活静音（≤1s）：取最晚那段的尾
    assert s.ring_abs_at(3500) is None                # 离最晚发出去的音频太远
    assert s.ring_abs_at(-1) is None


def test_ledger_keeps_only_what_the_ring_could_still_hold(monkeypatch):
    monkeypatch.setattr(vs, "_RING_MAP_SPAN", 10 * SEC)
    s = _live()
    feeds = []
    for k in range(7):                                # 7 段，每段 2s；云端位置连续，环里各隔 20s
        feeds += _speech(100 + 20 * k, 20, tag=k + 1)
    _drain(s, feeds)
    assert s._epoch_fed == 14 * SEC
    assert s.ring_abs_at(1500) is None                # 最早那 2s 已裁掉（比最新位置早 10s 以上）
    assert s.ring_abs_at(2500) == 120 * SEC + 500 * 32


class _DeadOnRecvWS:
    def settimeout(self, _t) -> None:
        pass

    def send_binary(self, _data) -> None:
        pass

    def recv_data_frame(self, control_frame: bool = False):
        raise websocket.WebSocketConnectionClosedException("closed")

    def close(self) -> None:
        pass


def test_reconnect_restarts_the_stream_timeline_and_the_ledger(monkeypatch):
    s = _live()
    _drain(s, _speech(0, 20))
    assert s.ring_abs_at(1500) == 1500 * 32
    monkeypatch.setattr(vs.asr_tap, "start", lambda: None)
    with patch.object(vs.websocket, "create_connection", return_value=_DeadOnRecvWS()):
        assert s._open() is True
    s._started.set()                                  # 替身不等服务端首包
    assert s._epoch_fed == 0 and s._ring_map == []
    assert s.ring_abs_at(0) is None                   # 旧连接的账不作数
    assert s._send_audio(_pcm(2), last=False, ring_abs=500 * SEC)
    assert s._epoch_fed == FRAME
    assert s.ring_abs_at(0) == 500 * SEC              # 新连接的位置从 0 起算


def test_a_stream_that_did_not_decline_the_coordinate_port_is_left_alone():
    """web_voice 只对声明了 accepts_ring_abs 的流带环坐标（见 _ring_kw）：
    没声明的替身 feed(pcm, *, replay=False) 不该收到多余参数。"""
    from infrastructure.perception import web_voice

    calls = []

    class _OldStream:
        accepts_replay = True

        def feed(self, pcm, *, replay=False):
            calls.append((pcm, replay))

    web_voice._feed_replay(_OldStream(), b"ab" * 100, ring_abs=1234)
    web_voice._feed_replay(_OldStream(), b"cd" * 100)
    assert [c[1] for c in calls] == [True, True] and len(calls) == 2
    assert web_voice._ring_kw(_OldStream(), 5) == {} and web_voice._ring_kw(_OldStream(), None) == {}
    assert web_voice._ring_kw(vs.VolcSaucStream(api_key="k"), 5) == {"ring_abs": 5}


@pytest.mark.parametrize("pace_mode", ["off", "shadow", "enforce"])
def test_queue_items_without_coordinates_keep_the_old_shape(pace_mode):
    """不带坐标的调用方（旧路径）行为同旧：活帧是裸 bytes、补送是 _Replay。"""
    s = vs.VolcSaucStream(api_key="k", pace_mode=pace_mode)
    s.feed(b"a" * 100)
    s.feed(b"b" * 100, replay=True)
    s.feed(b"c" * 100, ring_abs=7)
    assert s._send_queue.get_nowait() == b"a" * 100
    item = s._send_queue.get_nowait()
    assert isinstance(item, vs._Replay) and item.pcm == b"b" * 100 and item.ring_abs is None
    item = s._send_queue.get_nowait()
    assert isinstance(item, vs._Live) and item.pcm == b"c" * 100 and item.ring_abs == 7
