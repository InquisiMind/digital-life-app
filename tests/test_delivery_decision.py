"""投递判定收口契约（2026-12-01 zhp「判断逻辑收口，不要分开写」）。

voice/gates/deliver.decide 是投递的唯一决策点：全部分支在此，返回
(是否投递, 触发原因)。

**两出口模型（2026-12-10 zhp 拍板；2026-12-18 确定道云证据独立定档）**：
    确定了就提交；没确定但转不出字了，也提交。
  出口①确定道：全定稿 → 停嘴 0.5s 或云停吐 CONFIRMED_STALL_S(0.5s)，先到先投；
  出口②不清楚道：有未确认内容 → 说完了（人没声音满 0.8s 且云 0.5s 没吐新字，
             两个钟并行取较大者，2026-12-23 zhp；2026-12-26 停顿 0.4→0.8s、
             判完没定稿最多再等 DELIVERY_FINAL_WAIT_S）或云字停 1.5s 兜底，先到先投。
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
        self._last_asr_activity_at = now     # 云没动静（草稿、定稿都算）
        self._last_text_change_at = now      # 字没变（新草稿字、定稿改字才算）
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
    """不清楚道云字停线钉在 1.5s：草稿无章在手，1.4 不投，1.6 投。
    2026-12-23 试过压到 0.5 当天撤回——云吐草稿自带 0.5~0.8s 的节拍空档，
    人还在一口气说（VAD 没停）就被切成碎片（真机 6 秒 4 刀）。这条线是
    「云不响了」的兜底；要缩短「说完了到投出」的延迟得另找「人停了」的
    依据，不能动它。"""
    def _probe(idle: float) -> bool:
        s = _DecisionSession(delta="还在转写中的草稿内容")
        s._last_asr_activity_at = time.time() - idle
        ok, _ = decide(s, force=False)
        return ok

    assert _probe(0.9) is False      # 云换气（节拍空档最长约 0.8s）：人没停，不切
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


def test_mouth_quiet_alone_still_holds():
    """光有闭嘴不投（2026-12-11 zhp「静默……一下」，2026-12-23 保留为「说完了」
    的一半）：人静了 1.2s 但云 0.3s 前还在吐新字 → 不投（草稿可能还缺最后
    一个字，先投半句、定稿到再补尾差）。"""
    s = _DecisionSession(delta="还在转写中的半句")
    s._last_vad_speech_at = time.time() - 1.2
    s._last_gate_open_at = time.time() - 1.2
    s._last_text_change_at = time.time() - 0.3
    assert decide(s, force=False)[0] is False


def test_stopped_fires_when_sound_and_text_quiet_in_parallel():
    """说完了=两件事并行、各记各的钟、两个取较大者（2026-12-23 zhp「只有确实
    没有声音的时候，然后 0.5 秒」）：人没声音满 0.8s 且字 0.5s 没变 → 投。
    不是串行相加——较大的那个一到（再给定稿一小段等待）就投，不凑成 1.3 秒。"""
    def _probe(sound: float, text: float) -> bool:
        s = _DecisionSession(delta="还在转写中的草稿内容")
        s._last_vad_speech_at = time.time() - sound
        s._last_gate_open_at = time.time() - sound
        s._last_text_change_at = time.time() - text
        s._last_asr_activity_at = time.time() - text
        return decide(s, force=False)[0]

    assert _probe(1.1, 0.8) is True        # 两个钟都到点、过后那一小段等待：投
    assert _probe(1.1, 0.55) is False      # 字刚停 0.05s：还在给定稿的那一小段里
    assert _probe(0.6, 0.6) is False       # 停顿 0.6s：不到 0.8s，是句中换气不是说完
    assert _probe(0.4, 0.4) is False
    assert _probe(1.2, 0.3) is False       # 人静了、云还在吐字：等最后一个字


def test_stopped_pause_is_0_8_and_the_final_wait_is_short():
    """2026-12-26 zhp「可以」：说不完的声学闸从 0.4 提到 0.8（= 云端断句窗），判完
    没定稿最多再等一小段。两个数钉死——改哪个都要先过 zhp（时延换不碎）。"""
    from infrastructure.perception.voice import settings

    assert settings.DELIVERY_DRAFT_PAUSE_S == 0.8
    assert settings.DELIVERY_FINAL_WAIT_S == 0.2
    assert settings.DELIVERY_TEXT_QUIET_S == 0.5
    # 确定道不受影响：章在手=云已判完结，照旧 0.4
    assert settings.DELIVERY_PAUSE_CONFIRMED_S == 0.4


def test_stopped_holds_until_the_draft_pause_is_reached():
    """0.79 不投、0.85 进「等定稿」、过了等待投草稿——刀口落在 0.8。"""
    def _go(sound: float) -> tuple[bool, str]:
        s = _DecisionSession(delta="还在转写中的草稿内容")
        s._last_vad_speech_at = time.time() - sound
        s._last_gate_open_at = time.time() - sound
        s._last_text_change_at = time.time() - sound
        s._last_asr_activity_at = time.time() - sound
        return decide(s, force=False)

    assert _go(0.79)[0] is False
    ok, reason = _go(0.85)
    assert ok is False and "等定稿" in reason
    ok, reason = _go(1.1)
    assert ok is True and "人停+字停" in reason


def test_stopped_waits_a_little_for_the_final_then_delivers_the_draft():
    """判完说完了优先投定稿：定稿没到先等一小段；这段等待归零（定稿来得快或
    zhp 调小）就立刻投草稿——「来就要，不来就抛弃」的口径不变。"""
    from infrastructure.perception.voice import settings

    s = _DecisionSession(delta="还在转写中的草稿内容")
    s._last_vad_speech_at = time.time() - 0.85
    s._last_gate_open_at = time.time() - 0.85
    s._last_text_change_at = time.time() - 0.85
    s._last_asr_activity_at = time.time() - 0.85
    assert decide(s, force=False)[0] is False
    settings.DELIVERY_FINAL_WAIT_S = 0.0
    try:
        ok, reason = decide(s, force=False)
    finally:
        settings.DELIVERY_FINAL_WAIT_S = 0.2
    assert ok is True and "人停+字停" in reason


def test_a_final_in_hand_does_not_wait_for_the_draft_pause():
    """章已在手走确定道：停 0.5s 就投权威版，不用等不清楚道的 0.8s，也没有等定稿这回事。"""
    s = _DecisionSession(confirmed=("前半句，", "后半句"))
    s._last_vad_speech_at = time.time() - 0.5
    s._last_gate_open_at = time.time() - 0.5
    s._last_asr_activity_at = time.time() - 3.0
    ok, reason = decide(s, force=False)
    assert ok is True and "确定道" in reason


def test_resuming_speech_voids_the_final_wait():
    """等定稿的时候他接着说了：这次「说完了」作废，前后并成一段（不再投半句）。"""
    s = _DecisionSession(delta="还在转写中的草稿内容")
    s._last_vad_speech_at = time.time() - 0.85
    s._last_gate_open_at = time.time() - 0.85
    s._last_text_change_at = time.time() - 0.85
    s._last_asr_activity_at = time.time() - 0.85
    ok, reason = decide(s, force=False)
    assert ok is False and "等定稿" in reason
    s._last_vad_speech_at = time.time()          # 他又开口了
    s._last_gate_open_at = time.time()
    ok, reason = decide(s, force=False)
    assert ok is False and "等定稿" not in reason
    s._last_vad_speech_at = time.time() - 0.3    # 这次只停了 0.3s
    s._last_gate_open_at = time.time() - 0.3
    assert decide(s, force=False)[0] is False


def test_a_definite_that_only_confirms_the_draft_does_not_restart_the_text_clock():
    """「字」看的是队列文本有没有变（2026-12-23 zhp「都改」）：定稿到了、只是确认
    草稿一个字没改 → 云有动静，但字没变这口钟不归零。此前定稿一到就归零，定稿后
    还得再等 0.5s，和「云 0.5s 没吐新字」的口径对不上（真机 13:02:25 那句多等
    0.23s）。草稿还剩没确认的部分、字 1.1s 没变、人静 1.1s、定稿刚到 → 现在就投。"""
    s = _DecisionSession(confirmed=("前半句，"), delta="后半句还在草稿")
    s._last_vad_speech_at = time.time() - 1.1
    s._last_gate_open_at = time.time() - 1.1
    s._last_text_change_at = time.time() - 1.1
    s._last_asr_activity_at = time.time() - 0.05      # 定稿刚到
    ok, reason = decide(s, force=False)
    assert ok is True and "人停+字停" in reason


def test_a_definite_that_rewrites_the_text_restarts_the_text_clock():
    """定稿改了字 = 字变了：字钟从这一刻重新数，0.5s 内不投。"""
    s = _DecisionSession(confirmed=("前半句，"), delta="后半句还在草稿")
    s._last_vad_speech_at = time.time() - 1.2
    s._last_gate_open_at = time.time() - 1.2
    s._last_text_change_at = time.time() - 0.2        # 定稿 0.2s 前改了字
    s._last_asr_activity_at = time.time() - 0.2
    assert decide(s, force=False)[0] is False


def test_the_two_backstops_still_count_any_cloud_activity():
    """两口兜底（确定道云停吐 0.5s / 不清楚道云字停 1.5s）看的仍是「云没动静」——
    定稿也算动静：章刚到 0.4s、VAD 被环境声钉死 → 不投；静满 0.6s 才投。"""
    s = _DecisionSession(confirmed=("帮我把这个投出去",))
    s._last_asr_activity_at = time.time() - 0.4
    s._last_text_change_at = time.time() - 3.0         # 字早就没变了：不能替云停吐作数
    assert decide(s, force=False)[0] is False
    s._last_asr_activity_at = time.time() - 0.6
    ok, reason = decide(s, force=False)
    assert ok is True and "云停吐" in reason


def test_cloud_gap_while_still_talking_never_cuts():
    """人还在说、云有空档：不切（2026-12-23 碎片事故的锁）。当天把云字停线压到
    0.5s 上真机：人一口气说（VAD 没停）时云也 0.56~0.79s 不出新字，被当成
    「说完了」，6 秒切 4 刀。云没吐字≠人停了，必须 VAD 也说没声音。"""
    def _probe(sound: float, text: float) -> bool:
        s = _DecisionSession(delta="还在转写中的草稿内容")
        s._last_vad_speech_at = time.time() - sound
        s._last_gate_open_at = time.time() - sound
        s._last_asr_activity_at = time.time() - text
        return decide(s, force=False)[0]

    assert _probe(0.3, 1.2) is False       # 云空档 1.2s、人 0.3s 前还在响
    assert _probe(0.1, 1.4) is False
    assert _probe(0.1, 1.6) is True        # 云字停 1.5s 兜底仍在：声学层说不上话时照收口


def test_stopped_needs_every_acoustic_signal_quiet():
    """「确实没声音」= 可用的声学证据个个都静满 0.5s：VAD 说静了、声学门 0.2s
    前还开过（还有声音）→ 快路不走，只剩云字停兜底。"""
    s = _DecisionSession(delta="还在转写中的草稿内容")
    s._last_vad_speech_at = time.time() - 1.0
    s._last_gate_open_at = time.time() - 0.2
    s._last_asr_activity_at = time.time() - 1.0
    assert decide(s, force=False)[0] is False


def test_retranscribe_window_holds_the_stopped_path_too():
    """恢复禁手窗（≤0.5s）内不交半句——「说完了」这条快路也让路（坏半句+修正
    半句各交一遍实锤）；窗过照投。"""
    s = _DecisionSession(delta="还在转写中的草稿内容")
    s._last_vad_speech_at = time.time() - 1.2
    s._last_gate_open_at = time.time() - 1.2
    s._last_text_change_at = time.time() - 1.2
    s._last_asr_activity_at = time.time() - 1.2
    assert decide(s, force=False)[0] is True
    s._retranscribe_until = time.time() + 0.3
    assert decide(s, force=False)[0] is False


def test_stopped_reason_names_both_clocks():
    s = _DecisionSession(delta="还在转写中的草稿内容")
    s._last_vad_speech_at = time.time() - 1.2
    s._last_gate_open_at = time.time() - 1.2
    s._last_text_change_at = time.time() - 1.2
    s._last_asr_activity_at = time.time() - 1.2
    ok, reason = decide(s, force=False)
    assert ok is True and "不清楚道" in reason and "人停+字停" in reason


def test_person_quiet_needs_every_acoustic_signal():
    """「人停了」是共用的判断（滞留取证、等待取证都用它）：可用的声学证据个个
    都静满；声学门 0.2s 前还开过就不算停。两样声学钟都没有时退到停嘴静默。"""
    from infrastructure.perception.voice.gates.deliver import person_quiet

    s = _DecisionSession()
    s._last_vad_speech_at = time.time() - 1.2
    s._last_gate_open_at = time.time() - 1.2
    assert person_quiet(s, 1.0) is True
    s._last_gate_open_at = time.time() - 0.2
    assert person_quiet(s, 1.0) is False
    s._vad = types.SimpleNamespace(available=False)
    s._last_gate_open_at = 0.0
    s._last_speech_at = time.time() - 0.3
    assert person_quiet(s, 1.0) is False
    s._last_speech_at = time.time() - 1.5
    assert person_quiet(s, 1.0) is True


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
