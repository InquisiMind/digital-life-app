#!/usr/bin/env python3
"""显式检索道余弦主序灰度锁（DL_RECALL_COSINE_PRIMARY=1，默认关）。

出处（2026-12-10 zhp 拍板单 c 项预建）：LME 实验室 v2.1 余弦主序 r@1 18.2→79.5
测的是显式检索形态；产线 facade 全局移植试过一次被撤（认知轴 hit@6 24.3→21.6，
证据 signal_path_run4_post_facade_fix.log——被动注入 90% 流量走认知池）。灰度
按道分流：只在 cognition_only=False（recall_memory 显式检索/深挖）生效，被动
注入道排序一字不动。开关由 zhp 亲自拨。
"""
from __future__ import annotations

from typing import Any

import pytest


def _install_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 只进向量路（rank0, score 0.6）；B 只进词法路（rank0, score 0.95）。

    两路 RRF 贡献相同（1/(k+1)）→ 现行终排 B 先（max_route_score 高，_rrf_fuse
    排序胜出）；余弦主序下 A 先（有向量名次，B=0 排后）。"""
    from domain.memory.memory.recall.unified import facade

    def _vec(query: str, **kw: Any) -> list[dict]:
        return [{"chunk_id": 101, "text": "向量命中甲", "source": "knowledge",
                 "score": 0.6, "_route": "vector",
                 "meta_phase": "cognition", "meta_created_at": 0}]

    def _lex(query: str, *, limit: int, passive: bool = False) -> list[dict]:
        return [{"chunk_id": 202, "text": "词法命中乙", "source": "rule",
                 "score": 0.95, "_route": "lexical",
                 "meta_phase": "cognition"}]

    monkeypatch.setattr(facade, "_route_vector", _vec)
    monkeypatch.setattr(facade, "_route_lexical", _lex)
    monkeypatch.setattr(
        "domain.memory.memory.recall.unified.migration.backfill_slice_fields_if_needed",
        lambda: None)
    # 场景固定 balanced（multiplier=1.0），隔离场景权重变量、聚焦排序本身
    import domain.memory.memory.recall.unified.scene_weights as sw
    monkeypatch.setattr(sw, "detect_scene", lambda *a, **k: "balanced")
    from domain.memory.memory.recall.unified import spread as spread_mod
    monkeypatch.setattr(spread_mod, "spread_with_semantics", lambda *a, **k: [])


def _order(cognition_only: bool) -> list[int]:
    from domain.memory.memory.recall.unified import facade

    out = facade.unified_recall("显式检索余弦主序验证查询",
                                cognition_only=cognition_only,
                                attention_tokens=[])
    return [r.get("chunk_id") for r in out]


def test_default_off_keeps_current_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """默认关：无论哪道，排序一律现状（B 的 RRF/分数优势保留）。"""
    _install_routes(monkeypatch)
    monkeypatch.delenv("DL_RECALL_COSINE_PRIMARY", raising=False)
    assert _order(cognition_only=False) == [202, 101], "默认关=现行排序"
    assert _order(cognition_only=True) == [202, 101]


def test_flag_on_explicit_lane_vec_rank_primary(monkeypatch: pytest.MonkeyPatch) -> None:
    """灰度开 + 显式检索道（cognition_only=False）：向量名次为主序，
    只进词法路的候选（无向量名次）排到所有向量命中之后。"""
    _install_routes(monkeypatch)
    monkeypatch.setenv("DL_RECALL_COSINE_PRIMARY", "1")
    assert _order(cognition_only=False) == [101, 202], "显式检索道：向量名次为主序"


def test_flag_on_passive_lane_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    """灰度开 + 被动注入道（cognition_only=True）：排序一字不动（撤回教训）。"""
    _install_routes(monkeypatch)
    monkeypatch.setenv("DL_RECALL_COSINE_PRIMARY", "1")
    assert _order(cognition_only=True) == [202, 101], "被动注入道不得被灰度改动"
