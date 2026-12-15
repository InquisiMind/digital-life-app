"""payload 配对不变式锁（2026-12-10 晚线上 400 实案）。

14:41 wake 3216 call_24 在 DeepSeek 端点被拒：
  An assistant message with 'tool_calls' must be followed by tool messages
dump 里 70 条消息仅 1 处违规：assistant(idx=21, todo 调用, 带正文) 的结果
行被远端指针海卷行（_consolidate_far_pointer_runs）并走，调用者留下 → 悬空。

两把锁：
1. 卷行只吞「调用者也在本连片」的结果——孤儿指针必须打断连片并原样保留；
2. _sanitize_payload_messages 反向兜底——assistant 声明的调用若无紧邻结果，
   从 tool_calls 里摘掉（DS 严格校验，GLM 不查，一查就整 wake 失败）。
"""

from __future__ import annotations

import json


def _agent():
    from infrastructure.ai.agent import AIAgent

    agent = AIAgent.__new__(AIAgent)
    agent._is_real_tool_call = AIAgent._is_real_tool_call.__get__(agent)
    agent._is_sys_tool_msg = AIAgent._is_sys_tool_msg.__get__(agent)
    return agent


def _caller(cid: str, name: str, content: str | None = None) -> dict:
    return {"role": "assistant", "content": content,
            "tool_calls": [{"id": cid, "type": "function",
                            "function": {"name": name, "arguments": "{}"}}]}


def _pointer(cid: str, name: str) -> dict:
    return {"role": "tool", "tool_call_id": cid, "name": name,
            "content": f"{{CMP}} name={name} id={cid} pv='x' — 原文2000字在库"}


def _violations(msgs: list[dict]) -> list[tuple[int, list[str]]]:
    bad: list[tuple[int, list[str]]] = []
    for idx, m in enumerate(msgs):
        if m.get("role") == "assistant" and m.get("tool_calls"):
            ids = {str(tc.get("id") or "") for tc in m["tool_calls"]}
            j = idx + 1
            got: set[str] = set()
            while j < len(msgs) and msgs[j].get("role") == "tool":
                got.add(str(msgs[j].get("tool_call_id") or ""))
                j += 1
            missing = sorted((ids - got) - {""})
            if missing:
                bad.append((idx, missing))
    return bad


def test_rollup_never_swallows_orphan_pointer() -> None:
    """线上实案形态：带正文 todo 调用（不可卷）的指针结果后面跟 4 对完整远端对。

    修前：todo 指针被并进 terminal×3,todo×1 卷行 → assistant(idx) 悬空。
    修后：孤儿指针打断连片、原样保留；后面的 4 对完整对照常卷。"""
    agent = _agent()
    rows: list[dict] = [
        _caller("call_todo", "todo", content="刚才两件事还在处理，先停手。"),
        _pointer("call_todo", "todo"),
    ]
    for i in range(4):
        rows += [_caller(f"k{i}", "terminal"), _pointer(f"k{i}", "terminal")]
    far = {f"k{i}" for i in range(4)} | {"call_todo"}

    out = agent._consolidate_far_pointer_runs(rows, far)
    assert _violations(out) == [], "卷行后不得出现悬空 tool_calls"
    assert any(m.get("tool_call_id") == "call_todo" for m in out), \
        "孤儿指针必须留在原地等 sanitize 处理"
    assert any(m.get("name") == "tool_history_rollup" for m in out), \
        "后面完整连片必须照常卷（不能因一处孤儿全盘放弃）"


def test_rollup_complete_run_still_rolls() -> None:
    """完整远端连片（调用者+结果成对）行为不变：照常卷。"""
    agent = _agent()
    rows: list[dict] = []
    for i in range(4):
        rows += [_caller(f"m{i}", "terminal"), _pointer(f"m{i}", "terminal")]
    out = agent._consolidate_far_pointer_runs(rows, {f"m{i}" for i in range(4)})
    # 卷行 = 一对伪工具行（assistant tool_calls 名 + tool 结果行 name 各 1）
    rollup_assist = [m for m in out if m.get("role") == "assistant"
                     and any((tc.get("function") or {}).get("name") == "tool_history_rollup"
                             for tc in (m.get("tool_calls") or []))]
    rollup_tool = [m for m in out if m.get("name") == "tool_history_rollup"]
    assert len(rollup_assist) == 1 and len(rollup_tool) == 1
    assert len(out) == 2, "4 对完整对必须卷成一对"
    assert _violations(out) == []


def test_sanitize_drops_unanswered_tool_calls() -> None:
    """反向兜底：assistant 声明的调用无紧邻结果 → 从 tool_calls 摘掉；
    部分有结果时只摘无结果的那个；全无则连 tool_calls 键一起删、正文保留。"""
    from infrastructure.ai.agent import _sanitize_payload_messages

    msgs = [
        {"role": "user", "content": "开始"},
        {"role": "assistant", "content": None,
         "tool_calls": [{"id": "call_a", "type": "function",
                         "function": {"name": "todo", "arguments": "{}"}},
                        {"id": "call_b", "type": "function",
                         "function": {"name": "terminal", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call_b", "name": "terminal", "content": "ok"},
        {"role": "assistant", "content": "带正文的孤立调用",
         "tool_calls": [{"id": "call_c", "type": "function",
                         "function": {"name": "todo", "arguments": "{}"}}]},
    ]
    _sanitize_payload_messages(msgs)
    assert _violations(msgs) == []
    tc_ids = {tc["id"] for tc in msgs[1].get("tool_calls") or []}
    assert tc_ids == {"call_b"}, "只摘无结果的那个调用"
    assert "tool_calls" not in msgs[3] and msgs[3]["content"] == "带正文的孤立调用"


def test_live_payload_replay_is_clean() -> None:
    """14:41 真实失败 payload 重放：清洗后必须零违规（捕获回归的直接证据）。

    该 dump 只在运行机存在；缺失时跳过（CI/干净仓不失败）。"""
    import os

    from infrastructure.ai.agent import _sanitize_payload_messages

    dump = os.path.expanduser(
        "~/Library/Application Support/DigitalLife/root/apps/"
        "6f307170-b126-48d5-b549-663545a2c061/data/llm_payload_dumps/"
        "tx_perception_signal_1210_1433_315599__wake_3216__call_24__1796884866493.json")
    if not os.path.exists(dump):
        import pytest
        pytest.skip("live payload dump not present")
    msgs = json.load(open(dump, encoding="utf-8"))["payload"]["messages"]
    _sanitize_payload_messages(msgs)
    assert _violations(msgs) == []
