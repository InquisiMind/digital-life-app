"""注意力分层策略（domain.tool_face_policy）+ tool_more 门口测试。

2026-12-01 zhp 任务5：52 工具全 schema（占 prompt 31%）→ 常驻核心∪
近期高频∪通行证 全 schema，低频授权工具索引块一行 + tool_more 拉定义。
"""

import json

import pytest

from domain import tool_face_policy as tfp


# ── split_attention 纯逻辑 ──────────────────────────────────────────

CORE = {"todo", "rest", "send_message", "tool_more"}


def test_core_intersection_only():
    """核心集与授权面求交：面外核心不出现，面内核心全 schema。"""
    full, index = tfp.split_attention({"todo", "rest", "terminal"}, core=CORE)
    assert full == {"todo", "rest"}
    assert index == {"terminal"}


def test_low_freq_lands_in_index():
    """未用过的授权工具只进索引，不占 schema 面。"""
    full, index = tfp.split_attention(
        CORE | {"terminal", "web_search", "sense_image"}, core=CORE
    )
    assert {"terminal", "web_search", "sense_image"} <= index
    assert not ({"terminal", "web_search", "sense_image"} & full)


def test_recent_usage_promotes_with_recency_order():
    """近 7 天 ≥2 次 → 晋升全 schema；超额按最近一次时间就近封顶。"""
    usage = {
        # 3 次，最近 12-01
        "a_tool": ["2026-11-28T10:00:00", "2026-11-30T10:00:00", "2026-12-01T10:00:00"],
        # 2 次，最近 11-29（更旧）
        "b_tool": ["2026-11-27T10:00:00", "2026-11-29T10:00:00"],
        # 1 次，不够晋升
        "c_tool": ["2026-12-01T09:00:00"],
        # 2 次但超出窗口（now=12-01，窗口从 11-24 起）
        "d_tool": ["2026-11-20T10:00:00", "2026-11-21T10:00:00"],
    }
    now = tfp.datetime(2026, 12, 1, 12, 0, 0)
    face = CORE | {"a_tool", "b_tool", "c_tool", "d_tool"}
    full, index = tfp.split_attention(face, usage=usage, core=CORE, now=now)
    assert {"a_tool", "b_tool"} <= full
    assert {"c_tool", "d_tool"} <= index


def test_dynamic_cap():
    """高频超过 DYNAMIC_MAX 时按最近使用截断，不无限膨胀。"""
    now = tfp.datetime(2026, 12, 1, 12, 0, 0)
    usage = {
        f"t{i:02d}": [f"2026-11-30T{i:02d}:00:00", f"2026-11-30T{i:02d}:30:00"]
        for i in range(tfp.DYNAMIC_MAX + 4)
    }
    face = CORE | set(usage)
    full, index = tfp.split_attention(face, usage=usage, core=CORE, now=now)
    dynamic = full - CORE
    assert len(dynamic) == tfp.DYNAMIC_MAX
    assert set(usage) - CORE - dynamic <= index


def test_granted_pool_always_full_schema():
    """通行证池（tool_more/场景/预览授予）无条件全 schema——注意力面只增不减。"""
    full, index = tfp.split_attention(
        CORE | {"terminal", "spawn_thing"}, core=CORE, granted={"terminal", "spawn_thing"}
    )
    assert {"terminal", "spawn_thing"} <= full
    assert not ({"terminal", "spawn_thing"} & index)


def test_empty_face():
    """空授权面（服务型零工具）返回空集，不炸。"""
    assert tfp.split_attention(set(), core=CORE) == (set(), set())


# ── usage 账本 IO ───────────────────────────────────────────────────

def test_usage_roundtrip_and_corrupt_tolerance(tmp_path):
    assert tfp.load_usage(tmp_path) == {}
    tfp.note_usage(tmp_path, "terminal")
    tfp.note_usage(tmp_path, "terminal")
    tfp.note_usage(tmp_path, "web_search")
    usage = tfp.load_usage(tmp_path)
    assert len(usage["terminal"]) == 2 and len(usage["web_search"]) == 1
    # 坏档降级为空账——面退回纯核心，不阻断唤醒
    (tmp_path / "tool_usage.json").write_text("{broken", encoding="utf-8")
    assert tfp.load_usage(tmp_path) == {}


def test_usage_capped_per_tool(tmp_path):
    for _ in range(tfp._USAGE_KEEP + 10):
        tfp.note_usage(tmp_path, "terminal")
    assert len(tfp.load_usage(tmp_path)["terminal"]) == tfp._USAGE_KEEP


# ── tool_more 门口（interfaces.tools.tool_more_tools）────────────────

