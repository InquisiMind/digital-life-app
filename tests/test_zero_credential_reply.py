"""零凭据兜底回复契约测试（2026-11-11 zhp「新手引导=两页提示卡」定稿）。

对话式出生引导（序章直出/表单卡/birth 仪式）已整体退役，本模块仅存
honest_no_brain：人类在无凭据时说话，引擎以 TA 口吻诚实回一句进通道账本
（不假装智能、不发起注定失败的 LLM 调用）。这里锁账本表示——单行 out、
无卡片 meta；系统性唤醒（birth 等）不再产生任何开场白（scheduler 按原因
分流，见 domain/lifecycle/scheduler.py 零凭据兜底块）。
"""

from __future__ import annotations

import sqlite3

import pytest


@pytest.fixture
def isolated_project(monkeypatch, tmp_path):
    """项目根指向 tmp（同 test_system_routes 的口径：patch config 模块根）。"""
    import infrastructure.config as config_module

    monkeypatch.setattr(config_module, "get_project_root", lambda: tmp_path)
    return tmp_path


@pytest.fixture
def instance_dir(isolated_project):
    """一个最小实例目录（app.yaml + config/ + data/）。"""
    iid = "test-iid-alpha"
    d = isolated_project / "apps" / iid
    (d / "config").mkdir(parents=True)
    (d / "data").mkdir(parents=True)
    (d / "config" / "app.yaml").write_text(
        "active: true\ndisplay_name: 小满\n", encoding="utf-8"
    )
    return iid


def _ledger_rows(iid: str) -> list[sqlite3.Row]:
    """读实例账本——必须挂显式实例上下文（state.db 按实例定位；
    裸读会落到兜底路径，全量套件里 ContextVar 还可能被前序测试污染）。"""
    import infrastructure.config as config_module

    token = config_module.set_current_instance_id(iid)
    try:
        from domain.lifecycle.conversation_log import _ensure_table

        _ensure_table()   # 建表（引导链退役后无人先写，读前自建）
        db = config_module.get_instance_state_db_path()
        conn = sqlite3.connect(str(db))
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM conversation_log ORDER BY id"
        ).fetchall()
        conn.close()
        return rows
    finally:
        config_module.reset_current_instance_id(token)


def test_honest_no_brain_appends_single_plain_line(instance_dir):
    """无凭据诚实兜底：一行 out、无卡片 meta（表单卡时代已退役）。"""
    from domain.lifecycle.onboarding import honest_no_brain

    assert not _ledger_rows(instance_dir)   # 引导链退役后不再有自动开场白
    honest_no_brain(instance_dir)
    rows = _ledger_rows(instance_dir)
    assert len(rows) == 1
    row = rows[0]
    assert row["direction"] == "out"
    assert not row["meta_json"]
    assert "大脑" in row["text"]


def test_no_ritual_symbols_remain():
    """退役面盘点：序章/表单卡/birth 仪式符号不再可导入（防幽灵复活）。"""
    import importlib

    mod = importlib.import_module("domain.lifecycle.onboarding")
    for gone in (
        "emit_prologue", "prologue_done", "mark_stage", "card_done_row",
        "emit_birth", "stage_snapshot", "_stage_note",
        "CARD_TYPES", "CARD_TITLES",
    ):
        assert not hasattr(mod, gone), f"已退役符号仍存在：{gone}"
