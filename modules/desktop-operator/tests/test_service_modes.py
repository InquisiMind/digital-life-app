"""常驻服务的活法：占锁、开本地接口、应答到被停；锁被人占着时明说。

不起真进程、不开真套接字：Operator.live 和 ipc.Server 换成记事的替身，停止信号是真的发给自己。
"""

from __future__ import annotations

import fcntl
import os
import subprocess
import signal
import threading
import time
from types import SimpleNamespace

import pytest
from operator_helpers import FTS, fake_operator

from desktop_operator import cli
from desktop_operator.config import Config
from desktop_operator.events import engine as gateway
from desktop_operator.events.engine import Gateway
from desktop_operator.safety.state import ExclusiveLock
from desktop_operator.service import launch

TOKEN = Gateway(url="http://127.0.0.1:9000", token="dlk_env", origin="env")
HUMAN = "human"


class Service:
    """假的常驻服务对象：记下带什么凭据启动的。锁是真的。"""

    def __init__(self, config: Config) -> None:
        self.lock = ExclusiveLock(config.lock_path)
        self.closed = False
        self.started: list[Gateway | None] = []

    def start(self, *, sink=None) -> dict:
        self.started.append(sink)
        return {"monitoring": sink is not None}

    def close(self) -> None:
        self.closed = True
        self.lock.release()


class FakeServer:
    made: list["FakeServer"] = []

    def __init__(self, operator: Service, path, *, shutdown_code: int = 0) -> None:
        self.operator, self.shutdown_code, self.exit_code = operator, shutdown_code, 0
        self.opened = False
        FakeServer.made.append(self)

    def open(self) -> None:
        self.opened = True

    def serve_forever(self) -> None:
        while not self.operator.closed:
            time.sleep(0.005)

    def close(self) -> None:
        self.operator.closed = True


@pytest.fixture
def rig(tmp_path, monkeypatch):
    FakeServer.made = []
    monkeypatch.setattr(cli.Operator, "live", lambda config, **_: Service(config))
    monkeypatch.setattr(cli.ipc, "Server", FakeServer)
    monkeypatch.setattr(cli, "KEEPER_POLL_S", 0.02)
    for name in ("DL_MODULE_TOKEN", gateway.URL_ENV):
        monkeypatch.delenv(name, raising=False)
    yield SimpleNamespace(config=Config(home=tmp_path), home=tmp_path)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)  # 被测代码装过的停止信号处理器不留到别的测试


def stop_when(predicate, timeout=5.0) -> None:
    """等条件成立后给本进程发停止信号。"""
    def watch():
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                time.sleep(0.03)
                os.kill(os.getpid(), signal.SIGTERM)
                return
            time.sleep(0.005)
    threading.Thread(target=watch, daemon=True).start()


def hold_the_lock(home):
    """另一个进程（其实是本进程里的另一个文件句柄）占着独占锁：像一个在跑的服务。"""
    holder = open(home / "wechat.lock", "a+")  # noqa: SIM115
    fcntl.flock(holder, fcntl.LOCK_EX)
    return holder


def managed(monkeypatch) -> None:
    """引擎托管的启动环境：令牌和网关地址都给了。"""
    monkeypatch.setenv("DL_MODULE_TOKEN", TOKEN.token)
    monkeypatch.setenv(gateway.URL_ENV, TOKEN.url)


# ---- 当常驻服务 ------------------------------------------------------------------------------


def test_a_managed_service_watches_and_exits_ok_when_told_to_stop(rig, monkeypatch, capsys) -> None:
    managed(monkeypatch)
    stop_when(lambda: FakeServer.made and FakeServer.made[0].opened)
    assert cli.cmd_serve(None, rig.config) == 0
    server = FakeServer.made[0]
    assert server.operator.started == [TOKEN] and server.opened and server.operator.closed
    assert server.shutdown_code == cli.EXIT_RESTART  # 引擎托管的：deskop stop-service 等于请它重启
    printed = capsys.readouterr().err
    assert "监控中" in printed and TOKEN.token not in printed


