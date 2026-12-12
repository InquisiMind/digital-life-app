"""平台兼容层——引擎 POSIX/Windows 双路径的唯一收口（2026-11-13 Windows 移植）。

设计原则（与既有架构铁律同构）：
- 平台分支只出现在这一层，调用点薄引用——绝不散落 if sys.platform 于业务代码
- **POSIX 路径一行不改**：调用方先判 IS_WINDOWS 再走本层，macOS 行为零风险
- Windows 路径不是降级而是等价实现；语义差异逐函数注明

Windows 语义陷阱（移植期踩过的坑，写死在此防复发）：
1. ``os.kill(pid, 0)`` 在 Windows 上**不是探活，是 TerminateProcess(pid, 0)
   直接杀掉目标**——探活一律走 :func:`pid_alive`。
2. ``os.kill(pid, SIGTERM)`` 在 Windows 上映射 TerminateProcess（硬杀，
   不经任何 signal handler）——「优雅停」语义在 Windows MVP 接受硬杀，
   落库收尾依赖短连接即写即落（本项目 sqlite 全短连接，无损）。
3. ``start_new_session=True`` 在 Windows 上**被静默忽略**（CPython 的 Windows
   实现里这个形参就叫 ``unused_start_new_session``）——不报错，但子进程并没有
   脱离父进程的控制台/进程组，之后按进程组发信号一律落空——spawn 一律走
   :func:`spawn_kwargs`。
4. ``signal.SIGUSR2`` 在 Windows 上**不存在（引用即 AttributeError）**——敲门
   信号号一律引用 :data:`KNOCK_SIGNUM`（Windows 为 None，通道换 stdin-KNOCK）。
   2026-12-12 Windows 体检实锤：敲门接口与启动钩子直接写了 ``signal.SIGUSR2``，
   两处一到 Windows 就炸，整条快路是死的（事件只能等定时轮询）。
5. ``resource`` / ``fcntl`` 等 POSIX 专属模块在 Windows 上**没有**——内存占用、
   文件锁这类需求走本层的等价实现，不在业务代码里 import。
6. ``signal.SIGKILL`` 在 Windows 上同样**不存在**——而且这种错在 mac 上永远
   测不出来（mac 有这个常量，测试全绿）。平台分支**之外**的代码不许引用任何
   POSIX 专属信号/属性，哪怕看起来「Windows 走不到那一行」（2026-12-12 复查：
   :func:`term_tree` 就栽在这——求值发生在分支之前）。
7. PID 复用：Windows 的 PID 回收很快，pid 文件里记的号下次启动很可能已经属于
   别的进程——「记在 pid 文件里的进程还在吗」一律走 :func:`pid_alive` 的
   ``ours=True``（再核一眼进程映像），不能只看活着。
8. TerminateProcess 是**异步**的：它一返回，退出码就已经写上，可进程还在收尾
   （线程撤场、挂起的 I/O 撤销、句柄关闭）——这段时间 :func:`pid_alive` 判「没了」，
   文件、端口却还在它名下。发了终止信号**等它走完**一律用 :func:`pid_gone`
   （等进程对象被系统置为「已终止」），拿 ``pid_alive`` 轮询会提前报成功
   （2026-12-12 云端首跑实锤：收编的 worker 刚发完 TERM 就报「已停止」）。

双端同步约定（zhp 2026-12-12：平台差异尽量模块化）：新代码需要分平台时，
先在本层加函数、调用点薄引用——这样一次改动两端同时生效；不要在业务
代码里新开 ``if sys.platform`` 分叉。tests/test_platform_compat_boundary.py
守着这条线（POSIX 专属名字只允许出现在本层与登记过的存量文件里）。
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import threading
from typing import Any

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

# knock 信号号：POSIX=SIGUSR2；Windows 没有这个信号（None），敲门走 stdin-KNOCK
# 通道（见 register_knock_handler / send_knock）。调用点一律引用本常量——
# 模块 docstring 陷阱 4。
KNOCK_SIGNUM: int | None = getattr(signal, "SIGUSR2", None)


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
            os.startfile(p)  # type: ignore[attr-defined] — 参数列表调用，不经 shell
        elif IS_MACOS:
            subprocess.Popen(["open", p])
        else:
            subprocess.Popen(["xdg-open", p])
    except Exception:
        logger.debug("open_with_system_app failed: %s", p, exc_info=True)


def pid_alive(pid: int, *, ours: bool = False) -> bool:
    """跨平台探活。Windows 上严禁用 os.kill(pid, 0)（那会杀掉目标）。

    Windows 实现：ctypes OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION) +
    GetExitCodeProcess（STILL_ACTIVE 判活）。句柄即取即关，无泄漏。

    ``pid <= 1`` 一律判死：POSIX 的 ``os.kill(0, 0)`` 打的是本进程组、负数是
    成组广播——把它们当「活着」的调用方接下来就会对全系统发信号。

    ``ours=True``：问的是「pid 文件里记下的**自己人**还在吗」——Windows 上再核
    一眼进程映像和本进程是不是同一个可执行文件（PID 回收快，号很容易已被别的
    进程占用；只看活着就会把无关进程当引擎：收编它、或者杀掉它）。POSIX 忽略
    这个参数，行为不变。

    「还在不在」用它；「发了终止信号之后走完没有」用 :func:`pid_gone`——Windows 上
    这两件事有差别（模块 docstring 陷阱 8）。
    """
    if pid <= 1:
        return False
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
    if not _win_pid_alive(pid):
        return False
    return not ours or _win_same_image(pid)


_WIN_QUERY_LIMITED = 0x1000  # PROCESS_QUERY_LIMITED_INFORMATION
_WIN_SYNCHRONIZE = 0x00100000          # 等「进程已终止」这个信号需要这个权限
_WIN_WAIT_OBJECT_0 = 0x0               # WaitForSingleObject 的返回值：对象已有信号


def _win_k32():
    """kernel32 与本函数族用到的 API 的签名（句柄是指针宽度，不设 argtypes 会被截成 32 位）。"""
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    return k32


def _win_pid_alive(pid: int) -> bool:
    import ctypes
    from ctypes import wintypes

    k32 = _win_k32()
    h = k32.OpenProcess(_WIN_QUERY_LIMITED, False, pid)
    if not h:
        return False
    try:
        code = wintypes.DWORD()
        if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
            return False
        # STILL_ACTIVE=259 判活。已知边角：目标恰好以退出码 259 死掉会被判活——
        # 引擎各进程不以这个码退出，接受
        return code.value == 259
    finally:
        k32.CloseHandle(h)


def _win_pid_gone(pid: int) -> bool:
    """Windows：进程是不是已经走完退出（系统把进程对象置为「已终止」）。

    拿带 SYNCHRONIZE 的句柄问一句「有信号了吗」（WaitForSingleObject，等 0 毫秒）：
    有=已终止，这时它打开的文件、占着的端口都已经放掉。退出码在 TerminateProcess
    一发起时就写上了，比这早得多——所以这里不看退出码（看它就是 :func:`pid_alive`）。
    拿不到这种句柄（别人的、受保护的进程）时退回只看退出码；问失败按「还没走完」算
    ——宁可多等，不提前报成功。"""
    import ctypes
    from ctypes import wintypes

    k32 = _win_k32()
    h = k32.OpenProcess(_WIN_SYNCHRONIZE | _WIN_QUERY_LIMITED, False, pid)
    if not h:
        return not _win_pid_alive(pid)
    try:
        return k32.WaitForSingleObject(h, 0) == _WIN_WAIT_OBJECT_0
    finally:
        k32.CloseHandle(h)


def pid_gone(pid: int) -> bool:
    """进程是不是真的走完了——发了终止信号之后「等它退出」用这个。

    和 :func:`pid_alive` 的差别只在 Windows：那个看退出码，TerminateProcess 一发起就
    判「没了」；这个等的是系统把进程对象置为「已终止」，那之后它打开的文件、占着的
    端口才真放干净。停完实例紧接着删它的目录、起它的继任，等的必须是这个（模块
    docstring 陷阱 8）。POSIX 上两者一回事。

    给的是「手里只有 pid」的场合（收编来的 worker）。自己拉起的子进程手里有句柄，
    ``Popen.poll()`` / ``wait()`` 等的本来就是「真走完」，不必绕到这里来。
    """
    if pid <= 1:
        return True
    if IS_WINDOWS:
        return _win_pid_gone(pid)
    return not pid_alive(pid)


def _win_image_path(pid: int) -> str | None:
    """进程映像全路径（QueryFullProcessImageNameW）；进程不在/查不到 → None。"""
    import ctypes
    from ctypes import wintypes

    k32 = _win_k32()
    h = k32.OpenProcess(_WIN_QUERY_LIMITED, False, pid)
    if not h:
        return None
    try:
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(1024)
        if not k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return None
        return buf.value
    finally:
        k32.CloseHandle(h)


def _win_same_image(pid: int) -> bool:
    """pid 的进程映像与本进程是不是同一个文件（大小写/斜杠不敏感）。

    比 ``sys.executable`` 稳：venv 启动器/uv 垫片会把 ``sys.executable`` 指向
    垫片，而真正跑代码的进程映像是基础解释器——同一条 spawn 链拉出来的兄弟
    进程，映像永远和「本进程自己的映像」一致。本进程映像都取不到时不做这层
    核对（按「是自己人」处理，退回只看存活）。
    """
    own = _win_image_path(os.getpid())   # 同一可执行文件、路径形态一致
    if not own:
        return True
    image = _win_image_path(pid)
    return image is not None and os.path.normcase(os.path.normpath(image)) == os.path.normcase(os.path.normpath(own))


def process_command_line(pid: int) -> str | None:
    """取进程的命令行（收养遗留 worker 前核对身份用）。进程不在/查不到 → None。

    POSIX：``ps -p <pid> -o command=``。Windows 没有 ps，也没有现成的系统调用
    （命令行在目标进程的进程环境块里，要跨进程读内存才拿得到）——走 PowerShell 的
    CIM 查询，调用约定与终端工具同源（:func:`shell_command`：输出 UTF-8、退出码
    带回、不弹窗）。每次调用要起一个 PowerShell（冷启动可达数秒），只放在「拉起
    worker 前查一次 pid 文件」这种低频路径上，不要放进轮询。

    2026-12-12 之前调用方（instance_supervisor._try_adopt）直接调 ps 并吞掉所有
    异常——Windows 上永远「不收养」，兜底路径是死的：遗留 worker 活着，新 master
    认不出它，spawn 撞 pid 单例秒退、respawn 空转到 giving up。
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if pid <= 1:
        return None
    if not IS_WINDOWS:
        try:
            r = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True,
                               encoding="utf-8", errors="replace", timeout=5, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        return r.stdout.strip() or None
    argv, decode = shell_command(f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').CommandLine")
    try:
        r = subprocess.run(argv, capture_output=True, timeout=60, check=False, **decode)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    return r.stdout.strip() or None


def iter_process_command_lines() -> list[tuple[int, str]]:
    """列出当前看得到的进程及命令行 ``[(pid, cmdline), …]``。查不到 → 空列表。

    POSIX：``ps -eo pid=,command=``。Windows：CIM 查询，只列 python/pythonw
    （引擎和它的 worker 都是 python 进程；全列一遍再筛太慢），命令行由调用方按
    需要筛。同 :func:`process_command_line`：每次调用起一个 PowerShell，只放在
    「拉起前找一遍同仓库的 master」这种低频路径上。

    脚本里只用单引号：整段脚本是经命令行传给 powershell.exe 的，双引号在那一层
    的转义很脆。
    """
    if not IS_WINDOWS:
        try:
            r = subprocess.run(["ps", "-eo", "pid=,command="], capture_output=True,
                               encoding="utf-8", errors="replace", timeout=5, check=False)
        except (OSError, subprocess.SubprocessError):
            return []
        out = r.stdout if r.returncode == 0 else ""
        rows = []
        for line in out.splitlines():
            head, _sep, rest = line.strip().partition(" ")
            if head.isdigit() and rest.strip():
                rows.append((int(head), rest.strip()))
        return rows
    script = ("Get-CimInstance Win32_Process | "
              "Where-Object { $_.Name -eq 'python.exe' -or $_.Name -eq 'pythonw.exe' } | "
              "ForEach-Object { $_.ProcessId.ToString() + ' ' + $_.CommandLine }")
    argv, decode = shell_command(script)
    try:
        r = subprocess.run(argv, capture_output=True, timeout=60, check=False, **decode)
    except (OSError, subprocess.SubprocessError):
        return []
    if r.returncode != 0:
        return []
    rows = []
    for line in r.stdout.splitlines():
        head, _sep, rest = line.strip().partition(" ")
        if head.isdigit() and rest.strip():
            rows.append((int(head), rest.strip()))
    return rows


def term_pid(pid: int) -> bool:
    """发终止信号。Windows 语义=TerminateProcess 硬杀（见模块 docstring 第 2 条）。"""
    if pid <= 1:
        return False
    try:
        os.kill(pid, signal.SIGTERM)
        return True
    except ProcessLookupError:
        return False
    except OSError as exc:
        logger.debug("term_pid(%s) failed: %s", pid, exc)
        return False


def hard_kill_pid(pid: int) -> bool:
    """硬杀**单个**进程（:func:`term_pid` 的硬版）。

    POSIX=``os.kill(pid, SIGKILL)``（只杀这一个，不碰进程组——与调用方此前
    的写法一致）；Windows=``taskkill /F``（``SIGKILL`` 这个常量在 Windows 上
    不存在，且 TerminateProcess 本就是硬杀，没有更硬的一档）。
    """
    if pid <= 1:
        return False
    if not IS_WINDOWS:
        try:
            os.kill(pid, signal.SIGKILL)
            return True
        except (ProcessLookupError, PermissionError):
            return False
    return hard_kill_tree(pid)


def _console_text(raw: bytes) -> str:
    """Windows 命令行工具的输出转成文本（它按系统的 OEM 代码页输出，中文系统上是 GBK）；
    认不出的字符留着位置，不因为转码再抛一个错。"""
    for encoding in ("oem", "utf-8"):
        try:
            return raw.decode(encoding, errors="replace").strip()
        except LookupError:      # 非 Windows 主机上没有 oem 这个编码名
            continue
    return ""


def hard_kill_tree(pid: int) -> bool:
    """强杀整棵进程树。

    POSIX 调用方（instance_supervisor 等）此语义用 ``os.killpg(pid, SIGKILL)``
    （start_new_session 使 pgid==pid），不走本函数；本函数只服务 Windows 分支
    （taskkill /T 收树）与测试。
    """
    if pid <= 1:
        return False
    if not IS_WINDOWS:
        try:
            os.killpg(pid, signal.SIGKILL)
            return True
        except (ProcessLookupError, PermissionError):
            return False
    try:
        r = subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True, timeout=10, **hidden_console_kwargs(),
        )
    except Exception as exc:
        logger.warning("hard_kill_tree(%s): taskkill 没跑起来: %s", pid, exc)
        return False
    if r.returncode != 0:
        # 为什么没杀掉（「找不到这个号」「拒绝访问」……）只写在 taskkill 自己的输出里。
        # 吞掉它，日志上就只剩一个「说停了、进程还在」的谜
        logger.warning("hard_kill_tree(%s): taskkill 退出码 %s：%s", pid, r.returncode,
                       _console_text(r.stderr or r.stdout))
    return r.returncode == 0


