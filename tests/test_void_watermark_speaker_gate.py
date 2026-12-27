"""作废水位按「来源句声纹」判定（2026-12-27 8ee54b1e「浩普一句好啦判死整条回复」）。

事故（15:14:04 实机）：浩普插话一句「好啦！」（who=other，score=0.318）→ 确认句
抬作废水位到开口时刻 → 15:14:04 裁决 reply_ts < 水位 → seq=9/10 两条全 blocked
→ 浩普喊「哑巴啦？」。根因=抬水位完全不看说话人是谁（调用点在声纹标注之前，
抬水位那一刻 who 还不存在），而停播那条路有 _vp_ok 门（我说话才打断）——
旁人不能停播，却能抬水位把整条回复判死。

终态契约（本文件锁定）：
1. 抬水位记台账条目 {sid, ts, who=None}，声纹结论按句 ID 回填；已确认 other
   的条目从「生效水位」除名——此前本人/待定条目的水位保留（退回剩余最大，
   不归零）；pending/判不了/混/失效带照旧算数。
2. 本人开口仍能撤「尚在合成、未开始播放」的旧回复（停播管不到它，水位不是
   可选件，只是按 who 收窄）。
3. 回填按句 ID 严格绑定：ID 跨会话隔离（实例:纪元:序号:time_ns），对不上
   （别句/已清理/别会话）直接丢弃；一次认领，迟到结论不串下一句。
4. 台账清理（过期/超限）不许把当前有效水位一起清掉——仍算数的被清条目先
   提升进 floor 基线再淘汰，清完生效水位只升不降。
5. 无人归属的抬升（打断门/让位/打字提交/投出停播）落 floor 基线，永远算数。
"""
from __future__ import annotations

import time

import pytest

from infrastructure.perception import voice_output as vo
from infrastructure.perception import web_voice as wv
from infrastructure.perception.web_voice import WebVoiceHub, WebVoiceSession


class _Buf:
    def __init__(self, text: str = ""):
        self._text = text
        self.first_pending_at = 0.0

    def pending_content(self) -> bool:
        return bool(self._text)

    def consume(self, force: bool = False) -> str:
        t, self._text = self._text, ""
        return t

    def compact(self) -> None:
        pass


def _session() -> WebVoiceSession:
    """最小会话替身：只备齐水位台账/三出口裁决所需状态（同族夹具口径）。"""
    s = object.__new__(WebVoiceSession)
    s.instance_id = "iid-vg"
    s._sens = {}
    s._agent_recent_text = ""
    s._last_echo_gate_text = ""
    s._last_playback_signal_at = 0.0
    s._last_tts_sent_at = 0.0
    s._last_agent_spoke_at = 0.0
    s._voiceprint_matched = False
    s._dropped_echo = 0
    s._push = lambda item: None
    s.debug_log = lambda *a, **kw: None
    s._buf = _Buf()
    s._pending_speaker = "s"
    s._pending_speaker_label = "未知说话人"
    s._pending_speaker_tag = {}
    s._vad_speech_started_at = 0.0
    s._utterance_open = False
    s._vad = type("V", (), {"available": False})()
    s._last_vad_speech_at = 0.0
    s._last_definite_at = 0
    s._turn_timing = None
    s._transcript_lines = []
    s._utterance_seq = 0
    s._utterance_log = []
    s._user_interrupted = False
    s._low_coverage_streak = 0
    s._interrupted_agent_text = []
    s._playback_stopped_at = None
    s._in_silent = lambda: False
    s._last_dialogue_voice_at = 0.0
    s._last_emit_at = 0.0
    s._last_flush_at = 0.0
    s._void_reply_ts = 0.0
    s._last_submit_ts = 0.0
    s._gate_open = False
    s._consumed_abs_hi = 0
    s._ledger_pending_ed = 0
    s._pcm_dropped = 0
    s._pcm_ring = []
    s._vad_is_user = None
    s._held_tts = []
    s._log_stuck_if_any = lambda: None
    s._emit_to_instance = lambda *a, **kw: None
    return s


def _floor_session() -> WebVoiceSession:
    """floor 门替身：核心在跑、speak_decision 恒放行（打断判决不在本单范围）。"""
    s = _session()
    s._core = object()
    s._core_event = lambda *a, **kw: "speak"
    return s


def _hub_with(session) -> WebVoiceHub:
    hub = WebVoiceHub()
    hub._session = session
    return hub


def _raise_at(session, ts: float) -> str:
    """在指定开口时刻抬一条确认句水位（返回句号）。"""
    session._vad_speech_started_at = ts
    before = session._void_reply_ts
    assert ts > before
    session._confirm_void_watermark()
    sid = session._void_wm_pending_sid
    assert sid
    return sid


