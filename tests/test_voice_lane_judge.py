"""语音投递分级（voice_lane）测试（2026-12-03 zhp 语音 lane 立项）。

验证：
  - judge_lane：off 缺省回退（缺省零改动）/keyword 命中分级/对话惯性优先/
    非法模式回退
  - kind 映射与语音会话句谓词（单一来源）
  - emit_segment_to_instance 分流：fast→perception_signal（速答标记保留）/
    normal→voice_note（速答标记剥离、lane 随 payload 落账）
  - WebVoiceSession._dialog_warm：余温窗=8s、双锚（出声锚+快道投递锚）、
    静默期恒冷
  - voice_note 事件类型已注册（event_types.yaml）
"""
from __future__ import annotations

import time
from unittest.mock import patch

import pytest

from infrastructure.perception.config import PerceptionConfig
from infrastructure.perception.voice_lane import (
    KIND_FAST,
    KIND_NORMAL,
    Lane,
    is_voice_session_kind,
    judge_lane,
    kind_for_lane,
)
from infrastructure.perception.voice_router import emit_segment_to_instance


# ── judge_lane：模式与判据 ──────────────────────────────────────────────────


def _cfg(mode: str | None, words: list[str] | None = None) -> dict:
    perc: dict = {}
    if mode is not None:
        perc["voice_lane"] = {"mode": mode}
    if words is not None:
        perc["wake_words"] = words
    return {"display_name": "小满", "perception": perc}


def _patch_cfg(cfg: dict | None):
    if cfg is None:
        return patch(
            "infrastructure.perception.voice_router.read_instance_perception_config",
            side_effect=FileNotFoundError("no config"),
        )
    return patch(
        "infrastructure.perception.voice_router.read_instance_perception_config",
        return_value=cfg,
    )


def test_missing_config_defaults_off_always_fast():
    """配置读不到 → off（缺省=现状行为等价，全部快速道）。"""
    with _patch_cfg(None):
        assert judge_lane("iid-x", "今天天气不错") is Lane.FAST
        assert judge_lane("iid-x", "小满在吗") is Lane.FAST


def test_off_mode_always_fast():
    with _patch_cfg(_cfg("off", ["小满"])):
        assert judge_lane("iid-x", "今天天气不错") is Lane.FAST


def test_keyword_hit_is_fast():
    with _patch_cfg(_cfg("keyword", ["小满"])):
        assert judge_lane("iid-x", "小满帮我查个天气") is Lane.FAST


def test_keyword_miss_is_normal():
    with _patch_cfg(_cfg("keyword", ["小满"])):
        assert judge_lane("iid-x", "今天天气不错") is Lane.NORMAL


def test_keyword_empty_text_is_normal():
    """空转写宁可不抢（误抢=腰斩任务，漏抢只慢几秒）。"""
    with _patch_cfg(_cfg("keyword", ["小满"])):
        assert judge_lane("iid-x", "") is Lane.NORMAL
        assert judge_lane("iid-x", "   ") is Lane.NORMAL


def test_keyword_empty_wordlist_is_normal():
    with _patch_cfg(_cfg("keyword", [])):
        assert judge_lane("iid-x", "随便说点什么") is Lane.NORMAL


def test_dialog_active_overrides_keyword_miss():
    """对话惯性优先于判据：对话延续句不再点名，误降级伤对话连续性。"""
    with _patch_cfg(_cfg("keyword", ["小满"])):
        assert judge_lane("iid-x", "把天气播报关了",
                          dialog_active=True) is Lane.FAST


def test_invalid_mode_falls_back_off():
    """llm 模式未实现 → 落回 off（新判据上线前不许失聪）。"""
    with _patch_cfg(_cfg("llm", ["小满"])):
        assert judge_lane("iid-x", "今天天气不错") is Lane.FAST


# ── 主人声纹判据（2026-12-19 zhp 拍板「只要是我的声纹都走快车道」）──────────


def test_owner_voiceprint_fast_without_wake_word():
    """声纹标注 who=me → FAST：主人说话多数不点名，惯性窗一过也保住快道。"""
    with _patch_cfg(_cfg("keyword", ["小满"])):
        assert judge_lane("iid-x", "帮我把这个查一下",
                          speaker_tag={"who": "me"}) is Lane.FAST


def test_other_voiceprint_keeps_keyword_logic():
    """不是主人 → 照旧走判据模式（唤醒词未命中=普通道）。"""
    with _patch_cfg(_cfg("keyword", ["小满"])):
        assert judge_lane("iid-x", "今天天气不错",
                          speaker_tag={"who": "other"}) is Lane.NORMAL


def test_mixed_or_unjudged_tag_keeps_keyword_logic():
    """混播（TTS 余音混入）/判不了/没传标注 → 判据不触发，照旧走模式。"""
    with _patch_cfg(_cfg("keyword", ["小满"])):
        assert judge_lane("iid-x", "今天天气不错",
                          speaker_tag={"who": "mixed"}) is Lane.NORMAL
        assert judge_lane("iid-x", "今天天气不错",
                          speaker_tag={"who": ""}) is Lane.NORMAL
        assert judge_lane("iid-x", "今天天气不错",
                          speaker_tag={}) is Lane.NORMAL
        assert judge_lane("iid-x", "今天天气不错") is Lane.NORMAL