def stop_process_tree(proc: subprocess.Popen, *, grace_s: float) -> None:
    """停一个自己拉起的子进程，连它的子孙一起收掉。

    POSIX 语义=调用方此前的写法原样：TERM → 宽限 ``grace_s`` 秒没退 → KILL
    （只发它自己——连接器默认不另起进程组，历史如此）。
    Windows：terminate 只收直接子进程。模块用 .cmd 包装器启动时，真干活的孙进程
    会成孤儿，还占着 connector.log 的句柄（卸载时数据目录删不掉）→ taskkill /T /F
    整棵树收掉，再等直接子进程落定（returncode 就位、句柄释放）。
    """
    if IS_WINDOWS:
        hard_kill_tree(proc.pid)
        try:
            proc.wait(timeout=10)
        except Exception:
            logger.debug("stop_process_tree: wait after taskkill failed pid=%s", proc.pid, exc_info=True)
        return
    try:
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=grace_s)
    except subprocess.TimeoutExpired:
        proc.kill()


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
    if sys.stdin is None:
        # 无控制台拉起且没人给 stdin（壳拉 master 就是这样）：没有管道可读，这条
        # 快路从头就没启用——不是「父进程死了」，别误导排障；兜底是 parent_watch
        logger.info("knock channel: stdin-KNOCK unavailable (no stdin handle) — events rely on tick")
        return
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