@pytest.fixture(autouse=True)
def _speaker_on(monkeypatch):
    monkeypatch.setattr(vo, "is_tts_enabled", lambda iid=None: True)
    monkeypatch.setattr(wv, "is_tts_active", lambda iid=None: False)


# ── 1. 旁人不吞回复（15:14:04「好啦！」事故回归锁）────────────────


def test_other_does_not_void_armed_reply():
    """other 开口抬水位 → 声纹回填 other → 此前 armed 的回复照常投出。

    事故原样：15:14:02.12 armed → 0.21s 后旁人开口 → （旧行为）整条
    stale blocked；现行为=生效水位退回，armed 早于开口的回复放行。"""
    fl = _floor_session()
    t_armed = time.time() - 1.0
    sid = _raise_at(fl, t_armed + 0.21)
    fl._void_wm_backfill(sid, {"who": "other", "score": 0.318})
    assert fl._void_reply_ts < t_armed          # 水位退回，不再压住这条回复
    assert fl.speak_floor_verdict("在的，你说", 9, t_armed) is True


def test_other_does_not_void_armed_reply_via_hub():
    """同场景走收货点（legacy 门）：两条 armed 段都不再 blocked（seq=9/10）。"""
    leg = _session()
    t_armed = time.time() - 1.0
    sid = _raise_at(leg, t_armed + 0.21)
    leg._void_wm_backfill(sid, {"who": "other"})
    sent: list = []
    leg._push_tts_send = lambda wav, text, seq=-1: sent.append(text) or True
    hub = _hub_with(leg)
    assert hub.push_tts_audio("iid-vg", b"w", "回复第九段", 9, 0.0, t_armed) is True
    assert hub.push_tts_audio("iid-vg", b"w", "回复第十段", 10, 0.0, t_armed) is True
    assert sent == ["回复第九段", "回复第十段"]


# ── 2. 本人能撤合成中的旧回复 ─────────────────────────────────────


def test_me_voids_synth_inflight_old_reply():
    """who=me 开口 → 开口前 armed、尚在合成未播的旧回复必须被撤（stale）。"""
    fl = _floor_session()
    t_armed = time.time() - 1.0
    sid = _raise_at(fl, t_armed + 0.21)
    fl._void_wm_backfill(sid, {"who": "me", "score": 0.72})
    assert fl._void_reply_ts >= t_armed + 0.21   # 本人水位照旧算数
    assert fl.speak_floor_verdict("旧回复的尾巴", 11, t_armed) is False
    assert "旧回复的尾巴" in fl._interrupted_agent_text   # _yield_tts 记账


def test_me_voids_old_reply_via_hub_legacy_exit():
    """legacy 收货出口读同一份生效水位：本人开口判死旧回复。"""
    leg = _session()
    t_armed = time.time() - 1.0
    sid = _raise_at(leg, t_armed + 0.21)
    leg._void_wm_backfill(sid, {"who": "me"})
    sent: list = []
    leg._push_tts_send = lambda wav, text, seq=-1: sent.append(text) or True
    hub = _hub_with(leg)
    assert hub.push_tts_audio("iid-vg", b"w", "旧尾巴", 12, 0.0, t_armed) is False
    assert sent == []


# ── 3. 本人 → 旁人连续开口：本人水位保留 ─────────────────────────


def test_me_then_other_keeps_me_watermark():
    """me 抬 t1、other 抬 t2 → 生效水位=t1（t1 不许被一并豁免掉）。"""
    fl = _floor_session()
    t1 = time.time() - 1.0
    sid_me = _raise_at(fl, t1)
    fl._void_wm_backfill(sid_me, {"who": "me"})
    t2 = t1 + 0.5
    sid_other = _raise_at(fl, t2)
    fl._void_wm_backfill(sid_other, {"who": "other"})
    assert fl._void_reply_ts == pytest.approx(t1)          # 生效水位退到 t1
    # t1 还压着：本人开口（t1）之前 armed 的旧回复仍被撤（t1 没被豁免掉）
    assert fl.speak_floor_verdict("本人开口前 armed 的旧回复", 13, t1 - 0.1) is False
    assert fl.speak_floor_verdict("旁人开口后才 armed 的回复", 14, t2 + 0.2) is True


