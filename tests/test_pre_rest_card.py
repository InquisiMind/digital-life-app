"""_build_pre_rest_card 睡前提示卡回归测试。

设计原则（见 helper docstring）：
- 不强制 rest 前必做某事，只透明呈现该处理的事
- 覆盖三类容易睡一觉就忘的：todo / 项目 / insight / 闹钟
- 失败时返回空串，绝不阻断 rest 流程
"""
from __future__ import annotations

import json

import pytest


@pytest.fixture
def isolated_instance(tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch):
    """给 helper 一个隔离的实例上下文，避免污染真实 zero。"""
    from infrastructure.config import set_current_instance_id, reset_current_instance_id
    iid = "test-pre-rest-card-iid"
    token = set_current_instance_id(iid)
    yield iid
    reset_current_instance_id(token)


def test_returns_empty_string_when_nothing_to_report(isolated_instance, monkeypatch):
    """所有数据源为空时返回空串（绝不出错，不污染 rest 返回）。"""
    # stub 掉所有数据源都返回空
    monkeypatch.setattr(
        "domain.todos.crud.list_tasks", lambda **kw: [], raising=False
    )
    monkeypatch.setattr(
        "domain.project.loader.load_all_projects", lambda: {}, raising=False
    )
    monkeypatch.setattr(
        "domain.memory.memory.consciousness.runtime.read_insights", lambda **kw: "", raising=False
    )
    monkeypatch.setattr(
        "domain.lifecycle.alarms.list_pending_alarms", lambda *a, **kw: [], raising=False
    )

    from interfaces.tools.action_tools import _build_pre_rest_card
    out = _build_pre_rest_card()
    assert out == ""


def test_card_contains_in_progress_and_planned_count(isolated_instance, monkeypatch):
    """提示卡含 'N in_progress · M planned' 概要。"""
    # 模拟 2 个 in_progress + 3 个 planned
    def fake_list_tasks(status_filter=None, **kw):
        if status_filter == "in_progress":
            return [
                {"id": 1, "title": "任务1", "deadline": ""},
                {"id": 2, "title": "任务2", "deadline": ""},
            ]
        if status_filter == "planned":
            return [{"id": 3, "title": "p1"}, {"id": 4, "title": "p2"}, {"id": 5, "title": "p3"}]
        return []
    monkeypatch.setattr("domain.todos.crud.list_tasks", fake_list_tasks, raising=False)
    monkeypatch.setattr(
        "domain.project.loader.load_all_projects", lambda: {}, raising=False
    )
    monkeypatch.setattr(
        "domain.memory.memory.consciousness.runtime.read_insights", lambda **kw: "", raising=False
    )
    monkeypatch.setattr(
        "domain.lifecycle.alarms.list_pending_alarms", lambda *a, **kw: [], raising=False
    )

    from interfaces.tools.action_tools import _build_pre_rest_card
    out = _build_pre_rest_card()
    assert "📋 待办" in out
    assert "2 in_progress" in out
    assert "3 planned" in out


def test_card_flags_overdue_in_progress(isolated_instance, monkeypatch):
    """deadline < now 的 in_progress 必须被 ⚠️ 标红 + 列出。"""
    from datetime import datetime, timedelta, timezone
    past_iso = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()

    def fake_list_tasks(status_filter=None, **kw):
        if status_filter == "in_progress":
            return [
                {"id": 999, "title": "过期任务", "deadline": past_iso},
            ]
        return []
    monkeypatch.setattr("domain.todos.crud.list_tasks", fake_list_tasks, raising=False)
    monkeypatch.setattr(
        "domain.project.loader.load_all_projects", lambda: {}, raising=False
    )
    monkeypatch.setattr(
        "domain.memory.memory.consciousness.runtime.read_insights", lambda **kw: "", raising=False
    )
    monkeypatch.setattr(
        "domain.lifecycle.alarms.list_pending_alarms", lambda *a, **kw: [], raising=False
    )

    from interfaces.tools.action_tools import _build_pre_rest_card
    out = _build_pre_rest_card()
    assert "⚠️" in out, "过期 in_progress 必须用 ⚠️ 标记"
    assert "#999" in out, "过期 task id 必须出现在卡片里"
    assert "过期任务" in out  # title


