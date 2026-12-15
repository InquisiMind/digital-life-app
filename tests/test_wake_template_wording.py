"""唤醒模板措辞回归（2026-12-11 zhp「消息模板里的私聊和群聊去掉，用词不对」）。

三把锁：
1. 出厂 message / group_message 的事件层不再写死「私聊 / 群聊 / 群」标注；
   窗口号与发言行照常渲染（note 层让模型把「窗口」值填进 send_message 的
   channel，所以私聊窗口行的值必须是光窗口号）。
2. 模板改了措辞，存量历史不受伤：唤醒 user 行按当时的模板逐字落库，召回
   信号按注册表模板反向剥壳——上一代措辞登记在 signal._RETIRED_TEMPLATES，
   旧记录必须仍剥得掉（否则信封字样被当成原话垫进检索 query）。
3. 历史收敛脚本（migrate_session_event_notes）重建出的消息事件层与现行模板
   同文，新旧两代措辞的存量行都认得 kind。
"""
from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import pytest

from domain.lifecycle.heartbeat import render_event_facts
from domain.memory.memory.recall.unified import signal as sig

_CHANNEL = "oc_0123456789abcdef0123456789abcdef"
_GROUP_CHANNEL = "oc_group_xyz789"
_LABELS = ("私聊", "群聊", "，群）")

_PRIVATE_EVENT: dict[str, Any] = {
    "event_id": 1,
    "kind": "message",
    "payload": {
        "text": "你能听见我吗？", "sender_name": "李明", "sender_id": "ou_1", "chat_id": _CHANNEL,
    },
}
_GROUP_EVENT: dict[str, Any] = {
    "event_id": 2,
    "kind": "group_message",
    "payload": {
        "text": "候选池就绪，6 只标的", "sender_name": "alpha", "sender_position": "@alpha",
        "sender_id": "ou_2", "chat_name": "交易策略小队", "chat_id": _GROUP_CHANNEL,
    },
}


# ──────────────────── 1. 出厂模板措辞 ────────────────────


@pytest.mark.parametrize(("kind", "ev"), [
    ("message", _PRIVATE_EVENT), ("group_message", _GROUP_EVENT),
])
def test_factory_wake_text_carries_no_chat_type_label(kind: str, ev: dict[str, Any]) -> None:
    out = render_event_facts(kind, [ev])
    for label in _LABELS:
        assert label not in out, f"{kind} 唤醒文本仍带「{label}」标注"
    assert "发言：" in out and ev["payload"]["text"] in out
    assert ev["payload"]["chat_id"] in out, "窗口号必须在（回信靠它）"


def test_private_window_line_is_bare_channel() -> None:
    """note 层：send_message 的 channel 填「窗口」值 → 值后面不能挂标注。"""
    out = render_event_facts("message", [_PRIVATE_EVENT])
    assert f"\n窗口：{_CHANNEL}\n" in out


def test_group_window_line_keeps_name_around_channel() -> None:
    out = render_event_facts("group_message", [_GROUP_EVENT])
    assert f"\n窗口：交易策略小队（{_GROUP_CHANNEL}）\n" in out


# ──────────────────── 2. 存量历史（上一代措辞）仍剥得掉 ────────────────────

# 2026-12-11 之前落库的形态：唤醒信封 + 上一代事件层（事件层逐字取自当时的模板）
_OLD_PRIVATE_ROW = (
    "## ── ↓ 当下事件 ↓ ──\n\n⏰ 当前时间：2026-12-10 23:50 Wednesday\n\n"
    "### 唤醒原因\n\n"
    f"💬 新消息（私聊）。\n窗口：{_CHANNEL}（私聊）\n"
    "发言：zhp（ou_1）：帮我把这份报价单发给客户\n\n── /当下事件 ──"
)
_OLD_GROUP_ROW = (
    "## ── ↓ 当下事件 ↓ ──\n\n### 唤醒原因\n\n"
    f"💬 群聊有新消息。\n窗口：交易策略小队（{_GROUP_CHANNEL}，群）\n"
    "发言：alpha@alpha（ou_2）：候选池就绪，6 只标的\n\n── /当下事件 ──"
)


@pytest.mark.parametrize(
    ("row", "kind", "utterance"),
    [
        (_OLD_PRIVATE_ROW, "message", "帮我把这份报价单发给客户"),
        (_OLD_GROUP_ROW, "group_message", "候选池就绪，6 只标的"),
    ],
)
def test_retired_wording_history_rows_still_strip(row: str, kind: str, utterance: str) -> None:
    sig._load_registry_templates()
    assert all(t in sig._TEMPLATE_TYPE for t, _tid in sig._RETIRED_TEMPLATES)
    net, tid = sig.strip_envelope(row)
    assert (net, tid) == (utterance, kind)


def test_retired_wording_rows_yield_clean_recall_signals() -> None:
    """改措辞前这条是什么样，改完还得是什么样：query 里只有人话。"""
    queries = sig.build_recall_signals(
        [{"role": "user", "content": _OLD_PRIVATE_ROW}], quiet_tools=set(),
    )
    assert queries == [("帮我把这份报价单发给客户", sig._W_USER_LATEST)]


# ──────────────────── 3. 历史收敛脚本与现行模板同文 ────────────────────


def _migration() -> Any:
    path = Path(__file__).resolve().parents[1] / "scripts" / "migrate_session_event_notes.py"
    spec = importlib.util.spec_from_file_location("migrate_session_event_notes", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_rewrites_old_private_row_to_current_wording() -> None:
    new_text, kind = _migration().rewrite_wake_text(_OLD_PRIVATE_ROW)
    assert kind == "message"
    assert (
        f"💬 新消息。\n窗口：{_CHANNEL}\n发言：zhp（ou_1）：帮我把这份报价单发给客户"
    ) in new_text
    assert "私聊" not in new_text
    # 重建结果要能被现行模板剥壳（脚本产物与 signal 同文）
    assert sig.strip_envelope(new_text) == ("帮我把这份报价单发给客户", "message")


def test_migration_rewrites_old_group_row_to_current_wording() -> None:
    new_text, kind = _migration().rewrite_wake_text(_OLD_GROUP_ROW)
    assert kind == "group_message"
    assert (
        f"💬 有新消息。\n窗口：交易策略小队（{_GROUP_CHANNEL}）\n"
        "发言：alpha@alpha（ou_2）：候选池就绪，6 只标的"
    ) in new_text
    assert "群聊" not in new_text and "，群" not in new_text


def test_migration_recovers_group_kind_from_new_wording() -> None:
    """新措辞的群行窗口里已无「群」标注——不能再靠它判 kind，否则群被改写成私聊。"""
    facts = (
        f"💬 有新消息。\n窗口：交易策略小队（{_GROUP_CHANNEL}）\n"
        "发言：alpha@alpha（ou_2）：候选池就绪，6 只标的"
    )
    new_group_row = f"## ── ↓ 当下事件 ↓ ──\n\n### 唤醒原因\n\n{facts}\n\n── /当下事件 ──"
    new_text, kind = _migration().rewrite_wake_text(new_group_row)
    assert kind == "group_message"
    assert facts in new_text  # 事实行原样留住（只有信封尾部的空行数会变）
