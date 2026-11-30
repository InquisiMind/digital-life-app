"""对话里的自动联想：多条查询并发检索 + 线程池携带调用方的实例上下文（2026-11-27）。

活库实测（小满实例，向量接口正常）：一次 passive 检索 0.39s，其中 0.2s 是把这句话
发给向量接口算向量的往返；自动联想拿最近几轮的话各查一次，串行 2 条 0.74s。

锁定：
- ``unified_recall_many`` 的结果与查询一一对应（顺序、内容），且确实并发；
- 单条失败 / 超时只让自己返回空列表，不连坐；
- 线程池里的路由看得到调用线程的实例身份——ContextVar 不随线程池传播，实例进程
  只是靠环境变量侥幸正确，一个进程承载多个实例时会落到别的实例的库上；
- 各轮命中的加权合并与此前逐轮串行时逐项一致；agent 的自动联想确实走并发接口。
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest


def _fake_recall_factory(seen: list[str], *, barrier: threading.Barrier | None = None):
    from domain.memory.memory.recall.unified import facade

    def _fake(q: str, *, timeout_seconds: float = 0, **kwargs: Any) -> list[dict]:
        seen.append(q)
        if barrier is not None:
            barrier.wait()  # 串行时永远凑不齐 → BrokenBarrierError
        return [{"chunk_id": len(q), "final_score": 0.4, "q": q,
                 "budget_kind": kwargs.get("budget_kind"), "timeout": timeout_seconds}]

    return lambda monkeypatch: monkeypatch.setattr(facade, "unified_recall", _fake)


def test_unified_recall_many_is_concurrent_and_ordered(monkeypatch: pytest.MonkeyPatch) -> None:
    from domain.memory.memory.recall.unified import facade

    seen: list[str] = []
    queries = ["一句话", "两句话", "三句话", "四句话"]
    barrier = threading.Barrier(len(queries), timeout=3)
    _fake_recall_factory(seen, barrier=barrier)(monkeypatch)

    started = time.monotonic()
    out = facade.unified_recall_many(queries, budget_kind="passive", cognition_only=True)
    assert time.monotonic() - started < 2.0

    assert [hits[0]["q"] for hits in out] == queries, "结果与查询一一对应"
    assert all(hits[0]["budget_kind"] == "passive" for hits in out)
    assert sorted(seen) == sorted(queries)
    assert facade.unified_recall_many([]) == []


def test_unified_recall_many_failure_or_timeout_only_affects_that_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from domain.memory.memory.recall.unified import facade

    def _fake(q: str, *, timeout_seconds: float = 0, **kwargs: Any) -> list[dict]:
        if q == "会出错":
            raise RuntimeError("db locked")
        if q == "会超时":
            time.sleep(3.0)
        return [{"chunk_id": 1, "final_score": 0.3}]

    monkeypatch.setattr(facade, "unified_recall", _fake)

    started = time.monotonic()
    out = facade.unified_recall_many(["正常", "会出错", "会超时", "也正常"], timeout_seconds=0.2)
    elapsed = time.monotonic() - started

    assert out == [[{"chunk_id": 1, "final_score": 0.3}], [], [], [{"chunk_id": 1, "final_score": 0.3}]]
    assert elapsed < 2.0, "调用方不等掉队的查询"


def test_recall_threads_see_the_callers_instance_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """环境变量不设——实例身份只在调用线程的 ContextVar 里，线程池必须带过去。"""
    import infrastructure.config as cfg
    from domain.memory.memory.recall.unified import facade

    instance_dir = tmp_path / "apps" / "inst-ctx"
    (instance_dir / "data" / "memories").mkdir(parents=True)
    monkeypatch.delenv("DIGITAL_LIFE_INSTANCE_ID", raising=False)
    monkeypatch.delenv("L4_AGENT_ID", raising=False)
    monkeypatch.delenv("DIGITAL_LIFE_EMPLOYEE_ID", raising=False)
    monkeypatch.setattr(cfg, "get_instance_dir", lambda iid=None: instance_dir)

    seen: dict[str, str] = {}

    def _probe_vector(query: str, **kwargs: Any) -> list[dict]:
        seen[f"vector:{query}"] = cfg.get_app_instance_id()
        return []

    def _probe_lexical(query: str, **kwargs: Any) -> list[dict]:
        seen[f"lexical:{query}"] = cfg.get_app_instance_id()
        return []

    monkeypatch.setattr(facade, "_route_vector", _probe_vector)
    monkeypatch.setattr(facade, "_route_lexical", _probe_lexical)

    token = cfg.set_current_instance_id("inst-ctx")
    try:
        assert facade.unified_recall("单条") == []
        assert facade.unified_recall_many(["并发一", "并发二"]) == [[], []]
    finally:
        cfg.reset_current_instance_id(token)

    assert seen == {
        "vector:单条": "inst-ctx", "lexical:单条": "inst-ctx",
        "vector:并发一": "inst-ctx", "lexical:并发一": "inst-ctx",
        "vector:并发二": "inst-ctx", "lexical:并发二": "inst-ctx",
    }


def test_merge_turn_hits_keeps_the_weighted_merge_rule() -> None:
    """合并规则本身：同一批各轮命中 → 与串行时的合并逐项一致。

    注意这**不**等于"并发检索的结果与串行检索逐项一致"：每做一次检索都会更新
    "最近被召回过"的状态，同一组查询连跑两遍串行，命中与分值本来就不同；并发时
    各轮看到的是同一时刻的状态（2026-11-27 实测，见设计文档 A.1）。
    """
    from infrastructure.ai.agent import _merge_turn_hits

    turn_queries = [("最近", 1.0), ("上一轮", 0.7), ("再上一轮", 0.5), ("上一轮的思考", 0.8)]
    per_turn_hits = [
        [{"chunk_id": 1, "final_score": 0.30}, {"chunk_id": 2, "final_score": 0.20}],
        [{"chunk_id": 1, "final_score": 0.50}, {"chunk_id": 3, "final_score": 0.90}],
        [{"chunk_id": 2, "final_score": 0.40}],
        [{"chunk_id": 1, "final_score": 0.40}],
    ]

    merged = _merge_turn_hits(turn_queries, per_turn_hits)

    assert set(merged) == {1, 2, 3}
    assert merged[1]["_weighted"] == pytest.approx(0.35), "取加权分最高的一轮：0.5×0.7"
    assert merged[3]["_weighted"] == pytest.approx(0.63), "只被上一轮命中：0.9×0.7"
    assert merged[2]["_weighted"] == pytest.approx(0.20)
    assert merged[2] is per_turn_hits[0][1], "分数相同保留先出现的（更近的那一轮）"


def test_agent_auto_recall_issues_turn_queries_concurrently(monkeypatch: pytest.MonkeyPatch) -> None:
    from domain.memory.memory.consciousness import entity_index
    from domain.memory.memory.recall.unified import facade
    from infrastructure.ai.agent import AIAgent

    seen: list[str] = []
    barrier = threading.Barrier(2, timeout=3)

    def _fake(q: str, *, timeout_seconds: float = 0, **kwargs: Any) -> list[dict]:
        seen.append(q[-5:])
        barrier.wait()
        return [{"chunk_id": 11, "final_score": 0.5, "source": "rule", "text": "规则甲：交付前先核对数字"}]

    monkeypatch.setattr(facade, "unified_recall", _fake)
    monkeypatch.setattr(entity_index, "extract_entities_from_context", lambda text: ["数据拉取"])
    monkeypatch.setattr(
        entity_index, "query_entities_ranked",
        lambda *a, **k: [{"memory_type": "RULE", "snippet": "片段", "_matched_entity": "数据拉取",
                          "memory_id": "77"}],
    )

    agent = object.__new__(AIAgent)  # 只装配这条路径用到的状态
    agent._last_scanned_msg_count = 0
    agent._injected_memory_ids = set()
    agent._prefetched_entities = None
    agent.audit_ctx = None
    agent.session_id = "sess-recall"
    persisted: list[tuple] = []
    agent._append_message = lambda *a, **k: persisted.append(a)  # type: ignore[method-assign]
    agent._sys_tool_call = lambda name, content: (  # type: ignore[method-assign]
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "sys_1", "type": "function", "function": {"name": name, "arguments": "{}"}}]},
        {"role": "tool", "name": name, "tool_call_id": "sys_1", "content": content},
    )

    messages = [
        {"role": "user", "content": "主人让我把本周的数据拉取进展整理成一份文档，包含每天的条数和份数，明天上午开会前发到群里。"},
        {"role": "assistant", "content": "我先逐个核对工作区里的拉取日志，再按日期汇总成表格，然后写成文档发给主人确认格式。"},
    ]
    agent._inject_entity_recall(messages)

    assert sorted(seen) == sorted(["发到群里。", "确认格式。"]), "最近一轮的话 + 上一轮的思考各查一次"
    assert [m["role"] for m in messages[2:]] == ["assistant", "tool"]
    assert "规则甲" in messages[-1]["content"] and messages[-1]["name"] == "entity_recall"
    assert agent._injected_memory_ids == {"77"}
    assert SimpleNamespace(ok=True) and len(persisted) == 2, "面包屑连同配对的 assistant 占位一起落库"
