"""火山豆包流式 ASR（volc_sauc provider，2026-11-01 接入）。

覆盖三件事：
1. volc_sauc 协议纯函数层：帧构造（header+size+gzip）、full_request 结构、
   下行解析（seq/错误帧/坏帧）；
2. VolcSaucStream 结果分发：utterances definite → on_sentence(text,bg,ed)
   （时间戳回退与去重）、result.text → on_partial；
3. web_voice 分发与校验：provider=volc_sauc 时凭据走豆包两件套
   （与 TTS 同源 perception.doubao）即可建会话。

协议的为什么见 volc_sauc.py 段头备忘（TTS↔ASR 回环实测记录）。
全部 mock/tmp_path，绝不触碰真实 apps/ 与网络。
"""

from __future__ import annotations

import gzip
import json
import struct
import threading
import time
from unittest.mock import MagicMock, patch

import websocket

import application.console.config_center as cc
from infrastructure.perception import web_voice
from infrastructure.perception.config import PerceptionConfig
from infrastructure.perception.volc_sauc import (
    _HDR_AUDIO,
    _HDR_AUDIO_LAST,
    _HDR_FULL_CLIENT,
    KEEPALIVE_INTERVAL,
    PING_INTERVAL,
    PONG_DEAD_S,
    VolcSaucStream,
    _keepalive_step,
    _ms,
    full_request,
    make_frame,
    parse_response,
)


def _srv_frame(obj: dict, *, flags: int = 0b0001, seq: int | None = 1,
               msg_type: int = 0b1001) -> bytes:
    """镜像服务端下行帧：4B 头 + [seq] + size + gzip(JSON)。"""
    hdr = bytes([0x11, (msg_type << 4) | flags, 0x11, 0x00])  # JSON+gzip
    body = gzip.compress(json.dumps(obj).encode())
    out = hdr
    if flags & 0b0001:
        out += struct.pack(">i", seq if seq is not None else 0)
    return out + struct.pack(">I", len(body)) + body


# ────────────────────────── 帧构造与解析（纯函数） ──────────────────────────

def test_make_frame_gzip_roundtrip():
    payload = b"\x01\x00" * 1600
    frame = make_frame(_HDR_AUDIO, payload)
    assert frame[:4] == _HDR_AUDIO
    size = struct.unpack(">I", frame[4:8])[0]
    assert len(frame) == 8 + size
    assert gzip.decompress(frame[8:]) == payload


def test_full_request_structure():
    req = json.loads(full_request("uid-1"))
    assert req["user"]["uid"] == "uid-1"
    assert req["audio"] == {"format": "pcm", "codec": "raw", "rate": 16000,
                            "bits": 16, "channel": 1}
    r = req["request"]
    assert r["model_name"] == "bigmodel"
    assert r["show_utterances"] is True       # 拿 definite/时间戳（成句+声纹链）
    assert r["result_type"] == "full"         # 全量文本（2026-11-01 实测改定：
    #                                           single 声明增量但服务端仍回全量，
    #                                           队列层只吃 utterances，text 不喂）
    assert r["enable_nonstream"] is True      # 二遍识别（句末重识别提准）
    assert r["enable_punc"] is True and r["enable_itn"] is True


def test_parse_response_seq_frame():
    data = _srv_frame({"result": {"text": "你好"}}, seq=7)
    out = parse_response(data)
    assert out["result"]["text"] == "你好"
    assert out["_seq"] == 7 and out["_flags"] == 0b0001


def test_parse_response_no_seq_frame():
    data = _srv_frame({"result": {}}, flags=0b0000)
    out = parse_response(data)
    assert out["_seq"] is None


def test_parse_response_error_frame():
    body = gzip.compress('{"error":"not granted"}'.encode())
    data = (bytes([0x11, 0xF0, 0x10, 0x00])
            + struct.pack(">I", 45000000) + struct.pack(">I", len(body)) + body)
    out = parse_response(data)
    assert out["_error"] == 45000000
    assert "not granted" in out["message"]


def test_parse_response_bad_frames():
    for bad in (b"", b"\x11", b"\x11\x10\x11"):
        out = parse_response(bad)
        assert out.get("_error") == -1


def test_ms_helper():
    assert _ms(123) == 123
    assert _ms("4020") == 4020
    assert _ms(None) is None and _ms(True) is None and _ms("x") is None


# ────────────────────────── 结果分发（definite/partial） ──────────────────────────

def _stream_with_hooks() -> tuple[VolcSaucStream, dict]:
    got: dict = {"sentences": [], "partials": [], "errors": []}
    s = VolcSaucStream(
        api_key="t",
        on_partial=got["partials"].append,
        on_sentence=lambda *a: got["sentences"].append(a),
        on_error=got["errors"].append,
    )
    return s, got


def test_dispatch_definite_sentence_with_timestamps():
    s, got = _stream_with_hooks()
    s._dispatch_result({"utterances": [
        {"definite": True, "text": "今天天气不错。", "start_time": 120, "end_time": 980},
    ]})
    assert got["sentences"] == [("今天天气不错。", 120, 980)]


def test_dispatch_definite_start_time_falls_back_to_last_end():
    """回环实测：末句 definite 的 start_time 可能为空——回退上一句 end_time。"""
    s, got = _stream_with_hooks()
    s._dispatch_result({"utterances": [
        {"definite": True, "text": "第一句。", "start_time": 0, "end_time": 500},
        {"definite": True, "text": "第二句。", "end_time": 1200},  # 无 start_time
    ]})
    assert got["sentences"] == [("第一句。", 0, 500), ("第二句。", 500, 1200)]


