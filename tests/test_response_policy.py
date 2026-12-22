"""响应策略读取（spec 008 工具节点抢占）：response_policy.preempt_kinds + tool_yield。

钉住的事：
- 「有人叫」清单（preempt_kinds）原行为不变——只是实现搬了家；
- tool_yield 段缺省即启用、越界/类型错回缺省且永不抛；
- 生效条件 = 开关打开且清单非空。
"""
import logging

import pytest

from domain.lifecycle.response_policy import (
    DEFAULT_GRACE_S,
    DEFAULT_MAX_BACKGROUND,
    DEFAULT_MAX_RUNTIME_S,
    DEFAULT_MAX_YIELDS,
    DEFAULT_NO_GRACE_AFTER_S,
    ToolYieldPolicy,
    build_tool_yield_policy,
    load_preempt_kinds,
    load_tool_yield_policy,
)

IID = "t-response-policy"


def _write_app(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def project_root(tmp_path, monkeypatch):
    monkeypatch.setattr("infrastructure.config.get_project_root", lambda: tmp_path)
    monkeypatch.setattr(
        "infrastructure.persistence.services_registry.resolve_service_def", lambda _id: None,
    )
    return tmp_path


# ── 纯函数：校验与缺省 ────────────────────────────────────────────────


class TestBuildPolicy:
    def test_defaults_when_section_missing(self):
        policy = build_tool_yield_policy(("message",), {})
        assert policy == ToolYieldPolicy(kinds=("message",))
        assert policy.active is True
        assert (policy.grace_s, policy.max_runtime_s) == (DEFAULT_GRACE_S, DEFAULT_MAX_RUNTIME_S)
        assert (policy.max_yields, policy.max_background) == (DEFAULT_MAX_YIELDS, DEFAULT_MAX_BACKGROUND)

    def test_grace_defaults_pinned(self):
        """zhp 2026-12-21：宽限 3→1 秒；同日再定「时效性最重要」——免宽限线缺省
        0，一叫就让，刚起步的也不例外。"""
        assert DEFAULT_GRACE_S == 1.0
        assert DEFAULT_NO_GRACE_AFTER_S == 0.0
        policy = build_tool_yield_policy(("message",), {})
        assert (policy.grace_s, policy.no_grace_after_s) == (1.0, 0.0)

    def test_valid_values_applied(self):
        policy = build_tool_yield_policy(("message",), {
            "enabled": True, "grace_s": 2, "no_grace_after_s": 3,
            "max_runtime_s": 600,
            "max_yields": 5, "max_background": 2,
        })
        assert policy == ToolYieldPolicy(
            kinds=("message",), enabled=True, grace_s=2.0, no_grace_after_s=3.0,
            max_runtime_s=600.0, max_yields=5, max_background=2,
        )

    def test_disabled_switch(self):
        assert build_tool_yield_policy(("message",), {"enabled": False}).active is False

    def test_empty_kinds_inactive_even_when_enabled(self):
        assert build_tool_yield_policy((), {"enabled": True}).active is False

    @pytest.mark.parametrize("key,bad", [
        ("grace_s", 0.1), ("grace_s", 999), ("grace_s", "3"),
        ("no_grace_after_s", -1), ("no_grace_after_s", "soon"),
        ("max_runtime_s", 5), ("max_runtime_s", True),
        ("max_yields", 2.5), ("max_yields", 99),
        ("max_background", 0), ("max_background", 17), ("max_background", 1.5),
    ])
    def test_out_of_range_or_wrong_type_falls_back(self, key, bad, caplog):
        with caplog.at_level(logging.WARNING):
            policy = build_tool_yield_policy(("message",), {key: bad})
        default = ToolYieldPolicy(kinds=("message",))
        assert getattr(policy, key) == getattr(default, key)
        assert "RESPONSE_POLICY_INVALID" in caplog.text and key in caplog.text

    def test_non_bool_enabled_falls_back_to_true(self, caplog):
        with caplog.at_level(logging.WARNING):
            policy = build_tool_yield_policy(("message",), {"enabled": "no"})
        assert policy.enabled is True
        assert "RESPONSE_POLICY_INVALID" in caplog.text

    def test_boundaries_are_inclusive(self):
        policy = build_tool_yield_policy(("message",), {
            "grace_s": 0.5, "no_grace_after_s": 0, "max_runtime_s": 30,
            "max_yields": 0, "max_background": 16,
        })
        assert (policy.grace_s, policy.no_grace_after_s, policy.max_runtime_s,
                policy.max_yields, policy.max_background) == (
            0.5, 0.0, 30.0, 0, 16)

    def test_defaults_allow_several_background_tools(self):
        """zhp 2026-12-21：让路上限 20（一叫就让之后的刹车余量）、后台同时 8
        （真机历史峰值才 2，一叫就让后并发会涨）。"""
        policy = ToolYieldPolicy(kinds=("message",))
        assert (policy.max_yields, policy.max_background) == (20, 8)
        assert build_tool_yield_policy(("message",), {"max_background": 8}).max_background == 8


# ── 读文件 ────────────────────────────────────────────────────────────


class TestLoadFromYaml:
    def test_no_file_means_defaults_and_active_only_with_kinds(self, project_root):
        assert load_preempt_kinds(IID) == []
        assert load_tool_yield_policy(IID) == ToolYieldPolicy()

    def test_kinds_only_enables_with_defaults(self, project_root):
        _write_app(project_root, f"apps/{IID}/config/app.yaml", (
            "response_policy:\n"
            "  preempt_kinds: [perception_signal, message]\n"
        ))
        policy = load_tool_yield_policy(IID)
        assert policy == ToolYieldPolicy(kinds=("perception_signal", "message"))
        assert policy.active is True
        assert load_preempt_kinds(IID) == ["perception_signal", "message"]

    def test_tool_yield_section_is_read_from_the_same_file(self, project_root):
        _write_app(project_root, f"apps/{IID}/config/app.yaml", (
            "response_policy:\n"
            "  preempt_kinds: [message]\n"
            "  tool_yield:\n"
            "    enabled: false\n"
            "    grace_s: 7\n"
        ))
        policy = load_tool_yield_policy(IID)
        assert policy.enabled is False and policy.grace_s == 7.0
        assert policy.active is False

    def test_first_file_with_kinds_wins(self, project_root, monkeypatch):
        """服务定义目录的 response_policy 没清单 → 落到实例目录（沿用原读取语义）。"""
        monkeypatch.setattr(
            "infrastructure.persistence.services_registry.resolve_service_def", lambda _id: "svc-def",
        )
        _write_app(project_root, "apps/svc-def/config/app.yaml", "response_policy: {}\n")
        _write_app(project_root, f"apps/{IID}/config/app.yaml", (
            "response_policy:\n  preempt_kinds: [message]\n"
        ))
        assert load_preempt_kinds(IID) == ["message"]

    def test_service_definition_takes_priority(self, project_root, monkeypatch):
        monkeypatch.setattr(
            "infrastructure.persistence.services_registry.resolve_service_def", lambda _id: "svc-def",
        )
        _write_app(project_root, "apps/svc-def/config/app.yaml", (
            "response_policy:\n  preempt_kinds: [group_message]\n  tool_yield:\n    grace_s: 1\n"
        ))
        _write_app(project_root, f"apps/{IID}/config/app.yaml", (
            "response_policy:\n  preempt_kinds: [message]\n"
        ))
        policy = load_tool_yield_policy(IID)
        assert policy.kinds == ("group_message",) and policy.grace_s == 1.0

    def test_broken_yaml_never_raises(self, project_root):
        _write_app(project_root, f"apps/{IID}/config/app.yaml", "response_policy: [unclosed\n  : :")
        assert load_preempt_kinds(IID) == []
        assert load_tool_yield_policy(IID) == ToolYieldPolicy()

    def test_non_dict_yaml_never_raises(self, project_root):
        _write_app(project_root, f"apps/{IID}/config/app.yaml", "- just\n- a list\n")
        assert load_preempt_kinds(IID) == []

    def test_blank_entries_dropped(self, project_root):
        _write_app(project_root, f"apps/{IID}/config/app.yaml", (
            "response_policy:\n  preempt_kinds: ['  message  ', '', 42]\n"
        ))
        assert load_preempt_kinds(IID) == ["message", "42"]


def test_kinds_loader_is_the_one_both_callers_use():
    """清单读取只有一处：调度器（构造 agent）与事件总线（武装抢占）都直接用它，
    不留兼容垫片（宪法 VII）。"""
    import inspect

    from domain.lifecycle import events, scheduler

    assert scheduler.load_preempt_kinds is load_preempt_kinds
    assert not hasattr(scheduler, "_load_preempt_kinds")
    assert "response_policy import load_preempt_kinds" in inspect.getsource(
        events._preempt_fire_if_listed)


def test_kinds_loader_survives_broken_root(monkeypatch):
    def _boom():
        raise RuntimeError("root unavailable")

    monkeypatch.setattr("infrastructure.config.get_project_root", _boom)
    assert load_preempt_kinds(IID) == []
    assert load_tool_yield_policy(IID) == ToolYieldPolicy()
