"""连接器监督器（G5）—— 托管（managed）连接器的进程生命周期。

specs/ecosystem-module-mechanism.md §0.4/§0.5 的落点：
- 引擎启动时按 modules.json 把 run_mode=managed 的模块拉起（伴随运行）
- 崩溃退避重启（1s→max_backoff 指数）；连续失败标记 failed 停止重试（防雪崩）
- 停止语义：SIGTERM 宽限 5s → SIGKILL；引擎停止时反向全停
- 配置注入：环境变量 DL_MODULE_TOKEN / DL_GATEWAY_URL / DL_MODULE_DIR，
  凭据读模块数据目录的 connection.json（登记时一次性写入，明文不进引擎内存）；
  另带 DL_PYTHON（引擎自己用的解释器：打包版运行目录里没有 .venv，模块启动脚本拿它兜底）
- 工作目录 = 模块来源目录（§0.3 "cwd=模块目录"）；stdout/stderr 落数据目录 connector.log

接线：master 装配处调用 start_all(specs_from_store()) / stop_all()
（infrastructure/http/server.py::run_master_gateway）；运行期的启停开关、安装、
令牌轮换、业务参数保存走 reconcile / restart（application/api/module_routes.py）。

独立类、不依赖 HTTP。
"""

from __future__ import annotations

import logging
import os
import shlex
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger("digital_life.connector_supervisor")

POLL_INTERVAL_S = 2.0
TERM_GRACE_S = 5.0
MAX_CONSECUTIVE_FAILURES = 5
STABLE_RUN_S = 60.0
"""跑够这么久再崩，不算"连续"失败：计数和退避从头来。熔断只留给真的一起来就死的崩溃循环，
不然隔几天崩一次的模块攒够五次也被永久停掉。"""
LOG_FILE = "connector.log"
# 这些是上一轮的终态；重新启用（reconcile/restart）时清零重来
_RESETTABLE_STATES = ("exited", "stopped", "failed")


def default_gateway_url() -> str:
    """本机网关地址：模块推事件、监督器写凭据都用它。端口跟引擎 API 同一个（网关挂在主 HTTP 服务上）。"""
    return f"http://127.0.0.1:{int(os.getenv('API_SERVER_PORT') or 8642)}"


# 兼容旧引用；真实地址以 default_gateway_url() 为准
DEFAULT_GATEWAY_URL = default_gateway_url()


@dataclass
class ConnectorSpec:
    """一个托管连接器的启动规格（来自 modules.json runtime 段 + 来源目录）。"""
    module_id: str
    command: str
    data_dir: Path
    cwd: Path | None = None                 # None → 数据目录（没有来源目录时的退路）
    source_dir: Path | None = None          # 模块安装时所在的目录（声明里的相对路径基准）
    gateway_url: str = field(default_factory=default_gateway_url)
    max_backoff_s: float = 60.0


@dataclass
class _ProcState:
    proc: subprocess.Popen | None = None
    # ""=待首拉 | running | exited=干净退出(终态,不重拉) | stopped=手动停止(终态)
    # crashed=崩溃待退避重拉 | failed=熔断(终态,需管理面复位) | no_credentials=待凭据
    state: str = ""
    pid: int | None = None
    started_at: float | None = None
    restarts: int = 0
    consecutive_failures: int = 0
    last_exit_code: int | None = None
    next_retry_at: float = 0.0
    backoff_s: float = 1.0
    env: dict = field(default_factory=dict)