def test_dispatch_definite_dedup():
    """同一 definite 分句会在后续响应重复出现——按 (bg,ed) 去重只发一次。"""
    s, got = _stream_with_hooks()
    utt = {"utterances": [{"definite": True, "text": "你好。", "start_time": 0, "end_time": 400}]}
    s._dispatch_result(utt)
    s._dispatch_result(utt)
    assert got["sentences"] == [("你好。", 0, 400)]


def test_dispatch_partial_only_on_change():
    """末位未定稿句 = 句级 partial（带句 key=start_time）；未变不重发；
    result.text 流级全量不喂（重复双写的总根源，2026-11-01 实测定案）。"""
    s, got = _stream_with_hooks()
    s._dispatch_result({"utterances": [
        {"definite": False, "text": "今天", "start_time": 0, "end_time": 300},
    ]})
    s._dispatch_result({"utterances": [      # 同句未变 → 不重复
        {"definite": False, "text": "今天", "start_time": 0, "end_time": 400},
    ]})
    s._dispatch_result({"utterances": [
        {"definite": False, "text": "今天天气", "start_time": 0, "end_time": 600},
    ]})
    # 流级全量混进来也不产生任何事件
    s._dispatch_result({"text": "今天天气"})
    # hook 是单参旧签名（append）→ key 走兼容路径不传；key 契约由
    # web_voice 集成侧（句 ID 同 key 替换）覆盖
    assert got["partials"] == ["今天", "今天天气"]


# ────────────── 服务端不给时间戳的连接（2026-12-11 15:53 双投案）──────────────
# 当天 15:52:58 那条云端流 15 条 partial 全无 start_time（对照 15:41 那条 10 条
# 都有），定稿回退成 bg=0。此前 partial 侧不兜底 → 草稿无区间、定稿带区间，
# 队列的区间对账两头对不上：草稿先被字停兜底投出（事件 5752），迟到的改写定稿
# 被当成新句再投一遍（事件 5753）。同一段音频只喂了一次——是队列投了两份。

def _key_stream(on_partial, on_sentence=None) -> VolcSaucStream:
    return VolcSaucStream(
        api_key="t",
        on_partial=on_partial,
        on_sentence=on_sentence or (lambda *a: None),
        on_error=lambda *a: None,
    )


def test_dispatch_partial_start_time_falls_back_to_last_end():
    """partial 与 definite 的兜底同源：同句两边拿到同一个起点。"""
    keys: list = []
    s = _key_stream(lambda text, key=None: keys.append(key))
    s._dispatch_result({"utterances": [
        {"definite": False, "text": "烦，那我觉得", "end_time": 900},          # 连接首句
    ]})
    s._dispatch_result({"utterances": [
        {"definite": True, "text": "烦，那我觉得应该还好。", "end_time": 1500},
    ]})
    s._dispatch_result({"utterances": [
        {"definite": False, "text": "下一句", "end_time": 2400},                 # 第二句
    ]})
    assert keys == [0, 1500]            # = 各自 definite 的回退起点


def test_dispatch_partial_start_time_present_is_kept():
    keys: list = []
    s = _key_stream(lambda text, key=None: keys.append(key))
    s._dispatch_result({"utterances": [
        {"definite": False, "text": "今天", "start_time": 2200, "end_time": 3000},
    ]})
    assert keys == [2200]               # 服务端给了就用服务端的


_DRAFT = "烦，那我觉得应该还好，就是小满一个，以及小满的后台一个也还好，如果是这样子的话"
_FINAL = "发，那我觉得应该还好。就是小满一个，以及小满的呃后台一个，也还好，如果是这样子的话。"


def _no_timestamp_pipeline():
    """整条连接不给时间戳：ASR 客户端 → 转写队列，换算与 web_voice 同款
    （环零点 + 毫秒×32）。"""
    from infrastructure.perception.voice.transcript import UtteranceBuffer

    buf = UtteranceBuffer()
    zero = 11501120
    s = _key_stream(
        lambda text, key=None: buf.feed_partial(
            text, bg=None if key is None else zero + int(key * 32)),
        lambda text, bg, ed: buf.feed_sentence(
            text, bg=zero + int(bg * 32), ed=zero + int(ed * 32)),
    )
    return s, buf


def test_no_timestamp_draft_then_rewritten_definite_not_redelivered():
    """案发形状：草稿被字停兜底投出，0.x 秒后改写过的定稿到达——投出即终局。"""
    s, buf = _no_timestamp_pipeline()
    for t in ("烦，那。", "烦，那我觉得应该还好。", _DRAFT):
        s._dispatch_result({"utterances": [{"definite": False, "text": t, "end_time": 4000}]})
    assert buf.consume(force=True) == _DRAFT       # 投时是什么文本投什么
    s._dispatch_result({"utterances": [{"definite": True, "text": _FINAL, "end_time": 9682}]})
    assert buf.consume(force=True) == ""           # 改写定稿：不再投第二遍


def test_no_timestamp_late_definite_only_adds_unsaid_tail():
    """同上，但定稿比草稿多出没投过的尾：只补尾差，已投部分不重投。"""
    s, buf = _no_timestamp_pipeline()
    for t in ("烦，那。", "烦，那我觉得应该还好"):
        s._dispatch_result({"utterances": [{"definite": False, "text": t, "end_time": 4000}]})
    assert buf.consume(force=True) == "烦，那我觉得应该还好"
    s._dispatch_result({"utterances": [
        {"definite": True, "text": "烦，那我觉得应该还好，就是小满一个", "end_time": 5000},
    ]})
    assert buf.consume(force=True) == "，就是小满一个"


