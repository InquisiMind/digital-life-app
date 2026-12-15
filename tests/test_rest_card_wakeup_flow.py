"""rest 睡前提示卡闸走真实唤醒链路的回归（2026-12-12 zhp：按「模型可见上下文里
有没有卡」决定弹不弹卡）。

链路：AIAgent.run_conversation → _chat（三层压缩 + 清洗 + 发布模型可见上下文）
→ 假 LLM 回一个 rest 调用 → registry.dispatch → _handle_rest 读上下文做判断。

守两件事：
  1. 发布的是**压缩之后**的形态——卡还在最近 N 条工具结果里 → 直接睡；被压成
     {CMP} 指针（模型已看不到）→ 重新弹卡。
  2. 发布口和分派口用同一个 session_id，rest 在同一次唤醒里读得到。
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest


def _card() -> str:
    """一张接近真实长度的卡（整条结果要超过"短结果不压"的豁免线 100 字，
    否则它永远留在上下文里，测不到"被压掉"）。"""
    from interfaces.tools.action_tools import PRE_REST_CARD_HEAD

    return (
        PRE_REST_CARD_HEAD
        + "\n\n📋 待办：1 in_progress · 2 planned"
        + "\n  · #12 in_progress「把周报初稿发群里」"
        + "\n🔗 项目：官网改版（3 天没推进）"
        + "\n⏰ 8 小时内闹钟：#42 09:00（晨会提醒）"
    )


def _tool_pair(tid: str, name: str, content: str) -> list[dict]:
    """一对真实的（assistant 调用 + tool 结果）。"""
    return [
        {"role": "assistant", "content": "",
         "tool_calls": [{"id": tid, "type": "function",
                         "function": {"name": name, "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": tid, "name": name, "content": content},
    ]


def _history_with_card(*, newer_tool_rows: int) -> list[dict]:
    """历史里有一张 rest 预览卡，后面跟着 N 条别的工具结果（都超压缩阈值）。"""
    rows: list[dict] = [{"role": "user", "content": "在吗"}]
    rows += _tool_pair("call_0001", "rest", json.dumps(
        {"preview": True, "pre_rest_card": _card()}, ensure_ascii=False))
    for i in range(newer_tool_rows):
        rows += _tool_pair(f"call_1{i:03d}", "todo", "x" * 300)
    rows.append({"role": "assistant", "content": "好的"})
    return rows


def _llm_says(message: dict) -> dict:
    return {"choices": [{"message": message}]}


def _llm_calls_rest(tid: str = "call_9001", arguments: str = "{}") -> dict:
    return _llm_says({
        "role": "assistant", "content": "",
        "tool_calls": [{"id": tid, "type": "function",
                        "function": {"name": "rest", "arguments": arguments}}],
    })


def _llm_says_text() -> dict:
    return _llm_says({"role": "assistant", "content": "完成"})


class _FakeResp:
    def __init__(self, payload: dict):
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._payload


@pytest.fixture
def wake_loop(tmp_path, monkeypatch):
    """真实 AIAgent + 真实 _chat/压缩/分派；网络、落库、后台小进程换成桩。

    返回 .run(历史) → 唤醒结果；.replies = 假 LLM 依次要回的响应（用完回纯文本）；
    .seen["ctx"] = rest 工具做判断那一刻手里的上下文。
    """
    import httpx

    from domain.lifecycle import runtime_context as rc
    from infrastructure.ai.agent import AIAgent
    from interfaces.tools import action_tools as at

    monkeypatch.setenv("DIGITAL_LIFE_LLM_STREAM", "0")   # 非流式：桩只回普通 JSON
    monkeypatch.setenv("DIGITAL_LIFE_TOOL_HISTORY_DEPTH", "10")
    monkeypatch.setenv("DIGITAL_LIFE_TOOL_MID_DEPTH", "20")
    monkeypatch.setenv("DIGITAL_LIFE_TOOL_COMPACT_MIN_CHARS", "100")
    # 不带实例身份跑：工具用量/生成中标记/执行过程观测都按"无实例"跳过，
    # 不往仓库 apps/ 下留测试目录。
    monkeypatch.setattr("infrastructure.config.get_app_instance_id", lambda instance_id=None: "")
    monkeypatch.setattr("domain.lifecycle.alarms.list_pending_alarms", lambda *a, **k: [])
    monkeypatch.setattr("domain.lifecycle.alarms.set_alarm", lambda *a, **k: None)
    monkeypatch.setattr("domain.lifecycle.affairs.runtime.update_affair", lambda *a, **k: None)
    monkeypatch.setattr("domain.lifecycle.affairs.runtime.set_wait_intent", lambda *a, **k: None)
    monkeypatch.setattr("domain.lifecycle.runtime_context.get_current_affair", lambda: None)
    # 模型回纯文本那一轮循环会去事件库取 due 事件/查未消费库存——无实例身份时
    # 会落到仓库 apps/data/ 下建库，这里拦掉。
    monkeypatch.setattr("domain.lifecycle.events.pop_due_events", lambda *a, **k: [])
    monkeypatch.setattr("domain.lifecycle.events.list_unconsumed_backlog", lambda *a, **k: [])
    monkeypatch.setattr("domain.lifecycle.events.emit_event", lambda *a, **k: None)
    monkeypatch.setattr(at, "_build_pre_rest_card", _card)
    monkeypatch.setattr("domain.tool_visibility.grant_wake", lambda *a, **k: None)
    monkeypatch.setattr("domain.tool_visibility.revoke", lambda *a, **k: None)
    monkeypatch.setattr(
        "domain.memory.memory.recall.unified.features_lane.spawn_query_features_if_enabled",
        lambda *a, **k: None,
    )

    seen: dict = {}
    _orig_get = rc.get_model_context

    def _spy(session_id: str):
        ctx = _orig_get(session_id)
        seen.setdefault("ctx", ctx)
        return ctx

    monkeypatch.setattr(rc, "get_model_context", _spy)

    replies: list[dict] = []

    class _FakeClient:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, headers=None, json=None):
            return _FakeResp(replies.pop(0) if replies else _llm_says_text())

    monkeypatch.setattr(httpx, "Client", _FakeClient)

    ag = AIAgent(
        model="test-model",
        base_url="http://127.0.0.1:9/v1",
        api_key="k",
        logs_dir=tmp_path / "sessions",
    )
    ag.session_db = None
    ag.audit_ctx = None
    ag.max_iterations = 4
    ag._inject_signalled_events = lambda m: False
    ag._inject_due_db_events = lambda m: False
    ag._inject_entity_recall = lambda m: None
    ag._prune_orphan_recalls = lambda m: None
    ag._append_message = lambda *a, **k: None
    ag._write_log = lambda *a, **k: None
    ag._dump_llm_input = lambda *a, **k: None
    ag._dump_llm_payload = lambda *a, **k: None
    ag._record_token_usage = lambda *a, **k: None
    ag._note_tool_usage = lambda *a, **k: None
    ag._spawn_refiner_if_needed = lambda *a, **k: None
    ag._has_uninjected_signalled_events = lambda: False

    token = rc.set_model_context("", ())
    try:
        yield SimpleNamespace(
            run=lambda history: ag.run_conversation(
                "在吗", conversation_history=history, task_id="s-e2e"),
            replies=replies,
            seen=seen,
        )
    finally:
        rc.reset_model_context(token)


def _rest_result(out: dict) -> dict:
    assert [c["name"] for c in out["tool_calls"]] == ["rest"], out["tool_calls"]
    return json.loads(out["tool_calls"][0]["result"])


def _rest_rows(ctx) -> list[dict]:
    return [m for m in ctx or [] if m.get("role") == "tool" and m.get("name") == "rest"]


def test_card_still_in_context_rest_sleeps_directly(wake_loop):
    """卡还在模型的上下文里（没被压缩）→ rest 直接睡，不再弹卡、不多一轮。"""
    wake_loop.replies.append(_llm_calls_rest())

    out = wake_loop.run(_history_with_card(newer_tool_rows=3))

    rest = _rest_result(out)
    assert rest.get("__l4_block__") is True
    assert rest.get("silent") is True
    assert "preview" not in rest
    assert "pre_rest_card" not in rest
    assert out["status"] == "blocked"
    # 判断依据确实是"上下文里那张没被压缩的卡"
    rows = _rest_rows(wake_loop.seen["ctx"])
    assert len(rows) == 1 and _card().splitlines()[0] in rows[0]["content"]


def test_card_compacted_away_rest_reprompts(wake_loop):
    """卡已被压成 {CMP} 指针（模型看不到了）→ rest 必须重新弹卡。"""
    # 第二轮：模型看完卡，显式确认休息（这一轮唤醒到此结束）
    wake_loop.replies += [
        _llm_calls_rest(),
        _llm_calls_rest(tid="call_9002", arguments='{"confirm": true}'),
    ]

    out = wake_loop.run(_history_with_card(newer_tool_rows=11))

    assert [c["name"] for c in out["tool_calls"]] == ["rest", "rest"]
    rest = json.loads(out["tool_calls"][0]["result"])
    assert rest.get("preview") is True
    assert rest["pre_rest_card"] == _card()
    assert json.loads(out["tool_calls"][1]["result"]).get("__l4_block__") is True
    # 前提成立：rest 手里的上下文里，那张卡确实只剩指针
    rows = _rest_rows(wake_loop.seen["ctx"])
    assert len(rows) == 1
    assert rows[0]["content"].startswith("{CMP} name=rest")
    assert _card().splitlines()[0] not in rows[0]["content"]
