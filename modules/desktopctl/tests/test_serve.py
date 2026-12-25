"""常驻代理（daemon）回归——热着常驻、闲了冷却、家族归属、发后不回退。

2026-12-25 zhp 拍板「进入到常驻状态，等他长时间没操作的话，进入到冷却状态」。
测试全部走 tmp 状态目录 + 真 socket + 替身 run_command，不打真屏。
"""
import json
import os
import shutil
import threading
import time
from pathlib import Path

import pytest

# macOS 的 AF_UNIX 路径上限 104 字符——pytest 的 tmp 路径太长会 bind 炸，
# 测试状态目录固定用短路径（真机路径 ~/Library/.../desktopctl/daemon 约 58 字符没问题）。
_SEQ = {"n": 0}


@pytest.fixture()
def serve_home(monkeypatch):
    _SEQ["n"] += 1
    home = Path("/tmp") / f"dl-serve-t-{os.getpid()}-{_SEQ['n']}"
    shutil.rmtree(home, ignore_errors=True)
    monkeypatch.setenv("DESKTOPCTL_HOME", str(home))
    monkeypatch.delenv("DESKTOPCTL_FAMILY", raising=False)
    monkeypatch.delenv("__CFBundleIdentifier", raising=False)
    monkeypatch.delenv("DESKTOPCTL_SERVE", raising=False)
    from desktopctl import serve

    yield serve
    serve.stop()   # 兜底收尸（不在也算成功）
    shutil.rmtree(home, ignore_errors=True)


def _start_daemon(serve_home, monkeypatch, idle_s=30.0):
    """真 socket + 替身派发，起在后台线程；返回 (thread, 收到的请求记录)。"""
    import os

    import desktopctl.__main__ as main_mod

    seen = []

    def fake_run_command(argv):
        seen.append({"argv": list(argv),
                     "family": serve_home.family(),
                     "iid": os.environ.get("L4_INSTANCE_ID"),
                     "cwd": os.getcwd()})
        return 0, "STUB-OUT\n", ""

    monkeypatch.setattr(main_mod, "run_command", fake_run_command)
    th = threading.Thread(target=serve_home.run, kwargs={"idle_s": idle_s}, daemon=True)
    th.start()
    deadline = time.time() + 3
    while not serve_home.sock_path().exists() and time.time() < deadline:
        time.sleep(0.02)
    assert serve_home.sock_path().exists(), "daemon 没把 socket 立起来（看线程是否崩了）"
    return th, seen


def test_roundtrip_and_family(serve_home, monkeypatch):
    th, seen = _start_daemon(serve_home, monkeypatch)
    res = serve_home.request(["click", "--target", "x"])
    assert res == {"exit": 0, "out": "STUB-OUT\n", "err": ""}
    assert seen[0]["argv"] == ["click", "--target", "x"]
    assert seen[0]["family"] == serve_home.family()   # 出生家族与请求家族同族


def test_env_patch_applied_and_restored(serve_home, monkeypatch):
    monkeypatch.setenv("L4_INSTANCE_ID", "req-instance")
    th, seen = _start_daemon(serve_home, monkeypatch)
    serve_home.request(["status"])
    assert seen[0]["iid"] == "req-instance"     # 请求方实例上下文带进派发
    monkeypatch.delenv("L4_INSTANCE_ID")
    serve_home.request(["status"])
    assert seen[1]["iid"] is None               # 上个请求的补丁不残留


def test_family_mismatch_rejected(serve_home, monkeypatch):
    th, seen = _start_daemon(serve_home, monkeypatch)
    res = serve_home.request(["status"], family_override="stranger")
    assert res["exit"] == 5 and res["err"] == "family_mismatch"
    idx = json.loads(serve_home.index_path().read_text(encoding="utf-8"))
    assert idx["requests"] == 0, "被拒的请求不该进 requests 账"
    res = serve_home.request(["status"])            # 本家族真发一发
    assert res["exit"] == 0
    idx = json.loads(serve_home.index_path().read_text(encoding="utf-8"))
    assert idx.get("requests") == 1, "只有真派发的才计数"


def test_idle_cooldown(serve_home, monkeypatch):
    th, seen = _start_daemon(serve_home, monkeypatch, idle_s=0.2)
    th.join(timeout=3)                          # 不发请求，等它自己冷却退场
    assert not th.is_alive()
    idx = json.loads(serve_home.index_path().read_text(encoding="utf-8"))
    assert idx["pid"] == 0 and idx["last_exit"] == "idle"
    assert not serve_home.sock_path().exists()


def test_client_request_none_when_no_daemon(serve_home):
    assert serve_home.request(["status"]) is None


