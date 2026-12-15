"""向量联想记忆召回 — 智谱 Embedding-3 + 扩散激活 + MMR 多样性采样。

架构：
- 记忆源文件 → 分块 → embedding → SQLite
- 召回：query → embedding → top candidates → 扩散激活 → MMR 采样
- 联想表：被同时召回的 chunks 建立关联，权重随时间衰减

分层源：
  identity  → CONSCIOUSNESS.md（权重 1.5，低阈值）
  journal   → DIARY.md（权重 1.0）
  notes     → SCRATCHPAD.md（权重 1.2）
  goals     → GOALS.md（权重 1.3）
  plans     → PLANS.md（权重 1.2）
  him       → HIM.md（权重 1.3）
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import logging

from infrastructure.config import get_runtime_env_path, get_runtime_memories_dir
from infrastructure.persistence import sqlite

logger = logging.getLogger("domain.memory.recall.vector")


def _get_mem_dir() -> Path:
    """当前实例的 memories 目录——每次调用按**当前实例上下文**解析，不做进程级缓存。

    一个进程可能先后承载多个实例的唤醒（master 统一执行模式 / 控制台 API 按
    请求切换实例 / 实例进程代跑他人唤醒）。原先的模块级 ``_mem_dir_cache`` 把
    首次解析的目录钉死给整个进程：2026-11-26 实证小满进程代跑小力唤醒时，
    小力的认知与摘要全部写进小满的库。路径解析走注册表指纹缓存，开销可忽略；
    懒解析保留（import 期实例 env 尚未就绪）。
    """
    return get_runtime_memories_dir()


def _get_db_path() -> Path:
    return _get_mem_dir() / "memory_vectors.db"


# Backward-compatible module-level aliases — resolve lazily.
# Internal code uses _get_mem_dir() / _get_db_path() to ensure instance isolation.

# 智谱 Embedding API（默认值——可在模型配置页覆盖 model.embeddings /
# model.embeddings_base_url / model.embeddings_api_key）
_EMBEDDING_MODEL = "embedding-3"
_EMBEDDING_DIM = 2048
_EMBEDDING_API = "https://open.bigmodel.cn/api/paas/v4/embeddings"


def _embed_cfg() -> tuple[str, str]:
    """embedding 模型与端点——三层合并（全局 default.yaml → local.yaml → 实例）。

    注意：切换 embedding 模型后向量维度/语义空间会变，需删除实例
    memories/memory_vectors.db 重新索引。
    """
    try:
        from infrastructure.ai.config import load_runtime_config

        cfg = load_runtime_config()
        m = cfg.get("model") if isinstance(cfg.get("model"), dict) else {}
        return (
            str(m.get("embeddings") or "").strip() or _EMBEDDING_MODEL,
            str(m.get("embeddings_base_url") or "").strip() or _EMBEDDING_API,
        )
    except Exception:
        return _EMBEDDING_MODEL, _EMBEDDING_API

# 文件源配置（从 memories 目录读取的静态文件）
# 阈值基于 GLM embedding-3 实测评测集:
#   应命中 cosine: 0.88-1.09 | 不应命中 cosine: 0.40-0.55
#   最佳分界线: 0.55-0.56 → 统一阈值用 0.55
#   cognitions (rules/lessons/knowledge) 略低 0.50 因为体积小且有 supersede 保护
#   （那套评测的查询是记忆原文片段，与原文相似度天然很高；真实换说法的问题与答案
#     相似度中位只有 0.55 左右。2026-11-30 在真实题集上试过把门槛降到 0.45 / 0.40：
#     命中没涨、误报变多，所以门槛维持不动。）
#
# 没有来源权重（2026-11-30 移除）。此前 rule ×1.5 / knowledge ×1.4 / lesson ×1.2，
# 本意是让沉淀过的认知排在经历前面；实际效果是把几条「把几十个话题合在一起」的
# 巨型规则抬到了每一次检索的最前面——它们的向量落在所有话题的中心附近，和任何
# 问题的相似度都有 0.75–0.8，乘上权重就压过所有具体的洞察、教训和摘要。真实记忆库
# 128 题评测（scripts/eval_recall_supervised.py）：去掉权重后按需检索前五命中率
# 38% → 52%，无答案问题的误报 89% → 54%；每一类金标都变好，没有谁被牺牲。
_FILE_SOURCES = {
    "identity": {"path": "CONSCIOUSNESS.md", "max_chars": 600, "threshold": 0.55},
    "journal": {"path": "DIARY.md", "max_chars": 400, "threshold": 0.55},
    "notes": {"path": "SCRATCHPAD.md", "max_chars": 500, "threshold": 0.55},
    "goals": {"path": "GOALS.md", "max_chars": 400, "threshold": 0.55},
    "plans": {"path": "PLANS.md", "max_chars": 300, "threshold": 0.55},
    "him": {"path": "HIM.md", "max_chars": 300, "threshold": 0.55},
    "knowledge": {"path": "MEMORY.md", "max_chars": 800, "threshold": 0.50},
    "context": {"path": "CONTEXT.md", "max_chars": 400, "threshold": 0.55},
    "work": {"path": "WORK.md", "max_chars": 500, "threshold": 0.60},
    # V6: rules/lessons 不再从 .md 文件索引 — 认知库是唯一真相源.
    # RULES.md / LESSONS.md 仍由 update_rules / add_lesson 写入(给人类看),
    # 但不参与 reindex → 不产生双路径重复.
    # source='rule'/'lesson' 的认知只通过 add_cognition / add_lesson / update_rules 写入.
}

# 扩展源配置（动态写入的源，非文件）
# weight: 召回时的相似度权重
# threshold: 最低阈值
# decay_hours: 时间衰减半衰期（小时），越高越持久
_DYNAMIC_SOURCES = {
    # add_cognition 的 source_category 值 — 需要在 _ALL_SOURCES 里注册才能被 recall_structured 查到
    # 只有门槛和时间衰减（decay_hours），没有来源权重——原因见 _FILE_SOURCES 上方说明
    "fact": {"threshold": 0.55},
    "lesson": {"threshold": 0.50},
    "rule": {"threshold": 0.50},
    "insight": {"threshold": 0.55},
    # conversation 降权: 太多低价值对话碎片噪声淹没高质量认知。
    # weight 1.6→0.5, threshold 0.12→0.28 (只召回高度相似的对话)。
    # decay 72h→48h (老对话更快衰减出候选池)
    "conversation": {"threshold": 0.55, "decay_hours": 48},
    # 复述经历（2026-12-10）：小满自己复述的现场事走经历层。认知白名单之外
    # （cognition_only 不召回它），显式检索/深挖可查；比原话 conversation 衰减
    # 稍慢（复述本身是清洗过的信号，比原始对话更值得留几天）
    "restate": {"threshold": 0.55, "decay_hours": 96},
    # digest 类: 早期 weight=2.0 让所有 digest 都排前面
    # 但 587/1159 条 digest 是 <150 字的骨架摘要(无 LLM 总结干货),
    # 高 weight + 低阈值 = 大量低质 digest 占据召回 top → 召回"有结果但没价值"
    # 调整: 提高阈值, 让真正相关的 digest 排前面（来源权重已于 2026-11-30 整体移除）
    "digest_session": {"threshold": 0.50, "decay_hours": 168},
    "digest_segment": {"threshold": 0.50, "decay_hours": 168},
    "digest_day": {"threshold": 0.55, "decay_hours": 336},
    "digest_week": {"threshold": 0.55, "decay_hours": 720},
}

# 所有源配置合并
_SOURCES = _FILE_SOURCES  # 向后兼容（ensure_indexed 使用）
_ALL_SOURCES = {**_FILE_SOURCES, **_DYNAMIC_SOURCES}

# 扩散激活参数
_SPREAD_BOOST = 0.15       # 关联 chunk 的分数加成
_SPREAD_DECAY_DAYS = 30.0  # 关联权重衰减到 1/e 的天数
_MAX_SPREAD_PER_CHUNK = 3  # 每个 chunk 最多扩散激活几个关联

# MMR 多样性参数
_MMR_LAMBDA = 0.7  # 相关性 vs 多样性的权重 (1.0=纯相关性)


# ──────────────────── Embedding API ────────────────────

def _get_api_key() -> Optional[str]:
    """embedding 专用 key——独立计费账户，**不沿用主 LLM Key 兜底**。

    优先级：EMBEDDING_API_KEY 环境变量 → secrets.env 的 EMBEDDING_API_KEY 行
    → 模型配置页「向量 Key」（model.embeddings_api_key，local.yaml）。
    都没有 → None（向量召回降级为全文检索）。
    主 Key（CodingPlan 套餐）不再兜底：embedding 按量计费走开放平台账户，
    套餐 key 能否调用取决于平台政策，随时可能失效（2026-10-09 zhp 决定）。
    """
    key = os.environ.get("EMBEDDING_API_KEY")
    if key:
        return key
    env_path = get_runtime_env_path()
    if env_path.exists():
        for line in env_path.read_text().splitlines():
            line = line.strip()
            if line.startswith("EMBEDDING_API_KEY="):
                return line.split("=", 1)[1].strip()
    # 配置层：模型配置页写的 model.embeddings_api_key（local.yaml）
    try:
        from infrastructure.ai.config import load_runtime_config

        cfg = load_runtime_config()
        m = cfg.get("model") if isinstance(cfg.get("model"), dict) else {}
        key = str(m.get("embeddings_api_key") or "").strip()
        if key:
            return key
    except Exception:
        pass
    return None


# ──────────────────── 向量索引一致性（一个索引一个向量模型）───────────────────
# 不同模型产出的向量不可比（哪怕维度凑巧相同）。维度不同时旧实现按 zip 截断到
# 短的一侧再算余弦——得到的是无意义的数，且不报错。2026-11-27 活库实证：嵌入
# 接口欠费期间，本地 bge-m3 兜底（1024 维）混进智谱 embedding-3 的 2048 维索引
# 112 条；唯一"可比"的那条规则靠向量分冲上 6/8 次无关检索的首位，另有 8 条存活
# 认知自写入起就检索不到。
# 以「索引维度」为机检代理——配置的向量接口最近一次成功返回的维度：
#   - 落库 / 查询：维度 ≠ 索引维度的向量按 None 处理（写入照常落文本，向量留空待补）；
#   - 比较：维度不同的两个向量余弦记 0（_cosine_sim）；
#   - 补嵌：向量维度 ≠ 索引维度的行视同未嵌入，索引模型可用时自动重嵌。
# 旧库没有记录时按现存向量推定（进程内缓存，读路径不写库）：配置模型的已知维度
# 优先，否则取多数派。配置的接口首次成功即落账（_record_index_dim）。因此更换向量
# 模型不再需要删库重建：新模型首次成功即接管索引维度，旧行逐步重嵌。
# 「读不出来」≠「空索引」：前者拒绝落向量，只有后者才放行第一批。2026-11-27 线上
# 实证：文件切片重建时拿着写锁去调嵌入接口，首次推定维度夹带的写入被锁挡住——
# 当时把"读不出来"当成"空索引"，本地兜底随即写进 17 条 1024 维向量，索引维度被
# 错记成 1024。已知边界：换成维度相同的另一个模型，机器检不出来。

_META_TABLE_SQL = (
    "CREATE TABLE IF NOT EXISTS vector_index_meta ("
    "key TEXT PRIMARY KEY, value TEXT NOT NULL)"
)
_META_DIM_KEY = "index_dim"
_FLOAT_BYTES = 8  # struct 'd'
# 各向量模型的输出维度（厂商文档值）：旧库里混进别的模型时，配置模型的那一维才是索引维度。
_KNOWN_MODEL_DIMS: Dict[str, int] = {"embedding-3": 2048}
# 按 db 路径缓存——实例进程 / master 统一执行模式下同进程先后承载多个实例，不能全局单值。
_INDEX_DIM_CACHE: Dict[Path, int] = {}
# 哪些库的维度已落账（缓存的值可能只是推定出来的，接口首次成功后还要补写一次）。
_INDEX_DIM_PERSISTED: set[Path] = set()


class _IndexDimUnknown(Exception):
    """索引维度读不出来（库打不开 / 表损坏）。与「空索引」是两回事。"""


def _index_dim() -> Optional[int]:
    """索引维度；索引里还没有任何向量时为 None；读不出来抛 ``_IndexDimUnknown``。

    纯读（不建表、不写库）：调用方可能正拿着这把库的写锁（如 ``_index_source``），
    读路径里夹一次写入就会撞锁。
    """
    db_path = _get_db_path()
    cached = _INDEX_DIM_CACHE.get(db_path)
    if cached:
        return cached
    if not db_path.exists():
        return None
    try:
        db = sqlite.connect(str(db_path))
        try:
            db.row_factory = sqlite.Row
            dim: Optional[int] = None
            has_meta = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='vector_index_meta'"
            ).fetchone()
            if has_meta:
                row = db.execute(
                    "SELECT value FROM vector_index_meta WHERE key=?", (_META_DIM_KEY,)
                ).fetchone()
                if row and row[0]:
                    dim = int(row[0])
            if dim is None:
                dim = _infer_index_dim(db)
            else:
                _INDEX_DIM_PERSISTED.add(db_path)
        finally:
            db.close()
    except Exception as e:
        raise _IndexDimUnknown(str(e)) from e
    if dim:
        _INDEX_DIM_CACHE[db_path] = dim
    return dim


def _infer_index_dim(db: sqlite.Connection) -> Optional[int]:
    """旧库（没有落账）按现存向量推定索引维度：配置模型的已知维度优先，否则取多数派。"""
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunks'"
    ).fetchone():
        return None
    dist = db.execute(
        "SELECT length(embedding) AS bytes, COUNT(*) AS n FROM chunks "
        "WHERE embedding IS NOT NULL GROUP BY length(embedding)"
    ).fetchall()
    dims = {int(r["bytes"]) // _FLOAT_BYTES: int(r["n"]) for r in dist}
    if not dims:
        return None
    preferred = _KNOWN_MODEL_DIMS.get(_embed_cfg()[0])
    if preferred in dims:
        return preferred
    # 条数相同（推不出来）时取维度大的——此时接口多半不可用，判定只用来"不放行兜底"，
    # 接口一恢复就会以它的真实维度重新落账。
    return max(dims, key=lambda d: (dims[d], d))


def _record_index_dim(dim: int) -> None:
    """配置的向量接口成功返回了一批向量——它的维度就是索引维度，落账。"""
    db_path = _get_db_path()
    if _INDEX_DIM_CACHE.get(db_path) == dim and db_path in _INDEX_DIM_PERSISTED:
        return
    try:
        db = sqlite.connect(str(db_path))
        try:
            db.execute("PRAGMA busy_timeout = 500")  # 元数据不该等锁
            db.execute(_META_TABLE_SQL)
            db.execute(
                "INSERT OR REPLACE INTO vector_index_meta(key, value) VALUES (?, ?)",
                (_META_DIM_KEY, str(int(dim))),
            )
            db.commit()
        finally:
            db.close()
    except Exception as e:
        # 落账失败只影响下次是否要重新推定，本次判定仍以进程内缓存为准。
        logger.debug("Embedding index dim record failed: %s", e)
        _INDEX_DIM_CACHE[db_path] = int(dim)
        return
    if _INDEX_DIM_CACHE.get(db_path) != dim or db_path not in _INDEX_DIM_PERSISTED:
        logger.info("Embedding index dim: %d (model=%s)", dim, _embed_cfg()[0])
    _INDEX_DIM_PERSISTED.add(db_path)
    _INDEX_DIM_CACHE[db_path] = int(dim)


def _fallback_allowed() -> bool:
    """别的模型（本地兜底）此刻能否顶上：仅当索引里还没有任何向量。读不出来一律不放行。"""
    try:
        return _index_dim() is None
    except _IndexDimUnknown:
        return False


def _admit_embeddings(
    vectors: Optional[List[Optional[List[float]]]],
) -> Optional[List[Optional[List[float]]]]:
    """索引准入：维度与索引不一致的向量置 None（调用侧本就逐项 `if emb is None` 处理）。"""
    if not vectors:
        return vectors
    try:
        dim = _index_dim()
    except _IndexDimUnknown as e:
        # 读不出索引维度就不能断言这批向量与索引可比——整批不落，宁可待补。
        logger.warning("Embedding index dim unreadable (%s) — vectors not admitted this call", e)
        return [None] * len(vectors)
    if dim is None:
        return vectors
    admitted: List[Optional[List[float]]] = []
    dropped = 0
    foreign_dim = 0
    for vec in vectors:
        if vec is not None and len(vec) != dim:
            dropped += 1
            foreign_dim = len(vec)
            vec = None
        admitted.append(vec)
    if dropped:
        logger.warning(
            "Embedding index admission: dropped %d/%d vectors (dim %d ≠ index dim %d) — "
            "another model's vectors are not comparable in this index; "
            "rows stay pending until the index model answers",
            dropped, len(vectors), foreign_dim, dim,
        )
    return admitted


def _describe_embed_error(e: BaseException) -> str:
    """嵌入接口失败的可读描述——HTTP 错误带上服务端错误码与文案。

    urllib 的 HTTPError 只带状态行：欠费(1113)、限流、鉴权失败(401) 全显示成同一个
    状态码。2026-11-26 晚起日志里 109 条「429 Too Many Requests」，实际是「余额不足」。
    """
    text = str(e)
    read = getattr(e, "read", None)
    if not callable(read):
        return text
    try:
        raw = e.read(800)
        data = json.loads(raw.decode("utf-8", "ignore")) if raw else None
        err = data.get("error") if isinstance(data, dict) else None
        if isinstance(err, dict) and (err.get("code") or err.get("message")):
            text += f" | code={err.get('code')} {err.get('message') or ''}".rstrip()
        elif raw:
            text += " | " + raw.decode("utf-8", "ignore")[:200]
    except Exception:
        pass
    return text


def _embed_texts(texts: List[str]) -> Optional[List[List[float]]]:
    """批量嵌入 + 索引准入。按 spec FR-103 / Clarifications Q3:
       - 不重试(避免 429 风暴 + 不阻塞召回关键路径)
       - 部分成功时保留成功项(失败项以 None 占位),不再 all-or-nothing
       - 任何失败用 `logger.warning` 暴露(非 debug 静默)
       全部子项失败、且 key 存在时,返回的是 list-of-Nones(消费侧已逐项 `if emb is None: continue`)。
    """
    return _admit_embeddings(_embed_texts_raw(texts))


def _embed_texts_raw(texts: List[str]) -> Optional[List[List[float]]]:
    """批量嵌入（配置的向量接口）。进程内所有向量都经此产生——查询与写入同源。"""
    if not texts:
        return []
    api_key = _get_api_key()
    if not api_key:
        logger.warning("LLM API Key not found, skipping embedding")
        return None
    embed_model, embed_api = _embed_cfg()
    try:
        import urllib.request
        import urllib.error
        payload = json.dumps({
            "model": embed_model,
            "input": texts,
        }).encode("utf-8")
        req = urllib.request.Request(
            embed_api,
            data=payload,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
        )
        # 单次 HTTP timeout 8s — 为 P2 unified_recall 整体 5s 上限让出余地(FR-104)。
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        embeddings: List[Optional[List[float]]] = [None] * len(texts)
        for item in data.get("data", []):
            idx = item.get("index", 0)
            embeddings[idx] = item["embedding"]
        # 不再做 all-or-nothing。返回真实结果(可能含 None 占位),
        # 让 _index_source / index_conversations 等已逐项 `if emb is None: continue`
        # 的消费侧保留部分成功(spec FR-103 / Clarifications Q3)。
        missing = sum(1 for e in embeddings if e is None)
        if missing:
            logger.warning(
                "Embedding partial success: %d/%d returned null; keeping successful entries",
                missing, len(texts),
            )
        dims = {len(e) for e in embeddings if e}
        if len(dims) == 1:
            _record_index_dim(dims.pop())
        return embeddings
    except Exception as e:
        # 不重试(FR-001/FR-103: 召回不能阻塞)。warning 而非 debug,
        # 让 embedding-API 失败在控制台可见(SC-003)。
        logger.warning("Embedding API failed (no retry, will degrade): %s", _describe_embed_error(e))
        return None


def _embed_single(text: str) -> Optional[List[float]]:
    """单条嵌入(转发 _embed_texts)。明确处理 [None] footgun:
       T010 改造后 _embed_texts 可能返回 [None] 形式(全 batch 都 null 但 key 在),
       原 `result[0] if result` 会返 None 但语义含糊;这里显式 None 检查第一项。
    """
    if not text:
        return None
    result = _embed_texts([text])
    if not result:
        return None
    first = result[0]
    return first if first is not None else None


# 各写入路径统一按 text[:512] 嵌入（补嵌与之一致，向量空间才可比）。
_EMBED_TEXT_MAX_CHARS = 512


def embed_pending_embeddings(limit: int = 32) -> int:
    """给 embedding 为空的切片补嵌，返回本次补齐的条数。

    写入耐久（2026-11-26）：写入路径在嵌入接口不可用时照常落库（embedding
    留空——词法路仍可召回），欠账由本函数补：按先来后到取一批、一次批量请求。
    接口仍不可用 → 返回 0，原样保留下次再试；不重试、不阻塞调用方。

    活库实证：此前写入被嵌入接口一票否决，206 次 add_cognition 里 38 次
    （18%）在接口 401 / 离线期间直接丢失；supersede 的接班认知则从不写向量。

    向量维度与索引不一致的行（别的模型 / 本地兜底写进来的）同样算欠账：
    留着只会被 `_cosine_sim` 记 0 分，不如按索引模型重嵌。
    """
    try:
        dim = _index_dim()
    except _IndexDimUnknown as e:
        logger.debug("Embedding backfill skipped (index dim unreadable): %s", e)
        return 0
    pending_pred = (
        "embedding IS NULL" if dim is None
        else f"(embedding IS NULL OR length(embedding) != {int(dim) * _FLOAT_BYTES})"
    )
    db = _get_db()
    try:
        rows = db.execute(
            "SELECT id, text FROM chunks "
            f"WHERE {pending_pred} AND text IS NOT NULL AND text != '' "
            "ORDER BY created_at ASC, id ASC LIMIT ?",
            (int(limit),),
        ).fetchall()
    finally:
        db.close()
    if not rows:
        return 0

    embeddings = _embed_texts([(r["text"] or "")[:_EMBED_TEXT_MAX_CHARS] for r in rows])
    if not embeddings:
        return 0

    embedded = 0
    db = _get_db()
    try:
        for row, emb in zip(rows, embeddings):
            if emb:
                db.execute(
                    "UPDATE chunks SET embedding=? WHERE id=?",
                    (_embedding_to_blob(emb), row["id"]),
                )
                embedded += 1
        db.commit()
    finally:
        db.close()
    if embedded:
        logger.info("Embedding backfill: %d/%d pending chunks embedded", embedded, len(rows))
    return embedded


# ──────────────────── SQLite 存储 ────────────────────

# 进程内已完成 DDL 初始化的 db 路径（2026-12-10 同步道提速）：此前每次连接
# 都重跑全套建表脚本 + 二十来个幂等 ALTER，一条召回开 2~4 次连接；忙时
# 线程互抢 schema 写锁，把 assemble recall 段顶到几百 ms。键=库路径；
# 文件被删（测试 tmp 清理）时存在性检查兜底重初始化。
_SCHEMA_READY: set[str] = set()


def _get_db() -> sqlite.Connection:
    db_path = str(_get_db_path())
    db = sqlite.connect(db_path)
    db.row_factory = sqlite.Row
    db.execute("PRAGMA journal_mode=WAL")
    if db_path in _SCHEMA_READY and os.path.exists(db_path):
        return db
    _SCHEMA_READY.discard(db_path)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS chunks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT NOT NULL,
            chunk_hash TEXT NOT NULL,
            text TEXT NOT NULL,
            embedding BLOB,
            file_mtime REAL NOT NULL,
            created_at REAL NOT NULL,
            UNIQUE(source, chunk_hash)
        );
        CREATE INDEX IF NOT EXISTS idx_chunks_source ON chunks(source);

        CREATE TABLE IF NOT EXISTS associations (
            chunk_a INTEGER NOT NULL,
            chunk_b INTEGER NOT NULL,
            weight REAL NOT NULL DEFAULT 1.0,
            last_activated REAL NOT NULL,
            PRIMARY KEY (chunk_a, chunk_b),
            FOREIGN KEY (chunk_a) REFERENCES chunks(id),
            FOREIGN KEY (chunk_b) REFERENCES chunks(id)
        );
        CREATE INDEX IF NOT EXISTS idx_assoc_a ON associations(chunk_a);
        CREATE INDEX IF NOT EXISTS idx_assoc_b ON associations(chunk_b);

        CREATE TABLE IF NOT EXISTS vector_index_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
    """)
    # P1 T012: 幂等加 `phase` 列(DEFAULT '')。P3 schema 会继续扩展更多字段。
    # 仿 consolidation_runtime._get_db 的幂等 ALTER 模式(try/except "duplicate column")。
    # phase 由 P1 阶段写入但不消费(数据预先就位,避免 P3 二改表 — 见 spec Clarifications Q1)。
    try:
        db.execute("ALTER TABLE chunks ADD COLUMN phase TEXT NOT NULL DEFAULT ''")
    except Exception:
        pass  # column already exists — idempotent

    # P3 T033: 统一切片层 schema 扩展。所有列加 DEFAULT,允许老行存在 NULL
    # (回填在 T034)。幂等 ALTER。
    _p3_columns: list[tuple[str, str]] = [
        # (col, DDL-fragment-after ADD COLUMN)
        ("source_kind",      "TEXT NOT NULL DEFAULT ''"),
        ("session_id",       "TEXT NOT NULL DEFAULT ''"),
        ("segment_index",    "INTEGER"),
        ("derived_from",     "TEXT NOT NULL DEFAULT '[]'"),  # JSON array of chunk_id
        ("derive_kind",      "TEXT NOT NULL DEFAULT ''"),
        ("authority",        "REAL NOT NULL DEFAULT 0.5"),
        ("permanence",       "REAL NOT NULL DEFAULT 0.3"),
        ("freshness",        "REAL NOT NULL DEFAULT 1.0"),
        ("activation",       "REAL NOT NULL DEFAULT 0.0"),
        ("verification",     "REAL NOT NULL DEFAULT 0.0"),
        ("evidence_count",   "INTEGER NOT NULL DEFAULT 0"),
        ("challenge_count",  "INTEGER NOT NULL DEFAULT 0"),
        ("cognition_state",  "TEXT"),  # NULL = 经历 slice
        ("supersede_by",     "INTEGER"),
        ("entity_links",     "TEXT NOT NULL DEFAULT '[]'"),  # JSON of names
        ("attention_tokens", "TEXT NOT NULL DEFAULT '[]'"),
        ("provenance",       "TEXT NOT NULL DEFAULT ''"),
    ]
    for col, ddl in _p3_columns:
        try:
            db.execute(f"ALTER TABLE chunks ADD COLUMN {col} {ddl}")
        except Exception:
            pass

    # 索引:phase 用于 cognitive filter;session_id+segment_index 用于时序邻居
    try:
        db.execute("CREATE INDEX IF NOT EXISTS idx_chunks_session ON chunks(session_id, segment_index)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_chunks_phase ON chunks(phase)")
    except Exception:
        pass

    # V2 (2026-07-23): 结构化认知主键 — payload (JSON) + cog_key (text).
    # 老行为不变(payload/cog_key NULL), 仅当 add_cognition 主动写入时启用精确去重/查询。
    try:
        db.execute("ALTER TABLE chunks ADD COLUMN payload TEXT")  # nullable JSON
    except Exception:
        pass
    try:
        db.execute("ALTER TABLE chunks ADD COLUMN cog_key TEXT")  # nullable text
    except Exception:
        pass
    try:
        # 仅在 cog_key 非空时建索引(节省空间, 避免老全表索引浪费)
        db.execute("CREATE INDEX IF NOT EXISTS idx_chunks_cog_key ON chunks(cog_key) WHERE cog_key IS NOT NULL")
    except Exception:
        pass

    # P4 (2026-08-18): 时序感知 — valid_at/invalid_at (Memory P0)
    # valid_at: 认知生效时间(NULL=用 created_at 回退, 老数据无需回填)
    # invalid_at: 认知失效时间(NULL=仍有效)
    try:
        db.execute("ALTER TABLE chunks ADD COLUMN valid_at REAL")
    except Exception:
        pass
    try:
        db.execute("ALTER TABLE chunks ADD COLUMN invalid_at REAL")
    except Exception:
        pass
    try:
        db.execute("CREATE INDEX IF NOT EXISTS idx_chunks_valid_at ON chunks(valid_at) WHERE valid_at IS NOT NULL")
        db.execute("CREATE INDEX IF NOT EXISTS idx_chunks_invalid_at ON chunks(invalid_at) WHERE invalid_at IS NOT NULL")
    except Exception:
        pass

    # horizon (2026-11-15 zhp 统一规划): 认知记忆存续层 short/long。
    #   long=长期(知识/规则/教训, 永不时衰) / short=短期(现场事实/经历, 快衰归档)
    #   ''=老行未定 → 读侧 effective_horizon 按 source 派生, 衰减驱动器/迁移回填物化。
    try:
        db.execute("ALTER TABLE chunks ADD COLUMN horizon TEXT NOT NULL DEFAULT ''")
    except Exception:
        pass  # column already exists — idempotent
    try:
        db.execute("CREATE INDEX IF NOT EXISTS idx_chunks_horizon ON chunks(horizon)")
    except Exception:
        pass

    # P3 T035: FTS5 虚拟表 + 触发器(若环境支持)。失败时静默降级(unified.fts 模块
    # 会日志提示,检索不会因此失败 — FR-001 检索非阻断点)。
    try:
        from domain.memory.memory.recall.unified.fts import ensure_fts5_schema
        ensure_fts5_schema(db)
    except Exception:
        pass  # FTS5 不可用或 import 失败 — facade 走 vector+entity 兜底

    _SCHEMA_READY.add(db_path)
    return db


