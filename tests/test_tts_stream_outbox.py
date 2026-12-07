"""B4 流式下发：发送端 outbox 分片状态机。

五条行为锁（zhp 拍板的验收项）：
① 通过裁决的分片按序直发、结束片摘除在飞（保序给下一段放行）；
② 拒绝段的剩余分片全部丢弃（没放行=一个字节不出）；
③ 扣住段攒满整段走旧扣住路（hold_tts_stream 收到的是完整 WAV）；
④ 跨段保序：小 seq 未收尾，大 seq 一片不发；
⑤ 已流分片的合成失败补失败结束片（壳的半截槽位能收尾）。
全部走真实 drain/状态机，不碰网络。
"""

from __future__ import annotations

import io
import wave

import pytest

from infrastructure.perception import voice_output as vo
from infrastructure.perception.voice import ports as vo_ports


class _FakePort:
    """收货侧替身：记录调用序列，可编排每段首片的判定。"""

    def __init__(self, verdicts: dict[int, str] | None = None):
        self.calls: list[tuple] = []
        self.verdicts = verdicts or {}

    def push_tts_stream_start(self, iid, seq, text, t0=0.0, reply_ts=0.0):
        self.calls.append(("start", seq))
        return self.verdicts.get(seq, "ok")

    def push_tts_stream_data(self, iid, seq, pcm):
        self.calls.append(("data", seq, pcm))
        return True

    def push_tts_stream_end(self, iid, seq, ok):
        self.calls.append(("end", seq, ok))
        return True

    def hold_tts_stream(self, iid, wav_bytes, text, seq=-1, t0=0.0, reply_ts=0.0):
        self.calls.append(("hold", seq, wav_bytes))
        return True

    def push_tts_audio(self, iid, wav_bytes, text, seq=-1, t0=0.0, reply_ts=0.0):
        self.calls.append(("whole", seq))
        return True

    def drop_tts_from(self, iid, ts):
        return ts

    def stop_web_tts(self, iid=""):
        return False

    def note_tts_timing(self, iid, key, seq=-1):
        return None

    def push_json_event(self, iid, msg):
        return None


def _bind(port):
    vo_ports.bind_playback_port(lambda: port)


@pytest.fixture(autouse=True)
def _restore_port_binding():
    """替身端口用完还原原绑定。快照在每条测试开始时现取——若在模块导入时刻取，
    会把「比我后导入的测试模块自绑的真端口」当成该还原的旧值清掉（污染实测：
    全量跑 test_stop_playback KeyError）。"""
    orig = vo_ports._provider
    yield
    vo_ports.bind_playback_port(orig)


def _pcm(tag: bytes, samples: int = 16) -> bytes:
    return tag * samples


def _reset():
    with vo._send_outbox_lock:
        vo._send_outbox.clear()
        vo._send_inflight.clear()
    vo._send_stream_state.clear()
    vo._send_held_pcm.clear()


def _stream_items(seq: int, chunks: list[bytes]) -> None:
    """按合成线程的出口顺序手工入队：首片→分片→结束片。"""
    vo._outbox_assign([seq])
    for i, c in enumerate(chunks):
        vo._outbox_put_chunk(seq, c, first=(i == 0), text=f"s{seq}", iid="i",
                             t0=1.0, reply_ts=2.0)
    vo._outbox_put_end(seq, True, text=f"s{seq}", iid="i", t0=1.0, reply_ts=2.0)


def test_stream_chunks_flow_in_order_then_release_inflight():
    port = _FakePort()
    _bind(port)
    _reset()
    _stream_items(3, [_pcm(b"a"), _pcm(b"b")])
    vo._drain_outbox()
    assert port.calls == [("start", 3), ("data", 3, _pcm(b"a")),
                          ("data", 3, _pcm(b"b")), ("end", 3, True)]
    assert 3 not in vo._send_inflight          # 结束片摘除在飞，下一段可发
    _bind(_FakePort())                         # 还原绑定，别污染别的测试


def test_blocked_stream_drops_everything_after_verdict():
    port = _FakePort(verdicts={7: "drop"})
    _bind(port)
    _reset()
    _stream_items(7, [_pcm(b"x"), _pcm(b"y")])
    vo._drain_outbox()
    assert port.calls == [("start", 7)]        # 只问了一次判定，片一个不发
    assert 7 not in vo._send_inflight
    _bind(_FakePort())


