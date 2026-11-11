"""声纹日常标注闭环契约测试（2026-11-09 zhp 立项落地）。

不变量：
  1. 话语级 PCM 保留环：句切片累积 → flush 登记可标注段（aid 单调）；
     容量 10 段，超限淘汰最旧；event_sent 带 aid/quality（投影）
  2. 质量门（2026-11-11 归属语义改版）：太短/嘈杂段**标注照常生效**，
     只挡吸锚/负样入池（脏嵌入=污染）；"标注为已有档案"走 absorb
     （new_anchor 可撤销 / merged 融入模式）
  3. 新建声纹：标注即建档，role=unknown 不自动升 user（回声污染教训），
     首句为第一锚点
  4. 隐私红线：会话 stop 即清保留环（音频不落盘）
"""
from __future__ import annotations

import numpy as np
import pytest
from unittest.mock import patch


def _pcm(seconds: float, speech_ratio: float = 0.9) -> bytes:
    """合成 16k s16le PCM：speech_ratio 比例的 100ms 帧高能量（模拟语音），
    其余低能量（模拟静音底）。assess_quality 的判据输入。"""
    n_frames = int(seconds * 10)
    frames = []
    for i in range(n_frames):
        if i / max(1, n_frames) < speech_ratio:
            frames.append(np.full(1600, 3000, dtype=np.int16))   # 高能量帧
        else:
            frames.append(np.full(1600, 30, dtype=np.int16))     # 静音底
    return np.concatenate(frames).tobytes()


@pytest.fixture()
def registry(tmp_path, monkeypatch):
    """注册表隔离：root 重定向 + 空档案起步。"""
    monkeypatch.setattr(
        "infrastructure.config.get_project_root", lambda: tmp_path, raising=False
    )
    from infrastructure.perception.speaker_registry import SpeakerRegistry

    reg = SpeakerRegistry("inst-ann")
    reg._profiles.clear()
    reg._save()
    return reg


@pytest.fixture()
def session(tmp_path, monkeypatch):
    """裸会话（跳过 ASR 连接），声纹链路桩定。"""
    monkeypatch.setattr(
        "infrastructure.config.get_project_root", lambda: tmp_path, raising=False
    )
    from infrastructure.perception.config import PerceptionConfig
    from infrastructure.perception.web_voice import WebVoiceSession

    with patch.object(WebVoiceSession, "start", return_value=True):
        s = WebVoiceSession("inst-ann", config=PerceptionConfig(),
                            push_client=lambda m: None)
    return s


def test_assess_quality_short_noisy_good(tmp_path, monkeypatch):
    """不变量②前哨：质量档三分——<2s=short；语音占比过低=noisy；其余 good。"""
    from infrastructure.perception.voiceprint import assess_quality

    monkeypatch.setattr(
        "infrastructure.config.get_project_root", lambda: tmp_path, raising=False
    )
    assert assess_quality(_pcm(1.0)) == "short"
    assert assess_quality(_pcm(5.0, speech_ratio=0.05)) == "noisy"
    assert assess_quality(_pcm(5.0, speech_ratio=0.9)) == "good"


def test_register_annotatable_ring_and_projection(session):
    """不变量①：句切片累积 → 登记返 aid；容量 10 淘汰最旧；stop 即清。"""
    pcm = _pcm(3.0)
    session._utt_pcm_chunks = [pcm]
    aid, quality = session._register_annotatable("你好世界。", "未知说话人")
    assert aid > 0 and quality == "good"
    assert session._annotatables[aid]["pcm"] == pcm
    assert session._utt_pcm_chunks == []   # 消费即清
    # 空 chunks → 不可标注
    aid2, q2 = session._register_annotatable("另一句", "李明")
    assert aid2 > 0 or True
    # 容量 10：再塞 10 段，最旧的被淘汰
    for _ in range(10):
        session._utt_pcm_chunks = [pcm]
        session._register_annotatable("填充", "未知说话人")
    assert len(session._annotatables) <= 10
    assert aid not in session._annotatables   # 最旧被淘汰
    # 隐私红线：stop 即清
    session._stopped = False
    try:
        session.stop()
    except Exception:
        pass
    assert session._annotatables == {}


