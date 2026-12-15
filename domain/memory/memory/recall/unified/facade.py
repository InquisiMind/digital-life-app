"""P2 — 统一记忆检索面 (single facade)。

设计:
- specs/002-unified-memory/contracts/contracts.md §1
- specs/002-unified-memory/plan.md §Implementation Approach / P2

三路融合 + 硬时间上限:
  Route V: 向量语义(domain.memory.memory.recall.vector.recall)
  Route K: FTS5 BM25(domain.memory.memory.recall.unified.fts)
  Route E: attention_tokens 提权(从 entity_index 抽 entity + 给 chunks 加权)
+ 时序邻居候选(P3 才完整启用 session_id/segment_index,P2 暂不产)
+ RRF 融合打分 = Σ 1/(k + rank_in_route),k=_RRF_K
+ 硬时间上限(wait(timeout)) 超时返回已完成部分;掉队路由不再被 with-exit
  join 拖尾(2026-12-10 超时修真——超时的真实含义=等待上限本身)
+ routes 子集选择(2026-12-10): 同步道 {"lexical"} 毫秒级零网络;向量道
  {"vector"} 后台异步道专用(zhp 契约「召回零点几秒,带 LLM 的异步」)

任一路失败 → 降级到下一路;全部失败 → 返回 [] 让常驻层兜底(FR-001)。
消费侧:
- infrastructure.ai.agent._inject_entity_recall
- domain.lifecycle.heartbeat._build_memory_context
- interfaces.tools.sense_tools(recall_memory)
"""

from __future__ import annotations

import contextvars
import logging
import os
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait
from typing import Any, Literal

from domain.memory.memory.recall.unified import fts
from domain.memory.memory.recall.unified.slice import horizon_for_source

logger = logging.getLogger("domain.memory.recall.unified")


def _cosine_primary_enabled() -> bool:
    """显式检索道余弦主序灰度（DL_RECALL_COSINE_PRIMARY=1；默认关=全链零行为）。

    只在 cognition_only=False（recall_memory 显式检索/深挖）生效——撤回证据
    （signal_path_run4）测的是被动注入道，LME 18.2→79.5 测的是显式检索形态，
    两道分开灰度。开关由 zhp 亲自拨（2026-12-10 口径）。"""
    return os.environ.get("DL_RECALL_COSINE_PRIMARY") == "1"

# RRF 常数 + 预算
# k=5 让分数阶梯化更强: rank=0 → 0.17, rank=1 → 0.14, rank=2 → 0.11
# sin valor 0.08 压到很低 → 用户看到的"经历摘要 score=0.08"真的是低相关的
_RRF_K = 5
_DEFAULT_TIMEOUT = 12.0  # vector embedding 冷启动需 ~8s, 留足空间避免向量路永远 silent fail
# （该上限只影响显式全量调用方: 主动 recall_memory / refiner 等;被动注入
#   同步道已按 routes={"lexical"} 零网络,向量道在后台线程不赶时间——
#   12-10 zhp 契约「同步召回零点几秒,带 LLM/网络的异步」）
_MAX_ROUTES = 3  # 向量 / 词法 / 注意力
_MAX_PARALLEL_QUERIES = 4  # 多条查询并发检索的并发上限（对话里的自动联想至多 4 条）


def _submit_with_context(pool: ThreadPoolExecutor, fn: Any, /, *args: Any, **kwargs: Any) -> Future:
    """把任务连同调用方的上下文一起提交到线程池。

    线程池里的线程看不到调用线程的 ContextVar——实例身份、会话 id 都放在那里。
    不带上下文的话，路由函数在线程里解析出来的是"环境变量 / 默认实例"：实例进程
    靠环境变量侥幸正确，一个进程承载多个实例时（master 统一执行、控制台按实例查询）
    就落到别的实例的库上。每次提交各拷一份上下文（同一个 Context 对象不能被两个
    线程同时 run）。
    """
    return pool.submit(contextvars.copy_context().run, fn, *args, **kwargs)

BudgetKind = Literal["resident", "passive", "on_demand"]

# 候选深度与返回上限。文本预算不在这里做：消费侧看到的是 render_breadcrumbs 渲染出的
# 面包屑（每条 200 字摘要），检索层若再按**全文长度**截一遍，口径对不上——2026-11-30
# 评测实证（scripts/eval_recall_supervised.py，真实记忆库 128 题）：一条两千字的合并
# 规则按全文计就占满 recall_memory 的 1000 字预算，抽取类 52 题里 16 题只返回 1 条；
# 两路各自前五的并集能覆盖 85%，融合后只交出 35%。检索层只管「排好序、最多返回多少条」，
# 渲染层按它自己的单位（每条摘要）管预算——预算只在一处做。
_ROUTE_DEPTH = 20  # 每路各取多少候选进入融合（与输出预算无关）
_MAX_RESULTS = 20  # 一次检索最多返回多少条
# 一条面包屑的最大长度：头部约 80 + 正文摘要 200 + 背景/理由各 140（见 render_breadcrumbs）
_BREADCRUMB_ENTRY_MAX_CHARS = 560


# ───────────────── subroute primitives ─────────────────

# 词法路门槛（BM25 分值随语料与查询长度变化，不是一个跨查询可比的绝对量）：
#   · 被动联想（每轮自动注入）沿用既有绝对门槛——宁缺勿滥，行为不变；
#   · 按需检索（agent 主动 recall_memory）用相对门槛截掉长尾：保留与本次查询
#     最强命中同一量级的命中 + 一个近零地板。2026-11-26 活库实测：词法路修通后
#     多条明显相关的命中落在 2.85~2.95，被 3.0 绝对门槛切掉。
_LEXICAL_PASSIVE_MIN_SCORE = 3.0
_LEXICAL_RELATIVE_FLOOR = 0.2
_LEXICAL_ABSOLUTE_FLOOR = 0.5
# 最低终排分门槛（V6 #4）：RRF k=5 下，只被一路命中时要排进该路前五才保留
# （第 5 名 = 1/10），被两路同时命中时名次可以更深。被动联想在 agent 侧另有
# _PASSIVE_MIN_WEIGHTED（0.18）的注入门槛。
# 2026-11-30 之前这里按「可见性衰减之前」的分数判定，衰减再把长期无证据的认知
# 排序分乘 0.5~1.0；衰减已整体移除（真实题集上它让按需检索前五命中率少 11 个点，
# 且乘的是 30 分钟热信号——刚重启的进程里所有低证据认知一律减半），排序与筛选
# 现在是同一个分数。
MIN_FINAL_SCORE = 0.10


