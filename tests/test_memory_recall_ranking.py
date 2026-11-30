"""统一记忆检索的排序与返回（2026-11-30 真实记忆库评测后修的三处）。

背景：用 scripts/eval_recall_build.py 从真实记忆库出了 128 道带强标签的题
（换说法的问题，不是原文片段），scripts/eval_recall_supervised.py 量出按需检索
（recall_memory）前五命中率只有 30%，而两路各自前五的并集能覆盖抽取题的 85%。
逐题看明细，损失来自三处：

1. 预算算了两遍、单位还不一样：检索层按**全文长度**在 1000 字内截断候选，一条
   两千字的合并规则自己就占满，后面的全被截掉；渲染层其实只给每条 200 字摘要。
2. 来源权重（规则 ×1.5、知识 ×1.4）：几条「把几十个话题合在一起」的巨型规则
   向量落在所有话题中心附近，乘上权重后永远排在最前面。
3. 运行时激活度参与排序（向量路的 bonus、终排的可见性衰减）：激活度是 30 分钟
   半衰期的热信号——被召回过的越排越靠前，刚重启的进程里低证据认知一律减半。

修后同一题集：按需检索前五命中率 60%，第一名 48%，无答案问题的误报 89% → 54%；
每一类金标都变好。本文件把这三处锁住。
"""

from __future__ import annotations

import json
import math
import time
from pathlib import Path
from typing import Any

import pytest

_DIM = 8

# BM25 的值取决于语料：查询里的三字片段若出现在一半以上的切片里，FTS5 会把它的
# 区分度记成约 0。词法路的测试都先铺一批不相干的切片，让被查的片段成为「稀有词」。
_DISTRACTORS = [
    "每周五下班前把待办看板上的延期项逐条确认一遍再收工",
    "晨会只同步进展和卡点，不在会上展开讨论细节",
    "实验记录一律写明样本范围、时间窗和口径再下结论",
    "第三方接口的超时时间统一设成八秒并在日志里带上请求编号",
    "改线上配置之前先在测试实例上复现一次同样的现象",
    "数据口径变更必须同步更新文档里的示例查询",
    "评审意见按严重程度分级，阻塞性问题当天闭环",
    "夜间批任务失败后先看最后一条成功记录的时间点",
    "交付物命名带上日期和版本号避免覆盖旧稿",
    "联系人合并前先核对两个来源的标识是否指向同一个人",
    "周报只写结论和下一步，不罗列过程流水",
    "声纹样本入库前先做一次质量检查剔除静音段",
]


def _unit(x: float, y: float) -> list[float]:
    """单位向量 (x, y)：x 是与查询方向的余弦。"""
    return [x, y] + [0.0] * (_DIM - 2)


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    instance_dir = tmp_path / "apps" / "inst-rank"
    (instance_dir / "data" / "memories").mkdir(parents=True)
    import infrastructure.config as cfg

    monkeypatch.setenv("DIGITAL_LIFE_INSTANCE_ID", "inst-rank")
    monkeypatch.setattr(cfg, "get_instance_dir", lambda iid=None: instance_dir)

    import domain.memory.memory.recall.vector as vec
    from domain.memory.memory.recall.unified import attention_cache, fts

    if not fts._detect_fts5():
        pytest.skip("本环境 SQLite 未编入 FTS5")

    vectors: dict[str, list[float]] = {}

    def _fake_embed(text: str) -> list[float] | None:
        return vectors.get((text or "").strip(), [0.0, 0.0, 1.0] + [0.0] * (_DIM - 3))

    monkeypatch.setattr(vec, "_embed_single", _fake_embed)
    monkeypatch.setattr(vec, "_embed_texts", lambda texts: [_fake_embed(t) for t in texts])
    attention_cache.reset_for_test()  # 进程级热信号：进出都清干净，不串到别的测试
    yield {"vec": vec, "vectors": vectors}
    attention_cache.reset_for_test()


def _add(text: str, source: str, vector: list[float] | None, vectors: dict[str, list[float]]) -> int:
    from domain.memory.memory.recall.unified import cognition_store as cs

    if vector is not None:
        vectors[text] = vector
    out = cs.add_cognition_direct(text, source=source)
    assert out["ok"], out
    return int(out["chunk_id"])