def term_tree(pid: int, *, hard: bool = False) -> bool:
    """给一棵进程树发终止信号（CLI stop / 清残留 pid 的统一入口）。

    POSIX 语义=CLI 此前的写法原样：先发进程组（killpg），组不存在或无权
    再退回单进程（kill）；``hard=True`` 用 SIGKILL。
    Windows 无进程组信号，也没有「软停」可讲：不带 ``/F`` 的 taskkill 只给有
    窗口的进程发关闭消息，对无窗口的 Python 进程必失败——所以 ``hard`` 在
    Windows 上不分软硬，一律 ``taskkill /T /F`` 整棵树收掉（模块 docstring 第 2 条）。
    """
    if pid <= 1:
        return False
    if not IS_WINDOWS:
        # 信号常量只在 POSIX 分支里求值：signal.SIGKILL 在 Windows 上不存在，
        # 写在分支外面就是一到 Windows 就 AttributeError（docstring 陷阱 6）
        sig = signal.SIGKILL if hard else signal.SIGTERM
        try:
            os.killpg(pid, sig)
            return True
        except (ProcessLookupError, PermissionError):
            pass
        try:
            os.kill(pid, sig)
            return True
        except (ProcessLookupError, PermissionError):
            return False
    return hard_kill_tree(pid)


