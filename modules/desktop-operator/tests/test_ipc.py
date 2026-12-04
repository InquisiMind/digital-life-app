"""本地接口：一个套接字文件，一次连接一问一答。用真的套接字、假的服务对象。"""

from __future__ import annotations

import socket
import tempfile
import threading
import time
from pathlib import Path

import pytest

from desktop_operator.errors import OperatorError
from desktop_operator.service import ipc
from desktop_operator.service.operator import AGENT, HUMAN


class Gate:
    """假的 Operator：记下谁来调了什么。"""

    def __init__(self) -> None:
        self.seen: list[tuple[str, dict, str]] = []

    def dispatch(self, method: str, params: dict, *, caller: str) -> dict:
        self.seen.append((method, params, caller))
        if method == "boom":
            raise RuntimeError("炸了")
        if method == "slow":
            time.sleep(0.6)
        return {"ok": True, "result": {"echo": [method, params, caller]}}


@pytest.fixture
def served():
    folder = Path(tempfile.mkdtemp(prefix="dk-"))  # 套接字的路径要短，pytest 的临时目录太长
    gate = Gate()
    server = ipc.Server(gate, folder / "s.sock")
    server.open()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    for _ in range(50):
        if ipc.is_running(server.path, timeout_s=0.2):
            break
        time.sleep(0.02)
    yield server, gate
    server.close()
    thread.join(timeout=2)



def test_one_connection_one_question_one_answer(served) -> None:
    server, gate = served
    response = ipc.call(server.path, "sessions", {"limit": 3}, caller=AGENT)
    assert response == {"ok": True, "result": {"echo": ["sessions", {"limit": 3}, AGENT]}}
    assert ipc.call(server.path, "ping")["result"]["echo"][2] == HUMAN  # 不说身份就是人
    assert server.path.stat().st_mode & 0o777 == 0o600


def test_bad_requests_and_crashes_come_back_as_errors(served) -> None:
    server, _ = served
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.connect(str(server.path))
        sock.sendall(b"not json\n")
        assert b"bad_request" in sock.recv(4096)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.connect(str(server.path))
        sock.sendall(b"[1, 2]\n")
        assert b"bad_request" in sock.recv(4096)
    crashed = ipc.call(server.path, "boom")
    assert crashed["ok"] is False and crashed["error"]["code"] == "internal"


def test_a_slow_call_times_out_instead_of_hanging(served) -> None:
    server, _ = served
    with pytest.raises((socket.timeout, TimeoutError)):
        ipc.call(server.path, "slow", timeout_s=0.15)


def test_shutdown_stops_the_service_and_takes_the_socket_with_it(served) -> None:
    server, gate = served
    assert ipc.call(server.path, "shutdown", caller=AGENT)["result"]["echo"][0] == "shutdown"  # 智能体说了不算
    assert ipc.call(server.path, "shutdown", caller=HUMAN)["result"] == {"shutting_down": True}
    for _ in range(50):
        if not server.path.exists():
            break
        time.sleep(0.05)
    assert not server.path.exists() and not ipc.is_running(server.path)
    assert gate.seen[-1] == ("shutdown", {}, AGENT)  # 那一次只是普通的调用


def test_a_second_service_on_the_same_socket_is_refused_and_a_stale_file_is_replaced(served) -> None:
    server, _ = served
    other = ipc.Server(Gate(), server.path)
    with pytest.raises(OperatorError) as refused:
        other.open()
    assert refused.value.code == "already_running" and server.path.exists()
    server.close()
    stale = ipc.Server(Gate(), server.path)  # 上一个没把文件删干净
    stale.path.parent.mkdir(parents=True, exist_ok=True)
    stale.path.write_text("")
    stale.open()
    assert ipc.is_running(stale.path) is False  # 刚打开还没开始应答
    stale.close()
    assert not stale.path.exists()


def test_is_running_is_false_when_nobody_is_there(tmp_path) -> None:
    assert ipc.is_running(tmp_path / "nothing.sock", timeout_s=0.2) is False
    with pytest.raises(OSError):
        ipc.call(tmp_path / "nothing.sock", "ping", timeout_s=0.2)