def test_card_contains_insight_count(isolated_instance, monkeypatch):
    """今日有 idea / doubt 类 insight 时，提示固化成 todo 避免丢失。"""
    monkeypatch.setattr(
        "domain.todos.crud.list_tasks", lambda **kw: [], raising=False
    )
    monkeypatch.setattr(
        "domain.project.loader.load_all_projects", lambda: {}, raising=False
    )
    monkeypatch.setattr(
        "domain.memory.memory.consciousness.runtime.read_insights",
        lambda **kw: (
            "- [idea] 2026-07-13T10:00:00+08:00 想法1\n"
            "- [doubt] 2026-07-13T11:00:00+08:00 疑问1\n"
            "- [warning] 2026-07-13T12:00:00+08:00 警告1\n"
        ),
        raising=False,
    )
    monkeypatch.setattr(
        "domain.lifecycle.alarms.list_pending_alarms", lambda *a, **kw: [], raising=False
    )

    from interfaces.tools.action_tools import _build_pre_rest_card
    out = _build_pre_rest_card()
    assert "💡 今日灵感碎片：3 条" in out
    assert "idea=1" in out
    assert "doubt=1" in out
    assert "warning=1" in out
    assert "todo create" in out or "task_note" in out  # 提示怎么记录


def test_card_lists_upcoming_alarms(isolated_instance, monkeypatch):
    """未来 8h 内的闹钟列出，避免冲突。"""
    from datetime import datetime, timedelta, timezone
    soon_iso = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    far_iso = (datetime.now(timezone.utc) + timedelta(hours=20)).isoformat()

    monkeypatch.setattr(
        "domain.todos.crud.list_tasks", lambda **kw: [], raising=False
    )
    monkeypatch.setattr(
        "domain.project.loader.load_all_projects", lambda: {}, raising=False
    )
    monkeypatch.setattr(
        "domain.memory.memory.consciousness.runtime.read_insights", lambda **kw: "", raising=False
    )

    call_count = {"n": 0}

    def fake_list_alarms(kind=None):
        call_count["n"] += 1
        if kind == "timer":
            return [{"id": 42, "fire_at": soon_iso, "payload_json": ""}]
        if kind == "routine":
            return [{"id": 100, "fire_at": far_iso, "payload_json": ""}]
        return []
    monkeypatch.setattr(
        "domain.lifecycle.alarms.list_pending_alarms", fake_list_alarms, raising=False
    )

    from interfaces.tools.action_tools import _build_pre_rest_card
    out = _build_pre_rest_card()
    assert "⏰" in out
    assert "#42" in out, "8h 内的 timer 应该列出"
    assert "#100" not in out, "20h 后的闹钟不应出现在卡里"


def test_card_never_raises_when_data_source_fails(isolated_instance, monkeypatch):
    """数据源抛异常时 helper 必须不崩、返回空（绝不让 rest 因提示卡挂掉）。"""
    def boom(*a, **kw):
        raise RuntimeError("simulated DB down")
    monkeypatch.setattr("domain.todos.crud.list_tasks", boom, raising=False)
    monkeypatch.setattr(
        "domain.project.loader.load_all_projects", boom, raising=False
    )
    monkeypatch.setattr(
        "domain.memory.memory.consciousness.runtime.read_insights", boom, raising=False
    )
    monkeypatch.setattr(
        "domain.lifecycle.alarms.list_pending_alarms", boom, raising=False
    )

    from interfaces.tools.action_tools import _build_pre_rest_card
    out = _build_pre_rest_card()
    assert isinstance(out, str)
    # 各数据源都炸了 → 静默返回空（不污染 rest 返回）