def _route_vector(query: str, *, extra_context: str = "", max_chars: int, include_obsolete: bool = False) -> list[dict]:
    """向量语义路 — 调 recall_structured 拿 list[dict](含真实 chunk_id)。
    返回 [{chunk_id, score, source, text}]。
    (P2 修复: 原本走 recall() 字符串解析导致 chunk_id 全 -1、RRF 对应不上。)
    """
    try:
        from domain.memory.memory.recall.vector import recall_structured
        hits = recall_structured(query, extra_context=extra_context, max_total_chars=max_chars, include_obsolete=include_obsolete)
    except Exception as e:
        logger.warning("vector route failed (will degrade): %s", e)
        return []
    if not hits:
        return []
    # 加上 metadata 让 lexical bonus 路径与 vector 共享同一字段
    # freshness 接入 vector 路 (Zero audit 2026-08-18): 原状是 vector 路完全时间盲,
    #   一个月前和今天的认知同等权重。bonus 乘法融入 score * (1 + bonus), 避免 bonus
    #   压过语义相关性。
    # 运行时激活度不进排序 (2026-11-30 移除，原先 bonus = 0.4*activation + …)：
    #   激活度是 30 分钟半衰期的热信号，被召回过的条目会在接下来半小时里越排越靠前
    #   ——同一会话里反复召回同几条（回音），结果还取决于「之前查过什么」和进程是否
    #   刚重启，同一问题两次检索可以不一样。真实题集上它和 unified_recall 里的可见性
    #   衰减一起，让按需检索前五命中率少了 11 个百分点。
    # 批量加载 freshness + phase from chunks 表
    chunk_ids = [int(h.get("chunk_id", -1)) for h in hits if int(h.get("chunk_id", -1)) >= 0]
    meta_map: dict[int, dict] = {}
    if chunk_ids:
        try:
            from domain.memory.memory.recall.vector import _get_db as _get_vec_db
            db = _get_vec_db()
            try:
                placeholders = ",".join("?" * len(chunk_ids))
                rows = db.execute(
                    f"""SELECT id, freshness, phase, horizon, created_at
                        FROM chunks WHERE id IN ({placeholders})""",
                    tuple(chunk_ids),
                ).fetchall()
                for r in rows:
                    meta_map[r["id"]] = {
                        "freshness": float(r["freshness"] or 0.0),
                        "phase": r["phase"] or "experience",
                        "horizon": r["horizon"] or "",
                        "created_at": float(r["created_at"] or 0),
                    }
            finally:
                db.close()
        except Exception as meta_e:
            logger.debug("vector route: meta load failed (bonus skipped): %s", meta_e)

    out: list[dict] = []
    for h in hits:
        cid = int(h.get("chunk_id", -1))
        meta = meta_map.get(cid, {})
        freshness = meta.get("freshness", h.get("freshness", 0.0))
        phase = meta.get("phase", h.get("phase", "experience"))

        # bonus 公式与 lexical 路一致：只看新鲜度
        bonus = 0.2 * freshness
        if phase == "cognition":
            bonus += 0.05

        raw_score = float(h.get("score", 0.0))
        # 乘法融入: bonus 不改变 score 的相对量纲, 只是让新鲜的认知微提
        adjusted_score = raw_score * (1.0 + bonus)

        out.append({
            "chunk_id": cid,
            "score": adjusted_score,
            "source": h.get("source", ""),
            "source_kind": "",
            "text": h.get("text", ""),
            "meta_phase": phase,
            # horizon 存续层 (2026-11-15 短/长两层): 老行空值按 source 兜底派生
            "horizon": (meta.get("horizon")
                        if meta.get("horizon") in ("short", "long")
                        else horizon_for_source(h.get("source", ""))),
            "meta_payload": h.get("payload"),  # V3 #3: 透传 payload 给 render_breadcrumbs
            "meta_created_at": meta.get("created_at", h.get("created_at", 0)),  # V6 #6
            "_route": "vector",
        })
    return out[:20]


