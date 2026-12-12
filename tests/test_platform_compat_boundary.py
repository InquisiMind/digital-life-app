"""平台差异收口守卫——POSIX 专属名字只允许出现在 platform_compat（2026-12-12）。

规矩（infrastructure/platform_compat.py 模块 docstring、zhp「平台差异尽量
模块化，方便双端同步」）：业务代码需要分平台时，先在兼容层加函数、调用点薄
引用。这条线以前只有文字约定没有闸——2026-12-12 Windows 体检实锤：敲门接口
与启动钩子直接写了 ``signal.SIGUSR2``，Windows 上引用即 AttributeError，整条
快路是死的却无人知（Mac 测试全绿）。本测试在 Mac/Linux 上跑就能拦住这类
「Windows 上才炸」的引用。

存量例外逐条登记在 ALLOWED（文件, 名字）：新增 POSIX 专属引用请改走兼容层，
不要往这里加行。清掉一处存量就从 ALLOWED 删一行。
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CODE_TOPS = ("gateway", "domain", "application", "infrastructure", "interfaces")
COMPAT = "infrastructure/platform_compat.py"

# Windows 上不存在的标准库模块
# 只列「真没有」的，每个都对着 CPython 3.12 的源码核过（2026-12-12 云端首跑后复查；
# 下面那条真机断言守的就是这张表）：
#   不列 pipes / sched / crypt —— 它们在 Windows 上导得了：pipes 到 3.13 才删、sched
#     本来就是跨平台的、crypt 导入时找不到 _crypt 只是把它置空。「废弃」「用不上」
#     都不等于「平台专属」。首跑那次清单里带着 pipes，真 Windows 上当场红
#   tty / pty 是纯 Python 文件、Windows 上也装了，但一导入就要 termios（没有）→ 导不了
POSIX_ONLY_MODULES = frozenset({
    "fcntl", "termios", "tty", "pty", "pwd", "grp", "resource", "posix", "readline",
    "syslog", "nis", "ossaudiodev", "spwd",
})
# Windows 上不存在的属性（模块 → 名字）
POSIX_ONLY_ATTRS = {
    # SIGKILL 2026-12-12 复查补：term_tree 在平台分支之前求值它，mac 常量在、测试
    # 全绿，一到 Windows 即 AttributeError——此前清单漏了它
    "signal": frozenset({
        "SIGHUP", "SIGQUIT", "SIGUSR1", "SIGUSR2", "SIGPIPE", "SIGALRM", "SIGCHLD", "SIGKILL",
        "SIGCONT", "SIGSTOP", "SIGTSTP", "SIGTTIN", "SIGTTOU", "SIGTRAP",
        "setitimer", "getitimer", "siginterrupt", "pthread_sigmask", "sigpending",
        "sigtimedwait", "sigwaitinfo",
    }),
    "os": frozenset({
        "fork", "forkpty", "getpgid", "getpgrp", "killpg", "setpgid", "setpgrp",
        "setsid", "getsid", "getuid", "geteuid", "getgid", "getegid", "getloadavg",
        "mkfifo", "mknod", "nice", "statvfs", "sysconf", "tcgetpgrp", "tcsetpgrp",
        "wait3", "wait4", "O_NONBLOCK", "O_CLOEXEC",
    }),
    "select": frozenset({"poll", "epoll", "kqueue", "kevent", "devpoll"}),
}
# subprocess 在 Windows 上不支持的关键字参数
POSIX_ONLY_POPEN_KWARGS = frozenset({"start_new_session", "preexec_fn", "pass_fds"})
# 事件循环的 POSIX 专属面：Windows 默认 Proactor loop 上调用即 NotImplementedError
# （信号/读监听/管道/unix socket——无等价物或语义不同）
POSIX_ONLY_LOOP_CALLS = frozenset({
    "add_signal_handler", "remove_signal_handler", "add_reader", "add_writer",
    "connect_read_pipe", "connect_write_pipe", "create_unix_connection", "create_unix_server",
})

ALLOWED = {
    # 开发 CLI：launchd 收养是 macOS 运维面（stop 的进程组收编已走 term_tree，2026-12-12）
    ("interfaces/cli/cli.py", "os.getuid"),
    # boot 窗口 SIGUSR2 先 IGN——hasattr 守卫；此处早于 sys.path 注入，import 不到兼容层
    ("gateway/main.py", "signal.SIGUSR2"),
    # 进程组 TERM/KILL：IS_WINDOWS 分支已走兼容层（pid_alive / send_knock / hard_kill_tree）
    ("gateway/instance_supervisor.py", "os.killpg"),
    # 同上：KILL 兜底那两行只在 POSIX 分支执行（Windows 分支先 return）
    ("gateway/instance_supervisor.py", "signal.SIGKILL"),
    # add_signal_handler 已 try/except NotImplementedError（Windows 的 Proactor loop 不支持）
    ("infrastructure/http/server.py", "loop.add_signal_handler(…)"),
    # macOS 专属能力（电脑控制），驱动入口有 platform 守卫
    ("infrastructure/computer/sc_picker.py", "subprocess.Popen(start_new_session=…)"),
}


def _find_posix_only_refs(path: Path) -> list[tuple[str, str]]:
    """返回 [(行内发现的名字, 位置)]。只做静态识别，不 import 任何产品模块。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: list[str] = []
    aliases: dict[str, str] = {}      # asname → 真模块名
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root_module = alias.name.split(".")[0]
                if root_module in POSIX_ONLY_MODULES:
                    found.append(f"import {alias.name}")
                if alias.asname:
                    aliases[alias.asname] = root_module
        elif isinstance(node, ast.ImportFrom) and node.module:
            root_module = node.module.split(".")[0]
            if root_module in POSIX_ONLY_MODULES:
                found.append(f"from {node.module} import …")
            for name in node.names:
                if name.name in POSIX_ONLY_ATTRS.get(root_module, ()):
                    found.append(f"{root_module}.{name.name}")
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            module = aliases.get(node.value.id, node.value.id)
            if node.attr in POSIX_ONLY_ATTRS.get(module, ()):
                found.append(f"{module}.{node.attr}")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            method = node.func.attr
            if method in {"Popen", "run", "call", "check_call", "check_output"}:
                for keyword in node.keywords:
                    if keyword.arg in POSIX_ONLY_POPEN_KWARGS:
                        found.append(f"subprocess.{method}({keyword.arg}=…)")
            if method in POSIX_ONLY_LOOP_CALLS:
                found.append(f"loop.{method}(…)")
    return found