def test_other_then_other_falls_back_to_remaining():
    """两条 other：第一条回填 other 之前靠 pending 算数；两条都确认后退到
    更早的剩余条目（这里=0 → 开口后才 armed 的回复放行）。"""
    fl = _floor_session()
    t1 = time.time() - 2.0
    sid1 = _raise_at(fl, t1)
    t2 = t1 + 0.3
    sid2 = _raise_at(fl, t2)
    assert fl.speak_floor_verdict("开口前 armed 的旧尾巴", 15, t1 - 0.5) is False  # pending 照旧算数
    fl._void_wm_backfill(sid1, {"who": "other"})
    assert fl.speak_floor_verdict("旧尾巴", 16, t1 - 0.5) is False  # t2 还压着
    fl._void_wm_backfill(sid2, {"who": "other"})
    assert fl._void_reply_ts == 0.0
    assert fl.speak_floor_verdict("旧尾巴", 17, t1 - 0.5) is True


# ── 4. 回填按句 ID 严格绑定（不串句不跨会话）─────────────────────


def test_backfill_binds_only_its_own_sentence():
    """句 A pending、句 B pending → 只回填句 B：句 A 仍 pending 且照旧算数。"""
    fl = _floor_session()
    t_a = time.time() - 2.0
    sid_a = _raise_at(fl, t_a)
    t_b = t_a + 0.5
    sid_b = _raise_at(fl, t_b)
    fl._void_wm_backfill(sid_b, {"who": "other"})
    entries = {e["sid"]: e for e in fl._void_wm_entries}
    assert entries[sid_a]["who"] is None        # 句 A 不被串标
    assert entries[sid_b]["who"] == "other"
    assert fl._void_reply_ts == pytest.approx(t_a)   # 生效水位退到句 A 的 t_a


def test_backfill_drops_mismatched_or_missing_sid():
    """ID 对不上（别句号/空号/别会话）直接丢弃，台账不动。"""
    fl = _floor_session()
    t1 = time.time() - 1.0
    sid = _raise_at(fl, t1)
    n_before = len(fl._void_wm_entries)
    fl._void_wm_backfill("iid-vg:0:99:123", {"who": "other"})   # 别句的号
    fl._void_wm_backfill(None, {"who": "other"})                # 没号（本句没抬水位）
    fl._void_wm_backfill(sid, None)                             # 结论本身没判出来
    e = fl._void_wm_entries[0]
    assert e["who"] is None and e["sid"] == sid
    assert len(fl._void_wm_entries) == n_before
    assert fl._void_reply_ts == pytest.approx(t1)
    other = _session()                          # 别的会话（隔离）
    other._void_wm_backfill(sid, {"who": "other"})
    assert getattr(other, "_void_wm_entries", None) is None
    assert fl._void_wm_entries[0]["who"] is None


def test_first_backfill_wins_no_overwrite():
    """一句只认一条结论：已回填过的条目后来结论不覆盖。"""
    fl = _floor_session()
    sid = _raise_at(fl, time.time() - 1.0)
    fl._void_wm_backfill(sid, {"who": ""})      # 先回来一刀没判出来
    fl._void_wm_backfill(sid, {"who": "other"})  # 迟到的另一刀不许改判
    assert fl._void_wm_entries[0]["who"] == ""


def test_tag_definite_consumes_sid_and_backfills(monkeypatch):
    """_tag_definite 一次认领：本句 definite 到达处把句号收走并回填，
    迟到结论不再落到下一句头上。"""
    s = _session()
    s._tag_def_seq = 0
    s._tag_def_result = {}
    s._current_speaker_tag = {}
    monkeypatch.setattr(s, "_tag_speaker", lambda pcm: None)   # 没音频：不真判
    sid = _raise_at(s, time.time() - 1.0)
    assert s._void_wm_pending_sid == sid
    s._tag_definite(None)
    assert s._void_wm_pending_sid is None                       # 认领即清
    assert s._void_wm_entries[0]["who"] == ""                   # 判不了照旧算数
    s._void_wm_backfill(sid, {"who": "other"})                  # 已认领：不覆盖
    assert s._void_wm_entries[0]["who"] == ""


def test_bg_tag_result_backfills_by_sid(monkeypatch):
    """后台声纹结论（_tag_def_result）按句号回填：gen 对不上也回填（句级
    事实不受段换代挡），seq 对不上不回填。"""
    s = _session()
    s._buf = _Buf()
    s._pending_speaker_tag = {}
    sid = _raise_at(s, time.time() - 1.0)
    s._tag_def_seq = 1
    s._tag_utter_gen = 0
    s._tag_def_result = {"seq": 1, "tag": {"who": "other", "score": 0.8},
                         "gen": 7, "sid": sid}                  # gen 已换代
    s._adopt_bg_tag()
    assert s._void_wm_entries[0]["who"] == "other"              # 句级回填不受 gen 挡
    assert s._void_reply_ts == 0.0
    # seq 对不上（更旧一句的结论）：不回填
    sid2 = _raise_at(s, time.time() - 0.5)
    s._tag_def_result = {"seq": 99, "tag": {"who": "me"}, "gen": 7, "sid": sid2}
    s._adopt_bg_tag()
    assert s._void_wm_entries[-1]["who"] is None