def _normalize_source_label(source: str) -> str:
    """V3 (2026-07-24): Canonical source name.

    Legacy plural ('rules'/'lessons') normalizes to singular ('rule'/'lesson')
    so that RULES.md file indexing and add_cognition(category='rule') write
    the same source column → UNIQUE(source, chunk_hash) dedups naturally,
    preventing the "duplicate rule chunks" issue resurfacing.
    """
    if source in {"rules", "lessons"}:
        return source[:-1]
    return source


def _chunk_hash(source: str, text: str) -> str:
    canonical_source = _normalize_source_label(source)
    return hashlib.md5(f"{canonical_source}:{text}".encode()).hexdigest()


def _embedding_to_blob(vec: List[float]) -> bytes:
    import struct
    return struct.pack(f"{len(vec)}d", *vec)


def _blob_to_embedding(blob: bytes) -> List[float]:
    import struct
    n = len(blob) // 8
    return list(struct.unpack(f"{n}d", blob))


def _chunk_by_delimiter(text: str, delimiter: str, max_chars: int) -> List[str]:
    """\u6309\u5206\u9694\u7b26\u5207\u5206\uff0c\u6bcf\u5757\u72ec\u7acb\u5904\u7406\u3002\u7528\u4e8eMEMORY.md\u7684\u00a7\u5206\u9694\u7b26\u3002"""
    chunks = []
    for block in text.split(delimiter):
        block = block.strip()
        if not block:
            continue
        if len(block) <= max_chars:
            chunks.append(block)
        else:
            # block too large, use sliding window
            start = 0
            while start < len(block):
                end = start + max_chars
                chunk = block[start:end]
                para_break = chunk.rfind("\n\n")
                if para_break > max_chars // 2:
                    chunk = chunk[:para_break]
                if chunk.strip():
                    chunks.append(chunk.strip())
                start += max_chars - 50
    return chunks