def hidden_console_kwargs() -> dict[str, Any]:
    """拉起「跟着引擎走」的子进程时的平台 kwargs（不另起会话/进程组）。

    Windows：打包版里引擎自己没有控制台（壳以 CREATE_NO_WINDOW 拉起它），它再
    拉起任何控制台程序（PowerShell/taskkill/git/lark-cli…）系统都会新开一个黑窗
    一闪——agent 每跑一条命令闪一次。带上 CREATE_NO_WINDOW 才没有。POSIX 无此
    概念：空字典，行为不变。

    与 :func:`spawn_kwargs` 的分工：那个给「常驻、要脱离父进程组」的子进程
    （实例 worker / 外部模块），会换进程组；这个给一次性的短命子进程，进程组
    关系保持原样（超时/取消时调用方按句柄直接 kill）。
    """
    if not IS_WINDOWS:
        return {}
    return {"creationflags": _CREATE_NO_WINDOW}


def kill_child(proc: subprocess.Popen) -> None:
    """硬杀一个自己拉起的子进程（超时/取消用）。

    Windows 连子孙一起收：命令常经 .cmd / PowerShell 包装器启动，只杀直接子进程
    的话真干活的孙进程会成孤儿（还占着管道句柄）。POSIX 维持调用方的历史行为
    ——只杀直接子进程（后台命令不另起进程组，杀进程组会落空）。
    """
    if IS_WINDOWS:
        hard_kill_tree(proc.pid)
        return
    proc.kill()


