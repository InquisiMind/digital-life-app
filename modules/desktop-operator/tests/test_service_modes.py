"""常驻服务的活法：占锁、开本地接口、应答到被停；锁被人占着时明说。

不起真进程、不开真套接字：Operator.live 和 ipc.Server 换成记事的替身，停止信号是真的发给自己。
"""

from __future__ import annotations

import fcntl
import os
import signal
import threading
import time
from types import SimpleNamespace

import pytest
from operator_helpers import fake_operator

from desktop_operator import cli
from desktop_operator.config import Config
from desktop_operator.safety.state import ExclusiveLock


class Service:
    """假的常驻服务对象。锁是真的。"""

    def __init__(self, config: Config) -> None:
        self.lock = ExclusiveLock(config.lock_path)
        self.closed = False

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


# ---- 当常驻服务 ------------------------------------------------------------------------------


def test_a_service_serves_until_told_to_stop(rig, capsys) -> None:
    stop_when(lambda: FakeServer.made and FakeServer.made[0].opened)
    assert cli.cmd_serve(None, rig.config) == 0
    assert FakeServer.made[0].opened is True and FakeServer.made[0].exit_code == 0
    assert "在跑" in capsys.readouterr().err


def test_without_credentials_a_busy_lock_is_just_reported(rig, capsys) -> None:
    holder = hold_the_lock(rig.home)
    try:
        assert cli.cmd_serve(None, rig.config) == cli.EXIT_UNAVAILABLE
        assert "正占着" in capsys.readouterr().err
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
