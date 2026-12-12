"""Console command launcher for the local digital employee runtime."""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = ROOT / "config"
VAR_DIR = ROOT / "var"
RUN_DIR = VAR_DIR / "run"
LOG_DIR = VAR_DIR / "logs"
PID_FILE = RUN_DIR / "digital-life.pid"           # master PID（兼容现有 digital-life.pid）
MASTER_PID_FILE = RUN_DIR / "digital-life-master.pid"
META_FILE = RUN_DIR / "digital-life.json"
LOG_FILE = LOG_DIR / "digital-life.log"
LOCAL_CONFIG = CONFIG_DIR / "local.yaml"
DEFAULT_CONFIG = CONFIG_DIR / "default.yaml"

IS_WINDOWS = os.name == "nt"


def _is_running(pid: int) -> bool:
    """pid 文件里记的进程是否还是自己人。探活收口在 platform_compat（Windows 上
    os.kill(pid, 0) 是杀进程不是探活；兼容层的 ctypes 路径还看退出码，已退出的
    句柄不算活）；ours=True：Windows 上再核进程映像——PID 复用后那个号可能是
    无关进程，不能把它当引擎去停。"""
    from infrastructure.platform_compat import pid_alive

    return pid_alive(pid, ours=True)


def _read_pid() -> int | None:
    try:
        return int(PID_FILE.read_text().strip())
    except (FileNotFoundError, ValueError):
        return None


def _cleanup_pid_files() -> None:
    for path in (PID_FILE, META_FILE, MASTER_PID_FILE):
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except Exception:
            pass


def _cleanup_instance_pid_files() -> None:
    """清理 var/run/digital-life-<instance>.pid 残留。

    防呆：如果 PID 还活着（说明上次是被 SIGKILL 而非 graceful stop 杀的，遗留了
    孤儿 worker），先并发 kill 它们。否则多个 worker 同时写 chats.db / state.db
    会读到 stale snapshot——正是 6-11 那次重复回复 bug 的根因（我手动 kill
    listen PID 但留了 8 个孤儿 worker）。
    """
    if not RUN_DIR.exists():
        return
    killed: list[int] = []
    for f in RUN_DIR.glob("digital-life-*.pid"):
        try:
            pid = int(f.read_text().strip())
        except (ValueError, OSError):
            try:
                f.unlink()
            except Exception:
                pass
            continue
        # 该 PID 还在跑？kill 它（先 TERM 后 KILL 兜底——发信号的写法住兼容层，
        # 此前这里直接 os.killpg，Windows 上是 AttributeError）
        if _is_running(pid):
            from infrastructure.platform_compat import term_tree

            term_tree(pid)
            killed.append(pid)
        try:
            f.unlink()
        except Exception:
            pass
    # 给 TERM 最多 3 秒，没死就 KILL
    if killed:
        deadline = time.time() + 3.0
        while time.time() < deadline and any(_is_running(p) for p in killed):
            time.sleep(0.2)
        for pid in killed:
            if _is_running(pid):
                from infrastructure.platform_compat import term_tree

                term_tree(pid, hard=True)
                print(f"killed stale instance worker: pid={pid}")
            else:
                print(f"stopped stale instance worker: pid={pid}")


def _tail_log(lines: int = 40) -> str:
    if not LOG_FILE.exists():
        return ""
    # 日志固定按 UTF-8 写（gateway/main.py 的文件处理器）：读的一边也钉住。不指定的话
    # Windows 上按系统代码页解，中文全是乱码（有 errors="replace" 不会崩，但没法看）
    content = LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(content[-lines:])


def _follow_log(lines: int = 80, poll_s: float = 0.5, stop=None, out=None) -> int:
    """`logs -f`：先给最后 lines 行，再跟着文件把新增内容打出来，直到 Ctrl+C。

    tail -f 的跨平台实现——Windows 没有 tail（以前这里直接调，一敲就崩）。每一轮
    都是「打开→读新增→关上」，不把文件攥在手里：Windows 上被别的进程攥着的文件
    改不了名，日志半夜轮转（TimedRotatingFileHandler 重命名当前文件）会失败。
    文件被轮转或截短时从头跟。

    stop：给出「该停了」的回调（测试用；缺省一直跟）。
    """
    import codecs

    out = sys.stdout if out is None else out
    if hasattr(out, "reconfigure"):
        # 输出被重定向时按系统代码页编码：编不出的字用 ? 顶替，看日志不能自己崩掉
        out.reconfigure(errors="replace")
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")   # 一个汉字可能被拆在两轮读取之间
    pos = 0
    if LOG_FILE.exists():
        with open(LOG_FILE, "rb") as f:
            data = f.read()
            pos = f.tell()
        head = decoder.decode(data).splitlines()[-lines:]
        if head:
            out.write("\n".join(head) + "\n")
            out.flush()
    while stop is None or not stop():
        chunk = b""
        try:
            with open(LOG_FILE, "rb") as f:
                if f.seek(0, os.SEEK_END) < pos:      # 轮转成了新文件，或被截短
                    pos = 0
                    decoder.reset()
                f.seek(pos)
                chunk = f.read()
                pos = f.tell()
        except OSError:
            pass                                        # 还没建出来，或正在轮转：下一轮再看
        if chunk:
            text = decoder.decode(chunk)
            if text:
                out.write(text)
            out.flush()
        time.sleep(poll_s)
    return 0


