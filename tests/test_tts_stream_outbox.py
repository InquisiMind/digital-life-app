"""B4 流式下发：发送端 outbox 分片状态机。

五条行为锁（zhp 拍板的验收项）：
① 通过裁决的分片按序直发、结束片摘除在飞（保序给下一段放行）；
② 拒绝段的剩余分片全部丢弃（没放行=一个字节不出）；
③ 扣住段攒满整段走旧扣住路（hold_tts_stream 收到的是完整 WAV）；
④ 跨段保序：小 seq 未收尾，大 seq 一片不发；
⑤ 已流分片的合成失败补失败结束片（壳的半截槽位能收尾）；
⑥ 登记过在飞的 seq 必须走到终态（2026-12-12 一次打断后永久哑）：打断时
   排队即撤丢掉的段要经 _outbox_skip 宣告，之后的回复照常发得出去；
⑦ 铁律的第二道防线=发送线程的在飞自检：等的那一段要是被忘了（不在排队/
   不在合成/没有音频待发）就越过并告警；活着的三种位置都不误判。
全部走真实 drain/状态机，不碰网络。
"""

from __future__ import annotations

import io
import logging
import queue
import threading
import time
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
        vo._synth_active.clear()
    vo._send_stream_state.clear()
    vo._send_held_pcm.clear()


def _synthesizing(*seqs: int) -> None:
    """标记「正在合成」：合成线程取走一段、到把音频投进 outbox 之前，seq 活在这里。"""
    with vo._send_outbox_lock:
        vo._synth_active.update(seqs)


class _OwnQueue(queue.Queue):
    """只给本测试线程取段的队列。更早的测试起过的真合成线程（tts-synth-*）也读模块
    全局名 _tts_queue、每 0.3s 醒来看一眼——它们来取一律当空，否则会抢走测试自己的
    段（全量跑时真发生：三条用例因此失败/卡死，单跑这份文件却看不见）。"""

    def get_nowait(self):
        if threading.current_thread().name.startswith("tts-synth"):
            raise queue.Empty
        return super().get_nowait()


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
    _synthesizing(5, 6)                         # 两段都在合成线程手里
    vo._outbox_put_chunk(5, _pcm(b"a"), first=True, text="s5", iid="i", t0=1.0, reply_ts=2.0)
    vo._outbox_put_chunk(6, _pcm(b"z"), first=True, text="s6", iid="i", t0=1.0, reply_ts=2.0)
    vo._drain_outbox()
    seqs = [c[1] for c in port.calls]
    assert 6 not in seqs                        # 5 还没收尾，6 一片不发
    vo._outbox_put_end(5, True, text="s5", iid="i", t0=1.0, reply_ts=2.0)
    with vo._send_outbox_lock:
        vo._synth_active.discard(5)             # 合成线程：投完 outbox 才摘「正在合成」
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


# ── ⑥ 在飞铁律：无音频的段必须宣告 ───────────────────────────────────────────


def _queued(seq: int, reply_ts: float, iid: str = "i", section: str = "sec") -> tuple:
    return (seq, f"s{seq}", "doubao:x", "+0%", iid, reply_ts, section)


