"""豆包（火山）TTS 2.0 引擎（doubao: 前缀路由，2026-11-01 接入）。

覆盖四件事：
1. voice_output._doubao_creds 实例级优先、残缺回退全局 voice_sense.yaml；
2. _doubao_synth 二进制帧协议（sendText 无 event 号 / FinishConnection
   在 152 之后 / 错误帧与 SessionFailed 解析 / WAV 输出）；
3. _synth_one 的 doubao: 路由与本地降级；
4. speak() 对 doubao 音色按句级切块。

协议细节的为什么见 voice_output.py 豆包段头注释（连通性实测踩坑记录）。
全部 mock/tmp_path，绝不触碰真实 apps/ 与网络。
"""

from __future__ import annotations

import json
import sys
import wave

import pytest
import yaml

import application.console.config_center as cc
import infrastructure.config as ic
import infrastructure.perception.voice_output as vo

# 终点兜底配音（/usr/bin/say）只有 macOS 有：Windows/Linux 上 kokoro 未起时
# _terminal_fallback 直接抛错（设计如此——宁可该段可观测失败，不静默无声）。
say_fallback_only = pytest.mark.skipif(
    sys.platform != "darwin", reason="本机兜底配音=say 仅 macOS（Windows 无等价物，见 docs/porting）")


