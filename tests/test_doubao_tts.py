"""豆包（火山）TTS 3.0 HTTP 通路（doubao: 前缀路由；2026-12-12 单钥匙收口）。

覆盖四件事：
1. voice_output._doubao_tts3_key 单钥匙解析链（系统 local.yaml → 工程
   config/local.yaml → env DL_DOUBAO_API_KEY；实例层退役不参与——两件套
   app_id/access_token 与 voice_sense 兜底随 2.0 WS 通路一起下线）；
2. _doubao_synth_v3 请求形状与 SSE 解析（X-Api-Key 头 / {text, model_id,
   speech_rate} 载荷 / {"audio": b64mp3} 逐行累积 → MP3→PCM → WAV 输出；
   空音频/缺钥匙/HTTP 错误三条失败路径）；
3. _synth_one 的 doubao: 路由与本地降级；
4. speak() 对 doubao 音色按句级切块。

2.0 WS 帧协议（二进制帧/错误码/section_id 载荷）与跨段连接复用随 2.0
退役（协议见 voice_output.py 3.0 段头注释；section 账本自身由文末两条
测试看管）。全部 mock/tmp_path，绝不触碰真实 apps/ 与网络。
"""

from __future__ import annotations

import base64
import json
import sys
import urllib.error
import urllib.request
import wave

import pytest
import yaml

import application.console.config_center as cc
import infrastructure.config as ic
import infrastructure.perception.voice_output as vo