def test_interrupt_releases_dropped_chunks_and_the_next_reply_still_flows(monkeypatch, caplog):
    """2026-12-12 实况复现：旧回复 30~33 四段已分配序号，30/31 被合成线程取走、
    32/33 还在排队；此刻对方插话 → stop_playback 把 32/33 当场丢掉。
    改前：丢弃不宣告，32/33 永远在飞，发送线程判「有更小的段没好」死等——
    之后合成的每一段都发不出去（13:37:29 一次打断，后面 80 多段全哑）。"""
    monkeypatch.setattr(vo, "_tts_queue", _OwnQueue())   # 私有队列：真合成线程别来消费
    port = _FakePort(verdicts={30: "drop", 31: "drop"})    # 在飞的两段=旧回复，收货点拒
    _bind(port)
    _reset()
    vo._outbox_assign([30, 31, 32, 33])
    vo._tts_queue.put(_queued(32, 100.0))
    vo._tts_queue.put(_queued(33, 100.5))
    vo._outbox_assign([34])                                 # 打断之后才入队的新回应
    vo._tts_queue.put(_queued(34, time.time() + 60))

    assert vo.stop_playback(instance_id="i") is False
    assert [it[0] for it in list(vo._tts_queue.queue)] == [34]
    assert vo._send_inflight == {30, 31, 34}                # 丢掉的两段摘除在飞；新回应照旧

    _stream_items(30, [_pcm(b"a")])                         # 30/31 合成回来 → 收货点拒
    _stream_items(31, [_pcm(b"b")])
    _stream_items(34, [_pcm(b"c")])                         # 新回合成完 → 必须发得出去
    with caplog.at_level(logging.INFO, logger="infrastructure.perception.voice_output"):
        vo._drain_outbox()
    assert ("start", 34) in port.calls and ("end", 34, True) in port.calls
    assert not vo._send_inflight and not vo._send_outbox
    skips = [r.getMessage() for r in caplog.records if "TTS send skip" in r.getMessage()]
    assert skips == ["TTS send skip: seq=32（打断时排队即撤，越过）",
                     "TTS send skip: seq=33（打断时排队即撤，越过）"]   # 丢弃有日志


# ── ⑦ 在飞自检：铁律的第二道防线 ───────────────────────────────────────────

_LOG = "infrastructure.perception.voice_output"


def test_forgotten_inflight_seq_is_skipped_by_the_sender(monkeypatch, caplog):
    """一条漏宣告的丢弃路径把 seq 留在在飞里（不在排队/合成/待发）：发送线程
    自己认出来、越过并大声告警——后果是一行告警，不是又一次永久哑。"""
    alerts: list[tuple] = []
    monkeypatch.setattr(vo, "_report_alert", lambda *a: alerts.append(a))
    port = _FakePort()
    _bind(port)
    _reset()
    monkeypatch.setattr(vo, "_tts_queue", _OwnQueue())
    vo._outbox_assign([41])                   # 只登记，哪儿都没有=被忘了
    _stream_items(42, [_pcm(b"x")])
    with caplog.at_level(logging.INFO, logger=_LOG):
        vo._drain_outbox()
    assert ("start", 42) in port.calls        # 后面的段发得出去
    assert not vo._send_inflight and not vo._send_outbox
    warns = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warns) == 1 and "在飞自检" in warns[0] and "seq=41" in warns[0]
    skips = [r.getMessage() for r in caplog.records if "TTS send skip" in r.getMessage()]
    assert skips == ["TTS send skip: seq=41（在飞自检：不在排队/合成/待发，越过）"]
    assert [a[0] for a in alerts] == ["tts_inflight_leak"]


def test_live_earlier_segment_is_waited_for_not_skipped(monkeypatch, caplog):
    """活着的三种位置——还在排队 / 正在合成 / 分片先到结束片未到——自检都不
    误判：后面的段照旧等它（自检只在「三个位置都不在」时才动手）。"""
    port = _FakePort()
    _bind(port)
    _reset()
    q = _OwnQueue()
    monkeypatch.setattr(vo, "_tts_queue", q)

    vo._outbox_assign([51])                   # ① 还在排队
    q.put(_queued(51, 100.0))
    _stream_items(54, [_pcm(b"x")])
    vo._drain_outbox()
    assert port.calls == [] and 51 in vo._send_inflight

    q.get_nowait()
    _synthesizing(51)                         # ② 被合成线程取走，还没出音频
    vo._drain_outbox()
    assert port.calls == []

    vo._outbox_put_chunk(51, _pcm(b"a"), first=True, text="s51", iid="i", t0=1.0, reply_ts=2.0)
    vo._drain_outbox()                        # ③ 首片发出，结束片未到
    assert port.calls == [("start", 51), ("data", 51, _pcm(b"a"))]

    vo._outbox_put_end(51, True, text="s51", iid="i", t0=1.0, reply_ts=2.0)
    with vo._send_outbox_lock:
        vo._synth_active.discard(51)
    vo._drain_outbox()
    assert ("end", 51, True) in port.calls and ("start", 54) in port.calls
    assert not vo._send_inflight and not vo._send_outbox
    assert not [r for r in caplog.records
                if "在飞自检" in r.getMessage()]   # 活着的不被告警