def _prepare_runtime_home() -> None:
    """Create var/ directories for launcher state."""
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)


def _port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.2)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def _find_free_port(start: int = 8642, limit: int = 20) -> int:
    for port in range(start, start + limit):
        if not _port_in_use(port):
            return port
    raise SystemExit(f"No free API server port found in range {start}-{start + limit - 1}")


def _resolve_api_port(raw: str | None) -> int | None:
    if not raw or raw == "auto":
        return _find_free_port()
    try:
        port = int(raw)
    except ValueError as exc:
        raise SystemExit(f"Invalid --api-port value: {raw}") from exc
    if not 1 <= port <= 65535:
        raise SystemExit(f"Invalid --api-port value: {raw}")
    return port


def _base_env(api_port: int | None = None, cwd: Path | None = None) -> dict[str, str]:
    pythonpath = os.environ.get("PYTHONPATH", "")
    paths = [str(ROOT)]
    if pythonpath:
        paths.append(pythonpath)

    env = os.environ.copy()
    # 清除代理 —— 飞书 WebSocket 需要直连
    for _k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
               "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"):
        env.pop(_k, None)
    env.update(
        {
            "PYTHONPATH": os.pathsep.join(paths),
            "L4_HOME": str(ROOT),
            "PWD": str(cwd or ROOT),
        }
    )
    if api_port is not None:
        env["API_SERVER_ENABLED"] = "true"
        env["API_SERVER_PORT"] = str(api_port)
    # 引擎子进程的平台环境（Windows=Python UTF-8 模式；POSIX 空操作）——
    # 与桌面壳拉起引擎时同一份约定，住 platform_compat
    from infrastructure.platform_compat import engine_child_env

    env.update(engine_child_env())
    # 合并 SSL 证书：certifi 公共 CA + ZCode 代理 CA
    combined_cert = Path.home() / ".zcode" / "v2" / "acp-traffic-proxy" / "combined-ca.pem"
    try:
        if combined_cert.exists():
            env["SSL_CERT_FILE"] = str(combined_cert)
            env["REQUESTS_CA_BUNDLE"] = str(combined_cert)
    except (PermissionError, OSError):
        pass  # 沙箱权限限制 → 跳过, 用系统默认 CA
    return env


def _runtime_command() -> list[str]:
    return [sys.executable, str(ROOT / "gateway" / "main.py")]


def _run_foreground(api_port: int | None = None) -> int:
    _prepare_runtime_home()
    return subprocess.call(_runtime_command(), cwd=str(ROOT), env=_base_env(api_port, ROOT))


# ── launchd KeepAlive 探测收养（2026-10-30 双 master 根治）──────────────────
# Mac 上有 launchd KeepAlive 任务直跑 gateway/main.py：stop 杀掉它后 KeepAlive
# 秒级拉新 master 抢回 8642。此前 start 不探测就再 spawn → 双 master 并存漂
# 8643；stop 后 pidfile 空转报假 "stopped"。收养 = 找到活 master → 健康后写
# 回 pidfile/meta，不再制造第二个。
# 2026-11-01：原 label com.zhp.digital-life.master 被 launchd 拉黑（每次
# spawn 即 EX_CONFIG 78，程序零输出——同内容换 label 立即正常；kokoro-tts
# 同期同症状，重开机才可能解）。永久迁移到 master2，旧 plist 已删防复活。
_LAUNCHD_LABEL = "com.zhp.digital-life.master2"


def _launchd_keepalive() -> bool:
    """macOS launchd KeepAlive master 是否在管（其他平台恒 False）。"""
    if IS_WINDOWS or not sys.platform.startswith("darwin"):
        return False
    try:
        out = subprocess.run(
            ["launchctl", "list"], capture_output=True, text=True, timeout=5
        ).stdout
        return _LAUNCHD_LABEL in (out or "")
    except Exception:
        return False