def _route_lexical(query: str, *, limit: int, passive: bool = False) -> list[dict]:
    """词法 BM25 路。返回 [{chunk_id, score(-bm25), source, text}]。

    passive=True（每轮自动注入）用绝对门槛；否则按本次查询最强命中做相对截尾。
    """
    try:
        hits = fts.fts_search(query, limit=limit)
    except Exception as e:
        logger.warning("lexical route failed (will degrade): %s", e)
        return []
    if not hits:
        return []

    if passive:
        floor = _LEXICAL_PASSIVE_MIN_SCORE
    else:
        floor = max(_LEXICAL_ABSOLUTE_FLOOR, _LEXICAL_RELATIVE_FLOOR * max(s for _c, s in hits))
    hits = [(cid, score) for cid, score in hits if score >= floor]
    if not hits:
        return []

    # 拉对应 chunk 行 + source
    try:
        from domain.memory.memory.recall.vector import _get_db as _get_vec_db
        db = _get_vec_db()
        try:
            ids = tuple(cid for cid, _ in hits)
            placeholders = ",".join("?" * len(ids))
            rows = db.execute(
                # 这里读的是排序要用的静态字段；激活度（运行时热信号）不参与排序。
                # V6 #7: 加 created_at 透传给 render_breadcrumbs
                # 2026-12-11: 加 payload —— 特征车道（features_lane.feature_rerank）
                # 要在同步词法道就地拿到记忆特征做结构对撞。
                f"""SELECT id, source, text, phase, freshness, horizon,
                          cognition_state, derived_from, entity_links, created_at,
                          payload
                   FROM chunks WHERE id IN ({placeholders})""",
                ids,
            ).fetchall()
            meta_by_id = {
                r["id"]: {
                    "source": r["source"],
                    "text": r["text"],
                    "phase": r["phase"] or "experience",
                    "freshness": float(r["freshness"] or 0.0),
                    "horizon": r["horizon"] or "",
                    "cognition_state": r["cognition_state"] or None,
                    "derived_from": r["derived_from"] or "[]",
                    "entity_links": r["entity_links"] or "[]",
                    "created_at": float(r["created_at"] or 0),  # V6 #7
                    "payload": r["payload"],
                }
                for r in rows
            }
        finally:
            db.close()
    except Exception as e:
        logger.warning("lexical route: failed to load chunk text: %s", e)
        meta_by_id = {}

    out: list[dict] = []
    for cid, score in hits:
        meta = meta_by_id.get(cid, {})
        # E2E 修复: lexical base + 新鲜度 bonus,
        # 让刚写进来的晋升认知/项目/待办能挤进 RRF top(没这个 bonus 时新切片
        # 因 base score 低、被高频老对话挤出)。与向量路一致，不含激活度。
        bonus = 0.2 * meta.get("freshness", 0.0)
        if meta.get("phase") == "cognition":
            bonus += 0.05
        out.append({
            "chunk_id": cid,
            "score": float(score) + bonus,
            "source": meta.get("source", ""),
            "source_kind": "",
            "text": meta.get("text", ""),
            "meta_phase": meta.get("phase", "experience"),
            "horizon": (meta.get("horizon")
                        if meta.get("horizon") in ("short", "long")
                        else horizon_for_source(meta.get("source", ""))),
            "meta_created_at": meta.get("created_at", 0),  # V6 #7
            # 特征车道对撞用（同步词法道就地可算，零网络）
            "meta_payload": meta.get("payload"),
            "_route": "lexical",
        })
    return out


def _boost_attention(
    candidates: list[dict],
    *,
    attention_tokens: list[str],
    boost_delta: float = 0.15,
) -> list[dict]:
    """Route E:attention_tokens 命中 → chunk 文本里命中之一 → 提权。
    P4 扩展: 也检查 chunk 的 entity_links — query 含 entity_link 词时 boost。

    防误伤策略 (review 2026-07-23 #5, 中文子串误伤):
      · len(token) == 2  → 严格整词匹配 (吃苹果 vs 苹果公司)
      · len(token) == 3  → 子串允许, 但要求无相邻汉字组成更长的常见词
      · len(token) >= 4  → 子串匹配 (实体名几乎不会误伤)

    加分档:
      · 整词命中 (含 token==2/3 边界)  → +0.15
      · 子串命中 (len>=4)              → +0.15
      · 子串命中 (len==3 但跨边界)      → +0.10
      · 不命中                          → 0
    """
    if not attention_tokens:
        return candidates

    import re as _re
    # 中文字符匹配 (CJK Unified Ideographs + 常用扩展)
    _cjk = _re.compile(r"[\u4e00-\u9fff]")

    def _strict_whole_match(token: str, text: str) -> bool:
        """2-3 字 token, 仅当 token 作为独立词出现在 text 中才匹配。
        判据: token 从文本起始位置出现, 或前/后 1 字符是非 CJK (空格/半角符号/数字等),
        或 token 紧邻标点/英文。简单边界规则即可挡 "吃[苹果]" 命中 "[苹果]公司" 这类。
        """
        idx = 0
        while True:
            pos = text.find(token, idx)
            if pos < 0:
                return False
            before_ok = pos == 0 or not _cjk.match(text[pos - 1])
            after_ok = (pos + len(token) >= len(text)) or not _cjk.match(text[pos + len(token)])
            if before_ok and after_ok:
                return True
            idx = pos + 1

    lowered_tokens = [(t, t.lower()) for t in attention_tokens if t]
    if not lowered_tokens:
        return candidates

    for c in candidates:
        text = (c.get("text") or "").lower()
        if not text:
            c.setdefault("matched_attention_token", None)
            continue

        best_score_add = 0.0
        matched_original = None
        for orig_tok, tok in lowered_tokens:
            tlen = len(tok)
            if tlen < 2:
                continue
            if tlen == 2 or tlen == 3:
                # 短 token 严格整词: 防"吃苹果"vs"苹果公司"
                if _strict_whole_match(tok, text):
                    if boost_delta > best_score_add:
                        best_score_add = boost_delta
                        matched_original = orig_tok
                elif tlen == 3 and tok in text:
                    # 长度 3 的子串匹配可以接受但低 boost
                    if 0.10 > best_score_add:
                        best_score_add = 0.10
                        matched_original = orig_tok
            else:
                # 长实体 (>=4): 子串误伤概率极低, 接受
                if tok in text:
                    if boost_delta > best_score_add:
                        best_score_add = boost_delta
                        matched_original = orig_tok

        c["score"] += best_score_add
        c["matched_attention_token"] = matched_original
    return candidates


# ───────────────── RRF 融合 + 去重 ─────────────────

