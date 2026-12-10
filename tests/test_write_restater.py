#!/usr/bin/env python3
"""复述写入小进程单测：自决不记/入库/开关/单次闸/产线适配。"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from domain.memory.memory.recall.unified import restater  # noqa: E402


def test_write_restatement_happy_path() -> None:
    out = restater.write_restatement(
        "用户：我每天早上八点要看新闻稿\n小满：好的，记下了",
        chat_fn=lambda msgs, **kw: "浩普约定：每天早 8 点由我主动发起看新闻稿并推进对话。",
        write_fn=lambda note, source="knowledge": {"chunk_id": 9001, "note": note},
    )
    assert out is not None and out["chunk_id"] == 9001
    assert "早 8 点" in out["note"]


def test_write_restatement_decides_not_to_keep() -> None:
    called = {"write": 0}

    def _w(note, source="knowledge"):
        called["write"] += 1
        return {"chunk_id": 1}

    out = restater.write_restatement(
        "ctx", chat_fn=lambda msgs, **kw: "不需要记", write_fn=_w)
    assert out is None and called["write"] == 0, "自决不记不得触达写入通道"


def test_write_restatement_write_failure_returns_none() -> None:
    out = restater.write_restatement(
        "ctx", chat_fn=lambda msgs, **kw: "浩普在用 PS5 玩死亡搁浅，倾向数字版。",
        write_fn=lambda note, source="knowledge": {})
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
