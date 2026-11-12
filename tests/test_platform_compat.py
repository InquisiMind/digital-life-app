"""平台兼容层（infrastructure/platform_compat.py）——Windows 移植的收口面。

POSIX 分支在 Mac 上真路径验证；Windows 分支 mock IS_WINDOWS 验证逻辑与
陷阱防复发（os.kill(pid,0) 在 Windows=杀进程，是移植期最危险的一颗雷）。
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time

import pytest

WIN_ONLY_REASON = "POSIX 真路径断言——Windows 语义见对应 mock 分支用例"
skip_posix = pytest.mark.skipif(sys.platform == 'win32', reason=WIN_ONLY_REASON)


@skip_posix
def test_pid_alive_posix_real_paths():
    """POSIX 真路径：活进程 True / 不存在 False。"""
    from infrastructure.platform_compat import pid_alive

    assert pid_alive(os.getpid()) is True
    assert pid_alive(999999) is False  # 理论上无此 pid；冒牌 pid 探活必 False


@skip_posix
def test_spawn_kwargs_posix_unchanged():
    """POSIX 分支行为零变化：start_new_session=True。"""
    from infrastructure.platform_compat import spawn_kwargs

    assert spawn_kwargs() == {"start_new_session": True}
    # stdin_pipe 是 Windows knock 通道专属，POSIX 忽略
    assert spawn_kwargs(stdin_pipe=True) == {"start_new_session": True}


def test_spawn_kwargs_windows(monkeypatch):
    """Windows 分支：creationflags（新进程组+无窗口），stdin_pipe 按需给 PIPE。"""
    import infrastructure.platform_compat as pc

    monkeypatch.setattr(pc, "IS_WINDOWS", True)
    kw = pc.spawn_kwargs()
    assert kw["creationflags"] == 0x200 | 0x8000000
    assert "stdin" not in kw
    kw2 = pc.spawn_kwargs(stdin_pipe=True)
    assert kw2["creationflags"] == 0x200 | 0x8000000
    assert kw2["stdin"] is subprocess.PIPE


@skip_posix
def test_term_pid_posix_liveness(monkeypatch):
    """term_pid POSIX 路径：对真子进程发 TERM 能终结（等价原 os.kill 语义）。"""
    from infrastructure.platform_compat import term_pid

    proc = subprocess.Popen(["sleep", "30"])
    try:
        assert term_pid(proc.pid) is True
        proc.wait(timeout=5)
        assert proc.poll() is not None
    finally:
        proc.kill()


@skip_posix
def test_term_pid_dead_process(monkeypatch):
    """term_pid 对死 pid 返回 False（ProcessLookupError 收口）。"""
    from infrastructure.platform_compat import term_pid

    assert term_pid(999999) is False


def test_pid_alive_windows_branch_monkeypatched(monkeypatch):
    """Windows 分支走 _win_pid_alive（ctypes 路径）——逻辑冒烟。"""
    import infrastructure.platform_compat as pc

    monkeypatch.setattr(pc, "IS_WINDOWS", True)
    # Windows 分支在 mac 上没有 windll——只验证路由到了 _win_pid_alive
    monkeypatch.setattr(pc, "_win_pid_alive", lambda pid: pid == 4242)
    assert pc.pid_alive(4242) is True
    assert pc.pid_alive(1) is False


@skip_posix
def test_send_knock_posix_uses_signal(monkeypatch):
    """POSIX send_knock：SIGUSR2 直发路径（探活失败返回 False）。"""
    import infrastructure.platform_compat as pc

    called = {}
    monkeypatch.setattr(pc.os, "kill", lambda pid, sig: called.update(pid=pid, sig=sig))
    assert pc.send_knock(None, 123) is True
    assert called == {"pid": 123, "sig": getattr(pc.signal, "SIGUSR2")}


def test_send_knock_windows_no_pipe_returns_false(monkeypatch):
    """Windows send_knock：无 stdin 管道（adopted worker）→ False 不炸。"""
    import infrastructure.platform_compat as pc

    monkeypatch.setattr(pc, "IS_WINDOWS", True)
    assert pc.send_knock(None, 123) is False
    # proc 有但 stdin None 同样 False
    fake = type("P", (), {"stdin": None})()
    assert pc.send_knock(fake, 123) is False


def test_send_knock_windows_writes_line(monkeypatch):
    """Windows send_knock：往管道写 KNOCK 行 + flush。"""
    import infrastructure.platform_compat as pc

    writes: list = []

    class _Stdin:
        def write(self, b):
            writes.append(b)

        def flush(self):
            writes.append("flushed")

    fake = type("P", (), {"stdin": _Stdin()})()
    monkeypatch.setattr(pc, "IS_WINDOWS", True)
    assert pc.send_knock(fake, 123) is True
    assert writes == [pc._KNOCK_LINE, "flushed"]


def test_ignore_usr2_boot_window_windows_noop(monkeypatch):
    """Windows boot 窗口守卫：无 SIGUSR2 属性也不炸（整段跳过）。"""
    import infrastructure.platform_compat as pc

    monkeypatch.setattr(pc, "IS_WINDOWS", True)
    pc.ignore_usr2_boot_window()  # 不抛即过


@skip_posix
def test_register_knock_handler_posix_uses_loop(monkeypatch):
    """POSIX：原路径原样——loop.add_signal_handler(SIGUSR2)。"""
    import infrastructure.platform_compat as pc

    got = {}

    class _Loop:
        def add_signal_handler(self, sig, cb):
            got["sig"] = sig

    monkeypatch.setattr(pc, "IS_WINDOWS", False)
    desc = pc.register_knock_handler(_Loop(), lambda: None)
    assert got["sig"] == getattr(pc.signal, "SIGUSR2")
    assert desc == "SIGUSR2"


def test_register_knock_handler_windows_reads_stdin_lines(monkeypatch):
    """Windows：stdin 读线程每收到一行触发一次 set_knock（pytest 环境 stdin
    被捕获替换——patch 成一行 StringIO 验证端到端，EOF 线程自然退出）。"""
    import io

    import infrastructure.platform_compat as pc

    monkeypatch.setattr(pc, "IS_WINDOWS", True)
    calls = []
    done = threading.Event()

    def _set():
        calls.append(1)
        done.set()

    monkeypatch.setattr(pc.sys, "stdin", io.StringIO("KNOCK\n"))
    desc = pc.register_knock_handler(object(), _set)
    assert desc == "stdin-KNOCK"
    assert done.wait(timeout=2), "stdin knock 线程未消费到行"
    assert calls == [1]
