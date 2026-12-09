"""回声自食闸测试（2026-12-08 事故：小满播「在吗？」→ definite 回声 → 自唤）。

判别器=管线知道自己刚播过什么：出句落在播放窗+尾巴内且文本高度吻合 →
判回声；文本不同 = 真插话永远放行（误伤插话比漏放回声更伤）。
"""
from __future__ import annotations

import time

from infrastructure.perception.voice_output import (
    _record_played_text,
    echo_gate_shadow_verdict,
    reset_played_ring_for_test,
)


def _now_in_window() -> float:
    return time.time() + 0.2   # 提交后 0.2s（播放窗内）


def test_self_echo_matches():
    """自己播「在吗？」→ 同文本出句=回声。"""
    reset_played_ring_for_test()
    _record_played_text("在吗？")
    v = echo_gate_shadow_verdict("在吗？", now=_now_in_window())
    assert v, "同文本应判回声"
    assert "matches played" in v


def test_real_interjection_passes():
    """播放期用户说别的话（真插话）→ 不判回声。"""
    reset_played_ring_for_test()
    _record_played_text("在吗？")
    assert echo_gate_shadow_verdict(
        "不是，这里有回声吗？不是跟你说话。", now=_now_in_window()) == ""
    assert echo_gate_shadow_verdict(
        "帮我看看明天的日程", now=_now_in_window()) == ""


def test_containment_and_ratio():
    """长句的一部分回传（含于播放文本）也判回声；近似（ratio≥0.6）判回声。"""
    reset_played_ring_for_test()
    _record_played_text("好的，我先把这份报告整理出来再告诉你结论")
    assert echo_gate_shadow_verdict(
        "我先把这份报告整理出来", now=_now_in_window()), "含于播放文本应判回声"
    reset_played_ring_for_test()
    _record_played_text("今天天气不错我们出去玩吧")
    assert echo_gate_shadow_verdict(
        "今天天气不错我们出去玩", now=_now_in_window()), "近似文本应判回声"


def test_outside_window_passes():
    """播放窗+尾巴之外的同文本出句=用户复述，放行。"""
    reset_played_ring_for_test()
    _record_played_text("在吗？")
    far = time.time() + 60.0   # 一分钟后（真实时钟下超窗）
    assert echo_gate_shadow_verdict("在吗？", now=far) == ""


def test_ring_bounded():
    reset_played_ring_for_test()
    for i in range(12):
        _record_played_text(f"第{i}句话")
    from infrastructure.perception.voice_output import recent_played_texts
    assert len(recent_played_texts()) == 8   # maxlen=8 环形


def test_gate_mode_default_enforce(monkeypatch):
    """档位闸（2026-12-09 zhp 拍板「做过了就放上去」）：缺省 enforce。"""
    from infrastructure.perception.voice_output import echo_gate_mode
    monkeypatch.delenv("DIGITAL_LIFE_ECHO_GATE", raising=False)
    assert echo_gate_mode() == "enforce"
    monkeypatch.setenv("DIGITAL_LIFE_ECHO_GATE", "shadow")
    assert echo_gate_mode() == "shadow"
    monkeypatch.setenv("DIGITAL_LIFE_ECHO_GATE", "off")
    assert echo_gate_mode() == "off"
    monkeypatch.setenv("DIGITAL_LIFE_ECHO_GATE", "whatever")
    assert echo_gate_mode() == "enforce"   # 非法值归缺省