def _sliding_chunks(text: str, max_chars: int = 300, overlap: int = 50) -> List[str]:
    if len(text) <= max_chars:
        return [text] if text.strip() else []
    
    # split by special delimiter first (for MEMORY.md and CONSCIOUSNESS.md)
    if "\u00a7" in text:
        return _chunk_by_delimiter(text, "\u00a7", max_chars)
    if "\n---\n" in text:
        return _chunk_by_delimiter(text, "\n---\n", max_chars)
    
    chunks = []
    start = 0
    while start < len(text):
        end = start + max_chars
        chunk = text[start:end]
        para_break = chunk.rfind("\n\n")
        if para_break > max_chars // 2:
            chunk = chunk[:para_break]
        if chunk.strip():
            chunks.append(chunk.strip())
        start += max_chars - overlap
    return chunks


# ──────────────────── 索引构建 ────────────────────

def _index_source(db: sqlite.Connection, label: str, cfg: dict) -> int:
    # V3 (2026-07-24): canonical source for DB writes — legacy plural
    # ('rules'/'lessons' from _FILE_SOURCES dict keys) normalizes to singular
    # so add_cognition rule/lesson chunks 与 file 索引的 rule/lesson 不重复.
    canonical_label = _normalize_source_label(label)
    # 删除该 source 的旧 chunks, 但保护 cognition 阶段的 chunk (保留认知演化状态)
    # 旧 bug: 无条件 DELETE FROM chunks WHERE source=? 会擦掉 supersede_by / verification / evidence_count
    db.execute(
        "DELETE FROM chunks WHERE source=? AND (phase IS NULL OR phase != 'cognition')",
        (canonical_label,),
    )
    # 先提交再去调嵌入接口：这把写锁此前跨越整个网络调用（单次最长 8s），同进程的
    # 其他写入（add_cognition 等）在此期间一律撞锁；2026-11-27 它还挡住了索引维度的判定。
    db.commit()

    fpath = _get_mem_dir() / cfg["path"]
    if not fpath.exists():
        return 0
    mtime = fpath.stat().st_mtime
    content = fpath.read_text(encoding="utf-8")
    if not content.strip():
        return 0
    # knowledge and identity sources: index full content; others: only tail
    if label in ("knowledge", "identity"):
        tail = content
    else:
        tail = content[-(cfg["max_chars"] * 3):]
    chunks = _sliding_chunks(tail, max_chars=cfg["max_chars"])
    if not chunks:
        return 0
    new_chunks = []
    for chunk in chunks:
        ch = _chunk_hash(canonical_label, chunk)
        row = db.execute(
            "SELECT chunk_hash, file_mtime FROM chunks WHERE source=? AND chunk_hash=?",
            (canonical_label, ch),
        ).fetchone()
        if not row or row["file_mtime"] < mtime:
            new_chunks.append((ch, chunk, mtime))
    if not new_chunks:
        return 0
    texts = [c[1] for c in new_chunks]
    # 文本先落库（词法路可召回），拿不到向量则留空待补嵌——写入不依赖嵌入接口。
    embeddings = _embed_texts(texts) or [None] * len(texts)
    count = 0
    # T037: P3 让 _index_source 在写入时填 phase + source_kind(走 baseline 表)。
    # 其它字段(authority/permanence/...)留靠 backfill_slice_fields_if_needed 懒补,
    # 避免每条 INSERT 都查表(可接受,因为这层调用不频繁)。
    from domain.memory.memory.recall.unified.slice import baselines_for_source
    baseline = baselines_for_source(canonical_label)
    insert_phase = baseline["phase"]
    insert_source_kind = baseline["source_kind"]
    for (ch, text, mt), emb in zip(new_chunks, embeddings):
        blob = _embedding_to_blob(emb) if emb else None
        db.execute(
            "INSERT OR REPLACE INTO chunks "
            "(source, chunk_hash, text, embedding, file_mtime, created_at, phase, source_kind, cognition_state) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (canonical_label, ch, text, blob, mt, time.time(), insert_phase, insert_source_kind, "active"),
        )
        count += 1
    db.commit()
    return count


