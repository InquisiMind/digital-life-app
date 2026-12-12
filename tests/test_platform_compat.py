"""平台兼容层（infrastructure/platform_compat.py）——Windows 移植的收口面。

POSIX 分支在 Mac 上真路径验证；Windows 分支 mock IS_WINDOWS 验证逻辑与
陷阱防复发（os.kill(pid,0) 在 Windows=杀进程，是移植期最危险的一颗雷）。
"""
from __future__ import annotations

import os
import signal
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
def test_pid_gone_posix_real_paths():
    """POSIX：走完没有 = 进程在不在。自己拉起的子进程没收割之前是僵尸——算没走完。"""
    from infrastructure.platform_compat import pid_gone

    assert pid_gone(os.getpid()) is False
    assert pid_gone(999999) is True
    # 0 / 1 永远不当成「一个要等的进程」
    assert pid_gone(0) is True and pid_gone(1) is True
    proc = subprocess.Popen(["sleep", "30"])
    try:
        assert pid_gone(proc.pid) is False
        proc.kill()
        proc.wait(timeout=5)              # 收割了才算走完
        assert pid_gone(proc.pid) is True
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def _fake_kernel32(monkeypatch, *, wait_result, exit_code, waitable=True, exists=True):
    """装一个够用的 kernel32 替身（Windows 分支在 mac 上没有 windll）；→ 状态字典，
    用例里可以直接改。waitable=False：拿得到只读句柄、拿不到能等的（SYNCHRONIZE）句柄。"""
    import infrastructure.platform_compat as pc

    state = {"wait": wait_result, "exit_code": exit_code, "access": None}

    class _K32:
        def OpenProcess(self, access, _inherit, _pid):
            state["access"] = access
            if not exists or (access != pc._WIN_QUERY_LIMITED and not waitable):
                return 0
            return object()

        def WaitForSingleObject(self, _handle, _ms):
            return state["wait"]

        def GetExitCodeProcess(self, _handle, out):
            out._obj.value = state["exit_code"]
            return 1

        def CloseHandle(self, _handle):
            return 1

    monkeypatch.setattr(pc, "IS_WINDOWS", True)
    monkeypatch.setattr(pc, "_win_k32", lambda: _K32())
    return state


def test_pid_gone_windows_waits_for_the_process_object_not_the_exit_code(monkeypatch):
    """TerminateProcess 一发起，退出码就写上，进程却还在收尾（线程撤场、挂起的 I/O、
    句柄）——文件、端口还在它名下。这时 pid_alive 已经说「没了」，pid_gone 必须说
    「还没走完」：停实例、删目录等的是后者（2026-12-12 云端首跑实锤）。"""
    import infrastructure.platform_compat as pc

    state = _fake_kernel32(monkeypatch, wait_result=0x102, exit_code=15)   # 退出码已写、对象还没信号
    assert pc.pid_alive(4242) is False            # 只看退出码：已经「没了」
    assert pc.pid_gone(4242) is False             # 等的是系统收完尾：还没走完
    assert state["access"] == pc._WIN_SYNCHRONIZE | pc._WIN_QUERY_LIMITED   # 要的是能等的句柄

    state["wait"] = pc._WIN_WAIT_OBJECT_0         # 系统收完尾了
    assert pc.pid_gone(4242) is True


def test_pid_gone_windows_falls_back_to_the_exit_code_without_a_waitable_handle(monkeypatch):
    """拿不到能等的句柄（别人的、受保护的进程）：退回只看退出码，不在这种进程上卡死。"""
    import infrastructure.platform_compat as pc

    state = _fake_kernel32(monkeypatch, wait_result=0x102, exit_code=259, waitable=False)
    assert pc.pid_gone(4242) is False             # STILL_ACTIVE：还活着
    state["exit_code"] = 0
    assert pc.pid_gone(4242) is True
    assert pc.pid_gone(1) is True and pc.pid_gone(0) is True


def test_hard_kill_tree_says_why_taskkill_did_not_kill(monkeypatch, caplog):
    """taskkill 没杀掉：原因（「找不到这个号」「拒绝访问」……）只在它自己的输出里。
    吞掉它，日志上就只剩一个「说停了、进程还在」的谜。"""
    import infrastructure.platform_compat as pc

    monkeypatch.setattr(pc, "IS_WINDOWS", True)

    class _R:
        returncode = 128
        stderr = b'ERROR: The process "4242" not found.\r\n'
        stdout = b""

    monkeypatch.setattr(pc.subprocess, "run", lambda *a, **k: _R())
    with caplog.at_level("WARNING"):
        assert pc.hard_kill_tree(4242) is False
    assert "退出码 128" in caplog.text and 'process "4242" not found' in caplog.text
    # 同一条路：CLI 的整树硬杀在 Windows 上也是它，不再另抄一份
    with caplog.at_level("WARNING"):
        assert pc.term_tree(4242, hard=True) is False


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


