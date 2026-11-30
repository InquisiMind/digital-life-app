"""记忆写入耐久 + 接班认知向量 + 关联覆盖面（2026-11-26 活库审计回归）。

活库实证（小满实例）：
- ``add_cognition`` 206 次里 38 次（18%）因嵌入接口失败被整体拒绝——嵌入是同步
  调用、不重试、无队列，接口 401 / 离线期间 agent 的沉淀静默丢失；
- supersede 的接班认知 33 条全部没有 embedding（占存活认知 17/56）：语义召回
  看不见任何规则的最新版本；
- 自动关联 ``LIMIT 200``、语义邻居 ``LIMIT 500`` 都没有 ORDER BY，库一大就只看
  得见最早的那批认知。

锁定：
- 嵌入接口不可用时写入照常落库（向量留空、词法路仍可召回），接口恢复后补嵌；
- supersede / revise 之后正文与向量同步；
- 完全一致拦截不依赖嵌入接口（FTS 取候选 + 同一 jaccard 判据）；
- 关联与语义邻居看得到库里最新的认知。
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest


def _topic_vector(text: str) -> list[float]:
    """测试用确定性向量：按话题词一热，正交即不相似。"""
    for idx, topic in enumerate(("alpha", "beta", "gamma")):
        if topic in text:
            base = [0.0, 0.0, 0.0]
            base[idx] = 1.0
            return base
    return [0.0, 0.0, 1.0]


@pytest.fixture
def mem_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """隔离的实例记忆库 + 可开关的假嵌入接口。"""
    instance_dir = tmp_path / "apps" / "inst-dur"
    (instance_dir / "data" / "memories").mkdir(parents=True)
    import infrastructure.config as cfg

    monkeypatch.setenv("DIGITAL_LIFE_INSTANCE_ID", "inst-dur")
    monkeypatch.setattr(cfg, "get_instance_dir", lambda iid=None: instance_dir)

    import domain.memory.memory.recall.vector as vec

    state = {"up": True}

    def _fake_embed(text: str) -> list[float] | None:
        if not state["up"] or not (text or "").strip():
            return None
        return _topic_vector(text)

    monkeypatch.setattr(vec, "_embed_single", _fake_embed)
    monkeypatch.setattr(
        vec, "_embed_texts", lambda texts: [_fake_embed(t) for t in texts]
    )
    return {"vec": vec, "state": state}


def _embedding_of(vec: Any, chunk_id: int) -> list[float] | None:
    db = vec._get_db()
    try:
        row = db.execute(
            "SELECT embedding FROM chunks WHERE id=?", (chunk_id,)
        ).fetchone()
        blob = row["embedding"] if row else None
    finally:
        db.close()
    return vec._blob_to_embedding(blob) if blob else None


def _insert_cognition(
    vec: Any,
    text: str,
    *,
    topic: str,
    state: str = "active",
    vector: list[float] | None = None,
) -> int:
    db = vec._get_db()
    try:
        cur = db.execute(
            "INSERT INTO chunks (source, chunk_hash, text, embedding, file_mtime, created_at, "
            "phase, cognition_state) VALUES (?, ?, ?, ?, ?, ?, 'cognition', ?)",
            (
                "rule",
                f"test:{text}",
                text,
                vec._embedding_to_blob(vector or _topic_vector(topic)),
                time.time(),
                time.time(),
                state,
            ),
        )
        db.commit()
        return int(cur.lastrowid)
    finally:
        db.close()


# ── 写入耐久：嵌入接口不可用不丢件 ────────────────────────────────────────


def test_add_cognition_survives_embedding_outage(mem_store: dict[str, Any]) -> None:
    from domain.memory.memory.recall.unified import cognition_store as cs

    vec, state = mem_store["vec"], mem_store["state"]
    state["up"] = False

    r = cs.add_cognition_direct("beta 断网期间沉淀的交付规则", source="rule")

    assert r["ok"], f"嵌入接口不可用不该拒绝写入：{r}"
    assert r.get("embedding_pending") is True, "应明示向量待补"
    assert _embedding_of(vec, r["chunk_id"]) is None

    db = vec._get_db()
    try:
        row = db.execute(
            "SELECT text, source FROM chunks WHERE id=?", (r["chunk_id"],)
        ).fetchone()
    finally:
        db.close()
    assert row["text"] == "beta 断网期间沉淀的交付规则"


def test_pending_embedding_healed_after_api_recovers(mem_store: dict[str, Any]) -> None:
    from domain.memory.memory.recall.unified import cognition_store as cs

    vec, state = mem_store["vec"], mem_store["state"]
    state["up"] = False
    r = cs.add_cognition_direct("beta 断网期间沉淀的交付规则", source="rule")
    assert r["ok"]

    assert vec.embed_pending_embeddings() == 0, "接口仍不可用：原样保留，下次再试"
    assert _embedding_of(vec, r["chunk_id"]) is None

    state["up"] = True
    assert vec.embed_pending_embeddings() == 1
    assert _embedding_of(vec, r["chunk_id"]) == _topic_vector("beta")

    hits = vec.recall_structured("beta 交付规则", max_total_chars=800)
    assert r["chunk_id"] in [h["chunk_id"] for h in hits], "补嵌后语义召回应能命中"


def test_next_write_heals_pending_embeddings(mem_store: dict[str, Any]) -> None:
    from domain.memory.memory.recall.unified import cognition_store as cs

    vec, state = mem_store["vec"], mem_store["state"]
    state["up"] = False
    r1 = cs.add_cognition_direct("beta 断网期间沉淀的交付规则", source="rule")
    state["up"] = True

    r2 = cs.add_cognition_direct("alpha 接口恢复后写入的另一条规则", source="rule")

    assert r2["ok"]
    assert (
        _embedding_of(vec, r1["chunk_id"]) is not None
    ), "接口恢复后的下一次写入应顺手补齐欠账"
    assert _embedding_of(vec, r2["chunk_id"]) is not None


def test_exact_duplicate_blocked_without_embedding_api(
    mem_store: dict[str, Any],
) -> None:
    from domain.memory.memory.recall.unified import cognition_store as cs

    state = mem_store["state"]
    state["up"] = False

    first = cs.add_cognition_direct(
        "完全一致的规则文本，用于离线查重验证", source="rule"
    )
    dup = cs.add_cognition_direct("完全一致的规则文本，用于离线查重验证", source="rule")

    assert first["ok"]
    assert (
        dup["ok"] is False and dup.get("error") == "exact_duplicate"
    ), "离线期间同一条认知被写了两遍——查重不该依赖嵌入接口"
    assert dup["duplicate_chunk_id"] == first["chunk_id"]


# ── 接班认知必须带向量 ────────────────────────────────────────────────────


def test_supersede_successor_has_embedding(mem_store: dict[str, Any]) -> None:
    from domain.memory.memory.recall.unified import cognition_store as cs

    vec, _state = mem_store["vec"], mem_store["state"]
    old = cs.add_cognition_direct("beta 交付前先转成 docx 格式", source="rule")
    assert old["ok"]

    new = cs.supersede_one(old["chunk_id"], "beta 交付前先转成 docx 并由专人复核")

    assert new["ok"]
    assert (
        _embedding_of(vec, new["new_id"]) is not None
    ), "接班认知没有向量——语义召回看不见最新版本"
    db = vec._get_db()
    try:
        row = db.execute(
            "SELECT text FROM chunks WHERE id=?", (new["new_id"],)
        ).fetchone()
    finally:
        db.close()
    assert row["text"] == "beta 交付前先转成 docx 并由专人复核"


def test_supersede_during_outage_still_replaces_and_backfills(
    mem_store: dict[str, Any],
) -> None:
    from domain.memory.memory.recall.unified import cognition_store as cs

    vec, state = mem_store["vec"], mem_store["state"]
    old = cs.add_cognition_direct("beta 交付前先转成 docx 格式", source="rule")
    state["up"] = False

    new = cs.supersede_one(old["chunk_id"], "beta 交付前先转成 docx 并由专人复核")

    assert new["ok"], "嵌入接口不可用不该阻止取代"
    assert _embedding_of(vec, new["new_id"]) is None
    state["up"] = True
    assert vec.embed_pending_embeddings() == 1
    assert _embedding_of(vec, new["new_id"]) is not None


def test_revise_keeps_embedding_in_sync(mem_store: dict[str, Any]) -> None:
    from domain.memory.memory.recall.unified import cognition_store as cs

    vec, _state = mem_store["vec"], mem_store["state"]
    r = cs.add_cognition_direct("alpha 关于周报的旧表述", source="lesson")
    assert r["ok"]

    assert cs.revise_one(r["chunk_id"], new_body="beta 关于周报的新表述")["ok"]

    assert _embedding_of(vec, r["chunk_id"]) == _topic_vector(
        "beta"
    ), "正文改了向量没重算——按旧向量召回会答非所问"


def test_direct_add_derived_from_is_a_json_array(mem_store: dict[str, Any]) -> None:
    from domain.memory.memory.recall.unified import cognition_store as cs

    vec, _state = mem_store["vec"], mem_store["state"]
    r = cs.add_cognition_direct("gamma 没有近邻的一条孤立认知", source="rule")
    db = vec._get_db()
    try:
        raw = db.execute(
            "SELECT derived_from FROM chunks WHERE id=?", (r["chunk_id"],)
        ).fetchone()[0]
    finally:
        db.close()
    import json

    assert (
        raw == "[]"
    ), f"derived_from 应是 JSON 数组文本，实际 {raw!r}（被双重编码成了字符串）"
    assert json.loads(raw) == []


# ── 关联覆盖面：看得到库里最新的认知 ──────────────────────────────────────


def test_auto_association_sees_cognitions_beyond_oldest_200(
    mem_store: dict[str, Any],
) -> None:
    from domain.memory.memory.recall.unified import cognition_store as cs

    vec, _state = mem_store["vec"], mem_store["state"]
    for i in range(204):
        _insert_cognition(vec, f"alpha-老规则-{i:03d}", topic="alpha")
    # 与新写入强相似但不到"重复"档 (cos≈0.85，落在 0.75~0.92 的 strong_link 区间)
    newest = _insert_cognition(
        vec, "beta-近期才写入的交付规则", topic="beta", vector=[0.5, 0.8, 0.0]
    )
    assert newest == 205

    r = cs.add_cognition_direct("beta-今天写的交付规则", source="rule")

    assert r["ok"]
    db = vec._get_db()
    try:
        raw = db.execute(
            "SELECT derived_from FROM chunks WHERE id=?", (r["chunk_id"],)
        ).fetchone()[0]
    finally:
        db.close()
    import json

    assert newest in json.loads(
        raw
    ), "无序 LIMIT 200 只扫到最早的 200 条——最新那条相似认知被漏掉"


def test_semantic_neighbors_see_cognitions_beyond_oldest_500(
    mem_store: dict[str, Any],
) -> None:
    from domain.memory.memory.recall.unified.spread import fetch_semantic_neighbors

    vec, _state = mem_store["vec"], mem_store["state"]
    seed = _insert_cognition(vec, "alpha-用于语义扩散测试的种子认知", topic="alpha")
    for i in range(501):
        _insert_cognition(vec, f"gamma-无关认知-{i:03d}", topic="gamma")
    target = _insert_cognition(vec, "alpha-最近才写入的同话题认知", topic="alpha")
    assert target == 503

    neighbors = fetch_semantic_neighbors(seed)

    assert target in [
        n["chunk_id"] for n in neighbors
    ], "无序 LIMIT 500 只扫到最早的 500 条——最新那条同话题认知进不了扩散候选"