def test_a_long_hit_does_not_crowd_out_the_other_results(store: dict[str, Any]) -> None:
    """第一条命中很长（两千字的合并规则），其余命中也必须一起返回。

    修前：检索层按全文长度截断，这一条就占满 recall_memory 的 1000 字预算，
    其余全被截掉——真实记忆库 52 道抽取题里 16 道只返回 1 条。
    """
    from domain.memory.memory.recall.unified.facade import render_breadcrumbs, unified_recall

    for text in _DISTRACTORS:
        _add(text, "lesson", _unit(0.0, 0.0), store["vectors"])

    query = "给浩普发飞书之前要确认接收人是谁"
    store["vectors"][query] = _unit(1.0, 0.0)
    long_text = "给浩普发飞书之前要确认接收人是谁。" + "合并进来的另一条规则。" * 200
    store["vectors"][long_text[:512]] = _unit(0.99, 0.14)  # 认知库只对前 512 字取向量
    long_rule = _add(long_text, "rule", None, store["vectors"])
    near = _add("发飞书之前先确认接收人，接收人不对就撤回重发。" + "撤回后要在群里说明原因并重新核对一遍通讯录再发。" * 8, "lesson", _unit(0.0, 1.0), store["vectors"])
    other = _add("确认接收人之后还要在群里回话并 @浩普。" + "群里回话要带上事项编号和预计完成时间方便对方跟进。" * 8, "insight", _unit(0.0, 1.0), store["vectors"])

    results = unified_recall(query, budget_kind="on_demand", timeout_seconds=8.0)
    ids = [r["chunk_id"] for r in results]

    assert ids[0] == long_rule
    assert near in ids and other in ids, f"长条目把其余命中挤掉了：{ids}"
    assert len(results) >= 3

    # 渲染层保证 limit 条：每条是 200 字摘要，预算下限随条数抬——这里给的 300 字
    # 预算本来只够 1 条，max_items=3 时仍应渲染 3 条
    text = render_breadcrumbs(results, new_entities=None, max_total_chars=300, max_items=3)
    assert f"#{long_rule}" in text and f"#{near}" in text and f"#{other}" in text
    assert "召回 3 条" in text


def test_vector_route_ranks_by_similarity_regardless_of_source(store: dict[str, Any]) -> None:
    """向量路只看相似度，不按来源加权。

    修前 rule ×1.5 / insight ×1.0：余弦 0.80 的规则（0.80×1.5=1.2）压过余弦 0.90
    的洞察。几条把几十个话题合在一起的巨型规则和任何问题都有 0.75–0.8 的相似度，
    于是每一次检索的前几名都是它们。
    """
    from domain.memory.memory.recall.unified.facade import _route_vector

    query = "标注集里系统提示消息该怎么处理"
    store["vectors"][query] = _unit(1.0, 0.0)
    specific = _add("标注集里的系统提示消息要单独成段，不并入对话", "insight", _unit(0.90, math.sqrt(1 - 0.81)), store["vectors"])
    hub = _add("关于浩普的操作偏好、复盘顺序、飞书发送、认知维护、晨检、出报流程的总账", "rule", _unit(0.80, 0.6), store["vectors"])

    ranked = _route_vector(query, max_chars=4000)

    assert ranked, "两条都应过门槛"
    assert ranked[0]["chunk_id"] == specific, [r["chunk_id"] for r in ranked]
    assert all("weight" not in cfg for cfg in store["vec"]._ALL_SOURCES.values())