def test_no_timestamp_next_sentence_still_delivered():
    """丢的只是已投草稿的改写版：下一句照常投（别把「丢重复」做成「吞新句」）。"""
    s, buf = _no_timestamp_pipeline()
    s._dispatch_result({"utterances": [
        {"definite": False, "text": "烦，那我觉得应该还好", "end_time": 1500},
    ]})
    assert buf.consume(force=True) == "烦，那我觉得应该还好"
    s._dispatch_result({"utterances": [
        {"definite": True, "text": "发，那我觉得应该还好", "end_time": 1500},
    ]})
    assert buf.consume(force=True) == ""
    s._dispatch_result({"utterances": [{"definite": False, "text": "那我们开始吧", "end_time": 3000}]})
    s._dispatch_result({"utterances": [{"definite": True, "text": "那我们开始吧。", "end_time": 3000}]})
    assert buf.consume(force=True) == "那我们开始吧。"


def test_dispatch_ignores_indefinite_and_empty():
    """非末位的未定稿句不触发 partial（后续有非空定稿句时）；空文本句整条忽略。"""
    s, got = _stream_with_hooks()
    s._dispatch_result({"utterances": [
        {"definite": False, "text": "还在说", "start_time": 0, "end_time": 300},
        {"definite": True, "text": "好。", "start_time": 300, "end_time": 500},
        {"definite": True, "text": "", "start_time": 500, "end_time": 600},
    ]})
    assert got["sentences"] == [("好。", 300, 500)] and got["partials"] == []


# ────────────────────────── 保活与超时自愈（2026-11-01 生产踩坑） ──────────────────────────

def test_keepalive_interval_has_margin():
    """服务端音频包超时 ~6-15s（45000081 判死）——保活间隔必须留足余量。"""
    assert KEEPALIVE_INTERVAL <= 5.0


def test_keepalive_step_flushes_residue_first():
    """残块尾巴（VAD 关门留下的 <100ms）必须先冲掉——曾因 `not buf` 条件
    把保活整个卡死 → 服务端音频包超时判死会话。"""
    residue = b"\x01" * 1200
    payload, buf = _keepalive_step(residue)
    assert payload == residue and buf == b""
    payload, buf = _keepalive_step(b"")
    assert payload == b"\x00" * 3200 and buf == b""


def _err_frame_bytes(code: int) -> bytes:
    body = gzip.compress(b'{"error":"x"}')
    return (bytes([0x11, 0xF0, 0x10, 0x00])
            + struct.pack(">I", code) + struct.pack(">I", len(body)) + body)


class _Frame:
    def __init__(self, data: bytes) -> None:
        self.data = data


class _OneShotWS:
    """镜像 websocket 库的低层接收口 recv_data_frame(control_frame=True)：
    items 逐个返回——bytes=数据帧，"pong"/"ping"=控制帧；发完抛断连。"""

    def __init__(self, items: list):
        self._items = list(items)

    def recv_data_frame(self, control_frame: bool = False):
        if not self._items:
            raise ConnectionResetError("closed")
        item = self._items.pop(0)
        if item == "pong":
            return websocket.ABNF.OPCODE_PONG, _Frame(b"")
        if item == "ping":
            return websocket.ABNF.OPCODE_PING, _Frame(b"")
        return websocket.ABNF.OPCODE_BINARY, _Frame(item)


def test_recv_audio_timeout_is_recoverable():
    """45000081（等音频包超时，会话已结束）→ 不算硬错：静默重连新会话。"""
    s, got = _stream_with_hooks()
    s._started.set()
    ws = _OneShotWS([_err_frame_bytes(45000081)])
    s._ws = ws
    s._recv_loop(ws)
    assert s._error is None
    assert got["errors"] == []
    assert s._recv_dead.is_set()  # 发送线程将统一重连


def test_recv_other_errors_still_fatal():
    s, got = _stream_with_hooks()
    s._started.set()
    ws = _OneShotWS([_err_frame_bytes(45000000)])
    s._ws = ws
    s._recv_loop(ws)
    assert s._error is not None and "45000000" in s._error
    assert len(got["errors"]) == 1
    assert s._closed.is_set()


def test_recv_disconnect_sets_reconnect_flag():
    """服务端断连（非主动 finish）→ 接收线程退出去置重连标志。"""
    s, got = _stream_with_hooks()
    s._started.set()
    ws = _OneShotWS([])  # recv 直接抛 ConnectionResetError
    s._ws = ws
    s._recv_loop(ws)
    assert s._error is None and s._recv_dead.is_set()


# ────────────────────────── 协议级保活探测（2026-12-11 对话档不关流配套）──────────────────────────


def test_pong_liveness_window_leaves_room_for_a_lost_pong():
    """探测节奏：ping 比静音保活勤（探测不能被保活帧的节拍绑住）；判死窗要容得下
    偶发丢一个 pong，又远小于「整场对话聋掉」。"""
    assert PING_INTERVAL <= KEEPALIVE_INTERVAL
    assert 2 * PING_INTERVAL < PONG_DEAD_S <= 15.0


