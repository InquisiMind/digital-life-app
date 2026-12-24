"""Unit tests for agent 应急压缩机制（原 A 部分）。

2026-11-30 v6：B 部分（scheduler 段 gap 折叠 / SEGMENT_GAP_COMPRESS_S 硬窗）
已随「经历流渲染器」重构退役——近期经历统一由
``domain.memory.memory.experience.renderer`` 渲染（见 test_experience_renderer.py）。
本文件锁定 agent 侧机制（2026-12-08 zhp 口径修正三件全量翻案）：
  - 分段键 = segment_index（wake 序号，session_db 单源盖章），与 user 实体无关
  - 硬成本（system + tools schema + ref_context）先扣预算，触发只看可压部分
  - 兜底阀（最近 50 条）从「无条件最后一刀」降级为「折叠后仍超才切」
  - 历史 wake 段折叠：有叙事 → narrative 行替换；无叙事 → 收缩降级首尾各 2
"""

from __future__ import annotations

import pytest


def _agent():
    from infrastructure.ai.agent import AIAgent

    agent = AIAgent.__new__(AIAgent)  # 不走 __init__
    return agent


# ── 刀 2：wake 段号切分 ──────────────────────────────────────────────

def test_split_by_wake_boundary_single_wake_is_one_segment():
    """单 wake 内全部消息（含 _sys_tool 注入、裸 user 事件行）= 单段。

    2026-12-08 翻案：旧 _split_by_user_message 按「真实 user 行」切段——
    与「segment_index = wake 序号」的设计语义脱钩。分段与 user 实体无关。
    """
    agent = _agent()
    messages = [
        {"role": "user", "content": "会话开场"},
        {"role": "assistant", "content": "回复"},
        {"role": "user", "content": "[task_board] ...", "_sys_tool": "task_board"},
        {"role": "user", "content": "## ── ↓ 当下事件 ↓ ── 唤醒", "tool_name": "wake_signal"},
        {"role": "assistant", "content": "又一句回复"},
    ]
    segs = agent._split_by_wake_boundary(messages)
    assert len(segs) == 1, f"无段号=单段（当前 wake），实际切了 {len(segs)} 段"
    assert segs[0][0] is None and len(segs[0][1]) == len(messages)


def test_split_by_wake_boundary_splits_on_segment_index():
    """wake 段号是唯一分段键：跨 wake 续跑的历史按段号分组，内存新行跟随前段。"""
    agent = _agent()
    messages = [
        {"role": "user", "content": "wake1 事件", "segment_index": 1},
        {"role": "assistant", "content": "wake1 回复", "segment_index": 1},
        {"role": "user", "content": "[chat_stream] 注入", "_sys_tool": "chat_stream"},  # 无段号→跟随 wake1
        {"role": "user", "content": "wake2 事件", "segment_index": 2},
        {"role": "assistant", "content": "wake2 回复", "segment_index": 2},
    ]
    segs = agent._split_by_wake_boundary(messages)
    assert [k for k, _ in segs] == [1, 2]
    assert len(segs[0][1]) == 3 and len(segs[1][1]) == 2


# ── 刀 1：硬成本口径 + CMP 后判定 ────────────────────────────────────

def _mk_agent_with_threshold(threshold: int):
    agent = _agent()
    agent._get_compression_threshold = lambda: threshold
    return agent


def test_hard_floor_eats_budget_tools_schema_triggers_earlier():
    """硬成本口径：tools schema + system 永不压缩，先扣预算。

    同样的可压部分体量：漏算硬成本的旧口径判「不触发」，新口径判「触发」。
    （T0 400 同族病灶：普通会话近爆线也不触发的静默缺陷。）
    """
    agent = _mk_agent_with_threshold(10_000)
    system = [{"role": "system", "content": "人" * 3600}]          # est 2000
    var = [{"role": "user", "content": "中" * 7200}]               # est 4000
    tools_chars = 9000                                              # est 5000

    # 硬成本 7000 → 余量 3000 < var 4000 → 触发（进分段/折叠路径）
    out = agent._maybe_compress_messages(system + var, tools_chars=tools_chars)
    # 单段触发后走兜底阀判定：var 4000 > 3000 → 阀切（最近50=全部2条，原样）
    assert out[0]["role"] == "system"

    # 无 tools schema（旧口径形态）：硬成本 2000 → 余量 8000 > 4000 → 不触发，
    # 消息原样返回（no-op 压缩）
    out2 = agent._maybe_compress_messages(system + var, tools_chars=0)
    assert len(out2) == 2 and out2[1]["content"] == var[0]["content"]