def _product_files() -> list[Path]:
    files: list[Path] = []
    for top in CODE_TOPS:
        files.extend(
            p for p in (REPO_ROOT / top).rglob("*.py")
            if "__pycache__" not in p.parts
        )
    return sorted(files)


def test_compat_layer_owns_platform_branches():
    """业务代码里不许出现未登记的 POSIX 专属引用——要分平台请去 platform_compat 加函数。"""
    assert (REPO_ROOT / COMPAT).is_file(), "平台兼容层文件不在预期位置"
    offenders: list[str] = []
    for path in _product_files():
        rel = path.relative_to(REPO_ROOT).as_posix()
        if rel == COMPAT:
            continue
        for name in _find_posix_only_refs(path):
            if (rel, name) not in ALLOWED:
                offenders.append(f"{rel}: {name}")
    assert not offenders, (
        "业务代码直接引用了 POSIX 专属名字（Windows 上不存在/语义不同，引用即炸）：\n  "
        + "\n  ".join(offenders)
        + "\n→ 改走 infrastructure/platform_compat 的等价函数；确属平台专属面的存量请登记 ALLOWED 并写明理由。"
    )


def test_allowed_entries_still_exist():
    """ALLOWED 是存量账：条目指向的引用必须还在（清掉存量后记得删账，防账实不符）。"""
    stale: list[str] = []
    for rel, name in sorted(ALLOWED):
        found = _find_posix_only_refs(REPO_ROOT / rel)
        if name not in found:
            stale.append(f"{rel}: {name}")
    assert not stale, "ALLOWED 里已无对应引用的条目（存量已清，请删行）：\n  " + "\n  ".join(stale)