def test_recv_loop_records_pong_and_keeps_dispatching_data():
    """pong 在接收线程才看得到（库的低层 recv() 会丢控制帧）：记下它，数据帧照常分发。"""
    s, got = _stream_with_hooks()
    s._started.set()
    utt = {"text": "你好。", "definite": True, "start_time": 0, "end_time": 300}
    ws = _OneShotWS(["pong", _srv_frame({"result": {"utterances": [utt]}}), "ping"])
    s._ws = ws
    s._recv_loop(ws)
    assert s._pong_seen is True
    assert got["sentences"] == [("你好。", 0, 300)]   # ping 被库自动回掉，不打断分发
    assert s._recv_dead.is_set()                     # 帧发完断连：既有重连标志照置


def test_recv_loop_before_any_pong_has_no_liveness_baseline():
    s, _ = _stream_with_hooks()
    s._started.set()
    s._recv_loop(_OneShotWS([]))
    assert s._pong_seen is False


class _PingingWS:
    """发送侧替身：ping 计数，音频帧发送成功。"""

    def __init__(self) -> None:
        self.pings = 0

    def ping(self) -> None:
        self.pings += 1

    def send_binary(self, data: bytes) -> None:
        pass


def test_send_loop_declares_black_holed_connection_dead(monkeypatch):
    """连接黑洞：音频照发得出去、云端一个 pong 都不回——见过 pong 的连接上，
    最近一次 ping 距上一个 pong 超过判死窗 → 走接收侧死亡的重连路。"""
    s, _ = _stream_with_hooks()
    s._started.set()
    ws = _PingingWS()
    s._ws = ws
    s._pong_seen = True
    s._last_pong_at = time.time() - 30
    s._last_ping_at = time.time() - 20
    s._last_sent_at = time.time()        # 这一轮不发静音保活帧
    reconnect = MagicMock(return_value=False)   # 让循环在这里收住
    monkeypatch.setattr(s, "_reconnect", reconnect)
    s._send_loop()
    assert ws.pings == 1
    assert reconnect.call_count == 1


def test_send_loop_never_enforces_before_the_server_answered_a_ping(monkeypatch):
    """服务端不回 ping 时退回「不探测」：绝不因没见过 pong 就判死重连。"""
    s, _ = _stream_with_hooks()
    s._started.set()
    ws = _PingingWS()
    s._ws = ws
    reconnect = MagicMock(return_value=False)
    monkeypatch.setattr(s, "_reconnect", reconnect)
    s._last_ping_at = time.time() - 20   # 早该发 ping
    s._last_pong_at = time.time() - 60
    thread = threading.Thread(target=s._send_loop, daemon=True)
    thread.start()
    time.sleep(0.75)                    # 首轮 queue.get 超时（0.5s）后才走到探测
    s._finished = True
    s._send_queue.put(None)             # 唤醒循环：发尾包后收工
    thread.join(timeout=3.0)
    assert not thread.is_alive()
    assert ws.pings == 1
    assert reconnect.call_count == 0 and not s._recv_dead.is_set()


def test_ping_send_failure_routes_to_reconnect(monkeypatch):
    s, _ = _stream_with_hooks()
    s._started.set()

    class _DeadWS(_PingingWS):
        def ping(self) -> None:
            raise OSError("broken pipe")

    ws = _DeadWS()
    s._ws = ws
    assert s._send_ping() is False
    ws2 = _PingingWS()
    s._ws = ws2
    assert s._send_ping() is True and ws2.pings == 1
    s._ws = None
    assert s._send_ping() is True        # 重连窗口：没有可探的连接，不算失败


class _SilentServerWS:
    """连上了、请求也发出去了，服务端却一个回包都不给。"""

    def settimeout(self, _timeout) -> None:
        pass

    def send_binary(self, data: bytes) -> None:
        pass

    def recv_data_frame(self, control_frame: bool = False):
        raise ConnectionResetError("closed")

    def close(self) -> None:
        pass


def test_reconnect_without_server_ack_marks_the_stream_dead():
    """重连连上了、服务端却没在 10s 内回首包：发送线程到此退出——必须落
    _error。对话档不关流后，上层只认 _error 摘流重开；不落就是一条「看着
    活着、没人发送」的僵尸流，音频进队列永远发不出去。"""
    s, _ = _stream_with_hooks()
    errors: list[str] = []
    s._on_error = errors.append

    class _NeverAcked:
        """wait 恒 False：服务端一直不回首包（省掉真等 10 秒）。"""

        def wait(self, timeout=None) -> bool:
            return False

        def is_set(self) -> bool:
            return False

        def set(self) -> None:
            pass

        def clear(self) -> None:
            pass

    with patch.object(websocket, "create_connection", return_value=_SilentServerWS()):
        s._started = _NeverAcked()
        assert s._reconnect() is False
    assert s._error == "wait started timeout after reconnect"
    assert errors == ["wait started timeout after reconnect"]
    assert s._ws is None                      # 半开的连接就地关掉
    assert s.ok is False                      # 上层据此摘流


class _EndMarkingServerWS:
    """服务端镜像：收到尾包（last）→ 回一帧「末个定稿 + 结束标记」，之后连接一直
    开着、不再回任何包（真服务端就是这样：回了结束标记也不主动断）。"""

    def __init__(self, final_frame: bytes) -> None:
        self._final = final_frame
        self._inbox: list[bytes] = []

    def settimeout(self, _timeout) -> None:
        pass

    def send_binary(self, data: bytes) -> None:
        if data[:2] == _HDR_AUDIO_LAST[:2]:
            self._inbox.append(self._final)

    def recv_data_frame(self, control_frame: bool = False):
        deadline = time.time() + 6.0
        while time.time() < deadline:
            if self._inbox:
                return websocket.ABNF.OPCODE_BINARY, _Frame(self._inbox.pop(0))
            time.sleep(0.005)
        raise websocket.WebSocketTimeoutException("timeout")

    def ping(self) -> None:
        pass

    def close(self) -> None:
        pass