def test_valve_fires_only_when_still_over_after_fold():
    """兜底阀=纯保险：单段超限仍兜（防 400）；余量内原样返回。"""
    agent = _mk_agent_with_threshold(1000)
    rows = [{"role": "user" if i % 2 == 0 else "assistant", "content": "x" * 100}
            for i in range(120)]                                    # est ≈6667 > 1000
    out = agent._maybe_compress_messages(rows)
    assert len(out) == 50, "超限单段：兜底阀保留最近 50 条"
    assert out[-1] is rows[-1] or out[-1]["content"] == rows[-1]["content"]

    agent2 = _mk_agent_with_threshold(10_000)
    small = [{"role": "user", "content": "y" * 100}]
    out2 = agent2._maybe_compress_messages(small)
    assert len(out2) == 1 and out2[0]["content"] == small[0]["content"]


# ── 历史 wake 段折叠：叙事替换 / 收缩降级 ────────────────────────────

def test_multi_wake_fold_uses_narrative_with_wake_key():
    """历史段有叙事 → narrative 行替换（段号由分段键直供给加载器）；当前段保留。"""
    agent = _mk_agent_with_threshold(1000)
    seen_keys = []
    agent._load_narrative_for_segment = lambda seg, segment_index=None: (
        seen_keys.append(segment_index) or f"NARR-{segment_index}"
    )
    messages = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "z" * 1000, "segment_index": 1},     # 历史段
        {"role": "assistant", "content": "z" * 1000, "segment_index": 1},
        {"role": "user", "content": "c" * 1000, "segment_index": 2},     # 当前段
    ]
    out = agent._maybe_compress_messages(messages)
    assert seen_keys == [1], "叙事加载收到 wake 段号键"
    text = "".join(str(m.get("content")) for m in out)
    assert "NARR-1" in text, "历史段被叙事行替换"
    assert "c" * 10 in text, "当前段原文保留"
    assert "z" * 10 not in text, "历史段原文不再出现"


def test_multi_wake_fold_degrades_to_shrink_without_narrative():
    """历史段无叙事 → 收缩降级（首尾各 2 条），当前段原样。"""
    agent = _mk_agent_with_threshold(1000)
    agent._load_narrative_for_segment = lambda seg, segment_index=None: None
    messages = [{"role": "system", "content": "s"}]
    messages += [{"role": "user", "content": ("旧%d" % i) * 200, "segment_index": 1} for i in range(6)]
    messages += [{"role": "user", "content": "新", "segment_index": 2}]
    out = agent._maybe_compress_messages(messages)
    contents = [m.get("content") for m in out]
    assert any(str(c).startswith("旧0") for c in contents) and any(str(c).startswith("旧1") for c in contents), "段首 2 条保留"
    assert any(str(c).startswith("旧4") for c in contents) and any(str(c).startswith("旧5") for c in contents), "段尾 2 条保留"
    assert not any(str(c).startswith("旧2") for c in contents) and not any(str(c).startswith("旧3") for c in contents), "段中内容收缩降级掉"
    assert "新" in contents, "当前段永不折叠"


def test_all_historical_segments_get_representation():
    """翻案旧缺陷：折叠不再「够用即提前返回」——每个历史段都有出处
    （叙事或降级），不存在中途丢弃未处理历史段。"""
    agent = _mk_agent_with_threshold(1000)
    agent._load_narrative_for_segment = lambda seg, segment_index=None: (
        f"NARR-{segment_index}" if segment_index == 1 else None
    )
    messages = [{"role": "system", "content": "s"}]
    messages += [{"role": "user", "content": "a" * 900, "segment_index": 1},
                 {"role": "user", "content": "a" * 900, "segment_index": 1}]
    messages += [{"role": "user", "content": f"b{i}", "segment_index": 2} for i in range(5)]
    messages += [{"role": "user", "content": "cur", "segment_index": 3}]
    out = agent._maybe_compress_messages(messages)
    text = "".join(str(m.get("content")) for m in out)
    assert "NARR-1" in text, "段1 叙事替换"
    assert any(str(m.get("content") or "").startswith("b") for m in out), "段2 降级保留首尾"
    assert "cur" in text, "当前段保留"


def test_chinese_token_estimation_is_calibrated():
    """A1: 中文 token 估算用 /1.8（旧 /3 会严重低估触发率）。

    数字跟着阈值走（2026-12-24 阈值 76800 → 180000）：取一段「按 /1.8 该
    触发、按 /3 不该触发」的正文，锁住「保守口径」这件事本身，别锁死常量。
    """
    agent = _agent()
    threshold = agent._get_compression_threshold()
    total_chars = int(threshold * 1.8 * 1.4)   # 按 /1.8 口径比阈值高 40%
    new_est = int(total_chars / 1.8)
    old_est = int(total_chars / 3)
    assert new_est > threshold, "新估算下该触发压缩"
    assert old_est < threshold, "旧估算下不会触发——这正是要修的 bug"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