def test_card_header_always_starts_with_moon_emoji_when_nonempty(isolated_instance, monkeypatch):
    """非空时的卡头部有 🌙 月亮 + 「睡前提示卡」标志，让模型一眼识别。"""
    monkeypatch.setattr(
        "domain.todos.crud.list_tasks",
        lambda status_filter=None, **kw: [{"id": 1, "title": "x", "deadline": ""}] if status_filter == "in_progress" else [],
        raising=False,
    )
    monkeypatch.setattr(
        "domain.project.loader.load_all_projects", lambda: {}, raising=False
    )
    monkeypatch.setattr(
        "domain.memory.memory.consciousness.runtime.read_insights", lambda **kw: "", raising=False
    )
    monkeypatch.setattr(
        "domain.lifecycle.alarms.list_pending_alarms", lambda *a, **kw: [], raising=False
    )

    from interfaces.tools.action_tools import PRE_REST_CARD_HEAD, _build_pre_rest_card
    out = _build_pre_rest_card()
    assert "🌙 睡前提示卡" in out
    # 闸靠这一行标题在模型上下文里认卡——建卡用的标题必须就是闸找的那一行
    assert out.startswith(PRE_REST_CARD_HEAD)


# ── 提示卡闸语义（2026-12-12 zhp：按「模型可见上下文里有没有卡」判定）─────────
# 旧闸按 session 记"弹过没有"（每次唤醒重置）：频繁对话里每次唤醒都要多跑一轮
# + 重发一整张卡；更早的"一个 session 只弹一次"则会在卡被压缩掉之后照样放行
# ——模型没看到卡就睡了。新判据 = agent._chat 发布的压缩后上下文
# （runtime_context.get_model_context）里还有没有提示卡。


def _card() -> str:
    from interfaces.tools.action_tools import PRE_REST_CARD_HEAD

    return PRE_REST_CARD_HEAD + "\n\n📋 待办：1 in_progress"


def _preview_json() -> str:
    """rest 预览结果的落库形态（与 handler 返回的字符串同形）。"""
    return json.dumps({"preview": True, "pre_rest_card": _card()}, ensure_ascii=False)


def _tool_row(content: str, *, name: str = "rest", tid: str = "call_1") -> dict:
    return {"role": "tool", "tool_call_id": tid, "name": name, "content": content}


def _pointer(content: str, *, name: str = "rest", tid: str = "call_1") -> str:
    """把一条结果压成 agent 真实的 {CMP} 指针形态。"""
    from infrastructure.ai.tool_compaction import render_tool_pointer

    return render_tool_pointer(name, content, tid)


@pytest.fixture
def model_ctx(monkeypatch):
    """隔离模型可见上下文（ContextVar）+ 固定提示卡正文；结束复位。"""
    from domain.lifecycle import runtime_context as rc
    from interfaces.tools import action_tools as at

    token = rc.set_model_context("", ())
    monkeypatch.setattr(at, "_build_pre_rest_card", _card)
    yield rc
    rc.reset_model_context(token)


@pytest.fixture
def rest_env(monkeypatch, model_ctx):
    """rest handler 的外围依赖全部打桩：不碰真实闹钟/事务库。"""
    monkeypatch.setattr("domain.lifecycle.alarms.list_pending_alarms", lambda *a, **k: [])
    monkeypatch.setattr("domain.lifecycle.alarms.set_alarm", lambda *a, **k: None)
    monkeypatch.setattr("domain.lifecycle.affairs.runtime.update_affair", lambda *a, **k: None)
    monkeypatch.setattr("domain.lifecycle.affairs.runtime.set_wait_intent", lambda *a, **k: None)
    monkeypatch.setattr("domain.lifecycle.runtime_context.get_current_affair", lambda: None)
    return model_ctx


# …… 判定函数本身


def test_gate_shows_card_when_context_unavailable(model_ctx):
    """拿不到模型上下文（不是从唤醒循环分派来的）→ 一律弹卡。"""
    from interfaces.tools.action_tools import _should_show_pre_rest_card

    assert _should_show_pre_rest_card({}, session_id="s-none") is True


