"""desktopctl 常驻代理——热着常驻、闲了冷却、来了再热（2026-12-25 zhp「开始做的话，
那就是进入到常驻状态，等他长时间没操作的话，进入到冷却状态」）。

解决「每发操作起一个全新 python 进程、0.4~0.5 秒纯启动」的税：重件（Quartz/
mss/PIL/executor）装一次，之后每发操作变成 socket 上发一条消息（几十毫秒级）。
空闲 DESKTOPCTL_SERVE_IDLE_S（缺省 30 分钟，与 ring 同款）自动退场=「冷却」；
下一发操作由 CLI ensure 重新拉起（付一次冷启动，随后回到热路）。

协议（AF_UNIX 流式，一行一请求）：
  请求 {"argv": [...], "cwd": "...", "env": {白名单上下文键}, "family": "..."}
  回复 {"exit": int, "out": "...", "err": "..."}
服务端用与 CLI 同一个 build_parser + dispatch 跑 argv——行为与直跑零漂移；
env 白名单（实例上下文/cwd）按请求临时套用再还原，帧自报（screen_frame）
落到请求方实例，不落到出生家族。

家族归属：daemon 出生时记下家族（DESKTOPCTL_FAMILY > __CFBundleIdentifier >
"bare"），请求家族不符就拒绝——客户端停掉重拉（照 ring 换源重起的手法），
保证她的操作永远跑在引擎归属的服务上、我的诊断跑在我的上，采集上下文互不
串家。逃生口 DESKTOPCTL_SERVE=off：客户端直跑，一切照旧。

Windows 移植注意：AF_UNIX 是 POSIX 件，地址解析收在 daemon_dir()/sock_path()
两处，端换名管道时只动这两处（[[zhp-dual-platform-decoupling]]）。
"""
from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

DEFAULT_IDLE_S = 1800.0

# 随请求白名单携带的上下文键：帧自报（screen_frame→/internal/events/emit）、
# 引擎根解析、接地定位兜底密钥只认这几个；其余环境一概不动
# （DESKTOPCTL_FAMILY/SERVE 刻意不在列：前者是家族出身、后者是逃生口，跟出生进程走）。
ENV_KEYS = ("L4_INSTANCE_ID", "DIGITAL_LIFE_INSTANCE_ID", "API_SERVER_PORT",
            "DIGITAL_LIFE_ROOT", "L4_HOME", "DL_MODULE_DIR", "DESKTOPCTL_HOME",
            "DESKTOPCTL_API_KEY")


def daemon_dir() -> Path:
    from .config import state_home

    return state_home() / "daemon"


def sock_path() -> Path:
    return daemon_dir() / "d.sock"


def index_path() -> Path:
    return daemon_dir() / "daemon.json"


def log_path() -> Path:
    return daemon_dir() / "daemon.log"


def family() -> str:
    """请求方/出生方共同的家族标识（采集上下文跟着它走）。"""
    return (os.environ.get("DESKTOPCTL_FAMILY")
            or os.environ.get("__CFBundleIdentifier")
            or "bare").strip() or "bare"


def serve_enabled() -> bool:
    """逃生口：DESKTOPCTL_SERVE=off 一切照旧直跑。"""
    return (os.environ.get("DESKTOPCTL_SERVE") or "").strip().lower() not in ("off", "0", "false", "no")


def _read_index() -> dict[str, Any]:
    try:
        return json.loads(index_path().read_text(encoding="utf-8"))
    except Exception:
        return {}


def _write_index(patch: dict[str, Any]) -> None:
    d = daemon_dir()
    d.mkdir(parents=True, exist_ok=True)
    idx = _read_index()
    idx.update(patch)
    tmp = index_path().with_suffix(".tmp")
    tmp.write_text(json.dumps(idx, ensure_ascii=False), encoding="utf-8")
    tmp.replace(index_path())


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def is_alive() -> bool:
    idx = _read_index()
    pid = int(idx.get("pid") or 0)
    return _pid_alive(pid) and sock_path().exists()