def test_end_marker_wakes_finish_wait():
    """主动收尾：服务端的结束标记（末个定稿随同一帧到）一到，finish 就该返回。
    以前只打日志，finish 每次干等满 4 秒——关流期间不许开新流，聆听档闲置关、
    进值守关之后开口就是 3 秒多没字。"""
    s, got = _stream_with_hooks()
    s._started.set()
    final = _srv_frame({"result": {"utterances": [
        {"definite": True, "text": "今天天气不错。", "start_time": 0, "end_time": 900},
    ]}}, flags=0b0011, seq=-1)
    ws = _EndMarkingServerWS(final)
    s._ws = ws
    threading.Thread(target=s._recv_loop, args=(ws,), daemon=True).start()
    threading.Thread(target=s._send_loop, daemon=True).start()
    t0 = time.time()
    s.finish()
    waited = time.time() - t0
    assert got["sentences"] == [("今天天气不错。", 0, 900)]   # 随结束标记那帧到的末句没丢
    assert s._closed.is_set()
    assert waited < 2.0            # 尾包前 send 队列最多等 0.5s；不再是干等 4 秒


# ──────────────────── 收尾回话不算流故障（2026-12-12 10:32「语音识别异常 55000000」误报）────────────────────


def _finish_against(reply: bytes) -> tuple[VolcSaucStream, dict, float]:
    """起收发两个线程，对着「收到尾包回 reply 这一帧」的服务端镜像走一遍 finish。"""
    s, got = _stream_with_hooks()
    s._started.set()
    ws = _EndMarkingServerWS(reply)
    s._ws = ws
    threading.Thread(target=s._recv_loop, args=(ws,), daemon=True).start()
    threading.Thread(target=s._send_loop, daemon=True).start()
    t0 = time.time()
    s.finish()
    return s, got, time.time() - t0


def test_close_handshake_terminal_frame_is_not_a_stream_error():
    """主动收尾时服务端回的终止帧（55000000 内部错误 / 45000081 超时判死）= 这条
    连接到此为止：不报 on_error、不落 _error、不置重连，finish 立刻返回。

    12-07、12-12 两次实测 55000000 都落在关流的同一秒——闲置关流的尾包一发，
    对面回的就是它；这条流已经没人要、结果本来就要丢。当成故障报，页面上就是
    一条「语音识别异常」告警；当成该重连更糟——发送线程发完尾包就退了，没人
    重连，finish 只能干等满 4 秒。"""
    for code in (55000000, 45000081):
        s, got, waited = _finish_against(_err_frame_bytes(code))
        assert waited < 2.0, code
        assert got["errors"] == [], code
        assert s._error is None and s.ok is True, code
        assert s._closed.is_set(), code
        assert not s._recv_dead.is_set(), code


def test_close_handshake_error_before_server_ack_is_not_fatal():
    """握手还没完成就被要求收尾（会话 stop / 进值守）：此后回的错误帧同样不算故障。"""
    s, got = _stream_with_hooks()          # _started 未置 = 还没收到首个回包
    ws = _OneShotWS([_err_frame_bytes(55000000)])
    s._ws = ws
    s._finished = True
    s._recv_loop(ws)
    assert got["errors"] == []
    assert s._error is None and s._closed.is_set()


def test_in_flight_error_still_reported_when_not_finishing():
    """对照：没在收尾的流报同一个码，照旧是故障（上面两条只管收尾阶段）。"""
    s, got = _stream_with_hooks()
    s._started.set()
    ws = _OneShotWS([_err_frame_bytes(55000000)])
    s._ws = ws
    s._recv_loop(ws)
    assert s._error is not None and "55000000" in s._error
    assert len(got["errors"]) == 1


def test_session_alerts_for_live_stream_error_but_not_for_close_handshake(tmp_path, monkeypatch):
    """会话层走真实路径：在飞的流报错 → 进告警中心 + 报页面；闲置关流时服务端在
    收尾回话里报同一个码 → 两样都不发生（12-12 10:32 告警条上的那条就是它）。"""
    monkeypatch.setattr(
        "infrastructure.config.get_project_root", lambda: tmp_path, raising=False
    )
    monkeypatch.setattr(
        "infrastructure.perception.voice_output._doubao_tts3_key",
        lambda iid=None: "dkey",
    )
    alerts: list = []
    monkeypatch.setattr(
        web_voice, "_report_alert", lambda kind, message, iid="": alerts.append(kind)
    )
    pushed: list = []
    with patch.object(web_voice.WebVoiceSession, "start", return_value=True):
        session = web_voice.WebVoiceSession("iid-x", config=_volc_cfg(), push_client=pushed.append)

    live = session._new_cloud_stream()     # ① 在飞的流报错
    live._started.set()
    ws = _OneShotWS([_err_frame_bytes(55000000)])
    live._ws = ws
    live._recv_loop(ws)
    assert alerts == ["asr_broken"]
    assert [m["type"] for m in pushed if isinstance(m, dict)] == ["asr_error"]

    dying = session._new_cloud_stream()    # ② 闲置关流，服务端在收尾回话里报错
    dying._started.set()
    ws2 = _EndMarkingServerWS(_err_frame_bytes(55000000))
    dying._ws = ws2
    threading.Thread(target=dying._recv_loop, args=(ws2,), daemon=True).start()
    threading.Thread(target=dying._send_loop, daemon=True).start()
    session._stream = dying
    session._kick_idle_close()
    deadline = time.time() + 3.0
    while session._stream_creating and time.time() < deadline:
        time.sleep(0.01)
    assert session._stream is None and not session._stream_creating
    assert dying._closed.is_set()
    assert alerts == ["asr_broken"]        # 没有新增
    assert [m["type"] for m in pushed if isinstance(m, dict)] == ["asr_error"]


