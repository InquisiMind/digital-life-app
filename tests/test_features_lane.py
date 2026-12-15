#!/usr/bin/env python3
"""查询侧特征车道锁（zhp 2026-12-11："对问题进行抽象之后再进行匹配"）。

写入侧把记忆抽成六维点+结构边+上位（features.py / restater 三行协议），本车道
补查询侧：用户这句话异步抽特征 → 下一轮召回对撞。

锁四件事：
1. 默认关=全链零行为（DL_RECALL_FEATURES 未拨）
2. 待用文件一次性消费、空特征不落盘
3. 候选 payload 特征对撞 → final_score 加成，不相关的候选不动
4. 特征词混进词法查询（实验室实测有效形态）
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _feats(**kw):
    from domain.memory.memory.recall.unified.features import DIMS

    out = {d: kw.pop(d, []) for d in DIMS}
    out["结构"] = kw.pop("结构", [])
    out["上位"] = kw.pop("上位", {})
    return out


# ───────────────── 开关与文件态 ─────────────────

def test_disabled_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DL_RECALL_FEATURES", raising=False)
    from domain.memory.memory.recall.unified import features_lane as L

    assert L.features_enabled() is False
    monkeypatch.setenv("DL_RECALL_FEATURES", "1")
    assert L.features_enabled() is True


def test_pending_roundtrip_one_shot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from domain.memory.memory.recall.unified import features_lane as L

    monkeypatch.setattr(L, "_pending_path", lambda: tmp_path / "pending_query_features.json")
    f = _feats(物性=["飞书"])
    assert L.save_pending(f, source_text="飞书又出问题了") is True
    got = L.consume_pending()
    assert got and got["features"]["物性"] == ["飞书"]
    assert "飞书" in got["source_text"]
    assert L.consume_pending() is None, "消费必须一次性"


def test_empty_features_not_saved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from domain.memory.memory.recall.unified import features_lane as L

    monkeypatch.setattr(L, "_pending_path", lambda: tmp_path / "pending_query_features.json")
    assert L.save_pending(None) is False
    assert L.save_pending({}) is False
    assert L.consume_pending() is None


def test_stale_pending_discarded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """隔了太久的话题特征不能再用——拿上上句话的抽象干扰这一句。"""
    import time as _t

    from domain.memory.memory.recall.unified import features_lane as L

    path = tmp_path / "pending_query_features.json"
    monkeypatch.setattr(L, "_pending_path", lambda: path)
    L.save_pending(_feats(物性=["旧话题"]))
    data = json.loads(path.read_text(encoding="utf-8"))
    data["saved_at"] = _t.time() - L._MAX_PENDING_AGE_S - 60
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    assert L.consume_pending() is None
    assert not path.exists(), "过期也要删（防反复读）"


# ───────────────── payload 特征解析 ─────────────────

def test_payload_features_tolerates_shapes() -> None:
    from domain.memory.memory.recall.unified import features_lane as L

    f = _feats(物性=["篮球"])
    assert L.payload_features(json.dumps({"features": f}))["物性"] == ["篮球"]
    assert L.payload_features({"features": f})["物性"] == ["篮球"]
    assert L.payload_features(json.dumps({"key": "a:b"})) is None
    assert L.payload_features("not json") is None
    assert L.payload_features(None) is None
    assert L.payload_features({"features": None}) is None


# ───────────────── 对撞加成 ─────────────────

def test_rerank_boosts_structural_match_only() -> None:
    """查询「令牌失效导致同步中断」：飞书 token 那条结构对撞加成、篮球那条不动。"""
    from domain.memory.memory.recall.unified import features_lane as L

    q = _feats(结构=[["令牌失效", "导致", "同步中断"]],
               上位={"令牌失效": "故障原因", "同步中断": "故障现象"})
    token_feats = _feats(物性=["飞书文档"],
                         结构=[["token过期", "导致", "同步失败"]],
                         上位={"token过期": "故障原因", "同步失败": "故障现象"})
    ball_feats = _feats(物性=["篮球", "橙色"], 结构=[["篮球", "属于", "球类"]])

    cands = [
        {"chunk_id": 1, "final_score": 0.18,
         "payload": json.dumps({"features": token_feats}, ensure_ascii=False)},
        {"chunk_id": 2, "final_score": 0.18,
         "payload": json.dumps({"features": ball_feats}, ensure_ascii=False)},
        {"chunk_id": 3, "final_score": 0.18},  # 无特征的老记忆
    ]
    n = L.feature_rerank(cands, q)
    assert n >= 1
    assert cands[0]["final_score"] > 0.18 and cands[0].get("_feature_overlap", 0) > 0
    assert cands[1]["final_score"] == 0.18, "不相关的不许动"
    assert cands[2]["final_score"] == 0.18, "无特征的候选原样"


def test_rerank_no_query_features_zero_behavior() -> None:
    from domain.memory.memory.recall.unified import features_lane as L

    cands = [{"chunk_id": 1, "final_score": 0.5}]
    assert L.feature_rerank(cands, None) == 0
    assert cands[0]["final_score"] == 0.5


def test_rerank_never_throws_on_bad_payload() -> None:
    from domain.memory.memory.recall.unified import features_lane as L

    cands = [{"chunk_id": 1, "final_score": 0.5, "payload": "{broken"},
             {"chunk_id": 2, "final_score": 0.5, "payload": {"features": "不是dict"}}]
    assert L.feature_rerank(cands, _feats(物性=["x"])) == 0
    assert all(c["final_score"] == 0.5 for c in cands)


# ───────────────── 特征词混进词法查询 ─────────────────

def test_feature_terms_expand_lexical_query() -> None:
    """render_feature_terms 产出混进查询——实验室实测有效形态（换实体同操作）。"""
    from domain.memory.memory.recall.unified.features import render_feature_terms

    q = _feats(物性=["令牌失效"], 结构=[["令牌失效", "导致", "同步中断"]])
    terms = render_feature_terms(q, cap=8)
    assert "令牌失效" in terms and "同步中断" in terms
