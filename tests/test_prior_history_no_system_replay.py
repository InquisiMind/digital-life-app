"""历史回灌不带 system 锁定（2026-11-21 评测慢根修；2026-11-30 v6 迁移到 renderer）。

事故：session DB 每 wake 落一条 system（L4+persona+skill ≈5k 字，agent.
_append_message 合法留档），接续唤醒拉历史时把 system 原样透传——
N 个 wake = N 份 system 全文进请求。实证：10 轮电话评测 prompt 5.7k→57k
字符（system 4928→49280，意识内核段 ×10），轮耗时 6s→34s 单调恶化，
prefill 线性恶化无 prefix cache 可吃。

铁律：身份每 wake 由调度器注入新鲜一份；历史=对话，不含身份。
旧 _load_prior_messages 系列已退役；唯一原文回放路径 =
``experience.renderer.seg_to_api``（T0 原文与 never-throw 兜底共用）。
"""
from __future__ import annotations

from domain.memory.memory.experience.renderer import (
    fallback_raw,
    render_experience_stream,
    seg_to_api,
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


def test_seg_to_api_drops_system_keeps_dialogue():
    msgs = [
        _row("system", SYSTEM_TEXT, ts=1),
        _row("user", "喂，哪位？", ts=2),
        _row("assistant", "您好，我是健康管家。", ts=3),
        _row("system", SYSTEM_TEXT + "第二 wake", ts=4),
        _row("user", "下周三方便", ts=5),
    ]
    out = seg_to_api(msgs)
    assert [m["role"] for m in out] == ["user", "assistant", "user"], "system 全部滤除，对话原序保留"


def test_seg_to_api_tool_pair_survives_filter():
    msgs = [
        _row("system", SYSTEM_TEXT, ts=1),
        _row("assistant", "", ts=2, tool_calls=[{"id": "c1", "function": {"name": "send_chat_message", "arguments": "{}"}}]),
        _row("tool", '{"ok":true}', ts=3, tool_call_id="c1", tool_name="send_chat_message"),
        _row("system", SYSTEM_TEXT, ts=4),
    ]
    out = seg_to_api(msgs)
    assert len(out) == 2
    assert out[0]["role"] == "assistant" and out[0]["tool_calls"]
    assert out[1]["role"] == "tool" and out[1]["tool_call_id"] == "c1"


def test_render_and_fallback_never_replay_system():
    """T0 原文与 never-throw 兜底两条路都不回放 system。"""
    import time

    now = time.time()
    db = _FakeSessionDB([
        _row("system", SYSTEM_TEXT, seg=0, ts=now - 60),
        _row("user", "在 T0 窗内的原话", seg=0, ts=now - 59),
    ])
    out = render_experience_stream(db, "sess-x", now)
    assert all(m.get("role") != "system" for m in out["raw_messages"]), "T0 原文不回放 system"

    fallback = fallback_raw(db, "sess-x")
    assert all(m.get("role") != "system" for m in fallback), "兜底原文不回放 system"
