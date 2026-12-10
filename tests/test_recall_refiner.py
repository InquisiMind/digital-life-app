#!/usr/bin/env python3
"""后台联想小进程（refiner）单测：循环解析/空ids重试/负证据/待注入存取/去重渲染/开关。"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "experiments" / "memory-lab"))

from domain.memory.memory.recall.unified import refiner  # noqa: E402


def _hits(*cids):
    return [{"chunk_id": c, "text": f"认知{c}的内容", "source": "lesson",
             "final_score": 0.2} for c in cids]


def test_render_prompt_flattens_multiturn():
    """产线适配：多轮 msgs 压成单轮文本；system 走 call_llm 的 system_prompt 不入正文。"""
    msgs = [
        {"role": "system", "content": refiner._SYSTEM_PROMPT},
        {"role": "user", "content": "对话上下文：\n浩普：把音乐暂停"},
        {"role": "assistant", "content": '{"search": "音乐播放控制"}'},
        {"role": "user", "content": "检索「音乐播放控制」的候选：\n  #4742 [rule] ……"},
    ]
    out = refiner._render_prompt(msgs)
    assert "系统" not in out and refiner._SYSTEM_PROMPT not in out
    assert "任务：对话上下文" in out
    assert "小进程：{\"search\"" in out
    assert "任务：检索" in out


def _recall_pair(pid):
    """一组 entity_recall 注入对（assistant tool_call + tool result）。"""
    return [
        {"role": "assistant", "tool_calls": [{"id": pid, "function": {"name": "entity_recall", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": pid, "name": "entity_recall", "content": f"面包屑{pid}"},
    ]


def test_prune_rolling_three_rounds():
    """滚动最近 3 轮：3 个用户轮之前注入的对出局，其余保留（zhp 2026-12-10）。"""
    import infrastructure.ai.agent as agent_mod

    msgs = [{"role": "user", "content": "u1"}]
    msgs += _recall_pair("sys_r1")            # 第 1 轮注入 → 应出局
    msgs.append({"role": "user", "content": "u2"})
    msgs.append({"role": "user", "content": "u3"})
    msgs += _recall_pair("sys_r2")            # 第 3 轮注入 → 保留
    msgs.append({"role": "user", "content": "u4"})
    msgs += _recall_pair("sys_r3")            # 第 4 轮注入 → 保留
    msgs.append({"role": "user", "content": "u5"})

    agent_mod.AIAgent._prune_orphan_recalls(SimpleNamespace(), msgs)
    contents = [m.get("content") for m in msgs]
    assert "面包屑sys_r1" not in contents
    assert "面包屑sys_r2" in contents and "面包屑sys_r3" in contents
    # 非联想行不误伤
    assert contents.count("u1") == 1 and contents.count("u2") == 1


def test_prune_under_three_rounds_noop():
    """用户轮不足 3 个 → 轮次窗不生效，新注入的块照常保留。"""
    import infrastructure.ai.agent as agent_mod

    msgs = [{"role": "user", "content": "u1"}]
    msgs += _recall_pair("sys_r1")
    msgs.append({"role": "user", "content": "u2"})
    agent_mod.AIAgent._prune_orphan_recalls(SimpleNamespace(), msgs)
    assert "面包屑sys_r1" in [m.get("content") for m in msgs]


def test_prune_group_cap_within_wake():
    """无用户轮的 wake 内：仍按组数窗保留最近 3 组。"""
    import infrastructure.ai.agent as agent_mod

    msgs: list[dict] = []
    for i in range(5):
        msgs += _recall_pair(f"sys_g{i}")
    agent_mod.AIAgent._prune_orphan_recalls(SimpleNamespace(), msgs)
    contents = [m.get("content") for m in msgs]
    assert "面包屑sys_g0" not in contents and "面包屑sys_g1" not in contents
    assert "面包屑sys_g2" in contents and "面包屑sys_g4" in contents


def test_run_refiner_search_then_answer(monkeypatch):
    steps = iter([
        json.dumps({"search": "音乐播放控制"}),
        json.dumps({"answer": {"ids": [4742], "digest": "播放控制有既有闭环"}}),
    ])

    def fake_chat(msgs, **kw):
        return next(steps)

    recalls = []

    def fake_recall(query, **kw):
        recalls.append(query)
        return _hits(4742, 8487)

    out = refiner.run_refiner("用户：帮我把 QQ 音乐暂停一下", chat_fn=fake_chat,
                              recall_fn=fake_recall)
    assert out is not None
    assert out["ids"] == [4742]
    assert out["digest"] == "播放控制有既有闭环"
    assert out["searches"] == 1
    assert recalls == ["音乐播放控制"]
    assert out["results"][0]["chunk_id"] == 4742


def test_run_refiner_empty_ids_retry(monkeypatch):
    steps = iter([
        json.dumps({"search": "验证纪律"}),
        json.dumps({"answer": {"ids": [], "digest": ""}}),          # 空 ids → 触发重试
        json.dumps({"answer": {"ids": [5726], "digest": "验证要证据"}}),
    ])
    out = refiner.run_refiner("ctx", chat_fn=lambda msgs, **k: next(steps),
                              recall_fn=lambda q, **k: _hits(5726))
    assert out is not None and out["ids"] == [5726]


def test_run_refiner_negative_evidence_returns_none():
    steps = iter([
        json.dumps({"search": "天气查询"}),
        json.dumps({"answer": {"ids": [], "digest": "没找到"}}),
    ])
    out = refiner.run_refiner("ctx", chat_fn=lambda msgs, **k: next(steps),
                              recall_fn=lambda q, **k: [])
    assert out is None


def test_run_refiner_max_searches_exhausted():
    calls = {"n": 0}

    def fake_chat(msgs, **kw):
        calls["n"] += 1
        return json.dumps({"search": f"角度{calls['n']}"})

    out = refiner.run_refiner("ctx", chat_fn=fake_chat, recall_fn=lambda q, **k: _hits(1),
                              max_searches=3)
    assert out is None
    assert calls["n"] <= 5  # 3 次检索 + 缓冲


def test_pending_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(refiner, "_pending_path", lambda: tmp_path / "pending_refiner.json")
    assert refiner.consume_pending() is None
    assert refiner.save_pending({"ids": [1], "digest": "d", "results": []})
    got = refiner.consume_pending()
    assert got is not None and got["ids"] == [1]
    assert refiner.consume_pending() is None  # 一次性


def test_render_block_dedup(tmp_path, monkeypatch):
    monkeypatch.setattr(refiner, "_pending_path", lambda: tmp_path / "p.json")
    pending = {"ids": [7], "digest": "相关原因",
               "results": [{"chunk_id": 7, "text": "同文内容", "source": "rule"}]}
    seen: set[str] = set()
    block1 = refiner.render_pending_block(pending, seen)
    # 与常规注入同形态（无特殊牌头），内容在即可
    assert "同文内容" in block1
    block2 = refiner.render_pending_block(pending, seen)  # 同文已入账本 → 弃
    assert block2 == ""


def test_enabled_default_off(monkeypatch):
    monkeypatch.delenv("DL_RECALL_REFINER", raising=False)
    assert refiner.refiner_enabled() is False
    monkeypatch.setenv("DL_RECALL_REFINER", "1")
    assert refiner.refiner_enabled() is True


def test_agent_spawn_hook_guards(monkeypatch):
    import infrastructure.ai.agent as agent_mod

    monkeypatch.delenv("DL_RECALL_REFINER", raising=False)
    spawned = {"n": 0}
    monkeypatch.setattr(refiner, "spawn_refiner", lambda ctx: spawned.__setitem__("n", spawned["n"] + 1) or True)
    stub = SimpleNamespace()
    msgs = [{"role": "user", "content": "帮我把 QQ 音乐暂停一下"}]

    # 开关关 → 不起
    agent_mod.AIAgent._spawn_refiner_if_needed(stub, msgs, "好的")
    assert spawned["n"] == 0

    # 开关开 + 有用户发言 → 起一次，且第二次被会话内单次闸拦下
    monkeypatch.setenv("DL_RECALL_REFINER", "1")
    agent_mod.AIAgent._spawn_refiner_if_needed(stub, msgs, "好的")
    assert spawned["n"] == 1
    agent_mod.AIAgent._spawn_refiner_if_needed(stub, msgs, "好的")
    assert spawned["n"] == 1

    # 纯系统轮（无真实用户发言）→ 不起
    stub2 = SimpleNamespace()
    agent_mod.AIAgent._spawn_refiner_if_needed(
        stub2, [{"role": "user", "content": "## ── ↓ 当下事件 ↓ ── 唤醒原因"}], "")
    assert spawned["n"] == 1
