"""T-w 当前轮阶段纪要行为锁（tests/test_wake_digest_fold.py）。

2026-12-08 zhp 批2：折叠链第一环——活 wake 自己的折叠形态。
锁四件：①手动总结（record_thought tag=stage_summary）零延迟直用；
②后台纪要非阻塞生成+就绪消费；③两水位（生成 A / 替换 B=1.3×A）；
④纪要在手但尾巴过重仍由阀兜 + 跨 session 纪要不可用。

纪要纯内存、不入正文历史（zhp 原话「用不上就不纳入」）；
生成走 infrastructure.ai.llm.call_llm（无显式 model 自动落
model.summary 摘要档——单一来源，不新建通路）。
"""
from __future__ import annotations

import threading

import pytest


def _agent(threshold: int = 5000):
    from infrastructure.ai.agent import AIAgent

    agent = AIAgent.__new__(AIAgent)
    agent._get_compression_threshold = lambda: threshold
    agent.session_id = "sess-a"
    return agent


def _rows(n: int, ch: str = "x", step: int = 100):
    return [{"role": "user" if i % 2 == 0 else "assistant",
             "content": ch * step, "segment_index": 1}
            for i in range(n)]


def _manual_row(text: str = "手动写的阶段总结：做完了 A，还剩 B。"):
    """assistant 行携带 record_thought(tag=stage_summary) 调用。"""
    import json
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [{"id": "call_manual", "type": "function",
                        "function": {"name": "record_thought",
                                     "arguments": json.dumps(
                                         {"text": text, "tag": "stage_summary"},
                                         ensure_ascii=False)}}],
    }


def test_manual_summary_used_directly_without_generation(monkeypatch):
    """手动总结在场：直用当纪要，零生成延迟、不触发后台生成。"""
    agent = _agent()
    spawned = []
    monkeypatch.setattr("infrastructure.ai.llm.call_llm",
                        lambda *a, **k: spawned.append(1) or "AUTO")
    rows = [_manual_row()] + _rows(120)
    out = agent._maybe_compress_messages(rows)
    text = "".join(str(m.get("content")) for m in out)
    assert "[当前轮阶段纪要 · 已折叠" in text and "手动总结" in text
    assert "手动写的阶段总结" in text, "手动总结原文进纪要行"
    assert not spawned, "手动总结在场不触发后台生成"
    # 尾巴 verbatim：最后一条原样保留
    assert out[-1]["content"] == rows[-1]["content"]


def test_auto_generation_async_then_consumed(monkeypatch):
    """无手动总结：首轮阀先顶+后台生成；纪要就绪后下一轮消费。"""
    agent = _agent()
    ev = threading.Event()
    monkeypatch.setattr("infrastructure.ai.llm.call_llm",
                        lambda *a, **k: (ev.set(), "AUTO 纪要：完成一半")[1])
    rows = _rows(120)   # est 6666 > 5000 触发；尾巴 50 条 est 2777 < 5000

    first = agent._maybe_compress_messages(rows)
    assert len(first) == 50, "纪要未就绪：兜底阀先顶（最近 50 条）"
    assert ev.wait(2), "超限即触发后台生成（非阻塞）"
    for _ in range(100):
        if not agent._digest_gen_busy:
            break
        threading.Event().wait(0.05)
    assert agent._wake_digest and agent._wake_digest["source"] == "auto"

    second = agent._maybe_compress_messages(rows)
    text = "".join(str(m.get("content")) for m in second)
    assert "后台纪要" in text and "AUTO 纪要" in text, "就绪纪要被消费"
    assert len(second) == 52, "payload = 纪要对(2) + 尾巴 verbatim(50)"
    assert second[-1]["content"] == rows[-1]["content"]


def test_refold_watermark_regenerates_when_stale_and_over_b(monkeypatch):
    """两水位之 B（替换）：纪要覆盖点已落后且超 1.3×A → 重生成（替换旧纪要）。"""
    agent = _agent()
    calls = []
    ev = threading.Event()
    monkeypatch.setattr("infrastructure.ai.llm.call_llm",
                        lambda *a, **k: (calls.append(1), ev.set(), "新纪要")[2])
    rows = _rows(120)
    agent._maybe_compress_messages(rows)          # 首轮：生成 covered=70
    assert ev.wait(2)
    for _ in range(100):
        if not agent._digest_gen_busy:
            break
        threading.Event().wait(0.05)

    grown = rows + _rows(100, ch="y")             # 220 条，est 12222 > B 6500
    agent._maybe_compress_messages(grown)         # 覆盖点 70 < 170 且超 B → 重生成
    assert ev.wait(2)
    assert len(calls) == 2, "替换水位触发第二次生成"


def test_fresh_digest_between_watermarks_not_regenerated(monkeypatch):
    """纪要新鲜且 est 在 A~B 之间 → 消费现成纪要，不重触发（防抖）。"""
    agent = _agent()
    monkeypatch.setattr("infrastructure.ai.llm.call_llm", lambda *a, **k: "纪要")
    rows = _rows(120)
    agent._wake_digest = {"session_id": "sess-a", "covered": 70,
                          "text": "现成纪要", "source": "auto"}
    agent._digest_gen_busy = False
    out = agent._maybe_compress_messages(rows)
    text = "".join(str(m.get("content")) for m in out)
    assert "现成纪要" in text and "后台纪要" in text


def test_digest_ignored_when_tail_still_over(monkeypatch):
    """纪要在手但尾巴自身超余量 → 阀兜（纪要行不上、不生成）。"""
    agent = _agent(threshold=500)
    agent._wake_digest = {"session_id": "sess-a", "covered": 70,
                          "text": "纪要", "source": "auto"}
    monkeypatch.setattr("infrastructure.ai.llm.call_llm",
                        lambda *a, **k: pytest.fail("不应触发生成"))
    rows = _rows(120)   # 尾巴 est 2777 > 500
    out = agent._maybe_compress_messages(rows)
    assert len(out) == 50
    assert all("当前轮阶段纪要" not in str(m.get("content")) for m in out)


def test_digest_from_other_session_ignored(monkeypatch):
    """跨 session 残留纪要不可用（wake 域状态；run_conversation 入口清零兜底）。"""
    agent = _agent()
    agent._wake_digest = {"session_id": "sess-other", "covered": 70,
                          "text": "别处的纪要", "source": "auto"}
    ev = threading.Event()
    monkeypatch.setattr("infrastructure.ai.llm.call_llm",
                        lambda *a, **k: (ev.set(), "本会话纪要")[1])
    rows = _rows(120)
    out = agent._maybe_compress_messages(rows)
    assert len(out) == 50, "别会话纪要不可用 → 阀"
    assert ev.wait(2), "并为本会话重新生成"


def test_manual_summary_scan_requires_exact_tag():
    """tag 精确判定：非 stage_summary 的 record_thought 不当纪要。"""
    agent = _agent()
    import json
    rows = [
        {"role": "assistant", "content": None,
         "tool_calls": [{"id": "c1", "type": "function",
                         "function": {"name": "record_thought",
                                      "arguments": json.dumps(
                                          {"text": "随手记", "tag": "idea"},
                                          ensure_ascii=False)}}]},
    ]
    assert agent._scan_manual_summary(rows) == ""
    rows.append(_manual_row())
    assert "手动写的阶段总结" in agent._scan_manual_summary(rows)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
