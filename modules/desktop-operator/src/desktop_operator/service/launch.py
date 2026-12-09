"""把常驻服务拉到后台去。MCP 服务第一次被调用、而服务还没起来时用；命令行的 deskop start 也用。"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

from desktop_operator.config import Config
from desktop_operator.events.gateway import TOKEN_ENV
from desktop_operator.service import ipc

START_TIMEOUT_S = 25.0


def start_background(config: Config, *, log: Path | None = None) -> int:
    """起一个脱离当前进程的常驻服务。它的输出不进这里的标准输出（MCP 的 stdio 不能被弄脏），进状态目录下的 service.log。"""
    home = Path(config.home)
    home.mkdir(parents=True, exist_ok=True)
    # 按需拉起的是待命服务：不监控。引擎给本进程的模块令牌不往下传，带了它启动就等于开了监控。
    env = {key: value for key, value in os.environ.items() if key != TOKEN_ENV}
    env["DESKOP_HOME"] = str(home)
    target = log or (home / "service.log")
    with target.open("ab") as sink:
        process = subprocess.Popen(  # noqa: S603 - 起的是装在同一个环境里的自己
            [sys.executable, "-m", "desktop_operator.service", "serve"],
            stdin=subprocess.DEVNULL, stdout=sink, stderr=sink, start_new_session=True, env=env, cwd=str(home),
        )
    return process.pid


def ensure_running(config: Config, *, timeout_s: float = START_TIMEOUT_S) -> bool:
    """服务在跑就返回真；不在就后台起一个，等到它能应答为止。起不来返回假。"""
    path = config.socket_path
    if ipc.is_running(path):
        return True
    if os.environ.get("DESKOP_NO_AUTOSTART"):
        return False
    start_background(config)
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        time.sleep(0.3)
        if ipc.is_running(path, timeout_s=1.0):
            return True
    return False


def stop_background(config: Config, *, timeout_s: float = 10.0) -> bool:
    """请常驻服务退出。"""
    try:
        ipc.call(config.socket_path, "shutdown", caller=ipc.HUMAN, timeout_s=5.0)
    except (OSError, ValueError):
        return True  # 本来就不在
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if not ipc.is_running(config.socket_path, timeout_s=0.5):
            return True
        time.sleep(0.2)
    return False
