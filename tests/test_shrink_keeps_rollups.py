"""批5 降级保留卷行摘要行为锁（tests/test_shrink_keeps_rollups.py）。

2026-12-08 zhp：活会话的历史段必然无叙事（consolidation 只在 session end
生成）。多轮苏醒场景下，旧降级（首尾各 2 条）把 CMP 卷行摘要也扔掉——
长中段工作的可追溯性归零。新降级 = 卷行对全保留 + 段首尾各 2 条（保序）。
"""

from __future__ import annotations

import json

import pytest


def _agent(threshold: int = 1000):
    from infrastructure.ai.agent import AIAgent

    agent = AIAgent.__new__(AIAgent)
    agent._get_compression_threshold = lambda: threshold
    agent.session_id = "sess-a"
    return agent


def _round(seg: int, i: int, content_len: int = 400):
    """一轮真实调用（call_- 前缀 = real，带段号）。"""
    return [
        {"role": "assistant", "content": None, "segment_index": seg,
         "tool_calls": [{"id": f"call_-{seg}{i:02d}", "type": "function",
                         "function": {"name": "execute_code",
                                      "arguments": json.dumps({"code": "print(1)"})}}]},
        {"role": "tool", "tool_call_id": f"call_-{seg}{i:02d}", "segment_index": seg,
         "name": "execute_code", "content": f"r{seg}{i} " + "y" * content_len},
    ]


def _rollup_pair(seg: int, seq: int):
    tid = f"cmp_rollup_{seq:04d}"
    return [
        {"role": "assistant", "content": None, "segment_index": seg,
         "tool_calls": [{"id": tid, "type": "function",
                         "function": {"name": "tool_history_rollup", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": tid, "segment_index": seg,
         "name": "tool_history_rollup", "content": f"[远端工具明细已卷收] 第{seq}段账"},
    ]


def test_shrink_keeps_rollups_and_boundaries():
    """无叙事降级：卷行对全保留 + 首尾 2 条，指针行收缩掉，保序。"""
    agent = _agent()
    seg = []
    seg.extend(_round(1, 1))
    seg.extend(_rollup_pair(1, 1))          # 段内卷行（CMP 远端激省产物）
    seg.extend(_round(1, 2))
    seg.append({"role": "tool", "tool_call_id": "call_-103", "segment_index": 1,
                "name": "terminal", "content": "{CMP} name=terminal id=call_-103"})
    seg.extend(_round(1, 4))

    out = agent._shrink_segment(seg)
    tids = [m.get("tool_call_id") for m in out if m.get("role") == "tool"]
    assert "cmp_rollup_0001" in tids, "卷行对保留"
    assert tids[0] == "call_-101" and tids[-1] == "call_-104", "首尾真身保留"
    assert "call_-103" not in tids, "指针行收缩掉"
    # 保序
    idxs = [seg.index(next(m for m in out if m.get("tool_call_id") == t)) for t in tids if t]
    assert idxs == sorted(idxs), "输出保持段内时间序"


def test_short_segment_unchanged():
    """段 ≤4 行 → 原样返回（不含卷行的既有行为不变）。"""
    agent = _agent()
    seg = _round(1, 1) + _round(1, 2)
    assert agent._shrink_segment(seg) == seg


def test_multi_wake_active_session_middle_long_keeps_rollups():
    """端到端：活会话多苏醒（无叙事），长中段降级后卷行摘要仍在场上。"""
    agent = _agent()
    agent._load_narrative_for_segment = lambda seg, segment_index=None: None
    msgs = [{"role": "system", "content": "s"}]
    # wake 1（历史段）：8 轮真身 + 2 个卷行对（模拟 CMP 远端激省后的形态）
    for i in range(8):
        msgs.extend(_round(1, i))
    msgs.extend(_rollup_pair(1, 1))
    msgs.extend(_rollup_pair(1, 2))
    # wake 2（当前段，短）：1 轮
    msgs.extend(_round(2, 1))

    out = agent._maybe_compress_messages(msgs)
    text = "".join(str(m.get("content") or "") for m in out)
    assert "[远端工具明细已卷收] 第1段账" in text, "历史长中段的卷行摘要不归零"
    assert "[远端工具明细已卷收] 第2段账" in text
    assert any(m.get("segment_index") == 2 for m in out), "当前段不折"


def test_pointer_row_keeps_segment_index():
    """CMP 指针化不丢段号：重建行透传 segment_index（多苏醒行段归属）。"""
    agent = _agent()
    agent._get_tool_history_depth = lambda: 2
    agent._get_tool_mid_depth = lambda: 4
    agent._get_tool_compact_min_chars = lambda: 100
    msgs = []
    for i in range(8):
        msgs.extend(_round(1, i))
    out = agent._compact_old_tool_messages(msgs)
    ptrs = [m for m in out if str(m.get("content") or "").startswith("{CMP}")]
    assert ptrs, "中段应有指针行"
    assert all(m.get("segment_index") == 1 for m in ptrs), "指针行透传段号"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