def test_send_failure_while_finishing_is_not_reported(monkeypatch):
    """收尾阶段的另一条路：尾包发不出去（连接已被服务端收走）同样不上报。规矩落在
    _fire_error 这个唯一出口上，不是一条路堵一次；在飞的流发送失败照旧上报。"""
    monkeypatch.setattr("time.sleep", lambda *_a: None)   # 跳过重连前那 1 秒退避
    for finished, want_errors in ((True, 0), (False, 1)):
        s, got = _stream_with_hooks()
        s._started.set()
        s._finished = finished

        class _DeadWS:
            def send_binary(self, data: bytes) -> None:
                raise OSError(32, "Broken pipe")

        s._ws = _DeadWS()
        monkeypatch.setattr(s, "_reconnect", lambda: False)   # 不碰网络；真 _reconnect 对收尾中的流也是 False
        assert s._send_raw(b"x", pcm=b"\x00" * 3200) is False
        assert len(got["errors"]) == want_errors, finished


def test_fed_seconds_counts_audio_actually_sent():
    """fed_seconds = 真正发上网络的音频时长（字节÷32000），日预算阀的记数口径：
    重连窗口没发出去的帧不算，发成功的（含静音保活包）才算。"""
    s, _ = _stream_with_hooks()
    sent: list[bytes] = []

    class _WS:
        def send_binary(self, data: bytes) -> None:
            sent.append(data)

    s._started.set()
    s._ws = None                                    # 重连窗口
    assert s._send_raw(b"x", pcm=b"\x00" * 3200) is True
    assert s.fed_seconds == 0.0 and sent == []
    s._ws = _WS()
    s._send_raw(b"a", pcm=b"\x00" * 32000)          # 1 秒
    s._send_raw(b"b", pcm=b"\x00" * 3200)           # 0.1 秒保活包
    assert abs(s.fed_seconds - 1.1) < 1e-9
    assert sent == [b"a", b"b"]


# ────────────────────────── web_voice 分发与校验 ──────────────────────────

def _volc_cfg() -> PerceptionConfig:
    return PerceptionConfig(
        enabled=True,
        asr_provider="glm",
        stream_asr_provider="volc_sauc",  
    )


def test_session_builds_volc_stream_from_doubao_key(tmp_path, monkeypatch):
    """provider=volc_sauc → 凭据=TTS 同源豆包单钥匙；流按需建（懒开流）。

    2026-11-08 契约变更：构造期不再建流（静音零连接零计费，zhp 拍板），
    首个人声命中才经 _new_cloud_stream 建流——凭证接线断言挪到该构造点。
    2026-12-12 单钥匙收口：web_voice 用 _doubao_tts3_key 直通 VolcSaucStream(api_key=)。
    """
    monkeypatch.setattr(
        "infrastructure.config.get_project_root", lambda: tmp_path, raising=False
    )
    monkeypatch.setattr(
        "infrastructure.perception.voice_output._doubao_tts3_key",
        lambda iid=None: "dkey",
    )
    with patch.object(web_voice.WebVoiceSession, "start", return_value=True):
        session = web_voice.WebVoiceSession("iid-x", config=_volc_cfg(), push_client=lambda d: None)
    assert session._cloud_lazy is True
    assert session._stream is None            # 懒开流：构造期零连接
    stream = session._new_cloud_stream()      # 首个人声命中时的建流路径
    assert isinstance(stream, VolcSaucStream)
    assert stream._api_key == "dkey"          # 单钥匙直通流（两件套已退役）


def test_hub_volc_validation_passes_with_doubao_key(tmp_path, monkeypatch):
    """volc provider：豆包两件套齐即可建会话（讯飞已下线）。"""
    monkeypatch.setattr(
        "infrastructure.config.get_project_root", lambda: tmp_path, raising=False
    )
    monkeypatch.setattr(
        "infrastructure.perception.voice_output._doubao_tts3_key",
        lambda iid=None: "dkey",
    )
    hub = web_voice.WebVoiceHub()
    monkeypatch.setattr(hub, "_resolve_asr_config", lambda iid: _volc_cfg())

    class _FakeSession:
        token = 777

        def __init__(self, iid, config, push_client, barge_in_enabled=True, customer="", customer_name="", channel=""):
            pass

        def apply_settings(self, s):
            pass

        def start(self, silent_intent=None):
            return True

    with patch.object(web_voice, "WebVoiceSession", _FakeSession):
        ok, msg, token = hub.start_session("iid-x", lambda d: None)
    assert ok and token == 777, msg


def test_hub_volc_validation_fails_without_doubao_key(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "infrastructure.config.get_project_root", lambda: tmp_path, raising=False
    )
    monkeypatch.setattr(
        "infrastructure.perception.voice_output._doubao_tts3_key",
        lambda iid=None: "",
    )
    hub = web_voice.WebVoiceHub()
    monkeypatch.setattr(hub, "_resolve_asr_config", lambda iid: _volc_cfg())
    ok, msg, _ = hub.start_session("iid-x", lambda d: None)
    assert ok is False and "doubao" in msg


