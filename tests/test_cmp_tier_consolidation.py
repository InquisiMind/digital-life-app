"""CMP 梯度分层三档行为锁（tests/test_cmp_tier_consolidation.py）。

2026-12-08 zhp 批4：价值密度收口——不一刀切，按距现在轮数分三档：
  近端 ≤10 轮   全量（args 全文 + 结果真身）
  中段 11~20 轮  结果指针 + args 摘要（Layer 1/2 现状）
  远端 >20 轮   指针海卷行（Layer 4 伪对）+ 历史 sys 注入过期标记（Layer 3）
est 口径补 args（tool_calls 线格式真实进 payload，旧口径漏计）。
"""

from __future__ import annotations

import json

import pytest


def _agent(full=10, mid=20, min_chars=100):
    from infrastructure.ai.agent import AIAgent

    agent = AIAgent.__new__(AIAgent)
    agent._get_tool_history_depth = lambda: full
    agent._get_tool_mid_depth = lambda: mid
    agent._get_tool_compact_min_chars = lambda: min_chars
    return agent


def _round(i: int, content_len: int = 300) -> list[dict]:
    """一轮真实调用：assistant 调用行 + 结果行（call_- 前缀 = real）。"""
    args = json.dumps({"code": f"print({i})\n" + "x" * 200, "timeout": 30},
                      ensure_ascii=False)
    return [
        {"role": "assistant", "content": None,
         "tool_calls": [{"id": f"call_-{i:03d}", "type": "function",
                         "function": {"name": "execute_code", "arguments": args}}]},
        {"role": "tool", "tool_call_id": f"call_-{i:03d}",
         "name": "execute_code", "content": f"结果{i} " + "y" * content_len},
    ]


def _sys_pair(i: int, content_len: int = 900):
    return [
        {"role": "assistant", "content": None,
         "tool_calls": [{"id": f"sys_{i}", "type": "function",
                         "function": {"name": "schedule",
                                      "arguments": json.dumps({"content": "日程" * content_len})}}]},
        {"role": "tool", "tool_call_id": f"sys_{i}",
         "name": "schedule", "content": "日程块 " + "z" * content_len},
    ]


# ── 三档梯度 ─────────────────────────────────────────────────────────

def test_three_tier_ladder():
    """30 轮：近端 10 全量、中段 10 指针、远端 10 卷行。"""
    agent = _agent()
    msgs = []
    for i in range(30):
        msgs.extend(_round(i))
    out = agent._compact_old_tool_messages(msgs)

    tools = [m for m in out if m.get("role") == "tool"]
    by_id = {m["tool_call_id"]: m for m in tools if "tool_call_id" in m}
    # 近端（recency 1~10 = call_-020..029 里的最后 10 个）全量
    for i in range(20, 30):
        c = str(by_id[f"call_-{i:03d}"]["content"])
        assert c.startswith(f"结果{i} "), "近端真身保留"
    # 中段（recency 11~20）指针
    for i in range(10, 20):
        assert str(by_id[f"call_-{i:03d}"]["content"]).startswith("{CMP}"), "中段指针"
    # 远端（recency 21~30）被卷行：原 10 行消失
    for i in range(0, 10):
        assert f"call_-{i:03d}" not in by_id, "远端指针行被卷收"

    rollups = [m for m in out if m.get("name") == "tool_history_rollup"]
    assert len(rollups) == 1, "远端连片卷成一个伪对"
    c = rollups[0]["content"]
    assert "execute_code×10" in c and "cmp_rollup" not in c
    assert "recall_tool_result(call_-009)" in c, "最近三例 id 可召回"
    # 远端 assistant 行也一并卷走
    far_callers = [m for m in out if m.get("role") == "assistant"
                   and any(str(tc.get("id")) == "call_-000" for tc in (m.get("tool_calls") or []))]
    assert not far_callers, "远端调用行不残留"


def test_run_broken_by_real_text_not_consolidated():
    """连片被真实文本打断 → 分段各自卷；带正文 assistant 行不入卷。"""
    agent = _agent(full=2, mid=4)
    msgs = []
    for i in range(12):
        msgs.extend(_round(i))
        if i == 5:
            msgs.append({"role": "user", "content": "真实人类插话"})  # 打断
    out = agent._compact_old_tool_messages(msgs)
    rollups = [m for m in out if m.get("name") == "tool_history_rollup"]
    assert len(rollups) == 1, "插话打断 → 足量连片（前 6 对）卷收"
    # 打断后的尾片仅 2 对 < _ROLLUP_MIN_RUN → 保持指针不卷（防微卷行）
    assert sum(1 for m in out if str(m.get("content") or "").startswith("{CMP}")) >= 2, "小片保指针"


def test_small_run_not_consolidated():
    """远端连片不足 _ROLLUP_MIN_RUN → 保持指针行原样（避免微卷行）。"""
    agent = _agent(full=2, mid=4)
    msgs = []
    for i in range(6):           # 远端仅 recency 5,6 两条
        msgs.extend(_round(i))
    out = agent._compact_old_tool_messages(msgs)
    rollups = [m for m in out if m.get("name") == "tool_history_rollup"]
    assert not rollups, "不足最小连片不卷"
    assert sum(1 for m in out if str(m.get("content") or "").startswith("{CMP}")) >= 2


# ── Layer 3：历史 sys 注入过期标记 ────────────────────────────────────

def test_old_sys_injection_marked_recent_kept():
    """远端超长 sys 注入 → 过期标记；近端 sys 注入原样。"""
    agent = _agent(full=2, mid=4)
    msgs = []
    msgs.extend(_sys_pair(0, content_len=900))   # 远端大注入
    for i in range(6):
        msgs.extend(_round(i))
    msgs.extend(_sys_pair(9, content_len=900))   # 近端注入（recency 1）
    out = agent._compact_old_tool_messages(msgs)
    by_id = {m.get("tool_call_id"): m for m in out if m.get("role") == "tool"}
    old = str(by_id["sys_0"]["content"])
    new = str(by_id["sys_9"]["content"])
    assert old.startswith("[历史唤醒环境注入已过期省略"), "远端标过期（含原文字数）"
    assert new.startswith("日程块 "), "近端注入原样"


def test_small_sys_injection_not_marked():
    """远端 sys 注入不超 _SYS_INJECT_KEEP_CHARS → 不动。"""
    agent = _agent(full=2, mid=4)
    msgs = _sys_pair(0, content_len=50)          # 短注入
    for i in range(8):
        msgs.extend(_round(i))
    out = agent._compact_old_tool_messages(msgs)
    by_id = {m.get("tool_call_id"): m for m in out if m.get("role") == "tool"}
    assert str(by_id["sys_0"]["content"]).startswith("日程块 "), "短注入保留"


# ── est 口径 ─────────────────────────────────────────────────────────

def test_est_tokens_includes_tool_call_args():
    """est 含 args：tool_calls 线格式真实进 payload，漏计会让预算虚低。"""
    agent = _agent()
    plain = [{"role": "user", "content": "x" * 1800}]
    with_args = [{"role": "assistant", "content": None,
                  "tool_calls": [{"id": "call_-1", "type": "function",
                                  "function": {"name": "execute_code",
                                               "arguments": "c" * 1800}}]}]
    base = agent._est_tokens(plain)
    assert agent._est_tokens(with_args) >= base, "args 计入 est"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
