"""本地接口：状态目录外的一个 Unix 套接字文件，一次连接一问一答，内容是 JSON 行。

只有本用户能连（文件权限 0600）。谁在调写在请求里：命令行说 human，MCP 服务说 agent；
这个字段的可信度等同于"同一个用户的进程"，它的边界在宿主对终端命令的管束上，不在这里。
"""

from __future__ import annotations

import json
import logging
import os
import socket
import threading
import time
from pathlib import Path
from typing import Any

from desktop_operator.errors import OperatorError
from desktop_operator.service.operator import AGENT, HUMAN
from wechat_perception.objc_pool import autorelease

logger = logging.getLogger(__name__)

MAX_BYTES = 1 << 20
DEFAULT_TIMEOUT_S = 150.0
"""一次发送最长可能等用户停手 60 秒，加上切换和核实；长等事件另算。"""


class Server:
    """常驻服务的那一头。每个连接一个线程，问答完就断。"""

    def __init__(self, operator: Any, path: Path, *, shutdown_code: int = 0) -> None:
        self.operator = operator
        self.path = Path(path)
        self._sock: socket.socket | None = None
        self._stop = threading.Event()
        self.exit_code = 0
        """收到 shutdown 后服务该用的退出码。引擎托管时用它说"请重新拉起"（见 cli.EXIT_RELUNCH）。"""
        self._shutdown_code = shutdown_code

    def open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            if not is_running(self.path, timeout_s=0.5):
                self.path.unlink()  # 上次没清掉的旧文件
            else:
                raise OperatorError(f"本地接口已经在用了（{self.path}）：常驻服务已经在跑", code="already_running")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(str(self.path))
            os.chmod(self.path, 0o600)
            sock.listen(16)
        except OSError as exc:
            sock.close()
            raise OperatorError(f"本地接口起不来（{self.path}）：{exc}", code="socket_failed") from exc
        self._sock = sock

    def serve_forever(self) -> None:
        try:
            assert self._sock is not None
            self._sock.settimeout(0.5)
            while not self._stop.is_set():
                try:
                    conn, _ = self._sock.accept()
                except socket.timeout:
                    continue
                except OSError:
                    if not self._stop.is_set():
                        logger.exception("接收连接失败")
                    break
                threading.Thread(target=self._handle, args=(conn,), daemon=True).start()
        finally:
            self._close_socket()  # 不管怎么退出的，套接字文件都不能留下

    def _handle(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(30.0)
            try:
                # 工单线程没有主线程自带的释放池：一次发送要拍好几帧、识别好几次，
                # 不包池这些 ObjC 对象就得等线程退出才放（12-10 footprint 事故同源）。
                with autorelease():
                    raw = _read_line(conn)
                    request = json.loads(raw.decode("utf-8")) if raw else {}
                    if not isinstance(request, dict):
                        raise ValueError("请求不是对象")
                    method = str(request.get("method") or "")
                    caller = str(request.get("caller") or HUMAN)
                    if method == "shutdown" and caller == HUMAN:
                        response: dict[str, Any] = {"ok": True, "result": {"shutting_down": True}}
                        self.exit_code = self._shutdown_code
                        self._stop.set()
                    else:
                        response = self.operator.dispatch(method, request.get("params") or {}, caller=caller)
            except (ValueError, OSError) as exc:
                response = {"ok": False, "error": {"code": "bad_request", "message": str(exc)}}
            except Exception:  # noqa: BLE001 - 一个连接出问题不能拖垮服务
                logger.exception("处理请求出错了")
                response = {"ok": False, "error": {"code": "internal", "message": "服务里出了意外，看日志"}}
            try:
                conn.sendall(json.dumps(response, ensure_ascii=False, default=str).encode("utf-8") + b"\n")
            except OSError:
                pass

    def close(self) -> None:
        self._stop.set()
        self._close_socket()

    def _close_socket(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            finally:
                self._sock = None
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass


def _read_line(conn: socket.socket) -> bytes:
    chunks = bytearray()
    while b"\n" not in chunks:
        part = conn.recv(65536)
        if not part:
            break
        chunks.extend(part)
        if len(chunks) > MAX_BYTES:
            raise ValueError("请求太大")
    return bytes(chunks).split(b"\n", 1)[0]


def call(path: Path, method: str, params: dict[str, Any] | None = None, *, caller: str = HUMAN,
         timeout_s: float = DEFAULT_TIMEOUT_S) -> dict[str, Any]:
    """问一次。服务没在跑时抛 ConnectionError。"""
    request = json.dumps({"method": method, "params": params or {}, "caller": caller}, ensure_ascii=False).encode("utf-8")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout_s)
        sock.connect(str(path))
        sock.sendall(request + b"\n")
        chunks = bytearray()
        while b"\n" not in chunks:
            part = sock.recv(1 << 20)
            if not part:
                break
            chunks.extend(part)
            if len(chunks) > MAX_BYTES:
                break
    line = bytes(chunks).split(b"\n", 1)[0]
    if not line:
        raise ConnectionError("服务没有应答")
    response = json.loads(line.decode("utf-8"))
    if not isinstance(response, dict):
        raise ConnectionError("服务的应答看不懂")
    return response


def is_running(path: Path, *, timeout_s: float = 1.5, retries: int = 0, retry_gap_s: float = 1.0) -> bool:
    """探活。服务端的感知轮询会把事件循环占住几秒（截图+识别都在主线程），刚重启或
    忙时一次握手常常探不中——多试几轮再下结论，别让客户端一忙就掉进本地抢锁的路。"""
    for attempt in range(retries + 1):
        try:
            response = call(path, "ping", caller=HUMAN, timeout_s=timeout_s)
        except (OSError, ConnectionError, ValueError):
            response = None
        if response is not None and response.get("ok"):
            return True
        if attempt < retries:
            time.sleep(retry_gap_s)
    return False


__all__ = ["AGENT", "DEFAULT_TIMEOUT_S", "HUMAN", "Server", "call", "is_running"]