def _write_yaml(path, cfg: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")


# ────────────────────────── _doubao_tts3_key 解析链 ──────────────────────────
# 2026-12-12 zhp 单钥匙收口：两件套（app_id/access_token）退役，X-Api-Key 一把
# 钥匙 TTS3/ASR/热词同源（voice_output.py:1446 docstring）。解析链只剩
# 系统 local.yaml → 工程 local.yaml → env；instance_id 形参保留但不参与。

def test_doubao_key_instance_layer_retired(tmp_path, monkeypatch):
    """实例层退役锁：实例 app.yaml 带豆包段也不再被读取。

    前科（2026-11-11 实锤）：实例残留欠费旧账号遮蔽系统层新凭据，sauc 403
    循环——根修=整层退役。单钥匙时代沿用同一条规矩。"""
    monkeypatch.setattr(ic, "get_project_root", lambda: tmp_path)
    monkeypatch.setattr(ic, "get_system_config_path",
                        lambda: tmp_path / "absent" / "local.yaml")
    monkeypatch.delenv("DL_DOUBAO_API_KEY", raising=False)
    _write_yaml(
        tmp_path / "apps" / "iid" / "config" / "app.yaml",
        {"perception": {"doubao": {"api_key": "stale-key"}}},
    )
    assert vo._doubao_tts3_key("iid") == ""


def test_doubao_key_legacy_section_name_retired(tmp_path, monkeypatch):
    """旧段名 doubao_tts 退役：解析只认 perception.doubao.api_key 一处。"""
    monkeypatch.setattr(ic, "get_project_root", lambda: tmp_path)
    monkeypatch.setattr(ic, "get_system_config_path",
                        lambda: tmp_path / "absent" / "local.yaml")
    monkeypatch.delenv("DL_DOUBAO_API_KEY", raising=False)
    _write_yaml(
        tmp_path / "config" / "local.yaml",
        {"perception": {"doubao_tts": {"api_key": "old-place"}}},
    )
    assert vo._doubao_tts3_key("iid") == ""


def test_doubao_key_system_layer_used(tmp_path, monkeypatch):
    """系统层（config/local.yaml perception.doubao.api_key）是第一读取源；
    instance_id 形参保留但不参与解析（凭据系统级，不按实例配）。"""
    monkeypatch.setattr(ic, "get_project_root", lambda: tmp_path)
    monkeypatch.setattr(ic, "get_system_config_path",
                        lambda: tmp_path / "sys" / "local.yaml")
    monkeypatch.delenv("DL_DOUBAO_API_KEY", raising=False)
    _write_yaml(
        tmp_path / "sys" / "local.yaml",
        {"perception": {"doubao": {"api_key": "sys-key"}}},
    )
    assert vo._doubao_tts3_key("iid") == "sys-key"
    assert vo._doubao_tts3_key(None) == "sys-key"


def test_doubao_key_falls_to_project_root_local(tmp_path, monkeypatch):
    """系统设置文件缺席 → 工程 config/local.yaml 兜底（同一把钥匙的另一处）。"""
    monkeypatch.setattr(ic, "get_project_root", lambda: tmp_path)
    monkeypatch.setattr(ic, "get_system_config_path",
                        lambda: tmp_path / "absent" / "local.yaml")
    monkeypatch.delenv("DL_DOUBAO_API_KEY", raising=False)
    _write_yaml(
        tmp_path / "config" / "local.yaml",
        {"perception": {"doubao": {"api_key": "root-key"}}},
    )
    assert vo._doubao_tts3_key("iid") == "root-key"


def test_doubao_key_nothing_configured(tmp_path, monkeypatch):
    monkeypatch.setattr(ic, "get_project_root", lambda: tmp_path)
    monkeypatch.setattr(ic, "get_system_config_path",
                        lambda: tmp_path / "absent" / "local.yaml")
    monkeypatch.delenv("DL_DOUBAO_API_KEY", raising=False)
    assert vo._doubao_tts3_key("ghost") == ""


def test_doubao_key_env_fallback(tmp_path, monkeypatch):
    """两处 yaml 都没有 → 环境变量 DL_DOUBAO_API_KEY 兜底。"""
    monkeypatch.setattr(ic, "get_project_root", lambda: tmp_path)
    monkeypatch.setattr(ic, "get_system_config_path",
                        lambda: tmp_path / "absent" / "local.yaml")
    monkeypatch.setenv("DL_DOUBAO_API_KEY", "env-key")
    assert vo._doubao_tts3_key(None) == "env-key"


def test_doubao_key_instance_zero_shadowing(tmp_path, monkeypatch):
    """实例残留哪怕带 api_key 也不遮蔽系统层（11-11 欠费遮蔽事故的锁）。"""
    monkeypatch.setattr(ic, "get_project_root", lambda: tmp_path)
    monkeypatch.setattr(ic, "get_system_config_path",
                        lambda: tmp_path / "sys" / "local.yaml")
    monkeypatch.delenv("DL_DOUBAO_API_KEY", raising=False)
    _write_yaml(
        tmp_path / "apps" / "iid" / "config" / "app.yaml",
        {"perception": {"doubao": {"api_key": "old-debt"}}},
    )
    _write_yaml(
        tmp_path / "sys" / "local.yaml",
        {"perception": {"doubao": {"api_key": "new-key"}}},
    )
    assert vo._doubao_tts3_key("iid") == "new-key"


def test_written_key_roundtrip_via_yaml(tmp_path, monkeypatch):
    """写→读 roundtrip：local.yaml 落盘的 perception.doubao.api_key 解析口
    原样读回（写入入口=读取源，11-11「供应商装脑两连败」同族回归）。
    设置页 voice.doubao_api_key 字段落位后，本测试平移到 update_config 面。"""
    monkeypatch.setattr(ic, "get_project_root", lambda: tmp_path)
    monkeypatch.setattr(ic, "get_system_config_path",
                        lambda: tmp_path / "sys" / "local.yaml")
    monkeypatch.delenv("DL_DOUBAO_API_KEY", raising=False)
    _write_yaml(
        tmp_path / "sys" / "local.yaml",
        {"perception": {"doubao": {"api_key": "rt-key"}}},
    )
    assert vo._doubao_tts3_key("iid") == "rt-key"
    assert vo._doubao_tts3_key(None) == "rt-key"


def test_written_key_roundtrip_via_settings(tmp_path, monkeypatch):
    """写→读 roundtrip：设置页（voice.doubao_api_key → sysyaml）落盘的
    perception.doubao.api_key，_doubao_tts3_key 必须原样读回。
    同族回归（11-11 上午「供应商装脑两连败」）：写入入口≠读取源。"""
    monkeypatch.setattr(ic, "get_project_root", lambda: tmp_path)
    monkeypatch.delenv("DL_DOUBAO_API_KEY", raising=False)
    wf = cc.ConfigCenterWorkflow()
    result = wf.update_config({"voice.doubao_api_key": "rt-key"}, employee_id=None)
    assert result.status_code == 200, result.payload
    assert not result.payload.get("error"), result.payload
    assert vo._doubao_tts3_key("iid") == "rt-key"
    assert vo._doubao_tts3_key(None) == "rt-key"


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


def test_voice_section_has_doubao_fields():
    """单钥匙字段就位 + 两件套退役锁（2026-12-12 收口的设置页一半）。"""
    fields = {f.key: f for f in cc.FIELDS if f.section == "voice"}
    assert "voice.doubao_api_key" in fields
    assert fields["voice.doubao_api_key"].secret is True
    assert fields["voice.doubao_api_key"].path == "perception.doubao.api_key"
    assert "voice.doubao_app_id" not in fields
    assert "voice.doubao_access_token" not in fields


# ────────────────────────── _doubao_synth_v3 请求与 SSE ──────────────────────────

def _fake_pcm24(samples: int = 4800, amp: int = 3000) -> bytes:
    """24k/16bit/mono 非静音 PCM（交替正负，剪边不会剪没）。"""
    one = (amp.to_bytes(2, "little", signed=True)
           + (-amp).to_bytes(2, "little", signed=True))
    return one * (samples // 2)


class _Resp:
    """urlopen 替身：按 4096 块回放字节流（SSE 分行解析吃的是流不是整包）。"""

    def __init__(self, data: bytes):
        self._buf = data

    def read(self, n: int = -1):
        if not self._buf:
            return b""
        chunk, self._buf = self._buf[:4096], self._buf[4096:]
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _install_v3(monkeypatch, body: bytes, key: str = "k3y"):
    """桩掉钥匙解析/MP3 转码/网络；返回 (captured, mp3_seen)。"""
    captured: dict = {}

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["headers"] = {k.lower(): v for k, v in req.header_items()}
        captured["payload"] = json.loads(req.data.decode("utf-8"))
        return _Resp(body)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(vo, "_doubao_tts3_key", lambda iid=None: key)
    mp3_seen: list = []

    def fake_mp3_to_pcm24(data: bytes) -> bytes:
        mp3_seen.append(bytes(data))
        return _fake_pcm24()

    monkeypatch.setattr(vo, "_mp3_to_pcm24", fake_mp3_to_pcm24)
    return captured, mp3_seen


def _sse(audio_chunks: list[bytes], extra_lines: list[str] | None = None) -> bytes:
    """SSE 响应体：杂音行 + {"audio": b64} 行混排（解析只认 audio 字段）。"""
    lines = list(extra_lines or [])
    for chunk in audio_chunks:
        lines.append(json.dumps({"audio": base64.b64encode(chunk).decode("ascii")}))
    return ("\n".join(lines) + "\n").encode("utf-8")


def test_doubao_synth_v3_request_shape_and_wav(monkeypatch):
    """单钥匙 + v3 载荷：X-Api-Key 头、URL 带 speaker、{text, model_id,
    speech_rate}；输出可解析 WAV（24k/16bit/mono）。"""
    captured, mp3_seen = _install_v3(
        monkeypatch, _sse([b"mp3-part"], ["", "not-json", '{"event":"tts_finish"}']))
    wav_bytes = vo._doubao_synth_v3("你好豆包", "zh_female_vv_uranus_bigtts", "+0%",
                                    instance_id="iid")
    assert captured["url"].endswith(
        "https://voice.cn-beijing.volces.com/api/v3/text-to-speech/zh_female_vv_uranus_bigtts/streaming")
    assert captured["headers"].get("x-api-key") == "k3y"
    assert captured["payload"]["text"] == "你好豆包"
    assert captured["payload"]["model_id"] == vo._DOUBAO_TTS3_MODEL
    assert captured["payload"]["speech_rate"] == 1.0
    assert mp3_seen == [b"mp3-part"]
    assert wav_bytes[:4] == b"RIFF"

    import io

    with wave.open(io.BytesIO(wav_bytes)) as w:
        assert w.getframerate() == 24000
        assert w.getsampwidth() == 2
        assert w.getnchannels() == 1
        assert w.getnframes() > 0


def test_doubao_synth_v3_accumulates_audio_lines(monkeypatch):
    """多段 audio 行累积成完整 MP3 才交转码（流式回包天然分片）。"""
    captured, mp3_seen = _install_v3(monkeypatch, _sse([b"part-1-", b"part-2-"]))
    vo._doubao_synth_v3("你好", "zh_female_vv_uranus_bigtts", "+0%")
    assert mp3_seen == [b"part-1-part-2-"]


def test_doubao_synth_v3_no_audio_raises(monkeypatch):
    _install_v3(monkeypatch, _sse([], ['{"event":"tts_finish"}']))
    with pytest.raises(RuntimeError, match="no audio"):
        vo._doubao_synth_v3("你好", "zh_female_vv_uranus_bigtts", "+0%")


def test_doubao_synth_v3_missing_key_raises(monkeypatch):
    monkeypatch.setattr(vo, "_doubao_tts3_key", lambda iid=None: "")
    with pytest.raises(RuntimeError, match="api_key missing"):
        vo._doubao_synth_v3("hi", "sp", "+0%", instance_id="iid")


def test_doubao_synth_v3_http_error_propagates(monkeypatch):
    """HTTP 非 2xx 原样上抛——_synth_one 的降级链（kokoro→say）在上一层接。"""

    def boom(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 500, "boom", None, None)

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    monkeypatch.setattr(vo, "_doubao_tts3_key", lambda iid=None: "k3y")
    with pytest.raises(urllib.error.HTTPError):
        vo._doubao_synth_v3("hi", "sp", "+0%")


def test_rate_to_tts3_speech_rate():
    """edge 风格 rate → 3.0 倍率（1.0=原速；钳 [0.25, 3.0]；垃圾回原速）。"""
    assert vo._rate_to_tts3_speech_rate("+30%") == 1.3
    assert vo._rate_to_tts3_speech_rate("-15%") == 0.85
    assert vo._rate_to_tts3_speech_rate("+0%") == 1.0
    assert vo._rate_to_tts3_speech_rate("+500%") == 3.0    # 钳到上限
    assert vo._rate_to_tts3_speech_rate("-99%") == 0.25    # 钳到下限
    assert vo._rate_to_tts3_speech_rate("junk") == 1.0


# ────────────────────────── _synth_one 路由与降级 ──────────────────────────

def test_synth_one_doubao_routes(monkeypatch):
    captured: dict = {}

    def fake_synth(text, speaker, rate, instance_id="", on_chunk=None, timing_seq=-1):
        captured.update(text=text, speaker=speaker, instance_id=instance_id)
        return b"DOUBAOWAV"

    monkeypatch.setattr(vo, "_doubao_synth_v3", fake_synth)
    data, ext = vo._synth_one("你好", "doubao:zh_female_vv_uranus_bigtts", "+0%", "iid")
    assert (data, ext) == (b"DOUBAOWAV", "wav")
    assert captured == {"text": "你好", "speaker": "zh_female_vv_uranus_bigtts",
                        "instance_id": "iid"}

    # section_id 形参保留占位（2.0 WS 跨段会话随 2.0 退役；调用链未动）——
    # 传了不炸、不下发（v3 载荷无 section 概念）
    vo._synth_one("你好", "doubao:x", "+0%", "iid", section_id="sec-9")
    assert captured["instance_id"] == "iid"


def test_synth_one_doubao_falls_back_local(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("doubao down")

    monkeypatch.setattr(vo, "_doubao_synth_v3", boom)
    monkeypatch.setattr(vo, "_ensure_kokoro_server", lambda: False)
    monkeypatch.setattr(vo, "_terminal_fallback",
                        lambda text, say_voice=None: (b"SAYWAV", "wav"))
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


# ────────────────────────── section 账本 ──────────────────────────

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


# ────────────────────────── 打断撤队 ──────────────────────────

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
