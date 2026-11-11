"""档位门槛判定（005 M2 判定层 2026-11-06）：ask→L2+ 拦、strict→L1+ 拦、loose 全放。
此前 policy 只进日志不参与判定（zhp"该实现的实现"）。发言类 ask 豁免（开口请求授权的载体）。"""
import os
import tempfile
from pathlib import Path

import yaml

import pytest

from infrastructure.security import guard


@pytest.fixture()
def inst(tmp_path, monkeypatch):
    """造一个带 app.yaml 的实例目录并指向之。"""
    iid = "pol-test-instance"
    cfg_dir = tmp_path / "apps" / iid / "config"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "app.yaml").write_text(yaml.safe_dump({"display_name": "档位测试"}), encoding="utf-8")
    monkeypatch.setenv("DIGITAL_LIFE_ROOT", str(tmp_path))
    yield iid


def _set_policy(root: Path, iid: str, pol: str) -> None:
    p = root / "apps" / iid / "config" / "app.yaml"
    cfg = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    cfg["security"] = {"policy": pol}
    p.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
    guard.policy_of.cache_clear() if hasattr(guard.policy_of, "cache_clear") else None


def test_loose_allows_execute(inst, tmp_path):
    _set_policy(tmp_path, inst, "loose")
    assert guard.guard_tool_call("terminal", {"command": "ls"}, inst)["ok"] is True


def test_ask_blocks_execute_but_allows_speech(inst, tmp_path):
    _set_policy(tmp_path, inst, "ask")
    r = guard.guard_tool_call("terminal", {"command": "ls"}, inst)
    assert r["ok"] is False and r["level"] == "needs_confirm"
    # 发言豁免：TA 必须能开口请求授权
    assert guard.guard_tool_call("express_to_human", {"text": "需要授权"}, inst)["ok"] is True
    # L1 写不受 ask 影响（路径在工作区语义内）
    assert guard.guard_tool_call("write_file", {"path": None}, inst)["ok"] is True


def test_strict_blocks_workspace_write(inst, tmp_path):
    _set_policy(tmp_path, inst, "strict")
    r = guard.guard_tool_call("write_diary", {"content": "x"}, inst)
    assert r["ok"] is False and r["level"] == "needs_confirm"
    assert guard.guard_tool_call("express_to_human", {"text": "x"}, inst)["ok"] is True


def test_reason_carries_policy_name(inst, tmp_path):
    _set_policy(tmp_path, inst, "ask")
    r = guard.guard_tool_call("spawn_subagent", {}, inst)
    assert "询问" in r["reason"]


def test_ask_allows_self_manage_and_rest(inst, tmp_path):
    """自管理工具（待办/闹钟/认知）登记为 L1：ask 放行；rest 生命线任何档放行。
    2026-11-06 zhp 实测：未登记默认 L4 → ask 连闹钟都动不了。"""
    _set_policy(tmp_path, inst, "ask")
    assert guard.guard_tool_call("todo_trigger", {"action": "create"}, inst)["ok"] is True
    assert guard.guard_tool_call("add_cognition", {"key": "k", "content": "v"}, inst)["ok"] is True
    assert guard.guard_tool_call("rest", {"mental_context": "收工"}, inst)["ok"] is True
    _set_policy(tmp_path, inst, "strict")
    assert guard.guard_tool_call("rest", {"mental_context": "收工"}, inst)["ok"] is True
    assert guard.guard_tool_call("todo_trigger", {"action": "create"}, inst)["ok"] is False