def test_owner_fast_off_switch():
    """perception.voice_lane.owner_fast: off → 主人声纹判据整体关掉（回退现状）。"""
    cfg = _cfg("keyword", ["小满"])
    cfg["perception"]["voice_lane"]["owner_fast"] = "off"
    with _patch_cfg(cfg):
        assert judge_lane("iid-x", "帮我把这个查一下",
                          speaker_tag={"who": "me"}) is Lane.NORMAL


def test_owner_fast_config_missing_defaults_on():
    """owner_fast 配置缺失 → 缺省 on（12-19 拍板=新缺省行为）；配置读不到
    也照旧 on——判据以标注事实为前提，标注没开时天然不触发。"""
    cfg = _cfg("keyword", ["小满"])          # voice_lane 里没有 owner_fast 键
    with _patch_cfg(cfg):
        assert judge_lane("iid-x", "帮我把这个查一下",
                          speaker_tag={"who": "me"}) is Lane.FAST
    with _patch_cfg(None):                   # 整个配置读不到
        assert judge_lane("iid-x", "帮我把这个查一下",
                          speaker_tag={"who": "me"}) is Lane.FAST


def test_kind_mapping_and_predicate():
    assert kind_for_lane(Lane.FAST) == KIND_FAST == "perception_signal"
    assert kind_for_lane(Lane.NORMAL) == KIND_NORMAL == "voice_note"
    assert is_voice_session_kind("perception_signal")
    assert is_voice_session_kind("voice_note")
    assert not is_voice_session_kind("message")
    assert not is_voice_session_kind("")
    assert not is_voice_session_kind(None)  # type: ignore[arg-type]


def test_voice_note_registered():
    """voice_note 已在 event_types.yaml 注册（普通道事件形态）。"""
    from domain.lifecycle.event_registry import get_event_type

    type_def = get_event_type("voice_note")
    assert type_def is not None
    assert type_def.display_name == "环境语音"


# ── emit_segment_to_instance：投递点分流 ───────────────────────────────────


def _emit(text: str, *, lane=None, extra=None) -> tuple[str, dict]:
    emitted: list[tuple[str, dict]] = []

    def fake_emit(kind, payload, **kw):
        emitted.append((kind, payload))
        return 42

    with patch("domain.lifecycle.events.emit_event", side_effect=fake_emit), \
         _patch_cfg(_cfg("keyword", ["小满"])):
        emit_segment_to_instance("iid-x", text, "", PerceptionConfig(api_key="t"),
                                 extra_payload=extra, lane=lane)
    assert len(emitted) == 1
    return emitted[0]


def test_emit_fast_keeps_kind_and_quick_flag():
    kind, payload = _emit("小满帮我查个天气",
                          extra={"quick_first_reply": True})
    assert kind == "perception_signal"
    assert payload["lane"] == "fast"
    assert payload["quick_first_reply"] is True


def test_emit_normal_becomes_voice_note_and_strips_quick_flag():
    """普通道=voice_note，点名速答标记剥离（速答只属于快速道）。"""
    kind, payload = _emit("今天天气不错", extra={"quick_first_reply": True})
    assert kind == "voice_note"
    assert payload["lane"] == "normal"
    assert "quick_first_reply" not in payload


def test_emit_lane_none_cold_judges():
    """调用方没带判定 → 冷状态兜底（不继承任何惯性）。"""
    kind, payload = _emit("今天天气不错")
    assert kind == "voice_note"
    assert payload["lane"] == "normal"


# ── WebVoiceSession._dialog_warm：对话惯性事实 ─────────────────────────────


def _session():
    from infrastructure.perception.web_voice import WebVoiceSession

    with patch.object(WebVoiceSession, "start", return_value=True):
        return WebVoiceSession("iid-warm", config=PerceptionConfig(),
                               push_client=lambda p: None)


def test_dialog_warm_window_is_eight_seconds():
    """余温窗=8s（2026-12-03 zhp：「30秒太多了，感觉就是8秒吧」）。"""
    from infrastructure.perception.voice import settings as voice_settings

    assert voice_settings.DIALOG_WARM_S == 8.0


def test_dialog_warm_false_when_never_active():
    sess = _session()
    assert sess._dialog_warm() is False


def test_dialog_warm_true_within_window():
    """TTS 播放中/刚播完（出声锚 3s 前）→ 对话中。"""
    sess = _session()
    sess._last_agent_spoke_at = time.time() - 3.0
    assert sess._dialog_warm() is True


def test_dialog_warm_false_after_window():
    """明显断了（出声锚 9s 前、无快道活动）→ 冷，交唤醒词判定。"""
    sess = _session()
    sess._last_agent_spoke_at = time.time() - 9.0
    assert sess._dialog_warm() is False


def test_dialog_warm_from_fast_lane_anchor():
    """我方还在处理上一句（出声锚久远）时，紧跟着的补充句由快道锚保住。"""
    sess = _session()
    sess._last_agent_spoke_at = time.time() - 60.0
    sess._last_fast_lane_at = time.time() - 3.0
    assert sess._dialog_warm() is True


def test_dialog_warm_false_in_silent():
    """静默期恒冷：只听不应答，唤醒词哨兵另有出口。"""
    sess = _session()
    sess._last_agent_spoke_at = time.time() - 1.0
    sess.enter_silent_period(minutes=5, reason="测试")
    assert sess._dialog_warm() is False
