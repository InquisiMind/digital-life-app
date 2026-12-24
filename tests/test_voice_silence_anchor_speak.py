"""自动静默锚补「产出」环（2026-12-15 zhp 拍板通用改）。

事实（12-14 晚实案引出的第二场景）：模型反复插话被让位/扣住/作废的段从没
走到「声音真实下发」口，自动静默锚（_last_agent_spoke_at）死掉——模型明明
在不停说话却被 90s 判静默踢待机，zhp「我说一半他断了」。

通用改法：静默锚的语义从「话从扬声器出去了」扩成「模型把话送进了语音管线」
——speak() 入队是所有语音段产出的单一咽喉（本地入队/worker→master 转交/
resume 全经此，经既有链路锚点 note_turn_anchor("speak") 打进会话），在此刷
新锚=插话失败也算「他在说话」。只前进不回退（播完点的未来估计值不覆盖）；
env VOICE_SILENCE_ANCHOR_SPEAK=off 回退=现状。
"""
import time

from infrastructure.perception.web_voice import WebVoiceSession


class _Stub:
    """只挂 note_turn_anchor 的最小桩（真会话构造重；该方法只用三个属性）。"""

    def __init__(self, anchor: float = 0.0):
        self._turn_timing = None
        self._last_agent_spoke_at = anchor
        self.instance_id = "iid-x"


def _make(anchor: float = 0.0):
    s = _Stub(anchor)
    s.note_turn_anchor = WebVoiceSession.note_turn_anchor.__get__(s)
    return s


def test_speak_entry_refreshes_silence_anchor():
    """speak 产出即刷新静默锚（插话失败也刷——段产出了，只是没播出去）。"""
    s = _make(anchor=0.0)
    before = time.time()
    s.note_turn_anchor("speak")
    assert s._last_agent_spoke_at >= before        # 锚动了


def test_other_anchor_keys_do_not_refresh():
    """synth 等其他锚点键不刷静默锚（只有 speak=模型把话送进管线才算说话）。"""
    s = _make(anchor=0.0)
    s.note_turn_anchor("synth")
    assert s._last_agent_spoke_at == 0.0


def test_future_play_end_not_regressed():
    """只前进：播完点的未来估计值（note_agent_voice_play_end 允许 est 为
    未来时刻）不被 speak 产出时刻覆盖。"""
    future = time.time() + 600.0
    s = _make(anchor=future)
    s.note_turn_anchor("speak")
    assert s._last_agent_spoke_at == future        # 未来值保持，锚没后退


def test_env_off_falls_back(monkeypatch):
    """VOICE_SILENCE_ANCHOR_SPEAK=off：回退现状（锚不动）。"""
    monkeypatch.setenv("VOICE_SILENCE_ANCHOR_SPEAK", "off")
    s = _make(anchor=0.0)
    s.note_turn_anchor("speak")
    assert s._last_agent_spoke_at == 0.0


def test_turn_timing_recording_intact(monkeypatch):
    """既有链路计时行为不受影响（speak 首次入表、重复不覆盖）。"""
    monkeypatch.delenv("VOICE_SILENCE_ANCHOR_SPEAK", raising=False)
    s = _make()
    s._turn_timing = {}
    s.note_turn_anchor("speak")
    first = s._turn_timing["speak"]
    s.note_turn_anchor("speak")
    assert s._turn_timing["speak"] == first        # 一轮只记第一次