# ── 平台判断本身也只许住在兼容层 ─────────────────────────────────────────────
# 上一条守卫只查 POSIX 专属**名字**，查不到 ``if sys.platform == "win32"`` /
# ``os.name == "nt"`` 这类分叉**本身**——于是业务代码里照样可以再开一条平台
# 分支、在里面手写 taskkill（2026-12-12 复查实锤：开发 CLI 的 stop 命令里就有
# 两处，既不带「不弹黑窗」参数，Windows 上还杀不掉无窗口进程）。要分平台：
# 兼容层加函数，或者至少引用兼容层的 IS_WINDOWS / IS_MACOS，别自己探。
_PLATFORM_PROBES = {
    ("sys", "platform"): "sys.platform",
    ("os", "name"): "os.name",
    ("platform", "system"): "platform.system()",
    ("platform", "machine"): "platform.machine()",
}
# 存量账：(文件, 判断方式) → 处数。新增平台判断请改走兼容层（或引用其
# IS_WINDOWS/IS_MACOS）；确属平台专属面的存量登记在这里并写明理由；清掉一处减一，
# 减到 0 删行。
PLATFORM_BRANCH_ALLOWED = {
    ("gateway/parent_watch.py", "os.name"): 2,   # 父死判据与自杀方式（Windows 换 env 里的父 pid 探活 + 硬退）
    ("application/api/voice_ws_routes.py", "sys.platform"): 1,   # 音色试听 tts_say 档：macOS 专属本机配音
    ("infrastructure/computer/driver.py", "platform.system()"): 2,   # 电脑控制驱动只有 macOS 实现
    ("infrastructure/perception/voice/settings.py", "sys.platform"): 1,  # 音色候选按平台筛（say 专属声）
    ("infrastructure/perception/voice_output.py", "sys.platform"): 3,   # 配音链终点：mac=say，其余=kokoro/豆包
    ("interfaces/cli/cli.py", "os.name"): 1,       # 开发 CLI 的 IS_WINDOWS 开关（master 拉起参数按平台分）
    ("interfaces/cli/cli.py", "sys.platform"): 1,  # launchd KeepAlive 认养（macOS 运维面）
    ("interfaces/skills/__init__.py", "sys.platform"): 1,   # 技能声明的 platforms 过滤（拿当前平台名做匹配）
    ("interfaces/tools/computer_tools.py", "sys.platform"): 1,   # 工具集可用性：电脑控制仅 macOS
}


