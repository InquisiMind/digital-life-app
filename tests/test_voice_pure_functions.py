"""语音栈重构 B2 搬出来的纯函数与降噪门的直接单测（2026-12-06）。

这些逻辑原先是会话类的内联代码，只有会话级测试间接覆盖；搬成独立函数/类后
在这里直接锁行为——数值边界、坐标换算、汇总编排、分块剥离的状态推进。
搬迁是零逻辑变化：这里的期望值全部取自搬迁前的实现。
"""
from __future__ import annotations

import time
import types

import pytest

from infrastructure.perception.voice import ns, silent, stream
from infrastructure.perception.voice.ns import DenoiseGate


# ── stream：云端流的纯算术 ─────────────────────────────────────────────────

@pytest.mark.parametrize("lazy,absent,cap", [
    (True, True, 96000),      # 懒流且流缺位：放大到 3s，保住重开握手期的句首
    (True, False, 12800),
    (False, True, 12800),
    (False, False, 12800),
])
def test_preroll_cap(lazy, absent, cap):
    assert stream.preroll_cap(lazy=lazy, stream_absent=absent) == cap


def test_replay_start_normal():
    """起点 = 人声锚 - 1.2s 余量；水位 = 已消费水位（环淘汰量未被扣时）。"""
    start, hi = stream.replay_start(108000, 38400, 0, 5000)
    assert (start, hi) == (108000 - 38400, 5000)


def test_replay_start_clamps_when_anchor_near_ring_start():
    """环已淘汰锚点前内容：起点归 0，整环尽力回放。"""
    assert stream.replay_start(100, 38400, 0, 5000) == (0, 5000)


def test_replay_start_accounts_for_dropped_bytes():
    """锚与水位都在环的绝对坐标上，换算到环内偏移要扣掉已淘汰量。"""
    start, hi = stream.replay_start(100000, 38400, 20000, 70000)
    assert start == 100000 - 38400 - 20000
    assert hi == 70000 - 20000


def test_frame_dbfs():
    assert stream.frame_dbfs(b"") == -100.0                       # 空帧
    assert stream.frame_dbfs(b"\x00" * 320) == -120.0             # 数字静音：20·log10(1e-6)
    assert abs(stream.frame_dbfs(b"\xff\x7f" * 160)) < 1e-3       # 满幅（32767）≈ 0 dBFS


# ── silent：静默期策略 ─────────────────────────────────────────────────────

def _stamp(ts: float) -> str:
    return time.strftime("[%H:%M]", time.localtime(ts))


def test_split_entries_recent_vs_background():
    now = 1000.0
    bg, recent = silent.split_entries([(0.0, "a"), (900.0, "b"), (999.0, "c")], now, 3.0)
    assert bg == [(0.0, "a"), (900.0, "b")] and recent == [(999.0, "c")]
    assert silent.split_entries([], now) == ([], [])
    # 间隔恰等于 gap 仍算连续
    bg, recent = silent.split_entries([(997.0, "x"), (1000.0, "y")], now, 3.0)
    assert bg == [] and recent == [(997.0, "x"), (1000.0, "y")]


def test_norm_text_strips_speaker_prefix_and_punctuation():
    assert silent.norm_text("李明：今天天气不错。") == "今天天气不错"
    assert silent.norm_text("未知说话人：好，好") == "好好"
    assert silent.norm_text("没有前缀的一句话！") == "没有前缀的一句话"


def test_is_trigger_dup_tail_rules():
    assert silent.is_trigger_dup("未知说话人：小满？", "李明：小满") is True
    assert silent.is_trigger_dup("李明：帮我看看", "李明：小满") is False
    # 短碎片只认全等——防误吞"帮我"这类真背景短句
    assert silent.is_trigger_dup("帮我", "李明：帮我看看日程") is False
    assert silent.is_trigger_dup("", "李明：小满") is False


