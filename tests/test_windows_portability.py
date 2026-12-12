"""Windows 适配的行为面测试（2026-12-12 Windows 体检）。

两类用例同住此文件，都围绕「Windows 上原本是坏的入口」：
- 平台无关：入口在任何平台都不该炸（如内存占用接口不再 import POSIX 专属模块）。
- 仅 Windows 真机跑：PowerShell 执行面的真行为（中文输出、退出码回传）——
  这几条只能在 Windows 上验证，Mac 上整段 skip，由 Windows CI 负责跑绿。
"""
from __future__ import annotations

import asyncio
import json
import sys

import pytest

win_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows 真机行为——由 Windows CI 跑")
not_windows = pytest.mark.skipif(sys.platform == "win32", reason="POSIX 对照——Windows 见同文件 win_only 用例")


# ───────────────── 平台无关：入口不炸 ─────────────────


def test_get_metrics_has_no_posix_module_dependency():
    """/api/app/metrics：此前函数头 import resource（Windows 无此模块 → 接口恒 500）。"""
    from application.api.app_config_routes import get_metrics

    resp = asyncio.run(get_metrics(None))  # type: ignore[arg-type]  # handler 不读 request
    assert resp.status == 200
    body = json.loads(resp.text)
    assert body["ok"] is True and "instances" in body and "rss_mb" in body


