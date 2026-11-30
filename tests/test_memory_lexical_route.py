"""词法检索路（FTS5/BM25）必须对中文生效（2026-11-26 活库实测回归）。

此前索引用默认 unicode61 分词器（整段中文算一个词），查询侧却发双字 bigram。
活库实测：一条切片用自己的中文双字词去找自己，597 次里只有 2 次找得到（0.3%）
——两路召回实际只剩向量一路；嵌入接口不可用时记忆等于全盲。

锁定：
- 查询侧发三字片段 + 拉丁词，与索引侧 trigram 分词器对齐；
- 新写入的切片经触发器进索引，中文字面查询能找回；
- 旧的 unicode61 索引被自动迁移重建；
- 嵌入接口不可用时，词法路单独也能把认知召回回来。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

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


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    instance_dir = tmp_path / "apps" / "inst-lex"
    (instance_dir / "data" / "memories").mkdir(parents=True)
    import infrastructure.config as cfg

    monkeypatch.setenv("DIGITAL_LIFE_INSTANCE_ID", "inst-lex")
    monkeypatch.setattr(cfg, "get_instance_dir", lambda iid=None: instance_dir)

    import domain.memory.memory.recall.vector as vec

    state = {"up": False}

    def _fake_embed(text: str) -> list[float] | None:
        # 词法路测试关注的是"没有向量时"的行为：缺省让接口离线
        if not state["up"] or not (text or "").strip():
            return None
        return [float(hash(text) % 97) / 97.0] * 8

    monkeypatch.setattr(vec, "_embed_single", _fake_embed)
    monkeypatch.setattr(
        vec, "_embed_texts", lambda texts: [_fake_embed(t) for t in texts]
    )

    from domain.memory.memory.recall.unified import fts

    if not fts._detect_fts5():
        pytest.skip("本环境 SQLite 未编入 FTS5")
    return {
        "vec": vec,
        "fts": fts,
        "state": state,
        "path": instance_dir / "data" / "memories" / "memory_vectors.db",
    }


def _target_id(vec: Any, needle: str) -> int:
    db = vec._get_db()
    try:
        row = db.execute(
            "SELECT id FROM chunks WHERE text LIKE ?", (f"%{needle}%",)
        ).fetchone()
    finally:
        db.close()
    assert row, f"测试切片未落库：{needle}"
    return int(row[0])


def test_tokenize_for_fts_emits_cjk_trigrams_and_latin_words() -> None:
    from domain.memory.memory.recall.unified.fts import tokenize_for_fts

    assert tokenize_for_fts("交付前先转成 docx 格式") == (
        "交付前 OR 付前先 OR 前先转 OR 先转成 OR docx"
    ), "三字片段必须取自连续中文段；不足三字的段不成片段"
    assert tokenize_for_fts("") == ""
    assert tokenize_for_fts("。。。") == ""


def test_new_chunks_are_lexically_findable_in_chinese(store: dict[str, Any]) -> None:
    from domain.memory.memory.recall.unified import cognition_store as cs

    fts = store["fts"]
    for text in _DISTRACTORS:
        assert cs.add_cognition_direct(text, source="lesson")["ok"]
    target = cs.add_cognition_direct(
        "交付前先转成 docx 格式并由专人复核", source="rule"
    )
    assert target["ok"]

    hits = fts.fts_search("转成 docx 格式后再复核", limit=20)

    assert target["chunk_id"] in [
        cid for cid, _s in hits
    ], "中文字面查询找不回刚写入的切片"


def test_legacy_unicode61_index_is_migrated_to_trigram(store: dict[str, Any]) -> None:
    """存量实例的索引是默认分词器建的：首次访问应自动删表重建，中文随即可检索。"""
    vec, fts = store["vec"], store["fts"]
    for text in _DISTRACTORS:
        vec_db = vec._get_db()
        vec_db.close()  # 建表（含新索引）；下面手工降级成旧索引
        break
    legacy_text = "交付前先转成 docx 格式并由专人复核"
    raw = sqlite3.connect(str(store["path"]))
    raw.executescript(
        "DROP TRIGGER IF EXISTS chunks_fts_ai; DROP TRIGGER IF EXISTS chunks_fts_ad; "
        "DROP TRIGGER IF EXISTS chunks_fts_au; DROP TABLE IF EXISTS chunks_fts; "
        "CREATE VIRTUAL TABLE chunks_fts USING fts5(text, source UNINDEXED, content='chunks', "
        "content_rowid='id');"
    )
    raw.execute(
        "INSERT INTO chunks (source, chunk_hash, text, file_mtime, created_at, phase) "
        "VALUES ('rule', 'legacy:1', ?, 0, 0, 'cognition')",
        (legacy_text,),
    )
    for i, text in enumerate(_DISTRACTORS):
        raw.execute(
            "INSERT INTO chunks (source, chunk_hash, text, file_mtime, created_at, phase) "
            "VALUES ('lesson', ?, ?, 0, 0, 'cognition')",
            (f"legacy:{i + 2}", text),
        )
    raw.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('rebuild')")
    raw.commit()
    legacy_id = int(
        raw.execute("SELECT id FROM chunks WHERE text=?", (legacy_text,)).fetchone()[0]
    )
    raw.close()

    # 旧索引下中文三字片段命不中（unicode61 整段一个词）
    probe = sqlite3.connect(str(store["path"]))
    assert (
        probe.execute(
            "SELECT 1 FROM chunks_fts WHERE chunks_fts MATCH '专人复' LIMIT 1"
        ).fetchone()
        is None
    )
    probe.close()

    assert fts.ensure_fts5_schema() is True

    db = vec._get_db()
    try:
        tokenizer = fts._index_tokenizer(db)
    finally:
        db.close()
    assert tokenizer == "trigram"
    hits = fts.fts_search("并由专人复核", limit=20)
    assert legacy_id in [cid for cid, _s in hits], "迁移后旧切片必须能被中文找回"

    # 幂等：再调一次不报错、不重复重建
    assert fts.ensure_fts5_schema() is True


def test_unified_recall_works_when_embeddings_are_down(store: dict[str, Any]) -> None:
    """嵌入接口不可用 = 向量路全灭。词法路必须单独把认知召回回来。"""
    from domain.memory.memory.recall.unified import cognition_store as cs
    from domain.memory.memory.recall.unified.facade import unified_recall

    state = store["state"]
    state["up"] = False
    for text in _DISTRACTORS:
        assert cs.add_cognition_direct(text, source="lesson")["ok"]
    target = cs.add_cognition_direct(
        "交付前先转成 docx 格式并由专人复核", source="rule"
    )
    assert target["ok"] and target["embedding_pending"] is True

    # 与目标共享 4 个连续三字片段 + docx：BM25 过得了 facade 的 ≥3.0 门槛
    results = unified_recall(
        "专人复核之前先转成 docx", budget_kind="on_demand", timeout_seconds=8.0
    )

    ids = [r["chunk_id"] for r in results]
    assert target["chunk_id"] in ids, f"接口离线时词法路应独立召回：命中 {ids}"
    hit = next(r for r in results if r["chunk_id"] == target["chunk_id"])
    assert "lexical" in hit["routes"]


def test_fresh_cognition_found_by_a_single_route_is_returned_on_demand(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """可见性衰减只该往后排，不该把单路命中的新认知整个筛掉。

    修前：单路第一名 (1/6+0.02)×0.5=0.093 < 最低门槛 0.10 ——未经强化的认知
    只要只被一路命中，agent 主动 recall_memory 也永远拿不到。
    """
    from domain.memory.memory.recall.unified import cognition_store as cs
    from domain.memory.memory.recall.unified.facade import unified_recall

    vec, state = store["vec"], store["state"]
    target_text = "一条与查询字面完全不重合的新规则"
    query = "换个说法去检索这条规则"

    def _fake_embed(text: str) -> list[float] | None:
        # 目标与查询同向（向量路强命中）；其余正交
        if text.strip() == query:
            return [1.0, 0.0, 0.0, 0.0]
        if text.strip() == target_text:
            return [1.0, 0.0, 0.0, 0.0]
        return [0.0, 1.0, 0.0, 0.0]

    state["up"] = True
    monkeypatch.setattr(vec, "_embed_single", _fake_embed)
    monkeypatch.setattr(
        vec, "_embed_texts", lambda texts: [_fake_embed(t) for t in texts]
    )
    for text in _DISTRACTORS:
        assert cs.add_cognition_direct(text, source="lesson")["ok"]
    target = cs.add_cognition_direct(target_text, source="rule")
    assert target["ok"]

    # 前提：这次确实只有向量一路命中（字面无交集）
    assert store["fts"].fts_search(query, limit=20) == []

    results = unified_recall(query, budget_kind="on_demand", timeout_seconds=8.0)

    ids = [r["chunk_id"] for r in results]
    assert target["chunk_id"] in ids, f"单路命中的新认知被最低分门槛筛掉了：命中 {ids}"
    assert results[0]["chunk_id"] == target["chunk_id"]


def test_two_char_cjk_only_query_is_out_of_lexical_reach(store: dict[str, Any]) -> None:
    """trigram 分词器的固有边界：纯双字中文查询不成片段——文档化，免得被当成回归。"""
    from domain.memory.memory.recall.unified import cognition_store as cs

    fts = store["fts"]
    for text in _DISTRACTORS:
        assert cs.add_cognition_direct(text, source="lesson")["ok"]
    target = cs.add_cognition_direct(
        "交付前先转成 docx 格式并由专人复核", source="rule"
    )

    assert fts.fts_search("交付", limit=20) == []
    assert target["ok"]  # 向量路由负责这类短查询（此处接口离线，故不测）