def test_compose_wake_summary_four_parts():
    """四分规格（2026-11-07 zhp）：①省略提示（无省略则无）②背景 ③近期 ④触发句。"""
    now = 1_700_000_000.0
    entries = [
        (now - 300, "李明：背景一"), (now - 240, "李明：背景二"),
        (now - 2.0, "李明：刚说的第一句"), (now - 0.5, "李明：刚说的第二句"),
    ]
    w = silent.compose_wake_summary(entries, "李明：小满？", now,
                                    recent_gap_s=3.0, summary_max=1000)
    assert w.background == [_stamp(now - 300) + " 李明：背景一", _stamp(now - 240) + " 李明：背景二"]
    assert w.recent == [_stamp(now - 2.0) + " 李明：刚说的第一句",
                        _stamp(now - 0.5) + " 李明：刚说的第二句"]
    assert w.head == ""
    lines = w.text.split("\n")
    assert lines[0].startswith("（你刚从静默期返回——")
    assert lines[1] == "[背景]" and lines[2:4] == w.background
    assert lines[4] == "[当前情况]" and lines[5:7] == w.recent
    assert lines[7] == f"[{time.strftime('%H:%M', time.localtime(now))}] 李明：小满？（←触发句）"
    assert len(lines) == 8, "无省略时没有省略提示，也没有结尾的查看提示"


def test_compose_wake_summary_omits_earliest_background():
    """背景正文超上限：省略只作用于背景，留最近的几条，头部标总条数。"""
    now = 1_700_000_000.0
    entries = [(now - 600 + k, f"李明：第{k}句背景内容") for k in range(10)]
    w = silent.compose_wake_summary(entries, "李明：小满", now,
                                    recent_gap_s=3.0, summary_max=60)
    assert w.head.startswith("……更早内容已省略（本次共 10 条，调 get_silent_log 查看全部）")
    stamped = [_stamp(ts) + " " + t for ts, t in entries[:10]]
    assert 0 < len(w.background) < 10
    assert w.background == stamped[-len(w.background):], "留的是最近的几条"
    assert w.recent == []
    lines = w.text.split("\n")
    assert lines[1] == "[背景]" and lines[2] == w.head
    assert lines[-1] == "（以上是静默期全部收集，可调 get_silent_log 查看更多/全部）"
    assert any(line.endswith("李明：小满（←触发句）") for line in lines), "触发句永不被省略"


def test_auto_silence_due_uses_latest_of_three_anchors():
    """基准=模型开口锚、零活动纪元、本轮对话起点三者取晚；恰好到阈值即成立。"""
    kw = dict(last_agent_spoke_at=100.0, voice_epoch_at=50.0, dialogue_entered_at=80.0,
              threshold_s=180.0)
    assert silent.auto_silence_due(now=279.9, **kw) is False
    assert silent.auto_silence_due(now=280.0, **kw) is True        # 100 + 180
    # 任一锚变新都会续窗：本轮对话起点 1s 前刷新 → 再给整整一个阈值窗
    fresh = {**kw, "dialogue_entered_at": 279.0}
    assert silent.auto_silence_due(now=280.0, **fresh) is False
    assert silent.auto_silence_due(now=458.9, **fresh) is False
    assert silent.auto_silence_due(now=459.0, **fresh) is True      # 279 + 180


def test_auto_silence_due_member_speech_extends_window():
    """声纹在管「是谁」：认出注册成员说话的时刻也进基准（2026-12-24 zhp）；不传同 11-14。"""
    kw = dict(last_agent_spoke_at=100.0, voice_epoch_at=50.0, dialogue_entered_at=80.0,
              threshold_s=180.0)
    assert silent.auto_silence_due(now=280.0, **kw) is True                    # 不传：100 + 180 到点
    assert silent.auto_silence_due(now=280.0, member_spoke_at=None, **kw) is True
    assert silent.auto_silence_due(now=280.0, member_spoke_at=270.0, **kw) is False   # 10s 前认出注册成员
    assert silent.auto_silence_due(now=449.9, member_spoke_at=270.0, **kw) is False
    assert silent.auto_silence_due(now=450.0, member_spoke_at=270.0, **kw) is True   # 270 + 180
    # 比模型开口还早的认领不拉短窗口
    assert silent.auto_silence_due(now=279.9, member_spoke_at=60.0, **kw) is False