def _find_platform_probes(path: Path) -> list[str]:
    """文件里「自己在探平台」的地方：[判断方式]。只做静态识别，不 import 产品模块。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            probe = _PLATFORM_PROBES.get((node.value.id, node.attr))
            if probe:
                found.append(probe)
    return found


def _platform_probe_counts() -> dict[tuple[str, str], int]:
    counts: dict[tuple[str, str], int] = {}
    for path in _product_files():
        rel = path.relative_to(REPO_ROOT).as_posix()
        if rel == COMPAT:
            continue
        for probe in _find_platform_probes(path):
            counts[(rel, probe)] = counts.get((rel, probe), 0) + 1
    return counts


def test_platform_probes_live_only_in_the_compat_layer():
    """业务代码不许自己探平台——要分平台请用兼容层（函数或 IS_WINDOWS/IS_MACOS）。"""
    offenders = [
        f"{rel}: {probe}（{n} 处，登记 {allowed} 处）"
        for (rel, probe), n in sorted(_platform_probe_counts().items())
        for allowed in (PLATFORM_BRANCH_ALLOWED.get((rel, probe), 0),)
        if n > allowed
    ]
    assert not offenders, (
        "业务代码自己探平台（平台差异散落各处 = 两端各改一次）：\n  " + "\n  ".join(offenders)
        + "\n→ 改走 infrastructure/platform_compat（加函数，或引用 IS_WINDOWS / IS_MACOS）；"
          "确属平台专属面的存量请登记 PLATFORM_BRANCH_ALLOWED 并写明理由。"
    )


def test_platform_branch_allowed_matches_reality():
    """存量账要账实相符：登记的处数就是实际的处数（清掉存量后记得减账）。"""
    counts = _platform_probe_counts()
    stale = [
        f"{rel}: {probe} 登记 {allowed} 处，实际 {counts.get((rel, probe), 0)} 处"
        for (rel, probe), allowed in sorted(PLATFORM_BRANCH_ALLOWED.items())
        if counts.get((rel, probe), 0) != allowed
    ]
    assert not stale, "PLATFORM_BRANCH_ALLOWED 账实不符：\n  " + "\n  ".join(stale)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 真机断言：这些名字确实不存在")
def test_posix_names_really_absent_on_windows():
    """清单不是拍脑袋：在真 Windows 上，这些模块/属性确实缺失——清单若写错，
    Windows 跑测试时会在这里暴露。一次报全：清单是集合，遇到第一个错的就停，
    后面还有没有写错的就看不到了。"""
    import importlib

    importable = []
    for module in sorted(POSIX_ONLY_MODULES):
        try:
            importlib.import_module(module)
        except ModuleNotFoundError:
            continue
        importable.append(module)
    assert not importable, f"这些模块在 Windows 上其实导得了，不该列进 POSIX 专属清单：{importable}"
    import os
    import signal

    for name in POSIX_ONLY_ATTRS["signal"]:
        assert not hasattr(signal, name), f"signal.{name} 在 Windows 上竟然存在——清单需修正"
    for name in POSIX_ONLY_ATTRS["os"]:
        assert not hasattr(os, name), f"os.{name} 在 Windows 上竟然存在——清单需修正"


# ── 子进程调用的窗口语义 ─────────────────────────────────────────────────────
# 打包版里 Windows 引擎没有控制台（壳以 CREATE_NO_WINDOW 拉起它）：裸调 subprocess
# 拉起任何控制台程序（PowerShell/git/lark-cli…）系统都会新开一个黑窗一闪，agent
# 每跑一条命令闪一次。每个拉起子进程的调用点必须显式声明走哪种语义：
#   creationflags=…             调用方自带 Windows creationflags
#   **<展开的关键字参数>          shell_command()/spawn_kwargs()/hidden_console_kwargs() 等兼容层给的
# 声明不了语义的（macOS 专属工具、开发 CLI 自带控制台）按 (文件, 函数) 登记在
# SPAWN_SEMANTICS_ALLOWED。
_SPAWN_METHODS = frozenset({"Popen", "run", "call", "check_call", "check_output",
                            "create_subprocess_exec", "create_subprocess_shell"})


def _enclosing_function(tree: ast.AST, target: ast.Call) -> str:
    """target 所在最内层函数/方法名（模块顶层=〈module〉）。"""
    best = None
    for n in ast.walk(tree):
        if (isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                and n.lineno <= target.lineno <= (n.end_lineno or n.lineno)
                and (best is None or n.lineno >= best.lineno)):
            best = n
    return best.name if best else "<module>"


def _subprocess_method(expr: ast.expr, sub_names: set[str]) -> str | None:
    """expr 形如 ``<subprocess 及其别名>.<方法>`` 时返回方法名，否则 None。"""
    if (isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Name)
            and expr.value.id in sub_names and expr.attr in _SPAWN_METHODS):
        return expr.attr
    return None


def _undeclared_spawn_sites(path: Path) -> list[str]:
    """返回没声明窗口语义的子进程调用点：[函数名:行号]。

    只认真拉进程的调用（``subprocess.*`` / ``from subprocess import …`` 直引 /
    ``asyncio[.loop].create_subprocess_*`` / ``asyncio.to_thread(subprocess.run, …)``）——
    同名业务方法（``client.run`` 之类）不算。
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    sub_names = {
        a.asname or a.name.split(".")[0]
        for n in ast.walk(tree) if isinstance(n, ast.Import)
        for a in n.names if a.name.split(".")[0] == "subprocess"
    }
    direct = {
        a.asname or a.name
        for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module == "subprocess"
        for a in n.names if a.name in _SPAWN_METHODS
    }
    bad: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        is_spawn = (
            _subprocess_method(f, sub_names) is not None
            or (isinstance(f, ast.Name) and f.id in direct)
            or (isinstance(f, ast.Attribute) and f.attr in {"create_subprocess_exec", "create_subprocess_shell"})
            # asyncio.to_thread(subprocess.run, argv, **kwargs)：关键字挂在 to_thread 上
            or (isinstance(f, ast.Attribute) and f.attr == "to_thread" and node.args
                and _subprocess_method(node.args[0], sub_names) is not None)
        )
        if not is_spawn:
            continue
        if any(k.arg == "creationflags" or k.arg is None for k in node.keywords):
            continue
        bad.append(f"{_enclosing_function(tree, node)}:{node.lineno}")
    return bad