def kill_and_drain(proc: subprocess.Popen, drain_s: float = 5.0) -> tuple[Any, Any]:
    """超时/取消后的收尾（想保住已经产出的输出时用）：杀掉子进程（Windows 连
    子孙一起），再把管道里剩的输出读出来。

    为什么不直接 ``proc.kill(); proc.communicate()``：communicate 会等到管道
    关闭为止——脚本自己又拉了后台进程时，占着管道的是孙进程，只杀直接子进程
    之后 communicate() 就永久挂住（``subprocess.run(timeout=…)`` 在 Windows 上
    的超时分支内部正是这么写的）。所以先按平台收树（:func:`kill_child`），读
    输出再带一个上限：到点管道还没关就放弃剩余输出，绝不无限等。

    → ``(stdout, stderr)``；文本/字节模式随 proc。到点管道还没关时，返回到那一刻
    已经读到的部分（读不到的是 None），不假装读完了。
    """
    kill_child(proc)
    try:
        return proc.communicate(timeout=drain_s)
    except subprocess.TimeoutExpired as exc:
        # 占着管道的进程还活着：不再等（也绝不 close 管道——读线程正卡在上面，
        # Windows 上 close 会跟着卡死）。到这一刻已经读到的输出挂在异常对象上，
        # 能救多少救多少——超时前脚本打印了什么，恰恰是最有价值的
        logger.warning("kill_and_drain: output pipes still open %ss after kill (pid=%s) — keeping what was read",
                       drain_s, proc.pid)
        return getattr(exc, "stdout", None), getattr(exc, "stderr", None)