def _write_yaml(path, cfg: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")


# ────────────────────────── 帧构造工具（镜像服务端协议） ──────────────────────────

_SID = b"dlsess123456"


def _audio_frame(pcm: bytes) -> bytes:
    """音频帧：byte1=0xB4（AudioOnly+flags0100），event=352。"""
    return (
        bytes([0x11, 0xB4, 0x00, 0x00])
        + (352).to_bytes(4, "big")
        + len(_SID).to_bytes(4, "big") + _SID
        + len(pcm).to_bytes(4, "big") + pcm
    )


def _json_frame(event: int, text: str = "{}") -> bytes:
    """FullServerResponse 帧：byte1=0x94，JSON 无压缩。"""
    payload = text.encode("utf-8")
    return (
        bytes([0x11, 0x94, 0x10, 0x00])
        + event.to_bytes(4, "big")
        + len(_SID).to_bytes(4, "big") + _SID
        + len(payload).to_bytes(4, "big") + payload
    )


def _error_frame(code: int, message: str) -> bytes:
    """错误帧：byte1=0xF0，4-7 位错误码 + payload。"""
    return bytes([0x11, 0xF0, 0x10, 0x00]) + code.to_bytes(4, "big") + message.encode("utf-8")


class _FakeWS:
    def __init__(self, responses: list[bytes]):
        self._responses = list(responses)
        self.sent: list[bytes] = []

    def send_binary(self, data) -> None:
        self.sent.append(bytes(data))

    def recv(self) -> bytes:
        if not self._responses:
            raise RuntimeError("no more scripted responses")
        return self._responses.pop(0)

    def close(self) -> None:
        pass


def _fake_pcm(samples: int = 2400, amp: int = 3000) -> bytes:
    return (amp.to_bytes(2, "little", signed=True)
            + (-amp).to_bytes(2, "little", signed=True)) * (samples // 2)


# ────────────────────────── _doubao_creds 解析链 ──────────────────────────
# 2026-11-11 zhp 定案：ASR/TTS 凭据=系统级唯一归属，实例层退役（LLM 脑子
# 可以按 agent 分配，语音凭据不需要；实例只保音色等行为项）。解析链只剩
# 系统 local.yaml → voice_sense.yaml，实例 app.yaml 不再被读取。

def test_doubao_creds_instance_layer_retired(tmp_path, monkeypatch):
    """实例层退役锁：实例 app.yaml 凭据齐套也不再被读取。

    2026-11-11 实锤：实例残留欠费旧账号遮蔽系统层新凭据，sauc 403 循环
    ——先例证明这条路径只会藏旧账，根修=整层退役而非降优先级。"""
    monkeypatch.setattr(ic, "get_project_root", lambda: tmp_path)
    _write_yaml(
        tmp_path / "apps" / "iid" / "config" / "app.yaml",
        {"perception": {"doubao": {"app_id": "a1", "access_token": "t1"}}},
    )
    assert vo._doubao_creds("iid") == ("", "")


def test_doubao_creds_legacy_section_name_still_works(tmp_path, monkeypatch):
    """旧段名 doubao_tts（2026-11-01 上午的短暂历史）在系统层兼容读取。"""
    monkeypatch.setattr(ic, "get_project_root", lambda: tmp_path)
    _write_yaml(
        tmp_path / "config" / "local.yaml",
        {"perception": {"doubao_tts": {"app_id": "a1", "access_token": "t1"}}},
    )
    assert vo._doubao_creds("iid") == ("a1", "t1")


def test_doubao_creds_instance_ignored_falls_to_global(tmp_path, monkeypatch):
    """实例段（哪怕齐套）不挡路：解析直接落 voice_sense 全局兜底。"""
    monkeypatch.setattr(ic, "get_project_root", lambda: tmp_path)
    _write_yaml(
        tmp_path / "apps" / "iid" / "config" / "app.yaml",
        {"perception": {"doubao": {"app_id": "a1", "access_token": "t1"}}},
    )
    _write_yaml(
        tmp_path / "config" / "voice_sense.yaml",
        {"web_voice": {"doubao": {"app_id": "g1", "access_token": "gt"}}},
    )
    assert vo._doubao_creds("iid") == ("g1", "gt")


def test_doubao_creds_nothing_configured(tmp_path, monkeypatch):
    monkeypatch.setattr(ic, "get_project_root", lambda: tmp_path)
    assert vo._doubao_creds("ghost") == ("", "")


def test_doubao_creds_none_resolves_global(tmp_path, monkeypatch):
    monkeypatch.setattr(ic, "get_project_root", lambda: tmp_path)
    _write_yaml(
        tmp_path / "config" / "voice_sense.yaml",
        {"web_voice": {"doubao": {"app_id": "g1", "access_token": "gt"}}},
    )
    assert vo._doubao_creds(None) == ("g1", "gt")


def test_written_creds_beat_stale_instance_section(tmp_path, monkeypatch):
    """契约：设置页写入的系统凭据生效，实例残留旧账号零效果。

    2026-11-11 实锤：zhp 在系统设置换豆包 key/appid（写入 config/local.yaml
    perception.doubao），实例 app.yaml 残留欠费旧账号——曾因旧读取序（实例
    优先）遮蔽新凭据，ASR sauc 握手 403 循环。根修=实例层退役（zhp：ASR/
    TTS 凭据不按 agent 配），系统层唯一归属，写入入口=读取源。"""
    monkeypatch.setattr(ic, "get_project_root", lambda: tmp_path)
    _write_yaml(
        tmp_path / "apps" / "iid" / "config" / "app.yaml",
        {"perception": {"doubao": {"app_id": "old", "access_token": "old-tok"}}},
    )
    _write_yaml(
        tmp_path / "config" / "local.yaml",
        {"perception": {"doubao": {"app_id": "new", "access_token": "new-tok"}}},
    )
    assert vo._doubao_creds("iid") == ("new", "new-tok")


def test_system_layer_absent_no_instance_fallback(tmp_path, monkeypatch):
    """系统层未配置 → 空（实例层不再是回退路径，迁移兼容只有 voice_sense）。"""
    monkeypatch.setattr(ic, "get_project_root", lambda: tmp_path)
    _write_yaml(
        tmp_path / "apps" / "iid" / "config" / "app.yaml",
        {"perception": {"doubao": {"app_id": "a1", "access_token": "t1"}}},
    )
    assert vo._doubao_creds("iid") == ("", "")


def test_system_layer_partial_falls_to_voice_sense(tmp_path, monkeypatch):
    """系统层残缺（缺 token）不生效——实例层不接盘，落 voice_sense 全局。"""
    monkeypatch.setattr(ic, "get_project_root", lambda: tmp_path)
    _write_yaml(
        tmp_path / "config" / "local.yaml",
        {"perception": {"doubao": {"app_id": "sys-only"}}},
    )
    _write_yaml(
        tmp_path / "apps" / "iid" / "config" / "app.yaml",
        {"perception": {"doubao": {"app_id": "a1", "access_token": "t1"}}},
    )
    _write_yaml(
        tmp_path / "config" / "voice_sense.yaml",
        {"web_voice": {"doubao": {"app_id": "g1", "access_token": "gt"}}},
    )
    assert vo._doubao_creds("iid") == ("g1", "gt")


def test_voice_system_field_registered():
    """voice.tts_voice 系统级字段已注册（2026-11-11 音色系统层化）。"""
    fields = {f.key: f for f in cc.FIELDS if f.section == "voice"}
    assert "voice.tts_voice" in fields
    assert fields["voice.tts_voice"].source == "sysyaml"
    assert fields["voice.tts_voice"].path == "perception.tts_voice"


def test_tts_voice_system_layer_used_when_instance_unset(tmp_path, monkeypatch):
    """实例没配音色 → 用系统的（2026-11-11 zhp：实例前端无音色配置面）。"""
    monkeypatch.setattr(ic, "get_project_root", lambda: tmp_path)
    _write_yaml(
        tmp_path / "config" / "local.yaml",
        {"perception": {"tts_voice": "doubao:zh_female_sys"}},
    )
    assert vo.get_tts_voice("iid") == "doubao:zh_female_sys"


def test_tts_voice_instance_override_wins(tmp_path, monkeypatch):
    """音色=唯一保留实例覆盖位的语音项：实例配了就实例说了算。"""
    monkeypatch.setattr(ic, "get_project_root", lambda: tmp_path)
    _write_yaml(
        tmp_path / "apps" / "iid" / "config" / "app.yaml",
        {"perception": {"tts_voice": "doubao:zh_female_agent"}},
    )
    _write_yaml(
        tmp_path / "config" / "local.yaml",
        {"perception": {"tts_voice": "doubao:zh_female_sys"}},
    )
    assert vo.get_tts_voice("iid") == "doubao:zh_female_agent"


def test_tts_voice_roundtrip_via_settings(tmp_path, monkeypatch):
    """设置语音 tab 写入（voice.tts_voice → sysyaml）→ get_tts_voice 读回。"""
    monkeypatch.setattr(ic, "get_project_root", lambda: tmp_path)
    wf = cc.ConfigCenterWorkflow()
    result = wf.update_config({"voice.tts_voice": "doubao:zh_female_rt"}, employee_id=None)
    assert result.status_code == 200, result.payload
    assert not result.payload.get("error"), result.payload
    assert vo.get_tts_voice("iid") == "doubao:zh_female_rt"


def test_written_creds_flow_roundtrip(tmp_path, monkeypatch):
    """写→读 roundtrip：update_config 落盘的凭据 _doubao_creds 必须原样读回。

    同族回归（11-11 上午「供应商装脑两连败」）：写入入口≠读取源。"""
    monkeypatch.setattr(ic, "get_project_root", lambda: tmp_path)
    wf = cc.ConfigCenterWorkflow()
    result = wf.update_config(
        {"voice.doubao_app_id": "rt-app", "voice.doubao_access_token": "rt-tok"},
        employee_id=None,
    )
    assert result.status_code == 200, result.payload
    assert not result.payload.get("error"), result.payload
    assert vo._doubao_creds("iid") == ("rt-app", "rt-tok")
    assert vo._doubao_creds(None) == ("rt-app", "rt-tok")


# ────────────────────────── _doubao_synth 帧协议 ──────────────────────────

def _run_synth(monkeypatch, responses: list[bytes]) -> tuple[_FakeWS, bytes]:
    monkeypatch.setattr(vo, "_doubao_creds", lambda iid=None: ("a1", "t1"))
    fake = _FakeWS(responses)
    monkeypatch.setattr("websocket.create_connection", lambda *a, **k: fake)
    wav_bytes = vo._doubao_synth("你好豆包", "zh_female_vv_uranus_bigtts", "+0%", instance_id="iid")
    return fake, wav_bytes


def test_doubao_synth_frame_layout_and_wav(monkeypatch):
    fake, wav_bytes = _run_synth(monkeypatch, [
        _json_frame(350),
        _audio_frame(_fake_pcm()),
        _json_frame(351),
        _json_frame(152),
    ])
    # 第一帧：sendText（无 event 号——段头注释踩坑 1）
    first = fake.sent[0]
    assert first[:4] == b"\x11\x10\x10\x00"
    payload_len = int.from_bytes(first[4:8], "big")
    body = json.loads(first[8:8 + payload_len])
    assert first[8 + payload_len:] == b""
    req = body["req_params"]
    assert req["text"] == "你好豆包"
    assert req["speaker"] == "zh_female_vv_uranus_bigtts"
    assert req["audio_params"]["format"] == "pcm"
    assert req["audio_params"]["sample_rate"] == 24000
    # 第二帧：FinishConnection 在 152 之后才发（踩坑 2），event=2 + "{}"
    assert fake.sent[1] == (b"\x11\x14\x10\x00" + (2).to_bytes(4, "big")
                            + (2).to_bytes(4, "big") + b"{}")
    # 输出：可解析 WAV，24k/16bit/mono，含 PCM 帧
    assert wav_bytes[:4] == b"RIFF"
    with wave.open(__import__("io").BytesIO(wav_bytes)) as w:
        assert w.getframerate() == 24000
        assert w.getsampwidth() == 2
        assert w.getnchannels() == 1
        assert w.getnframes() > 0


def test_doubao_synth_error_frame_raises(monkeypatch):
    import pytest

    with pytest.raises(RuntimeError, match="45000000"):
        _run_synth(monkeypatch, [_error_frame(45000000, '{"error":"decode failed"}')])


def test_doubao_synth_session_failed_raises(monkeypatch):
    import pytest

    with pytest.raises(RuntimeError, match="session failed"):
        _run_synth(monkeypatch, [_json_frame(153, '{"status_code":45000001}')])


def test_doubao_synth_no_audio_raises(monkeypatch):
    import pytest

    with pytest.raises(RuntimeError, match="no audio"):
        _run_synth(monkeypatch, [_json_frame(350), _json_frame(152)])


def test_doubao_synth_missing_creds_raises(monkeypatch):
    import pytest

    monkeypatch.setattr(vo, "_doubao_creds", lambda iid=None: ("", ""))
    with pytest.raises(RuntimeError, match="credentials missing"):
        vo._doubao_synth("hi", "sp", "+0%", instance_id="iid")


def test_rate_to_doubao_speech_rate():
    assert vo._rate_to_doubao_speech_rate("+30%") == 30
    assert vo._rate_to_doubao_speech_rate("-15%") == -15
    assert vo._rate_to_doubao_speech_rate("+0%") == 0
    assert vo._rate_to_doubao_speech_rate("+500%") == 100   # 钳到上限
    assert vo._rate_to_doubao_speech_rate("-99%") == -50    # 钳到下限
    assert vo._rate_to_doubao_speech_rate("junk") == 0


# ────────────────────────── _synth_one 路由与降级 ──────────────────────────

def test_synth_one_doubao_routes(monkeypatch):
    captured: dict = {}

    def fake_synth(text, speaker, rate, instance_id="", section_id="", on_chunk=None):
        captured.update(text=text, speaker=speaker, instance_id=instance_id,
                        section_id=section_id)
        return b"DOUBAOWAV"

    monkeypatch.setattr(vo, "_doubao_synth", fake_synth)
    data, ext = vo._synth_one("你好", "doubao:zh_female_vv_uranus_bigtts", "+0%", "iid")
    assert (data, ext) == (b"DOUBAOWAV", "wav")
    assert captured == {"text": "你好", "speaker": "zh_female_vv_uranus_bigtts",
                        "instance_id": "iid", "section_id": ""}   # 无段会话=缺省空

    captured.clear()
    vo._synth_one("你好", "doubao:x", "+0%", "iid", section_id="sec-9")
    assert captured["section_id"] == "sec-9"   # 同轮全段共用的会话 ID 透传（2026-11-11 音色一致性）


@say_fallback_only
def test_synth_one_doubao_falls_back_local(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("doubao down")

    monkeypatch.setattr(vo, "_doubao_synth", boom)
    monkeypatch.setattr(vo, "_ensure_kokoro_server", lambda: False)
    monkeypatch.setattr(vo, "_say_synth", lambda text, v: b"SAYWAV")
    data, ext = vo._synth_one("你好", "doubao:x", "+0%", "iid")
    assert (data, ext) == (b"SAYWAV", "wav")


# ────────────────────────── speak() 句级切块 ──────────────────────────

def test_doubao_voice_speak_chunks_long_sentence(tmp_path, monkeypatch):
    monkeypatch.setattr(ic, "get_project_root", lambda: tmp_path)
    monkeypatch.setattr(vo, "_ensure_player", lambda: None)
    monkeypatch.setattr(vo, "is_tts_enabled", lambda iid=None: True)
    while not vo._tts_queue.empty():
        vo._tts_queue.get_nowait()
    # 切窗 100 字（2026-11-01 zhp"大段 TTS 语气连贯"）：窗内短句整块送，
    # 超窗长文按句级切块
    short_text = "李明，北京今天晴，最高二十度、夜里最低四度，早晨挺冷的。"
    assert vo.speak(short_text, voice="doubao:zh_female_vv_uranus_bigtts", instance_id="iid") is True
    items = []
    while not vo._tts_queue.empty():
        items.append(vo._tts_queue.get_nowait())
    assert len(items) == 1, "窗内短句应整块送（韵律连贯）"

    long_text = ("李明，北京今天晴，最高二十度、夜里最低四度，早晨挺冷的，另外明天"
                 "气温明显往下掉，提醒他出门加件外套；后天风力加大到五六级，早晚"
                 "温差进一步拉大，周末两天都是晴到多云的好天气，适合把被子拿出来晒一晒。")
    assert vo.speak(long_text, voice="doubao:zh_female_vv_uranus_bigtts", instance_id="iid") is True
    items = []
    while not vo._tts_queue.empty():
        items.append(vo._tts_queue.get_nowait())
    assert len(items) > 1, "超窗长文应拆多块（与 xf 同享句级切块）"
    assert all(len(it[1]) <= vo._CLOUD_CHUNK_MAX for it in items)
    assert "".join(it[1] for it in items) == vo._clean_text_for_tts(long_text)
    assert all(it[2] == "doubao:zh_female_vv_uranus_bigtts" for it in items)
    assert all(it[4] == "iid" for it in items)


# ────────────────────────── 管理台字段与端到端 ──────────────────────────

def test_doubao_section_session_scoped():
    """section 会话级（2026-11-14 声音一致性改制）：同一实例+音色反复取同
    一个 UUID；久静（>IDLE）换新；reset 清账本。11-11 版按 speak() 调用
    生成——流式回复一轮多次 speak，段间照样重新抽卡（15:24 实况）。"""
    vo._doubao_sections.clear()
    vo._doubao_section_used_at.clear()
    key = "iid:doubao:zh_female_vv_uranus_bigtts"
    a = vo._doubao_section("iid", "doubao:zh_female_vv_uranus_bigtts")
    b = vo._doubao_section("iid", "doubao:zh_female_vv_uranus_bigtts")
    assert a and a == b                      # 同会话同 ID
    vo._doubao_section_used_at[key] -= vo._DOUBAO_SECTION_IDLE_S + 1.0
    c = vo._doubao_section("iid", "doubao:zh_female_vv_uranus_bigtts")
    assert c and c != a                      # 久静换新
    vo.reset_doubao_section("iid")
    assert key not in vo._doubao_sections    # reset 清账本
    d = vo._doubao_section("iid", "doubao:zh_female_vv_uranus_bigtts")
    assert d and d != c                      # 清后重新生成


def test_doubao_section_reset_scoped_to_instance():
    """reset 只清本实例：别的实例 section 不受影响。"""
    vo._doubao_sections.clear()
    vo._doubao_section_used_at.clear()
    x = vo._doubao_section("iid-a", "doubao:v")
    y = vo._doubao_section("iid-b", "doubao:v")
    vo.reset_doubao_section("iid-a")
    assert "iid-a:doubao:v" not in vo._doubao_sections
    assert vo._doubao_sections.get("iid-b:doubao:v") == y


def test_voice_section_has_doubao_fields():
    fields = {f.key: f for f in cc.FIELDS if f.section == "voice"}
    assert "voice.doubao_app_id" in fields
    assert fields["voice.doubao_access_token"].secret is True
    assert fields["voice.doubao_app_id"].path == "perception.doubao.app_id"
    assert fields["voice.doubao_access_token"].path == "perception.doubao.access_token"


def test_written_creds_flow_into_doubao_creds(tmp_path, monkeypatch):
    """端到端：管理台写入 → _doubao_creds 同一实例读到（TTS 专用凭据链）。"""
    monkeypatch.setattr(ic, "get_project_root", lambda: tmp_path)
    app_yaml = tmp_path / "apps" / "iid" / "config" / "app.yaml"
    monkeypatch.setattr(cc, "get_instance_config_path", lambda eid=None: app_yaml)
    monkeypatch.setattr(cc, "get_instance_env_path", lambda eid=None: tmp_path / "secrets.env")

    cc.ConfigCenterWorkflow().update_config({"values": {
        "voice.doubao_app_id": "a9",
        "voice.doubao_access_token": "t9",
    }}, "iid")
    assert vo._doubao_creds("iid") == ("a9", "t9")


def test_doubao_synth_section_id_in_payload(monkeypatch):
    """TTS2.0 section_id（2026-11-11 音色一致性）：req_params 携带会话 ID，
    服务端跨请求带对话历史续合成。"""
    monkeypatch.setattr(vo, "_doubao_creds", lambda instance_id="": ("a1", "t1"))
    fake = _FakeWS([_json_frame(350), _audio_frame(_fake_pcm()), _json_frame(152)])
    monkeypatch.setattr("websocket.create_connection", lambda *a, **k: fake)
    vo._doubao_synth("你好", "zh_female_vv_uranus_bigtts", "+0%", section_id="sec-abc")
    first = fake.sent[0]
    body = json.loads(first[8:8 + int.from_bytes(first[4:8], "big")])
    assert body["req_params"]["section_id"] == "sec-abc"


def test_doubao_synth_no_section_id_omits_field(monkeypatch):
    monkeypatch.setattr(vo, "_doubao_creds", lambda instance_id="": ("a1", "t1"))
    fake = _FakeWS([_json_frame(350), _audio_frame(_fake_pcm()), _json_frame(152)])
    monkeypatch.setattr("websocket.create_connection", lambda *a, **k: fake)
    vo._doubao_synth("你好", "zh_female_vv_uranus_bigtts", "+0%")
    first = fake.sent[0]
    body = json.loads(first[8:8 + int.from_bytes(first[4:8], "big")])
    assert "section_id" not in body["req_params"]


def test_stop_playback_drains_stale_queued_chunks(monkeypatch):
    """打断即撤队（2026-12-05 zhp 模型实锤）：stop_playback 当下清空
    _tts_queue 里 reply_ts<水位的本实例 stale 段——同 section 合成串行锁
    下，7 块旧回复串行白烧 ≈8s、下一短句排链尾（「文字早出声迟到 8s」
    主诉）。水位后的新回应段与别实例段保序放行；在飞段不可撤由收货点
    兜底。"""
    import queue
    import threading
    from types import SimpleNamespace

    import infrastructure.perception.web_voice as wv

    class _OwnQueue(queue.Queue):
        """只给本测试线程取段。更早的测试留下的真合成线程（tts-synth-*）每 0.3s 来看
        一眼模块全局队列——它们来取一律当空，否则测试自己的段被抢走去做真合成
        （组合跑 test_tts_barge_in.py 在前时实锤：队列剩 0 段，真线程卡在回落链里
        占着分段锁，后面用例跟着超时）。"""

        def get_nowait(self):
            if threading.current_thread().name.startswith("tts-synth"):
                raise queue.Empty
            return super().get_nowait()

    stale = (1, "旧段一", "doubao:x", "+0%", "iid-q", 100.0, "sec")
    stale2 = (2, "旧段二", "doubao:x", "+0%", "iid-q", 100.5, "sec")
    fresh = (3, "新回应段", "doubao:x", "+0%", "iid-q", 200.0, "sec")
    other = (4, "别实例段", "doubao:x", "+0%", "iid-r", 100.0, "sec")
    own_q = _OwnQueue()
    monkeypatch.setattr(vo, "_tts_queue", own_q)   # 私有队列：真合成线程别来消费
    # speak 分配序号时同步登记在飞（2026-12-12：此前这条测试只往队列里塞段、
    # 不登记，所以「丢弃不摘在飞→发送线程死等→一次打断后永久哑」在测试里看不见）
    with vo._send_outbox_lock:   # 更早的用例桩了合成不收尾，会在飞里留下序号：先清场
        vo._send_inflight.clear()
    vo._outbox_assign([1, 2, 3, 4])
    for it in (stale, stale2, fresh, other):
        own_q.put(it)
    hub = SimpleNamespace(
        drop_tts_from=lambda iid, ts: 150.0,
        stop_web_tts=lambda iid: False,
    )
    monkeypatch.setattr(wv, "get_web_voice_hub", lambda: hub)
    assert vo.stop_playback(instance_id="iid-q") is False   # 页面无播=无打断可见态
    kept = []
    while True:
        try:
            kept.append(own_q.get_nowait())
        except Exception:
            break
    assert kept == [fresh, other]        # stale 两块当场弃尸；新回应+别实例保序
    assert vo._send_inflight == {3, 4}   # 丢掉的两段摘除在飞；留下的照旧在飞
    with vo._send_outbox_lock:
        vo._send_outbox.clear()
        vo._send_inflight.clear()