def ensure_indexed(max_age_hours: float = 1.0) -> None:
    db = _get_db()
    try:
        cutoff = time.time() - max_age_hours * 3600
        for label, cfg in _SOURCES.items():
            fpath = _get_mem_dir() / cfg["path"]
            if not fpath.exists():
                continue
            recent = db.execute(
                "SELECT MAX(created_at) as last FROM chunks WHERE source=?",
                (label,),
            ).fetchone()
            if recent and recent["last"] and recent["last"] > cutoff:
                continue
            count = _index_source(db, label, cfg)
            if count:
                logger.info("Indexed %d chunks from %s", count, label)
    finally:
        db.close()


# ──────────────────── 相似度计算 ────────────────────

def _cosine_sim(a: List[float], b: List[float]) -> float:
    # 维度不同 = 不同模型的向量，不可比：记 0，不截断、不报错（见「向量索引一致性」）。
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


def _cosine_scan(query_emb: List[float], embs: List[Optional[List[float]]]) -> List[float]:
    """批量余弦（numpy 矩阵乘，一次算完）。返回顺序与输入一一对应。

    纯 Python 逐对 _cosine_sim 在数百~数千行时是秒级 GIL 长占（12-10 线上
    assemble recall=0.2~2.5s、写入去重 ~800ms/条 的元凶）；numpy matvec
    单次 ~1ms，且大矩阵运算释放 GIL，不再卡死同进程的 ASR/流式/同步联想。
    口径与 _cosine_sim 一致：None/空/维度不符（换模型）记 0，零向量记 0；
    float32 精度差 ~1e-6，远小于所有业务阈值。numpy 不可用或异常时回退
    逐对 Python 版。
    """
    n = len(embs)
    if n == 0:
        return []
    try:
        import numpy as np

        seed = np.asarray(query_emb, dtype=np.float32)
        if seed.size == 0:
            return [0.0] * n
        scores = np.zeros(n, dtype=np.float32)
        ok = [i for i, e in enumerate(embs) if e is not None and len(e) == seed.size]
        if ok:
            mat = np.asarray([embs[i] for i in ok], dtype=np.float32)
            denom = np.linalg.norm(mat, axis=1) * max(float(np.linalg.norm(seed)), 1e-12)
            cos = np.where(denom > 0.0, (mat @ seed) / np.maximum(denom, 1e-12), 0.0)
            scores[ok] = cos
        return scores.tolist()
    except Exception:
        return [_cosine_sim(query_emb, e) for e in embs]