def _find_running_masters() -> list[int]:
    """本仓库正在运行的 master 进程（gateway/main.py，不含 --instance worker）。

    进程清单经兼容层取（POSIX=ps；Windows 没有 ps，走 CIM）。以前这里直接调 ps、
    失败就返回空——Windows 上等于「永远找不到在跑的 master」，pid 文件丢了就会
    再起一个（2026-12-12 复查补通）。"""
    from infrastructure.platform_compat import iter_process_command_lines

    root_marker = str(ROOT / "gateway" / "main.py")
    pids: list[int] = []
    for pid, cmdline in iter_process_command_lines():
        if "--instance" in cmdline:
            continue
        if IS_WINDOWS:
            # 路径大小写/斜杠不敏感：命令行里的写法未必和这里拼出来的一致
            cmdline, root_marker_cmp = os.path.normcase(cmdline), os.path.normcase(root_marker)
        else:
            root_marker_cmp = root_marker
        if root_marker_cmp in cmdline:
            pids.append(pid)
    return pids


def _port_serving(port: int) -> bool:
    """端口上是否有 HTTP 服务应答（任何状态码都算活着；连接拒绝 = 没起）。"""
    import urllib.error
    import urllib.request

    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2)
        return True
    except urllib.error.HTTPError:
        return True  # 有 HTTP 应答 = 服务在（404 也是活着）
    except Exception:
        return False


def _adopt_master(api_port: int | None, *, wait_s: float, reason: str) -> int | None:
    """探测到已有 master → 等健康（launchd 拉起后 Python import ~16s）→ 收养。

    无 master 立即返回 None；有 master 但 wait_s 内不健康也收养（卡死状态
    让 pidfile 至少指向真相，而不是再 spawn 一个加剧混乱）。多个 master
    收养 pid 最小的那个并告警。
    """
    masters = _find_running_masters()
    if not masters:
        return None
    if len(masters) > 1:
        print(f"WARNING: multiple masters running {masters} — 收养 {min(masters)}，"
              f"其余请人工核查（多 master 会抢端口/漂移）")
    # 探测候选端口：显式指定 → 上次 meta 记录 → 默认 8642（现有 master 实际
    # 服务的端口；_find_free_port 给的是"下一个空闲"不是它）
    seen: set[int] = set()
    candidates: list[int] = []
    for p in (api_port, _meta_api_port(), 8642):
        if p and p not in seen:
            seen.add(p)
            candidates.append(p)
    deadline = time.time() + wait_s
    while True:
        alive = [p for p in masters if _is_running(p)]
        if not alive:
            return None
        serving = next((p for p in candidates if _port_serving(p)), None)
        if serving is not None or time.time() >= deadline:
            pid = min(alive)
            port = serving or candidates[-1]
            PID_FILE.write_text(str(pid))
            MASTER_PID_FILE.write_text(str(pid))
            META_FILE.write_text(
                json.dumps(
                    {
                        "pid": pid,
                        "started_at": time.time(),
                        "log": str(LOG_FILE),
                        "runtime_home": str(VAR_DIR),
                        "api_port": port,
                        "adopted": True,
                        "adopt_reason": reason,
                    },
                    indent=2,
                    ensure_ascii=False,
                ),
                encoding="utf-8",    # 编码见 _start 里写 META_FILE 的那一处
            )
            return pid
        time.sleep(1.0)


def _adopt_respawned_master(api_port: int | None) -> int | None:
    """launchd KeepAlive：stop 后被秒级拉起 → 等健康后收养新 pid（stop 挡不住）。"""
    if not _launchd_keepalive():
        return None
    return _adopt_master(api_port, wait_s=30.0, reason="launchd-respawn")


def _meta_api_port() -> int | None:
    try:
        return json.loads(META_FILE.read_text(encoding="utf-8")).get("api_port")
    except Exception:
        return None


