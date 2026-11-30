"""「近期教训」常驻块按新近度选（2026-11-26 活库 dump 回归）。

此前 heartbeat 拿一句固定查询（"近期教训 经验 反思"）做语义检索取前三：选出来的
是最像"经验/反思"这几个词的教训，不是最近的——每次唤醒这一块一字不变。
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    instance_dir = tmp_path / "apps" / "inst-les"
    (instance_dir / "data" / "memories").mkdir(parents=True)
    import infrastructure.config as cfg

    monkeypatch.setenv("DIGITAL_LIFE_INSTANCE_ID", "inst-les")
    monkeypatch.setattr(cfg, "get_instance_dir", lambda iid=None: instance_dir)
    import domain.memory.memory.recall.vector as vec

    monkeypatch.setattr(
        vec,
        "_embed_single",
        lambda text: [0.1, 0.2, 0.3] if (text or "").strip() else None,
    )
    monkeypatch.setattr(
        vec, "_embed_texts", lambda texts: [[0.1, 0.2, 0.3] for _ in texts]
    )
    return {"vec": vec}


def _add_lesson(store: dict[str, Any], text: str, age_days: float) -> int:
    from domain.memory.memory.recall.unified import cognition_store as cs

    r = cs.add_cognition_direct(text, source="lesson")
    assert r["ok"], r
    db = store["vec"]._get_db()
    try:
        db.execute(
            "UPDATE chunks SET created_at=? WHERE id=?",
            (time.time() - age_days * 86400, r["chunk_id"]),
        )
        db.commit()
    finally:
        db.close()
    return r["chunk_id"]


def test_recent_lessons_block_returns_the_newest_lessons(store: dict[str, Any]) -> None:
    from domain.lifecycle import heartbeat

    # 最老那条满篇"经验/反思/教训"——按旧的固定语义查询它永远排第一
    _add_lesson(
        store, "一条很老的教训：每次复盘都要总结经验、写下反思、沉淀教训", age_days=12
    )
    second = "第二条教训：发群消息前先确认通道可用"
    newest = "最新教训：附件走会话 ID 而不是 open_id"
    _add_lesson(store, "第三条教训：转换文档前先核对口径", age_days=5)
    _add_lesson(store, second, age_days=2)
    _add_lesson(store, newest, age_days=0.1)

    block = heartbeat._recent_lessons_block()

    assert block.startswith("## 近期教训\n\n")
    lines = [ln for ln in block.split("\n") if ln.startswith("- ")]
    assert len(lines) == 3
    assert newest in lines[0], "新的要排最前"
    assert second in lines[1]
    assert (
        "很老的教训" not in block
    ), "最老的那条不该因为措辞像『经验反思』而被当成近期教训"


def test_recent_lessons_block_skips_replaced_versions(store: dict[str, Any]) -> None:
    from domain.lifecycle import heartbeat
    from domain.memory.memory.recall.unified import cognition_store as cs

    old_id = _add_lesson(store, "旧版教训：周报在周五下午发", age_days=1)
    cs.supersede_one(old_id, "新版教训：周报在周五中午前发")

    block = heartbeat._recent_lessons_block()

    assert "新版教训" in block
    assert "旧版教训" not in block, "被取代的旧版不该再注入"


def test_recent_lessons_block_empty_when_store_is_empty(store: dict[str, Any]) -> None:
    from domain.lifecycle import heartbeat

    assert heartbeat._recent_lessons_block() == ""
    assert heartbeat._build_memory_context() == ""
