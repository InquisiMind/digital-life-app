"""平台兼容层——引擎 POSIX/Windows 双路径的唯一收口（2026-11-13 Windows 移植）。

设计原则（与既有架构铁律同构）：
- 平台分支只出现在这一层，调用点薄引用——绝不散落 if sys.platform 于业务代码
- **POSIX 路径一行不改**：调用方先判 IS_WINDOWS 再走本层，macOS 行为零风险
- Windows 路径不是降级而是等价实现；语义差异逐函数注明

Windows 三大语义陷阱（移植期踩过的坑，写死在此防复发）：
1. ``os.kill(pid, 0)`` 在 Windows 上**不是探活，是 TerminateProcess(pid, 0)
   直接杀掉目标**——探活一律走 :func:`pid_alive`。
2. ``os.kill(pid, SIGTERM)`` 在 Windows 上映射 TerminateProcess（硬杀，
   不经任何 signal handler）——「优雅停」语义在 Windows MVP 接受硬杀，
   落库收尾依赖短连接即写即落（本项目 sqlite 全短连接，无损）。
3. ``start_new_session=True`` 在 Windows Popen 上直接 TypeError——spawn
   一律走 :func:`spawn_kwargs`。
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import threading

logger = logging.getLogger(__name__)

IS_WINDOWS = sys.platform == "win32"
IS_MACOS = sys.platform == "darwin"

# Windows Popen creationflags（start_new_session 的等价物）：
# - CREATE_NEW_PROCESS_GROUP(0x200)：独立 Ctrl-C/Ctrl-Break 组，等价「脱离父进程组」
# - CREATE_NO_WINDOW(0x08000000)：服务进程不弹控制台黑窗（壳 spawn 场景必须）
_CREATE_NEW_PROCESS_GROUP = 0x200
_CREATE_NO_WINDOW = 0x8000000

# stdin knock 协议（Windows 的 SIGUSR2 等价通道）：
# master spawn worker 时 stdin=PIPE，worker 起守护线程逐行读；master 侧
# signal_process 往管道写一行 "KNOCK\n" 即完成敲门。跨进程、零依赖、
# 与 SIGUSR2 语义严格同构（set knock_event 打断等待拍，风暴由 wait+clear 合并）。
_KNOCK_LINE = b"KNOCK\n"


def open_with_system_app(path: str) -> None:
    """用系统默认应用打开本地文件（007 切片A：对话窗口「交给系统应用打开」）。

    macOS=open / Linux=xdg-open / Windows=os.startfile——参数列表调用，
    绝不经 shell（T037 安全契约；范围白名单校验在调用方：已登记附件或
    本实例 uploads 内，FR-032）。fire-and-forget：打开失败静默（调用方
    已先验证文件存在，这里不阻塞 UI 请求）。
    """
    p = str(path)
    try:
        if IS_WINDOWS:
            os.startfile(p)  # type: ignore[attr-defined]  # noqa: S606 — 无 shell 参数
        elif IS_MACOS:
            subprocess.Popen(["open", p])
        else:
            subprocess.Popen(["xdg-open", p])
    except Exception:
        logger.debug("open_with_system_app failed: %s", p, exc_info=True)


def pid_alive(pid: int) -> bool:
    """跨平台探活。Windows 上严禁用 os.kill(pid, 0)（那会杀掉目标）。

    Windows 实现：ctypes OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION) +
    GetExitCodeProcess（STILL_ACTIVE 判活）。句柄即取即关，无泄漏。
    """
    if not IS_WINDOWS:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True  # 进程存在但无权发信号 → 也是活着
        except OSError:
            return False
    return _win_pid_alive(pid)


def _win_pid_alive(pid: int) -> bool:
    import ctypes
    from ctypes import wintypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return False
    try:
        code = wintypes.DWORD()
        if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
            return False
        return code.value == STILL_ACTIVE
    finally:
        k32.CloseHandle(h)


def term_pid(pid: int) -> bool:
    """发终止信号。Windows 语义=TerminateProcess 硬杀（见模块 docstring 第 2 条）。"""
    try:
        os.kill(pid, signal.SIGTERM)
        return True
    except ProcessLookupError:
        return False
    except OSError as exc:
        logger.debug("term_pid(%s) failed: %s", pid, exc)
        return False


def hard_kill_tree(pid: int) -> bool:
    """强杀整棵进程树。

    POSIX 调用方（instance_supervisor 等）此语义用 ``os.killpg(pid, SIGKILL)``
    （start_new_session 使 pgid==pid），不走本函数；本函数只服务 Windows 分支
    （taskkill /T 收树）与测试。
    """
    if not IS_WINDOWS:
        try:
            os.killpg(pid, signal.SIGKILL)
            return True
        except (ProcessLookupError, PermissionError):
            return False
    try:
        r = subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True, timeout=10,
        )
        return r.returncode == 0
    except Exception as exc:
        logger.debug("hard_kill_tree(%s) failed: %s", pid, exc)
        return False


def spawn_kwargs(*, stdin_pipe: bool = False) -> dict:
    """跨进程 spawn 的平台 kwargs。POSIX=start_new_session；Windows=creationflags。

    ``stdin_pipe=True``：Windows 下需要开 stdin 管道（knock 通道），POSIX 忽略。
    """
    if not IS_WINDOWS:
        return {"start_new_session": True}
    kw: dict = {"creationflags": _CREATE_NEW_PROCESS_GROUP | _CREATE_NO_WINDOW}
    if stdin_pipe:
        kw["stdin"] = subprocess.PIPE
    return kw


def ignore_usr2_boot_window() -> None:
    """boot 竞态防护（gateway/main.py）：SIGUSR2 在 handler 注册前按 IGN 处理。

    Windows 无 SIGUSR2 属性（import 时引用即 AttributeError）——整段跳过，
    boot 窗口的 knock 由 cron loop「先 tick 再等拍」天然兜底（两平台一致）。
    """
    if IS_WINDOWS:
        return
    signal.signal(signal.SIGUSR2, signal.SIG_IGN)  # type: ignore[attr-defined]


def register_knock_handler(loop, set_knock) -> str:
    """注册 knock 接收端（master 与实例 worker 共用此入口）。

    POSIX：asyncio loop 的 SIGUSR2 handler（原路径原样）。
    Windows：SIGUSR2/add_signal_handler 均不存在 → 守护线程逐行读 stdin，
    每收到一行（master 侧 :func:`send_knock` 写入）即 ``set_knock()``。
    线程随进程生死，stdin 关闭（父死）时自然退出——与 parent_watch 语义互补。

    返回通道描述（日志用）。
    """
    if not IS_WINDOWS:
        loop.add_signal_handler(signal.SIGUSR2, set_knock)  # type: ignore[attr-defined]
        return "SIGUSR2"
    threading.Thread(
        target=_stdin_knock_loop, args=(set_knock,), name="knock-stdin", daemon=True,
    ).start()
    return "stdin-KNOCK"


def _stdin_knock_loop(set_knock) -> None:
    logger.info("knock channel: stdin-KNOCK armed (Windows)")
    try:
        for _line in sys.stdin:
            if _line.strip():
                set_knock()
    except Exception:
        pass
    logger.info("knock channel: stdin closed (parent gone)")


def send_knock(proc: subprocess.Popen | None, pid: int) -> bool:
    """跨进程敲门。POSIX=信号直发；Windows=往 spawn 时预留的 stdin 管道写行。

    Windows 下无 proc 句柄（adopted worker 等）返回 False——knock 快路失效，
    事件由实例进程巡队列 tick 兜底（推+拉双保险的「拉」半边），绝不丢事。
    """
    if not IS_WINDOWS:
        try:
            os.kill(pid, signal.SIGUSR2)  # type: ignore[attr-defined]
            return True
        except (ProcessLookupError, PermissionError, OSError):
            return False
    if proc is None or proc.stdin is None:
        logger.debug("send_knock: no stdin pipe (pid=%s) — grid tick will pick up", pid)
        return False
    try:
        proc.stdin.write(_KNOCK_LINE)
        proc.stdin.flush()
        return True
    except (OSError, ValueError):
        # 管道已断（worker 退出中）——兜底巡队照常
        return False