def _start(args: argparse.Namespace) -> int:
    _prepare_runtime_home()
    pid = _read_pid()
    if pid and _is_running(pid):
        print(f"digital-life already running: pid={pid}")
        print(f"log={LOG_FILE}")
        return 0
    if pid:
        _cleanup_pid_files()

    # launchd KeepAlive 探测收养（2026-10-30 双 master 根治）：stop 后 launchd
    # 秒级拉新 master 抢回 8642；不探测直接 spawn = 双 master 并存（漂 8643）。
    # 注意收养探测用"显式传入或默认 8642"——_resolve_api_port(None) 会找空闲
    # 端口（8642 被现有 master 占着就给 8643），探 8643 永远不通白等 30s。
    api_port = _resolve_api_port(args.api_port)
    explicit_port: int | None = None
    if args.api_port and args.api_port != "auto":
        try:
            explicit_port = int(args.api_port)
        except (TypeError, ValueError):
            explicit_port = None
    adopted = _adopt_master(explicit_port, wait_s=30.0, reason="start-probe")
    if adopted:
        print(f"digital-life already running: pid={adopted} (adopted — launchd/残留 master)")
        print(f"log={LOG_FILE}")
        return 0

    # 清理上次残留的 instance 子进程 PID 文件（master 重启后这些都不再有效）
    _cleanup_instance_pid_files()

    if args.foreground:
        return _run_foreground(api_port)

    log_handle = LOG_FILE.open("a", encoding="utf-8")
    log_handle.write(
        f"\n--- digital-life start api_port={api_port or '-'} "
        f"at {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n"
    )
    log_handle.flush()
    popen_kwargs: dict[str, Any] = {
        "cwd": str(ROOT),
        "env": _base_env(api_port, ROOT),
        "stdout": log_handle,
        "stderr": subprocess.STDOUT,
    }
    if IS_WINDOWS:
        # Windows: CREATE_NEW_PROCESS_GROUP 让 master 能收到 Ctrl-Break 信号
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
    else:
        # Unix: 新 session（detached），master 死了子进程也活
        popen_kwargs["start_new_session"] = True

    process = subprocess.Popen(
        _runtime_command(),
        **popen_kwargs,
    )
    PID_FILE.write_text(str(process.pid))
    # META_FILE 一律按 UTF-8 写、按 UTF-8 读（读的两处：_meta_api_port、_status）。
    # 不指定编码 = Windows 上按系统代码页：路径里有代码页外的字符（中文用户名配英文系统、
    # 或 GBK 认不了的生僻字）就在这里 UnicodeEncodeError——而进程上一步已经拉起来了。
    # 2026-12-12 推送前独立审查抓到。
    META_FILE.write_text(
        json.dumps(
            {
                "pid": process.pid,
                "started_at": time.time(),
                "log": str(LOG_FILE),
                "runtime_home": str(VAR_DIR),
                "api_port": api_port,
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    time.sleep(args.health_wait)
    code = process.poll()
    if code is not None:
        _cleanup_pid_files()
        print(f"digital-life failed to stay running, exit_code={code}")
        tail = _tail_log()
        if tail:
            print(tail)
        return code or 1

    suffix = f", api_port={api_port}" if api_port is not None else ""
    print(f"digital-life started: pid={process.pid}{suffix}")
    print(f"log={LOG_FILE}")
    return 0


def _stop(args: argparse.Namespace) -> int:
    pid = _read_pid()
    if not pid:
        # pidfile 空但 launchd master 可能活着（重生后 pidfile 未归位的历史状态）
        respawned = _adopt_respawned_master(None)
        if respawned:
            print(f"digital-life actually running: pid={respawned} (adopted)")
            print(f"KeepAlive 在管，stop 挡不住：真要停用 launchctl bootout "
                  f"gui/{os.getuid()}/{_LAUNCHD_LABEL}")
            return 1
        print("digital-life is not running")
        _cleanup_pid_files()
        # 清理可能残留的 instance PID 文件
        _cleanup_instance_pid_files()
        return 0
    if not _is_running(pid):
        print(f"digital-life pid file was stale: pid={pid}")
        _cleanup_pid_files()
        respawned = _adopt_respawned_master(None)
        if respawned:
            print(f"digital-life actually running: pid={respawned} (launchd respawn, adopted)")
            return 1
        _cleanup_instance_pid_files()
        return 0

    print(f"stopping digital-life: pid={pid}")
    # 先软后硬、Windows 换 taskkill 收树——都住兼容层（term_tree），这里不分平台
    from infrastructure.platform_compat import term_tree

    if not term_tree(pid):
        _cleanup_pid_files()
        _cleanup_instance_pid_files()
        return 0

    # master 收到 SIGTERM 后会通过 InstanceSupervisor 优雅 stop 所有子进程，
    # 这可能需要 5-15 秒（每个实例 FeishuAdapter.stop + cron join）
    prev_port = _meta_api_port()
    deadline = time.time() + args.timeout
    while time.time() < deadline:
        if not _is_running(pid):
            _cleanup_pid_files()
            _cleanup_instance_pid_files()
            print("digital-life stopped")
            respawned = _adopt_respawned_master(prev_port)
            if respawned:
                print(f"launchd KeepAlive 已拉起新 master: pid={respawned} (已收养；"
                      f"stop 挡不住 KeepAlive，真重启用 restart)")
            return 0
        time.sleep(0.25)

    if args.kill:
        term_tree(pid, hard=True)
        _cleanup_pid_files()
        print("digital-life killed after timeout")
        respawned = _adopt_respawned_master(_meta_api_port())
        if respawned:
            print(f"launchd KeepAlive 已拉起新 master: pid={respawned} (已收养)")
        return 0

    print("digital-life did not stop before timeout")
    return 1


def _status(_args: argparse.Namespace) -> int:
    pid = _read_pid()
    if not pid or not _is_running(pid):
        if pid:
            print(f"digital-life stopped (stale pid={pid})")
            _cleanup_pid_files()
        else:
            print("digital-life stopped")
        return 3

    api_port = None
    if META_FILE.exists():
        try:
            meta = json.loads(META_FILE.read_text(encoding="utf-8"))
            api_port = meta.get("api_port")
        except (OSError, ValueError):    # 读不了 / 不是 JSON / 旧版本按系统代码页写的：只是少报一个端口
            pass
    suffix = f", api_port={api_port}" if api_port else ""
    print(f"digital-life running: pid={pid}{suffix}")
    print(f"log={LOG_FILE}")
    return 0


def _restart_only(name: str) -> int:
    """T016：滚动发布——只重启指定进程（004 刀 3 FR-006）。

    stop 指定名字 → 代码更新后由看护者（supervisor/launchd/systemd）拉起。
    其他进程完全不动——这就是"滚动"的含义。
    """
    from gateway.process_keepalive import control_restart, list_declarations
    target = name if ":" in name else f"instance:{name}"
    decls = list_declarations()
    match = [d for d in decls if d.get("name") == target]
    if not match:
        print(f"没有找到进程 {target}")
        if decls:
            print("当前声明：")
            for d in decls:
                print(f"  {d['name']}  pid={d.get('pid')}  alive={d.get('alive')}")
        return 1
    print(f"滚动重启 {target} (pid={match[0].get('pid')})…")
    ok = control_restart(target)
    print(f"✓ {target} 已停，将由看护者拉起" if ok else f"✗ 停止失败")
    return 0 if ok else 1


def _restart(args: argparse.Namespace) -> int:
    """restart 入口：--only 走滚动发布分支，否则走全量。"""
    if getattr(args, "only", None):
        return _restart_only(args.only)
    # launchd KeepAlive 在管时，stop→start 会被收养逻辑变成 no-op（新 master
    # 秒级回归）。真重启走 launchctl kickstart -k 让 launchd 自己弹杀重拉。
    if _launchd_keepalive():
        prev_port = _meta_api_port()
        try:
            uid = os.getuid()
            subprocess.run(
                ["launchctl", "kickstart", "-k", f"gui/{uid}/{_LAUNCHD_LABEL}"],
                capture_output=True, timeout=15,
            )
            print(f"launchd service bounced: {_LAUNCHD_LABEL} (kickstart -k)")
            time.sleep(2.5)
            pid = _adopt_master(prev_port, wait_s=45.0, reason="restart-kickstart")
            if pid:
                print(f"digital-life restarted: pid={pid} (launchd)")
                print(f"log={LOG_FILE}")
                return 0
            print("launchd bounce 后未探测到健康 master，退回常规 restart 路径")
        except FileNotFoundError:
            pass  # 无 launchctl → 常规路径
    stop_args = argparse.Namespace(timeout=args.timeout, kill=True)
    _stop(stop_args)
    # Lark WS 后端需要 ~1-2 秒释放旧连接；多实例需要更长时间确保所有 bot WS 都释放
    time.sleep(2.5)
    start_args = argparse.Namespace(
        foreground=False,
        health_wait=args.health_wait,
        api_port=args.api_port,
    )
    return _start(start_args)


def _logs(args: argparse.Namespace) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")        # 同 _follow_log：编不出的字不炸
    if args.follow:
        try:
            return _follow_log(args.lines)
        except KeyboardInterrupt:
            return 0                                    # Ctrl+C 结束跟踪是正常退出
    tail = _tail_log(args.lines)
    if tail:
        print(tail)
    else:
        print(f"log file does not exist yet: {LOG_FILE}")
    return 0


# ── 模块命令（生态模块机制：全部走引擎接口，与设置页「事件与模块」同一套）────
#
# 托管进程的状态只在引擎主进程内存里（connector_supervisor），所以命令行不直接
# 读写 config/modules.json，一律调 /api/modules/*。


_MODULE_MODE_LABELS = {"managed": "托管", "manual": "自管"}
_MODULE_STATE_LABELS = {
    "": "待拉起",
    "running": "运行中",
    "crashed": "崩溃，退避重拉",
    "failed": "熔断（连续失败，已停止重试）",
    "exited": "已自行退出（不重拉）",
    "stopped": "已停止",
    "no_credentials": "缺凭据，未拉起",
}


def _module_api_port(args: argparse.Namespace) -> int:
    """模块命令连哪个端口：--api-port > 上次启动记录 > 默认 8642。"""
    if getattr(args, "api_port", None):
        return int(args.api_port)
    return _meta_api_port() or int(os.getenv("API_SERVER_PORT") or 8642)


def _module_request(port: int, method: str, path: str, body: dict | None = None,
                    timeout: float = 90.0) -> tuple[int, Any]:
    """引擎管理面一次 JSON 请求。返回 (状态码, JSON)；连不上返回 (0, {...})。"""
    import urllib.error
    import urllib.request

    url = f"http://127.0.0.1:{port}{path}"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw)
        except ValueError:
            return exc.code, {"ok": False, "error": raw[:300]}
    except Exception as exc:
        return 0, {"ok": False, "error": f"引擎不可达（{url}）：{exc}"}


def _module_process_line(proc: dict | None, managed: bool = False) -> str:
    """进程一句话。托管模块没有进程状态 = 开关关着、进程已停（和模块中心的徽章同一个判断）。"""
    if not proc:
        return "已停止" if managed else "不归引擎管（自管或纯声明）"
    state = str(proc.get("state") or "")
    line = _MODULE_STATE_LABELS.get(state, state)
    if proc.get("pid"):
        line += f" pid={proc['pid']}"
    if proc.get("restarts"):
        line += f" 重启 {proc['restarts']} 次"
    return line


def _module_fail(port: int, code: int, data: Any) -> int:
    print(f"✗ 引擎返回 {code or '连接失败'}：{(data or {}).get('error') or data}")
    for err in (data or {}).get("errors") or []:
        print(f"  · {err}")
    if code == 0:
        print(f"  先启动引擎：digital-life start（模块命令连 127.0.0.1:{port}）")
    return 1


def _module_managed(rec: dict) -> bool:
    return str(((rec or {}).get("runtime") or {}).get("run_mode") or "") == "managed"


def _module_print_record(rec: dict, process: dict | None = None) -> None:
    runtime = rec.get("runtime") or {}
    mode = _MODULE_MODE_LABELS.get(str(runtime.get("run_mode") or ""), "纯声明")
    flag = "启用" if rec.get("enabled") else "停用"
    tools = [t.get("mcp") for t in (rec.get("tools") or []) if t.get("mcp")]
    print(f"{rec['id']}  {rec.get('name', '')} v{rec.get('version', '')}")
    proc = process if process is not None else rec.get("process")
    print(f"  方式：{mode} · {flag} · 进程：{_module_process_line(proc, _module_managed(rec))}")
    print(f"  事件：{', '.join(rec.get('events') or []) or '（无）'}")
    if tools:
        counts = rec.get("tool_counts") or {}
        shown = [f"{n}（{counts.get(n, 0)} 个工具）" if n in counts else str(n) for n in tools]
        print(f"  MCP 服务：{', '.join(shown)}")
    if rec.get("source_dir"):
        print(f"  来源目录：{rec['source_dir']}")
    if rec.get("description"):
        print(f"  说明：{rec['description']}")


def _module_list(args: argparse.Namespace) -> int:
    port = _module_api_port(args)
    code, data = _module_request(port, "GET", "/api/modules")
    if code != 200:
        return _module_fail(port, code, data)
    modules = (data or {}).get("modules") or []
    if not modules:
        print(f"还没有安装模块（引擎 127.0.0.1:{port}）")
        print("  从目录安装：digital-life module install <模块目录>")
        return 0
    print(f"已安装模块（引擎 127.0.0.1:{port}）：")
    for rec in modules:
        _module_print_record(rec)
    return 0


def _module_status(args: argparse.Namespace) -> int:
    if not args.id:
        return _module_list(args)
    port = _module_api_port(args)
    code, data = _module_request(port, "GET", f"/api/modules/{args.id}/logs")
    if code != 200:
        return _module_fail(port, code, data)
    print(f"{args.id}  进程：{_module_process_line((data or {}).get('process'), (data or {}).get('run_mode') == 'managed')}")
    log = str((data or {}).get("log") or "").splitlines()
    if log:
        print(f"--- 连接器日志（最后 {min(args.lines, len(log))} 行）---")
        print("\n".join(log[-args.lines:]))
    else:
        print("（还没有连接器日志：没拉起过，或进程没有输出）")
    return 0


def _module_preview(args: argparse.Namespace) -> int:
    port = _module_api_port(args)
    code, data = _module_request(port, "POST", "/api/modules/preview", {"path": args.path})
    if code != 200:
        return _module_fail(port, code, data)
    manifest = (data or {}).get("manifest") or {}
    runtime = manifest.get("runtime") or {}
    print(f"模块：{manifest.get('name')}（id={manifest.get('id')}）v{manifest.get('version')}"
          f"  {'已安装 ' + manifest['installed_version'] if manifest.get('installed') else '未安装'}")
    print(f"目录：{manifest.get('dir')}")
    print(f"运行：{runtime.get('kind') or '未声明'} · "
          f"{_MODULE_MODE_LABELS.get(str(runtime.get('run_mode') or ''), '不拉起进程')}"
          + (f" · {runtime.get('run')}" if runtime.get("run") else ""))
    print("授权提交的事件类型：")
    for ev in manifest.get("events") or []:
        print(f"  · {ev.get('id')}  {ev.get('display_name') or ''}")
    servers = [t for t in (manifest.get("tools") or []) if not t.get("ref_only")]
    if servers:
        print("随模块安装的 MCP 服务：")
        for srv in servers:
            print(f"  · {srv.get('mcp')}（{srv.get('transport')}"
                  + (f" {srv.get('url')}" if srv.get("url") else f" {srv.get('command')}") + "）")
    if manifest.get("skills"):
        print(f"捆绑技能：{', '.join(manifest['skills'])}")
    if manifest.get("config_schema"):
        print(f"业务参数：{len(manifest['config_schema'])} 项（安装后在模块详情里填）")
    for warning in manifest.get("warnings") or []:
        print(f"  ⚠ {warning}")
    print("  → 确认无误后安装：digital-life module install " + (manifest.get("dir") or args.path))
    return 0


def _module_install(args: argparse.Namespace) -> int:
    port = _module_api_port(args)
    code, data = _module_request(port, "POST", "/api/modules/install", {"path": args.path})
    if code not in (200, 201):
        return _module_fail(port, code, data)
    data = data or {}
    print(f"✓ {'已安装' if data.get('created') else '已更新声明（令牌不变）'}：{data.get('module_id')}")
    _module_print_record(data.get("record") or {}, data.get("process"))
    if data.get("token"):
        print(f"  令牌：{data['token']}")
        print("  （只显示这一次；已写进模块数据目录 connection.json，托管进程启动时自动带上）")
    for note in data.get("notes") or []:
        print(f"  · {note}")
    return 0


def _module_enable(args: argparse.Namespace, enabled: bool) -> int:
    port = _module_api_port(args)
    code, data = _module_request(port, "PATCH", f"/api/modules/{args.id}", {"enabled": enabled})
    if code != 200:
        return _module_fail(port, code, data)
    rec = (data or {}).get("record") or {}
    print(f"✓ {args.id} {'已启用' if rec.get('enabled') else '已停用'} · "
          f"进程：{_module_process_line((data or {}).get('process'), _module_managed(rec))}")
    return 0


def _module_uninstall(args: argparse.Namespace) -> int:
    if not args.yes:
        answer = input(f"卸载模块 {args.id}（停进程、清凭据与数据目录、撤掉它声明的 MCP 服务）？[y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            print("已取消")
            return 0
    port = _module_api_port(args)
    code, data = _module_request(port, "DELETE", f"/api/modules/{args.id}")
    if code != 200:
        return _module_fail(port, code, data)
    print(f"✓ 已卸载 {args.id}")
    return 0


def _module(args: argparse.Namespace) -> int:
    handlers = {
        "list": _module_list,
        "status": _module_status,
        "preview": _module_preview,
        "install": _module_install,
        "enable": lambda a: _module_enable(a, True),
        "disable": lambda a: _module_enable(a, False),
        "uninstall": _module_uninstall,
    }
    handler = handlers.get(args.module_command or "")
    if handler is None:
        print("用法: digital-life module list|status [id]|preview <目录>|install <目录>|"
              "enable <id>|disable <id>|uninstall <id>")
        return 2
    return handler(args)


def _init(args: argparse.Namespace) -> int:
    """Bootstrap a new Digital Life instance.

    无 --display-name → 只打印指引（首启 start 自动预置出厂实例）
    有 --display-name <name> → 建 1 个自定义实例
    """
    if args.display_name:
        from infrastructure.bootstrap.instance import init_instance
        init_instance(args.display_name)
        print(f"✓ Instance '{args.display_name}' bootstrapped.")
        print("  下一步: digital-life start")
    else:
        # 全新装机首启 `digital-life start` 会自动预置小满+小力+内部群（出厂预设），
        # init 不再隐式创建任何实例；要建自定义实例用 --display-name。
        print("未指定 --display-name。")
        print("  全新装机直接 `digital-life start`：首启自动预置 小满+小力+内部群。")
        print("  要建自定义实例: digital-life init --display-name <name>")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="digital-life")
    subparsers = parser.add_subparsers(dest="command")

    start = subparsers.add_parser("start", help="Start the digital life runtime")
    # default=None: 不传时走代码默认 8642;可 shell export API_SERVER_PORT 覆盖
    # 固定端口,避免端口漂移导致的浏览器/cache/文档对不上 bug
    # 传 'auto' 仍可显式找空闲端口(开发场景); 数字显式锁定
    start.add_argument("--api-port", default=None, help="API server port (默认 8642 走 config); 'auto' 找空闲或显式数字")
    start.add_argument("--foreground", action="store_true", help="Run in foreground instead of background")
    start.add_argument("--health-wait", type=float, default=2.0, help="Seconds to wait for early startup failure")
    start.set_defaults(func=_start)

    stop = subparsers.add_parser("stop", help="Stop the digital life runtime")
    stop.add_argument("--timeout", type=float, default=20.0)
    stop.add_argument("--kill", action=argparse.BooleanOptionalAction, default=True)
    stop.set_defaults(func=_stop)

    restart = subparsers.add_parser("restart", help="Restart the digital life runtime")
    restart.add_argument("--api-port", default=None, help="API server port (默认 8642 走 config); 'auto' 找空闲或显式数字")
    restart.add_argument("--timeout", type=float, default=20.0)
    restart.add_argument("--health-wait", type=float, default=2.0)
    restart.add_argument("--only", default=None, metavar="NAME",
                         help="T016（004 刀 3）：只重启指定进程（instance:<id> 或 "
                              "模块名），其他进程不动——滚动发布。不指定则全量 restart。")
    restart.set_defaults(func=_restart)

    status = subparsers.add_parser("status", help="Show runtime status")
    status.set_defaults(func=_status)

    logs = subparsers.add_parser("logs", help="Show runtime logs")
    logs.add_argument("-n", "--lines", type=int, default=80)
    logs.add_argument("-f", "--follow", action="store_true")
    logs.set_defaults(func=_logs)

    init_cmd = subparsers.add_parser("init", help="Bootstrap new Digital Life instances")
    init_cmd.add_argument("--display-name", default=None,
                         help="Custom instance name. 不传则只打印指引（首启 start 会自动预置出厂实例）")
    init_cmd.set_defaults(func=_init)

    module = subparsers.add_parser("module", help="生态模块：安装 / 启停 / 查看（走引擎接口）")
    module.add_argument("--api-port", type=int, default=None,
                        help="引擎 API 端口（默认读上次启动记录，再退回 8642）")
    module_sub = module.add_subparsers(dest="module_command")
    module_sub.add_parser("list", help="已安装模块与运行状态")
    m_status = module_sub.add_parser("status", help="某个模块的进程状态与连接器日志尾部")
    m_status.add_argument("id", nargs="?", default=None, help="不填等于 list")
    m_status.add_argument("-n", "--lines", type=int, default=40)
    m_preview = module_sub.add_parser("preview", help="只读模块目录的声明，看授权项，不安装")
    m_preview.add_argument("path", help="模块目录（含 module.yaml）")
    m_install = module_sub.add_parser("install", help="从目录安装（重复安装 = 更新声明，令牌不变）")
    m_install.add_argument("path", help="模块目录（含 module.yaml）")
    module_sub.add_parser("enable", help="启用模块（托管模块同时拉起进程）").add_argument("id")
    module_sub.add_parser("disable", help="停用模块（托管进程随之停止，网关拒收其事件）").add_argument("id")
    m_uninstall = module_sub.add_parser("uninstall", help="卸载模块")
    m_uninstall.add_argument("id")
    m_uninstall.add_argument("--yes", "-y", action="store_true", help="不再确认")
    module.set_defaults(func=_module)

    args = parser.parse_args(argv)
    if not hasattr(args, "func"):
        parser.print_help()
        return 2
    return int(args.func(args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
