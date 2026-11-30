"""历史回灌不带 system 锁定（2026-11-21 评测慢根修）。

事故：session DB 每 wake 落一条 system（L4+persona+skill ≈5k 字，agent.
_append_message 合法留档），接续唤醒拉历史时 else 分支把 system 原样透传——
N 个 wake = N 份 system 全文进请求。实证：10 轮电话评测 prompt 5.7k→57k
字符（system 4928→49280，意识内核段 ×10），轮耗时 6s→34s 单调恶化，
prefill 线性恶化无 prefix cache 可吃。

铁律：身份每 wake 由调度器注入新鲜一份；历史=对话，不含身份。
读侧过滤归一（_load_prior_messages 与 per-segment 版同一语义）。
"""
from __future__ import annotations

from domain.lifecycle.scheduler import (
    _load_prior_messages,
    _load_prior_messages_segment,
    _load_prior_messages_with_compression,
)


class _FakeSessionDB:
    def __init__(self, messages: list[dict]):
        self._messages = sorted(messages, key=lambda m: (m.get("timestamp", 0), 0))

    def get_messages(self, _session_id):
        return list(self._messages)


def _row(role: str, content: str, *, seg: int = 1, ts: float = 0.0, **extra) -> dict:
    d = {"role": role, "content": content, "segment_index": seg, "timestamp": ts}
    d.update(extra)
    return d


SYSTEM_TEXT = "# 🧬 意识唤醒 我有躯体了（模拟 5k 字身份全文）"


def test_load_prior_messages_drops_system_keeps_dialogue():
    db = _FakeSessionDB([
        _row("system", SYSTEM_TEXT, ts=1),
        _row("user", "喂，哪位？", ts=2),
        _row("assistant", "您好，我是健康管家。", ts=3),
        _row("system", SYSTEM_TEXT + "第二 wake", ts=4),
        _row("user", "下周三方便", ts=5),
    ])
    out = _load_prior_messages(db, "sid")
    assert [m["role"] for m in out] == ["user", "assistant", "user"], "system 全部滤除，对话原序保留"


def test_load_prior_messages_tool_pair_survives_filter():
    db = _FakeSessionDB([
        _row("system", SYSTEM_TEXT, ts=1),
        _row("assistant", "", ts=2, tool_calls=[{"id": "c1", "function": {"name": "send_chat_message", "arguments": "{}"}}]),
        _row("tool", '{"ok":true}', ts=3, tool_call_id="c1", tool_name="send_chat_message"),
        _row("system", SYSTEM_TEXT, ts=4),
    ])
    out = _load_prior_messages(db, "sid")
    assert len(out) == 2
    assert out[0]["role"] == "assistant" and out[0]["tool_calls"]
    assert out[1]["role"] == "tool" and out[1]["tool_call_id"] == "c1"


def test_segment_loader_drops_system_too():
    segment = [
        _row("system", SYSTEM_TEXT, ts=1),
        _row("user", "u1", ts=2),
        _row("assistant", "a1", ts=3),
        _row("system", SYSTEM_TEXT, ts=4),
        _row("user", "u2", ts=5),
    ]
    out = _load_prior_messages_segment(segment)
    assert [m["role"] for m in out] == ["user", "assistant", "user"]


def test_compression_path_no_system_in_folded_or_kept_segments():
    """远段折叠（≤4 条走整段保留、大段走首尾兜底）与近段原文，均不得出现 system。"""
    db = _FakeSessionDB([
        # 远段 A（ts 早，≤4 条整段保留路径）
        _row("system", SYSTEM_TEXT, seg=1, ts=100),
        _row("user", "A-u", seg=1, ts=101),
        _row("assistant", "A-a", seg=1, ts=102),
        # 远段 B（大段 → 首尾兜底路径）
        _row("system", SYSTEM_TEXT, seg=2, ts=200),
        _row("user", "B-head", seg=2, ts=201),
        _row("assistant", "B-ha", seg=2, ts=202),
        _row("user", "B-mid", seg=2, ts=203),
        _row("assistant", "B-ma", seg=2, ts=204),
        _row("user", "B-tail", seg=2, ts=205),
        _row("assistant", "B-ta", seg=2, ts=206),
    ])
    out = _load_prior_messages_with_compression(db, "sid", 300.0)
    assert all(m.get("role") != "system" for m in out), "折叠路径也不得回放 system"
    assert any(m.get("content") == "A-u" for m in out)