def test_admin_provider_options_and_doubao_paths():
    fields = {f.key: f for f in cc.FIELDS if f.section == "voice"}
    assert "voice.stream_asr_provider" not in fields   # 讯飞通道下线，字段随删
    assert fields["voice.doubao_api_key"].path == "perception.doubao.api_key"
    assert "voice.doubao_app_id" not in fields         # 两件套退役锁（2026-12-12 单钥匙收口）


# ────────────────────────── 节拍闸（ASR_PACE_MODE，2026-12-04） ──────────────────────────
# 背景：壳 AEC3 发散泵速 9× 实时透传到火山按 9× 计费（12-04 凌晨实锤）。
# 闸把发送钉死在 1× 实时：正常实时进料物理上不可能超速，超速帧=发散垃圾。

class _FakeClock:
    """可控时钟：替身 infrastructure.perception.volc_sauc.time。"""

    def __init__(self) -> None:
        self.t = 1000.0

    def time(self) -> float:
        return self.t


def _pace_stream(mode: str, clock: _FakeClock, *, empty: bool = False):
    import infrastructure.perception.volc_sauc as vs

    s, _got = _stream_with_hooks()
    s._pace_mode = mode
    # 缺省=真实启动态（桶满）；empty=True 模拟零额度（只验实时收支平衡）
    s._pace_tokens = 0.0 if empty else float(vs._PACE_BURST_FRAMES * vs.FRAME_SIZE)
    s._pace_last = clock.t  # 跳过首帧直通分支，直接进令牌桶逻辑
    return s


def test_pace_guard_off_always_allows(monkeypatch):
    import infrastructure.perception.volc_sauc as vs

    clock = _FakeClock()
    monkeypatch.setattr(vs, "time", clock)
    s = _pace_stream("off", clock)
    s._pace_tokens = -999999.0
    assert all(s._pace_allow() for _ in range(50))
    assert s._pace_dropped_total == 0


def test_pace_guard_realtime_never_blocked(monkeypatch):
    """零突发额度下按 100ms/帧 实时进料：令牌收支平衡，永不应拒。"""
    import infrastructure.perception.volc_sauc as vs

    clock = _FakeClock()
    monkeypatch.setattr(vs, "time", clock)
    s = _pace_stream("enforce", clock, empty=True)
    for _ in range(300):  # 30 秒实时流
        clock.t += 0.1
        assert s._pace_allow(), "实时进料被节拍闸误杀"
    assert s._pace_dropped_total == 0


def test_pace_guard_burst_then_block_and_recover(monkeypatch):
    """3 秒突发额度放行超速突发，额度耗尽后 enforce 拒、时间回补后恢复。"""
    import infrastructure.perception.volc_sauc as vs

    clock = _FakeClock()
    monkeypatch.setattr(vs, "time", clock)
    s = _pace_stream("enforce", clock)
    burst = vs._PACE_BURST_FRAMES
    for i in range(burst):  # 一口气 30 帧（突发额度内）
        assert s._pace_allow(), f"突发第 {i} 帧被拒"
    assert not s._pace_allow()  # 额度耗尽 → 拒
    clock.t += 0.05  # 仅回补 50ms（1600 < 3200）仍拒
    assert not s._pace_allow()
    clock.t += 2.0  # 回补 2s（64000）恢复
    assert s._pace_allow()


def test_pace_guard_shadow_counts_but_sends(monkeypatch):
    """shadow 模式：超速帧照发不误（返回 True），只累计记账。"""
    import infrastructure.perception.volc_sauc as vs

    clock = _FakeClock()
    monkeypatch.setattr(vs, "time", clock)
    s = _pace_stream("shadow", clock)
    for _ in range(vs._PACE_BURST_FRAMES + 5):
        assert s._pace_allow(), "shadow 不应真拦"
    assert s._pace_dropped_total == 5


def test_pace_mode_resolution_config_over_env_over_default(monkeypatch):
    """档位解析链（12-05 zhp 拍板转正）：显式配置 > env ASR_PACE_MODE >
    缺省 enforce。launchctl 塞 env 的 shadow 是临时观测协议（重启即丢不
    持久）；转正后缺省 enforce=正确性闸——正常实时进料物理上不可能超速，
    真超速必是壳侧泵异常的重复/陈旧垃圾帧，丢弃无损。"""
    from infrastructure.perception.volc_sauc import _pace_mode

    monkeypatch.setenv("ASR_PACE_MODE", "shadow")
    assert _pace_mode("off") == "off"          # 显式配置最高
    assert _pace_mode("") == "shadow"          # 空配置=落 env
    monkeypatch.delenv("ASR_PACE_MODE", raising=False)
    assert _pace_mode("") == "enforce"         # 无配置无 env=缺省 enforce
    assert _pace_mode("nonsense") == "enforce" # 非法值归 enforce
    monkeypatch.setenv("ASR_PACE_MODE", "off")
    assert _pace_mode("") == "off"             # env 逃生舱仍有效


def test_pace_mode_plumbed_from_yaml(monkeypatch, tmp_path):
    """voice_sense.yaml perception.stream_asr.pace_mode → 配置 → 流构造。"""
    monkeypatch.setattr(
        "infrastructure.config.get_project_root", lambda: tmp_path, raising=False
    )
    from infrastructure.perception import config as pc

    cfg = pc.load_config()   # 空 root：yaml 缺键 → 空串（落缺省 enforce）
    assert cfg.stream_asr_pace_mode == ""
    stream = VolcSaucStream(
        api_key="k", pace_mode=cfg.stream_asr_pace_mode
    )
    assert stream._pace_mode == "enforce"
    stream2 = VolcSaucStream(api_key="k", pace_mode="off")
    assert stream2._pace_mode == "off"


