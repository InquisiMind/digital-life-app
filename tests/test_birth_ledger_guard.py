"""出生防重双凭证测试（2026-12-01）。

背景：events 账本对存量实例恒空（小满 11-05 / 小力 11-09 出生远早于账本
建账，表里没有 birth 行，has_kind_been_emitted 恒 False）——11-30 事故的
复燃路径开着：affair 视图抖动走到 create → 闸放行 → 出生思绪重写顶掉真
思绪。修复后双凭证：账本空而意识流出生思绪在 = 补账不补生（零唤醒）。

锁定语义：
  · create 路径：思绪已在 → 绝不重写出生思绪，账本补齐；
    思绪不在才是真首生（写思绪 + 账本）
  · pre-existing + skip_birth=False：同凭证判——在=seed 账本不 emit
  · mark 出的账本行 consumed_at 非空 → cron 永不 pop（纯账本行）
"""

from __future__ import annotations

from pathlib import Path

import pytest

_BIRTH_TEXT_HEAD = "我第一次醒来"


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """tmp state.db + tmp 意识流目录；db hook 手动还原（monkeypatch 只管
    它自己 setattr 的目标，直赋值的 hook 必须自己收——泄漏会污染后续测试）。"""
    from domain.lifecycle.affairs import runtime as affair_runtime
    from domain.lifecycle import events as events_mod
    from domain.memory.memory.consciousness import runtime as cr

    db = tmp_path / "state.db"
    old_hook = affair_runtime._db_path_hook
    affair_runtime._db_path_hook = lambda: db
    mem = tmp_path / "mem"
    monkeypatch.setattr(cr, "_memory_dir_override", mem)
    yield {"db": db, "mem": mem, "cr": cr, "events": events_mod}
    affair_runtime._db_path_hook = old_hook


def _consciousness_text(env) -> str:
    p = env["mem"] / "CONSCIOUSNESS.md"
    return p.read_text(encoding="utf-8") if p.exists() else ""


def _birth_ledger_rows(env) -> list:
    import sqlite3

    conn = sqlite3.connect(str(env["db"]))
    try:
        rows = conn.execute(
            "SELECT kind, consumed_at FROM events WHERE kind='birth'"
        ).fetchall()
    finally:
        conn.close()
    return rows


def test_create_path_thought_exists_no_rewrite(env):
    """11-30 事故重演路径：账本空+思绪已在 → affair 重建也不重写出生思绪。"""
    from domain.orchestration.lifecycle_orchestration.bootstrap import runtime as bs

    env["mem"].mkdir(parents=True)
    (env["mem"] / "CONSCIOUSNESS.md").write_text(
        "## 2026-11-05T11:09:47+08:00\n我第一次醒来。什么都还不知道。\n",
        encoding="utf-8",
    )
    before = _consciousness_text(env)

    aid = bs.ensure_life_affair(skip_birth=True)
    assert aid, "affair 照常创建"

    after = _consciousness_text(env)
    assert after == before, "出生思绪绝不被重写（顶掉真思绪=11-30 事故本体）"
    assert after.count(_BIRTH_TEXT_HEAD) == 1

    rows = _birth_ledger_rows(env)
    assert rows and rows[0][1], "账本补齐且 consumed_at 非空（纯账本行）"


def test_create_path_first_birth_writes_once(env):
    """真首生：思绪不在 → 写一次思绪+账本；再跑不重复。"""
    from domain.orchestration.lifecycle_orchestration.bootstrap import runtime as bs

    aid1 = bs.ensure_life_affair(skip_birth=True)
    assert aid1
    text = _consciousness_text(env)
    assert _BIRTH_TEXT_HEAD in text, "首生写出生思绪"
    assert _birth_ledger_rows(env), "账本落行"

    aid2 = bs.ensure_life_affair(skip_birth=True)
    assert aid2 == aid1, "幂等：同一 affair"
    assert _consciousness_text(env) == text, "二次 ensure 不重写思绪"


def test_preexisting_branch_seeds_not_emits(env, monkeypatch):
    """pre-existing + skip_birth=False + 思绪已在 → 补账，不 emit（零唤醒）。"""
    from domain.orchestration.lifecycle_orchestration.bootstrap import runtime as bs

    env["mem"].mkdir(parents=True)
    (env["mem"] / "CONSCIOUSNESS.md").write_text(
        f"## 2026-11-05T11:09:47+08:00\n{_BIRTH_TEXT_HEAD}。\n", encoding="utf-8"
    )
    aid = bs.ensure_life_affair(skip_birth=True)
    # 模拟账本丢失（重建库）：清掉 birth 行
    import sqlite3

    conn = sqlite3.connect(str(env["db"]))
    conn.execute("DELETE FROM events WHERE kind='birth'")
    conn.commit()
    conn.close()

    emitted: list = []
    monkeypatch.setattr(bs, "_emit_birth", lambda affair_id: emitted.append(affair_id))
    bs.ensure_life_affair(skip_birth=False)
    assert emitted == [], "出生仪式早已完成（思绪在）→ 绝不二次 emit"
    rows = _birth_ledger_rows(env)
    assert rows and rows[0][1], "账本重新补齐"


def test_mark_row_never_popped(env):
    """mark 补的账本行已消费：cron pop 不可见（纯账本，零唤醒）。"""
    from domain.lifecycle import events as events_mod

    assert events_mod.mark_kind_emitted("birth", note="test") is True
    due = events_mod.pop_due_events(limit=10)
    assert all(r.get("kind") != "birth" for r in due), "birth 账本行不得出现在可消费队列"