def reveal_in_file_manager(path: str) -> None:
    """在系统文件管理器里定位一个本地路径（设置页「打开技能目录」、导出落桌面后揭示）。

    macOS=访达选中（``open -R``）；Windows=资源管理器里选中它（目录在父级里
    被选中，文件同理）；其余平台=用系统默认应用打开。fire-and-forget，失败
    静默（同 open_with_system_app）。
    """
    p = str(path)
    try:
        if IS_MACOS:
            subprocess.Popen(["open", "-R", p])
        elif IS_WINDOWS:
            # explorer 按自己的规矩解析命令行（不走 CRT 规则）——用官方写法整串传入；
            # Windows 路径不允许含双引号，无需转义
            subprocess.Popen(f'explorer /select,"{p}"')
        else:
            open_with_system_app(p)
    except Exception:
        logger.debug("reveal_in_file_manager failed: %s", p, exc_info=True)


def engine_child_env() -> dict[str, str]:
    """拉起引擎进程时要并入的环境变量（两个拉起点共用：桌面壳、CLI start）。

    Windows 上开 Python 的 UTF-8 模式：引擎里有三十来处不带 encoding 的文本
    读写，以及面向日志/管道的 print——系统默认编码是 cp936/cp1252，中文要么
    乱码要么直接 UnicodeEncodeError。UTF-8 模式让这些位置一律按 UTF-8 走，
    与 macOS/Linux（本就 UTF-8）行为对齐。POSIX 返回空字典：行为不变。
    桌面壳的 Rust 侧同款环境见 mac-app/src/platform（跨语言同一份约定）。

    还把 Python 的字节码缓存挪出安装目录（PYTHONPYCACHEPREFIX）。Python 默认在
    每个包旁边写 __pycache__；Windows 包按用户安装，安装目录用户可写——于是运行
    期间安装目录一直被写，而卸载器只删安装清单里的文件，这些缓存卸完留在原地
    （2026-12-12 读 tauri-bundler 的 NSIS 模板确认：逐文件 Delete + 非递归 RMDir）。
    挪到用户数据区之后安装目录运行期间不被写、卸载即净。必须是绝对路径（相对的
    会跟着 cwd 走），所以拿不到 %LOCALAPPDATA% 就不设、退回默认行为。
    """
    if not IS_WINDOWS:
        return {}
    env = {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    local = os.environ.get("LOCALAPPDATA", "").strip()
    if local:
        env["PYTHONPYCACHEPREFIX"] = os.path.join(local, "DigitalLife", "cache", "bytecode")
    return env


# Windows 上子进程离了就出怪错的系统变量（都不含用户数据/凭据）：
#   SystemRoot/Windir  — 缺了 Winsock 起不来（WSAStartup 报 10091）、ssl 找不到证书库
#   ComSpec/PATHEXT    — 缺了 .cmd/.bat 脚本与按扩展名找程序失效
#   其余               — 用户目录/程序目录/临时目录：脚本读写用户数据的常规落点
_WINDOWS_SYSTEM_ENV_KEYS = frozenset({
    "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "PATHEXT",
    "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA",
    "PROGRAMFILES", "PROGRAMFILES(X86)", "COMMONPROGRAMFILES", "TEMP", "TMP",
})


def windows_system_env() -> dict[str, str]:
    """白名单式子进程环境的平台补齐：Windows 带上系统变量，POSIX 空字典。

    「只放行安全前缀」的子进程环境（如代码执行沙箱）在 Windows 上会把
    SystemRoot 这类系统变量一并滤掉——子进程看着能起，一联网、一读用户目录就
    出各种怪错。调用方在白名单之后并入本函数的返回值即可；POSIX 的前缀表本来
    就够用，返回空，行为不变。
    """
    if not IS_WINDOWS:
        return {}
    return {k: v for k, v in os.environ.items() if k.upper() in _WINDOWS_SYSTEM_ENV_KEYS}


def max_rss_mb() -> int | None:
    """本进程峰值常驻内存（MB），给设置页的运行指标用；取不到返回 None。

    POSIX 走 ``resource.getrusage``（macOS 的 ru_maxrss 单位是字节，Linux 是
    KB——沿用调用方原有换算）；Windows 没有 resource 模块（docstring 陷阱 5），
    走 GetProcessMemoryInfo 的 PeakWorkingSetSize（字节）。
    """
    if IS_WINDOWS:
        return _win_max_rss_mb()
    import resource

    ru = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(ru / 1048576) if IS_MACOS else int(ru / 1024)


def _win_max_rss_mb() -> int | None:
    """Windows 峰值常驻内存（MB）：GetProcessMemoryInfo；取不到返回 None。"""
    import ctypes
    from ctypes import wintypes

    class _ProcessMemoryCounters(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    pmc = _ProcessMemoryCounters()
    pmc.cb = ctypes.sizeof(_ProcessMemoryCounters)
    try:
        k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        psapi = ctypes.windll.psapi  # type: ignore[attr-defined]
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi.GetProcessMemoryInfo.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(_ProcessMemoryCounters), wintypes.DWORD]
        if not psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb):
            return None
    except Exception:
        logger.debug("max_rss_mb: GetProcessMemoryInfo failed", exc_info=True)
        return None
    return int(pmc.PeakWorkingSetSize / 1048576)


