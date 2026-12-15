"""向量索引一致性：一个索引只能有一个向量模型（2026-11-27 活库实证回归）。

活库实证（小满实例）：
- 嵌入接口欠费期间，壳 root 上的本地 bge-m3 兜底把 1024 维向量写进智谱 embedding-3
  的 2048 维索引（连同 11-18 那次故障共 112 条）；
- ``_cosine_sim`` 按 zip 截断到短的一侧，跨模型"相似度"是无意义的数且不报错；
- 唯一可比的那条规则 #9507 靠向量分冲上 6/8 次无关检索的首位，8 条存活认知自写入
  起向量检索不到；
- 日志里 109 条「429 Too Many Requests」，服务端实际返回的是「1113 余额不足」；
- 会话摘要 / 文件切片 / 对话切片在拿不到向量时整条跳过不入库——此前被兜底掩盖，
  词法路（FTS 建在 chunks 上）也跟着找不到它们。

锁定：
- 维度 ≠ 索引维度的向量不落库（置 None）、不参与比较；
- 维度 ≠ 索引维度的存量行视同欠账，索引模型可用时自动重嵌；旧库按多数派推定维度；
- 换向量模型：新模型首次成功即接管索引维度，无需删库重建；
- 嵌入接口不可用时文本照常落库（向量留空），失败日志带服务端错误码与文案。

假向量接口只替换 HTTP 一层——准入、落账、补嵌都走真实代码。
"""

from __future__ import annotations

import io
import json
import logging
import sqlite3
import struct
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

DIM = 16  # 索引模型维度（测试用小维度，逻辑与维度无关）
FOREIGN_DIM = 8  # 另一个模型（本地兜底）的维度
TOPICS = ("alpha", "beta")


def _topic_vector(text: str, dim: int) -> list[float]:
    """测试用确定性向量：按话题词一热，正交即不相似。"""
    vec = [0.0] * dim
    for idx, topic in enumerate(TOPICS):
        if topic in text:
            vec[idx] = 1.0
            return vec
    vec[-1] = 1.0
    return vec


class _FakeResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *exc: Any) -> None:
        return None


class _FakeProvider:
    """假向量接口（配置的索引模型）。"""

    def __init__(self) -> None:
        self.down = False
        self.dim = DIM
        self.vectors: list[list[float] | None] | None = None  # 按输入顺序指定返回
        self.calls = 0

    def __call__(self, req: Any, timeout: int = 0) -> _FakeResponse:
        self.calls += 1
        if self.down:
            raise urllib.error.URLError("embedding provider offline")
        texts = json.loads(req.data.decode("utf-8"))["input"]
        vectors = self.vectors if self.vectors is not None else [
            _topic_vector(t, self.dim) for t in texts
        ]
        data = [
            {"index": i, "embedding": v} for i, v in enumerate(vectors) if v is not None
        ]
        return _FakeResponse({"data": data})


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """隔离的实例记忆库 + 假向量接口。"""
    instance_dir = tmp_path / "apps" / "inst-vec"
    (instance_dir / "data" / "memories").mkdir(parents=True)
    import infrastructure.config as cfg

    monkeypatch.setenv("DIGITAL_LIFE_INSTANCE_ID", "inst-vec")
    monkeypatch.setattr(cfg, "get_instance_dir", lambda iid=None: instance_dir)

    import domain.memory.memory.recall.vector as vec

    provider = _FakeProvider()
    vec._INDEX_DIM_CACHE.clear()
    vec._INDEX_DIM_PERSISTED.clear()
    monkeypatch.setattr(vec, "_get_api_key", lambda: "test-key")
    monkeypatch.setattr(
        vec, "_embed_cfg", lambda: ("test-embedding", "https://example.invalid/v1/embeddings")
    )
    monkeypatch.setattr(urllib.request, "urlopen", provider)
    yield {"vec": vec, "api": provider, "dir": instance_dir}
    vec._INDEX_DIM_CACHE.clear()
    vec._INDEX_DIM_PERSISTED.clear()


_seq = 0