# ──────────────────── V3 raw cosine dedup helper ────────────────────


def lookup_cognition_similarities(
    query_emb: List[float],
    *,
    max_chunk_ids: list[int] | None = None,
    limit: int = 10,
) -> list[dict]:
    """V3 (2026-07-23): 在 cognition phase 里找与 query_emb 最相近的 chunk,
    返回原始 cosine 而非 weighted score。

    与 recall_structured 区别:
    - 不应用 weight × cos 的加权 (那是召回场景的 boost)
    - 不应用 time_decay
    - 仅 phase='cognition' (不按 source 名单过滤, 避免漏同源认知)
    - 排除 archived/replaced

    用于 promote_memory 写入时的精准去重 (V3 #1)。

    返回 list[{
        "chunk_id": int, "source": str, "text": str, "raw_cos": float,
        "is_catch_all": bool, "payload": dict|None, "cog_key": str|None,
    }]
    `is_catch_all` 是 catch-all 多主题规则检测 (length >= 350 且 ≥3 个编号/日期 标记),
    命中 catch-all 时禁止 promote dedup 拦截 (修 BUG C).
    """
    import re as _re
    if not query_emb:
        return []
    db = _get_db()
    try:
        if max_chunk_ids:
            placeholders = ",".join("?" * len(max_chunk_ids))
            rows = db.execute(
                f"SELECT id, source, text, embedding, payload, cog_key FROM chunks "
                f"WHERE phase='cognition' AND id IN ({placeholders}) "
                f"AND (cognition_state IS NULL OR cognition_state NOT IN ('replaced','archived')) "
                f"AND embedding IS NOT NULL "
                f"ORDER BY id DESC LIMIT ?",
                list(max_chunk_ids) + [limit]
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT id, source, text, embedding, payload, cog_key FROM chunks "
                "WHERE phase='cognition' "
                "AND (cognition_state IS NULL OR cognition_state NOT IN ('replaced','archived')) "
                "AND embedding IS NOT NULL "
                "ORDER BY id DESC LIMIT 300"  # 限扫 300 行 (避免大库全扫)
            ).fetchall()
        results: list[dict] = []
        # 批量余弦（_cosine_scan）：300 行逐对 Python 版 ≈ 120ms GIL 长占
        embs = [_blob_to_embedding(r["embedding"]) for r in rows]
        sims = _cosine_scan(query_emb, embs)
        for r, cos in zip(rows, sims):
            text = r["text"] or ""
            is_ca = _is_catch_all_chunk(text)
            payload = None
            if r["payload"]:
                try:
                    import json as _j
                    payload = _j.loads(r["payload"])
                except Exception:
                    payload = None
            results.append({
                "chunk_id": r["id"],
                "source": r["source"],
                "raw_cos": cos,
                "text": text,
                "is_catch_all": is_ca,
                "payload": payload,
                "cog_key": r["cog_key"],
            })
        # 按 cos 降序
        results.sort(key=lambda x: x["raw_cos"], reverse=True)
        return results[:limit]
    finally:
        db.close()


