"""投递判定收口契约（2026-12-01 zhp「判断逻辑收口，不要分开写」）。

voice/gates/deliver.decide 是投递的唯一决策点：全部分支在此，返回
(是否投递, 触发原因)。

**两出口模型（2026-12-10 zhp 拍板；2026-12-18 确定道云证据独立定档）**：
    确定了就提交；没确定但转不出字了，也提交。
  出口①确定道：全定稿 → 停嘴 0.5s 或云停吐 CONFIRMED_STALL_S(0.5s)，先到先投；
  出口②不清楚道：有未确认内容 → 云字停 1.5s 投草稿。
章（definite）迟到不再是等待理由（投出即终局，队列对账兜底），旧 2.8s
深静默档与 10s 长垫底退役。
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
        # 区间账本恢复禁手窗（2026-12-03）：0 = 无禁手窗，云字停兜底不受限
        self._retranscribe_until = 0.0

    def _ledger_mode(self) -> str:
        return "enforce"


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
    """zhp 场景（12-18 实证）：VAD 被环境人声钉死（刚有人声帧），云停吐
    过确定道独立档 → 出口①照常投递（云停吐即收口）。"""
    s = _DecisionSession(confirmed=("帮我把这个投出去",))
    s._last_asr_activity_at = time.time() - 3.0
    ok, reason = decide(s, force=False)
    assert ok is True
    assert "云停吐" in reason


def test_confirmed_cloud_stall_locks_0_5():
    """确定道云停吐档钉在 0.5s（2026-12-18 zhp 拍板「时效性更重要」）：
    0.4 不投，0.6 投。"""
    def _probe(idle: float) -> bool:
        s = _DecisionSession(confirmed=("字",))
        s._last_asr_activity_at = time.time() - idle
        ok, _ = decide(s, force=False)
        return ok

    assert _probe(0.4) is False
    assert _probe(0.6) is True


def test_unclear_cloud_stall_locks_1_5():
    """不清楚道云字停线仍钉在 1.5s（CLOUD_STALL_S 未动）：草稿无章在手，
    1.4 不投，1.6 投。"""
    def _probe(idle: float) -> bool:
        s = _DecisionSession(delta="还在转写中的草稿内容")
        s._last_asr_activity_at = time.time() - idle
        ok, _ = decide(s, force=False)
        return ok

    assert _probe(1.4) is False
    assert _probe(1.6) is True


def test_unconfirmed_partial_cloud_stall_delivers():
    """2026-12-10 zhp 终版契约（翻案 8698fda 的等章）：内容还是 partial
    （definite 没来）+ 云字停 ≥1.5s → 交草稿。章迟到不是等待理由——
    投出即终局，迟到 definite 由队列按已投区间对账（已投弃/尾差补）。"""
    s = _DecisionSession(delta="帮我把这个投出去")
    s._last_asr_activity_at = time.time() - 2.0
    ok, reason = decide(s, force=False)
    assert ok is True
    assert "不清楚道" in reason and "ASR停吐" in reason


def test_unconfirmed_mouth_quiet_no_longer_delivers():
    """闭嘴线已退役（2026-12-11 zhp）：说话人闭嘴 1.2s 但字停未满 1.5s
    → 不投。声学证据会被背景声/回声喂饱，它是「一句拆两笔」的来源；
    未定稿内容只认字停 1.5s。"""
    s = _DecisionSession(delta="还在转写中的半句")
    s._last_vad_speech_at = time.time() - 1.2
    s._last_asr_activity_at = time.time() - 1.0   # 字停未满 1.5
    ok, reason = decide(s, force=False)
    assert ok is False
    assert "字未停" in reason


def test_confirmed_and_vad_silence_fires():
    """常规路径：全定稿 + VAD 静默过 0.5s 定稿档。"""
    s = _DecisionSession(confirmed=("你好",))
    s._last_vad_speech_at = time.time() - 0.6
    ok, reason = decide(s, force=False)
    assert ok is True
    assert "确定道" in reason and "VAD静默" in reason


def test_confirmed_holds_before_0_5():
    """确定道也要等 0.5s：刚停嘴 0.2s 不投（避免句间抖动拆段）。"""
    s = _DecisionSession(confirmed=("你好",))
    s._last_vad_speech_at = time.time() - 0.2
    ok, reason = decide(s, force=False)
    assert ok is False
    assert "确定道停顿未满足" in reason


def test_unstable_and_unquiet_holds():
    """一切新鲜（没闭嘴、没字停）：出口②证据未到，留队。"""
    s = _DecisionSession(delta="还在说话")
    ok, reason = decide(s, force=False)
    assert ok is False
    assert "不清楚道" in reason


def test_short_noise_fragment_holds():
    """<4 字无定稿且话轮未开：杂音抖动不成段，留队等涨（闸全过也拦）。"""
    s = _DecisionSession(delta="嗯")
    s._last_asr_activity_at = time.time() - 11.0   # 字停过线：让前面的闸全过
    ok, reason = decide(s, force=False)
    assert ok is False
    assert "短句" in reason