def test_gate_shows_card_when_context_has_no_card(model_ctx):
    from interfaces.tools.action_tools import _should_show_pre_rest_card

    model_ctx.set_model_context("s1", [
        {"role": "user", "content": "在吗"},
        _tool_row("ok", name="todo", tid="call_7"),
    ])
    assert _should_show_pre_rest_card({}, session_id="s1") is True


def test_gate_direct_sleep_while_card_live_in_context(model_ctx):
    from interfaces.tools.action_tools import _should_show_pre_rest_card

    model_ctx.set_model_context("s1", [_tool_row(_preview_json())])
    assert _should_show_pre_rest_card({}, session_id="s1") is False


def test_gate_reprompts_when_card_is_compacted_to_pointer(model_ctx):
    """回归核心：卡被压成 {CMP} 指针（模型已看不到）→ 必须重新弹卡。"""
    from interfaces.tools.action_tools import _should_show_pre_rest_card

    pointer = _pointer(_preview_json())
    assert _card().splitlines()[0] not in pointer      # 前提：指针里确实没有卡文
    model_ctx.set_model_context("s1", [_tool_row(pointer)])
    assert _should_show_pre_rest_card({}, session_id="s1") is True


def test_gate_other_session_context_is_ignored(model_ctx):
    """别的会话的上下文不能拿来放行本会话。"""
    from interfaces.tools.action_tools import _should_show_pre_rest_card

    model_ctx.set_model_context("s1", [_tool_row(_preview_json())])
    assert _should_show_pre_rest_card({}, session_id="s2") is True
    assert _should_show_pre_rest_card({}, session_id="") is True


def test_gate_confirm_always_skips_card(model_ctx):
    from interfaces.tools.action_tools import _should_show_pre_rest_card

    assert _should_show_pre_rest_card({"confirm": True}, session_id="nobody") is False
    model_ctx.set_model_context("s1", [_tool_row(_preview_json())])
    assert _should_show_pre_rest_card({"confirm": True}, session_id="s1") is False


# …… rest 工具行为


def test_rest_previews_once_then_sleeps_while_card_in_context(rest_env):
    """同一次苏醒内：首调弹卡；卡还在模型上下文里时再调直接睡，不再弹。"""
    from interfaces.tools.action_tools import _BLOCK_SENTINEL, _handle_rest

    first = json.loads(_handle_rest({}, session_id="s1"))
    assert first["preview"] is True
    assert first["pre_rest_card"] == _card()

    # 模型看到了上面这条预览——这就是它决定再调 rest 时手里的上下文
    rest_env.set_model_context("s1", [
        {"role": "user", "content": "在吗"},
        _tool_row(json.dumps(first, ensure_ascii=False)),
    ])
    second = json.loads(_handle_rest({}, session_id="s1"))
    assert second.get(_BLOCK_SENTINEL) is True
    assert second.get("silent") is True
    assert "preview" not in second
    assert "pre_rest_card" not in second


def test_rest_reprompts_after_card_is_compacted_away(rest_env):
    """回归核心：上次弹的卡已被压缩（模型看不到了）→ 这次 rest 重新弹卡。"""
    from interfaces.tools.action_tools import _handle_rest

    rest_env.set_model_context("s1", [
        {"role": "user", "content": "在吗"},
        _tool_row(_pointer(_preview_json())),
    ])
    out = json.loads(_handle_rest({}, session_id="s1"))
    assert out.get("preview") is True
    assert out["pre_rest_card"] == _card()