def test_a_service_started_without_credentials_stands_by(rig, capsys) -> None:
    stop_when(lambda: FakeServer.made and FakeServer.made[0].opened)
    assert cli.cmd_serve(None, rig.config) == 0
    server = FakeServer.made[0]
    assert server.operator.started == [None] and server.shutdown_code == 0
    assert "待命：不盯微信消息" in capsys.readouterr().err


def test_monitoring_a_person_turned_on_survives_a_restart(rig) -> None:
    gateway.save_sink(rig.home, Gateway(url=TOKEN.url, token="mine", origin="manual"))
    stop_when(lambda: FakeServer.made and FakeServer.made[0].opened)
    assert cli.cmd_serve(None, rig.config) == 0
    assert FakeServer.made[0].operator.started == [Gateway(url=TOKEN.url, token="mine", origin="manual")]


def test_without_credentials_a_busy_lock_is_just_reported(rig, capsys) -> None:
    holder = hold_the_lock(rig.home)
    try:
        assert cli.cmd_serve(None, rig.config) == cli.EXIT_UNAVAILABLE
        assert "占着" in capsys.readouterr().err
    finally:
        holder.close()


def test_stop_service_asks_the_running_one_to_quit(rig, monkeypatch, capsys) -> None:
    called: list[str] = []
    monkeypatch.setattr(cli.launch, "stop_background", lambda config, **_: called.append("stop") or True)
    assert cli.cmd_stop_service(None, rig.config) == cli.EXIT_OK
    assert called == ["stop"] and "已请常驻服务退出" in capsys.readouterr().out
    monkeypatch.setattr(cli.launch, "stop_background", lambda config, **_: False)
    assert cli.cmd_stop_service(None, rig.config) == cli.EXIT_UNAVAILABLE


def test_start_bring_the_service_up_in_the_background(rig, monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli.ipc, "is_running", lambda path, **_: False)
    monkeypatch.setattr(cli.launch, "ensure_running", lambda config, **_: True)
    assert cli.cmd_start(SimpleNamespace(foreground=False), rig.config) == cli.EXIT_OK
    assert "常驻服务已启动" in capsys.readouterr().out


def test_start_reports_when_the_service_never_answers(rig, monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli.ipc, "is_running", lambda path, **_: False)
    monkeypatch.setattr(cli.launch, "ensure_running", lambda config, **_: False)
    assert cli.cmd_start(SimpleNamespace(foreground=False), rig.config) == cli.EXIT_UNAVAILABLE
    assert "没能起来" in capsys.readouterr().err

# ---- 监控的命令行口子 ------------------------------------------------------------------------


def test_monitor_on_brings_the_service_up_first_then_asks_it(tmp_path, monkeypatch, capsys) -> None:
    running, ensured, asked = [False], [], []

    def call(path, method, params=None, *, caller=HUMAN, timeout_s=0.0):
        asked.append((method, dict(params or {}), caller))
        if caller != HUMAN:  # 服务那一头：监控只有人开得了
            return {"ok": False, "error": {"code": "not_allowed", "message": "这个操作只有人能做（在命令行里用 deskop）"}}
        return {"ok": True, "result": {"monitoring": True, "origin": "manual", "gateway": gateway.DEFAULT_GATEWAY,
                                       "event_type": gateway.EVENT_TYPE, "chats": [FTS]}}

    def ensure_running(config):
        ensured.append(1)
        running[0] = True
        return True

    monkeypatch.setattr(cli.ipc, "is_running", lambda path, **_: running[0])
    monkeypatch.setattr(cli.ipc, "call", call)
    monkeypatch.setattr(launch, "ensure_running", ensure_running)
    assert cli.main(["--home", str(tmp_path), "monitor", "on"]) == 0
    assert ensured == [1] and asked[-1] == ("monitor_on", {"kind": "engine", "url": "", "token": "", "secret": ""}, HUMAN)
    assert capsys.readouterr().out.strip() == f"监控已开：盯「{FTS}」这些事件名单里的会话，来了消息就推给订阅方（engine，{gateway.DEFAULT_GATEWAY}）。"
    assert cli.main(["--home", str(tmp_path), "monitor", "on", "--gateway", "127.0.0.1:9000", "--token", "tok"]) == 0
    assert asked[-1] == ("monitor_on", {"kind": "engine", "url": "127.0.0.1:9000", "token": "tok", "secret": ""}, HUMAN) and ensured == [1]
    assert cli.main(["--home", str(tmp_path), "--agent", "monitor", "on"]) == 1  # 智能体开不了监控
    assert asked[-1][2] == cli.AGENT