def _rrf_fuse(
    routes: dict[str, list[dict]],
    *,
    k: int = _RRF_K,
) -> list[dict]:
    """倒数排名融合。同 chunk_id 的候选合并/RRF 打分。
    chunk_id == -1 表示无 id(vector 路只产文本),按文本指纹去重。
    """
    # 收每个候选: rr contribution + 维持原 score 作 release-time tiebreaker
    fused: dict[Any, dict] = {}
    for route_name, items in routes.items():
        # route 内按 score 排序分 rank,rank=0 最高
        sorted_items = sorted(items, key=lambda x: x.get("score", 0.0), reverse=True)
        for rank_i, c in enumerate(sorted_items):
            key = c["chunk_id"] if c.get("chunk_id", -1) >= 0 else _texthash(c.get("text", ""))
            contribution = 1.0 / (k + rank_i + 1)
            if key not in fused:
                fused[key] = {
                    "chunk_id": c.get("chunk_id", -1),
                    "text": c.get("text", ""),
                    "source": c.get("source", ""),
                    "source_kind": c.get("source_kind", ""),
                    "rrf_score": 0.0,
                    "routes": [],
                    "matched_attention_token": c.get("matched_attention_token"),
                    "max_route_score": c.get("score", 0.0),
                    "meta_phase": c.get("meta_phase", "experience"),
                    # V3 #3: 透传 payload (premise/rationale) 到 render_breadcrumbs
                    "payload": c.get("payload") or c.get("meta_payload"),
                    # V6 #6: 透传 created_at 给 render_breadcrumbs 显示认知年龄
                    "created_at": c.get("created_at") or c.get("meta_created_at", 0),
                    # 余弦主序灰度用：向量路名次（1/(k+rank+1)，名次越前越大；
                    # 未进向量路=0 排在所有向量命中之后）。lab ml_recall v2.1 同款。
                    "_vec_rank": 0.0,
                }
            if route_name == "vector" and fused[key]["_vec_rank"] == 0.0:
                fused[key]["_vec_rank"] = contribution
            fused[key]["rrf_score"] += contribution
            fused[key]["routes"].append(route_name)
            fused[key]["max_route_score"] = max(
                fused[key]["max_route_score"], c.get("score", 0.0)
            )
            # 文本/source 优先取有 id 的精确来源
            if c.get("chunk_id", -1) >= 0:
                fused[key]["text"] = c.get("text", "") or fused[key]["text"]
                fused[key]["source"] = c.get("source", "") or fused[key]["source"]

    # 排序:主键 RRF,次键 route score
    out = sorted(
        fused.values(),
        key=lambda x: (x["rrf_score"], x["max_route_score"]),
        reverse=True,
    )
    return out


def _texthash(text: str) -> str:
    import hashlib
    return hashlib.md5((text or "")[:200].encode("utf-8")).hexdigest()


# ───────────────── breadcrumb renderer ─────────────────

_SOURCE_LABELS = {
    "vector": "语义",
    "conversation": "对话",
    "digest_session": "经历摘要",
    "digest_segment": "段叙事",
    "digest_day": "日摘要",
    "digest_week": "周摘要",
    "rules": "行为规则",
    "lessons": "教训",
    "self_knowledge": "自我认知",
    "context": "上下文",
    "identity": "自我",
    "journal": "日记",
    "notes": "笔记",
    "him": "用户",
    "work": "工作",
    "goals": "目标",
    "plans": "计划",
    "restate": "复述经历",
}


def _label_of(source: str) -> str:
    return _SOURCE_LABELS.get(source, source.upper() if source else "记忆")


def _route_icon(route_name: str) -> str:
    if route_name == "vector":
        return "🔍"
    if route_name == "lexical":
        return "📅"
    return "🔗"


def render_breadcrumbs(
    results: list[dict],
    *,
    new_entities: list[str] | None = None,
    max_total_chars: int = 1500,
    max_items: int | None = None,
) -> str:
    """把 unified_recall 结果渲染成面包屑,注入 agent.messages 用。
    语义要兼容既有 _inject_entity_recall 的 🎯/🔍 标注(spec §User Story 2)。

    V3 (2026-07-23 #3): 若该 result 带 payload.premise/rationale, 追加背景条目让
    model 看到决策推理链路(Zero 反馈"醒来后必须重新推导才能确认前提没变"的修复点).

    文本预算只在这里做（每条是一段 200 字摘要，不是全文）。max_items 给了就保证渲染到
    这么多条：预算下限抬到 max_items × 单条上限，不让「返回 5 条」被字符预算截成 4 条。
    """
    if not results:
        return ""

    budget = max_total_chars
    if max_items:
        budget = max(budget, max_items * _BREADCRUMB_ENTRY_MAX_CHARS)

    # 头一行身兼两职：归因（框架自动注入，非模型发起——2026-10-20 zhp）+ 渠道。
    # 2026-12-01 合并此前「框架自动注入·联想推荐」+「联想命中—统一召回」两行重复头。
    lines = ["[自动联想 · 框架注入]"]
    total = 0
    shown = 0
    import json as _j
    for r in results:
        if total >= budget or (max_items is not None and shown >= max_items):
            break
        # icon:优先按 route(已融合过)
        route_names = r.get("routes") or ["vector"]
        # 第一图标优先 attention_match,其次 vector,再 lexical
        if r.get("matched_attention_token"):
            icon = "🎯"
        else:
            icon = _route_icon(route_names[0])
        label = _label_of(r.get("source", ""))
        score = r.get("rrf_score", 0.0)
        body = (r.get("text") or "")[:200].replace("\n", " ")
        if not body:
            continue
        # V6 #6: 加 chunk_id + created_at 到每条面包屑
        # chunk_id 让模型可以直接 supersede_memory / mark_obsolete / delete_cognition
        # created_at 让模型判断认知新旧
        cid = r.get("chunk_id", "?")
        created_raw = r.get("created_at") or r.get("meta_created_at") or 0
        if isinstance(created_raw, (int, float)) and created_raw > 0:
            import time as _bt
            age_days = int((_bt.time() - created_raw) / 86400)
            age_tag = f"{age_days}d前" if age_days > 0 else "今天"
        else:
            age_tag = "?"
        # 命中的 attention token 标注
        match_tag = ""
        if r.get("matched_attention_token"):
            match_tag = f" [命中:{r['matched_attention_token']}]"
        # horizon 存续层标注 (2026-11-15 短/长两层): 让模型知道每条命中的时效
        # 属性——长期=可依赖的知识, 短期=现场事实(可能已过期)。
        hz = (r.get("horizon")
              if r.get("horizon") in ("short", "long")
              else horizon_for_source(r.get("source", "")))
        layer_tag = "长期" if hz == "long" else "短期"
        # V6: 不暴露 score 给模型 — 模型读文本内容自己判断质量, 数字反而干扰
        entry = f"- {icon}[{label}·{layer_tag}] #{cid} ({age_tag}){match_tag} {body}"
        lines.append(entry)
        total += len(entry)
        # V3 #3: 若该 result 带 payload.premise 或 .rationale → 追加背景条目
        payload = r.get("payload")
        if not payload and r.get("meta_payload"):
            # 不同路径的存储 key 不一, 双看
            try:
                payload = _j.loads(r["meta_payload"]) if isinstance(r["meta_payload"], str) else r["meta_payload"]
            except Exception:
                payload = None
        if isinstance(payload, dict):
            premise = payload.get("premise")
            rationale = payload.get("rationale")
            if premise:
                p_line = f"    · 背景: {(str(premise)[:140]).strip()}"
                lines.append(p_line)
                total += len(p_line)
            if rationale:
                rat_line = f"    · 理由: {(str(rationale)[:140]).strip()}"
                lines.append(rat_line)
                total += len(rat_line)
        shown += 1

    if shown == 0:
        return ""

    # 遥测尾巴只留 affordance（1201 zhp：命中哪些实体/召回几条是检索内部信息，
    # 条数与列表自明——模型只欠一句「想要更多怎么拿」）
    lines.append("(如需更多调 recall_memory('关键词'))")
    return "\n".join(lines)