def test_selfcheck_off_restores_the_old_wait(monkeypatch):
    """回退档：关掉自检=发送线程回到「死等更小 seq」的旧行为。"""
    monkeypatch.setenv("DL_TTS_INFLIGHT_SELFCHECK", "0")
    port = _FakePort()
    _bind(port)
    _reset()
    monkeypatch.setattr(vo, "_tts_queue", _OwnQueue())
    vo._outbox_assign([61])
    _stream_items(62, [_pcm(b"x")])
    vo._drain_outbox()
    assert port.calls == [] and 62 in vo._send_outbox


class _Stop(BaseException):
    pass


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_synth_thread_marks_synthesizing_and_always_releases(monkeypatch, caplog):
    """合成线程走真实的取段口与循环：取走即登记「正在合成」，合成完/合成炸
    都摘掉（在 finally 里）；失败段经 _outbox_skip 宣告。线程处理完两段后由
    _Stop 主动退出（上面的 filterwarnings 就是为此）。"""
    q = _OwnQueue()
    ready = threading.Event()
    sent: list[int] = []
    monkeypatch.setattr(vo, "_tts_queue", q)
    monkeypatch.setattr(vo, "_tts_dequeue_ready", ready)
    monkeypatch.setattr(vo, "_notify_turn_anchor", lambda *a: None)
    monkeypatch.setattr(vo, "_report_alert", lambda *a: None)
    monkeypatch.setattr(vo, "_send_web_tts",
                        lambda audio, text, iid="", seq=-1, t0=0.0, reply_ts=0.0:
                        sent.append(seq) or True)
    _reset()
    vo._outbox_assign([71, 72])
    # 各用各的分段：同分段合成串行，别的测试留下的真线程若卡在「sec」的回落链里
    # （组合跑时实锤），本用例的线程会排在它后面超时——分段不同互不排队。
    q.put(_queued(71, 100.0, section="own-71"))
    q.put(_queued(72, 100.1, section="own-72"))
    seen: list[set[int]] = []
    real = vo._synthesize_item

    def _synth_ok(*a, **k):
        return b"w", {}

    def _synth_boom(*a, **k):
        raise RuntimeError("合成炸了")

    def _record_then_stop(item):
        seen.append(set(vo._synth_active) & {71, 72})   # 只看这两段（别的线程各有各的段）
        real(item)
        if item[0] == 72:
            raise _Stop()                      # 处理完两段后让线程退出

    calls = iter((_synth_ok, _synth_boom))
    monkeypatch.setattr(vo, "_synth_one", lambda *a, **k: next(calls)(*a, **k))
    monkeypatch.setattr(vo, "_synthesize_item", _record_then_stop)
    th = threading.Thread(target=vo._synth_worker_loop, daemon=True)
    # 结局只看这两段，日志从线程起跑前就开始收：进程里可能还有更早的测试起的真发送
    # 线程（事件一置位就扫 outbox），它会抢在断言之前把 71 发走、把 72 的占位越过。
    with caplog.at_level(logging.INFO, logger=_LOG):
        ready.set()
        th.start()
        th.join(5)
        assert not th.is_alive()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and vo._send_inflight & {71, 72}:
            vo._drain_outbox()
            time.sleep(0.02)
    assert seen == [{71}, {72}]                # 合成期间两段各自「正在合成」
    assert not (vo._synth_active & {71, 72})   # 成功/失败都摘掉「正在合成」
    assert [s for s in sent if s in (71, 72)] == [71]        # 71 正常交付
    assert not (vo._send_inflight & {71, 72})                # 两段都走到终态
    assert any(r.getMessage() == "TTS send skip: seq=72（合成失败，越过）"
               for r in caplog.records)                      # 72 以「无音频」越过


