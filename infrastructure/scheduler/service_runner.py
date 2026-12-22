"""服务调度循环 — master 内常驻线程：扫服务队列 → 抢 lease → spawn worker。

为什么存在：实例型的 cron 线程寄生在长驻实例进程里；服务 worker 是
ephemeral 进程，没有宿主跑 tick——由本循环代替（设计文档 v1.1 第七章
C 类"服务调度循环"，v1.1 补扫项）。

语义：
  - 只扫 active 服务（archived = 服务开关关，"归档后再发不拉起"）。
  - due 判断与 sqlite_bus.pop_due_events 同一 SQL 语义（未消费 + 到期 +
    channel 前缀），但这里是跨服务只读探测，直连各服务 state.db，
    不切 ContextVar。
  - 同一服务同时只允许一个 worker：spawn 前抢 DB lease（holder=master:pid），
    worker 退出后 reap 释放。master 死亡留下的僵尸 lease 由
    DEFAULT_LEASE_STALE_SECONDS 超时兜底（worker 侧同样过这道闸）。
  - spawn 出来的 worker 继承 L4_SERVICE_LEASE_HOLDER，worker 启动时
    续租校验，防止手工 worker 与循环 worker 并发。
"""

from __future__ import annotations

import logging
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

logger = logging.getLogger("digital_life.infrastructure.scheduler.service_runner")

_DEFAULT_SCAN_INTERVAL = 10.0

_ACTIVE: "ServiceWorkerLoop | None" = None   # master 内单例（写侧敲门用）


def register_active(loop: "ServiceWorkerLoop") -> None:
    global _ACTIVE
    _ACTIVE = loop


def kick_scheduler() -> None:
    """敲门：有新事项（服务事件投递/闹钟登记）——调度线程立即醒来处理。

    子进程上下文里的调用摸不到 master 内存 Event（无害）：登记簿的
    next_due=now 会让 _sleep_timeout 返回 0，最迟下轮立即处理。
    """
    if _ACTIVE is not None:
        _ACTIVE.kick()


def peek_next_due(service_id: str) -> str | None:
    """读服务私有库里下一次未触发的到期（timers + 事件取早者）。

    目录簿自愈的事实源：probe 后调用，把簿行刷成服务库的真实下一响。
    未消费的立即事件（fire_at NULL）按「现在」算——簿行保持到期态，
    持续 probe 直到被消费/拉起。None = 已无任何未触发项（簿行应除名）。
    """
    db_path = service_state_db_path(service_id)
    if not db_path.exists():
        return None
    try:
        conn = sqlite3.connect(str(db_path), timeout=3.0)
        try:
            t = conn.execute(
                "SELECT MIN(fire_at) FROM timers WHERE fired_at IS NULL"
            ).fetchone()[0]
            e = conn.execute(
                "SELECT MIN(fire_at) FROM events "
                "WHERE consumed_at IS NULL AND fire_at IS NOT NULL"
            ).fetchone()[0]
            immediate = conn.execute(
                "SELECT 1 FROM events WHERE consumed_at IS NULL AND fire_at IS NULL LIMIT 1"
            ).fetchone()
        finally:
            conn.close()
        from domain.lifecycle.clock import now_iso

        cands = [x for x in (t, e) if x]
        if immediate:
            cands.append(now_iso())
        return min(cands) if cands else None
    except sqlite3.Error:
        return None


def service_state_db_path(service_id: str) -> Path:
    from infrastructure.config import resolve_runtime_dir

    return resolve_runtime_dir(service_id) / "data" / "state.db"


def has_due_events(service_id: str, kinds: tuple[str, ...] | None = None) -> bool:
    """只读探测服务的到期未消费事件（SQL 语义对齐 sqlite_bus.pop_due_events）。

    kinds: 订阅过滤（特性 3——闹钟等未订阅 kind 到期也不触发拉起）。
    None = 不过滤（订阅 all 或测试直查）。
    """
    db_path = service_state_db_path(service_id)
    if not db_path.exists():
        return False
    kind_clause = ""
    params: list[str] = []
    if kinds is not None:
        if not kinds:
            return False
        kind_clause = " AND kind IN (%s)" % ",".join("?" * len(kinds))
        params.extend(kinds)
    try:
        from domain.lifecycle.clock import now_iso

        conn = sqlite3.connect(str(db_path), timeout=3.0)
        try:
            row = conn.execute(
                "SELECT 1 FROM events WHERE consumed_at IS NULL"
                " AND (fire_at IS NULL OR fire_at <= ?)"
                " AND channel LIKE ?" + kind_clause + " LIMIT 1",
                [now_iso(), f"instance:{service_id}%"] + params,
            ).fetchone()
        finally:
            conn.close()
        return row is not None
    except sqlite3.Error as exc:
        logger.debug("service %s state.db probe failed: %s", service_id[:12], exc)
        return False


