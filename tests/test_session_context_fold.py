"""段折叠语义回归（2026-11-30 v6：机制从 scheduler 收编进 experience.renderer）。

旧的 ``_load_prior_messages_with_compression`` 系列已退役；本文件锁定的是
renderer 里的段级纯函数语义（原对着 tx_group_message_0817_1616 真实 bug 写）：

- ``split_monolith_segment``：存量巨石段虚拟切段（wake_signal 锚点 > 时间间隙，
  碎段 ≤6 条并入前段）
- ``segment_rest_digest``：最后一次**未被 revoke** 的 rest mental_context
  （被新事件打断的 rest 是过时状态，跳过）
- ``fold_of_segment``：折叠原料降级链 rest 自述 → 段叙事 → 规则头（读路径禁 LLM）
- ``strip_wake_prompt_directives``：历史 wake prompt 行为指令剥离
"""

from __future__ import annotations

import json

import pytest


def _msg(role: str, content: str | None, *, ts: float, tool_name: str | None = None,
         tool_calls: list | None = None, tool_call_id: str | None = None) -> dict:
    m: dict = {"role": role, "content": content, "timestamp": ts,
               "tool_name": tool_name, "tool_call_id": tool_call_id, "tool_calls": tool_calls}
    return m


def _rest_call(call_id: str, mc: str) -> dict:
    return {"id": call_id, "type": "function",
            "function": {"name": "rest", "arguments": json.dumps({"mental_context": mc})}}


# ── 巨石段虚拟切分 ──────────────────────────────────────────────────────


def test_monolith_split_by_wake_signal_anchor():
    """锚点切分：wake_signal 消息边界切开；≤6 条的碎段并入前一段。"""
    from domain.memory.memory.experience.renderer import split_monolith_segment

    seg = (
        [_msg("user", f"早期消息{i}", ts=100.0 + i) for i in range(8)]
        + [_msg("user", "wake信号", ts=200.0, tool_name="wake_signal")]
        + [_msg("assistant", "碎片回复", ts=201.0)]
    )
    splits = split_monolith_segment(seg)
    assert len(splits) == 1, "wake 后只有 1 条回复（碎段）→ 并回前段，不单独成段"

    seg2 = (
        [_msg("user", f"早期消息{i}", ts=100.0 + i) for i in range(8)]
        + [_msg("user", "wake信号", ts=200.0, tool_name="wake_signal")]
        + [_msg("assistant", f"后续回复{i}", ts=201.0 + i) for i in range(8)]
    )
    splits2 = split_monolith_segment(seg2)
    assert len(splits2) == 2, "wake 锚点两侧都是实体段 → 切成 2 段"
    assert splits2[1][0].get("tool_name") == "wake_signal"


def test_monolith_split_by_time_gap():
    """无锚点时按时间间隙切（rest 停顿语义：>600s 视为两段活动）。"""
    from domain.memory.memory.experience.renderer import split_monolith_segment

    seg = (
        [_msg("user", f"上午消息{i}", ts=1000.0 + i) for i in range(8)]
        + [_msg("user", f"下午消息{i}", ts=1000.0 + 3600 + i) for i in range(8)]
    )
    splits = split_monolith_segment(seg)
    assert len(splits) == 2, "小时级停顿应切开"
    assert splits[0][-1]["content"] == "上午消息7"
    assert splits[1][0]["content"] == "下午消息0"


def test_monolith_short_segment_not_split():
    """≤8 条的段直接原样返回，不做任何切分。"""
    from domain.memory.memory.experience.renderer import split_monolith_segment

    seg = [_msg("user", f"m{i}", ts=100.0 + i * 700) for i in range(6)]
    assert split_monolith_segment(seg) == [seg]


# ── rest 自述（含 revoke）────────────────────────────────────────────────