# catch-all chunk 启发式 (见 lookup_cognition_similarities BUG C)
import re as _catchall_re
_CATCH_ALL_LEN = 200  # chars; ≥200 + 多主题标记 = catch-all candidate
_CATCH_ALL_NUM_DATES = 3  # 至少 3 个 `\d+\.` 或 `[YYYY-MM-...]` 标记才视为多主题


def _is_catch_all_chunk(text: str) -> bool:
    """检测 chunk 是否 catch-all 多主题规则 — 这些 chunk 词面宽泛会假阳性匹配很多 query,
    在 promote dedup 时应该被降权到 weak_link 而非 duplicate。"""
    if not text or len(text) < _CATCH_ALL_LEN:
        return False
    # 多个独立编号或日期标记 → 多主题
    n_num = len(_catchall_re.findall(r"\n\d+\.|^\d+\.", text))
    n_date = len(_catchall_re.findall(r"\[\d{4}-\d{2}-\d{2}|7/\d+|8/\d+", text))
    return (n_num + n_date) >= _CATCH_ALL_NUM_DATES


# ──────────────────── 扩散激活 ────────────────────

def _load_associations(db: sqlite.Connection, chunk_ids: List[int]) -> Dict[int, float]:
    """加载候选 chunks 的关联 chunk 及其衰减后的权重。"""
    if not chunk_ids:
        return {}
    placeholders = ",".join("?" * len(chunk_ids))
    rows = db.execute(
        f"SELECT chunk_a, chunk_b, weight, last_activated FROM associations "
        f"WHERE chunk_a IN ({placeholders}) OR chunk_b IN ({placeholders})",
        chunk_ids + chunk_ids,
    ).fetchall()

    now = time.time()
    spread_scores: Dict[int, float] = {}
    for row in rows:
        partner = row["chunk_b"] if row["chunk_a"] in chunk_ids else row["chunk_a"]
        if partner in chunk_ids:
            continue
        # 时间衰减
        age_days = (now - row["last_activated"]) / 86400
        decayed = row["weight"] * math.exp(-age_days / _SPREAD_DECAY_DAYS)
        boost = _SPREAD_BOOST * decayed
        spread_scores[partner] = max(spread_scores.get(partner, 0), boost)
    return spread_scores


def _update_associations(db: sqlite.Connection, selected_ids: List[int]) -> None:
    """被同时召回的 chunks 之间建立/增强关联。"""
    now = time.time()
    for i in range(len(selected_ids)):
        for j in range(i + 1, len(selected_ids)):
            a, b = selected_ids[i], selected_ids[j]
            if a > b:
                a, b = b, a
            existing = db.execute(
                "SELECT weight FROM associations WHERE chunk_a=? AND chunk_b=?",
                (a, b),
            ).fetchone()
            if existing:
                db.execute(
                    "UPDATE associations SET weight=weight+1, last_activated=? WHERE chunk_a=? AND chunk_b=?",
                    (now, a, b),
                )
            else:
                db.execute(
                    "INSERT INTO associations (chunk_a, chunk_b, weight, last_activated) VALUES (?, ?, 1, ?)",
                    (a, b, now),
                )
    db.commit()


# ──────────────────── MMR 多样性采样 ────────────────────

