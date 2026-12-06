"""客户语音会话通道绑定测试（2026-11-16 外部业务语音·阶段 2）。

锁定语义：
  · 握手 customer=<cid> → 语音挂到客户既有窗口通道 customer:{cid}
    （不带 _voice 后缀——客户页轮询只读这个窗口，语音/文字同窗合流）
  · 客户匿名会话声纹门/注意力门强制关（无注册流程，开着只会误吞句）
  · 通道由调用方传入（路由层解析）；客户会话自带通道不解析
  · 服务订阅闸恒含 perception_signal（客户语音唤醒服务 worker 的载体）
  · 服务嘴 customer 出站走 voice_output.speak 语音并行
"""

from __future__ import annotations

import inspect
from unittest.mock import patch

import pytest

from infrastructure.perception.config import PerceptionConfig
from infrastructure.perception.web_voice import WebVoiceSession

# 顶层加载业务模块（收集期 sys.path 干净；全量序中运行期 path 被扰动时函数内 import 会 ModuleNotFoundError——2026-11-16 实案）


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "infrastructure.config.get_project_root", lambda: tmp_path, raising=False
    )
    web_voice_mod._project_root_for_test = tmp_path  # noqa: SLF001
    return PerceptionConfig(
        enabled=True,
        asr_provider="glm",
        stream_asr_provider="volc_sauc",
    )


from infrastructure.perception import web_voice as web_voice_mod  # noqa: E402


def _make(cfg, pushed, **kw):
    with patch.object(WebVoiceSession, "start", return_value=True):
        return WebVoiceSession("svc-demo", config=cfg, push_client=pushed.append, **kw)


# ── 通道绑定 ─────────────────────────────────────────────────────────

def test_customer_session_binds_customer_window(cfg):
    pushed: list[dict] = []
    s = _make(cfg, pushed, customer="c1")
    assert s.channel_id == "customer:c1", "语音直接挂客户既有窗口（同窗合流）"
    assert s.customer_id == "c1"
    assert s._vp_force_off is True, "匿名客户会话声纹门强制关"


def test_session_takes_channel_from_caller(cfg):
    """不带 customer= 的握手（壳/控制台）：通道由调用方解析后传入——会话不自己
    解析（基础设施层不依赖 domain），传什么挂什么；不传=没有挂载通道。"""
    pushed: list[dict] = []
    s = _make(cfg, pushed, channel="customer:svc-demo_voice")
    assert s.channel_id == "customer:svc-demo_voice"
    assert s.customer_id == ""
    assert s._vp_force_off is False, "壳实例声纹门照常（不受客户分支影响）"
    assert _make(cfg, []).channel_id == ""
    # 客户会话自带通道，调用方传的通道不生效
    assert _make(cfg, [], customer="c1", channel="customer:other").channel_id == "customer:c1"


def test_voice_channel_resolved_by_route_layer(monkeypatch):
    """「这次语音挂到哪个通道」由路由层（应用层）解析后传给会话：客户会话自带
    通道、不解析；其余走实例的通道绑定。"""
    from application.api import voice_ws_routes as routes
    from domain.lifecycle import conversation_log

    calls: list[str] = []
    monkeypatch.setattr(
        conversation_log, "resolve_bound_voice_channel",
        lambda iid: calls.append(iid) or f"customer:{iid}_voice")
    assert routes._voice_channel_for("iid-shell", "") == "customer:iid-shell_voice"
    assert calls == ["iid-shell"]
    assert routes._voice_channel_for("svc-demo", "c1") == "", "客户会话不解析"
    assert calls == ["iid-shell"], "客户会话不得触达通道解析"


# ── 门禁源码锁（防回归：门条件若漏 _vp_force_off，匿名客户被静默吞句） ──

def test_voiceprint_gate_honors_customer_off():
    src = inspect.getsource(web_voice_mod.WebVoiceSession)
    # 声纹门总闸与注意力门判定都必须带 _vp_force_off
    assert src.count("_vp_force_off") >= 3, (
        "声纹门(__init__ 赋值+门判定)与注意力门判定都要认客户强制关标记")


# ── 服务订阅闸 ───────────────────────────────────────────────────────

def test_service_wake_kinds_include_perception_signal():
    from domain.service.registry import SERVICE_PASSTHROUGH_KINDS, SERVICE_WAKE_KINDS

    assert "perception_signal" in SERVICE_PASSTHROUGH_KINDS
    assert "perception_signal" in SERVICE_WAKE_KINDS, (
        "客户语音事件必须能拉起服务 worker（订阅闸恒含）")


# ── 服务嘴出站语音并行 ───────────────────────────────────────────────

def test_send_chat_message_customer_branch_speaks(tmp_path, monkeypatch):
    """PM 回客户：文本落账照写 + speak 语音并行（盲调，master 侧裁决）。"""
    social = pytest.importorskip("business.consulting.social", reason="business/ 业务层不在基座仓（外部部署）")
    calls: list[dict] = []

    import domain.messages as dm

    monkeypatch.setattr(dm, "record_outbound", lambda **kw: (1, True))
    monkeypatch.setattr(
        "infrastructure.perception.voice_output.speak",
        lambda text, **kw: calls.append({"text": text, **kw}) or True,
    )

    r = social.send_chat_message("svc-pm", "customer:c1", "你好，我是顾问")
    assert r["ok"] is True and r["kind"] == "customer"
    assert calls and calls[0]["instance_id"] == "svc-pm", "speak 带服务身份"


def test_send_chat_message_speak_failure_not_fatal(tmp_path, monkeypatch):
    """speak 异常（如引擎未起）不得影响文字出站——声音失败可观测但不拦截。"""
    social = pytest.importorskip("business.consulting.social", reason="business/ 业务层不在基座仓（外部部署）")

    import domain.messages as dm

    monkeypatch.setattr(dm, "record_outbound", lambda **kw: (1, True))

    def _boom(text, **kw):
        raise RuntimeError("tts down")

    monkeypatch.setattr(
        "infrastructure.perception.voice_output.speak", _boom)
    r = social.send_chat_message("svc-pm", "customer:c1", "你好")
    assert r["ok"] is True and r["kind"] == "customer", "TTS 挂了文字照发"
