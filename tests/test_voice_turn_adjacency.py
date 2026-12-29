"""语音投递带话轮相邻事实注（只报事实，不判语义）。

病理（真机 messages.db 近 3 天 588 对 in→out→in）：用户思考停顿被投递闸
切成两句（0.8s 人停 + 0.5s 字停，2026-12-26 定）时，后半句以独立事件到达，
与前半句之间没有任何关联字段——模型只能靠流水相邻性猜续接。真机实锤对子：
「是他这个项目当前的问题是…」→ 我 3 秒后插话 → 「还是说它可以借用 API…」。

口径：submit_voice_channel_message 在落账前读账本，给语音事件 notes 带一句
事实——上一条语音多久前投出、说话人是否同一人、其间我回了几条。续接/修订
的判定留给模型；间隔 >120s 不注（新话轮，不制造伪关联）。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest


def _ts(iso: str) -> str:
    return iso


@pytest.fixture
def submit_env(monkeypatch):
    """submit_voice_channel_message 全外围打桩：不碰真账本/真事件系统。"""
    import domain.lifecycle.events as ev
    import domain.lifecycle.voice_channel as vc
    import infrastructure.config as cfg

    captured: dict = {"extra": None, "notes_in_extra": None, "event_id": 42}

    monkeypatch.setattr(vc, "record_voice_inbound",
                        lambda **kw: (123, True))
    monkeypatch.setattr(ev, "set_instance_context", lambda iid: "tok")
    monkeypatch.setattr(ev, "reset_instance_context", lambda tok: None)
    monkeypatch.setattr(ev, "emit_event", lambda *a, **k: 1)
    monkeypatch.setattr(cfg, "set_current_instance_id", lambda iid: "tok")
    monkeypatch.setattr(cfg, "reset_current_instance_id", lambda tok: None)

    def _fake_emit(instance_id, text, summary, media, *, extra_payload=None, lane=None):
        captured["extra"] = extra_payload
        return 42

    monkeypatch.setattr(
        "infrastructure.perception.voice_router.emit_segment_to_instance", _fake_emit)
    return captured


def _patch_history(monkeypatch, rows):
    import domain.lifecycle.voice_channel as vc
    monkeypatch.setattr(
        "domain.messages.read_channel_history",
        lambda **kw: list(rows),
    )
    return vc


def _row(direction, sender, seconds_ago, rid=1):
    # 账本 ts 的真实形态：naive 本地时间、空格分隔（messages.db 实测）。
    # 此前夹具用 aware ISO——掩盖了 now_dt()(aware) 减 naive ts 的 TypeError
    # 被兜底吞掉、真机相邻注永远为空的缺陷。
    ts = (datetime.now() - timedelta(seconds=seconds_ago)).strftime(
        "%Y-%m-%d %H:%M:%S")
    return {"id": rid, "direction": direction, "sender_name": sender,
            "created_at": ts, "chat_id": "customer:zhp_voice", "text": "…"}


def test_adjacency_note_attached_to_voice_event(submit_env, monkeypatch):
    """上一条语音 8 秒前、其间我回了 1 条 → notes 带事实行。"""
    vc = _patch_history(monkeypatch, [
        _row("out", "小满", 6, rid=2),          # 我 6 秒前回复
        _row("in", "浩普", 8, rid=1),           # 他 8 秒前的前半句
    ])
    out = vc.submit_voice_channel_message(
        instance_id="iid", text="还是说它可以借用 API", media="voice",
        channel_id="customer:zhp_voice", speaker_label="浩普")
    assert out["inserted"] is True
    extra = submit_env["extra"]
    assert extra["notes"]["turn_adjacency"]
    note = extra["notes"]["turn_adjacency"]
    assert "8 秒前" in note
    assert "已回复 1 条" in note
    assert "浩普" in note  # 上一句说话人可回查


def test_adjacency_note_flags_speaker_change(submit_env, monkeypatch):
    """上一条是别人（旁人插话）→ 事实行带说话人变化，不归属。"""
    _patch_history(monkeypatch, [
        _row("in", "张三", 10, rid=1),
    ])
    import domain.lifecycle.voice_channel as vc
    vc.submit_voice_channel_message(
        instance_id="iid", text="我接着说", media="voice",
        channel_id="customer:zhp_voice", speaker_label="浩普")
    note = submit_env["extra"]["notes"]["turn_adjacency"]
    assert "张三" in note and "浩普" in note
    assert "未回复" in note


def test_no_adjacency_note_when_gap_large(submit_env, monkeypatch):
    """间隔 >120s → 不注（新话轮，不制造伪关联）。"""
    _patch_history(monkeypatch, [
        _row("in", "浩普", 300, rid=1),
    ])
    import domain.lifecycle.voice_channel as vc
    vc.submit_voice_channel_message(
        instance_id="iid", text="新话题", media="voice",
        channel_id="customer:zhp_voice", speaker_label="浩普")
    extra = submit_env["extra"]
    assert not (extra.get("notes") or {}).get("turn_adjacency")


def test_adjacency_preserves_caller_notes(submit_env, monkeypatch):
    """调用方（web_voice）自带 notes 时合并不覆盖。"""
    _patch_history(monkeypatch, [
        _row("in", "浩普", 5, rid=1),
    ])
    import domain.lifecycle.voice_channel as vc
    vc.submit_voice_channel_message(
        instance_id="iid", text="后半句", media="voice",
        channel_id="customer:zhp_voice", speaker_label="浩普",
        extra_payload={"notes": {"mode": "对话模式：随时打断"}})
    notes = submit_env["extra"]["notes"]
    assert notes["mode"] == "对话模式：随时打断"
    assert notes["turn_adjacency"]


def test_no_adjacency_for_first_utterance(submit_env, monkeypatch):
    """通道里还没有入站语音（首次开口）→ 不注。"""
    _patch_history(monkeypatch, [])
    import domain.lifecycle.voice_channel as vc
    vc.submit_voice_channel_message(
        instance_id="iid", text="在吗", media="voice",
        channel_id="customer:zhp_voice", speaker_label="浩普")
    extra = submit_env["extra"]
    assert not (extra.get("notes") or {}).get("turn_adjacency")


def test_adjacency_computed_before_current_lands(submit_env, monkeypatch):
    """相邻注读到的是「上一句」，不是刚落账的当前句（0 秒假相邻回归锁）。

    2026-12-28 自查：初版把计算放在 record 之后，真机路径会把当前句自己
    当「上一条」读出 0 秒；测试桩（record 被打桩、账本不增长）挡不住它。
    本用例让 record 桩真实追加当前句，锁住「先算后记」的顺序。"""
    import domain.lifecycle.voice_channel as vc

    rows = [_row("in", "浩普", 8, rid=1)]
    monkeypatch.setattr("domain.messages.read_channel_history",
                        lambda **kw: list(rows))

    def _record(**kw):
        rows.append(_row("in", "浩普", 0, rid=99))   # 模拟真机：当前句随即落账
        return 99, True

    monkeypatch.setattr(vc, "record_voice_inbound", _record)
    vc.submit_voice_channel_message(
        instance_id="iid", text="还是说它可以借用 API", media="voice",
        channel_id="customer:zhp_voice", speaker_label="浩普")
    note = submit_env["extra"]["notes"]["turn_adjacency"]
    assert "8 秒前" in note, f"相邻注必须指向上一句，实际：{note}"