def test_monitor_off_without_a_service_still_forgets_what_a_person_turned_on(tmp_path, monkeypatch, capsys) -> None:
    gateway.save_sink(tmp_path, Gateway(url=TOKEN.url, token="mine", origin="manual"))
    ensured = []
    monkeypatch.setattr(launch, "ensure_running", lambda config: ensured.append(1) or True)
    monkeypatch.setattr(cli.ipc, "is_running", lambda path, **_: False)
    monkeypatch.setattr(cli, "make_operator", lambda config: fake_operator(config)[0])
    assert cli.main(["--home", str(tmp_path), "monitor", "off"]) == 0
    assert capsys.readouterr().out.strip() == "监控本来就没开。"
    assert gateway.load_sink(tmp_path) is None and ensured == []  # 停监控不用把服务拉起来


def test_monitor_off_and_status_in_words(tmp_path, capsys) -> None:
    on = {"monitoring": True, "origin": "handover", "gateway": TOKEN.url, "event_type": gateway.EVENT_TYPE, "chats": [FTS]}
    off = {"monitoring": False, "changed": True, "origin": ""}
    assert cli.render("monitor", SimpleNamespace(monitor_command="on"), on).startswith("监控已开：盯「文件传输助手」")
    assert cli.render("monitor", SimpleNamespace(monitor_command="off"), off) == "监控已停：不盯微信消息了，服务接着待命。"
    operator = fake_operator(Config(home=tmp_path))[0]
    assert "监控：没开（不盯微信消息）" in cli.render("status", None, operator.dispatch("status", caller=cli.HUMAN)["result"])
    operator._watching, operator._monitor_origin, operator._gateway = True, "handover", TOKEN
    operator._last_pusher = {"pushed": 3, "failed": 1, "dropped": 0, "skipped": 2}
    assert cli.render("monitor", SimpleNamespace(monitor_command="status"), operator.dispatch("status", caller=cli.HUMAN)["result"]) == (
        f"监控：开着（引擎托管，交给了这个待命服务），推给 {TOKEN.url}；已推 3 条，没推出去 1 次，没人收 0 条，太旧跳过 2 条")


def test_the_monitor_command_shapes() -> None:
    args = cli.build_parser().parse_args(["monitor", "on", "--gateway", "127.0.0.1:9000"])
    assert (args.command, args.monitor_command, args.gateway, args.token) == ("monitor", "on", "127.0.0.1:9000", "")
    assert cli.build_parser().parse_args(["monitor", "off"]).monitor_command == "off"
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["monitor"])


# ---- 别的口子 ----------------------------------------------------------------------------------


def test_a_service_started_on_demand_never_inherits_the_engine_token(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("DL_MODULE_TOKEN", "dlk_leak")
    seen: dict = {}

    class Popen:
        def __init__(self, args, **kwargs):
            seen.update(args=args, **kwargs)
            self.pid = 4321

    monkeypatch.setattr(launch.subprocess, "Popen", Popen)
    assert launch.start_background(Config(home=tmp_path)) == 4321
    assert "DL_MODULE_TOKEN" not in seen["env"] and seen["env"]["DESKOP_HOME"] == str(tmp_path)
    assert seen["start_new_session"] is True and seen["stdin"] == subprocess.DEVNULL


def test_stop_service_says_when_the_engine_will_bring_it_back(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli.ipc, "call", lambda path, method, params=None, **_: (
        {"ok": True, "result": {"monitor": {"origin": "handover"}}} if method == "status" else {"ok": True, "result": {"shutting_down": True}}))
    monkeypatch.setattr(cli.ipc, "is_running", lambda path, **_: False)
    assert cli.cmd_stop_service(None, Config(home=tmp_path)) == 0
    assert "引擎会把它重新拉起来" in capsys.readouterr().out