def test_perception_stream_asr_deep_merge_not_swallowed():
    """实例 app.yaml 只声明 stream_asr.provider 不得吞掉系统级字段
    （12-05 实锤：浅合并令 local.yaml perception.stream_asr.pace_mode
    空转——实例段整体替换吃掉系统 pace_mode/hotword_id）。深合并后
    两键共存；实例显式改键仍单键优先（off 可下达到实例）。"""
    from infrastructure.perception.config import _merge_deep

    sys_perc = {
        "stream_asr": {
            "provider": "volc_sauc",
            "pace_mode": "enforce",
            "hotword_id": "hw1",
        }
    }
    merged = _merge_deep(sys_perc, {"stream_asr": {"provider": "volc_sauc"}})
    assert merged["stream_asr"]["pace_mode"] == "enforce"
    assert merged["stream_asr"]["hotword_id"] == "hw1"
    assert merged["stream_asr"]["provider"] == "volc_sauc"
    merged2 = _merge_deep(sys_perc, {"stream_asr": {"pace_mode": "off"}})
    assert merged2["stream_asr"]["pace_mode"] == "off"


# ──────────── 补送口：引擎自己补送的音频不过节拍闸（2026-12-12）────────────
# 实锤：值守唤醒的回看（2s 回看+1.2s 余量+开流延迟=3.4~3.6s）一次性灌进闸，
# 闸只放 3.1s，最新的 0.3~0.5s（检测器响之前 0.1s 到响之后 0.2~0.4s）被真丢
# ——名字后面紧跟着说的字没了（「小满在么」→「小满在」）。


class _RecordingWS:
    """发送侧替身：记下每一帧真正发上去的音频。"""

    def __init__(self) -> None:
        self.frames: list[bytes] = []

    def ping(self) -> None:
        pass

    def send_binary(self, data: bytes) -> None:
        self.frames.append(gzip.decompress(data[8:]))


def _drain(s: VolcSaucStream) -> list[bytes]:
    """离线跑完发送环（收尾哨兵入队）：返回真正发上去的音频（尾包的空壳滤掉）。"""
    s._started.set()
    s._ws = _RecordingWS()
    s._finished = True
    s._send_queue.put(None)
    s._send_loop()
    return [f for f in s._ws.frames if f]


def _feed_as_replay(s: VolcSaucStream, pcm: bytes) -> None:
    try:
        s.feed(pcm, replay=True)
    except TypeError:       # 改前模块没有补送口：只能当活帧喂（=旧行为）
        s.feed(pcm)


def test_replay_burst_is_never_cut_by_pace_guard():
    """补送口：引擎自己补送的回看一次性灌入，多长都一帧不丢。"""
    import infrastructure.perception.volc_sauc as vs

    for seconds in (3.4, 3.6, 5.0):
        s, _ = _stream_with_hooks()
        s._pace_mode = "enforce"
        pcm = b"\x01" * int(32000 * seconds)
        _feed_as_replay(s, pcm)
        got = sum(len(f) for f in _drain(s))
        assert got == len(pcm), f"回看 {seconds}s 只发出 {got / 32000:.1f}s"
        assert s._pace_dropped_total == 0


def test_live_frames_still_paced_after_a_replay():
    """节拍闸照旧只管活帧：补送不清空也不扩大突发额度——之后一口气灌进来的
    活帧突发（壳侧泵异常的形状）仍只放首帧+3s 额度。"""
    import infrastructure.perception.volc_sauc as vs

    s, _ = _stream_with_hooks()
    s._pace_mode = "enforce"
    _feed_as_replay(s, b"\x01" * 32000 * 5)
    s.feed(b"\x02" * 32000 * 5)
    frames = _drain(s)
    assert sum(len(f) for f in frames if f[:1] == b"\x01") == 32000 * 5
    live = sum(len(f) for f in frames if f[:1] == b"\x02")
    # 首帧直通+30 帧突发额度=3.1s；真时钟下发送耗时可能多回补 1 帧
    assert 31 * vs.FRAME_SIZE <= live <= 32 * vs.FRAME_SIZE, live
    assert s._pace_dropped_total >= 18


def test_pace_guard_logs_the_first_dropped_frame(caplog):
    """拦了要告出来：本连接第一次遇到超速帧就留痕。此前要攒满 1000 帧才记
    一行——回看被截了一整天没人看见。"""
    import logging

    s, _ = _stream_with_hooks()
    s._pace_mode = "enforce"
    s.feed(b"\x01" * 32000 * 5)
    with caplog.at_level(logging.INFO, logger="infrastructure.perception.volc_sauc"):
        _drain(s)
    first = [r for r in caplog.records if "本连接首次遇到超速帧" in r.getMessage()]
    assert len(first) == 1
    assert first[0].levelno == logging.WARNING
    assert "enforce" in first[0].getMessage()


def test_replay_without_overspeed_leaves_no_pace_log(caplog):
    """正常路径（补送+实时活帧）不刷节拍闸告警。"""
    import logging

    s, _ = _stream_with_hooks()
    s._pace_mode = "enforce"
    with caplog.at_level(logging.INFO, logger="infrastructure.perception.volc_sauc"):
        _feed_as_replay(s, b"\x01" * 32000 * 4)
        s.feed(b"\x02" * 3200)
        _drain(s)
    assert not [r for r in caplog.records if "超速帧" in r.getMessage()]