def test_rest_digest_prefers_last_unrevoked():
    """最后一次未被 revoke 的 rest mc 胜出。"""
    from domain.memory.memory.experience.renderer import segment_rest_digest

    seg = [
        _msg("assistant", None, ts=100.0, tool_calls=[_rest_call("c1", "第一版总结")]),
        _msg("tool", '{"ok":true}', ts=101.0, tool_name="rest", tool_call_id="c1"),
        _msg("assistant", None, ts=200.0, tool_calls=[_rest_call("c2", "第二版总结")]),
        _msg("tool", '{"ok":true}', ts=201.0, tool_name="rest", tool_call_id="c2"),
    ]
    assert segment_rest_digest(seg) == "第二版总结"


def test_rest_digest_skips_revoked_rest():
    """revoked rest（结果带 __revoked__）是过时状态——回退到更早的未 revoke 版本。"""
    from domain.memory.memory.experience.renderer import segment_rest_digest

    seg = [
        _msg("assistant", None, ts=100.0, tool_calls=[_rest_call("c1", "第一版总结")]),
        _msg("tool", '{"ok":true}', ts=101.0, tool_name="rest", tool_call_id="c1"),
        _msg("assistant", None, ts=200.0, tool_calls=[_rest_call("c2", "被打断的过时总结")]),
        _msg("tool", '{"__revoked__":true}', ts=201.0, tool_name="rest", tool_call_id="c2"),
    ]
    assert segment_rest_digest(seg) == "第一版总结"

    only_revoked = [
        _msg("assistant", None, ts=100.0, tool_calls=[_rest_call("c2", "被版本")]),
        _msg("tool", '{"__revoked__":true}', ts=101.0, tool_name="rest", tool_call_id="c2"),
    ]
    assert segment_rest_digest(only_revoked) == ""


# ── 折叠降级链（读路径禁 LLM）───────────────────────────────────────────


def test_fold_ladder_rest_beats_narrative(monkeypatch: pytest.MonkeyPatch):
    from domain.memory.memory.experience.renderer import fold_of_segment
    from domain.memory.memory.summaries import consolidation_runtime as cons

    monkeypatch.setattr(cons, "load_segment_narrative", lambda sid, idx: "后台叙事")
    seg = [
        _msg("assistant", None, ts=100.0, tool_calls=[_rest_call("c1", "模型自述")]),
        _msg("tool", '{"ok":true}', ts=101.0, tool_name="rest", tool_call_id="c1"),
    ]
    assert fold_of_segment(seg, "s1", 0) == "模型自述", "rest 自述是零成本最优，优先于叙事"


def test_fold_ladder_falls_back_to_narrative(monkeypatch: pytest.MonkeyPatch):
    from domain.memory.memory.experience.renderer import fold_of_segment
    from domain.memory.memory.summaries import consolidation_runtime as cons

    monkeypatch.setattr(cons, "load_segment_narrative", lambda sid, idx: "后台叙事")
    seg = [_msg("user", "普通对话", ts=100.0)]
    assert "后台叙事" in fold_of_segment(seg, "s1", 0)


def test_fold_ladder_final_fallback_is_rule_head(monkeypatch: pytest.MonkeyPatch):
    """叙事也没生成（后台尚未跑完）→ 规则头兜底，宁糙勿空。"""
    from domain.memory.memory.experience.renderer import fold_of_segment
    from domain.memory.memory.summaries import consolidation_runtime as cons

    monkeypatch.setattr(cons, "load_segment_narrative", lambda sid, idx: None)
    seg = [
        _msg("user", "问题", ts=100.0),
        _msg("assistant", None, ts=101.0, tool_calls=[
            {"id": "t1", "function": {"name": "express_to_human", "arguments": "{}"}},
            {"id": "t2", "function": {"name": "express_to_human", "arguments": "{}"}},
        ]),
    ]
    body = fold_of_segment(seg, "s1", 0)
    assert "2 条消息" in body and "express_to_human×2" in body


# ── wake prompt 指令剥离 ────────────────────────────────────────────────


def test_strip_wake_prompt_directives():
    from domain.memory.memory.experience.renderer import strip_wake_prompt_directives

    raw = "人类消息原文\n如需回应，必须用 express_to_human 工具。\n── /当下事件 ──"
    assert strip_wake_prompt_directives(raw) == "人类消息原文"

    plain = "没有指令的普通消息"
    assert strip_wake_prompt_directives(plain) == plain


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
