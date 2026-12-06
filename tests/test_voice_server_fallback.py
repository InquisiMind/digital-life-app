"""语音服务端化基座修复测试（2026-11-16 外部业务语音迁移·阶段 1）。

锁定语义：
  · 服务实例配置二跳读取——is_tts_enabled/get_tts_voice/_get_perc_field 走
    get_instance_config_path（service_id 二跳 def 层），不再硬拼 apps/{sid}
  · Linux 缺省 TTS 引擎=doubao（edge 已 403），缺省音色带 doubao: 前缀
  · 降级链统一终点 _terminal_fallback：darwin=say（保留指定声名）、
    Linux=kokoro、都不可用=抛错可观测（宁失败不静默无声）
  · 音色候选表 say 系声名仅 darwin 露出
"""

from __future__ import annotations

from pathlib import Path

import pytest


# ── 配置二跳读取 ─────────────────────────────────────────────────────

@pytest.fixture()
def two_hop_cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """get_instance_config_path 指向 tmp yaml——模拟服务实例二跳到 def 层。"""
    cfg_file = tmp_path / "def-app.yaml"

    import infrastructure.config as cfg

    monkeypatch.setattr(cfg, "get_instance_config_path", lambda iid=None: cfg_file)
    return cfg_file


def _write_cfg(path: Path, perc: dict) -> None:
    import yaml

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"perception": perc}), encoding="utf-8")


def test_is_tts_enabled_reads_two_hop(two_hop_cfg):
    from infrastructure.perception import voice_output as vo

    # 服务配置不存在 → 缺省（不抛错，不硬拼旧路径）
    assert vo.is_tts_enabled("svc-demo") is False

    _write_cfg(two_hop_cfg, {"tts_enabled": True})
    assert vo.is_tts_enabled("svc-demo") is True, "def 层 app.yaml 的开关服务要读得到"


def test_is_tts_enabled_missing_key_defaults_on(two_hop_cfg):
    """键缺失=开（2026-12-01 zhp 拍板）：与右上角开关 GET/配置中心缺省同口径。

    此前运行时缺省=关、UI 缺省=开两口径打架——小力 yaml 没这键，界面显示
    「语音回复开启中」实际是哑巴，开关一按才活（不稳定 TTS 体感成分之一）。
    """
    from infrastructure.perception import voice_output as vo

    _write_cfg(two_hop_cfg, {})   # 文件存在但没写 tts_enabled 键
    assert vo.is_tts_enabled("svc-demo") is True, "键缺失应缺省为开（与 UI 同口径）"

    _write_cfg(two_hop_cfg, {"tts_enabled": False})
    assert vo.is_tts_enabled("svc-demo") is False, "显式 false 仍要能关掉"


def test_get_tts_voice_two_hop(two_hop_cfg):
    from infrastructure.perception import voice_output as vo

    _write_cfg(two_hop_cfg, {"tts_voice": "doubao:zh_male_taocheng_uranus_bigtts"})
    assert vo.get_tts_voice("svc-demo") == "doubao:zh_male_taocheng_uranus_bigtts"

    # 实例位空+系统层空 → 空串（2026-12-01 zhp「音色为空不能发」：不再引擎兜底）
    _write_cfg(two_hop_cfg, {})
    assert vo.get_tts_voice("svc-demo") == ""


def test_get_tts_rate_two_hop(two_hop_cfg):
    from infrastructure.perception import voice_output as vo

    _write_cfg(two_hop_cfg, {"tts_rate": "+15%"})
    assert vo.get_tts_rate("svc-demo") == "+15%"
    assert vo.get_tts_rate(None) == "+0%", "无实例=缺省语速"


# ── Linux 缺省引擎与音色 ─────────────────────────────────────────────

def test_no_voice_configured_is_silent(two_hop_cfg, monkeypatch: pytest.MonkeyPatch):
    """音色全链空=不发声（2026-12-01 zhp 拍板「音色配置为空不能发」）。

    没选过音色的实例保持无声（按只发文字处理），引擎不再兜底默认声——
    此前空配置会莫名用 say Reed/豆包默认音色开口。
    """
    from infrastructure.perception import voice_output as vo

    _write_cfg(two_hop_cfg, {})
    monkeypatch.setattr(vo, "is_tts_enabled", lambda iid=None: True)
    assert vo.get_tts_voice("svc-demo") == "", "全链没配音色 → 空串"

    seq0 = vo._next_seq
    assert vo.speak("你好", instance_id="svc-demo") is True, "只发文字（sent 语义不变）"
    assert vo._next_seq == seq0, "没有入队任何合成段"


