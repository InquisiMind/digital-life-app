"""被动联想召回两道拆分锁（2026-12-10 zhp 契约：「同步召回应该就零点几秒，
带 LLM/网络认知服务的异步」）。

事故口径：12-10 语音回合 36s，其中三轮 LLM 每轮 assemble 的被动注入都同步等
embedding HTTP（3.5~12s/轮）。锁三件事：
- 同步道（assemble 内的注入）只碰本地词法路——向量路 canary 零触碰；
- 全量双路的超时是真的——掉队路由不再被 with-exit join 拖尾；
- 向量道后台化——kick 在飞不叠加、产物下一轮注入头部消费一次性。
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any

import pytest


# ── 锁1：同步道零网络 ────────────────────────────────────────────────────

def test_sync_lane_never_touches_vector_route(monkeypatch: pytest.MonkeyPatch) -> None:
    """routes={"lexical"} 时向量路 canary 不得被触碰（含 many 包装器透传）。"""
    import domain.memory.memory.recall.unified as unified_pkg
    from domain.memory.memory.recall.unified import facade

    def _canary_vector(*args: Any, **kwargs: Any) -> list[dict]:
        raise AssertionError("vector route touched on the sync lane!")

    captured: dict[str, Any] = {}

    def _fake_lexical(query: str, *, limit: int, passive: bool = False) -> list[dict]:
        return [{"chunk_id": 11, "text": "词法命中", "source": "rule",
                 "_route": "lexical", "final_score": 0.9}]

    def _fake_many(queries: list[str], **kwargs: Any) -> list[list[dict]]:
        captured["routes"] = kwargs.get("routes")
        return [[{"chunk_id": 11, "text": "词法命中", "source": "rule",
                  "final_score": 0.9}] for _ in queries]

    monkeypatch.setattr(facade, "_route_vector", _canary_vector)
    monkeypatch.setattr(facade, "_route_lexical", _fake_lexical)
    monkeypatch.setattr(
        "domain.memory.memory.recall.unified.migration.backfill_slice_fields_if_needed",
        lambda: None)
    monkeypatch.setattr(unified_pkg, "unified_recall_many", _fake_many)

    out = facade.unified_recall("测试一句话是否走词法路", routes={"lexical"},
                                cognition_only=True)
    assert out and out[0]["chunk_id"] == 11

    # agent 同步道的调用形态：routes 必须显式={"lexical"}
    unified_pkg.unified_recall_many(["查询文本"], routes={"lexical"})
    assert captured["routes"] == {"lexical"}


# ── 锁2：全量双路的超时是真的 ────────────────────────────────────────────

def test_route_timeout_does_not_join_stragglers(monkeypatch: pytest.MonkeyPatch) -> None:
    """慢路由拖尾史：旧 with-exit join 令「timeout_seconds」名存实亡——
    12s 上限的真实耗时=12s+embedding HTTP 自己的 8s。锁：慢路 sleep 3s、
    timeout 0.3s，总耗时必须 < 2.0s（真超时）且词法路结果照常返回。"""
    from domain.memory.memory.recall.unified import facade

    def _slow_vector(*args: Any, **kwargs: Any) -> list[dict]:
        time.sleep(3.0)
        return []

    def _fast_lexical(query: str, *, limit: int, passive: bool = False) -> list[dict]:
        return [{"chunk_id": 5, "text": "快", "source": "rule",
                 "_route": "lexical", "final_score": 0.8}]

    monkeypatch.setattr(facade, "_route_vector", _slow_vector)
    monkeypatch.setattr(facade, "_route_lexical", _fast_lexical)
    monkeypatch.setattr(
        "domain.memory.memory.recall.unified.migration.backfill_slice_fields_if_needed",
        lambda: None)
    import logging
    logging.getLogger("domain.memory.recall.unified").setLevel(logging.CRITICAL)

    started = time.monotonic()
    out = facade.unified_recall("超时真实性验证查询", timeout_seconds=0.3,
                                cognition_only=True)
    elapsed = time.monotonic() - started
    assert elapsed < 2.0, f"timeout not real: took {elapsed:.2f}s (join straggler?)"
    assert out and out[0]["chunk_id"] == 5, "词法路结果必须照常返回"


# ── 锁3：向量道后台化 + 下一轮消费 ───────────────────────────────────────

_FAKE_HIT = {"chunk_id": 42, "text": "上轮语义命中", "source": "knowledge",
             "final_score": 0.7}


def _make_agent_stub(pending: list[dict] | None = None) -> SimpleNamespace:
    import infrastructure.ai.agent as agent_mod

    stub = SimpleNamespace(
        _last_scanned_msg_count=0,
        _prefetched_entities=None,
        _injected_memory_ids_as_chunk_ids=lambda: set(),
        _injected_text_hashes=set(),
        _recall_cooldown_until=0,
        _pending_semantic_recall=pending,
        _semantic_recall_inflight=False,
        session_id="sess-test",
        audit_ctx=None,
    )
    stub._sys_tool_call = lambda name, text: (
        {"role": "assistant", "tool_calls": [
            {"id": "sys_t1", "type": "function",
             "function": {"name": name, "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "sys_t1", "name": name, "content": text},
    )
    stub._append_message = lambda *a, **k: None
    stub._kick_semantic_recall = (
        agent_mod.AIAgent._kick_semantic_recall.__get__(stub))  # _inject 按此名调
    stub._inject = agent_mod.AIAgent._inject_entity_recall.__get__(stub)
    stub._kick = stub._kick_semantic_recall
    return stub  # 原对象：kick 线程写 inflight/pending 必须与本对象同体


def test_async_semantic_lane_kicks_and_consumes_next_round(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """kick 在飞不叠加；产物挂 _pending_semantic_recall；下一轮注入头部
    并入主注入（0.5 权重、消费一次性、槽位清空）；同步道收 routes={"lexical"}。"""
    import domain.memory.memory.recall.unified as unified_pkg

    calls: list[dict] = []

    def _fake_many(queries: list[str], **kwargs: Any) -> list[list[dict]]:
        calls.append({"queries": list(queries), **kwargs})
        time.sleep(0.2)  # 模拟 embedding 往返
        return [[dict(_FAKE_HIT)] for _ in queries]

    monkeypatch.setattr(unified_pkg, "unified_recall_many", _fake_many)
    monkeypatch.setattr(
        "domain.memory.memory.recall.unified.signal.build_recall_signals",
        lambda msgs, quiet_tools=None: [("这句查询文本足够长不会短", 1.0)])
    monkeypatch.setattr(
        "domain.memory.memory.consciousness.entity_index.extract_entities_from_context",
        lambda ctx: ["实体甲"])
    monkeypatch.setattr(
        "infrastructure.ai.agent._passive_recall_allowed", lambda *a, **k: True)
    def _fake_render(hits, new_entities=None):
        return "面包屑:" + "|".join((h.get("text") or "") for h in hits)

    monkeypatch.setattr(unified_pkg, "render_breadcrumbs", _fake_render)

    stub = _make_agent_stub()
    messages = [{"role": "user", "content": "跟小满聊聊天气的话题"}]

    # 第 1 轮：无 pending，注入后 kick 向量道
    stub._inject(messages)
    assert calls and calls[0]["routes"] == {"lexical"}, "同步道必须只走词法路"
    assert stub._semantic_recall_inflight is True, "kick 后后台道应在飞"
    time.sleep(0.5)
    assert stub._semantic_recall_inflight is False
    assert stub._pending_semantic_recall, "后台产物应挂槽"

    # 在飞不叠加：手动置在飞，再 kick 不许发新查询
    calls.clear()
    stub._semantic_recall_inflight = True
    stub._kick([("另一句查询文本也够长", 1.0)], ["实体"], 1.0)
    assert calls == [], "在飞期间 kick 不得叠加"
    stub._semantic_recall_inflight = False

    # 第 2 轮：头部消费 pending → 并入主注入（面包屑含上轮语义命中）→ 槽清空
    calls.clear()
    stub._injected_text_hashes = set()
    stub._inject(messages)
    assert calls and calls[0]["routes"] == {"lexical"}
    tool_contents = [m.get("content", "") for m in messages if m.get("role") == "tool"]
    assert any("上轮语义命中" in c for c in tool_contents), \
        "上一轮后台语义命中必须并入本轮主注入"
    assert stub._pending_semantic_recall is None, "pending 消费必须一次性"

    # 第 3 轮：槽已空 → 面包屑不再带上轮命中（不重复注入）
    messages3 = [{"role": "user", "content": "换个话题继续聊聊工作安排"}]
    calls.clear()
    stub._injected_text_hashes = set()
    stub._kick = lambda *a, **k: None  # 第 3 轮不 kick，纯验证消费一次性
    stub._inject(messages3)
    tool_contents3 = [m.get("content", "") for m in messages3 if m.get("role") == "tool"]
    assert not any("上轮语义命中" in c for c in tool_contents3)


# ── 锁4：sync 快径跳过扩散（2026-12-10 zhp「0.3s 不可接受」）─────────────

def test_sync_lane_skips_spread(monkeypatch: pytest.MonkeyPatch) -> None:
    """扩散（尤其 semantic 邻居=全库纯 Python 余弦）不许进同步道：线上
    worker 抢 GIL 时 assemble recall 被拖到 0.2~2.5s（cProfile：单条 60ms
    里扩散占 ~55ms）。锁：routes={"lexical"} 时 spread_with_semantics 零
    触碰；缺省双路时照常跑（语义扩散归后台向量道）。"""
    from domain.memory.memory.recall.unified import facade
    from domain.memory.memory.recall.unified import spread as spread_mod

    spread_calls: list[list[int]] = []

    def _canary_spread(seed_ids: list[int], **kwargs: Any) -> list[dict]:
        spread_calls.append(list(seed_ids))
        return []

    def _fake_lexical(query: str, *, limit: int, passive: bool = False) -> list[dict]:
        return [{"chunk_id": 7, "text": "词法命中", "source": "rule",
                 "_route": "lexical", "final_score": 0.9}]

    monkeypatch.setattr(spread_mod, "spread_with_semantics", _canary_spread)
    monkeypatch.setattr(facade, "_route_lexical", _fake_lexical)
    monkeypatch.setattr(facade, "_route_vector", lambda *a, **k: [])
    monkeypatch.setattr(
        "domain.memory.memory.recall.unified.migration.backfill_slice_fields_if_needed",
        lambda: None)

    # sync 快径：扩散不得被触碰
    out = facade.unified_recall("同步道扩散跳过验证查询", routes={"lexical"},
                                cognition_only=True)
    assert out and out[0]["chunk_id"] == 7
    assert spread_calls == [], "sync 快径（routes={'lexical'}）不得跑扩散"

    # 缺省双路（后台向量道形态）：扩散照常跑
    facade.unified_recall("后台道扩散照常验证查询", cognition_only=True)
    assert spread_calls and spread_calls[0] == [7], "双路形态扩散必须照常执行"