def _insert(
    store: dict[str, Any], text: str, emb: list[float] | None, source: str = "lesson"
) -> int:
    global _seq
    _seq += 1
    vec = store["vec"]
    db = vec._get_db()
    try:
        cur = db.execute(
            "INSERT INTO chunks (source, chunk_hash, text, embedding, file_mtime, created_at, "
            " phase, cognition_state) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (source, f"{source}:{_seq}", text,
             vec._embedding_to_blob(emb) if emb else None,
             time.time(), time.time(), "cognition", "active"),
        )
        db.commit()
        return int(cur.lastrowid)
    finally:
        db.close()


def _row(store: dict[str, Any], chunk_id: int) -> sqlite3.Row:
    db = store["vec"]._get_db()
    try:
        return db.execute("SELECT * FROM chunks WHERE id=?", (chunk_id,)).fetchone()
    finally:
        db.close()


def _dim_of(blob: bytes | None) -> int | None:
    return len(blob) // struct.calcsize("d") if blob else None


# ──────────────────── 比较：不同维度不可比 ────────────────────


def test_cosine_of_different_dims_is_zero_not_truncated() -> None:
    """旧实现 zip 截断：[1,0,0,0] 与 [1,1] 的"相似度"是 0.707，足以越过 0.5 的召回线。"""
    from domain.memory.memory.recall.vector import _cosine_sim

    assert _cosine_sim([1.0, 0.0, 0.0, 0.0], [1.0, 1.0]) == 0.0
    assert _cosine_sim([1.0, 0.0], [0.0, 1.0, 0.0, 0.0]) == 0.0
    assert _cosine_sim([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)


def test_query_from_another_model_finds_nothing_instead_of_garbage(store: dict[str, Any]) -> None:
    """查询向量是别的模型（本地兜底）算的 → 向量路不出结果，而不是拿截断后的假分排序。"""
    vec = store["vec"]
    _insert(store, "alpha 规则：交付文档一律先转 docx", _topic_vector("alpha", DIM))

    store["api"].vectors = [_topic_vector("alpha", FOREIGN_DIM)]
    assert vec.recall_structured("alpha 交付文档") == []

    store["api"].vectors = None
    assert len(vec.recall_structured("alpha 交付文档")) == 1


def test_index_model_query_never_returns_foreign_dim_row(store: dict[str, Any]) -> None:
    """索引模型的查询遇到外来维度的行：余弦记 0，不会被截断后的假高分顶上来。"""
    vec = store["vec"]
    _insert(store, "alpha 规则：交付文档一律先转 docx", _topic_vector("alpha", FOREIGN_DIM))
    _insert(store, "beta 规则：发版前先跑全量测试", _topic_vector("beta", DIM))

    hits = vec.recall_structured("alpha 交付文档")
    assert hits == [], "外来维度的行靠 zip 截断得到了假高分"


# ──────────────────── 落库：越界向量按 None 处理 ────────────────────


def test_foreign_vectors_are_dropped_at_admission(store: dict[str, Any]) -> None:
    vec = store["vec"]
    _insert(store, "beta 规则：发版前先跑全量测试", _topic_vector("beta", DIM))

    store["api"].vectors = [
        _topic_vector("alpha", FOREIGN_DIM),  # 外来模型
        _topic_vector("beta", DIM),           # 索引模型
        None,
    ]
    out = vec._embed_texts(["alpha 文档", "beta 测试", "gamma 无关"])
    assert out is not None
    assert [len(v) if v else None for v in out] == [None, DIM, None]


# ──────────────────── 补嵌：越界行视同欠账 ────────────────────


def test_foreign_dim_rows_are_reembedded_with_index_model(store: dict[str, Any]) -> None:
    vec = store["vec"]
    ok = _insert(store, "alpha 规则：交付文档一律先转 docx", _topic_vector("alpha", DIM))
    foreign = _insert(store, "alpha 规则：交付前先读一遍产物原文", _topic_vector("alpha", FOREIGN_DIM))
    missing = _insert(store, "alpha 规则：转述前先核对数字", None)

    assert vec.embed_pending_embeddings() == 2

    assert _dim_of(_row(store, ok)["embedding"]) == DIM
    for cid in (foreign, missing):
        assert _dim_of(_row(store, cid)["embedding"]) == DIM
    assert vec.embed_pending_embeddings() == 0, "补完不再重复请求"


def test_legacy_store_index_dim_is_the_majority_dim(store: dict[str, Any]) -> None:
    vec = store["vec"]
    assert vec._index_dim() is None, "空索引：维度未知"

    for text in ("alpha 一", "alpha 二", "beta 三"):
        _insert(store, text, _topic_vector(text, DIM))
    _insert(store, "alpha 外来", _topic_vector("alpha", FOREIGN_DIM))

    assert vec._index_dim() == DIM

    # 读路径不写库：推定结果只进进程内缓存，配置的接口首次成功后才落账。
    db = vec._get_db()
    try:
        assert db.execute("SELECT COUNT(*) FROM vector_index_meta").fetchone()[0] == 0
    finally:
        db.close()
    vec._embed_texts(["alpha 文档"])
    db = vec._get_db()
    try:
        recorded = db.execute("SELECT value FROM vector_index_meta WHERE key='index_dim'").fetchone()
    finally:
        db.close()
    assert recorded is not None and int(recorded[0]) == DIM, "接口成功一次即落账"


def test_mixed_legacy_store_takes_the_configured_models_known_dim(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧库里别的模型的向量占了多数（2026-11-27 小力实例：17 条外来 vs 13 条本尊）——
    多数派会说错；配置模型有已知维度时以它为准。"""
    vec = store["vec"]
    monkeypatch.setattr(vec, "_KNOWN_MODEL_DIMS", {"test-embedding": DIM})
    for i in range(5):
        _insert(store, f"外来 {i}", _topic_vector("alpha", FOREIGN_DIM))
    for text in ("本尊 一", "本尊 二"):
        _insert(store, text, _topic_vector(text, DIM))

    assert vec._index_dim() == DIM


def test_index_dim_is_readable_while_a_caller_holds_the_write_lock(store: dict[str, Any]) -> None:
    """文件切片重建正拿着写锁（2026-11-27 线上实锤）：维度照样要读得出来——
    此前读路径里夹了一次写，撞锁后被当成"空索引"，本地兜底由此混进索引。"""
    vec = store["vec"]
    _insert(store, "alpha 规则：交付文档一律先转 docx", _topic_vector("alpha", DIM))

    holder = sqlite3.connect(str(store["dir"] / "data" / "memories" / "memory_vectors.db"))
    holder.execute("PRAGMA busy_timeout = 300")
    holder.execute("DELETE FROM chunks WHERE source='lesson'")
    try:
        started = time.monotonic()
        assert vec._index_dim() == DIM
        assert time.monotonic() - started < 2.0, "读维度不该去等锁"
        store["api"].vectors = [_topic_vector("alpha", FOREIGN_DIM), _topic_vector("alpha", DIM)]
        assert [len(v) if v else None for v in vec._embed_texts(["a", "b"])] == [None, DIM]
        assert vec._fallback_allowed() is False
    finally:
        holder.rollback()
        holder.close()


def test_undeterminable_index_rejects_vectors_and_fallback(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """读不出来 ≠ 空索引：不能断言可比就整批不落；兜底也不放行。"""
    vec = store["vec"]

    def _boom() -> None:
        raise vec._IndexDimUnknown("disk I/O error")

    monkeypatch.setattr(vec, "_index_dim", _boom)
    assert vec._embed_texts(["a", "b"]) == [None, None]
    assert vec._fallback_allowed() is False
    assert vec.embed_pending_embeddings() == 0


def test_fallback_is_allowed_only_while_the_index_is_empty(store: dict[str, Any]) -> None:
    vec = store["vec"]
    assert vec._fallback_allowed() is True
    _insert(store, "alpha 规则", _topic_vector("alpha", DIM))
    assert vec._fallback_allowed() is False


def test_new_model_takes_over_index_dim_without_rebuild(store: dict[str, Any]) -> None:
    """整库都是外来模型的向量（如：空索引期间被本地兜底填满）——索引模型首次成功即接管。"""
    vec = store["vec"]
    ids = [
        _insert(store, "alpha 旧向量一", _topic_vector("alpha", FOREIGN_DIM)),
        _insert(store, "beta 旧向量二", _topic_vector("beta", FOREIGN_DIM)),
    ]
    assert vec._index_dim() == FOREIGN_DIM

    admitted = vec._embed_texts(["alpha 新模型"])
    assert admitted is not None and admitted[0] is not None and len(admitted[0]) == DIM
    assert vec._index_dim() == DIM

    assert vec.embed_pending_embeddings() == 2
    for cid in ids:
        assert _dim_of(_row(store, cid)["embedding"]) == DIM


# ──────────────────── 失败可读：带服务端错误码 ────────────────────


def test_provider_error_is_logged_with_code_and_message(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """HTTP 429 的状态行看不出欠费——服务端 body 里写着 1113 余额不足。"""
    vec = store["vec"]
    body = '{"error": {"code": "1113", "message": "余额不足或无可用资源包,请充值。"}}'

    def _out_of_balance(req: Any, timeout: int = 0) -> None:
        raise urllib.error.HTTPError(
            req.full_url, 429, "Too Many Requests", None, io.BytesIO(body.encode("utf-8"))
        )

    monkeypatch.setattr(urllib.request, "urlopen", _out_of_balance)

    with caplog.at_level(logging.WARNING, logger="domain.memory.recall.vector"):
        assert vec._embed_texts(["连通性测试"]) is None

    failures = [r.getMessage() for r in caplog.records if "Embedding API failed" in r.getMessage()]
    assert failures, "失败必须以 warning 暴露"
    assert "1113" in failures[0] and "余额不足" in failures[0]


# ──────────────────── 写入耐久：拿不到向量也要落文本 ────────────────────


def test_file_chunks_are_written_without_embedding_while_provider_down(store: dict[str, Any]) -> None:
    vec = store["vec"]
    (store["dir"] / "data" / "memories" / "CONSCIOUSNESS.md").write_text(
        "# 意识内核\n\n我是 inst-vec，交付文档一律先转 docx，发版前先跑全量测试。\n", encoding="utf-8"
    )

    store["api"].down = True
    vec.ensure_indexed(max_age_hours=0)
    db = vec._get_db()
    try:
        rows = db.execute("SELECT embedding FROM chunks WHERE source='identity'").fetchall()
    finally:
        db.close()
    assert rows, "接口不可用时文件切片也要入库（词法路靠它）"
    assert all(r["embedding"] is None for r in rows)

    store["api"].down = False
    assert vec.embed_pending_embeddings() == len(rows)
    db = vec._get_db()
    try:
        assert all(
            _dim_of(r[0]) == DIM
            for r in db.execute("SELECT embedding FROM chunks WHERE source='identity'")
        )
    finally:
        db.close()


def test_session_digest_is_written_without_embedding_while_provider_down(store: dict[str, Any]) -> None:
    from domain.memory.memory.summaries import consolidation_runtime as cr

    digest = (
        "数字生命检查了工作区文件结构与交付物索引，确认 wxauto Windows 交付包已打包完好但未实机验证，"
        "随后把待办看板同步了一遍并补记了两条交接事项，最后主动休息。"
    )
    store["api"].down = True
    cr._index_digest_to_vectors(digest, "session", "sess-digest")

    db = store["vec"]._get_db()
    try:
        row = db.execute(
            "SELECT id, embedding, text FROM chunks WHERE source='digest_session' AND chunk_hash=?",
            ("session:sess-digest",),
        ).fetchone()
    finally:
        db.close()
    assert row is not None and row["embedding"] is None and row["text"] == digest


def _seed_state_db(store: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> list[float]:
    from domain.memory.memory.summaries import consolidation_runtime as cr

    state_path = store["dir"] / "data" / "state.db"
    db = sqlite3.connect(str(state_path))
    db.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY)")
    db.execute(
        "CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, "
        "timestamp REAL)"
    )
    db.execute("INSERT INTO sessions (id) VALUES ('sess-conv')")
    base = time.time() - 300
    stamps = [base + 1, base + 2, base + 3]
    for idx, ts in enumerate(stamps, start=1):
        # 2026-12-11 写入分离：user 行不再入库 → 种子用 assistant 结论行
        # （"结论"开头过过程话闸）。本文件锁的是索引机制（时间戳/无向量落库），
        # 不是角色准入。
        content = (
            f"结论第{idx}件事：本周的数据拉取进展已整理成文档，包含每天拉取的条数和份数，"
            "并在文档末尾附上每一天的明细表格和异常说明，方便会上直接过一遍，明天上午开会前发到项目群。"
        )
        assert len(content) >= 80, "对话切片的入库门槛是 80 字，测试语料不能低于它"
        db.execute(
            "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
            ("sess-conv", "assistant", content, ts),
        )
    db.commit()
    db.close()
    monkeypatch.setattr(cr, "get_runtime_state_db_path", lambda: state_path)
    return stamps


def _conversation_stamps(store: dict[str, Any]) -> dict[str, float]:
    db = store["vec"]._get_db()
    try:
        return {
            r["chunk_hash"]: r["created_at"]
            for r in db.execute(
                "SELECT chunk_hash, created_at FROM chunks WHERE source='conversation'"
            )
        }
    finally:
        db.close()


def test_conversation_chunks_keep_their_own_timestamps(store: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """批内有一条已入库被跳过时，后面切片的时间戳不得错位（此前取的是过滤前的时间列）。"""
    from domain.memory.memory.summaries import consolidation_runtime as cr

    t1, t2, t3 = _seed_state_db(store, monkeypatch)
    existing = _insert(store, "[user] 已入库的第二条", _topic_vector("beta", DIM), source="conversation")
    db = store["vec"]._get_db()
    try:
        db.execute("UPDATE chunks SET chunk_hash=? WHERE id=?", (f"conversation:sess-conv:{t2}", existing))
        db.commit()
    finally:
        db.close()

    assert cr.index_conversations(max_age_hours=1.0) == 2

    stamps = _conversation_stamps(store)
    assert stamps[f"conversation:sess-conv:{t1}"] == t1
    assert stamps[f"conversation:sess-conv:{t3}"] == t3, "第三条消息的时间戳被错位成了第二条的"


def test_conversation_chunks_are_written_without_embedding_while_provider_down(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from domain.memory.memory.summaries import consolidation_runtime as cr

    _seed_state_db(store, monkeypatch)

    store["api"].down = True
    assert cr.index_conversations(max_age_hours=1.0) == 3

    db = store["vec"]._get_db()
    try:
        rows = db.execute("SELECT embedding FROM chunks WHERE source='conversation'").fetchall()
    finally:
        db.close()
    assert len(rows) == 3 and all(r["embedding"] is None for r in rows)

    store["api"].down = False
    assert store["vec"].embed_pending_embeddings() == 3


def test_session_end_drains_pending_embeddings_in_one_go(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from domain.memory.memory.summaries import consolidation_runtime as cr

    vec = store["vec"]
    batches = iter([32, 32, 5, 99])
    calls: list[int] = []

    def _fake_backfill(limit: int = 32) -> int:
        calls.append(limit)
        return next(batches)

    monkeypatch.setattr(vec, "embed_pending_embeddings", _fake_backfill)
    assert cr._drain_pending_embeddings() == 69
    assert len(calls) == 3, "不足一批即说明没有欠账，不再继续请求"

    monkeypatch.setattr(vec, "embed_pending_embeddings", lambda limit=32: 0)
    assert cr._drain_pending_embeddings() == 0


def test_digest_write_lands_without_embedding_and_replaces(store: dict[str, Any]) -> None:
    """digest 向量写入：嵌入不可用时文本先落库待补嵌；同一 period 是替换不是追加。

    仓库版此路径曾因写 sqlite3.Row 抛 NameError 被吞（session 摘要时代）；
    v6 起统一走 _index_digest_to_vectors（slot/segment/day/week 同路）。
    """
    from domain.memory.memory.summaries import consolidation_runtime as cr

    summary = (
        "数字生命在早晨闹钟唤醒后按早起计划调用 daily_planner 方法论做晨间规划，"
        "确认了今日出报与晚间复盘两件事的交接，并把待办看板同步了一遍。"
    )

    store["api"].down = True
    cr._index_digest_to_vectors(summary, "slot", "2026-11-30#上午")

    db = store["vec"]._get_db()
    try:
        row = db.execute(
            "SELECT text, embedding FROM chunks WHERE source='digest_slot' AND chunk_hash=?",
            ("slot:2026-11-30#上午",),
        ).fetchone()
    finally:
        db.close()
    assert row is not None and row["text"] == summary and row["embedding"] is None

    store["api"].down = False
    assert store["vec"].embed_pending_embeddings() == 1

    cr._index_digest_to_vectors(summary + "补充一句。", "slot", "2026-11-30#上午")
    db = store["vec"]._get_db()
    try:
        row = db.execute(
            "SELECT text, embedding FROM chunks WHERE chunk_hash=?", ("slot:2026-11-30#上午",)
        ).fetchone()
        count = db.execute("SELECT COUNT(*) FROM chunks WHERE chunk_hash='slot:2026-11-30#上午'").fetchone()[0]
    finally:
        db.close()
    assert row["text"] == summary + "补充一句。" and _dim_of(row["embedding"]) == DIM
    assert count == 1, "同一时段行是原地覆盖，不是追加"


def test_file_reindex_does_not_hold_a_write_lock_across_the_embedding_call(
    store: dict[str, Any],
) -> None:
    """旧切片先删后插，中间夹着一次网络调用——写锁跨越整个调用，同进程其他写入一律撞锁。"""
    vec = store["vec"]
    stale = _insert(store, "# 意识内核 旧版本", _topic_vector("beta", DIM), source="identity")
    _update(store, stale, phase="experience")
    (store["dir"] / "data" / "memories" / "CONSCIOUSNESS.md").write_text(
        "# 意识内核\n\n我是 inst-vec，交付文档一律先转 docx。\n", encoding="utf-8"
    )

    def _competing_writer(req: Any, timeout: int = 0) -> Any:
        other = sqlite3.connect(str(store["dir"] / "data" / "memories" / "memory_vectors.db"), timeout=0.3)
        try:
            other.execute("UPDATE chunks SET activation = activation")
            other.commit()
        finally:
            other.close()
        return _FakeProvider()(req, timeout)

    store.__setitem__("api", _FakeProvider())
    import urllib.request as _ur

    original = _ur.urlopen
    _ur.urlopen = _competing_writer
    try:
        vec.ensure_indexed(max_age_hours=0)
    finally:
        _ur.urlopen = original

    db = vec._get_db()
    try:
        rows = db.execute("SELECT text, length(embedding) AS b FROM chunks WHERE source='identity'").fetchall()
    finally:
        db.close()
    assert [r["text"] for r in rows] == ["# 意识内核\n\n我是 inst-vec，交付文档一律先转 docx。\n"]
    assert all(r["b"] == DIM * 8 for r in rows)


def _update(store: dict[str, Any], chunk_id: int, **fields: Any) -> None:
    db = store["vec"]._get_db()
    try:
        sets = ", ".join(f"{k}=?" for k in fields)
        db.execute(f"UPDATE chunks SET {sets} WHERE id=?", (*fields.values(), chunk_id))
        db.commit()
    finally:
        db.close()


def test_unreadable_store_raises_instead_of_reading_as_empty(
    store: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实的读失败路径：库打不开必须报"读不出来"，不能悄悄当成空索引。"""
    vec = store["vec"]
    blocked = tmp_path / "blocked.db"
    blocked.mkdir()  # 存在但打不开
    monkeypatch.setattr(vec, "_get_db_path", lambda: blocked)

    with pytest.raises(vec._IndexDimUnknown):
        vec._index_dim()
    assert vec._fallback_allowed() is False