# ───────────────── 2026-12-12 Windows 体检补齐面 ─────────────────


def test_knock_signum_matches_platform():
    """敲门信号号常量=本平台的 SIGUSR2（Windows 没有这个信号 → None）。

    调用点一律引用 KNOCK_SIGNUM：Windows 上写 signal.SIGUSR2 引用即 AttributeError，
    敲门接口与启动钩子曾因此整条快路是死的。"""
    import signal

    import infrastructure.platform_compat as pc

    assert pc.KNOCK_SIGNUM == getattr(signal, "SIGUSR2", None)


def test_engine_child_env_posix_empty(monkeypatch):
    """POSIX：不追加任何环境（行为不变）。"""
    import infrastructure.platform_compat as pc

    monkeypatch.setattr(pc, "IS_WINDOWS", False)
    assert pc.engine_child_env() == {}


def test_engine_child_env_windows_utf8_mode(monkeypatch):
    """Windows：拉起引擎时开 Python UTF-8 模式（中文日志/配置不乱码不炸）。"""
    import infrastructure.platform_compat as pc

    monkeypatch.setattr(pc, "IS_WINDOWS", True)
    monkeypatch.setenv("LOCALAPPDATA", r"C:\Users\zhp\AppData\Local")
    assert pc.engine_child_env() == {
        "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
        # 字节码缓存挪出安装目录：安装目录运行期间不被写，卸载才卸得净
        "PYTHONPYCACHEPREFIX": os.path.join(r"C:\Users\zhp\AppData\Local", "DigitalLife", "cache", "bytecode")}


def _rust_function_body(source: str, name: str) -> str:
    """Rust 源码里 `fn name` 的函数体（到第一个顶格 `}` 为止）。"""
    start = source.index(f"fn {name}(")
    return source[start:source.index("\n}", start)]


def test_engine_env_is_the_same_contract_on_both_launch_sides(monkeypatch):
    """引擎环境是跨语言的两份：拉起引擎的两个起点——桌面壳（Rust 的 platform::engine_env）
    和 CLI start（Python 的 engine_child_env）——给引擎的必须一致。谁多给/少给一个键，
    壳启动和命令行启动就不是同一种行为（契约见 specs/mac-app-module-map.md 的 C12）。
    两边各写各的、编译器帮不上忙，所以拿 Rust 源码直接对账。"""
    import ntpath
    import re
    from pathlib import Path

    import infrastructure.platform_compat as pc

    shell_dir = Path(__file__).resolve().parents[1] / "mac-app" / "src" / "platform"
    windows_src = (shell_dir / "windows.rs").read_text(encoding="utf-8")
    windows_rs = _rust_function_body(windows_src, "engine_env")
    windows_prefix = _rust_function_body(windows_src, "pycache_prefix")     # 缓存目录在这里拼
    macos_rs = _rust_function_body((shell_dir / "macos.rs").read_text(encoding="utf-8"), "engine_env")
    cache_dir = r"\DigitalLife\cache\bytecode"     # 两边路径分隔符各写各的，对账只比目录层级

    monkeypatch.setattr(pc, "IS_WINDOWS", False)    # macOS：两边都不补，行为不变
    assert "Vec::new()" in macos_rs
    assert pc.engine_child_env() == {}

    monkeypatch.setattr(pc, "IS_WINDOWS", True)     # Windows：键、定值、缓存目录都要对上
    monkeypatch.setenv("LOCALAPPDATA", r"C:\Users\u\AppData\Local")
    engine_side = pc.engine_child_env()

    assert set(re.findall(r'"(PYTHON[A-Z0-9_]+)"', windows_rs)) == set(engine_side)
    assert re.search(r'"PYTHONUTF8", "1"', windows_rs) and engine_side["PYTHONUTF8"] == "1"
    assert re.search(r'"PYTHONIOENCODING", "utf-8"', windows_rs)
    assert engine_side["PYTHONIOENCODING"] == "utf-8"
    assert cache_dir in windows_prefix
    assert engine_side["PYTHONPYCACHEPREFIX"].replace("/", "\\").endswith(cache_dir)
    assert ntpath.isabs(engine_side["PYTHONPYCACHEPREFIX"])    # 必须绝对路径（相对的会跟着 cwd 走）