def _mmr_select(
    candidates: List[Tuple[int, float, str, str, List[float]]],
    query_emb: List[float],
    max_chars: int,
    existing_embs: Optional[List[List[float]]] = None,
) -> List[Tuple[int, float, str, str]]:
    """MMR 采样：平衡相关性和多样性。

    candidates: [(chunk_id, score, source, text, embedding), ...]
    existing_embs: 已从其他组选出的 chunk embeddings（跨组去重）
    Returns: [(chunk_id, final_score, source, text), ...]
    """
    if not candidates:
        return []

    selected: List[Tuple[int, float, str, str]] = []
    selected_embs: List[List[float]] = list(existing_embs or [])
    remaining = list(candidates)
    total_chars = 0

    while remaining:
        best_idx = -1
        best_mmr = -float("inf")
        best_score = 0.0

        for i, (cid, score, source, text, emb) in enumerate(remaining):
            # 与 query 的相关性
            relevance = score
            # 与已选 chunks 的最大相似度（冗余度）
            redundancy = 0.0
            if selected_embs:
                redundancy = max(_cosine_sim(emb, s) for s in selected_embs)
            # MMR 公式
            mmr = _MMR_LAMBDA * relevance - (1 - _MMR_LAMBDA) * redundancy

            if mmr > best_mmr:
                best_mmr = mmr
                best_idx = i
                best_score = score

        if best_idx < 0:
            break

        cid, score, source, text, emb = remaining.pop(best_idx)
        entry_chars = len(f"\n[{source.upper()} score={best_score:.2f}] {text[:200]}")
        if total_chars + entry_chars > max_chars:
            break

        selected.append((cid, best_score, source, text))
        selected_embs.append(emb)
        total_chars += entry_chars

    return selected


# ──────────────────── 主召回逻辑 ────────────────────

def recall(
    query: str,
    extra_context: str = "",
    max_total_chars: int = 800,
    sources: Optional[List[str]] = None,
    include_obsolete: bool = False,
) -> str:
    """向量联想召回 + 扩散激活 + MMR 多样性采样。

    流程：
    1. query → embedding → 计算所有 chunk 的相似度
    2. top candidates 的关联 chunk 获得扩散加成
    3. MMR 采样选出最终结果（多样性）
    4. 更新联想关联表
    """
    full_query = f"{query} {extra_context}".strip()
    if not full_query:
        return ""

    ensure_indexed(max_age_hours=2.0)

    query_emb = _embed_single(full_query)
    if not query_emb:
        try:
            from domain.memory.memory.recall import recall as keyword_recall
            return keyword_recall(query, extra_context, max_total_chars)
        except Exception:
            return ""

    db = _get_db()
    try:
        # 默认过滤死信认知(用户 2026-07-17 闸门一: replaced/challenged/archived
        # 不进默认召回 — 避免旧矛盾认知投递给模型)
        obsolete_filter = "" if include_obsolete else (
            " AND (cognition_state IS NULL "
            "      OR cognition_state NOT IN ('replaced','challenged','archived'))"
        )
        # 1. 计算所有 chunk 的基础相似度
        if sources:
            placeholders = ",".join("?" * len(sources))
            rows = db.execute(
                f"SELECT id, source, text, embedding, created_at, payload, phase FROM chunks "
                f"WHERE embedding IS NOT NULL AND source IN ({placeholders})"
                f"{obsolete_filter}",
                sources
            ).fetchall()
        else:
            rows = db.execute(
                f"SELECT id, source, text, embedding, created_at, payload, phase FROM chunks "
                f"WHERE embedding IS NOT NULL{obsolete_filter}"
            ).fetchall()

        # chunk_data 扩到 5 元组 (source, text, emb, payload, phase) — V3 #3 让 payload
        # 透传到 render_breadcrumbs, premise/rationale 可以被渲染
        chunk_data: Dict[int, Tuple[str, str, List[float], dict | None, str]] = {}
        base_scores: Dict[int, float] = {}
        now = time.time()

        # 批量余弦（_cosine_scan）：全库逐对 Python 版在几千行时是秒级 GIL 长占，
        # 12-10 线上后台向量道锁 GIL 拖死下一轮同步联想的元凶
        scan_rows: list = []
        scan_embs: list = []
        scan_cfgs: list = []
        for row in rows:
            cfg = _ALL_SOURCES.get(row["source"])
            if not cfg:
                continue
            scan_rows.append(row)
            scan_embs.append(_blob_to_embedding(row["embedding"]))
            scan_cfgs.append(cfg)
        sims = _cosine_scan(query_emb, scan_embs)

        for idx, (row, sim, cfg) in enumerate(zip(scan_rows, sims, scan_cfgs)):
            source = row["source"]
            chunk_emb = scan_embs[idx]
            weighted = sim

            # 时间衰减（仅动态源）
            decay_hours = cfg.get("decay_hours")
            if decay_hours and row["created_at"]:
                age_hours = (now - row["created_at"]) / 3600
                time_factor = math.exp(-age_hours / decay_hours)
                weighted *= max(time_factor, 0.1)  # 最低保留 10%

            threshold = cfg.get("threshold", 0.15)
            if weighted >= threshold:
                cid = row["id"]
                # V3 #3: 透传 payload + phase 到 render_breadcrumbs (premise/rationale 用)
                row_payload = None
                if row["payload"]:
                    try:
                        import json as _j_p
                        row_payload = _j_p.loads(row["payload"])
                    except Exception:
                        row_payload = None
                chunk_data[cid] = (source, row["text"], chunk_emb, row_payload, row["phase"] or "experience")
                base_scores[cid] = weighted

        if not base_scores:
            return ""

        # 2. 扩散激活：top candidates 的关联 chunk 获得加成
        top_ids = sorted(base_scores, key=base_scores.get, reverse=True)[:5]
        spread_scores = _load_associations(db, top_ids)

        # 合并扩散分数到基础分数
        final_scores = dict(base_scores)
        for cid, boost in spread_scores.items():
            if cid in chunk_data:
                final_scores[cid] = final_scores.get(cid, 0) + boost
            elif cid not in final_scores:
                # 关联 chunk 可能低于基础阈值但被扩散激活
                row = db.execute(
                    "SELECT source, text, embedding FROM chunks WHERE id=?", (cid,)
                ).fetchone()
                if row and row["embedding"]:
                    source = row["source"]
                    cfg = _ALL_SOURCES.get(source)
                    if cfg:
                        chunk_emb = _blob_to_embedding(row["embedding"])
                        sim = _cosine_sim(query_emb, chunk_emb)
                        if sim + boost >= cfg.get("threshold", 0.15):
                            # V3 #3: 关联 chunk 也能透传 payload(查不到的 fallback None/experience)
                            chunk_data[cid] = (source, row["text"], chunk_emb, None, "experience")
                            final_scores[cid] = sim + boost

        # 3. 构建候选列表并按源类型分组，分层 MMR（保证对话类记忆不被摘要淹没）
        candidates = []
        for cid, score in final_scores.items():
            if cid in chunk_data:
                source, text, emb, payload_v3, phase_v3 = chunk_data[cid]
                candidates.append((cid, score, source, text, emb, payload_v3, phase_v3))

        candidates.sort(key=lambda x: x[1], reverse=True)

        _MMR_GROUPS = {
            "conversation": 0.20,     # 20% 预算给对话
            "digest": 0.25,           # 25% 给 digest（session/day/week）
            "file": 0.55,             # 55% 给文件源（identity/journal/notes 等）
        }

        def _source_group(source: str) -> str:
            if source == "conversation":
                return "conversation"
            if source.startswith("digest_"):
                return "digest"
            return "file"

        group_budgets = {}
        group_candidates = {}
        for cid, score, source, text, emb, payload_v3, phase_v3 in candidates:
            group = _source_group(source)
            group_candidates.setdefault(group, []).append(
                (cid, score, source, text, emb, payload_v3, phase_v3)
            )

        for group, ratio in _MMR_GROUPS.items():
            group_budgets[group] = int(max_total_chars * ratio)

        selected = []
        selected_ids = []
        # 按优先级排序：conversation > digest > file
        for group in ["conversation", "digest", "file"]:
            gc = group_candidates.get(group, [])
            if not gc:
                continue
            # 已选 chunk 的 embedding 用于 MMR 冗余过滤
            existing_embs = [chunk_data[cid][2] for cid, _, _, _ in selected if cid in chunk_data]
            group_selected = _mmr_select(
                gc, query_emb, group_budgets[group],
                existing_embs=existing_embs,
            )
            selected.extend(group_selected)
            selected_ids.extend(cid for cid, _, _, _ in group_selected)

        if not selected:
            return ""

        # 5. 格式化输出
        source_labels = {
            "identity": "自我", "journal": "日记", "notes": "笔记",
            "goals": "目标", "plans": "计划", "him": "用户记忆",
            "conversation": "对话", "digest_session": "经历摘要",
            "digest_day": "日摘要", "digest_week": "周摘要",
            "rules": "行为规则", "context": "上下文", "lessons": "教训",
        }
        lines = ["[联想记忆 — 向量召回的相关片段]"]
        total_chars = 0
        for cid, score, source, text in selected:
            tag = source_labels.get(source, source.upper())
            entry = f"\n[{tag} score={score:.2f}] {text[:200]}"
            lines.append(entry)
            total_chars += len(entry)

        if len(lines) <= 1:
            return ""

        lines.append("\n[/联想记忆]")

        # 6. 更新联想关联
        selected_ids = [cid for cid, _, _, _ in selected]
        if len(selected_ids) >= 2:
            _update_associations(db, selected_ids)

        return "".join(lines)
    finally:
        db.close()