# (文件, 函数)：这些调用点声明不了窗口语义——macOS 专属工具（say/screencapture/
# ps，Windows 上压根没有这个程序，CreateProcess 直接失败，起不了窗）；开发 CLI
# 从终端启动、自带控制台，子进程继承它不弹窗。新增条目请写明理由。
SPAWN_SEMANTICS_ALLOWED = {
    ("application/ingress/handler.py", "*"),          # screencapture（macOS 专属能力）
    ("application/api/voice_ws_routes.py", "*"),      # say（本机兜底配音，仅 macOS）
    ("gateway/instance_supervisor.py", "*"),          # ps -p（worker 身份核对，Windows 走兼容层分支）
    ("gateway/process_keepalive.py", "*"),            # ps -p（命令行核对，macOS/Linux 专属面）
    ("infrastructure/computer/driver.py", "*"),       # screencapture（macOS 专属能力）
    ("infrastructure/computer/sc_picker.py", "*"),    # 选屏面板承载进程（macOS 14+ 专属能力）
    ("infrastructure/computer/screen_presenter.py", "*"),  # screencapture 探帧（macOS 专属能力）
    ("infrastructure/perception/voice_output.py", "*"),    # say/kokoro/edge-tts 本机配音链（macOS 专属面）
    ("interfaces/cli/cli.py", "*"),                   # 开发 CLI：终端启动，自带控制台
}


def test_spawn_sites_declare_console_semantics():
    """拉起子进程必须显式带上窗口语义——否则 Windows 打包版里每条命令闪一次黑窗。"""
    offenders: list[str] = []
    for path in _product_files():
        rel = path.relative_to(REPO_ROOT).as_posix()
        if rel == COMPAT:
            continue
        for site in _undeclared_spawn_sites(path):
            func = site.split(":", 1)[0]
            if (rel, func) not in SPAWN_SEMANTICS_ALLOWED and (rel, "*") not in SPAWN_SEMANTICS_ALLOWED:
                offenders.append(f"{rel}:{site}")
    assert not offenders, (
        "子进程调用点没声明窗口语义（Windows 打包版会弹黑窗）：\n  " + "\n  ".join(offenders)
        + "\n→ 一次性短命子进程加 **hidden_console_kwargs()；常驻/换进程组的加 **spawn_kwargs()；"
          "确属 macOS 专属工具的调用点登记 SPAWN_SEMANTICS_ALLOWED 并写明理由。"
    )