def test_ensure_spawns_when_dead(serve_home, monkeypatch):
    calls = []
    monkeypatch.setattr(serve_home, "_spawn_daemon", lambda argv: calls.append(argv))
    out = serve_home.ensure(wait_s=0.3)
    assert calls, "ensure 应该拉起 daemon"
    assert out.get("ok") is False               # 假 spawn 没有 socket → 不可达


def test_ensure_noop_when_alive(serve_home, monkeypatch):
    serve_home.daemon_dir().mkdir(parents=True, exist_ok=True)
    serve_home.sock_path().parent.mkdir(parents=True, exist_ok=True)
    serve_home.sock_path().touch()
    monkeypatch.setattr(serve_home, "_pid_alive", lambda pid: pid == 12345)
    serve_home.index_path().write_text(
        json.dumps({"pid": 12345, "family": serve_home.family()}), encoding="utf-8")
    calls = []
    monkeypatch.setattr(serve_home, "_spawn_daemon", lambda argv: calls.append(argv))
    out = serve_home.ensure()
    assert out == {"ok": True, "alive": True, "pid": 12345,
                   "family": serve_home.family()}
    assert not calls


def test_serve_off_switch(serve_home, monkeypatch):
    monkeypatch.setenv("DESKTOPCTL_SERVE", "off")
    assert serve_home.serve_enabled() is False
    monkeypatch.setenv("DESKTOPCTL_SERVE", "")
    assert serve_home.serve_enabled() is True


def test_main_fast_path(serve_home, monkeypatch, capsys):
    """CLI 主路：daemon 在 → 走热路（直跑派发不被碰）。"""
    import desktopctl.__main__ as main_mod

    monkeypatch.setattr(serve_home, "request",
                        lambda argv: {"exit": 0, "out": "HI-DAEMON\n", "err": ""})
    monkeypatch.setattr(main_mod, "_dispatch",
                        lambda args: (_ for _ in ()).throw(AssertionError("不应直跑")))
    assert main_mod.main(["windows"]) == 0
    assert capsys.readouterr().out == "HI-DAEMON\n"


def test_main_family_mismatch_respawns_and_retries(serve_home, monkeypatch, capsys):
    """家族不符：被拒=本发没执行过 → 停别家、重拉本家族、同一发重投（不直跑）。"""
    import desktopctl.__main__ as main_mod

    stopped, ensured = [], []
    replies = [{"exit": 5, "out": "", "err": "family_mismatch"},
               {"exit": 0, "out": "RETRY-OK\n", "err": ""}]

    def fake_request(argv):
        return replies.pop(0)

    monkeypatch.setattr(serve_home, "request", fake_request)
    monkeypatch.setattr(serve_home, "stop", lambda **k: stopped.append(1) or {"ok": True})
    monkeypatch.setattr(serve_home, "ensure",
                        lambda **k: ensured.append(1) or {"ok": True})
    monkeypatch.setattr(main_mod, "_dispatch",
                        lambda args: (_ for _ in ()).throw(AssertionError("重投成了不该直跑")))
    assert main_mod.main(["status"]) == 0
    assert stopped and ensured, "家族不符应停掉别家并重拉"
    assert capsys.readouterr().out == "RETRY-OK\n"


def test_main_family_mismatch_respawn_fails_falls_back(serve_home, monkeypatch, capsys):
    """重拉也没发成（不该发生）→ 直跑保底。"""
    import desktopctl.__main__ as main_mod

    stopped = []
    monkeypatch.setattr(serve_home, "request",
                        lambda argv: {"exit": 5, "out": "", "err": "family_mismatch"})
    monkeypatch.setattr(serve_home, "stop", lambda **k: stopped.append(1) or {"ok": True})
    monkeypatch.setattr(serve_home, "ensure", lambda **k: {"ok": False})

    def fake_direct(args):
        print("DIRECT")
        return 0

    monkeypatch.setattr(main_mod, "_dispatch", fake_direct)
    assert main_mod.main(["status"]) == 0
    assert stopped, "家族不符应先停掉 daemon"
    assert capsys.readouterr().out == "DIRECT\n"


def test_main_timeout_no_fallback(serve_home, monkeypatch, capsys):
    """已发出的请求超时：报 daemon_timeout 收场，绝不直跑补一发（二次点击风险）。"""
    import desktopctl.__main__ as main_mod

    monkeypatch.setattr(serve_home, "request", lambda argv: {
        "exit": 4, "out": "", "err": json.dumps(
            {"ok": False, "error": "daemon_timeout"}, ensure_ascii=False)})
    monkeypatch.setattr(main_mod, "_dispatch",
                        lambda args: (_ for _ in ()).throw(AssertionError("发后绝不可直跑")))
    assert main_mod.main(["click", "--target", "x"]) == 4
    assert "daemon_timeout" in capsys.readouterr().err