def test_dialog_warm_window():
    kw = dict(last_agent_spoke_at=100.0, last_fast_lane_at=0.0, warm_s=8.0)
    assert silent.dialog_warm(now=108.0, **kw) is True
    assert silent.dialog_warm(now=108.1, **kw) is False
    assert silent.dialog_warm(now=104.0, **{**kw, "last_fast_lane_at": 100.0, "last_agent_spoke_at": 0.0}) is True
    assert silent.dialog_warm(now=104.0, **{**kw, "last_agent_spoke_at": 0.0}) is False, "两个锚都没有=恒冷"


# ── ns：降噪剥离门 ─────────────────────────────────────────────────────────

class _Den:
    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list[tuple[int, int]] = []
        self.fail = fail

    def run(self, samples, sample_rate):
        if self.fail:
            raise RuntimeError("denoiser boom")
        self.calls.append((len(samples), sample_rate))
        return types.SimpleNamespace(samples=samples)


class _Vad:
    def __init__(self, result) -> None:
        self.result = result
        self.fed: list[int] = []

    def feed(self, pcm):
        self.fed.append(len(pcm))
        return self.result


def test_denoise_gate_block_rhythm():
    """判据每 0.25s（8000 字节）刷新一次；块没满沿用上次判定。"""
    den, vad = _Den(), _Vad(True)
    gate = DenoiseGate(den, vad)
    assert gate.available is True
    assert gate.feed(b"\x00" * 4000) is False, "首块未满：上次判定的初值 False"
    assert den.calls == [] and vad.fed == []
    assert gate.feed(b"\x00" * 4000) is True
    assert den.calls == [(4000, 16000)] and vad.fed == [8000], "满一块才剥离+过 VAD"
    assert gate.feed(b"\x00" * 4000) is True, "下一块未满：沿用上次判定 True"
    assert len(gate._block) == 4000


def test_denoise_gate_carries_partial_block():
    den, vad = _Den(), _Vad(False)
    gate = DenoiseGate(den, vad)
    gate.feed(b"\x00" * 6000)
    gate.feed(b"\x00" * 6000)
    assert den.calls == [(4000, 16000)], "跨两次喂音凑满一块，只处理一块"
    assert len(gate._block) == 4000, "多出来的留到下一块"


def test_denoise_gate_denfailure_feeds_raw_block():
    """单块剥离失败退回原块，不判死。"""
    den, vad = _Den(fail=True), _Vad(False)
    gate = DenoiseGate(den, vad)
    assert gate.feed(b"\x01\x00" * 4000) is False
    assert vad.fed == [8000], "VAD 拿到的是原块"


def test_denoise_gate_without_denoiser_or_vad():
    assert DenoiseGate(None, _Vad(True)).available is False
    assert DenoiseGate(None, _Vad(True)).feed(b"\x00" * 8000) is None, "剥离器缺失 → None，调用方退回原始判据"
    assert DenoiseGate(_Den(), None).feed(b"\x00" * 8000) is None, "第二 VAD 缺席同样 None"


def test_init_denoiser_without_model_returns_none(monkeypatch, tmp_path):
    """模型没装：返回 None 并记一条告警（不抛）——调用方按"剥离器缺失"工作。"""
    import infrastructure.config as cfg

    monkeypatch.setattr(cfg, "get_project_root", lambda: tmp_path)
    assert ns.init_denoiser() is None


def test_block_size_matches_comment():
    assert ns.BLOCK_B == 16000 * 2 // 4, "0.25s @16k/16bit"