def test_next_segment_wakes_on_enqueue_and_has_a_polling_fallback(monkeypatch):
    """取段口不持锁等队列：入队即醒（不靠轮询，出声延迟不添一笔）；事件没被
    置位时轮询兜底也能取到（0.3s 一轮）。"""
    q = _OwnQueue()
    ready = threading.Event()
    monkeypatch.setattr(vo, "_tts_queue", q)
    monkeypatch.setattr(vo, "_tts_dequeue_ready", ready)
    q.put(_queued(81, 100.0))
    ready.set()
    t0 = time.monotonic()
    assert vo._next_segment()[0] == 81
    assert time.monotonic() - t0 < 0.25        # 远小于轮询周期=事件唤醒
    with vo._send_outbox_lock:
        vo._synth_active.clear()
    q.put(_queued(82, 100.1))                  # 没人置位事件
    t0 = time.monotonic()
    assert vo._next_segment()[0] == 82
    assert time.monotonic() - t0 < 2.0         # 轮询兜底能取到
    with vo._send_outbox_lock:
        vo._synth_active.clear()


def test_synth_failure_skip_keeps_its_own_reason(monkeypatch, caplog):
    _bind(_FakePort())
    _reset()
    vo._outbox_assign([9])
    vo._outbox_skip(9)                                               # 合成失败：缺省原因
    with caplog.at_level(logging.INFO, logger="infrastructure.perception.voice_output"):
        vo._drain_outbox()
    assert [r.getMessage() for r in caplog.records if "TTS send skip" in r.getMessage()] == [
        "TTS send skip: seq=9（合成失败，越过）"]
    assert vo._send_inflight == set()


# ── ⑧ 唯一的发送线程不许死 ──────────────────────────────────────────────────


def _private(func, **names):
    """同一段代码、私有的全局名。进程里可能还有更早的测试起过的真发送/合成线程，
    它们也读模块全局名（_send_outbox_ready / _tts_queue …）——把要换的名字放进私有
    名字空间再跑，测试与真线程谁也碰不到谁。"""
    import types

    ns = dict(func.__globals__)
    ns.update(names)
    return types.FunctionType(func.__code__, ns, func.__name__, func.__defaults__, func.__closure__)


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_sender_thread_survives_a_drain_error():
    """发送线程是唯一交付出口：冲发送缓冲时出错，记日志、下一轮继续，线程不死
    （它一死=永久哑，连在飞自检也没了）。第三轮由 _Stop 主动退出。"""
    ready = threading.Event()
    calls: list[int] = []

    def _drain():
        calls.append(len(calls) + 1)
        if len(calls) == 1:
            raise RuntimeError("冲发送缓冲炸了")
        if len(calls) == 3:
            raise _Stop()

    loop = _private(vo._send_worker_loop, _send_outbox_ready=ready, _drain_outbox=_drain)
    ready.set()
    th = threading.Thread(target=loop, daemon=True)
    th.start()
    for _ in range(100):                      # 事件只置位一次，后两轮靠 0.5s 轮询
        ready.set()
        if not th.is_alive():
            break
        time.sleep(0.02)
    assert not th.is_alive() and calls == [1, 2, 3]   # 第一轮出错后第二、三轮照跑


def test_selfcheck_error_is_treated_as_alive():
    """自检自己出错（比如队列状态读不了）→ 当那段活着，不越过。"""
    import types

    class _Boom:
        def __enter__(self):
            raise RuntimeError("队列状态读不了")

        def __exit__(self, *a):
            return False

    check = _private(vo._inflight_forgotten,
                     _tts_queue=types.SimpleNamespace(queue=[], mutex=_Boom()))
    assert check(91) is False
