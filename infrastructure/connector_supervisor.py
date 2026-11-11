"""连接器监督器（G5）—— 托管（managed）连接器的进程生命周期。

specs/ecosystem-module-mechanism.md §0.4/§0.5 的落点：
- 引擎启动时按 modules.json 把 run_mode=managed 的模块拉起（伴随运行）
- 崩溃退避重启（1s→max_backoff 指数）；连续失败标记 failed 停止重试（防雪崩）
- 停止语义：SIGTERM 宽限 5s → SIGKILL；引擎停止时反向全停
- 配置注入：环境变量 DL_MODULE_TOKEN / DL_GATEWAY_URL / DL_MODULE_DIR，
  凭据读模块数据目录的 connection.json（注册时一次性写入，明文不进引擎内存）

独立类、不依赖 HTTP；启动接线（master 装配处调用 start_all）随后续批次。
"""

from __future__ import annotations

import logging
import os
import shlex
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger("digital_life.connector_supervisor")

DEFAULT_GATEWAY_URL = "http://127.0.0.1:18421"
POLL_INTERVAL_S = 2.0
TERM_GRACE_S = 5.0
MAX_CONSECUTIVE_FAILURES = 5


@dataclass
class ConnectorSpec:
    """一个托管连接器的启动规格（来自 modules.json runtime 段）。"""

    module_id: str
    command: str
    cwd: Path
    data_dir: Path
    gateway_url: str = DEFAULT_GATEWAY_URL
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
        from infrastructure.module_store import STORE

        specs: list[ConnectorSpec] = []
        for rec in STORE.list():
            runtime = rec.get("runtime") or {}
            if runtime.get("kind") != "external" or runtime.get("run_mode") != "managed":
                continue
            if not rec.get("enabled") or not runtime.get("run"):
                continue
            mid = rec["id"]
            specs.append(ConnectorSpec(
                module_id=mid,
                command=str(runtime["run"]),
                cwd=self._module_dir(mid),
                data_dir=self._module_dir(mid),
            ))
        return specs

    @staticmethod
    def _module_dir(module_id: str) -> Path:
        from infrastructure.config import get_project_root

        return get_project_root() / "config" / "module_data" / module_id

    # ── 生命周期 ─────────────────────────────────────────────────────

    def start_all(self, specs: list[ConnectorSpec]) -> None:
        """注册规格并拉起全部连接器，监督线程后台运行。幂等。"""
        with self._lock:
            for spec in specs:
                self._specs[spec.module_id] = spec
                self._states.setdefault(spec.module_id, _ProcState())
        if self._thread is None or not self._thread.is_alive():
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._loop, name="connector-supervisor", daemon=True)
            self._thread.start()
        self._spawn_pending()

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
            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=TERM_GRACE_S)
        except subprocess.TimeoutExpired:
            proc.kill()
        except Exception:
            logger.warning("connector stop error: %s", module_id, exc_info=True)
        with self._lock:
            st.state = "stopped"
            st.last_exit_code = proc.returncode
        if not supervisor_stopping:
            logger.info("CONNECTOR_STOPPED module=%s", module_id)

    def status(self) -> dict[str, dict]:
        with self._lock:
            return {
                mid: {
                    "state": st.state,
                    "pid": st.proc.pid if st.proc and st.proc.poll() is None else None,
                    "restarts": st.restarts,
                    "consecutive_failures": st.consecutive_failures,
                    "last_exit_code": st.last_exit_code,
                }
                for mid, st in self._states.items()
            }

    # ── 内部：拉起与监督循环 ─────────────────────────────────────────

    def _connection_env(self, spec: ConnectorSpec) -> dict | None:
        """从模块数据目录的 connection.json 取 token（注册时一次性写入）。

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
            }
        except Exception:
            logger.warning("connection.json unreadable: %s", conn, exc_info=True)
            return None

    def _spawn(self, module_id: str) -> None:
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
            try:
                proc = subprocess.Popen(
                    shlex.split(spec.command),
                    cwd=str(spec.cwd) if spec.cwd.exists() else None,
                    env=env,
                    stdout=subprocess.DEVNULL,  # v1: 日志走连接器自写；面板日志下一批接管道
                    stderr=subprocess.DEVNULL,
                )
            except Exception:
                logger.warning("connector spawn failed: %s", module_id, exc_info=True)
                st.state = "crashed"
                st.consecutive_failures += 1
                st.next_retry_at = time.monotonic() + st.backoff_s
                st.backoff_s = min(st.backoff_s * 2, spec.max_backoff_s)
                return
            st.proc = proc
            st.state = "running"
            st.pid = proc.pid
            st.started_at = time.monotonic()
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
            # 进程退出：0=正常停止（不重启）；非 0=崩溃（退避重启）
            with self._lock:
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


SUPERVISOR = ConnectorSupervisor()
