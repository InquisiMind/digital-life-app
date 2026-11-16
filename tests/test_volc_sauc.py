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
from unittest.mock import patch

import application.console.config_center as cc
from infrastructure.perception import web_voice
from infrastructure.perception.config import PerceptionConfig
from infrastructure.perception.volc_sauc import (
    _HDR_AUDIO,
    _HDR_AUDIO_LAST,
    _HDR_FULL_CLIENT,
    KEEPALIVE_INTERVAL,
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
        app_id="a", access_key="t",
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


class _OneShotWS:
    def __init__(self, frames: list[bytes]):
        self._frames = list(frames)

    def recv(self) -> bytes:
        if self._frames:
            return self._frames.pop(0)
        raise ConnectionResetError("closed")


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


# ────────────────────────── web_voice 分发与校验 ──────────────────────────

def _volc_cfg() -> PerceptionConfig:
    return PerceptionConfig(
        enabled=True,
        asr_provider="glm",
        stream_asr_provider="volc_sauc",  
    )


def test_session_builds_volc_stream_from_doubao_creds(tmp_path, monkeypatch):
    """provider=volc_sauc → 凭据=TTS 同源豆包两件套；流按需建（懒开流）。

    2026-11-08 契约变更：构造期不再建流（静音零连接零计费，zhp 拍板），
    首个人声命中才经 _new_cloud_stream 建流——凭证接线断言挪到该构造点。
    """
    monkeypatch.setattr(
        "infrastructure.config.get_project_root", lambda: tmp_path, raising=False
    )
    monkeypatch.setattr(
        "infrastructure.perception.voice_output._doubao_creds",
        lambda iid=None: ("dapp", "dtok"),
    )
    with patch.object(web_voice.WebVoiceSession, "start", return_value=True):
        session = web_voice.WebVoiceSession("iid-x", config=_volc_cfg(), push_client=lambda d: None)
    assert session._cloud_lazy is True
    assert session._stream is None            # 懒开流：构造期零连接
    stream = session._new_cloud_stream()      # 首个人声命中时的建流路径
    assert isinstance(stream, VolcSaucStream)
    assert stream._creds == ("dapp", "dtok")


def test_hub_volc_validation_passes_with_doubao_creds(tmp_path, monkeypatch):
    """volc provider：豆包两件套齐即可建会话（讯飞已下线）。"""
    monkeypatch.setattr(
        "infrastructure.config.get_project_root", lambda: tmp_path, raising=False
    )
    monkeypatch.setattr(
        "infrastructure.perception.voice_output._doubao_creds",
        lambda iid=None: ("dapp", "dtok"),
    )
    hub = web_voice.WebVoiceHub()
    monkeypatch.setattr(hub, "_resolve_asr_config", lambda iid: _volc_cfg())

    class _FakeSession:
        token = 777

        def __init__(self, iid, config, push_client, barge_in_enabled=True, customer="", customer_name=""):
            pass

        def apply_settings(self, s):
            pass

        def start(self, silent_intent=None):
            return True

    with patch.object(web_voice, "WebVoiceSession", _FakeSession):
        ok, msg, token = hub.start_session("iid-x", lambda d: None)
    assert ok and token == 777, msg


def test_hub_volc_validation_fails_without_doubao_creds(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "infrastructure.config.get_project_root", lambda: tmp_path, raising=False
    )
    monkeypatch.setattr(
        "infrastructure.perception.voice_output._doubao_creds",
        lambda iid=None: ("", ""),
    )
    hub = web_voice.WebVoiceHub()
    monkeypatch.setattr(hub, "_resolve_asr_config", lambda iid: _volc_cfg())
    ok, msg, _ = hub.start_session("iid-x", lambda d: None)
    assert ok is False and "doubao" in msg


def test_admin_provider_options_and_doubao_paths():
    fields = {f.key: f for f in cc.FIELDS if f.section == "voice"}
    assert "voice.stream_asr_provider" not in fields   # 讯飞通道下线，字段随删
    assert fields["voice.doubao_app_id"].path == "perception.doubao.app_id"