def _fire_service_alarms(service_id: str) -> None:
    """把服务的到期 timer 转成事件——对齐实例 cron tick 的 fire_due_alarms 职责。

    服务无常驻 cron，调度循环是它唯一的 tick。上下文与叫醒抑制跟
    emit_to_service 同一姿势：事件落服务私有库，wake 决策归本循环。
    转换出的 kind 是否触发拉起由订阅闸（has_due_events 的 kinds）决定。
    """
    from domain.lifecycle.events import (
        reset_instance_context,
        reset_wake_suppressed,
        set_instance_context,
        set_wake_suppressed,
    )
    from infrastructure.config import (
        reset_current_instance_id,
        set_current_instance_id,
    )

    cfg_token = set_current_instance_id(service_id)
    evt_token = set_instance_context(service_id)
    sup_token = set_wake_suppressed(True)
    try:
        from domain.lifecycle.alarms import fire_due_alarms

        fired = fire_due_alarms()
        if fired:
            logger.info(
                "SERVICE_ALARMS_FIRED service_id=%s count=%d", service_id, len(fired)
            )
    finally:
        reset_wake_suppressed(sup_token)
        reset_instance_context(evt_token)
        reset_current_instance_id(cfg_token)


class ServiceWorkerLoop:
    """单线程扫描循环。spawn 参数可注入（测试用假进程）。"""

    def __init__(
        self,
        scan_interval: float | None = None,
        stale_seconds: float | None = None,
        spawn: Callable[[str], subprocess.Popen] | None = None,
    ) -> None:
        from infrastructure.persistence import services_registry

        self._scan_interval = float(
            scan_interval or os.environ.get("SERVICE_SCAN_INTERVAL") or _DEFAULT_SCAN_INTERVAL
        )
        self._stale_seconds = float(
            stale_seconds
            or os.environ.get("SERVICE_LEASE_STALE_SECONDS")
            or services_registry.DEFAULT_LEASE_STALE_SECONDS
        )
        self._spawn = spawn or self._spawn_worker
        self._procs: dict[str, subprocess.Popen] = {}
        self._holder = f"master:{os.getpid()}"
        self._stop = threading.Event()
        self._wake = threading.Event()   # 敲门信号（写侧有新事项时 set）
        self._thread: threading.Thread | None = None

    # ── 生命周期 ──────────────────────────────────────────────────────

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._run, name="service-worker-loop", daemon=True
        )
        self._thread.start()
        register_active(self)
        logger.info(
            "Service worker loop started (interval=%.0fs holder=%s)",
            self._scan_interval, self._holder,
        )

    def stop(self) -> None:
        self._stop.set()
        # master 退出时把还活着的 worker 一并带走，避免孤儿 worker 占着 lease
        for sid, proc in list(self._procs.items()):
            if proc.poll() is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
            self._release(sid)

    def kick(self) -> None:
        """敲门：写侧有新事项（立即事件投递/闹钟登记），调度线程立即醒来。"""
        self._wake.set()

    def _sleep_timeout(self) -> float:
        """睡到目录簿最近的闹钟点；上限 scan_interval 兜治理任务节拍与子进程写簿可见延迟。

        簿空 = 纯 sleep（被敲门才醒）——休眠零消耗的实现本体。
        """
        from infrastructure.scheduler import due_index

        nxt = due_index.next_due()
        if not nxt:
            return self._scan_interval
        try:
            from domain.lifecycle.clock import now_dt, parse_iso

            secs = (parse_iso(nxt) - now_dt()).total_seconds()
            return max(0.0, min(secs, self._scan_interval))
        except Exception:
            return self._scan_interval

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:
                logger.exception("service worker loop tick failed")
            # 业务治理任务（停滞看门狗/静默信号等）经扩展点注册，各自节流
            from infrastructure import extension

            extension.run_scheduler_jobs()
            # 12-22 zhp 定稿「休眠零消耗」：不再固定间隔轮询全量服务——
            # 睡到目录簿最近的闹钟点，或被敲门打断。哪怕 kick 竞态丢失，
            # 立即事件登记的 next_due=now 会让 timeout=0 自然兜底。
            self._wake.wait(self._sleep_timeout())
            self._wake.clear()

    # ── 单轮扫描 ──────────────────────────────────────────────────────

    def tick(self) -> list[str]:
        """处理一轮到期项：只敲目录簿命中的门（休眠零消耗，12-22 zhp 定稿）。

        返回本轮 spawn 的服务 id 列表（测试断言用）。簿里没有的服务不被
        打开——扫描成本从 O(服务数) 降到 O(到期登记数，通常 0~几个)。
        """
        self._reap()
        from domain.lifecycle.clock import now_iso
        from domain.service.registry import SERVICE_WAKE_KINDS
        from infrastructure.persistence import services_registry
        from infrastructure.scheduler import due_index

        spawned: list[str] = []
        due = due_index.due_owners(now_iso())
        if not due:
            return spawned
        active = {
            svc["service_id"]: svc
            for svc in services_registry.list_services(
                status=services_registry.SERVICE_STATUS_ACTIVE
            )
        }
        for sid, _registered_due in due:
            svc = active.get(sid)
            if svc is None:
                continue   # 实例型登记（走实例 cron 链）或已归档：簿行留待自愈
            running = self._procs.get(sid)
            if running is not None and running.poll() is None:
                continue
            try:
                _fire_service_alarms(sid)
            except Exception as exc:
                logger.warning(
                    "service alarm fire failed service_id=%s: %s", sid, exc
                )
            # 订阅闸（特性 3）：恒含消息类 + 自设闹钟（SERVICE_WAKE_KINDS，
            # 单一来源在 domain.service.registry）；订阅 all 则不过滤
            subs = svc.get("subscriptions")
            kinds = None if subs == "all" else tuple(
                SERVICE_WAKE_KINDS | set(subs or [])
            )
            has_due = has_due_events(sid, kinds=kinds)
            # 目录自愈：probe 的事实源是服务私有库，簿行刷成真实下一响
            try:
                due_index.refresh_after_probe(sid, peek_next_due(sid))
            except Exception:
                logger.warning(
                    "due index refresh failed service_id=%s", sid, exc_info=True
                )
            if not has_due:
                continue
            if not services_registry.try_acquire_lease(sid, self._holder, self._stale_seconds):
                logger.info(
                    "SERVICE_SKIP service_id=%s reason=lease_held", sid
                )
                continue
            try:
                proc = self._spawn(sid)
            except Exception as exc:
                logger.error("service worker spawn failed service_id=%s: %s", sid, exc)
                services_registry.release_lease(sid, self._holder)
                continue
            self._procs[sid] = proc
            spawned.append(sid)
            logger.info(
                "SERVICE_SPAWNED service_id=%s pid=%s", sid, getattr(proc, "pid", "?")
            )
        return spawned

    def _reap(self) -> None:
        for sid, proc in list(self._procs.items()):
            code = proc.poll()
            if code is not None:
                self._release(sid)
                logger.info(
                    "SERVICE_WORKER_REAPED service_id=%s exit=%s", sid, code
                )

    def _release(self, sid: str) -> None:
        from infrastructure.persistence import services_registry

        services_registry.release_lease(sid, self._holder)
        self._procs.pop(sid, None)

    # ── 真实 spawn ────────────────────────────────────────────────────

    def _spawn_worker(self, service_id: str) -> subprocess.Popen:
        from infrastructure.config import get_project_root

        root = get_project_root()
        cmd = [
            sys.executable,
            str(root / "gateway" / "main.py"),
            "--service",
            service_id,
        ]
        env = os.environ.copy()
        env["DIGITAL_LIFE_INSTANCE_ID"] = service_id
        env["L4_SERVICE_LEASE_HOLDER"] = self._holder
        env["PYTHONPATH"] = os.pathsep.join([str(root), env.get("PYTHONPATH", "")])
        # 父死守护（Windows 路径）：PPID 判据在 Windows 失效，父 pid 走 env
        env["DIGITAL_LIFE_PARENT_PID"] = str(os.getpid())

        log_path = root / "var" / "logs" / "service-workers.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handle = log_path.open("a", encoding="utf-8")
        handle.write(
            f"\n--- service {service_id} spawn at {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n"
        )
        handle.flush()
        from infrastructure.platform_compat import spawn_kwargs
        return subprocess.Popen(
            cmd,
            cwd=str(root),
            env=env,
            stdout=handle,
            stderr=subprocess.STDOUT,
            **spawn_kwargs(),  # POSIX start_new_session / Windows creationflags
        )


_loop: ServiceWorkerLoop | None = None


def start_service_worker_loop() -> ServiceWorkerLoop:
    """master 启动时挂载全局循环（幂等）。"""
    global _loop
    if _loop is None:
        _loop = ServiceWorkerLoop()
    _loop.start()
    return _loop