@pytest.fixture()
def fresh_registry(monkeypatch):
    """单例注册器换假工具面（terminal=授权面内低频，secret=面外）。"""
    from types import SimpleNamespace

    from interfaces.tools import registry as r  # 包属性=单例实例
    import interfaces.tools.tool_more_tools as tmm

    fake = {}
    for name, desc in (
        ("terminal", "执行命令行命令，返回 stdout"),
        ("web_search", "联网搜索资料"),
        ("secret_tool", "不该被门口拉进来的工具"),
    ):
        fake[name] = SimpleNamespace(
            schema={"name": name, "description": desc, "parameters": {"type": "object", "properties": {}}},
            description=desc,
            schema_visible=True,
            metadata={},
            toolset="system",
        )
    monkeypatch.setattr(r, "_tools", fake)
    # 授权面 = {terminal, web_search}（secret_tool 被白名单挡在面外）
    monkeypatch.setattr(tmm, "_authorized_face", lambda: {"terminal", "web_search"})
    # 通行证授予落内存账，方便断言（patch 全局函数，本测试内无其他授予方）
    grants: set[str] = set()
    import domain.tool_visibility as tv_mod

    monkeypatch.setattr(tv_mod, "grant_wake", lambda rid, tools, *, source: grants.update(tools))
    return r, grants, tmm


def test_tool_more_grants_and_returns_schema(fresh_registry):
    _r, _grants, tmm = fresh_registry
    r_resolve = tmm._resolve_queries(["term"], face={"terminal", "web_search"})
    assert r_resolve["granted"] == ["terminal"]
    assert not r_resolve["unknown"] and not r_resolve["ambiguous"]


def test_tool_more_rejects_out_of_face(fresh_registry):
    _r, _grants, tmm = fresh_registry
    r_resolve = tmm._resolve_queries(["secret_tool"], face={"terminal", "web_search"})
    assert r_resolve["unauthorized"] == ["secret_tool"]
    assert not r_resolve["granted"]


def test_tool_more_ambiguous_and_unknown(fresh_registry):
    _r, _grants, tmm = fresh_registry
    # "secret" 子串命中 secret_tool+secret_tool2 双命中 → ambiguous
    from types import SimpleNamespace

    r = _r
    r._tools["secret_tool2"] = SimpleNamespace(
        schema={"name": "secret_tool2", "description": "另一个面外工具"},
        description="另一个面外工具", schema_visible=True, metadata={}, toolset="system",
    )
    r_resolve = tmm._resolve_queries(["secret", "nope"], face={"terminal", "web_search"})
    assert set(r_resolve["ambiguous"]["secret"]) == {"secret_tool", "secret_tool2"}
    assert r_resolve["unknown"] == ["nope"]


# ── 索引块渲染（agent 侧纯文本）─────────────────────────────────────

def test_tool_index_block_shape(fresh_registry):
    r, _grants, _tmm = fresh_registry
    from infrastructure.ai.agent import AIAgent

    agent = AIAgent.__new__(AIAgent)
    block = agent._tool_index_block({"terminal", "web_search"})
    assert block.startswith("## 我的更多工具")
    assert "- terminal — 执行命令行命令" in block
    assert "- web_search — 联网搜索资料" in block
    assert "tool_more" in block
    # 空索引不产块
    assert agent._tool_index_block(set()) == ""


def test_tool_index_injection_once_and_shape(fresh_registry):
    """索引块是独立的系统工具对，贴进内存消息尾部；同醒一次；不碰任何 user 消息。

    2026-12-26 位置更正：旧实现拼进 payload 里「system 之后第一条 user」——那条
    是位置恒定的开场白（前缀缓存顶部），且 payload 是副本，第二条调用起块就没了。"""
    _r, _grants, _tmm = fresh_registry
    from infrastructure.ai.agent import AIAgent

    agent = AIAgent.__new__(AIAgent)
    agent._sys_tool_counter = 0
    agent._payload_index = {"terminal"}
    agent._tool_index_shown = False
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "开场白"},
        {"role": "user", "content": "事件"},
    ]
    before = [dict(m) for m in messages]
    agent._attach_tool_index(messages)
    assert messages[:3] == before                      # 开场白/事件一字不动
    assistant_msg, tool_msg = messages[3], messages[4]
    assert assistant_msg["role"] == "assistant" and tool_msg["role"] == "tool"
    assert tool_msg["tool_call_id"].startswith("sys_")
    assert assistant_msg["tool_calls"][0]["id"] == tool_msg["tool_call_id"]
    assert "## 我的更多工具" in tool_msg["content"]
    # 第二条调用不再注入：相对前一条是纯追加
    agent._attach_tool_index(messages)
    assert len(messages) == 5
    # 空索引不产块
    agent3 = AIAgent.__new__(AIAgent)
    agent3._sys_tool_counter = 0
    agent3._payload_index = set()
    agent3._tool_index_shown = False
    msgs3 = [{"role": "user", "content": "事件"}]
    agent3._attach_tool_index(msgs3)
    assert len(msgs3) == 1