# ── 5. pending / 判不了 / 混 / 失效带照旧算数 ────────────────────


def test_pending_unknown_mixed_still_count():
    """who=待定/判不了/混 的条目一律算数（维持现行策略，只 other 除名）。"""
    fl = _floor_session()
    t = time.time() - 1.0
    for i, who in enumerate((None, "", "mixed")):
        ts = t + 0.1 * (i + 1)
        sid = _raise_at(fl, ts)
        fl._void_wm_backfill(sid, {"who": who} if who is not None else None)
        assert fl._void_reply_ts >= ts - 1e-6
        assert fl.speak_floor_verdict("旧尾巴", 18, t - 0.5) is False


# ── 6. 台账清理不丢有效水位 ──────────────────────────────────────


def test_prune_keeps_effective_watermark():
    """过期条目淘汰前先把仍算数的最大 ts 提进 floor 基线：清完水位只升不降。"""
    fl = _floor_session()
    t_old = time.time() - 400.0                 # 超过 _VOID_WM_TTL_S
    _raise_at(fl, t_old)
    t_new = time.time()                         # 新抬升触发清理
    _raise_at(fl, t_new)
    assert len(fl._void_wm_entries) == 1        # 旧条目已淘汰
    assert fl._void_wm_floor >= t_old           # 有效水位提升进基线
    assert fl._void_reply_ts >= t_new
    assert fl.speak_floor_verdict("老水位的旧尾巴", 19, t_old - 0.5) is False
    assert fl.speak_floor_verdict("新水位后的回复", 20, t_new + 0.5) is True


def test_prune_of_other_entry_moves_nothing():
    """已确认 other 的条目过期淘汰时不进 floor 基线（它本来就不算数）。"""
    fl = _floor_session()
    sid = _raise_at(fl, time.time() - 1.0)      # 新鲜条目先入账
    fl._void_wm_backfill(sid, {"who": "other"})  # 确认旁人 → 除名
    assert fl._void_reply_ts == 0.0
    fl._void_wm_entries[0]["ts"] = time.time() - 400.0   # 岁月流逝（直接拨老）
    t_new = time.time()
    _raise_at(fl, t_new)                         # 再抬一次，触发清理
    assert getattr(fl, "_void_wm_floor", 0.0) == 0.0   # other 条目淘汰不进基线
    assert len(fl._void_wm_entries) == 1
    assert fl._void_reply_ts == pytest.approx(t_new)   # 生效水位只剩新条目


# ── 7. 无人归属的抬升（floor 基线）永远算数 ──────────────────────


def test_unattributed_raises_keep_counting():
    """打字提交 note_submit / 标量赋值=无人归属抬升：落 floor，照旧判死旧回复。"""
    leg = _session()
    t_armed = time.time() - 1.0
    sent: list = []
    leg._push_tts_send = lambda wav, text, seq=-1: sent.append(text) or True
    hub = _hub_with(leg)
    leg._void_reply_ts = t_armed + 0.5          # 标量赋值（遗留写法=floor 抬升）
    assert hub.push_tts_audio("iid-vg", b"w", "旧尾巴", 21, 0.0, t_armed) is False
    leg._void_reply_ts = 1.0                    # 往低写不许把水位拉下来
    assert leg._void_reply_ts >= t_armed + 0.5
    leg.note_submit()                           # 打字提交（无人归属）
    assert hub.push_tts_audio("iid-vg", b"w", "提交前的旧尾巴", 22, 0.0, t_armed) is False
    assert sent == []


# ── 8. f9c4e6a3 语句归属门联动（门体在另一未提交批次时跳过）──────


@pytest.mark.skipif(
    not hasattr(WebVoiceSession, "_confirm_void_watermark_on_sentence"),
    reason="f9c4e6a3 语句归属门在先前未提交批次里（本 commit 未含）",
)
def test_held_back_definite_issues_no_sid_and_no_entry():
    """迟到 definite 被归属门拦下：不抬水位、不发句号、不留台账条目——
    它的声纹结论回来没有任何条目可回填（宁可 pending 算数，不许跨句认领）。"""
    s = _session()
    t_stop = time.time() - 1.0
    s._void_reply_ts = t_stop
    s._vad_speech_started_at = 0.0
    s._confirm_void_watermark_on_sentence(
        "醉小满现在啥情况", source="queue", queue_took=False)
    assert s._void_reply_ts == t_stop
    assert getattr(s, "_void_wm_entries", None) is None
    assert getattr(s, "_void_wm_pending_sid", None) is None