# ───────────────── main facade ─────────────────

def unified_recall(
    query: str,
    *,
    extra_context: str = "",
    attention_tokens: list[str] | None = None,
    exclude_chunk_ids: set[int] | None = None,
    budget_kind: BudgetKind = "passive",
    timeout_seconds: float = _DEFAULT_TIMEOUT,
    scene_hint: str | None = None,
    cognition_only: bool = False,
    center_time: float | None = None,
    horizon: str | None = None,
    routes: set[str] | None = None,
    query_features: dict | None = None,
) -> list[dict]:
    """统一记忆检索入口。详见模块 docstring。

    cognition_only=True (联想路径): 只召回认知(rules/lessons/knowledge/promoted),
      不召回经历(digest/conversation) → 联想注入的是精华不是噪音。
    cognition_only=False (recall_memory 工具): 全局检索,包括经历 + 认知 →
      模型有明确检索意图时深挖。

    routes (2026-12-10 zhp 契约「召回不阻塞,带 LLM 的异步」): 路由子集选择,
      {"vector","lexical"} 缺省=双路;{"lexical"}=本地词法快径(零网络,毫秒级,
      被动注入同步道专用);{"vector"}=纯语义道(后台异步道专用)。单路直跑
      不过池——快径没有超时戏可演。

    center_time (P4 时序感知): 给定一个时间戳,只召回该时刻有效的认知切片。
      过滤逻辑: valid_at <= center_time 且 (invalid_at IS NULL 或 invalid_at > center_time)。
      None = 不过滤(向后兼容)。

    horizon 存续层 (2026-11-15 zhp 统一规划): 'short'=只召回短期记忆(现场事实/
      临时状态/经历), 'long'=只召回长期记忆(知识/规则/教训), None=两层都召回。

    query_features (2026-12-11 zhp 特征回忆): 查询侧特征 dict（六维+结构+上位，
      由 features_lane 上一轮异步抽好）。给了就在终排前与候选的 payload["features"]
      对撞加成（feature_overlap；结构相似四档），None=零行为。不进同步道热路径
      ——抽特征本身是异步的，这里只做本地匹配。

    返回 list[dict]（按相关度排好序，至多 _MAX_RESULTS 条；文本预算由 render_breadcrumbs 管）:
      chunk_id, text, source, source_kind, rrf_score, routes[],
      matched_attention_token(None 或 str), max_route_score
    (消费侧 render_breadcrumbs 决定怎么展示给 model。)
    """
    if not query or not query.strip():
        return []

    # 时效事实不进被动联想 (2026-11-15 zhp 两层纪律): cognition_only=每轮
    # 被动注入路径, 缺省只出长期记忆——短期(时效事实)靠显式查询取(recall_memory
    # 可 horizon='short'), 过期自动退场。调用方显式给 horizon 时不覆盖。
    if cognition_only and horizon is None:
        horizon = "long"

    # P3 T034: 懒 backfill 历史 chunks(单进程一次)。失败不阻塞检索。
    try:
        from domain.memory.memory.recall.unified.migration import (
            backfill_slice_fields_if_needed,
        )
        backfill_slice_fields_if_needed()
    except Exception:
        pass

    exclude = exclude_chunk_ids or set()

    # cognition_only 模式: 联想路径只召回认知, 不召回经历
    # 认知 source: rule/rule/lesson/lessons/insight/fact/knowledge/project + phase=cognition
    # 同时支持单复数(历史混存, 2026-07-23 标准化后是单数但兼容老的复数 chunk)
    _COGNITION_SOURCES = {
        "rule", "rules", "lesson", "lessons", "insight", "fact",
        "knowledge", "project",
    }

    def _filter_cognition(items: list[dict]) -> list[dict]:
        if not cognition_only:
            return items
        return [c for c in items
                if c.get("source", "") in _COGNITION_SOURCES
                or c.get("meta_phase", "") == "cognition"]

    # 1. 双路并发,各在未来里跑;超时返回已完成部分(检索非阻断点 FR-001/FR-104)
    routes_raw: dict[str, list[dict]] = {}

    _is_passive = budget_kind == "passive"
    _qf_terms = ""
    if query_features:
        try:
            from domain.memory.memory.recall.unified.features import render_feature_terms

            _qf_terms = render_feature_terms(query_features, cap=8)
        except Exception:
            _qf_terms = ""

    def _run_vector():
        _incl_obs = center_time is not None  # P4: center_time 需要召回已被 supersede 的旧认知
        # recall_structured 按 200 字切片计预算：_ROUTE_DEPTH 条 = _ROUTE_DEPTH × 200
        return _filter_cognition(_route_vector(query, extra_context=extra_context, max_chars=_ROUTE_DEPTH * 200, include_obsolete=_incl_obs))
    def _run_lexical():
        # 特征词混进词法查询（zhp 12-11「对问题抽象成特征再匹配」；实验室实测
        # 有效形态见 results/signature_axis_eval.json：换实体同操作 10 题，纯字面
        # 0/10，特征词混入 6/10）。只在调用方给了 query_features 时生效。
        _q = f"{query} {_qf_terms}".strip() if _qf_terms else query
        return _filter_cognition(_route_lexical(_q, limit=_ROUTE_DEPTH, passive=_is_passive))

    route_defs: dict[str, Any] = {}
    _selected = routes or {"vector", "lexical"}
    if "vector" in _selected:
        route_defs["vector"] = _run_vector
    if "lexical" in _selected:
        route_defs["lexical"] = _run_lexical
    if not route_defs:
        return []

    if len(route_defs) == 1:
        # 单路直跑（零池零超时开销）。快径=纯本地词法毫秒级;纯向量道专用在
        # 后台线程（调用方自己不赶时间,超时戏免演——失败/慢都是后台自担）。
        (_name, _fn), = route_defs.items()
        try:
            routes_raw[_name] = _fn()
        except Exception as e:
            logger.warning("route %s raised (will skip): %s", _name, e)
            routes_raw[_name] = []
    else:
        pool = ThreadPoolExecutor(max_workers=_MAX_ROUTES, thread_name_prefix="recall-route")
        futures = {name: _submit_with_context(pool, fn) for name, fn in route_defs.items()}
        try:
            done, not_done = wait(futures.values(), timeout=timeout_seconds)
            # 把 done 的对应结果取出
            for name, fut in futures.items():
                if fut in done:
                    try:
                        routes_raw[name] = fut.result()
                    except Exception as e:
                        logger.warning("route %s raised (will skip): %s", name, e)
                        routes_raw[name] = []
                else:
                    logger.warning(
                        "route %s timed out after %.1fs (degraded)", name, timeout_seconds
                    )
                    fut.cancel()
                    routes_raw[name] = []
        finally:
            # 真超时：不 join 掉队路由。旧 `with pool` 退出会 join——「N 秒上限」
            # 名存实亡,12s 超时的真实含义变成「先等 12s 再等 embedding HTTP 自己
            # 结束」（12-10 实测被动注入被向量路拖到 3.5~12s,违反 zhp「召回零点几秒」
            # 契约）。掉队线程后台自毙（embed HTTP 自带 8s timeout）,结果丢弃。
            pool.shutdown(wait=False, cancel_futures=True)

    # 2. 合并池 + Route E 提权
    pool_candidates: list[dict] = []
    for items in routes_raw.values():
        pool_candidates.extend(items)
    pool_candidates = _boost_attention(
        pool_candidates, attention_tokens=attention_tokens or []
    )

    # 3. 写回 routes_raw — 修复 RRF route 归属 bug
    # 旧 bug: 用 chunk_id>=0 判 lexical/vector, 但 P2 后两路都返真实 chunk_id → 全归 lexical
    # 修复: 每个候选带 _route 标记(由 _route_vector / _route_lexical 写入), 按 _route 归
    boosted_routes: dict[str, list[dict]] = {"vector": [], "lexical": []}
    for c in pool_candidates:
        route_label = c.pop("_route", "vector")  # 默认 vector
        if route_label in boosted_routes:
            boosted_routes[route_label].append(c)
        else:
            boosted_routes["vector"].append(c)
    # 重排
    for k in boosted_routes:
        boosted_routes[k] = sorted(
            boosted_routes[k], key=lambda x: x.get("score", 0.0), reverse=True
        )

    # 4. RRF 融合
    fused = _rrf_fuse(boosted_routes)

    # P3+ 场景意图过滤器(用户文档 §4): 判定当前 scene, 给每个 source
    # 一个 multiplier, 在终排 final_score 上乘。一刀切的 RRF 改成"按场景分流"。
    # 比如 deep_work 时把 conversation 0.4 压低、rules 1.4 抬高;
    # chat 时反过来。这是 precision 0.20 痛点的根本解。
    from domain.memory.memory.recall.unified.scene_weights import (
        detect_scene, weight_multiplier,
    )
    scene = detect_scene(query, hint=scene_hint)
    if scene != "balanced":
        logger.debug("unified_recall scene=%s for query=%r", scene, query[:50])

    # P2.1 (用户认知修正 2026-07-16): 联想 = "助推" 而非 "召回",
    # 邻居/derived 不再硬塞回调,而是进候选池 + spread_boost,
    # 仍参与终排,可能因相关性不够被压在 top-K 外。
    # 三阶段: 召回 → 扩散 → 终排。
    seed_ids = [r.get("chunk_id") for r in fused
                if isinstance(r.get("chunk_id"), int) and r.get("chunk_id", -1) >= 0]
    # seed_ids 取召回阶段 top 5 作 seed(避免全 fused 都扩散,性能 + 噪音管理)
    seed_top = seed_ids[:5]
    spread_candidates: list[dict] = []
    if seed_top and _selected != {"lexical"}:
        try:
            # 语义扩散按道分离（2026-12-10 zhp「0.3s 不可接受，同步更快」）：
            # sync 快径（routes={"lexical"}）整体跳过扩散。扩散里的 semantic
            # 邻居是全库纯 Python 余弦（cProfile 实测：单条 60ms 里占 ~55ms、
            # 500 万次浮点/条），线上 worker 与 ASR/后台道抢 GIL 时把同步联想
            # 拖到秒级（assemble recall=0.2~2.5s 实录）；结构扩散也是每条 130
            # 次 SQLite 往返。语义+邻居本来就该由后台向量道承担，下一轮并入——
            # 联想注入一轮陈旧无伤（agent.py 既有契约）。
            from domain.memory.memory.recall.unified.spread import spread_with_semantics
            spread_candidates = spread_with_semantics(seed_top, depth=2, semantic_top_k=3)
        except Exception as e:
            logger.debug("spread_with_semantics failed (will skip spread): %s", e)

    # 给 spread 候选包装成 RRF 兼容形态(标记 route=spread), 并参与终排
    # 终排 score = (rrf_score + cog_bonus) × scene_multiplier + spread_boost
    final_pool: dict[int, dict] = {}
    for r in fused:
        cid = r.get("chunk_id", -1)
        if cid < 0:
            # 无 id 的(向量 fallback)用 text hash 当 key
            cid_key = f"text:{_texthash(r.get('text', ''))}"
        else:
            cid_key = cid
        # cognition bonus(只在终排, 召回阶段已各自给过 vector 路)
        # 用户反馈 2026-07-16: cognition 过度抢占 → 把用户对话经历压在外;
        # 不仅终排降到 0.05, 还要让出位置给真正命中 query 的 experience。
        # 决断:cognition 应当只在"同 query 也匹配良好"时获优先,否则不算优选。
        cog_bonus = 0.0
        if r.get("meta_phase") == "cognition":
            cog_bonus = 0.02
        # 场景意图 multiplier(overlay 在 rrf+cog 之上)
        scene_mult = weight_multiplier(r.get("source", ""), scene)
        r["final_score"] = (
            r.get("rrf_score", 0.0)
            + cog_bonus
        ) * scene_mult
        r["scene"] = scene
        r["scene_mult"] = scene_mult
        final_pool[cid_key] = r

    for s in spread_candidates:
        cid = s["chunk_id"]
        # cognition_only（被动联想只出认知）对扩散候选同样成立。此前这道闸只加在两路
        # 结果上，经历可以借着「同会话邻居 / 诞生链上游」混进联想注入（2026-11-30 补）。
        if cognition_only and s.get("source", "") not in _COGNITION_SOURCES:
            continue
        # 用户认知 2026-07-16: spread 不应跨主题串扰(尤其是 unrelated cognition 派生
        # 把复盘话题带进 project X query 的情况)。这里对 spread 候选加 source
        # 一致性硬过滤——派生跨 phase/source 类型的联想默认不生效, 保持每个 query
        # 的主题边界。
        seed_origin = s.get("spread_origin")
        seed_source = None
        # 拿 seed 自己的 source, 与 spread 候选 source 对比
        for f in fused:
            if f.get("chunk_id") == seed_origin:
                seed_source = f.get("source", "")
                break
        cand_source = s.get("source", "")
        spread_kind = s.get("spread_kind")  # 'derived' / 'entity' / 'semantic'(V3v2) / None(temporal)
        # 同 source 类(都 digest_session / 都 rules / ...) 才放行;
        # 否则只给 1/4 的弱 boost,保留"跨主题也能想到"的微弱关联。
        if seed_source and cand_source and seed_source == cand_source:
            actual_boost = s.get("spread_score", 0.0)
        elif seed_source and cand_source:
            if spread_kind == "semantic":
                # V3 v2 (2026-07-24): semantic 邻居是跨 source 的本质价值 —
                # 同一标的的"事实→教训→规则"分布在不同 source, 必须允许跨.
                # boost 用 1/2 而不是 1/4 (比常规 cross-source 强, 但仍弱于同类 boost).
                actual_boost = s.get("spread_score", 0.0) * 0.5
            else:
                # 跨 source 类(比如 derived cognition 把 experience 带进 cognition query)
                # 只取微弱提示
                actual_boost = s.get("spread_score", 0.0) * 0.25
        else:
            actual_boost = s.get("spread_score", 0.0)
        # spread boost 也走场景权重(否则 conversation noise 仍可能靠 spread 抢位)
        actual_boost *= weight_multiplier(cand_source, scene)
        if cid in final_pool:
            # 已在召回结果里,只加 boost(其 base 已在主 loop 乘过 scene_mult)
            final_pool[cid]["final_score"] = (
                final_pool[cid].get("final_score", 0.0)
                + actual_boost
            )
            final_pool[cid].setdefault("routes", []).append("spread")
            if final_pool[cid].get("spread_origin") is None:
                final_pool[cid]["spread_origin"] = s.get("spread_origin")
        else:
            # 新加入的扩散项:base 0 (无 RRF 命中), 仅靠 boost + scene_mult 占位
            final_pool[cid] = {
                "chunk_id": cid,
                "text": s.get("text", ""),
                "source": cand_source,
                "source_kind": "",
                "rrf_score": 0.0,
                "routes": ["spread"],
                "matched_attention_token": None,
                "max_route_score": 0.0,
                "spread_origin": s.get("spread_origin"),
                "spread_depth": s.get("spread_depth", 1),
                "final_score": actual_boost,
                "scene": scene,
                "scene_mult": weight_multiplier(cand_source, scene),
            }

    # 特征车道（zhp 2026-12-11「对问题抽象成特征再匹配」）：查询特征（上一轮
    # 异步抽好的，features_lane）与候选自带的记忆特征对撞——结构相似四档见
    # features.feature_overlap。纯本地零网络；默认关（开关在 agent 侧消费，
    # 这里只在传入 query_features 时生效=零行为）。
    if query_features:
        try:
            from domain.memory.memory.recall.unified.features_lane import feature_rerank

            feature_rerank(list(final_pool.values()), query_features)
        except Exception as _fe:
            logger.debug("feature rerank failed (skipped): %s", _fe)

    # 排序:final_score 为主。
    # ⚠ 2026-12-10 曾试「余弦主序」（v2.1，LME 实验室 18.2→79.5 同款）并在
    # 认知轴基准（eval_signal_path 37 题）复测：hit@6 24.3→21.6、金标"语音链路
    # 结论"被挤出 top6——经历轴（金标=语义最近片段）大赚、认知轴（金标常为措辞
    # 不同的总账）回退，两轴打架；产线被动注入 90% 流量走认知池，故撤回。
    # 证据留档 results/signal_path_run4_post_facade_fix.log；按问题类型选主序
    # （行为问题余弦先/字面证据先）为后续机制议题，勿再无对照上线。
    #
    # 2026-12-10 晚按道分流灰度（DL_RECALL_COSINE_PRIMARY=1，默认关）：撤回证据
    # 测的是被动注入道（cognition_only=True，90% 流量走认知池）；LME 18.2→79.5
    # 测的是显式检索形态（lab recall()）。两道分开：灰度只在 cognition_only=False
    # （recall_memory 显式检索/深挖）生效——向量路名次做主序键（lab v2.1 同款
    # 1/(k+rank+1)），final_score 降为同层次序修正；被动注入道排序一字不动。
    if _cosine_primary_enabled() and not cognition_only:
        sorted_pool = sorted(
            final_pool.values(),
            key=lambda x: (-x.get("_vec_rank", 0.0), -x.get("final_score", 0.0)),
        )
    else:
        sorted_pool = sorted(
            final_pool.values(),
            key=lambda x: x.get("final_score", 0.0),
            reverse=True,
        )

    # P4 时序感知: center_time 过滤 — 只保留该时刻有效的认知
    if center_time is not None:
        _time_cids = [
            r["chunk_id"] for r in sorted_pool
            if isinstance(r.get("chunk_id"), int) and r["chunk_id"] >= 0
        ]
        if _time_cids:
            try:
                from domain.memory.memory.recall.vector import _get_db
                _tdb = _get_db()
                try:
                    _ph = ",".join("?" * len(_time_cids))
                    _sql = (
                        "SELECT id, valid_at, invalid_at "
                        "FROM chunks WHERE id IN (" + _ph + ")"
                    )
                    _rows = _tdb.execute(_sql, _time_cids).fetchall()
                    _valid_map = {
                        r["id"]: (r["valid_at"], r["invalid_at"]) for r in _rows
                    }
                finally:
                    _tdb.close()
            except Exception as _te:
                logger.debug("center_time filter: DB query failed (skip filter): %s", _te)
                _valid_map = {}
            _skip_ids = set()
            for _cid, (_va, _iva) in _valid_map.items():
                if _va is not None and _va > center_time:
                    _skip_ids.add(_cid)
                if _iva is not None and _iva <= center_time:
                    _skip_ids.add(_cid)
            sorted_pool = [r for r in sorted_pool
                           if r.get("chunk_id", -1) not in _skip_ids]
            if _skip_ids:
                logger.debug("center_time filter: skipped %d chunks (not valid at %s)",
                             len(_skip_ids), center_time)

    # 5. 排除 + 最低相似度阈值过滤 + 条数上限（文本预算在 render_breadcrumbs 做，见 _ROUTE_DEPTH 说明）
    filtered = [r for r in sorted_pool if r.get("chunk_id", -1) not in exclude]
    # horizon 存续层过滤 (2026-11-15 zhp 统一规划): horizon='short'/'long' 只留
    # 对应层(None=不过滤)。老行无值按 source 兜底派生, 与衰减/晋升同一判定。
    if horizon in ("short", "long"):
        filtered = [
            r for r in filtered
            if (r.get("horizon")
                if r.get("horizon") in ("short", "long")
                else horizon_for_source(r.get("source", ""))) == horizon
        ]
    # V6 #4: 最低终排分门槛 — 先滤掉分值太低的(确保至少有一定相似性)。
    out = [
        r for r in filtered
        if r.get("final_score", 0.0) >= MIN_FINAL_SCORE
    ][:_MAX_RESULTS]
    for r in out:
        r["rrf_score"] = r.get("final_score", 0.0)

    return out