# ── 服务端 ────────────────────────────────────────────────────────────────────


def run(*, idle_s: float = DEFAULT_IDLE_S,
        now: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep) -> int:
    """daemon 本体：听请求→同款派发→回 JSON；idle_s 秒没请求自退（冷却）。"""
    d = daemon_dir()
    d.mkdir(parents=True, exist_ok=True)
    sp = sock_path()
    for stale in (sp,):
        try:
            stale.unlink()
        except FileNotFoundError:
            pass
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(sp))
    srv.listen(4)
    srv.settimeout(0.25)   # accept 节拍：stop() 等死与闲时冷却的粒度上限

    # 单实例锁语义：写 index 的 pid 即占坑；后来者 ensure 见 pid 活着就不拉。
    _write_index({"pid": os.getpid(), "family": family(), "started": now(),
                  "requests": 0, "idle_s": idle_s, "last_exit": None})

    stop_flag = {"now": False}
    exit_reason_holder = {"reason": "idle"}

    def _term(*_: Any) -> None:
        stop_flag["now"] = True
        exit_reason_holder["reason"] = "sigterm"

    try:   # 非 main 线程（测试替身）不能装信号处理器；daemon 生产形态在 main 线程
        signal.signal(signal.SIGTERM, _term)
        signal.signal(signal.SIGINT, _term)
    except ValueError:
        pass

    last_activity = now()
    try:
        while not stop_flag["now"]:
            if now() - last_activity > idle_s:
                break
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            last_activity = now()
            try:
                conn.settimeout(600.0)
                with conn:
                    _handle_one(conn)   # 记账在回包之前：客户端见回包时账必已落
                last_activity = now()
            except Exception as exc:   # 单请求失败不破服务
                try:
                    log_path().parent.mkdir(parents=True, exist_ok=True)
                    with log_path().open("a", encoding="utf-8") as fh:
                        fh.write(f"{now():.0f} handler error: {exc!r}\n")
                except Exception:
                    pass
    finally:
        srv.close()
        try:
            sp.unlink()
        except FileNotFoundError:
            pass
        _write_index({"pid": 0, "last_exit": exit_reason_holder["reason"],
                      "last_exit_ts": now()})
    return 0


def _handle_one(conn: socket.socket) -> bool:
    """读一行请求→跑同款派发→回一行 JSON。返回是否真的派发执行了
    （空包/坏包/家族不符都算拒收，客户端重拉重投——本发没跑过，无二次执行风险）。"""
    buf = b""
    while not buf.endswith(b"\n"):
        chunk = conn.recv(65536)
        if not chunk:
            break
        buf += chunk
    line = buf.strip()
    if not line:
        _reply(conn, {"exit": 4, "out": "", "err": "empty request"})
        return False
    try:
        req = json.loads(line)
    except Exception as exc:
        _reply(conn, {"exit": 4, "out": "", "err": f"bad request: {exc}"})
        return False
    want_family = str(req.get("family") or "")
    if want_family and want_family != family():
        _reply(conn, {"exit": 5, "out": "", "err": "family_mismatch",
                      "family": family()})
        return False

    from .__main__ import run_command   # 懒 import：与 CLI 同一段派发

    old_cwd = os.getcwd()
    old_env = {k: os.environ.get(k) for k in ENV_KEYS}
    try:
        envp = req.get("env") or {}
        for k in ENV_KEYS:
            v = (envp or {}).get(k)
            if v is not None:
                os.environ[k] = str(v)
        cwd = str(req.get("cwd") or "")
        if cwd and os.path.isdir(cwd):
            os.chdir(cwd)
        exit_code, out, err = run_command(list(req.get("argv") or []))
        # 先落账再回包：拒收（空包/坏包/家族不符）不进 requests，真派发才计
        _write_index({"requests": _read_index().get("requests", 0) + 1,
                      "last_req": time.time()})
        _reply(conn, {"exit": int(exit_code), "out": out, "err": err})
        return True
    finally:
        os.chdir(old_cwd)
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _reply(conn: socket.socket, payload: dict[str, Any]) -> None:
    conn.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))


