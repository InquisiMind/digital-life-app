"""resolve_voice_channel 真扫描路径回归锁（2026-12-08 语音落错通道事故）。

事故：批B 模块归位后 voice_channel.py 顶部漏 import read_conversation，
扫描段 NameError 被 except Exception 静默吞掉 → 每次解析都回落
VOICE_LEGACY_CHANNEL → 全部 ASR 语音行落 legacy 假通道，壳对话窗投影只认
customer:* → 语音输入不上屏（16:04~17:02 活库 50 行实锤）。

本文件专锁「库内扫描」这一段：真库真读（不 patch read_conversation），
把缺失 import 这类静默雷钉死在测试层。
"""
from __future__ import annotations

import json

import pytest


@pytest.fixture()
def one_instance(tmp_path, monkeypatch):
    """tmp project root + 单实例注册表（与 test_rich_message_record 同款）。"""
    import infrastructure.config as ic

    root = tmp_path
    d = root / "apps" / "i-a" / "data"
    d.mkdir(parents=True)
    reg = root / "var" / "instances.json"
    reg.parent.mkdir(parents=True, exist_ok=True)
    reg.write_text(json.dumps({
        "i-a": {"display_name": "甲", "created_at": "2026-12-08T10:00:00"},
    }), encoding="utf-8")
    monkeypatch.setattr(ic, "get_project_root", lambda: root, raising=False)
    return root


def _seed_voice_rows(rows: list[tuple[str, str, str]]) -> None:
    """按 (ts, chat_id, direction) 顺序播种 voice 平台行（真写口）。"""
    import infrastructure.config as ic
    import domain.messages as dm

    token = ic.set_current_instance_id("i-a")
    try:
        for i, (ts, chat, direction) in enumerate(rows):
            dm.record_message(
                direction=direction, source="customer", chat_id=chat,
                sender_name="甲", sender_role="human" if direction == "in" else "self",
                text=f"行@{ts}", msg_ref=f"seed-{i}", platform="voice",
                chat_type="dm", ts=ts,
            )
    finally:
        ic.reset_current_instance_id(token)


def test_resolve_follows_recent_true_channel(one_instance):
    """库内有真通道行 → 解析必须返回它（回归主案：曾经 NameError 静默吞掉
    整个扫描、永远回落 legacy）。"""
    import infrastructure.config as ic

    _seed_voice_rows([
        ("2026-12-08T16:00:00.000+08:00", "customer:x_voice", "in"),
    ])
    from domain.lifecycle.voice_channel import resolve_voice_channel

    token = ic.set_current_instance_id("i-a")
    try:
        assert resolve_voice_channel() == "customer:x_voice"
    finally:
        ic.reset_current_instance_id(token)


def test_resolve_skips_legacy_and_group_rows(one_instance):
    """扫描窗口里 legacy 假通道与群通道都不是答案——必须继续找到真通道
    （事故现场形状：legacy 行占满窗口顶部，customer 行排在后面）。"""
    import infrastructure.config as ic

    _seed_voice_rows([
        ("2026-12-08T15:00:00.000+08:00", "customer:x_voice", "out"),
        ("2026-12-08T16:00:00.000+08:00", "voice_local_speaker", "in"),
        ("2026-12-08T16:30:00.000+08:00", "voice_local_speaker", "out"),
        ("2026-12-08T17:00:00.000+08:00", "app:group:g1", "in"),
    ])
    from domain.lifecycle.voice_channel import resolve_voice_channel

    token = ic.set_current_instance_id("i-a")
    try:
        assert resolve_voice_channel() == "customer:x_voice", (
            "legacy/group 行占窗口也不许挡住真通道")
    finally:
        ic.reset_current_instance_id(token)


def test_resolve_falls_back_to_legacy_only_when_no_true_channel(one_instance):
    """库内只有 legacy 假通道（首装路径）→ 才允许回落 legacy。"""
    import infrastructure.config as ic

    _seed_voice_rows([
        ("2026-12-08T15:00:00.000+08:00", "voice_local_speaker", "in"),
    ])
    from domain.lifecycle.voice_channel import (
        VOICE_LEGACY_CHANNEL,
        resolve_voice_channel,
    )

    token = ic.set_current_instance_id("i-a")
    try:
        assert resolve_voice_channel() == VOICE_LEGACY_CHANNEL
    finally:
        ic.reset_current_instance_id(token)


def test_resolve_empty_ledger_returns_legacy(one_instance):
    """空账（全新装机首次语音前）→ legacy 兜底（首装唯一路径）。"""
    import infrastructure.config as ic
    from domain.lifecycle.voice_channel import (
        VOICE_LEGACY_CHANNEL,
        resolve_voice_channel,
    )

    token = ic.set_current_instance_id("i-a")
    try:
        assert resolve_voice_channel() == VOICE_LEGACY_CHANNEL
    finally:
        ic.reset_current_instance_id(token)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
