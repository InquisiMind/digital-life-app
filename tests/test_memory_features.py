#!/usr/bin/env python3
"""特征点 + 结构对撞单测（zhp 2026-12-11 定形：六维点 + 结构边 + 上位类）。

zhp 的主张（原话要点）：
  · "我的回忆是基于特征去回忆的……所有的事情都是特征的关联"
  · "特征的维度需要更清晰"
  · "结构是很重要的一个东西……这个分类和另一个事情相似，是因为它结构相似"
  · "看到圆的篮球和另一个球，它都是结构形状上的相似"
  · "可以先这样实现。然后你发现如果抽象不了的事情的时候，再调整"

所以锁五件事：
1. 六维 + 结构 + 上位 解析稳健（脏值不进库）
2. 点命中：字面/子串；上位同类也算（篮球↔足球靠"球类"）
3. 结构相似四档：同形 > 同形换头 > 同类 > 同角色
4. 关系归类型（导致/触发 同属因果，不逐字比）
5. 永不抛 + 抽空即降级 None（"抽象不了"要有样本日志）
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from domain.memory.memory.recall.unified import features as F  # noqa: E402


def _feats(**kw):
    """构造特征 dict（缺省六维空）。"""
    out = {d: kw.pop(d, []) for d in F.DIMS}
    out["结构"] = kw.pop("结构", [])
    out["上位"] = kw.pop("上位", {})
    return out


# ───────────────────────── 解析 ─────────────────────────

def test_parse_features_clean() -> None:
    raw = json.dumps({
        "物性": ["篮球", "橙色"], "情境": ["体育课"], "事件": ["拍篮球"],
        "因果": ["没带伞导致淋雨"], "感受": ["烦躁"], "关联": [],
        "结构": [["篮球", "属于", "球类"]],
        "上位": {"篮球": "球类", "橙色": "颜色"},
    }, ensure_ascii=False)
    f = F.parse_features(raw)
    assert f and f["物性"] == ["篮球", "橙色"]
    assert f["结构"] == [["篮球", "属于", "球类"]]
    assert f["上位"]["篮球"] == "球类"


def test_parse_features_tolerates_fence_and_junk() -> None:
    raw = """```json
{"物性":["篮球"], "结构":[["a","导致","b"],["自环","导致","自环"],["缺项","导致"],["x","y","z"]],
 "上位":{"篮球":"球类","":""}}
```"""
    f = F.parse_features(raw)
    assert f is not None
    # 自环/缺项丢弃；三元组保留（x,y,z 合法，只是关系词自由）
    assert ["自环", "导致", "自环"] not in f["结构"]
    assert ["缺项", "导致"] not in f["结构"]
    assert "" not in f["上位"]


def test_parse_features_garbage_returns_none() -> None:
    assert F.parse_features("") is None
    assert F.parse_features("这不是 JSON") is None
    assert F.parse_features("[1,2,3]") is None


# ───────────────────────── 点与上位 ─────────────────────────

def test_point_match_literal_and_substring() -> None:
    assert F._point_match("篮球", "篮球")
    assert F._point_match("篮球", "打篮球")   # 子串 ≥2 字
    assert not F._point_match("雨", "球类")   # 单字不参与子串
    assert not F._point_match("篮球", "足球")


def test_hypernym_makes_siblings_match() -> None:
    """zhp：'看到圆的篮球和另一个球，它都是结构形状上的相似'
    —— 篮球 vs 足球 字面不同，靠上位'球类'同类。"""
    q = _feats(物性=["足球", "圆形"], 上位={"足球": "球类", "圆形": "几何形状"})
    m = _feats(物性=["篮球", "圆形"], 上位={"篮球": "球类", "圆形": "几何形状"})
    ov = F.feature_overlap(q, m)
    assert "圆形" in ov["matched_points"]
    assert ov["matched_hypernym"], "上位同类必须被记一笔"
    assert ov["score"] > 0.3


# ───────────────────────── 结构相似四档 ─────────────────────────

def test_structure_full_match_scores_highest() -> None:
    q = _feats(结构=[["没带伞", "导致", "淋雨"]], 上位={"没带伞": "疏漏", "淋雨": "后果"})
    m = _feats(结构=[["没带伞", "导致", "淋雨"]], 上位={"没带伞": "疏漏", "淋雨": "后果"})
    ov = F.feature_overlap(q, m)
    assert [s["kind"] for s in ov["structural"]] == ["full"]
    assert ov["score"] > 0.4


def test_structure_relation_type_equivalence() -> None:
    """原因词不同但同属因果（导致/触发），结构照样对上——不逐字比。"""
    assert F.relation_type("触发") == F.relation_type("导致") == "因果"
    assert F.relation_type("属于") == "包含"
    q = _feats(结构=[["漏判", "触发", "误封"]])
    m = _feats(结构=[["漏判", "导致", "误封"]])
    ov = F.feature_overlap(q, m)
    assert ov["structural"] and ov["structural"][0]["kind"] == "full"


def test_structure_shape_match_when_head_is_sibling() -> None:
    """结构同形：同关系 + 同尾 + 头换同类物（判停逻辑/检测逻辑 → 工作机制）。"""
    q = _feats(结构=[["检测逻辑", "导致", "未判停"]],
               上位={"检测逻辑": "工作机制", "未判停": "故障"})
    m = _feats(结构=[["判停逻辑", "导致", "未判停"]],
               上位={"判停逻辑": "工作机制", "未判停": "故障"})
    ov = F.feature_overlap(q, m)
    kinds = [s["kind"] for s in ov["structural"]]
    assert kinds and kinds[0] in ("full", "shape"), kinds


def test_structure_sibling_and_role() -> None:
    # 同类：同关系+同尾，头不同且无上位 → sibling
    q = _feats(结构=[["篮球", "属于", "球类"]])
    m = _feats(结构=[["足球", "属于", "球类"]])
    assert F.feature_overlap(q, m)["structural"][0]["kind"] == "sibling"
    # 同角色：同关系+同头，尾不同
    q2 = _feats(结构=[["判停逻辑", "导致", "未判停"]])
    m2 = _feats(结构=[["判停逻辑", "导致", "误封"]])
    assert F.feature_overlap(q2, m2)["structural"][0]["kind"] == "role"


def test_structure_different_relation_type_no_match() -> None:
    q = _feats(结构=[["A", "导致", "B"]])
    m = _feats(结构=[["A", "属于", "B"]])
    assert F.feature_overlap(q, m)["structural"] == []


# ───────────────────────── 降级与永不抛 ─────────────────────────

def test_overlap_empty_inputs_zero() -> None:
    assert F.feature_overlap(None, _feats(物性=["x"]))["score"] == 0.0
    assert F.feature_overlap(_feats(), _feats())["score"] == 0.0


def test_overlap_never_throws() -> None:
    assert F.feature_overlap({"物性": "不是列表"}, {"结构": "坏"})["score"] == 0.0


def test_is_empty_detects_abstraction_failure() -> None:
    """zhp：'抽象不了的事情'要能被识别出来（留样本复盘）。"""
    assert F.is_empty(None)
    assert F.is_empty(_feats())
    assert not F.is_empty(_feats(物性=["篮球"]))
    assert not F.is_empty(_feats(结构=[["A", "导致", "B"]]))


def test_extract_memory_logs_abstraction_failure(caplog) -> None:
    import logging

    with caplog.at_level(logging.INFO, logger="domain.memory.recall.unified.features"):
        out = F.extract_features_for_memory(
            "嗯嗯", chat_fn=lambda p: json.dumps(
                {"物性": [], "情境": [], "事件": [], "因果": [], "感受": [],
                 "关联": [], "结构": [], "上位": {}}, ensure_ascii=False))
    assert out is None
    assert any("抽不出特征" in r.getMessage() for r in caplog.records)


def test_extract_memory_never_throws() -> None:
    def _boom(p):
        raise RuntimeError("model down")

    assert F.extract_features_for_memory("x", chat_fn=_boom) is None


def test_render_feature_terms_dedup_and_cap() -> None:
    f = _feats(物性=["篮球", "橙色"], 事件=["拍篮球", "拍篮球"],
                结构=[["篮球", "属于", "球类"]])
    terms = F.render_feature_terms(f).split()
    assert terms[0] == "篮球"
    assert terms.count("拍篮球") == 1, "重复点去重"
    assert "球类" in terms, "结构头尾也进检索词"


# ───────────── 关键实体不能漏 / 非关键实体要滤（zhp 12-11）─────────────

def test_stop_points_filtered_from_dims_and_structure() -> None:
    """代词/套话/容器词不进特征点——"我"跟"我"对上不算关联。"""
    raw = json.dumps({
        "物性": ["我", "篮球", "这个东西"], "情境": ["对方"],
        "事件": [], "因果": [], "感受": [], "关联": [],
        "结构": [["我", "导致", "问题"], ["篮球", "导致", "落地"]],
        "上位": {},
    }, ensure_ascii=False)
    f = F.parse_features(raw)
    assert f["物性"] == ["篮球"]
    assert f["情境"] == []
    assert [e[0] for e in f["结构"]] == ["篮球"], "停用点头尾的边一并丢弃"


def test_ensure_key_entities_fills_missing_proper_noun() -> None:
    """'飞书 token 过期导致同步失败'只抽成 [token过期→同步失败] 时，
    实体索引里的'飞书'必须被补回来——下次提'飞书'才召回得到。"""
    feats = _feats(物性=["token授权", "同步失败"],
                   结构=[["token过期", "导致", "同步失败"]])
    out = F.ensure_key_entities(feats, "飞书文档同步失败，token 过期",
                                entities=["飞书"])
    assert "飞书" in out["情境"]


def test_ensure_key_entities_skips_already_present() -> None:
    """实体已作为特征点（或结构边头尾）出现 → 不重复补。"""
    feats = _feats(物性=["飞书文档"], 结构=[["token过期", "导致", "飞书同步失败"]])
    out = F.ensure_key_entities(feats, "飞书", entities=["飞书"])
    assert out["情境"] == []


def test_ensure_key_entities_never_throws() -> None:
    assert F.ensure_key_entities(None, "x", entities=["飞书"]) is None
    # 实体索引不可用（import 失败）→ 原样返回
    out = F.ensure_key_entities(_feats(物性=["篮球"]), "篮球", entities=None)
    assert "篮球" in out["物性"]