def test_held_stream_arrives_as_one_whole_wav():
    port = _FakePort(verdicts={9: "hold"})
    _bind(port)
    _reset()
    _stream_items(9, [_pcm(b"p", 800), _pcm(b"q", 800)])
    vo._drain_outbox()
    holds = [c for c in port.calls if c[0] == "hold"]
    assert len(holds) == 1 and holds[0][1] == 9
    wav = holds[0][2]
    with wave.open(io.BytesIO(wav)) as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, 24000)
        assert w.readframes(w.getnframes()) == _pcm(b"p", 800) + _pcm(b"q", 800)
    assert ("data", 9, _pcm(b"p", 800)) not in port.calls   # 扣住段零分片泄漏
    _bind(_FakePort())


def test_larger_seq_waits_until_smaller_stream_ends():
    port = _FakePort()
    _bind(port)
    _reset()
    vo._outbox_assign([5, 6])
    vo._outbox_put_chunk(5, _pcm(b"a"), first=True, text="s5", iid="i", t0=1.0, reply_ts=2.0)
    vo._outbox_put_chunk(6, _pcm(b"z"), first=True, text="s6", iid="i", t0=1.0, reply_ts=2.0)
    vo._drain_outbox()
    seqs = [c[1] for c in port.calls]
    assert 6 not in seqs                        # 5 还没收尾，6 一片不发
    vo._outbox_put_end(5, True, text="s5", iid="i", t0=1.0, reply_ts=2.0)
    vo._drain_outbox()
    seqs = [c[1] for c in port.calls]
    assert seqs[:3] == [5, 5, 5]                # 5 的首片（start+data）与结束片已发
    assert 6 in seqs                            # 5 收尾后 6 放行
    _bind(_FakePort())


def test_fail_marker_after_partial_chunks():
    port = _FakePort()
    _bind(port)
    _reset()
    vo._outbox_assign([4])
    vo._outbox_put_chunk(4, _pcm(b"c"), first=True, text="s4", iid="i", t0=1.0, reply_ts=2.0)
    # 合成中途炸了：worker 的 except 路径补失败结束片
    vo._outbox_put_end(4, False, text="s4", iid="i", t0=1.0, reply_ts=2.0)
    vo._drain_outbox()
    assert ("data", 4, _pcm(b"c")) in port.calls
    assert ("end", 4, False) in port.calls      # 失败标记下行，壳的半截槽位能收尾
    assert 4 not in vo._send_inflight
    _bind(_FakePort())


def test_no_session_falls_back_to_whole_cross_process(monkeypatch):
    """None=本进程无会话（worker 合成拓扑）→ 攒整段走 _send_web_tts 跨进程兜底。

    实锤（2026-12-07 13:3x）：worker 绑的是无会话 hub，首片判定拿 None，旧实现
    把 None 落进 blocked=整段丢弃=B4 上线后 worker 合成的语音全哑。正解=None
    与 B4 前整段路同语义：攒满整段交 _send_web_tts（内部 HTTP push→master 全量
    裁决），分片一个不过闸；记账归 _send_web_tts，END 不双写。
    """
    port = _FakePort(verdicts={6: None})        # 首片判定返回 None
    _bind(port)
    _reset()
    wholes: list[tuple] = []
    monkeypatch.setattr(vo, "_send_web_tts",
                        lambda audio, text, iid="", seq=-1, t0=0.0, reply_ts=0.0:
                        wholes.append((seq, audio)) or True)
    vo._outbox_assign([6])
    vo._outbox_put_chunk(6, _pcm(b"p", 700), first=True, text="s6", iid="i", t0=1.0, reply_ts=2.0)
    vo._outbox_put_chunk(6, _pcm(b"q", 700), first=False, text="s6", iid="i", t0=1.0, reply_ts=2.0)
    vo._outbox_put_end(6, True, text="s6", iid="i", t0=1.0, reply_ts=2.0)
    vo._drain_outbox()
    assert port.calls == [("start", 6)]         # 只问了判定；分片零泄漏
    assert len(wholes) == 1 and wholes[0][0] == 6
    with wave.open(io.BytesIO(wholes[0][1])) as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, 24000)
        assert w.readframes(w.getnframes()) == _pcm(b"p", 700) + _pcm(b"q", 700)
    assert 6 not in vo._send_inflight
    _bind(_FakePort())
