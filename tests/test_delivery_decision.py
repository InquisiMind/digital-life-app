"""投递判定收口契约（2026-12-01 zhp「判断逻辑收口，不要分开写」）。

voice/gates/deliver.decide 是投递的唯一决策点：全部分支在此，返回
(是否投递, 触发原因)。本文件按决策表逐格验证，重点锁住 zhp 要的
那条：声学层被杂音钉死时，ASR 停吐新字单独就能触发投递（锚只在
新字时刷新，空包/重包不刷，见 _on_partial 的 2026-10-30 保护）。

2026-12-06 语音栈重构 B2：判定自会话类原样迁入 voice/gates/deliver.py，
会话替身随之不再继承真会话类——判定只读证据字段，替身只需带齐这些字段。
"""
from __future__ import annotations

import time
import types

from infrastructure.perception.voice.gates.deliver import decide


class _DecisionBuf:
    def __init__(self, confirmed=(), delta=""):
        self._confirmed = list(confirmed)
        self._delta = delta

    def pending_content(self) -> bool:
        return bool(self._confirmed or self._delta)

    def is_fully_confirmed(self) -> bool:
        return bool(self._confirmed) and not self._delta

    def has_confirmed(self) -> bool:
        return bool(self._confirmed)

    def live_delta(self) -> str:
        return self._delta


class _DecisionSession:
    """最小会话替身：只带 decide 用到的证据字段。"""

    def __init__(self, *, confirmed=(), delta=""):
        now = time.time()
        self.instance_id = "iid-d"
        self._vad = types.SimpleNamespace(available=True)
        self._buf = _DecisionBuf(confirmed=confirmed, delta=delta)
        # 全部证据默认"刚刚"=不满足任何静默；测试按需拨旧
        self._last_vad_speech_at = now
        self._last_speech_at = now
        self._last_gate_open_at = now
        self._last_asr_activity_at = now
        self._utterance_open = False
        # 区间账本恢复禁手窗（2026-12-03）：0 = 无禁手窗，ASR 停吐兜底不受限
        self._retranscribe_until = 0.0


def test_empty_queue_holds():
    s = _DecisionSession()
    ok, reason = decide(s, force=False)
    assert ok is False
    assert reason == "队列空"


def test_force_fires_regardless_of_evidence():
    s = _DecisionSession(confirmed=("你好",))
    ok, reason = decide(s, force=True)
    assert ok is True
    assert "force" in reason


def test_asr_silent_alone_fires_despite_vad_noise():
    """zhp 场景：VAD 被杂音钉死（刚有人声帧），但 ASR 停吐新字 ≥1.75s
    → 停顿闸+稳定闸同时过，照常投递。"""
    s = _DecisionSession(confirmed=("帮我把这个投出去",))
    s._last_asr_activity_at = time.time() - 3.0
    ok, reason = decide(s, force=False)
    assert ok is True
    assert "ASR停吐" in reason


def test_asr_idle_boundary_locks_1_75():
    """触发线钉在 1.75s（2026-12-01 zhp 拍板）：1.7 不投，1.8 投。"""
    def _probe(idle: float) -> bool:
        s = _DecisionSession(confirmed=("字",))
        s._last_asr_activity_at = time.time() - idle
        ok, _ = decide(s, force=False)
        return ok

    assert _probe(1.7) is False
    assert _probe(1.8) is True


def test_unconfirmed_partial_stall_holds_for_definite():
    """12-10 吞话/重复转写根修事故锁：内容还是 partial（没等来 definite）
    + ASR 停吐 3s → 不再腰斩交付（旧行为 1.75s 就投，definite 迟到 8s 时
    碎片先出、尾巴后粘=双症状）。宁可等定稿。"""
    s = _DecisionSession(delta="帮我把这个投出去")
    s._last_asr_activity_at = time.time() - 3.0
    ok, reason = decide(s, force=False)
    assert ok is False
    assert "未满足" in reason   # 停顿闸先拦（停吐档分层后 3s<10s 无 quiet hit）


def test_unconfirmed_partial_long_stall_backstop():
    """真死兜底（2026-11-05 豆包 36s 事故形态）：definite 长期缺席 ≥10s
    → 未确认内容照样投（半句也比永远不投强）。"""
    s = _DecisionSession(delta="帮我把这个投出去")
    s._last_asr_activity_at = time.time() - 11.0
    ok, reason = decide(s, force=False)
    assert ok is True
    assert "ASR停吐" in reason


def test_confirmed_and_vad_silence_fires():
    """常规路径：全定稿 + VAD 静默过 0.5s 定稿档。"""
    s = _DecisionSession(confirmed=("你好",))
    s._last_vad_speech_at = time.time() - 0.6
    ok, reason = decide(s, force=False)
    assert ok is True
    assert "VAD静默" in reason


def test_quiet_but_unstable_holds():
    """VAD 静默已过兜底档（1.0s），但 partial 未定稿且 ASR 未停吐 → 稳定闸拦。"""
    s = _DecisionSession(delta="还在转写中的半句")
    s._last_vad_speech_at = time.time() - 1.2
    s._last_asr_activity_at = time.time() - 1.0
    ok, reason = decide(s, force=False)
    assert ok is False
    assert "稳定闸" in reason


def test_unstable_and_unquiet_holds():
    """一切新鲜：停顿闸先拦（短路顺序）。"""
    s = _DecisionSession(delta="还在说话")
    ok, reason = decide(s, force=False)
    assert ok is False
    assert "停顿闸" in reason


def test_short_noise_fragment_holds():
    """<4 字无定稿且话轮未开：杂音抖动不成段，留队等涨（闸全过也拦）。"""
    s = _DecisionSession(delta="嗯")
    s._last_asr_activity_at = time.time() - 11.0   # 拨过长兜底档：让前面的闸全过
    ok, reason = decide(s, force=False)
    assert ok is False
    assert "短句" in reason
