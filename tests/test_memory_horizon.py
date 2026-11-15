"""认知记忆存续层（2026-11-15 zhp 统一规划：短期/长期两层）测试。

锁定语义：
  · horizon 是切片原子上的正交属性——long=长期(知识/规则/教训, 永不时间衰减
    永不时间归档, 存亡只由信号决定)；short=短期(现场事实/经历, 快衰到期退场)。
  · 单一派生点 horizon_for_source；显式值优先；读侧 effective_horizon 兜底。
  · 晋升道三口：promote(经历→认知)=long；supersede=同层换代；
    apply_signal(verified) 且 evidence≥2 自动把 short 升 long。
  · 衰减判定只看 effective_horizon——per-source 名单语义收编进派生。
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from domain.memory.memory.recall.unified.slice import (
    Slice,
    effective_horizon,
    horizon_for_source,
    update_slice_dynamics,
)


# ── 派生与覆盖 ────────────────────────────────────────────────────────

def test_horizon_for_source_mapping():
    assert horizon_for_source("rules") == "long"
    assert horizon_for_source("rule") == "long"
    assert horizon_for_source("lessons") == "long"
    assert horizon_for_source("insight") == "long"
    assert horizon_for_source("knowledge") == "long"
    assert horizon_for_source("project") == "long"
    assert horizon_for_source("fact") == "short"      # 现场事实=短期
    assert horizon_for_source("conversation") == "short"
    assert horizon_for_source("digest_session") == "short"
    assert horizon_for_source("totally_unknown") == "short"  # 未知源缺省按现场


def test_slice_effective_horizon_explicit_wins():
    s = Slice(source="rules", horizon="short")
    assert effective_horizon(s) == "short"   # 显式覆盖派生
    s2 = Slice(source="conversation")
    assert effective_horizon(s2) == "short"  # 空=派生
    s3 = Slice(source="fact", horizon="long")
    assert effective_horizon(s3) == "long"


def test_slice_horizon_roundtrip():
    s = Slice(source="rules", horizon="short")
    row = s.to_row()
    assert row["horizon"] == "short"
    back = Slice.from_row({**row, "id": 1})
    assert back.horizon == "short"


# ── 衰减分支只看 horizon ──────────────────────────────────────────────

def test_long_horizon_never_decays_even_with_low_permanence():
    # 故意把 permanence 压到 0.1: 老逻辑会按 permanence 衰减,
    # 新语义 horizon='long' 应压倒 permanence——时间冲不淡长期记忆。
    s = Slice(source="rules", permanence=0.1, freshness=1.0,
              created_at=time.time() - 200 * 3600)
    r = update_slice_dynamics(s)
    assert s.horizon == "long"                       # 派生值物化
    assert s.freshness == 1.0, "长期记忆 freshness 永不时间衰减"
    assert not r["archived"], "长期记忆永不时间归档"


def test_short_horizon_decays_and_archives():
    s = Slice(source="conversation", permanence=0.3, freshness=1.0,
              created_at=time.time() - 2000 * 3600)
    r = update_slice_dynamics(s)
    assert s.horizon == "short"
    assert s.freshness < 1.0, "短期记忆随时间衰减"
    assert r["archived"], "freshness 跌破阈值自动归档(安静退场)"


def test_explicit_short_overrides_long_source():
    s = Slice(source="lessons", horizon="short", permanence=0.3,
              freshness=1.0, created_at=time.time() - 2000 * 3600)
    update_slice_dynamics(s)
    assert s.freshness < 1.0, "显式 short 覆盖 lesson 的长期派生——覆盖生效"


def test_fact_ttl_still_archives_at_24h():
    s = Slice(source="fact", permanence=0.9, freshness=1.0,
              created_at=time.time() - 25 * 3600)
    r = update_slice_dynamics(s)
    assert s.cognition_state == "archived"
    assert r["archived"], "fact 24h TTL 直通归档保留(短期记忆的确定性寿命)"


# ── 晋升道 ────────────────────────────────────────────────────────────

def test_promote_produces_long_horizon():
    from domain.memory.memory.recall.unified.cognition import promote

    exp = Slice(id=20, source="conversation", phase="experience")
    cog = promote(exp, summary="关于 A+ 策略的总体判断")
    assert cog.horizon == "long", "晋升=长期化: 经历提纯成认知即长期知识"


def _redirect_instance_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """复用 migration 测试同款夹具: 实例目录落 tmp + 重置 _mem_dir_cache。"""
    instance_id = "test-horizon"
    apps_root = tmp_path / "apps"
    expected_dir = apps_root / instance_id
    (expected_dir / "data" / "memories").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DIGITAL_LIFE_INSTANCE_ID", instance_id)
    import infrastructure.config as cfg

    monkeypatch.setattr(cfg, "get_instance_dir", lambda iid=None: expected_dir)
    import domain.memory.memory.recall.vector as vec_mod

    vec_mod._mem_dir_cache = None
    return expected_dir / "data" / "memories"


def test_verified_promotes_short_to_long(tmp_path, monkeypatch):
    """短期认知被反复验证(evidence≥2)自动升格长期——晋升道在信号层收口。"""
    mem_dir = _redirect_instance_dir(tmp_path, monkeypatch)
    from domain.memory.memory.recall.unified import cognition_store

    db = cognition_store._get_db()
    try:
        s = Slice(body="这周先专注A项目", source="fact", horizon="short",
                  phase="cognition", evidence_count=1, cognition_state="active")
        cid = cognition_store._persist_slice(db, s)
        db.commit()
    finally:
        db.close()

    # 第一次 verified: evidence 1→2 → 应翻 long
    r1 = cognition_store.apply_signal(cid, "verified", reason="本轮实证")
    assert r1["ok"]
    row = cognition_store.load_slice_by_id(cid)
    assert row.horizon == "long", "evidence≥2 的短期认知应自动升格长期"

    # 对照: 只验一次(evidence 0→1)不翻
    s2 = Slice(body="明天开会带材料", source="fact", horizon="short",
               phase="cognition", evidence_count=0, cognition_state="active")
    db = cognition_store._get_db()
    try:
        cid2 = cognition_store._persist_slice(db, s2)
        db.commit()
    finally:
        db.close()
    cognition_store.apply_signal(cid2, "verified")
    row2 = cognition_store.load_slice_by_id(cid2)
    assert row2.horizon == "short", "单次验证不足以升格——反复实证才算沉淀"


def test_add_cognition_direct_horizon(tmp_path, monkeypatch):
    """写入道: 显式 horizon 覆盖派生; 缺省按 source 派生。"""
    mem_dir = _redirect_instance_dir(tmp_path, monkeypatch)

    # stub embedding(测试不调外部 API)
    import domain.memory.memory.recall.vector as vec_mod

    monkeypatch.setattr(vec_mod, "_embed_single", lambda t: [0.1] * 8)
    monkeypatch.setattr(vec_mod, "_embedding_to_blob", lambda e: bytes(range(8)))

    from domain.memory.memory.recall.unified import cognition_store
    from domain.memory.memory.recall.unified.cognition_store import add_cognition_direct

    r1 = add_cognition_direct("这周先专注A项目", source="fact")  # fact→派生 short
    assert r1["ok"]
    assert cognition_store.load_slice_by_id(r1["chunk_id"]).horizon == "short"

    r2 = add_cognition_direct("止损纪律优先于收益", source="lesson")  # lesson→派生 long
    assert r2["ok"]
    assert cognition_store.load_slice_by_id(r2["chunk_id"]).horizon == "long"

    r3 = add_cognition_direct("本约定仅限本次行程", source="knowledge",
                              horizon="short")  # 显式覆盖知识类的长期派生
    assert r3["ok"]
    assert cognition_store.load_slice_by_id(r3["chunk_id"]).horizon == "short"


def test_migration_backfills_horizon(tmp_path, monkeypatch):
    """老行 horizon='' 回填: 长期名单标 long, 其余显式标 short; 幂等。"""
    mem_dir = _redirect_instance_dir(tmp_path, monkeypatch)
    from domain.memory.memory.recall.unified import cognition_store
    from domain.memory.memory.recall.unified.migration import (
        backfill_slice_fields_if_needed,
    )

    db = cognition_store._get_db()
    try:
        for body, src in [("止损纪律", "rules"), ("今天金价x", "fact")]:
            cognition_store._persist_slice(db, Slice(body=body, source=src))
        db.commit()
    finally:
        db.close()

    n = backfill_slice_fields_if_needed(force=True)
    assert n >= 0
    db = cognition_store._get_db()
    try:
        rows = {r["source"]: r["horizon"]
                for r in db.execute("SELECT source, horizon FROM chunks").fetchall()}
    finally:
        db.close()
    assert rows["rules"] == "long"
    assert rows["fact"] == "short"


def test_breadcrumbs_layer_tag():
    """面包屑带层别标注: 模型能看到每条命中的时效属性。"""
    from domain.memory.memory.recall.unified.facade import render_breadcrumbs

    out = render_breadcrumbs([
        {"chunk_id": 1, "text": "止损纪律优先", "source": "rules",
         "horizon": "long", "rrf_score": 0.5},
        {"chunk_id": 2, "text": "今天金价x元", "source": "fact",
         "horizon": "short", "rrf_score": 0.5},
    ], new_entities=[])
    assert "·长期" in out and "·短期" in out
    # 缺省派生兜底: 无 horizon 字段按 source 派生
    out2 = render_breadcrumbs([
        {"chunk_id": 3, "text": "复盘结论", "source": "rules", "rrf_score": 0.5},
    ], new_entities=[])
    assert "·长期" in out2


def test_valid_from_lands_on_valid_at(tmp_path, monkeypatch):
    """纪律#4: 时效事实标注生效时点(payload.valid_from) → 落 valid_at 列,
    可早于写入时刻——「当时是什么状态」回溯的数据基础。"""
    mem_dir = _redirect_instance_dir(tmp_path, monkeypatch)
    import domain.memory.memory.recall.vector as vec_mod

    monkeypatch.setattr(vec_mod, "_embed_single", lambda t: [0.1] * 8)
    monkeypatch.setattr(vec_mod, "_embedding_to_blob", lambda e: bytes(range(8)))

    from domain.memory.memory.recall.unified import cognition_store
    from domain.memory.memory.recall.unified.cognition_store import add_cognition_direct

    r = add_cognition_direct(
        "A项目本周暂停买入", source="fact",
        payload={"key": "A项目:pause_buy", "value": True,
                 "ttl_h": 48, "valid_from": "2026-11-10 09:30"})
    assert r["ok"]
    row = cognition_store.load_slice_by_id(r["chunk_id"])
    import datetime as _dt
    expect = _dt.datetime(2026, 11, 10, 9, 30).timestamp()
    assert row.valid_at == pytest.approx(expect), "valid_from 应落 valid_at(可早于写入时刻)"
    assert row.invalid_at is not None, "ttl_h 同步给出失效时点"


def test_cognition_only_defaults_to_long(tmp_path, monkeypatch):
    """纪律#1: 被动联想(cognition_only)缺省只出长期——时效事实不飘进每轮
    上下文; 显式查询(recall_memory 路)两层照常, 也可显式 horizon 覆盖。"""
    mem_dir = _redirect_instance_dir(tmp_path, monkeypatch)
    import domain.memory.memory.recall.vector as vec_mod

    vec = [0.2] * 8
    monkeypatch.setattr(vec_mod, "_embed_single", lambda t: list(vec))
    monkeypatch.setattr(vec_mod, "_embedding_to_blob", lambda e: bytes(range(8)))
    # blob 反解也对齐 stub 维度(真实现按 float32 解, 8 字节=2 维对不上查询 8 维)
    monkeypatch.setattr(vec_mod, "_blob_to_embedding", lambda b: list(vec))

    from domain.memory.memory.recall.unified import cognition_store

    db = cognition_store._get_db()
    try:
        long_id = cognition_store._persist_slice(db, Slice(
            body="止损纪律优先于收益", source="rule", horizon="long",
            phase="cognition", chunk_hash="hz-long-1"))
        short_id = cognition_store._persist_slice(db, Slice(
            body="今天金价x元", source="fact", horizon="short",
            phase="cognition", chunk_hash="hz-short-1"))
        blob = vec_mod._embedding_to_blob(vec)
        db.execute("UPDATE chunks SET embedding=? WHERE id IN (?,?)",
                   (blob, long_id, short_id))
        db.commit()
    finally:
        db.close()

    from domain.memory.memory.recall.unified.facade import unified_recall

    passive = unified_recall("止损", cognition_only=True)
    passive_ids = {r["chunk_id"] for r in passive}
    assert long_id in passive_ids
    assert short_id not in passive_ids, "时效事实不得飘进被动联想(缺省只出长期)"

    both = unified_recall("止损", cognition_only=False)
    both_ids = {r["chunk_id"] for r in both}
    assert long_id in both_ids and short_id in both_ids, "显式查询两层照常"

    forced = unified_recall("止损", cognition_only=True, horizon="short")
    forced_ids = {r["chunk_id"] for r in forced}
    assert short_id in forced_ids and long_id not in forced_ids, "显式 horizon 覆盖缺省"