def test_platform_default_engine():
    from infrastructure.perception import voice_output as vo

    # 表达式锁：darwin=say，其余=doubao（edge 403 退役）
    import sys

    expect = "say" if sys.platform == "darwin" else "doubao"
    assert vo._DEFAULT_ENGINE_BY_PLATFORM == expect


# ── 降级链统一终点 ───────────────────────────────────────────────────

@pytest.fixture()
def fake_platform(monkeypatch: pytest.MonkeyPatch):
    """替换 voice_output.sys 为仅带 platform 的假对象（代码只读 sys.platform）。"""
    from types import SimpleNamespace

    def _set(name: str) -> None:
        from infrastructure.perception import voice_output as vo

        monkeypatch.setattr(vo, "sys", SimpleNamespace(platform=name))

    return _set


def test_terminal_fallback_darwin_keeps_voice(fake_platform, monkeypatch: pytest.MonkeyPatch):
    from infrastructure.perception import voice_output as vo

    fake_platform("darwin")
    seen: dict[str, str] = {}

    def _fake_say(text: str, voice: str) -> bytes:
        seen["voice"] = voice
        return b"wav"

    monkeypatch.setattr(vo, "_say_synth", _fake_say)

    data, fmt = vo._terminal_fallback("你好", say_voice="Tingting")
    assert data == b"wav" and fmt == "wav"
    assert seen["voice"] == "Tingting", "mac 终点保留指定声名"
    data2, _ = vo._terminal_fallback("你好")
    assert seen["voice"] == vo.DEFAULT_SAY_VOICE, "未指定=缺省声"


def test_terminal_fallback_linux_kokoro(fake_platform, monkeypatch: pytest.MonkeyPatch):
    from infrastructure.perception import voice_output as vo

    fake_platform("linux")
    monkeypatch.setattr(vo, "_ensure_kokoro_server", lambda: True)
    monkeypatch.setattr(vo, "_kokoro_synth", lambda t, v, r, timeout=30: b"kokoro")
    data, fmt = vo._terminal_fallback("你好")
    assert data == b"kokoro" and fmt == "wav"


def test_terminal_fallback_linux_no_backend_raises(fake_platform, monkeypatch: pytest.MonkeyPatch):
    """Linux 且 kokoro 未起 → 抛错让该段失败可观测（不能静默无声段）。"""
    from infrastructure.perception import voice_output as vo

    fake_platform("linux")
    monkeypatch.setattr(vo, "_ensure_kokoro_server", lambda: False)
    with pytest.raises(RuntimeError):
        vo._terminal_fallback("你好")


def test_synth_one_has_no_direct_say_terminal():
    """_synth_one 降级链不得再直落 _say_synth（Linux 无 say=无声段的历史病根）。
    源码级断言：8 处终点必须走 _terminal_fallback。"""
    import inspect

    from infrastructure.perception import voice_output as vo

    src = inspect.getsource(vo._synth_one)
    assert "_say_synth" not in src, "降级链终点出现裸 say 调用"
    assert src.count("_terminal_fallback") >= 8


# ── 音色候选表平台过滤 ───────────────────────────────────────────────

def test_voice_candidates_platform_filter():
    from infrastructure.perception.voice import settings as voice_settings

    voice_candidates_for = voice_settings.voice_candidates_for

    linux = voice_candidates_for("linux")
    assert all(v["value"] not in ("Reed", "Tingting") for v in linux), "Linux 不露 say 声"
    mac = voice_candidates_for("darwin")
    assert {"Reed", "Tingting"} <= {v["value"] for v in mac}, "darwin 保留 say 声"
    # 常量=当前平台过滤结果（本机 darwin 下含 say）
    import sys

    assert voice_settings.TTS_VOICE_CANDIDATES == voice_candidates_for(sys.platform)
