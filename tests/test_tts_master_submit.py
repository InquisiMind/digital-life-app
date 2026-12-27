"""B5 合成归 master：worker 只交文本，master 本地合成（2026-12-07，重构计划 B5 批）。

行为锁：
① worker + 轻引擎（doubao/edge/kokoro/say/vox）→ 文本提交 /internal/voice/speak，
  本进程零合成（本进程零 put）、seq 计数器不动（分配权落 master 单源）；
② 重型引擎（vits:/qwen3:）worker 本地旧路不变（重构明文「重型不进 master」）；
③ 迁移开关 DL_TTS_IN_MASTER 已随 B6 终清删除：worker+轻引擎一律提交
  master（开关环境变量即使残留也被无视）；
④ 提交失败 → 返回 False、不本地兜底（单一写者：同引擎两进程抢豆包 section
  服务端会话=音色抽卡复发）；
⑤ reply_ts 显式参数优先于 armed 全局（跨进程提交方带 worker armed 值过河）；
⑥ master 路由 handler：载荷透传 speak（instance/voice/rate/reply_ts）。

观测缝：patch ``_tts_queue.put`` 捕获而非读共享队列——全量跑时更早的测试
可能已把真实合成线程起成常驻（daemon 消费循环），共享队列里的项随时会被
后台线程取走，读队列断言天然竞态；put 捕获只看本测试自己产出的项。
"""
from __future__ import annotations

import asyncio
import json

import pytest

from infrastructure.perception import voice_output as vo

_IID = "iid-b5"


@pytest.fixture(autouse=True)
def _speak_env(monkeypatch):
    """speak 的三道前置判定替身 + 入队捕获桩 + 进程级状态清场。"""
    monkeypatch.setattr(vo, "is_tts_enabled", lambda iid=None: True)
    monkeypatch.setattr(vo, "_ensure_player", lambda: None)
    monkeypatch.setattr(vo, "_write_tts_marker", lambda: None)
    monkeypatch.delenv("L4_INSTANCE_ID", raising=False)
    monkeypatch.delenv("DIGITAL_LIFE_INSTANCE_ID", raising=False)
    _reset_state()
    monkeypatch.setattr(vo._tts_queue, "put", lambda item: _PUTS.append(item))
    yield
    _reset_state()


_PUTS: list = []


def _reset_state():
    _PUTS.clear()
    with vo._send_outbox_lock:
        vo._send_outbox.clear()
        vo._send_inflight.clear()
    vo._send_stream_state.clear()
    vo._send_held_pcm.clear()
    vo._next_seq = 0


def test_worker_light_engine_submits_text(monkeypatch):
    monkeypatch.setenv("L4_INSTANCE_ID", _IID)
    monkeypatch.setenv("API_SERVER_PORT", "18942")
    captured: list[tuple] = []
    monkeypatch.setattr(
        vo, "_speak_via_master",
        lambda text, voice, rate, iid, _timing=None: captured.append((text, voice, rate, iid)) or True)
    seq_before = vo._next_seq
    assert vo.speak("你好呀。", voice="doubao:x", instance_id=_IID) is True
    assert captured == [("你好呀。", "doubao:x", "+0%", _IID)]
    assert _PUTS == []                   # 本进程零合成（零 put）
    assert vo._next_seq == seq_before    # seq 分配权落 master，worker 计数器不动


def test_worker_heavy_engine_stays_local(monkeypatch):
    monkeypatch.setenv("L4_INSTANCE_ID", _IID)

    def _no_submit(*a, **k):
        raise AssertionError("重型引擎（vits/qwen3）不应提交 master（重构明文）")

    monkeypatch.setattr(vo, "_speak_via_master", _no_submit)
    assert vo.speak("本地合成。", voice="vits:2", instance_id=_IID) is True
    assert len(_PUTS) == 1
    assert _PUTS[0][2] == "vits:2"
    assert _PUTS[0][6] == ""             # section 只归豆包，vits 无