def test_knock_route_source_has_no_raw_sigusr2():
    """敲门接口与启动钩子不再裸写 signal.SIGUSR2（Windows 引用即 AttributeError）。
    行为级验证在 Windows CI 的 knock 用例；这里是两处调用点的静态对账。"""
    import ast
    from pathlib import Path

    repo = Path(__file__).resolve().parents[1]
    for rel in ("application/api/system_routes.py", "infrastructure/http/server.py",
                "application/api/app_config_routes.py"):
        tree = ast.parse((repo / rel).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                assert node.value.id != "signal" or node.attr != "SIGUSR2", f"{rel}:{node.lineno} 裸写 signal.SIGUSR2"


# ───────────────── 仅 Windows 真机：terminal 执行面 ─────────────────


def _run_terminal(command: str) -> dict:
    from interfaces.tools.terminal_tool import terminal_tool

    return json.loads(terminal_tool(command, timeout=60))


@win_only
def test_terminal_chinese_output_roundtrip():
    """中文输出不乱码、不报编码错（控制台代码页 cp437/cp936 与 UTF-8 的坑）。"""
    out = _run_terminal('Write-Output "你好，世界"')
    assert out.get("exit_code") == 0, out
    assert "你好，世界" in out.get("output", "")


@win_only
def test_terminal_native_exit_code_is_preserved():
    """原生命令的非零退出码原样回传（powershell -Command 默认只回 0/1）。"""
    assert _run_terminal("cmd /c exit 3").get("exit_code") == 3
    assert _run_terminal("cmd /c exit 0").get("exit_code") == 0


@win_only
def test_terminal_powershell_statement_failure_is_nonzero():
    """PowerShell 语句失败 → 非零（agent 据 exit_code 判成败）。"""
    out = _run_terminal('throw "dl-boom"')
    assert out.get("exit_code") not in (0, None), out


@win_only
def test_terminal_stdout_and_stderr_both_captured():
    out = _run_terminal('Write-Error "err-中文"; Write-Output "out-ok"')
    assert "err-中文" in out.get("output", "") and "out-ok" in out.get("output", ""), out


@win_only
def test_terminal_background_starts_and_kill_reaps_it():
    """后台命令：带窗口语义拉起不炸 → poll 报在跑 → kill 真收掉。
    （弹不弹黑窗只能真机肉眼看；这里验的是「带了那组参数照样能起」和「收得掉」。）"""
    import time

    from infrastructure.platform_compat import pid_alive
    from interfaces.tools.terminal_tool import process_tool, terminal_tool

    started = json.loads(terminal_tool("ping -n 61 127.0.0.1", background=True))
    sid = started["session_id"]
    try:
        time.sleep(1.5)  # 让 PowerShell 把 ping 真正拉起来
        assert json.loads(process_tool("poll", sid)).get("status") == "running"
    finally:
        assert json.loads(process_tool("kill", sid)).get("status") == "killed"
    deadline = time.time() + 10
    while pid_alive(started["pid"]) and time.time() < deadline:
        time.sleep(0.2)
    assert not pid_alive(started["pid"]), "后台命令没收干净"


@win_only
def test_code_execution_child_speaks_utf8_and_can_use_winsock():
    """代码执行子进程：中文输出不乱码（UTF-8 模式传下去了）、Winsock 起得来
    （SystemRoot 没被「安全前缀」白名单滤掉——此前一联网就是 10091）。"""
    from interfaces.tools.code_execution_tool import execute_code

    result = json.loads(execute_code(
        "import socket\n"
        "print('你好-code')\n"
        "print(len(socket.getaddrinfo('localhost', 80)) > 0)\n"
    ))
    assert result.get("status") == "success", result
    assert "你好-code" in result["output"] and "True" in result["output"], result


@not_windows
def test_terminal_posix_baseline_unchanged():
    """POSIX 对照：登录态 shell、系统默认解码，中文与退出码原样（行为零变化）。"""
    out = _run_terminal("echo 你好-终端")
    assert out.get("exit_code") == 0 and out["output"].strip() == "你好-终端", out
    assert _run_terminal("sh -c 'exit 3'").get("exit_code") == 3


# ───────────────── 仅 Windows 真机：进程收尾与身份核对（2026-12-12 复查补）─────────────────
# 这几条守的都是「v0.1 就带着、mac 上永远测不到」的毛病：探活方向写反、
# Windows 分支引用 POSIX 专属常量、超时后只杀直接子进程被孙进程的管道挂住、
# PID 复用后把无关进程当自己人。


def _hidden(argv: list) -> object:
    import subprocess

    return subprocess.Popen(
        argv, creationflags=subprocess.CREATE_NO_WINDOW,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def _force_kill(pid: int) -> None:
    import subprocess

    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True,
                   creationflags=subprocess.CREATE_NO_WINDOW, check=False)


@win_only
def test_pid_alive_tells_live_from_exited_and_ours_from_foreign():
    """探活方向：刚拉起的判活、已退出（句柄未关）判死；ours=True 时另一个程序
    占着同一个号必须判「不是自己人」（防 PID 复用认错人）。"""
    import os

    from infrastructure.platform_compat import pid_alive

    assert pid_alive(os.getpid()) is True
    assert pid_alive(os.getpid(), ours=True) is True
    assert pid_alive(0) is False and pid_alive(-1) is False
    foreign = _hidden(["cmd.exe", "/c", "ping", "-n", "60", "127.0.0.1"])
    try:
        assert pid_alive(foreign.pid) is True            # 活着，但……
        assert pid_alive(foreign.pid, ours=True) is False  # ……不是本解释器拉的那一支
    finally:
        _force_kill(foreign.pid)
        foreign.wait(timeout=15)
    assert pid_alive(foreign.pid) is False               # 已退出且句柄还在：判死（方向别反）


@win_only
def test_term_tree_hard_kills_a_real_tree():
    """term_tree(hard=True)：不碰 Windows 没有的信号常量，且真能把一棵树收掉。"""
    from infrastructure.platform_compat import pid_alive, term_tree

    proc = _hidden(["cmd.exe", "/c", "ping", "-n", "60", "127.0.0.1"])
    try:
        assert term_tree(proc.pid, hard=True) is True
        proc.wait(timeout=15)
        assert pid_alive(proc.pid) is False
    finally:
        _force_kill(proc.pid)


@win_only
def test_terminal_foreground_timeout_reaps_the_whole_tree():
    """前台命令超时：整棵命令树收掉、按时返回 124。此前 PowerShell 被杀后它拉起的
    ping 还占着输出管道，收尾要一直等它（最多再等一个 timeout）。"""
    import time

    from interfaces.tools.terminal_tool import terminal_tool

    t0 = time.monotonic()
    out = json.loads(terminal_tool("ping -n 120 127.0.0.1", timeout=2))
    elapsed = time.monotonic() - t0
    assert out.get("exit_code") == 124, out
    assert elapsed < 30, f"超时收尾用了 {elapsed:.1f}s——被孙进程的管道挂住了"


@win_only
def test_code_execution_timeout_returns_when_the_script_left_a_child_behind():
    """脚本超时且自己又拉了后台子进程：收尾有上限，已经打印的内容保得住。"""
    import time

    from interfaces.tools.code_execution_tool import execute_code

    code = (
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        "print('spawned-ok', flush=True)\n"
        "time.sleep(120)\n"
    )
    t0 = time.monotonic()
    out = json.loads(execute_code(code, timeout=3))
    elapsed = time.monotonic() - t0
    assert out.get("status") == "timeout", out
    assert elapsed < 30, f"超时收尾用了 {elapsed:.1f}s"
    assert "spawned-ok" in out.get("output", ""), out


@win_only
@pytest.mark.xfail(
    reason="已知限制，探底用：原生命令（cmd/ipconfig/ping）按控制台代码页输出，不一定跟 "
           "PowerShell 的 UTF-8 声明走——云端跑一次，XFAIL=仍乱码、XPASS=已不乱码；两种都不拦出包",
    strict=False)
def test_terminal_native_command_chinese_output_roundtrip():
    out = _run_terminal("cmd /c echo 你好-原生")
    assert out.get("exit_code") == 0, out
    assert "你好-原生" in out.get("output", ""), out