def shell_command(command: str) -> tuple[list[str], dict[str, Any]]:
    """terminal 工具的平台执行面：返回 (argv, subprocess 文本解码参数)。

    POSIX：登录态 shell ``-lc``，解码走系统默认（UTF-8 区域）——与历史行为一致。
    Windows：PowerShell。两个坑在这里一次抹平：
      ① 编码——PowerShell 与它拉起的原生命令默认按控制台代码页输出（中文
        Windows 是 GBK、英文是 cp437），与引擎的 UTF-8 对不上 → 脚本开头把
        控制台输出编码声明成 UTF-8，解码侧钉 UTF-8 + replace（坏字节不炸整条命令）。
      ② 退出码——``powershell -Command`` 对原生命令的非零退出码可能只回 0/1 →
        脚本结尾把 ``$LASTEXITCODE`` 原样带回，agent 据 exit_code 判成败不失真。
    """
    if not IS_WINDOWS:
        shell = "/bin/zsh" if os.path.exists("/bin/zsh") else "/bin/sh"
        return [shell, "-lc", command], {"text": True}
    script = (
        # 控制台句柄可能不存在（无控制台拉起）——声明失败不致命，只是退回系统编码
        "try { [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false) } catch {};"
        " $OutputEncoding = [System.Text.UTF8Encoding]::new($false);"
        " $global:LASTEXITCODE = 0;\n"
        f"{command}\n"
        "if ($global:LASTEXITCODE -ne 0) { exit $global:LASTEXITCODE }"
        " elseif (-not $?) { exit 1 }\n"
    )
    return ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script], {
        **hidden_console_kwargs(),
        "encoding": "utf-8", "errors": "replace",
    }
