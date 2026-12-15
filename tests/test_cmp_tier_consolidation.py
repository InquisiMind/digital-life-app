"""CMP 梯度分层三档行为锁（tests/test_cmp_tier_consolidation.py）。

2026-12-08 zhp 批4：价值密度收口——不一刀切，按距现在轮数分三档：
  近端 ≤10 轮   全量（args 全文 + 结果真身）
  中段 11~20 轮  结果指针 + args 摘要（Layer 1/2 现状）
  远端 >20 轮   指针海卷行（Layer 4 伪对）
2026-12-11 zhp：远端「sys 注入过期标记」（旧 Layer 3）整体退役——slow_ctx
自 R1 起不落库，那批"旧注入"实际是本轮唯一一份工作面板，按轮数标记过期
等于打掉待办面板/近期经历/社交关系（wake 3307 实测：第 21 轮起 4 块全变
墓碑，DB 无原文、recall_tool_result 也取不回）。sys 注入永不压缩/省略；
它们按 wake 重新注入更新，而不是就地改写。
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


# ── sys 环境注入：永不压缩/省略（旧 Layer 3 已退役）────────────────────

def test_sys_injection_survives_far_zone():
    """远端深处（100 轮）的 sys 注入也必须原样保留。

    旧行为是"远端超 600 字标过期"——实测 wake 3307 第 21 轮就把本轮
    my_context/experience_stream/social_context/skill_index 全变成墓碑，
    且这几块不落库、recall_tool_result 取不回（真丢失）。
    """
    agent = _agent(full=2, mid=4)
    msgs = []
    msgs.extend(_sys_pair(0, content_len=5000))  # 巨石面板，放在最远端
    for i in range(100):
        msgs.extend(_round(i))
    out = agent._compact_old_tool_messages(msgs)
    by_id = {m.get("tool_call_id"): m for m in out if m.get("role") == "tool"}
    assert str(by_id["sys_0"]["content"]).startswith("日程块 "), "sys 注入不得被省略"
    assert len(str(by_id["sys_0"]["content"])) > 5000, "原文一字不少"


def test_sys_injection_not_tombstoned_short_or_long():
    """长短 sys 注入一视同仁：都不进压缩管道。"""
    agent = _agent(full=2, mid=4)
    msgs = _sys_pair(0, content_len=50) + _sys_pair(1, content_len=3000)
    for i in range(10):
        msgs.extend(_round(i))
    out = agent._compact_old_tool_messages(msgs)
    by_id = {m.get("tool_call_id"): m for m in out if m.get("role") == "tool"}
    assert str(by_id["sys_0"]["content"]).startswith("日程块 ")
    assert str(by_id["sys_1"]["content"]).startswith("日程块 ")
    assert not any("已过期省略" in str(m.get("content") or "") for m in out)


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