def test_recall_is_repeatable_and_ignores_runtime_activation(store: dict[str, Any]) -> None:
    """同一问题检索两次结果一致；给某条记忆「加热」也不改变排序。

    修前：被召回过的条目激活度上升，接下来半小时里在向量路最多 ×1.4、终排再乘
    0.5~1.0 的可见性系数——同一会话里反复召回同几条，结果还取决于进程是否刚重启。
    """
    from domain.memory.memory.recall.unified import attention_cache
    from domain.memory.memory.recall.unified.facade import _route_lexical, _route_vector, unified_recall

    query = "云端视觉挂了的时候本地用什么顶上"
    store["vectors"][query] = _unit(1.0, 0.0)
    target = _add("云端视觉挂了就用本地的截图模型顶上", "lesson", _unit(0.92, math.sqrt(1 - 0.92**2)), store["vectors"])
    rival = _add("云端服务挂了的通用处理顺序与联系人口径说明", "rule", _unit(0.70, math.sqrt(1 - 0.49)), store["vectors"])

    first = [r["chunk_id"] for r in unified_recall(query, budget_kind="on_demand", timeout_seconds=8.0)]
    second = [r["chunk_id"] for r in unified_recall(query, budget_kind="on_demand", timeout_seconds=8.0)]
    assert first == second, f"同一问题两次检索结果不同：{first} vs {second}"
    assert first[0] == target

    vector_order = [r["chunk_id"] for r in _route_vector(query, max_chars=4000)]
    lexical_order = [r["chunk_id"] for r in _route_lexical(query, limit=20, passive=False)]
    attention_cache.bump_activation(rival, delta=1.0)  # 把竞争者「加热」到满

    assert [r["chunk_id"] for r in _route_vector(query, max_chars=4000)] == vector_order, "激活度改变了向量路的排序"
    assert [r["chunk_id"] for r in _route_lexical(query, limit=20, passive=False)] == lexical_order, "激活度改变了词法路的排序"
    assert [r["chunk_id"] for r in unified_recall(query, budget_kind="on_demand", timeout_seconds=8.0)] == first, "激活度改变了终排"


def test_unified_recall_returns_at_most_max_results(store: dict[str, Any]) -> None:
    """条数上限由检索层管（_MAX_RESULTS），文本预算由渲染层管——两边各管一件事。"""
    from domain.memory.memory.recall.unified import facade

    query = "周会之前要把看板上的延期项逐条过一遍"
    store["vectors"][query] = _unit(1.0, 0.0)
    people = ["小王", "小李", "小张", "小周", "小陈", "小刘"]
    things = ["报表脚本", "爬虫任务", "对账单", "库存快照", "客服工单", "权限申请", "模型评测", "素材整理"]
    for i in range(30):  # 文本和向量都各不相同，免得被认知库的去重挡掉
        cos = 0.95 - i * 0.008
        text = f"周会之前要把看板上的延期项逐条过一遍，{people[i % 6]}负责的{things[i % 8]}要单独说明"
        _add(text, "lesson", _unit(cos, math.sqrt(1 - cos * cos)), store["vectors"])

    results = facade.unified_recall(query, budget_kind="on_demand", timeout_seconds=8.0)

    assert 0 < len(results) <= facade._MAX_RESULTS