def test_engine_child_env_skips_the_cache_prefix_without_an_absolute_base(monkeypatch):
    """PYTHONPYCACHEPREFIX 是相对路径时跟着 cwd 走——拼不出绝对路径就整个不设，
    退回 Python 的默认行为（宁可在安装目录留缓存，也不能让缓存位置飘）。"""
    import infrastructure.platform_compat as pc

    monkeypatch.setattr(pc, "IS_WINDOWS", True)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    assert pc.engine_child_env() == {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    monkeypatch.setenv("LOCALAPPDATA", "   ")
    assert "PYTHONPYCACHEPREFIX" not in pc.engine_child_env()


@skip_posix
def test_shell_command_posix_login_shell_real_run():
    """POSIX 真路径：登录态 shell -lc + 系统默认解码，中文原样回来。"""
    import infrastructure.platform_compat as pc

    argv, decode = pc.shell_command("echo 你好-终端")
    assert argv[0] in ("/bin/zsh", "/bin/sh") and argv[1] == "-lc" and argv[2] == "echo 你好-终端"
    assert decode == {"text": True}
    out = subprocess.run(argv, capture_output=True, timeout=20, **decode)
    assert out.stdout.strip() == "你好-终端"


def test_shell_command_windows_powershell_contract(monkeypatch):
    """Windows：PowerShell + NonInteractive；脚本含 UTF-8 声明与退出码带回；
    解码钉 UTF-8 + replace。"""
    import infrastructure.platform_compat as pc

    monkeypatch.setattr(pc, "IS_WINDOWS", True)
    argv, decode = pc.shell_command("git status")
    assert argv[:4] == ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command"]
    script = argv[4]
    assert "UTF8Encoding" in script                       # ① 输出编码声明
    assert "\ngit status\n" in script                     # 用户命令独占一行（不被拼接改义）
    assert "exit $global:LASTEXITCODE" in script          # ② 原生退出码原样带回
    assert decode == {
        "encoding": "utf-8", "errors": "replace",
        "creationflags": pc._CREATE_NO_WINDOW,             # ③ 不弹黑窗（打包版引擎无控制台）
    }


def test_hidden_console_kwargs(monkeypatch):
    """一次性短命子进程的窗口语义：Windows=CREATE_NO_WINDOW（引擎无控制台，裸拉
    PowerShell/git 会弹黑窗）；POSIX=空字典，行为不变。"""
    import infrastructure.platform_compat as pc

    monkeypatch.setattr(pc, "IS_WINDOWS", False)
    assert pc.hidden_console_kwargs() == {}
    monkeypatch.setattr(pc, "IS_WINDOWS", True)
    assert pc.hidden_console_kwargs() == {"creationflags": pc._CREATE_NO_WINDOW}


@skip_posix
def test_kill_child_posix_kills_the_direct_child_only():
    """POSIX 历史行为不变：只杀直接子进程（后台命令不另起进程组，杀进程组会落空）。"""
    from infrastructure.platform_compat import kill_child

    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    kill_child(proc)
    assert proc.wait(timeout=10) < 0  # 负返回码=死于信号（SIGKILL）


def test_kill_child_windows_takes_the_whole_tree(monkeypatch):
    """Windows 连子孙一起收（.cmd/PowerShell 包装器的孙进程否则成孤儿）。"""
    import infrastructure.platform_compat as pc

    seen = []
    monkeypatch.setattr(pc, "IS_WINDOWS", True)
    monkeypatch.setattr(pc, "hard_kill_tree", lambda pid: seen.append(pid) or True)

    class _Proc:
        pid = 4321

        def kill(self):  # Windows 分支不该走到这里
            raise AssertionError("Windows 上不应只杀直接子进程")

    pc.kill_child(_Proc())
    assert seen == [4321]


def test_max_rss_mb_posix_real():
    """POSIX 真路径：峰值常驻内存是个正整数（MB）。"""
    from infrastructure.platform_compat import max_rss_mb

    rss = max_rss_mb()
    assert isinstance(rss, int) and rss > 0


def test_max_rss_mb_windows_routes_to_ctypes(monkeypatch):
    """Windows 分支路由到 _win_max_rss_mb（不在业务代码里 import resource）。"""
    import infrastructure.platform_compat as pc

    monkeypatch.setattr(pc, "IS_WINDOWS", True)
    monkeypatch.setattr(pc, "_win_max_rss_mb", lambda: 4321)
    assert pc.max_rss_mb() == 4321
    monkeypatch.setattr(pc, "_win_max_rss_mb", lambda: None)  # 取得到 None 也不炸
    assert pc.max_rss_mb() is None


@skip_posix
def test_reveal_in_file_manager_mac_uses_open_r(monkeypatch):
    """macOS：访达选中（open -R）——与调用方原写法一致。"""
    import infrastructure.platform_compat as pc

    calls: list = []
    monkeypatch.setattr(pc.subprocess, "Popen", lambda *a, **k: calls.append(a[0]))
    pc.reveal_in_file_manager("/tmp/some-skill-dir")
    assert calls == [["open", "-R", "/tmp/some-skill-dir"]]


def test_reveal_in_file_manager_windows_uses_explorer_select(monkeypatch):
    """Windows：资源管理器里选中（explorer /select,"路径"）。"""
    import infrastructure.platform_compat as pc

    monkeypatch.setattr(pc, "IS_WINDOWS", True)
    monkeypatch.setattr(pc, "IS_MACOS", False)
    calls: list = []
    monkeypatch.setattr(pc.subprocess, "Popen", lambda *a, **k: calls.append(a[0]))
    pc.reveal_in_file_manager(r"C:\Users\u\skills\demo")
    assert calls == ['explorer /select,"C:\\Users\\u\\skills\\demo"']


def test_reveal_in_file_manager_other_opens_with_system_app(monkeypatch):
    """其余平台：退回系统默认应用打开（不静默丢弃入口）。"""
    import infrastructure.platform_compat as pc

    monkeypatch.setattr(pc, "IS_WINDOWS", False)
    monkeypatch.setattr(pc, "IS_MACOS", False)
    calls: list = []
    monkeypatch.setattr(pc, "open_with_system_app", lambda p: calls.append(p))
    pc.reveal_in_file_manager("/opt/skills/demo")
    assert calls == ["/opt/skills/demo"]


@skip_posix
def test_term_tree_posix_real_process_group():
    """POSIX 真路径：先发进程组（新 session 的子进程 pgid==pid），TERM 能收掉。"""
    import subprocess as sp

    from infrastructure.platform_compat import term_tree

    proc = sp.Popen(["sleep", "30"], start_new_session=True)
    try:
        assert term_tree(proc.pid) is True
        proc.wait(timeout=5)
        assert proc.poll() is not None
    finally:
        proc.kill()
    assert term_tree(999999) is False       # 组和进程都不存在 → False


def test_term_tree_windows_taskkill_flags(monkeypatch):
    """Windows：不分软硬，一律 taskkill /T /F（不带 /F 只对有窗口的进程发关闭消息，
    对无窗口的 Python 进程必失败；Windows 也没有「优雅停」这一档）。"""
    import infrastructure.platform_compat as pc

    monkeypatch.setattr(pc, "IS_WINDOWS", True)
    seen: list = []

    class _R:
        returncode = 0

    monkeypatch.setattr(pc.subprocess, "run",
                        lambda args, **k: seen.append(args) or _R())
    assert pc.term_tree(777) is True
    assert pc.term_tree(777, hard=True) is True
    assert seen == [["taskkill", "/PID", "777", "/T", "/F"]] * 2


class _StubProc:
    pid = 777

    def wait(self, timeout=None):
        return 0

    def communicate(self, timeout=None):
        return (b"", b"")


def test_windows_hard_paths_never_touch_posix_only_signal_consts(monkeypatch):
    """Windows 分支不许碰任何 POSIX 专属信号常量——哪怕「看起来 Windows 走不到那一行」。

    2026-12-12 复查实锤：term_tree 在平台分支**之前**求值 ``signal.SIGKILL``，
    mac 上常量都在、测试全绿，一到 Windows 即 AttributeError。所以这里把
    IS_WINDOWS 拨过去还不够，还要把 Windows 没有的常量真的拿走——还绿才算数。
    """
    import signal
    import subprocess

    import infrastructure.platform_compat as pc

    monkeypatch.setattr(pc, "IS_WINDOWS", True)
    # raising=False（删不到/设不到就跳过）：这些名字在 Windows 的 Python 里本来就不存在，
    # 而 monkeypatch 默认「属性不存在就报错」——带着默认值写，这条测试在 Windows 上
    # 走不到它要验的地方，先在准备阶段 AttributeError（2026-12-12 推送前独立审查抓到）
    for name in ("SIGKILL", "SIGUSR1", "SIGUSR2", "SIGHUP", "SIGCHLD"):
        monkeypatch.delattr(signal, name, raising=False)
    monkeypatch.setattr(pc.os, "killpg", None, raising=False)    # Windows 没有 killpg：真调到就 TypeError
    monkeypatch.setattr(subprocess, "run", lambda args, **k: _R_ok())
    proc = _StubProc()
    assert pc.term_tree(777) is True
    assert pc.term_tree(777, hard=True) is True
    assert pc.hard_kill_pid(777) is True
    assert pc.hard_kill_tree(777) is True
    assert pc.stop_process_tree(proc, grace_s=1) is None
    assert pc.kill_child(proc) is None
    assert pc.kill_and_drain(proc) == (b"", b"")


def _R_ok():
    class _R:
        returncode = 0

    return _R()


@skip_posix
def test_pid_family_refuses_non_positive_pids():
    """pid<=1 一律不探活、不发信号：POSIX 的 kill(0, 0) 打的是本进程组、负数是
    成组广播——绝不能被当成「这是我们的进程」。"""
    from infrastructure.platform_compat import (
        hard_kill_pid, hard_kill_tree, pid_alive, term_pid, term_tree,
    )

    for bad in (0, -1, -999):
        assert pid_alive(bad) is False
        assert pid_alive(bad, ours=True) is False
        assert term_pid(bad) is False
        assert hard_kill_pid(bad) is False
        assert hard_kill_tree(bad) is False
        assert term_tree(bad) is False
        assert term_tree(bad, hard=True) is False


@skip_posix
def test_pid_alive_ours_is_a_noop_on_posix():
    """POSIX 路径行为不变：ours 只是给 Windows 核映像用的参数，这边不看。"""
    from infrastructure.platform_compat import pid_alive

    proc = subprocess.Popen(["sleep", "30"])
    try:
        assert pid_alive(proc.pid) is True
        assert pid_alive(proc.pid, ours=True) is True
    finally:
        proc.kill()
        proc.wait(timeout=5)


def _kill_group(pgid: int) -> None:
    """收掉本测试自己拉的那一组进程（已经全没了就什么都不做）。"""
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _wait_for_group_size(pgid: int, want: int, timeout: float = 10.0) -> None:
    """等同组进程数到 want（孙进程得真的已经生出来，后面的断言才有意义）。"""
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        n = len(subprocess.run(["pgrep", "-g", str(pgid)], capture_output=True, text=True).stdout.split())
        if n >= want:
            return
        time.sleep(0.05)
    raise AssertionError(f"进程组 {pgid} 没长到 {want} 个进程")


@skip_posix
def test_kill_and_drain_collects_output_after_killing_the_child(tmp_path):
    """没有孙进程占管道时：杀掉后管道立刻关，已产出的输出完整读回。"""
    from infrastructure.platform_compat import kill_and_drain

    marker = tmp_path / "emitted"
    proc = subprocess.Popen([sys.executable, "-c",
                             f"import sys, time; print('before', flush=True); open(r'{marker}', 'w').close(); time.sleep(30)"],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, start_new_session=True)
    try:
        deadline = time.monotonic() + 10            # 等它真的把输出写出来（还在管道里没被读走）
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert marker.exists()
        out, _err = kill_and_drain(proc, drain_s=5.0)
        assert out == b"before\n"                       # 杀之前已经产出的输出保住了
        assert proc.poll() is not None
    finally:
        _kill_group(proc.pid)


@skip_posix
def test_kill_and_drain_gives_up_instead_of_waiting_for_a_grandchild():
    """脚本自己又拉了后台进程：直接子进程杀了，占着管道的孙进程还在——收尾必须
    在给定的上限内返回（此前写法 ``proc.kill(); proc.communicate()`` 会一直等）。"""
    import time

    from infrastructure.platform_compat import kill_and_drain

    proc = subprocess.Popen(["/bin/sh", "-c", "sleep 30 & echo started; sleep 30"],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            start_new_session=True)
    try:
        _wait_for_group_size(proc.pid, 3)                # sh + 后台 sleep + 前台 sleep
        t0 = time.monotonic()
        out, _err = kill_and_drain(proc, drain_s=1.0)
        assert time.monotonic() - t0 < 10
        assert out == b"started\n"                       # 等不到 EOF：到那一刻读到的输出照救，不丢
        assert proc.poll() is not None
    finally:
        _kill_group(proc.pid)                            # 连同那两个 sleep 一起收（本测试自己拉的）


@skip_posix
def test_process_command_line_posix_real_process():
    """POSIX 真路径：活进程的命令行拿得到（带标记），退出后拿不到；pid<=1 不查。"""
    import infrastructure.platform_compat as pc

    marker = "dl-cmdline-probe-7f3a"
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", marker],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        line = pc.process_command_line(proc.pid)
        assert line is not None and marker in line
    finally:
        proc.kill()
        proc.wait(timeout=10)
    assert pc.process_command_line(proc.pid) is None
    assert pc.process_command_line(0) is None and pc.process_command_line(1) is None
    assert pc.process_command_line("not-a-pid") is None


def test_process_command_line_windows_asks_cim_and_never_fails_loud(monkeypatch):
    """Windows：经终端工具同款的 PowerShell 约定查 CIM。查不到、查询出错、
    PowerShell 起不来——一律 None（调用方据此「不收养」），不抛出去炸掉拉起流程。"""
    from types import SimpleNamespace

    import infrastructure.platform_compat as pc

    monkeypatch.setattr(pc, "IS_WINDOWS", True)
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"], seen["kw"] = argv, kw
        return SimpleNamespace(returncode=seen.get("rc", 0), stdout=seen.get("out", '"C:\\py.exe" x --instance iid-1\n'))

    monkeypatch.setattr(pc.subprocess, "run", fake_run)
    assert pc.process_command_line(4242) == '"C:\\py.exe" x --instance iid-1'
    argv = seen["argv"]
    assert argv[:4] == ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command"]
    assert "Win32_Process -Filter 'ProcessId=4242'" in argv[4] and "CommandLine" in argv[4]
    assert seen["kw"]["encoding"] == "utf-8"
    assert seen["kw"]["creationflags"] == pc._CREATE_NO_WINDOW        # 引擎无控制台：不弹窗
    for rc, out in ((1, "boom"), (0, ""), (0, "\n")):                  # 查询出错 / 进程不在
        seen["rc"], seen["out"] = rc, out
        assert pc.process_command_line(4242) is None

    def boom(*_a, **_k):
        raise pc.subprocess.TimeoutExpired("powershell.exe", 60)

    monkeypatch.setattr(pc.subprocess, "run", boom)
    assert pc.process_command_line(4242) is None


@skip_posix
def test_iter_process_command_lines_posix_sees_this_process():
    """POSIX 真路径：清单里有本进程，且带命令行。"""
    import infrastructure.platform_compat as pc

    rows = dict(pc.iter_process_command_lines())
    assert rows.get(os.getpid())


def test_iter_process_command_lines_windows_lists_python_processes_via_cim(monkeypatch):
    """Windows：CIM 查询，只列 python/pythonw；每行「pid 命令行」。查询出错、
    PowerShell 起不来——空列表，不抛。脚本里不许有双引号（经命令行传给
    powershell.exe 时双引号的转义很脆）。"""
    from types import SimpleNamespace

    import infrastructure.platform_compat as pc

    monkeypatch.setattr(pc, "IS_WINDOWS", True)
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"] = argv
        return SimpleNamespace(returncode=seen.get("rc", 0), stdout=seen.get(
            "out", '4242 "C:\\py.exe" C:\\app\\gateway\\main.py\r\n77 C:\\py.exe x --instance w\r\nbad line\r\n'))

    monkeypatch.setattr(pc.subprocess, "run", fake_run)
    assert pc.iter_process_command_lines() == [
        (4242, '"C:\\py.exe" C:\\app\\gateway\\main.py'), (77, "C:\\py.exe x --instance w")]
    script = seen["argv"][4]
    assert "Win32_Process" in script and "python.exe" in script and "pythonw.exe" in script and "CommandLine" in script
    assert '"' not in script
    seen["rc"] = 1
    assert pc.iter_process_command_lines() == []

    def boom(*_a, **_k):
        raise OSError("powershell missing")

    monkeypatch.setattr(pc.subprocess, "run", boom)
    assert pc.iter_process_command_lines() == []
