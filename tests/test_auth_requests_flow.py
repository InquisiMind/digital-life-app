"""授权请求簿端到端（005 M2 下一刀 2026-11-06）：拦截落簿 → 列表 → 决定 → 重试放行。"""
import pytest

from infrastructure.security import auth_requests, guard


@pytest.fixture()
def inst(tmp_path, monkeypatch):
    iid = "auth-test-instance"
    cfg_dir = tmp_path / "apps" / iid / "config"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "app.yaml").write_text(
        "display_name: 授权测试\nsecurity:\n  policy: ask\n", encoding="utf-8")
    monkeypatch.setenv("DIGITAL_LIFE_ROOT", str(tmp_path))
    monkeypatch.setattr(auth_requests, "_store_path", lambda: tmp_path / "var" / "auth_requests.json")
    auth_requests._SESSION_ALLOW.clear()
    return iid


def test_block_creates_pending_then_allow_retry(inst):
    r1 = guard.guard_tool_call("terminal", {"command": "git status"}, inst)
    assert r1["ok"] is False and r1.get("auth_request_id")
    pend = auth_requests.list_pending(inst)
    assert any(p["id"] == r1["auth_request_id"] for p in pend)
    hit = auth_requests.decide(r1["auth_request_id"], "allow")
    assert hit and hit["status"] == "allow"
    r2 = guard.guard_tool_call("terminal", {"command": "git status"}, inst)
    assert r2["ok"] is True   # 同形重试直行


def test_deny_keeps_blocking(inst):
    r1 = guard.guard_tool_call("terminal", {"command": "make"}, inst)
    auth_requests.decide(r1["auth_request_id"], "deny")
    r2 = guard.guard_tool_call("terminal", {"command": "make"}, inst)
    assert r2["ok"] is False


def test_loose_never_creates_requests(inst, tmp_path):
    p = tmp_path / "apps" / inst / "config" / "app.yaml"
    p.write_text("display_name: x\nsecurity:\n  policy: loose\n", encoding="utf-8")
    auth_requests._SESSION_ALLOW.clear()
    r = guard.guard_tool_call("terminal", {"command": "ls"}, inst)
    assert r["ok"] is True and auth_requests.list_pending(inst) == []
