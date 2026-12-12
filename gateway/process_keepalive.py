"""进程保活统一方法（004-lifecycle-single-executor 刀 3）。

FR-013：保活必须是统一约定，不绑定单一实现。进程如何声明自身、如何被看护、
看护者重启时如何收编存活进程（认 pid、不重铸）。

设计：
- **自声明**：每个受看护进程启动时写 var/run/proc/<name>.json（pid/名称/启动
  时间戳/心跳时间戳），运行期定期刷新心跳。
- **adopt（认活补死）**：看护者重启后扫描声明文件，用内核级核对（ps）确认
  进程仍存活 → 收编（不重新 spawn）；已死的 → 清理声明并重新 spawn。
- **control（点名）**：stop/restart 特定名称的进程，支持滚动发布（暂停对
  某名字的拉起 → stop → 部署 → 恢复拉起）。

所有后端（内建看护 / launchd / systemd）都实现同一接口；进程只是调用方。
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import time
from pathlib import Path

logger = logging.getLogger("gateway.keepalive")

_VAR_RUN = Path(__file__).resolve().parents[1] / "var" / "run" / "proc"


def _proc_dir() -> Path:
    _VAR_RUN.mkdir(parents=True, exist_ok=True)
    return _VAR_RUN


def declare(name: str, pid: int | None = None) -> Path:
    """进程自声明：写/刷新声明文件。返回声明文件路径。

    name 格式建议 "instance:<uuid>" 或 "module:<name>"（与 target 对齐）。
    pid=None 时用当前进程 pid（os.getpid()）。
    """
    p = _proc_dir() / f"{name.replace(':', '_')}.json"
    rec = {
        "name": name,
        "pid": pid if pid is not None else os.getpid(),
        "started_at": time.time(),
        "heartbeat_at": time.time(),
        "proc_name": _proc_cmdline(pid if pid is not None else os.getpid()),
    }
    p.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


def heartbeat(name: str) -> None:
    """刷新心跳时间戳（受看护进程定期调用）。"""
    p = _proc_dir() / f"{name.replace(':', '_')}.json"
    if not p.exists():
        declare(name)
        return
    try:
        rec = json.loads(p.read_text(encoding="utf-8"))
        rec["heartbeat_at"] = time.time()
        p.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        declare(name)  # 文件损坏 → 重建


def _proc_cmdline(pid: int) -> str:
    """读 /proc/<pid>/cmdline 或 ps 获取进程命令行（用于内核级核对）。"""
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],  # macOS/Linux 兼容（--no-headers 是 GNU 专属）
            capture_output=True, text=True, timeout=3,
        )
        return result.stdout.strip()[:200]
    except Exception:
        return ""


def _is_alive(pid: int, expected_cmdline: str = "") -> bool:
    """内核级核对：pid 存在且命令行匹配（防 pid 复用，R-5）。

    Windows 上 os.kill(pid, 0) 是 TerminateProcess 不是探活——走兼容层；
    Windows 没有 ps，cmdline 核对换成「进程映像是本解释器」（pid_alive 的
    ours=True），同样是防 pid 复用。
    """
    from infrastructure.platform_compat import IS_WINDOWS, pid_alive
    if not pid_alive(pid, ours=True):
        return False
    if IS_WINDOWS:
        return True
    if expected_cmdline:
        actual = _proc_cmdline(pid)
        if actual and expected_cmdline not in actual:
            logger.warning("pid %d alive but cmdline mismatch (reuse?): expected=%r actual=%r",
                           pid, expected_cmdline[:60], actual[:60])
            return False
    return True


def adopt() -> dict[str, dict]:
    """看护者重启后收编存活进程。

    扫描 var/run/proc/*.json → 内核级核对 → 返回 {name: declaration}。
    存活的进程不再重新 spawn（认 pid、不重铸）；已死的清理声明。
    """
    adopted: dict[str, dict] = {}
    for p in _proc_dir().glob("*.json"):
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            p.unlink(missing_ok=True)
            continue
        pid = rec.get("pid", 0)
        if not pid:
            p.unlink(missing_ok=True)
            continue
        if _is_alive(pid, rec.get("proc_name", "")):
            adopted[rec["name"]] = rec
            logger.info("Adopted surviving process %s pid=%d", rec["name"], pid)
        else:
            logger.info("Cleaning dead declaration %s pid=%d", rec["name"], pid)
            p.unlink(missing_ok=True)
    return adopted


def control_stop(name: str) -> bool:
    """点名停一个进程（滚动发布的第一步）。"""
    p = _proc_dir() / f"{name.replace(':', '_')}.json"
    if not p.exists():
        return False
    try:
        rec = json.loads(p.read_text(encoding="utf-8"))
        pid = rec.get("pid", 0)
        if pid and _is_alive(pid):
            # 软/硬两发住兼容层：Windows 上 SIGTERM=硬杀、没有 SIGKILL 这个常量
            from infrastructure.platform_compat import hard_kill_pid, term_pid

            term_pid(pid)
            # 等最多 5s
            for _ in range(20):
                if not _is_alive(pid):
                    break
                time.sleep(0.25)
            else:
                hard_kill_pid(pid)
        p.unlink(missing_ok=True)
        return True
    except Exception as exc:
        logger.warning("control_stop(%s) failed: %s", name, exc)
        return False


def control_restart(name: str) -> bool:
    """点名重启（stop → 让看护者重新拉起）。"""
    control_stop(name)
    return True  # 拉起由看护者（supervisor/launchd/systemd）负责


def list_declarations() -> list[dict]:
    """列出所有声明（状态面板用）。"""
    out = []
    for p in _proc_dir().glob("*.json"):
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
            rec["alive"] = _is_alive(rec.get("pid", 0), rec.get("proc_name", ""))
            rec["age_s"] = round(time.time() - rec.get("started_at", 0), 1)
            rec["heartbeat_age_s"] = round(time.time() - rec.get("heartbeat_at", 0), 1)
            out.append(rec)
        except Exception:
            pass
    return sorted(out, key=lambda r: r.get("name", ""))


def cleanup(name: str) -> None:
    """清理声明文件（进程正常退出时调用）。"""
    p = _proc_dir() / f"{name.replace(':', '_')}.json"
    p.unlink(missing_ok=True)