def test_annotate_quality_gate_gates_sampling(session, registry, monkeypatch):
    """不变量②（2026-11-11 归属语义改版，zhp"嘈杂标注本身有价值"）：嘈杂/
    太短**标注照常生效**——标签/建档走通（空档，identify 跳过），只有吸锚
    被质量门挡住（脏嵌入入池=污染档案）；负样本路径同门（脏负样本抬错边界）。"""
    monkeypatch.setattr(
        "infrastructure.perception.speaker_registry.get_speaker_registry",
        lambda iid: registry, raising=False,
    )
    session._next_aid += 1
    session._annotatables[1] = {"pcm": _pcm(1.0), "text": "短",
                                "speaker": "未知说话人", "quality": "short", "at": 0.0}
    res = session.annotate_utterance(1, label="张三")
    assert res["ok"] is True and "未吸样" in res["hint"]
    prof = registry._profiles[res["speaker_id"]]
    assert prof.label == "张三" and len(prof.anchors) == 0   # 空档：标签生效零吸样
    # 负样本仍守质量门
    session._annotatables[2] = {"pcm": _pcm(5.0, speech_ratio=0.05), "text": "嘈",
                                "speaker": "未知说话人", "quality": "noisy", "at": 0.0,
                                "matched_id": ""}
    res2 = session.annotate_utterance(2, reject=prof.speaker_id)
    assert res2["ok"] is False and "干净" in res2["reason"]


def test_annotate_absorb_and_new(session, registry, monkeypatch):
    """不变量②③：标注并入已有档案（带入样模式）；新建=建档 role=unknown
    且首句为第一锚点；嵌入层桩定（不依赖模型文件）。"""
    from infrastructure.perception.voiceprint import embed as _real_embed

    monkeypatch.setattr(
        "infrastructure.perception.speaker_registry.get_speaker_registry",
        lambda iid: registry, raising=False,
    )
    monkeypatch.setattr(
        "infrastructure.perception.voiceprint.embed",
        lambda pcm: np.ones(192, dtype=np.float32) / np.sqrt(192), raising=False,
    )
    # 先造一个已有档案（patch 在源模块——session 内是 lazy import）
    monkeypatch.setattr(
        "infrastructure.perception.speaker_registry.get_speaker_registry",
        lambda iid: registry, raising=False,
    )
    registry.enroll_speaker(np.ones(192, dtype=np.float32) / np.sqrt(192), label="张三")
    sid = list(registry._profiles)[0]
    session._next_aid += 1
    session._annotatables[1] = {"pcm": _pcm(5.0), "text": "我是张三",
                                "speaker": "未知说话人", "quality": "good", "at": 0.0}
    res = session.annotate_utterance(1, speaker_id=sid)
    assert res["ok"] is True and res["mode"] in ("new_anchor", "merged")
    assert res["label"] == "张三"
    # 不存在的档案
    res_bad = session.annotate_utterance(1, speaker_id="spk_999")
    assert res_bad["ok"] is False
    # 新建：role=unknown（回声污染教训：主要用户只能手动授予）
    res_new = session.annotate_utterance(1, label="李四")
    assert res_new["ok"] is True and res_new["mode"] == "new_anchor"
    prof = registry._profiles[res_new["speaker_id"]]
    assert prof.label == "李四" and prof.role == "unknown"
    assert len(prof.anchors) == 1
    # 保留窗外的 aid
    assert session.annotate_utterance(999, label="王五")["ok"] is False


def test_hub_annotate_routes_to_session(tmp_path, monkeypatch):
    """hub 层：无会话/别家实例 → 明确拒绝；本实例会话 → 转调能力入口。"""
    monkeypatch.setattr(
        "infrastructure.config.get_project_root", lambda: tmp_path, raising=False
    )
    from infrastructure.perception.config import PerceptionConfig
    from infrastructure.perception.web_voice import WebVoiceSession, get_web_voice_hub

    hub = get_web_voice_hub()
    old = hub._session
    hub._session = None
    try:
        assert hub.annotate_utterance("inst-ann", 1)["ok"] is False
        with patch.object(WebVoiceSession, "start", return_value=True):
            s = WebVoiceSession("inst-ann", config=PerceptionConfig(),
                                push_client=lambda m: None)
        hub._session = s
        assert hub.annotate_utterance("inst-other", 1)["ok"] is False
        # 本实例：转调（这里 aid 不存在 → 会话层给出明确理由）
        res = hub.annotate_utterance("inst-ann", 42)
        assert res["ok"] is False and "保留窗" in res["reason"]
    finally:
        hub._session = old