def unified_recall_many(
    queries: list[str],
    *,
    timeout_seconds: float = _DEFAULT_TIMEOUT,
    **recall_kwargs: Any,
) -> list[list[dict]]:
    """多条查询并发检索，结果与查询一一对应（第 i 项 = 第 i 条查询的命中）。

    对话里的自动联想会拿最近几轮的话各查一次。串行时耗时是条数 × 单次
    （2026-11-27 实测：小满 2 条 0.74s）；并发后约等于一次——单次里 0.2s 是把
    这句话发给向量接口算向量的往返，压不掉，但不必重复等。其余参数同
    ``unified_recall``。单条失败或超时只让它自己返回空列表，不连坐。
    """
    if not queries:
        return []
    pool = ThreadPoolExecutor(
        max_workers=min(len(queries), _MAX_PARALLEL_QUERIES), thread_name_prefix="recall-query",
    )
    try:
        # 每条查询各发一次、各拿各的结果对象（就是串行时的逐条调用，只是同时在跑）
        futures = [
            _submit_with_context(pool, unified_recall, q, timeout_seconds=timeout_seconds, **recall_kwargs)
            for q in queries
        ]
        # 比单条的预算多等 1s：各条自己做完融合与裁剪还要一点时间
        done, _ = wait(futures, timeout=timeout_seconds + 1.0)
        results: list[list[dict]] = []
        for fut in futures:
            if fut not in done:
                logger.warning("recall query timed out after %.0fs — returned no hits", timeout_seconds)
                results.append([])
                continue
            try:
                results.append(fut.result())
            except Exception as e:
                logger.warning("recall query raised (will skip): %s", e)
                results.append([])
    finally:
        # 不等掉队的查询：调用方的延迟上限就是上面的 wait
        pool.shutdown(wait=False, cancel_futures=True)
    return results


__all__ = ["unified_recall", "unified_recall_many", "render_breadcrumbs"]