def test_retired_switch_is_ignored(monkeypatch):
    """B6 终清：迁移开关已删——残留的 DL_TTS_IN_MASTER=0 不再回退本地合成。"""
    monkeypatch.setenv("L4_INSTANCE_ID", _IID)
    monkeypatch.setenv("DL_TTS_IN_MASTER", "0")
    submitted: list = []

    def _fake_submit(text, voice, rate, iid, _timing=None):
        submitted.append((text, voice, iid))
        return True

    monkeypatch.setattr(vo, "_speak_via_master", _fake_submit)
    assert vo.speak("开关已退役。", voice="doubao:x", instance_id=_IID) is True
    assert _PUTS == [] and len(submitted) == 1   # 零本地合成：全量提交 master


def test_submit_failure_no_local_fallback(monkeypatch):
    """master 不可达 → 本轮按未受理（False），绝不本地兜底（单一写者）。"""
    monkeypatch.setenv("L4_INSTANCE_ID", _IID)
    monkeypatch.setattr(vo, "_speak_via_master", lambda *a, **k: False)
    assert vo.speak("失败轮。", voice="doubao:x", instance_id=_IID) is False
    assert _PUTS == []


def test_reply_ts_param_overrides_armed_global():
    vo.speak("显式锚。", voice="say:Reed", instance_id=_IID, reply_ts=123.45)
    assert _PUTS[0][5] == 123.45
    vo._cur_reply_ts = 777.0
    try:
        vo.speak("armed 锚。", voice="say:Reed", instance_id=_IID)
        assert _PUTS[-1][5] == 777.0     # 缺省=armed 值（原语义不变）
    finally:
        vo._cur_reply_ts = 0.0


def test_master_mode_speak_feeds_outbox_same_process(monkeypatch):
    """master 本地 speak 与 outbox 同进程：分配即登记在飞（B4 流式点亮前提）。

    worker 拓扑下首片判定拿 None（nosession 攒整段）；合成进程=会话进程后
    （B5），首片判定拿真会话 → B4 逐片直发自动生效。此处锁「同进程」这一
    前提；分片过闸 mechanics 由 test_tts_stream_outbox 锁。"""
    monkeypatch.delenv("L4_INSTANCE_ID", raising=False)
    vo.speak("第一句。第二句。", voice="doubao:x", instance_id=_IID)
    assert _PUTS
    assert vo._send_inflight == {it[0] for it in _PUTS}


# ── master 路由 handler（不起真服务，直接调协程）──────────────────────────


class _FakeRequest:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


def test_master_endpoint_passes_payload(monkeypatch):
    from application.api.voice_ws_routes import _handle_voice_speak

    captured: dict = {}

    def _fake_speak(text, **kw):
        captured.update(kw, text=text)
        return True

    monkeypatch.setattr("infrastructure.perception.voice_output.speak", _fake_speak)
    resp = asyncio.run(_handle_voice_speak(_FakeRequest(
        {"instance": _IID, "text": "你好", "voice": "doubao:x",
         "rate": "+20%", "reply_ts": 42.5})))
    assert json.loads(resp.text) == {"ok": True}
    # local_master=True：master 进程内的请求必须直调本地合成——转交回自己的
    # /internal/voice/speak 会双向等锁（f1c3923 修的全哑教训，端点行为要钉住）
    assert captured == {"text": "你好", "voice": "doubao:x", "rate": "+20%",
                        "instance_id": _IID, "reply_ts": 42.5, "local_master": True}
    # reply_ts 缺省=0.0（falsy 处理对齐 push_tts 端点的 seq=0 教训：不能 `or 0` 吞 0）
    captured.clear()
    asyncio.run(_handle_voice_speak(_FakeRequest({"instance": _IID, "text": "再来"})))
    assert captured["reply_ts"] == 0.0 and captured["rate"] == "+0%"


@pytest.mark.parametrize("body", [
    {"text": "缺 instance"},
    {"instance": _IID},                  # 缺 text
])
def test_master_endpoint_requires_instance_and_text(body):
    from application.api.voice_ws_routes import _handle_voice_speak

    resp = asyncio.run(_handle_voice_speak(_FakeRequest(body)))
    out = json.loads(resp.text)
    assert out["ok"] is False and resp.status == 400
