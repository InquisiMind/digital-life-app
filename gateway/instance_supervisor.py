"""InstanceSupervisor — master 进程管理子实例进程。

职责：
  - 读取 last_active.json 决定要起哪些实例
  - spawn 每个实例的子进程 (gateway/main.py --instance <uuid>)
  - 监视子进程健康，crash 时有限次数内重启
  - 暴露 stop() 优雅关闭所有子进程

last_active.json 格式：
  {
    "instances": ["<uuid-1>", "<uuid-2>"],
    "updated_at": "2026-06-03T17:30:00+08:00"
  }
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from infrastructure.platform_compat import (
    hard_kill_tree,
    pid_alive,
    pid_gone,
    process_command_line,
    send_knock,
    spawn_kwargs,
    term_pid,
)

logger = logging.getLogger("gateway.supervisor")


def _project_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _var_run_dir() -> Path:
    """项目根 var/run/，master 和 instance 共享。"""
    return _project_root() / "var" / "run"


def _var_logs_dir() -> Path:
    return _project_root() / "var" / "logs"


def _last_active_path() -> Path:
    return _var_run_dir() / "last_active.json"


def read_last_active() -> list[str]:
    """读活跃实例列表 —— "之前谁跑，现在还谁跑"。

    从 last_active.json 读取上次运行的实例列表；文件不存在 / 首次启动时
    fallback 到 discover_active_instances()（扫 apps/*/config/app.yaml
    里 active=true 的实例）。

    新建实例 → _handle_create_instance 会 write_last_active + 直接 spawn，
    不需要重启 gateway。
    toggle active → _handle_toggle_instance_active 会 write_last_active。
    """
    from infrastructure.config import is_instance_active, discover_instances
    from infrastructure.config import discover_active_instances
    path = _last_active_path()
    raw: list[str] = []
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8")) or {}
            raw = list(data.get("instances") or [])
        except Exception:
            raw = []
    if not raw:
        return list(discover_active_instances())
    registered = set(discover_instances())
    valid = [iid for iid in raw if iid in registered]
    removed = set(raw) - set(valid)
    if removed:
        logger.warning(
            "last_active.json has %d unregistered instance(s), pruned: %s",
            len(removed), [iid[:8] for iid in removed],
        )
    active_only = [iid for iid in valid if is_instance_active(iid)]
    if not active_only:
        discovered = list(discover_active_instances())
        if discovered:
            logger.warning(
                "last_active.json yielded 0 active instances, falling back to registry: %s",
                [iid[:8] for iid in discovered],
            )
            return discovered
        logger.warning(
            "last_active.json has %d instances but none are active: %s",
            len(raw), raw,
        )
    return active_only


def write_last_active(instance_ids: list[str]) -> None:
    path = _last_active_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "instances": list(instance_ids),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


async def _wait_until(exited: Callable[[], bool], tries: int) -> bool:
    """每 0.25s 问一次 ``exited()``，最多 tries 次（40 次=10 秒）。等的过程中让出事件循环。"""
    for _ in range(tries):
        if exited():
            return True
        await asyncio.sleep(0.25)
    return False


async def _stop_windows(pid: int, exited: Callable[[], bool]) -> bool:
    """Windows 上停一个 worker：TERM → 等 10 秒 → 整树硬杀 → 再等 4 秒。

    收编的和自拉的同一条路，差别只在「怎么算走完」（``exited``）：收编的手里只有 pid，
    问兼容层的 pid_gone；自拉的手里有句柄，Popen.poll() 等的本来就是「真走完」。
    两段等的都必须是「真走完」——Windows 的终止是发起即返回，退出码随即写上，进程却
    还在收尾；此刻报「已停」，紧接着删实例目录就撞上还占着的文件
    （platform_compat 模块 docstring 陷阱 8）。两发都没收掉就如实报失败。"""
    term_pid(pid)
    if await _wait_until(exited, tries=40):
        return True
    hard_kill_tree(pid)
    if await _wait_until(exited, tries=16):
        return True
    logger.warning("worker pid=%s：发了终止、又整树硬杀，仍在运行", pid)
    return False


@dataclass
class _InstanceProc:
    instance_id: str
    process: Optional[subprocess.Popen] = None
    restart_count: int = 0
    last_start_at: float = 0.0
    # 5 分钟窗口内的重启计数（用于有限重启策略）
    recent_restarts: list = field(default_factory=list)


class InstanceSupervisor:
    """master 进程的子进程管理器。"""

    # 重启策略：5 分钟内最多 3 次重启，超过即放弃
    RESTART_WINDOW_S = 300
    RESTART_MAX = 3

    def __init__(self) -> None:
        self._procs: dict[str, _InstanceProc] = {}
        self._adopted_pids: dict[str, int] = {}  # T015: adopt 的进程 pid
        self._stop_event = asyncio.Event()
        self._watch_task: Optional[asyncio.Task] = None
        # 子进程 stdout 直接管（仅 print / traceback / 启动早期日志）
        # 主结构化 logging 由 main.py 的 TimedRotatingFileHandler 写到
        # digital-life.log，跟这里分开避免冲突 + 保证 rotate。
        self._log_path = _var_logs_dir() / "digital-life.log"
        self._stdout_log_path = _var_logs_dir() / "stdout.log"

    async def start(self) -> None:
        """读取 last_active → spawn 所有实例。

        T013（004 刀 2）：master execution 模式下不 spawn——唤醒在 master
        进程内直接执行（set_wake_executor(True) + warmup 缓存），实例的
        边际成本 = 配置数据而非 ~250MB 常驻进程。
        """
        import os as _os
        if _os.getenv("DL_MASTER_EXECUTION", "").strip().lower() in ("1", "true", "yes"):
            logger.info("Supervisor: master execution mode — skipping all instance spawns "
                        "(wakes run in master process)")
            return
        instance_ids = read_last_active()
        if not instance_ids:
            logger.warning("No instances to start (last_active.json empty)")
            return

        # 持久化（首次启动可能是 discover 出来的）
        write_last_active(instance_ids)

        for iid in instance_ids:
            await self._spawn(iid)

        # 启动 watchdog
        self._watch_task = asyncio.create_task(self._watch_loop())
        logger.info("Supervisor started with %d instance(s)", len(instance_ids))

    def _try_adopt(self, instance_id: str) -> bool:
        """收养前代孤儿 worker（2026-11-07 事故根治，T015 adopt 补实现）。

        语义变更（2026-11-08 zhp 拍板"壳和进程一体"）：worker 已带 parent-death
        watchdog（gateway/parent_watch.py），壳杀 master 后 worker 1s 内自灭——
        本收养降级为兜底（守护线程失灵时的旧 worker 接管路径），不再是保活设计。

        壳杀引擎走 kill(-pgid) SIGKILL，而 worker spawn 时 start_new_session
        脱组幸存——「保活不连坐」（zhp 拍板的设计）只做了一半：worker 活下来
        了，但新 master 不认它，_spawn 撞 worker 自身的 pid 单例检查秒退，
        supervisor 反复 respawn 空转到 giving up（2026-11-07 22:04 三实例全灭，
        事件只能等孤儿 60s 网格 tick 捞起，knock 快路整体失效 +32~53s）。
        修法：spawn 前查 pid 文件，活着的同实例 worker 直接收养——
        _adopted_pids 登记（signal_process 走 pid 直发，knock 立即恢复）、
        proc_info.process 保持 None（watch_loop 走 adopted 存活分支）。
        cmdline 校验含 ``--instance <iid>`` 防 pid 复用误收养。
        """
        pid_file = _var_run_dir() / f"digital-life-{instance_id}.pid"
        try:
            pid = int(pid_file.read_text().strip())
        except (OSError, ValueError):
            return False
        # 便宜的核对在前：进程还在，且是本解释器的进程（Windows 上 pid 回收快，
        # 号很容易已被别的进程占用）。查命令行在 Windows 上要起一次 PowerShell
        # （冷启动数秒），而硬杀留下的 pid 文件是常态——不能每次启动都白付
        if not pid_alive(pid, ours=True):
            return False
        # 命令行经兼容层取（POSIX=ps；Windows 没有 ps，走 CIM 查询）。查不到就是
        # 没有可收养的进程。以前这里直接调 ps 并吞掉所有异常——Windows 上等于
        # 永远「不收养」，兜底路径是死的（2026-12-12 复查补通）
        out = process_command_line(pid)
        if not out or "--instance" not in out or instance_id not in out:
            return False
        if instance_id not in self._procs:
            self._procs[instance_id] = _InstanceProc(instance_id=instance_id)
        self._procs[instance_id].process = None
        self._adopted_pids[instance_id] = pid
        logger.info(
            "Adopted existing worker for %s pid=%d (orphan from previous master)",
            instance_id[:8], pid,
        )
        return True

    async def _spawn(self, instance_id: str) -> bool:
        """启动一个实例子进程。返回是否成功 spawn。"""
        # 已收养且仍活着 → 不重复收养也不 spawn
        if instance_id in self._adopted_pids:
            # Windows 上 os.kill(pid, 0) 是杀进程不是探活——走兼容层；ours=True：
            # 收养登记的号得属于同一解释器的进程（防 PID 复用认错人）
            if pid_alive(self._adopted_pids[instance_id], ours=True):
                logger.info("Instance %s adopted worker still running", instance_id[:8])
                return True
            # 收养对象死了：清登记，走正常 spawn（pid 文件由 worker finally 清）
            del self._adopted_pids[instance_id]
        # 孤儿收养优先（保活不连坐的另一半），收养不了才 spawn
        if self._try_adopt(instance_id):
            return True

        if instance_id in self._procs and self._procs[instance_id].process and self._procs[instance_id].process.poll() is None:
            logger.warning("Instance %s already running", instance_id[:8])
            return False

        if instance_id not in self._procs:
            self._procs[instance_id] = _InstanceProc(instance_id=instance_id)

        proc_info = self._procs[instance_id]
        proc_info.last_start_at = time.time()

        cmd = [sys.executable, str(_project_root() / "gateway" / "main.py"), "--instance", instance_id]
        env = os.environ.copy()
        env["L4_INSTANCE_ID"] = instance_id
        env["PYTHONPATH"] = os.pathsep.join([str(_project_root()), env.get("PYTHONPATH", "")])
        # 告知 master 端口（2026-11-09 子代理回执快路）：worker 里的 knock
        # hook 经 master HTTP /knock 端点跨进程敲门（服务 worker 再 spawn
        # 的子代理 worker 走 env 继承链，无需逐层传）。
        env.setdefault(
            "DIGITAL_LIFE_GATEWAY_PORT",
            os.getenv("API_SERVER_PORT") or "8642",
        )
        # 父死守护（Windows 路径）：Windows 孤儿 PPID 不变 1，父 pid 走 env
        # 传给 worker 的 parent_watch 轮询判活（POSIX 仍用 PPID==1 判据）。
        env["DIGITAL_LIFE_PARENT_PID"] = str(os.getpid())

        try:
            # 子进程 stdout/stderr 重定向到 raw stdout 日志（仅捕获 print / traceback /
            # 子进程启动早期日志）——主日志 digital-life.log 由 main.py 的
            # TimedRotatingFileHandler 单独写。两个文件分开避免冲突 + 同时具备
            # rotate 能力。
            self._stdout_log_path.parent.mkdir(parents=True, exist_ok=True)
            log_handle = self._stdout_log_path.open("a", encoding="utf-8")
            log_handle.write(f"\n--- instance {instance_id[:8]} start at {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n")
            log_handle.flush()
            process = subprocess.Popen(
                cmd,
                cwd=str(_project_root()),
                env=env,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                # 独立进程组，便于 stop 时 kill 整组；壳退出场景由 worker 的
                # parent-death watchdog 收拢（gateway/parent_watch.py，2026-11-08
                # zhp 拍板"壳和进程一体"，"保活不连坐"废止）。
                # Windows：start_new_session 是 POSIX 专属（TypeError）→ 兼容层
                # 换 creationflags；stdin=PIPE 是 Windows 的 knock 通道
                # （platform_compat.send_knock 往里写行，等价 SIGUSR2）。
                **spawn_kwargs(stdin_pipe=True),
            )
            proc_info.process = process
            logger.info("Spawned instance %s pid=%d", instance_id[:8], process.pid)
            return True
        except Exception as exc:
            logger.error("Failed to spawn instance %s: %s", instance_id[:8], exc)
            return False


    async def add_instance(self, instance_id: str) -> bool:
        """前端开新实例时调用：spawn 子进程 + append 到 last_active.json。

        返回是否成功 spawn（已被 is_instance_active 排除/in 已在跑则返回 False）。
        """
        from infrastructure.config import is_instance_active
        if not is_instance_active(instance_id):
            logger.warning("add_instance %s aborted: active=False in config", instance_id[:8])
            return False
        if instance_id in self._procs and self._procs[instance_id].process and self._procs[instance_id].process.poll() is None:
            logger.info("add_instance %s: already running", instance_id[:8])
            return True

        ok = await self._spawn(instance_id)
        if ok:
            cur = read_last_active()
            if instance_id not in cur:
                cur.append(instance_id)
                write_last_active(cur)
            logger.info("add_instance %s done", instance_id[:8])
        return ok

    async def remove_instance(self, instance_id: str) -> bool:
        """前端关实例时调用：stop 子进程 + 从 last_active.json 移除。"""
        stopped = await self.stop_instance(instance_id)
        # 从 self._procs 移除（避免 watch_loop 再次拉起）
        if instance_id in self._procs:
            del self._procs[instance_id]
        cur = read_last_active()
        if instance_id in cur:
            cur = [i for i in cur if i != instance_id]
            write_last_active(cur)
        logger.info("remove_instance %s stopped=%s", instance_id[:8], stopped)
        return stopped

    async def _watch_loop(self) -> None:
        """每 5 秒检查子进程：
        1. 已有 procs 中退出的 → 有限重启
        2. last_active.json 漂移检测：新增的 spawn，消失的 stop（兜底，正常路径靠 add/remove）
        """
        while not self._stop_event.is_set():
            now = time.time()
            # 1) 崩溃恢复
            for iid, proc_info in list(self._procs.items()):
                # adopted worker：Popen 句柄无，用 pid 存活探测（死了走同一套
                # 重启限额逻辑 respawn——_spawn 会先尝试再收养/重新 spawn）
                if iid in self._adopted_pids:
                    pid = self._adopted_pids[iid]
                    # Windows 上 os.kill(pid, 0) 是杀进程——走兼容层探活（ours=True 防 PID 复用）
                    if pid_alive(pid, ours=True):
                        continue
                    logger.warning("Adopted worker %s pid=%d died", iid[:8], pid)
                    del self._adopted_pids[iid]
                    proc_info.process = None
                    proc_info.recent_restarts = [
                        t for t in proc_info.recent_restarts if now - t < self.RESTART_WINDOW_S
                    ]
                    if len(proc_info.recent_restarts) >= self.RESTART_MAX:
                        logger.error(
                            "Instance %s restart limit exceeded (%d in %ds), giving up",
                            iid[:8], self.RESTART_MAX, self.RESTART_WINDOW_S,
                        )
                        continue
                    target = set(read_last_active())
                    if iid not in target:
                        logger.info("Instance %s removed from last_active, not restarting", iid[:8])
                        continue
                    proc_info.recent_restarts.append(now)
                    proc_info.restart_count += 1
                    logger.info("Restarting instance %s (attempt %d)...", iid[:8], proc_info.restart_count)
                    await asyncio.sleep(2)
                    await self._spawn(iid)
                    continue
                proc = proc_info.process
                if proc is None:
                    continue
                rc = proc.poll()
                if rc is not None:
                    # 进程已退出
                    logger.warning("Instance %s exited rc=%d", iid[:8], rc)
                    # 检查重启次数
                    proc_info.recent_restarts = [
                        t for t in proc_info.recent_restarts if now - t < self.RESTART_WINDOW_S
                    ]
                    if len(proc_info.recent_restarts) >= self.RESTART_MAX:
                        logger.error(
                            "Instance %s restart limit exceeded (%d in %ds), giving up",
                            iid[:8], self.RESTART_MAX, self.RESTART_WINDOW_S,
                        )
                        proc_info.process = None
                        continue
                    # 若实例已被前端关掉 (不在 last_active.json)，不要拉起
                    target = set(read_last_active())
                    if iid not in target:
                        logger.info("Instance %s removed from last_active, not restarting", iid[:8])
                        proc_info.process = None
                        continue
                    proc_info.recent_restarts.append(now)
                    proc_info.restart_count += 1
                    logger.info("Restarting instance %s (attempt %d)...", iid[:8], proc_info.restart_count)
                    await asyncio.sleep(2)  # 短暂等待，避免快速循环
                    await self._spawn(iid)
            # 2) 漂移检测
            try:
                target = set(read_last_active())
            except Exception:
                target = None
            if target is not None:
                current = set(self._procs.keys())
                # 新激活但未起：spawn
                for iid in target - current:
                    logger.info("watch_loop: discover newly active %s, spawning", iid[:8])
                    await self._spawn(iid)
                # 已不在 last_active 但还在跑：stop（前端刚 toggle 为 inactive）
                for iid in current - target:
                    if self._procs[iid].process and self._procs[iid].process.poll() is None:
                        logger.info("watch_loop: %s no longer active, stopping", iid[:8])
                        await self.stop_instance(iid)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                continue

    def signal_process(self, instance_id: str, signum: int) -> bool:
        """向实例 worker 进程发信号（同步、即时）。

        T015：支持 adopted 进程（无 Popen 句柄，用 pid 直发）。
        Windows：SIGUSR2 不存在——knock 走 stdin 管道写行（platform_compat
        .send_knock），spawn 时已预留 PIPE；adopted worker 无管道 → False，
        事件由 worker 巡队列 tick 兜底（推+拉双保险的「拉」半边）。
        """
        proc_info = self._procs.get(instance_id)
        if not proc_info:
            return False
        # adopted 进程：pid 直发
        if proc_info.process is None and instance_id in self._adopted_pids:
            pid = self._adopted_pids[instance_id]
            from infrastructure.platform_compat import IS_WINDOWS
            if IS_WINDOWS:
                return send_knock(None, pid)
            try:
                os.kill(pid, signum)
                return True
            except (ProcessLookupError, PermissionError) as exc:
                logger.warning("signal %s → adopted pid=%d failed: %s", signum, pid, exc)
                return False
        # 自己 spawn 的：Popen 发
        proc = proc_info.process
        if proc is None or proc.poll() is not None:
            return False
        from infrastructure.platform_compat import IS_WINDOWS
        if IS_WINDOWS and signum == getattr(signal, "SIGUSR2", None):
            return send_knock(proc, proc.pid)
        try:
            proc.send_signal(signum)
            return True
        except Exception as exc:
            logger.warning("signal %s → instance %s failed: %s",
                           signum, instance_id[:8], exc)
            return False

    async def stop_instance(self, instance_id: str) -> bool:
        """Stop one specific instance (graceful SIGTERM → SIGKILL after 10s)."""
        # adopted worker：pid 直发 TERM→KILL（worker 是独立进程组，kill 单进程
        # 即可——worker 自身无孩子；组内孤儿场景见 _try_adopt）
        # Windows：SIGTERM=TerminateProcess 硬杀、os.kill(pid,0) 是杀进程——
        # 探活走兼容层；手里只有 pid，「走完没有」问兼容层的 pid_gone
        if instance_id in self._adopted_pids:
            pid = self._adopted_pids[instance_id]
            from infrastructure.platform_compat import IS_WINDOWS
            if IS_WINDOWS:
                if await _stop_windows(pid, lambda: pid_gone(pid)):
                    self._adopted_pids.pop(instance_id, None)
                    return True
                return False      # 没收掉：登记留着，下次还能再停
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                self._adopted_pids.pop(instance_id, None)
                return False
            for _ in range(40):
                try:
                    os.kill(pid, 0)
                except OSError:
                    self._adopted_pids.pop(instance_id, None)
                    return True
                await asyncio.sleep(0.25)
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            self._adopted_pids.pop(instance_id, None)
            return True
        proc_info = self._procs.get(instance_id)
        if not proc_info or not proc_info.process:
            return False
        proc = proc_info.process
        if proc.poll() is not None:
            return False
        from infrastructure.platform_compat import IS_WINDOWS
        if IS_WINDOWS:
            # 无进程组语义 → 单杀（worker spawn 用 CREATE_NEW_PROCESS_GROUP，
            # 子树由 parent_watch 收拢；兜底 taskkill /T）。手里有句柄：Popen.poll()
            # 等的就是「真走完」
            return await _stop_windows(proc.pid, lambda: proc.poll() is not None)
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            return False

        # 等待最多 10 秒
        for _ in range(40):
            if proc.poll() is not None:
                return True
            await asyncio.sleep(0.25)

        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        return True

    async def stop(self) -> None:
        """Stop supervisor: gracefully terminate all instance subprocesses."""
        self._stop_event.set()
        if self._watch_task:
            self._watch_task.cancel()
            try:
                await self._watch_task
            except (asyncio.CancelledError, Exception):
                pass

        # 并发 stop 所有实例
        tasks = [self.stop_instance(iid) for iid in list(self._procs.keys())]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        logger.info("Supervisor stopped")

    def list_instances(self) -> list[dict]:
        """For status reporting."""
        out = []
        for iid, proc_info in self._procs.items():
            proc = proc_info.process
            alive = bool(proc and proc.poll() is None)
            out.append({
                "instance_id": iid,
                "pid": proc.pid if proc else None,
                "alive": alive,
                "restart_count": proc_info.restart_count,
            })
        return out