# ── 客户端 ────────────────────────────────────────────────────────────────────


def _spawn_daemon(argv: list[str]) -> subprocess.Popen:
    env = dict(os.environ)
    src = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = src + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return subprocess.Popen(
        argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True, env=env)


def ensure(*, idle_s: float | None = None,
           wait_s: float = 4.0,
           sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """不在跑就拉起 daemon（照 ring ensure 的形状：立刻返回，不排队）。"""
    idx = _read_index()
    if _pid_alive(int(idx.get("pid") or 0)) and sock_path().exists():
        return {"ok": True, "alive": True, "pid": idx.get("pid"),
                "family": idx.get("family")}
    idle = float(idle_s if idle_s is not None
                 else os.environ.get("DESKTOPCTL_SERVE_IDLE_S") or DEFAULT_IDLE_S)
    import sys
    argv = [sys.executable, "-m", "desktopctl", "daemon",
            "run", "--idle-s", str(idle)]
    _spawn_daemon(argv)
    deadline = time.time() + wait_s
    while time.time() < deadline:
        if sock_path().exists():
            return {"ok": True, "alive": "starting", "pid": _read_index().get("pid"),
                    "family": family()}
        sleep(0.05)
    return {"ok": False, "alive": False, "error": "daemon_not_ready"}


def request(argv: list[str], *, timeout_s: float = 180.0,
            family_override: str | None = None) -> dict[str, Any] | None:
    """热路：把 argv 交给 daemon 跑。连不上= None（调用方走直跑）；
    已发出去之后不再回退（请求可能在途，回退=二次点击风险）。"""
    payload = {"argv": list(argv), "cwd": os.getcwd(),
               "env": {k: os.environ[k] for k in ENV_KEYS if os.environ.get(k)},
               "family": family_override or family()}
    try:
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        conn.settimeout(timeout_s)
        conn.connect(str(sock_path()))
        conn.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
    except OSError:
        return None
    buf = b""
    try:
        while not buf.endswith(b"\n"):
            chunk = conn.recv(65536)
            if not chunk:
                break
            buf += chunk
    except socket.timeout:
        conn.close()
        return {"exit": 4, "out": "", "err": json.dumps(
            {"ok": False, "error": "daemon_timeout",
             "message": "常驻代理超时未回（请求可能在途，已停止重试以防二次执行）"},
            ensure_ascii=False)}
    finally:
        try:
            conn.close()
        except OSError:
            pass
    line = buf.strip().decode("utf-8", "replace")
    if not line:
        return None
    try:
        return json.loads(line)
    except Exception:
        return None


def stop(*, timeout_s: float = 3.0,
         sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """叫 daemon 收工。本来就不在也算成功。"""
    pid = int(_read_index().get("pid") or 0)
    if pid == os.getpid():   # 索引里是自己（测试同进程替身）——不该信号自己
        return {"ok": True, "stopped": False, "pid": pid, "note": "self"}
    stopped = False
    if _pid_alive(pid):
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.kill(pid, sig)
            except OSError:
                break
            deadline = time.time() + timeout_s
            while _pid_alive(pid) and time.time() < deadline:
                sleep(0.05)
            if not _pid_alive(pid):
                stopped = True
                break
    else:
        stopped = True
    try:
        sock_path().unlink()
    except FileNotFoundError:
        pass
    _write_index({"pid": 0, "last_exit": "stopped", "last_exit_ts": time.time()})
    return {"ok": True, "stopped": stopped, "pid": pid}


def status() -> dict[str, Any]:
    idx = _read_index()
    return {"ok": True, "alive": _pid_alive(int(idx.get("pid") or 0)),
            "sock_exists": sock_path().exists(),
            "enabled": serve_enabled(),
            "family": family(),
            "index": idx}