def test_rest_empty_card_preview_does_not_loop(rest_env, monkeypatch):
    """卡为空（没事可报）时预览结果里没有卡文——靠"这是 rest 预览"兜住，
    否则空卡会无限预览、模型永远睡不下去。"""
    from interfaces.tools import action_tools as at
    from interfaces.tools.action_tools import _BLOCK_SENTINEL, _handle_rest

    monkeypatch.setattr(at, "_build_pre_rest_card", lambda: "")
    first = json.loads(_handle_rest({}, session_id="s1"))
    assert first["preview"] is True
    assert first.get("pre_rest_card") is None

    rest_env.set_model_context("s1", [_tool_row(json.dumps(first, ensure_ascii=False))])
    second = json.loads(_handle_rest({}, session_id="s1"))
    assert second.get(_BLOCK_SENTINEL) is True, "空卡预览之后必须放行真睡"


def test_rest_counts_recalled_card_as_seen(rest_env):
    """模型主动 recall_tool_result 取回过提示卡原文 = 看得到，不重复弹。"""
    from interfaces.tools.action_tools import _BLOCK_SENTINEL, _handle_rest

    rest_env.set_model_context("s1", [
        _tool_row(_preview_json(), name="recall_tool_result", tid="call_9"),
    ])
    out = json.loads(_handle_rest({}, session_id="s1"))
    assert out.get(_BLOCK_SENTINEL) is True


def test_rest_confirm_skips_card_without_context(rest_env):
    from interfaces.tools.action_tools import _BLOCK_SENTINEL, _handle_rest

    out = json.loads(_handle_rest({"confirm": True}, session_id="nobody"))
    assert out.get(_BLOCK_SENTINEL) is True


def test_rest_real_sleep_results_carry_no_card(rest_env, monkeypatch):
    """真睡的返回不再带卡：模型睡下那一刻看不到这份返回，带着只占历史
    （真机主实例存量 2989 条、每条约 800 字）。"""
    from interfaces.tools.action_tools import _BLOCK_SENTINEL, _handle_rest

    cases = {
        "静眠": {"confirm": True},
        "新建闹钟": {"until": "2099-01-01T09:00:00+08:00", "confirm": True},
    }
    for label, args in cases.items():
        raw = _handle_rest(args, session_id="s1")
        data = json.loads(raw)
        assert data.get(_BLOCK_SENTINEL) is True, label
        assert "pre_rest_card" not in data, label
        assert "pre_rest_card" not in raw and _card().splitlines()[0] not in raw, label

    # 复用闹钟路径
    monkeypatch.setattr(
        "domain.lifecycle.alarms.list_pending_alarms",
        lambda *a, **k: [{"id": 171, "fire_at": "2099-01-01T09:00:00+08:00", "payload_json": "{}"}],
    )
    raw = _handle_rest({"reuse": 171, "confirm": True}, session_id="s1")
    data = json.loads(raw)
    assert data.get(_BLOCK_SENTINEL) is True
    assert data.get("reused_alarm_id") == 171
    assert "pre_rest_card" not in data


def test_reuse_rest_result_carries_affair_id(rest_env, monkeypatch):
    """复用闹钟路径的返回体必须带 affair_id（revoke_rest 依赖契约）。

    2026-12-28 诊断实锤：reuse 路径此前缺这把钥匙，rest 被撤销时
    revoke_rest 的 BLOCKED→RUNNING 回滚被跳过（agent._revoke_rest_and_resume
    靠 data.get("affair_id") 找事务；路径 B 的返回体一直带着它）。"""
    from interfaces.tools.action_tools import _BLOCK_SENTINEL, _handle_rest

    monkeypatch.setattr(
        "domain.lifecycle.alarms.list_pending_alarms",
        lambda *a, **k: [{"id": 171, "fire_at": "2099-01-01T09:00:00+08:00", "payload_json": "{}"}],
    )
    monkeypatch.setattr(
        "domain.lifecycle.runtime_context.get_current_affair", lambda: "affair-x")
    raw = _handle_rest({"reuse": 171, "confirm": True}, session_id="s1")
    data = json.loads(raw)
    assert data.get(_BLOCK_SENTINEL) is True
    assert data.get("reused_alarm_id") == 171
    assert data.get("affair_id") == "affair-x"