class ConnectorSupervisor:
    """托管连接器的拉起/监督/停止。线程化轮询，start_all 后台运行。"""

    def __init__(self, poll_interval_s: float = POLL_INTERVAL_S) -> None:
        self._poll_interval = poll_interval_s
        self._states: dict[str, _ProcState] = {}
        self._specs: dict[str, ConnectorSpec] = {}
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    # ── 规格解析（store → specs） ────────────────────────────────────

    def specs_from_store(self) -> list[ConnectorSpec]:
        """从 modules.json 取 managed+enabled 且有启动命令的模块。"""
        from infrastructure.module_store import STORE, module_data_dir

        specs: list[ConnectorSpec] = []
        for rec in STORE.list():
            runtime = rec.get("runtime") or {}
            if runtime.get("kind") != "external" or runtime.get("run_mode") != "managed":
                continue
            if not rec.get("enabled") or not runtime.get("run"):
                continue
            mid = rec["id"]
            if not STORE.has_token(mid):
                continue  # 令牌已撤销：没有凭据可注入，不归监督器拉起（轮换后恢复）
            source = Path(rec["source_dir"]) if rec.get("source_dir") else None
            data_dir = module_data_dir(mid)
            specs.append(ConnectorSpec(
                module_id=mid,
                command=str(runtime["run"]),
                data_dir=data_dir,
                cwd=source if source is not None and source.is_dir() else data_dir,
                source_dir=source,
                max_backoff_s=float(((runtime.get("restart") or {}).get("max_backoff_s")) or 60.0),
            ))
        return specs

    # ── 生命周期 ─────────────────────────────────────────────────────

    def start_all(self, specs: list[ConnectorSpec]) -> None:
        """注册规格并拉起全部连接器，监督线程后台运行。幂等。"""
        with self._lock:
            for spec in specs:
                self._specs[spec.module_id] = spec
                self._states.setdefault(spec.module_id, _ProcState())
        self._ensure_thread()
        self._spawn_pending()

    def reconcile(self, module_id: str) -> str:
        """按登记表现状对齐一个模块的托管进程（启停开关、安装、删除后调用）。

        managed + enabled + 有 run → 规格入表；没在跑就拉起（上一轮的终态一并清零：
        重新启用就是重新开始），在跑的不动。否则停掉并忘掉规格——自管 / 纯声明 /
        已停用的模块不归监督器管。返回对齐后的状态（"" = 不归监督器管）。
        """
        specs = [s for s in self.specs_from_store() if s.module_id == module_id]
        if not specs:
            self.forget(module_id)
            return ""
        with self._lock:
            for spec in specs:
                self._specs[spec.module_id] = spec
            st = self._states.setdefault(module_id, _ProcState())
            if st.proc is None and st.state in _RESETTABLE_STATES:
                self._states[module_id] = _ProcState()
        self._ensure_thread()
        self._spawn_pending()
        with self._lock:
            return self._states[module_id].state

    def restart(self, module_id: str) -> str:
        """重启一个托管模块（令牌轮换、业务参数保存后调用，让新凭据/新参数生效）。

        规格不在表里（停用后重新启用、撤销后轮换令牌）先按登记表对齐——对齐本身
        就会用新凭据拉起，不必再停一次。在跑的停掉重拉；没在跑的清状态交给下一轮
        poll。不归监督器管的返回 ""。
        """
        with self._lock:
            known = module_id in self._specs
        if not known:
            return self.reconcile(module_id)
        self.stop(module_id)
        with self._lock:
            if module_id in self._states:
                self._states[module_id] = _ProcState()
        self._ensure_thread()
        self._spawn_pending()
        return self.status().get(module_id, {}).get("state", "")

    def stop_all(self) -> None:
        """引擎停止时反向全停（SIGTERM→宽限→SIGKILL）。"""
        self._stop_event.set()
        with self._lock:
            mids = list(self._states)
        for mid in mids:
            self.stop(mid, supervisor_stopping=True)

    def stop(self, module_id: str, *, supervisor_stopping: bool = False) -> None:
        with self._lock:
            st = self._states.get(module_id)
            if st is None or st.proc is None or st.proc.poll() is not None:
                if st is not None:
                    st.state = "stopped"
                return
            proc, st.proc = st.proc, None
        try:
            # 停法住兼容层：POSIX=TERM→宽限→KILL（原样）；Windows=整棵树收掉
            # （.cmd 包装器启动的模块，孙进程不收会占着 connector.log 句柄成孤儿）
            from infrastructure.platform_compat import stop_process_tree

            stop_process_tree(proc, grace_s=TERM_GRACE_S)
        except Exception:
            logger.warning("connector stop error: %s", module_id, exc_info=True)
        with self._lock:
            st.state = "stopped"
            st.last_exit_code = proc.returncode
            st.pid = None
        if not supervisor_stopping:
            logger.info("CONNECTOR_STOPPED module=%s", module_id)

    def forget(self, module_id: str) -> None:
        """模块被删除或改成非托管：停进程、抹掉规格和状态。"""
        self.stop(module_id)
        with self._lock:
            self._specs.pop(module_id, None)
            self._states.pop(module_id, None)

    def status(self) -> dict[str, dict]:
        with self._lock:
            return {
                mid: {
                    "state": st.state,
                    "pid": st.proc.pid if st.proc and st.proc.poll() is None else None,
                    "restarts": st.restarts,
                    "consecutive_failures": st.consecutive_failures,
                    "last_exit_code": st.last_exit_code,
                    "started_at": st.started_at,
                }
                for mid, st in self._states.items()
            }

    # ── 内部：拉起与监督循环 ─────────────────────────────────────────

    def _ensure_thread(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._loop, name="connector-supervisor", daemon=True)
            self._thread.start()
        else:
            self._stop_event.clear()  # stop_all 之后又有人启用：让还在收尾的循环继续跑

    def _connection_env(self, spec: ConnectorSpec) -> dict | None:
        """从模块数据目录的 connection.json 取 token（登记时一次性写入）。

        明文 token 不进引擎内存态——supervisor 只做文件→子进程 env 的搬运。
        缺文件返回 None（状态 no_credentials，提示先在面板拿 token 配置）。
        """
        conn = spec.data_dir / "connection.json"
        if not conn.exists():
            return None
        try:
            import json

            data = json.loads(conn.read_text(encoding="utf-8"))
            token = str(data.get("token") or "")
            if not token:
                return None
            return {
                "DL_MODULE_TOKEN": token,
                "DL_GATEWAY_URL": data.get("gateway_url") or spec.gateway_url,
                "DL_MODULE_DIR": str(spec.data_dir),
                "DL_PYTHON": sys.executable,
            }
        except Exception:
            logger.warning("connection.json unreadable: %s", conn, exc_info=True)
            return None

    def _log_sink(self, module_id: str, spec: ConnectorSpec):
        """子进程 stdout/stderr 落 <数据目录>/connector.log（§0.5 第 3 条：日志引擎全收，面板可看）。"""
        try:
            spec.data_dir.mkdir(parents=True, exist_ok=True)
            handle = open(spec.data_dir / LOG_FILE, "a", encoding="utf-8", errors="replace")
        except OSError:
            logger.warning("connector log unavailable: %s", spec.data_dir / LOG_FILE, exc_info=True)
            return None
        handle.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')} spawn module={module_id} cmd={spec.command} ---\n")
        handle.flush()
        return handle

    def _spawn(self, module_id: str) -> None:
        """拉起一个连接器。全程持锁：接口线程（安装/启停）和监督线程都会调
        _spawn_pending，检查"没在跑"和登记 proc 之间若放开锁，两边各拉一个，
        多出来的那个不归监督器管（连接器日志里两条 spawn 的实锤）。"""
        with self._lock:
            spec = self._specs.get(module_id)
            st = self._states.get(module_id)
            if spec is None or st is None or st.proc is not None:
                return
            env_extra = self._connection_env(spec)
            if env_extra is None:
                st.state = "no_credentials"
                return
            env = {**os.environ, **env_extra}
            sink = self._log_sink(module_id, spec)
            from infrastructure.platform_compat import hidden_console_kwargs

            try:
                proc = subprocess.Popen(
                    shlex.split(spec.command),
                    cwd=str(spec.cwd) if spec.cwd and spec.cwd.exists() else None,
                    env=env,
                    stdin=subprocess.DEVNULL,  # 模块不该读到引擎的标准输入（stdio 型子进程会把它吃掉）
                    stdout=sink if sink is not None else subprocess.DEVNULL,
                    stderr=subprocess.STDOUT if sink is not None else subprocess.DEVNULL,
                    # Windows 打包版里引擎无控制台：不带它，长驻模块会顶着一个黑窗跑
                    **hidden_console_kwargs(),
                )
            except Exception:
                logger.warning("connector spawn failed: %s", module_id, exc_info=True)
                st.state = "crashed"
                st.consecutive_failures += 1
                st.next_retry_at = time.monotonic() + st.backoff_s
                st.backoff_s = min(st.backoff_s * 2, spec.max_backoff_s)
                return
            finally:
                if sink is not None:
                    sink.close()  # 子进程已持有自己的副本
            st.proc = proc
            st.state = "running"
            st.pid = proc.pid
            st.started_at = time.time()
        logger.info("CONNECTOR_STARTED module=%s pid=%s cmd=%s", module_id, proc.pid, spec.command)

    def _spawn_pending(self) -> None:
        # 可拉起 = 待首拉 / 崩溃退避到期 / 凭据就绪；"failed"（熔断）与 "exited"/
        # "stopped"（终态）不在列表——重启需管理面显式操作
        with self._lock:
            pending = [mid for mid, st in self._states.items()
                       if st.proc is None and st.state in ("", "no_credentials", "crashed")]
        for mid in pending:
            with self._lock:
                st = self._states.get(mid)
                if st and st.next_retry_at > time.monotonic():
                    continue
            self._spawn(mid)

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            self._reap_and_retry()
            self._stop_event.wait(self._poll_interval)

    def _reap_and_retry(self) -> None:
        with self._lock:
            items = list(self._states.items())
        now = time.monotonic()
        for mid, st in items:
            proc, spec = st.proc, self._specs.get(mid)
            if proc is None:
                continue
            code = proc.poll()
            if code is None:
                continue
            with self._lock:
                if st.proc is not proc:
                    continue  # stop()/restart() 已接手这个进程（主动停，不算崩溃，不重拉）
                st.proc = None
                st.last_exit_code = code
                st.pid = None
                if code == 0:
                    st.state = "exited"  # 干净退出=连接器自己决定停，不重拉
                    st.consecutive_failures = 0
                    st.backoff_s = 1.0
                    continue
                st.state = "crashed"
                st.restarts += 1
                if st.started_at is not None and time.time() - st.started_at >= STABLE_RUN_S:
                    st.consecutive_failures, st.backoff_s = 0, 1.0  # 稳定运行过一阵才崩：不是连续失败
                st.consecutive_failures += 1
                max_backoff = spec.max_backoff_s if spec else 60.0
                if st.consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                    st.state = "failed"  # 防雪崩：停止重试，面板红点
                    logger.warning("CONNECTOR_FAILED module=%s exits=%s", mid, st.consecutive_failures)
                    continue
                st.next_retry_at = now + st.backoff_s
                st.backoff_s = min(st.backoff_s * 2, max_backoff)
            logger.warning("CONNECTOR_CRASHED module=%s exit=%s restarts=%s", mid, code, st.restarts)
        self._spawn_pending()


def tail_connector_log(module_id: str, max_bytes: int = 64 * 1024) -> str:
    """读一个模块连接器日志的尾部（给管理面日志接口用）。没有日志返回空串。"""
    from infrastructure.module_store import module_data_dir

    path = module_data_dir(module_id) / LOG_FILE
    try:
        if not path.is_file():
            return ""
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - max_bytes))
            data = handle.read(max_bytes)
    except OSError:
        return ""
    text = data.decode("utf-8", errors="replace")
    if len(data) >= max_bytes and "\n" in text:
        text = text.split("\n", 1)[1]  # 掐掉开头被截断的半行
    return text


SUPERVISOR = ConnectorSupervisor()
