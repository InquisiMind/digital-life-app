#!/usr/bin/env python3
"""复述写入小进程单测：自决不记/两类分道/开关/单次闸/产线适配。

zhp 2026-12-10 晚：「这个是经历类的东西」——复述产出必须按模型自判的类别
分道：经历走经历层（phase=experience/短期），认知才进长期认知库；无分类行
默认按经历处理（宁可淡出，不要永久污染）。
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from domain.memory.memory.recall.unified import restater  # noqa: E402


def test_write_restatement_cognition_lane() -> None:
    out = restater.write_restatement(
        "用户：我每天早上八点要看新闻稿\n小满：好的，记下了",
        chat_fn=lambda msgs, **kw: "cognition\n浩普约定：每天早 8 点由我主动发起看新闻稿并推进对话。",
        write_fn=lambda note, source="knowledge", payload=None: {"chunk_id": 9001, "note": note},
        exp_write_fn=lambda note, features=None: {"chunk_id": 1},
    )
    assert out is not None and out["chunk_id"] == 9001
    assert out["kind"] == "cognition"
    assert "早 8 点" in out["note"]


def test_write_restatement_experience_lane() -> None:
    """模型判 experience → 必须走经历通道（phase=experience/短期），
    不得写进长期认知库。"""
    calls = {"cog": 0, "exp": 0}

    def _cog(note, source="knowledge", payload=None):
        calls["cog"] += 1
        return {"chunk_id": 111}

    def _exp(note, features=None):
        calls["exp"] += 1
        return {"chunk_id": 222}

    out = restater.write_restatement(
        "用户：我在排查 ACR 问题",
        chat_fn=lambda msgs, **kw: "experience\n浩普在排查语音识别链路的 ACR 问题，让别人帮忙看。",
        write_fn=_cog, exp_write_fn=_exp,
    )
    assert out and out["kind"] == "experience" and out["chunk_id"] == 222
    assert calls == {"cog": 0, "exp": 1}, "经历类不得触达认知通道"


def test_write_restatement_unclassified_defaults_to_experience() -> None:
    """无分类行（模型只给一段笔记）→ 按经历处理（宁可淡出，不要永久污染）。"""
    calls = {"cog": 0, "exp": 0}

    out = restater.write_restatement(
        "ctx",
        chat_fn=lambda msgs, **kw: "浩普刚在跟第三方讨论我的语音识别偏差。",
        write_fn=lambda note, source="knowledge", payload=None: calls.__setitem__("cog", calls["cog"] + 1) or {"chunk_id": 1},
        exp_write_fn=lambda note, features=None: calls.__setitem__("exp", calls["exp"] + 1) or {"chunk_id": 2},
    )
    assert out and out["kind"] == "experience"
    assert calls == {"cog": 0, "exp": 1}


def test_parse_reply_kinds() -> None:
    assert restater._parse_reply("不需要记")[0] == "skip"
    assert restater._parse_reply("cognition\n浩普偏好数字版游戏，不喜欢实体盘。")[0] == "cognition"
    assert restater._parse_reply("认知\n浩普偏好数字版游戏，不喜欢实体盘。")[0] == "cognition"
    assert restater._parse_reply("experience\n浩普今晚在打死亡搁浅第三章。")[0] == "experience"
    assert restater._parse_reply("短")[0] == "skip"  # <10 字正文不算笔记


def test_write_restatement_decides_not_to_keep() -> None:
    called = {"write": 0, "exp": 0}

    def _w(note, source="knowledge", payload=None):
        called["write"] += 1
        return {"chunk_id": 1}

    def _e(note, features=None):
        called["exp"] += 1
        return {"chunk_id": 2}

    out = restater.write_restatement(
        "ctx", chat_fn=lambda msgs, **kw: "不需要记",
        write_fn=_w, exp_write_fn=_e)
    assert out is None and called == {"write": 0, "exp": 0}, "自决不记不得触达任何写入通道"


def test_write_restatement_write_failure_returns_none() -> None:
    out = restater.write_restatement(
        "ctx", chat_fn=lambda msgs, **kw: "experience\n浩普在用 PS5 玩死亡搁浅，倾向数字版。",
        exp_write_fn=lambda note, features=None: {})
    assert out is None


def test_write_restatement_never_throws() -> None:
    def _boom(msgs, **kw):
        raise RuntimeError("ds down")

    assert restater.write_restatement("ctx", chat_fn=_boom) is None


def test_restater_enabled_default_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DL_RESTATE", raising=False)
    assert restater.restater_enabled() is False
    monkeypatch.setenv("DL_RESTATE", "1")
    assert restater.restater_enabled() is True


def test_spawn_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    import domain.memory.memory.recall.unified.restater as rmod

    monkeypatch.delenv("DL_RESTATE", raising=False)
    spawned: list[str] = []
    monkeypatch.setattr(rmod, "spawn_restater", lambda ctx: spawned.append(ctx) or True)
    stub = SimpleNamespace()
    msgs = [{"role": "user", "content": "帮我把 QQ 音乐暂停一下"}]

    # 开关关 → 不起
    restater.spawn_restater_if_enabled(stub, msgs, "好的")
    assert not spawned

    # 开关开 → 起一次；第二次被单次闸拦
    monkeypatch.setenv("DL_RESTATE", "1")
    restater.spawn_restater_if_enabled(stub, msgs, "好的")
    assert len(spawned) == 1
    restater.spawn_restater_if_enabled(stub, msgs, "好的")
    assert len(spawned) == 1

    # 纯系统轮（无真实用户发言）→ 不起
    restater.spawn_restater_if_enabled(
        stub, [{"role": "user", "content": "## ── ↓ 当下事件 ↓ ── 唤醒原因"}], "")
    assert len(spawned) == 1


def test_write_restatement_carries_features() -> None:
    """zhp 12-11：复述写笔记时顺手带结构特征（六维+结构+上位）。
    第三行特征 JSON 必须解出来并随笔记一起落库；抽不出（{}）= 照常写纯文本。"""
    import json as _j

    feat = {"物性": ["篮球"], "情境": [], "事件": [], "因果": [], "感受": [],
            "关联": [], "结构": [["篮球", "属于", "球类"]], "上位": {"篮球": "球类"}}
    seen = {}

    def _cw(note, source="knowledge", payload=None):
        seen["cog_payload"] = payload
        return {"chunk_id": 7}

    def _ew(note, features=None):
        seen["exp_features"] = features
        return {"chunk_id": 8}

    raw = "cognition\n浩普喜欢数字版游戏，不喜欢实体盘。\n" + _j.dumps(feat, ensure_ascii=False)
    out = restater.write_restatement(
        "ctx", chat_fn=lambda msgs, **kw: raw, write_fn=_cw, exp_write_fn=_ew)
    assert out and out["kind"] == "cognition"
    assert seen["cog_payload"] and seen["cog_payload"]["features"]["物性"] == ["篮球"]
    assert out["features"]["上位"]["篮球"] == "球类"

    # 经历道也带特征
    raw2 = "experience\n浩普在排查语音判停问题。\n" + _j.dumps(feat, ensure_ascii=False)
    seen.clear()
    out2 = restater.write_restatement(
        "ctx", chat_fn=lambda msgs, **kw: raw2, write_fn=_cw, exp_write_fn=_ew)
    assert out2 and out2["kind"] == "experience"
    assert seen["exp_features"] and seen["exp_features"]["结构"]


def test_write_restatement_features_optional_degrade() -> None:
    """第三行不是 JSON / 没有第三行 → 特征 None，笔记照常入库（不设门槛）。"""
    out = restater.write_restatement(
        "ctx", chat_fn=lambda msgs, **kw: "cognition\n浩普偏好数字版游戏，不喜欢实体盘。",
        write_fn=lambda note, source="knowledge", payload=None: {"chunk_id": 1},
        exp_write_fn=lambda note, features=None: {"chunk_id": 2})
    assert out and out["features"] is None
    out2 = restater.write_restatement(
        "ctx", chat_fn=lambda msgs, **kw: "cognition\n浩普偏好数字版游戏。\n{坏JSON",
        write_fn=lambda note, source="knowledge", payload=None: {"chunk_id": 1},
        exp_write_fn=lambda note, features=None: {"chunk_id": 2})
    assert out2 and out2["features"] is None