def test_superseded_memory_stays_out_of_results(store: dict[str, Any], caplog: pytest.LogCaptureFixture) -> None:
    """被取代的旧说法不能以任何一条路回到结果里。

    取代一条认知后，新认知的 derived_from 里挂着被它取代的旧说法。三条可能的回流路：
    ① 扩散路的 fetch_derived_upstream / fetch_temporal_neighbors 不过滤状态——旧说法
       借着「扩散」回来（另两个取邻居函数过滤了，但名单比主路少一个 'challenged'）；
    ② 被动联想每轮都带 center_time，为此向量路连已废止的条目一起取，再靠时序过滤筛——
       而时序过滤只认 valid_at / invalid_at；活库里一半被取代的行没有 invalid_at（早期
       写入路径没写），它们借着「在该时刻有效」回来，和现行说法并排出现；
    ③ 取邻居函数内部出错时返回空列表，看起来只是「没有邻居」——所以这里同时盯日志。
    """
    from domain.memory.memory.recall.unified import cognition_store as cs, spread
    from domain.memory.memory.recall.unified.facade import unified_recall

    old_text = "周报只在周五下午发，发给浩普一个人"
    store["vectors"][old_text[:512]] = _unit(1.0, 0.0)
    old = _add(old_text, "rule", None, store["vectors"])
    new_text = "周报改为周五上午发，发到项目群并 @浩普"
    store["vectors"][new_text] = _unit(1.0, 0.0)  # 接班认知入库时就取向量，要先登记好
    out = cs.supersede_one(old, new_text)
    assert out["ok"], out
    new = int(out["new_id"])

    db = store["vec"]._get_db()
    try:  # 前提：旧说法确实挂在新认知的诞生链上
        row = db.execute("SELECT cognition_state, supersede_by FROM chunks WHERE id=?", (old,)).fetchone()
        chain = db.execute("SELECT derived_from FROM chunks WHERE id=?", (new,)).fetchone()[0]
        # 再放一条「经历」进新认知的诞生链：被动联想不该把它带出来
        exp = dict(db.execute("SELECT * FROM chunks WHERE id=?", (new,)).fetchone())  # 照一条现成的行改，免得漏掉非空列
        exp.update(id=None, source="digest_segment", text="周五下午发周报之前先核对一遍数据。", phase="experience",
                   cognition_state="active", created_at=time.time(), freshness=1.0, derived_from="[]",
                   session_id="sess-1", segment_index=1, supersede_by=None, embedding=None)
        db.execute(f"INSERT INTO chunks ({', '.join(exp)}) VALUES ({', '.join('?' * len(exp))})", tuple(exp.values()))
        exp_id = db.execute("SELECT MAX(id) FROM chunks").fetchone()[0]
        db.execute("UPDATE chunks SET derived_from=? WHERE id=?", (_dumps([old, exp_id]), new))  # 诞生链上：旧说法 + 一条经历
        db.commit()
    finally:
        db.close()
    assert row["cognition_state"] == "replaced" and row["supersede_by"] == new and old in _ids(chain)

    with caplog.at_level("DEBUG", logger="domain.memory.recall.unified.spread"):
        upstream = {c["chunk_id"] for c in spread.fetch_derived_upstream(new)}
        spread.fetch_temporal_neighbors(new)
        spread.fetch_entity_neighbors(new)
        spread.fetch_semantic_neighbors(new)
        spread_ids = {c["chunk_id"] for c in spread.spread_with_semantics([new], depth=2, semantic_top_k=3)}
    assert not [r for r in caplog.records if "failed" in r.getMessage()], "取邻居函数内部报错被吞掉了"
    assert exp_id in upstream, "存活的经历仍在诞生链上（扩散模块本身不限类型）"
    assert old not in upstream, "被取代的旧说法不应再从诞生链回来"
    assert old not in spread_ids

    # ② 把旧说法的失效时间抹掉，模拟活库里那样的老行；首次检索时会被补上（migration 的懒回填）
    db = store["vec"]._get_db()
    try:
        db.execute("UPDATE chunks SET invalid_at=NULL WHERE id=?", (old,))
        db.commit()
    finally:
        db.close()
    from domain.memory.memory.recall.unified import migration

    migration._backfill_done = False  # 回填是单进程一次；让它再跑一遍
    query = "周报现在什么时候发、发给谁"
    store["vectors"][query] = _unit(1.0, 0.0)
    with caplog.at_level("DEBUG", logger="domain.memory.recall.unified.spread"):
        passive = unified_recall(query, budget_kind="passive", cognition_only=True, center_time=time.time(), timeout_seconds=8.0)
        on_demand = unified_recall(query, budget_kind="on_demand", timeout_seconds=8.0)
    passive_ids = {r["chunk_id"] for r in passive}
    assert new in passive_ids, passive_ids
    assert old not in passive_ids and old not in {r["chunk_id"] for r in on_demand}, "被取代的旧说法回到了结果里"
    assert not [r for r in caplog.records if "failed" in r.getMessage()], "取邻居函数内部报错被吞掉了"

    db = store["vec"]._get_db()
    try:
        invalid_at = db.execute("SELECT invalid_at FROM chunks WHERE id=?", (old,)).fetchone()[0]
    finally:
        db.close()
    assert invalid_at, "被取代的旧说法应已补上失效时间"


def _ids(raw: str) -> list[int]:
    return [int(i) for i in json.loads(raw or "[]")]


def _dumps(ids: list[int]) -> str:
    return json.dumps(ids)
