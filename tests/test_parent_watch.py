"""父进程死亡守护契约测试（2026-11-08 壳-引擎完全收拢，zhp 拍板）。

不变量：
  1. PPID 变 1（父死被 launchd 收养）→ 自发 SIGTERM 给自己（走既有优雅收尾）
  2. 父健在 → 不触发
  3. TERM 发出后优雅收尾超时 → os._exit 强杀兜底（绝不无限挂活）

⚠ 守护线程纪律（2026-11-09 竞态事故根修）：每个测试起线程必须用 stop Event
收尾 join——泄漏的轮询线程会在后续测试的 patch 窗口内读到 patched
getppid()==1 误触发，patch 还原后才醒 → 真 os._exit(0) 无痕杀死 pytest
（exit 0、无摘要、日志截半行；上午两次全绿纯属竞态运气）。
"""
from __future__ import annotations

import os
import sys
import signal
import threading
import time
from unittest.mock import patch

import pytest

from gateway.parent_watch import watch_parent_and_die

# PPID==1 判据是 POSIX 专属（Windows 父死 PPID 不变，生产走 env 轮询路径，
# 见 _parent_dead / test_windows_env_polling）——mock getppid 的用例仅 POSIX 跑
_skip_win = pytest.mark.skipif(sys.platform == "win32",
                               reason="PPID==1 判据为 POSIX 专属；Windows 走 env 轮询路径")


def _wait(pred, timeout_s: float = 3.0) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return False


@_skip_win
def test_orphan_sends_sigterm_to_self():
    """不变量①：PPID=1 → SIGTERM 发给自己。

    ⚠ 守护线程发完 TERM 会进兜底循环并以 os._exit 收尾——必须 patch
    _GRACE_S 缩短 + os._exit 捕获 + stop Event join 收尾，否则真 _exit
    会在兜底超时后杀掉整个 pytest 进程（2026-11-08/09 两次实证）。
    """
    import gateway.parent_watch as pw
    sent: list[tuple[int, int]] = []
    exited: list[int] = []
    stop = threading.Event()
    with patch.object(pw, "_GRACE_S", 0.05), \
         patch("gateway.parent_watch.os.getppid", lambda: 1), \
         patch("gateway.parent_watch.os.kill", lambda pid, sig: sent.append((pid, sig))), \
         patch("gateway.parent_watch.os._exit", lambda code: exited.append(code)):
        thread = watch_parent_and_die(poll_s=0.01, stop=stop)
        assert _wait(lambda: bool(sent)), "孤儿判定未触发 SIGTERM"
        thread.join(timeout=3)   # 兜底循环走完（_exit 已捕获），线程收尾
    assert sent[0] == (os.getpid(), signal.SIGTERM)
    assert exited, "兜底循环未按设计收尾（线程悬空=真 _exit 杀 pytest）"
    assert not thread.is_alive()


@_skip_win
def test_parent_alive_does_not_fire():
    """不变量②：父健在 → 短窗口内零信号。线程必须 stop+join 收尾不留僵尸。"""
    sent: list[tuple[int, int]] = []
    stop = threading.Event()
    with patch("gateway.parent_watch.os.getppid", lambda: 424242), \
         patch("gateway.parent_watch.os.kill", lambda pid, sig: sent.append((pid, sig))):
        thread = watch_parent_and_die(poll_s=0.02, stop=stop)
        time.sleep(0.3)   # 覆盖数十个轮询周期
        stop.set()
        thread.join(timeout=2)
    assert sent == []
    assert not thread.is_alive()


@_skip_win
def test_grace_timeout_hard_exits():
    """不变量③：TERM 后未退出（patch sleep 前进时钟模拟卡死）→ os._exit 强杀。"""
    import gateway.parent_watch as pw
    killed = []
    stop = threading.Event()
    with patch.object(pw, "_GRACE_S", 0.05), \
         patch("gateway.parent_watch.os.getppid", lambda: 1), \
         patch("gateway.parent_watch.os.kill",
               lambda pid, sig: None), \
         patch("gateway.parent_watch.os._exit",
               lambda code: killed.append(code)):
        thread = watch_parent_and_die(poll_s=0.01, stop=stop)
        assert _wait(lambda: bool(killed)), "优雅收尾超时未强杀"
        thread.join(timeout=2)
    assert not thread.is_alive()


@_skip_win
def test_stop_event_halts_watchdog():
    """不变量④：stop 置位 → 轮询线程退出（收拢机制的测试卫生契约）。"""
    stop = threading.Event()
    with patch("gateway.parent_watch.os.getppid", lambda: 424242):
        thread = watch_parent_and_die(poll_s=0.01, stop=stop)
        stop.set()
        thread.join(timeout=2)
    assert not thread.is_alive()


def test_windows_env_polling(monkeypatch):
    """Windows 判据契约（生产 _parent_dead 的 env 轮询路径）。

    父 pid 死（探活 False）→ 孤儿成立；父健在/无 env（直跑）→ 不触发。
    """
    if sys.platform != "win32":
        pytest.skip("Windows 判据路径仅在 win32 上跑（POSIX 探活语义不同）")
    from gateway.parent_watch import _parent_dead

    monkeypatch.setenv("DIGITAL_LIFE_PARENT_PID", "999999")   # 必死 pid
    assert _parent_dead() is True
    monkeypatch.setenv("DIGITAL_LIFE_PARENT_PID", str(os.getpid()))
    assert _parent_dead() is False
    monkeypatch.delenv("DIGITAL_LIFE_PARENT_PID", raising=False)
    assert _parent_dead() is False   # 无 env = 不武装（测试/直跑豁免）