def recall_structured(
    query: str,
    extra_context: str = "",
    max_total_chars: int = 800,
    sources: Optional[List[str]] = None,
    include_obsolete: bool = False,
) -> List[Dict[str, Any]]:
    """同 recall() 但返回结构化 list, 带 chunk_id / source / text / score。

    facade unified_recall 用这个版本, 避免 P2 之前 facade 只能走文本解析、
    chunk_id 全是 -1 导致 RRF 对应不上真实 chunk 的设计漏洞。
    内部逻辑与 recall() 一致, 只是把组装 cut 改 list[dict]。
    特殊打分: cognition 类(source=rules/lessons/self_knowledge/knowledge)
    加 +0.5 boost, 让它们排到 experience 经历之上, 对齐设计 §6.6。
    """
    import json as _json
    full_query = f"{query} {extra_context}".strip()
    if not full_query:
        return []

    ensure_indexed(max_age_hours=2.0)
    query_emb = _embed_single(full_query)
    if not query_emb:
        return []

    db = _get_db()
    try:
        # 闸门一(2026-07-17): 默认过滤死信认知 replaced/challenged/archived
        obsolete_filter = "" if include_obsolete else (
            " AND (cognition_state IS NULL "
            "      OR cognition_state NOT IN ('replaced','challenged','archived'))"
        )
        if sources:
            placeholders = ",".join("?" * len(sources))
            rows = db.execute(
                f"SELECT id, source, text, embedding, created_at, phase, payload FROM chunks "
                f"WHERE embedding IS NOT NULL AND source IN ({placeholders})"
                f"{obsolete_filter}",
                sources
            ).fetchall()
        else:
            rows = db.execute(
                f"SELECT id, source, text, embedding, created_at, phase, payload FROM chunks "
                f"WHERE embedding IS NOT NULL{obsolete_filter}"
            ).fetchall()

        now = time.time()
        chunk_data: Dict[int, Tuple[str, str, List[float], str]] = {}
        final_scores: Dict[int, float] = {}

        # 批量余弦（_cosine_scan）：后台向量道每轮的全库扫描，逐对 Python 版
        # 是秒级 GIL 长占（12-10 线上 assemble recall=0.2~2.5s 的主犯）
        scan_rows: list = []
        scan_embs: list = []
        scan_cfgs: list = []
        for row in rows:
            cfg = _ALL_SOURCES.get(row["source"])
            if not cfg:
                continue
            scan_rows.append(row)
            scan_embs.append(_blob_to_embedding(row["embedding"]))
            scan_cfgs.append(cfg)
        sims = _cosine_scan(query_emb, scan_embs)

        for idx, (row, cfg) in enumerate(zip(scan_rows, scan_cfgs)):
            source = row["source"]
            chunk_emb = scan_embs[idx]
            sim = sims[idx]
            decay_hours = cfg.get("decay_hours")
            if decay_hours and row["created_at"]:
                age_hours = (now - row["created_at"]) / 3600
                time_factor = math.exp(-age_hours / decay_hours)
                sim *= max(time_factor, 0.1)
            # Cognition 微提权: +0.05 打破 tie, 不会把 conversation 挤掉
            # 阈值不再特殊放宽 — cognition 必须真实相似≥ threshold 才入选
            phase = row["phase"] if "phase" in row.keys() else ""
            if phase == "cognition":
                sim += 0.05
            # 统一阈值: 认知类不再 -0.5 放水(旧 bug 让所有认知无条件通过)
            if sim >= cfg.get("threshold", 0.55):
                cid = row["id"]
                chunk_data[cid] = (source, row["text"], chunk_emb, phase)
                final_scores[cid] = sim

        if not final_scores:
            return []

        # 简化:不带 MMR, 按 score 排序 + 字符预算
        sorted_cands = sorted(final_scores.items(), key=lambda x: x[1], reverse=True)
        out: List[Dict[str, Any]] = []
        total = 0
        import json as _recall_json
        for cid, score in sorted_cands:
            if total >= max_total_chars:
                break
            source, text, _, phase = chunk_data[cid]
            text_slice = text[:200]
            # V3 #3: 透传 payload (premise/rationale/key/value) 让 render_breadcrumbs 能渲染推论链
            row_payload = None
            try:
                raw_row = next((r for r in rows if r["id"] == cid), None)
                if raw_row and raw_row["payload"]:
                    row_payload = _recall_json.loads(raw_row["payload"])
            except Exception:
                row_payload = None
            # V6 #6: 透传 created_at 给 render_breadcrumbs 显示认知年龄
            row_created = 0
            try:
                raw_row = next((r for r in rows if r["id"] == cid), None)
                if raw_row and raw_row["created_at"]:
                    row_created = float(raw_row["created_at"])
            except Exception:
                pass
            out.append({
                "chunk_id": int(cid),
                "source": source,
                "text": text_slice,
                "score": float(score),
                "phase": phase,
                "payload": row_payload,
                "created_at": row_created,
            })
            total += len(text_slice)
        return out
    finally:
        db.close()


def latest_structured(sources: List[str], limit: int = 3) -> List[Dict[str, Any]]:
    """按写入时间倒序取指定来源的**存活**切片——确定性查询，不走向量/词法检索。

    给「近期教训」这类"按新近度取"的常驻块用。此前那类块拿一句固定查询
    （"近期教训 经验 反思"）去做语义检索，选出来的是最像这几个词的教训，
    不是最近的——每次唤醒这一块一字不变（2026-11-26 活库 dump 实证）。

    存活 = 未被取代、未被质疑降级、未归档（与 recall_structured 的 obsolete 口径一致）。
    返回 [{chunk_id, source, text, created_at}]，全量正文（截断由调用方按预算做）。
    """
    if not sources:
        return []
    placeholders = ",".join("?" * len(sources))
    db = _get_db()
    try:
        rows = db.execute(
            f"SELECT id, source, text, created_at FROM chunks "
            f"WHERE source IN ({placeholders}) "
            f"AND (cognition_state IS NULL "
            f"     OR cognition_state NOT IN ('replaced','challenged','archived')) "
            f"ORDER BY created_at DESC, id DESC LIMIT ?",
            [*sources, int(limit)],
        ).fetchall()
    finally:
        db.close()
    return [
        {
            "chunk_id": int(r["id"]),
            "source": r["source"],
            "text": r["text"] or "",
            "created_at": float(r["created_at"] or 0),
        }
        for r in rows
    ]


__all__ = ["recall", "ensure_indexed"]