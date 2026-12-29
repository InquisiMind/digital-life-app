"""滚动采集——视觉跟随「带最近几帧」的取帧源（2026-12-24）。

zhp：「如果我们给 agent 的是视频帧而非截图呢」「当它启动的时候就滚动的视频帧」。
模型侧对照实验的结论是多帧才看得懂「在动 / 往哪动」，而一帧现拍来不及：一次
`desktopctl screenshot` 实测 0.8~1.7 秒，四帧就要三四秒。所以改成**一直拍**：
这里是一个按秒拍主屏的小常驻进程，拍下→缩到 1024 宽→JPEG，盘上只留最近 N 张，
引擎要用时直接取现成的（`ring latest`，不等截图）。

生命周期跟视觉跟随走，但本模块不读引擎任何配置（解耦规矩同 config.py）：
  - 引擎开跟随时 `ring ensure` 把它叫起来，叫起来就一直在拍；
  - 引擎每次取帧 `ring latest`（顺带记一笔「有人要」）；引擎关跟随时 `ring stop`；
  - idle_s 秒没人来取就自己退出（缺省 30 分钟，跟引擎侧「跟随 30 分钟没人用自动
    收起」一样长）。引擎重启后没人替它收尸也不要紧——下一次取帧发现不在了会再叫。

目录（都在 state_home()/ring/ 下，不进仓库）：
  frame_<毫秒>.jpg  最近 N 张，随拍随删；进程退出时清空
  ring.json         帧清单（文件、拍下时刻、内容指纹）+ 进程号 + 参数
  heartbeat         每拍一下——它停了就是进程不在了
  take              每次有人取帧碰一下——空闲计时看它
  ring.lock         防止起两份
  last_error.txt    起不来时留一句为什么（没有屏幕录制权限 / 平台不支持）

实测（2026-12-24，主屏 1710×1107，数据根 venv）：抓屏 44ms + 缩放 33ms + 编码 4ms
≈ 每秒一帧占一个核的一成；画面没变时相邻两帧 JPEG 字节完全一样，取帧时按指纹
去重，不用另付判「变没变」的钱。
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .config import state_home

RING_DIRNAME = "ring"
DEFAULT_KEEP = 8
DEFAULT_IDLE_S = 30 * 60.0
MIN_FPS, MAX_FPS = 0.2, 4.0
MIN_WIDTH, MAX_WIDTH = 320, 3840
MIN_QUALITY, MAX_QUALITY = 30, 95
UNSUPPORTED = "ring_unsupported_platform"
NO_PERMISSION = "ring_no_screen_recording_permission"

_MSS: Any = None       # mss 实例复用（每次新建要重建设备列表）；只在采集进程里用


def ring_dir() -> Path:
    return state_home() / RING_DIRNAME


@dataclass(frozen=True)
class RingParams:
    """采集参数。全部夹在安全区间里——外部传什么都不会把进程带崩。

    source：拍什么——desktop=主屏整幅（mss 快路），front=前台应用主窗口
    （2026-12-24 zhp「调整视觉跟随对应的一个窗口」：每拍解析前台窗号再按窗
    直拍，跟定位层画幅收窄同一套判定，见 frontwin）。"""

    fps: float = 1.0
    width: int = 1024
    quality: int = 55
    keep: int = DEFAULT_KEEP
    idle_s: float = DEFAULT_IDLE_S
    monitor: int = 1
    source: str = "desktop"

    @classmethod
    def make(cls, *, fps: Any = None, width: Any = None, quality: Any = None,
             keep: Any = None, idle_s: Any = None, monitor: Any = None,
             source: Any = None) -> "RingParams":
        def _num(v: Any, lo: float, hi: float, default: float, as_int: bool = False) -> float:
            try:
                x = float(v)
            except (TypeError, ValueError):
                return default
            if x != x:                       # NaN
                return default
            x = min(max(x, lo), hi)
            return int(round(x)) if as_int else x

        src = str(source or cls.source).strip().lower()
        if src not in ("desktop", "front"):
            src = cls.source
        return cls(
            fps=_num(fps, MIN_FPS, MAX_FPS, cls.fps),
            width=_num(width, MIN_WIDTH, MAX_WIDTH, cls.width, as_int=True),
            quality=_num(quality, MIN_QUALITY, MAX_QUALITY, cls.quality, as_int=True),
            keep=_num(keep, 1, 64, cls.keep, as_int=True),
            idle_s=_num(idle_s, 5.0, 24 * 3600.0, cls.idle_s),
            monitor=_num(monitor, 0, 8, cls.monitor, as_int=True),
            source=src,
        )

    def to_argv(self) -> list[str]:
        return ["--fps", str(self.fps), "--width", str(self.width),
                "--quality", str(self.quality), "--keep", str(self.keep),
                "--idle-s", str(self.idle_s), "--monitor", str(self.monitor),
                "--source", self.source]


# ── 目录里的小件 ───────────────────────────────────────────────────────────

def _touch(p: Path) -> None:
    try:
        p.touch()
    except OSError:
        pass


def _read_index(d: Path) -> dict[str, Any]:
    try:
        return json.loads((d / "ring.json").read_text(encoding="utf-8")) or {}
    except (OSError, ValueError):
        return {}


def _write_index(d: Path, data: dict[str, Any]) -> None:
    tmp = d / "ring.json.tmp"
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, d / "ring.json")


def _mtime(p: Path) -> float | None:
    try:
        return p.stat().st_mtime
    except OSError:
        return None


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True                   # 别人的进程：在，只是不许我们发信号
    except OSError:
        return False
    return True


def _last_error(d: Path) -> str:
    try:
        return (d / "last_error.txt").read_text(encoding="utf-8").strip()[:200]
    except OSError:
        return ""


def _set_error(d: Path, code: str) -> None:
    try:
        (d / "last_error.txt").write_text(code + "\n", encoding="utf-8")
    except OSError:
        pass


def clear_frames(d: Path) -> None:
    """清掉盘上的帧（只认本目录直层的 frame_*.jpg）并清空清单。"""
    idx = _read_index(d)
    names = [str(f.get("file") or "") for f in (idx.get("frames") or [])]
    for name in names:
        if name.startswith("frame_") and "/" not in name and "\\" not in name:
            try:
                (d / name).unlink()
            except OSError:
                pass
    for stray in d.glob("frame_*.jpg"):
        try:
            stray.unlink()
        except OSError:
            pass
    idx["frames"] = []
    try:
        _write_index(d, idx)
    except OSError:
        pass


# ── 查 / 取 ────────────────────────────────────────────────────────────────

def _dedupe(frames: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """相邻内容相同的帧只留最新那张（静止的屏不必让模型看四遍）。"""
    out: list[dict[str, Any]] = []
    for f in frames:
        if out and out[-1].get("sig") == f.get("sig"):
            out[-1] = f
        else:
            out.append(f)
    return out


def status(*, now: float | None = None) -> dict[str, Any]:
    """采集在不在、攒了几帧。不碰任何东西，纯读。"""
    now = time.time() if now is None else now
    d = ring_dir()
    idx = _read_index(d)
    pid = int(idx.get("pid") or 0)
    fps = float(idx.get("fps") or 1.0)
    hb = _mtime(d / "heartbeat")
    fresh = hb is not None and (now - hb) <= max(3.0, 3.0 / max(fps, MIN_FPS))
    alive = _pid_alive(pid) and fresh
    frames = idx.get("frames") or []
    return {
        "ok": True, "alive": alive, "pid": pid if alive else None,
        "fps": fps, "count": len(frames),
        "source": str(idx.get("source") or "desktop"),
        "last_frame_age_s": (round(now - float(frames[-1]["ts"]), 2)
                             if frames and frames[-1].get("ts") else None),
        "grab_errors": int(idx.get("grab_errors") or 0),
        "error": "" if alive else _last_error(d),
    }


def latest(n: int, *, touch: bool = True, now: float | None = None) -> dict[str, Any]:
    """最近 n 帧（旧→新）。取帧=有人在用：顺带碰一下 take，空闲计时从头数。"""
    now = time.time() if now is None else now
    d = ring_dir()
    out = status(now=now)
    picked: list[dict[str, Any]] = []
    for f in _dedupe(_read_index(d).get("frames") or [])[-max(0, n):]:
        p = d / str(f.get("file") or "")
        if not p.is_file():
            continue
        ts = float(f.get("ts") or 0)
        picked.append({"path": str(p), "ts": ts, "age_s": round(now - ts, 2)})
    out["frames"] = picked
    if touch:
        _touch(d / "take")
    return out


def ensure(params: RingParams, *, spawn: Callable[[list[str]], Any] | None = None,
           now: float | None = None) -> dict[str, Any]:
    """在拍就什么都不做；不在就把采集进程叫起来（立刻返回，不等第一帧）。"""
    now = time.time() if now is None else now
    d = ring_dir()
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {"ok": False, "error": f"ring_dir_unwritable: {type(exc).__name__}"}
    st = status(now=now)
    if st["alive"]:
        running_src = str(_read_index(d).get("source") or "desktop")
        if running_src == params.source:
            _touch(d / "take")
            return {"ok": True, "alive": True, "started": False, "pid": st["pid"]}
        stop()               # 模式换了（desktop↔front）：收工重起，别拿着旧画幅装新源
    if platform.system() != "Darwin":
        _set_error(d, UNSUPPORTED)
        return {"ok": False, "error": UNSUPPORTED}
    _set_error(d, "")
    try:
        _write_index(d, {**_read_index(d), "pid": 0})
    except OSError:
        pass
    argv = [sys.executable, "-m", "desktopctl", "ring", "run", *params.to_argv()]
    _spawn = spawn or _spawn_daemon
    try:
        proc = _spawn(argv)
    except Exception as exc:                      # 起不来：带原因回去，调用方退回单帧
        _set_error(d, f"ring_spawn_failed: {type(exc).__name__}")
        return {"ok": False, "error": f"ring_spawn_failed: {type(exc).__name__}"}
    pid = int(getattr(proc, "pid", 0) or 0)
    _touch(d / "take")
    return {"ok": True, "alive": "starting", "started": True, "pid": pid}


def _spawn_daemon(argv: list[str]) -> subprocess.Popen:
    env = dict(os.environ)
    src = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = src + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return subprocess.Popen(
        argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True, env=env)


def stop(*, timeout_s: float = 3.0, sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """叫采集进程收工并清掉盘上的帧。本来就不在也算成功。"""
    d = ring_dir()
    pid = int(_read_index(d).get("pid") or 0)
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
    try:
        clear_frames(d)
        idx = _read_index(d)
        idx["pid"] = 0
        _write_index(d, idx)
    except OSError:
        pass
    try:
        (d / "heartbeat").unlink()
    except OSError:
        pass
    return {"ok": True, "stopped": stopped, "pid": pid}


# ── 采集进程 ────────────────────────────────────────────────────────────────

def _encode(img: Any, params: RingParams) -> bytes:
    import io

    buf = io.BytesIO()
    out = img if img.mode == "RGB" else img.convert("RGB")
    if out.width > params.width:
        out = out.resize((params.width, max(1, round(out.height * params.width / out.width))))
    out.save(buf, format="JPEG", quality=params.quality)
    return buf.getvalue()


def _capture(monitor: int):
    """拍主屏一帧，返回 PIL 图（只在采集进程里用；测试用替身，不碰真屏）。

    只走系统 screencapture CLI（实测 0.25s）。进程内 mss（CGWindowListCreateImage）
    在本机会走 ScreenCaptureKit 代理卡满 30s 信号量超时（2026-12-29 采样实证），
    已按浩普要求彻底删掉 mss 兜底——留着会被调回来又卡 30 秒。
    """
    from PIL import Image
    import os
    import subprocess
    import tempfile

    fd, tmp = tempfile.mkstemp(suffix=".png", prefix="ringshot_")
    os.close(fd)
    try:
        r = subprocess.run(["/usr/sbin/screencapture", "-x", tmp],
                           capture_output=True, text=True, timeout=15)
        if r.returncode != 0 or os.path.getsize(tmp) == 0:
            raise RuntimeError(f"screencapture failed rc={r.returncode}")
        with Image.open(tmp) as im:
            return im.convert("RGB").copy()
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _capture_front(_monitor: int = 1):
    """拍前台应用主窗口一帧（front 模式：每拍先解析前台窗号——前台切了跟着切）。

    解析与直拍都走 frontwin（与定位层画幅收窄同一套「前台」判定）；拿不到
    前台或拍不到（窗口刚关）抛错——run_loop 记 grab_errors 跳过这一拍。"""
    from . import frontwin

    w = frontwin.front_window()
    if not w:
        raise RuntimeError("no_front_window")
    img = frontwin.window_image(int(w["window_id"]))
    if img is None:
        raise RuntimeError("window_capture_failed")
    return img


def run_loop(params: RingParams, *, grab: Callable[[int], Any], should_stop: Callable[[], bool],
             d: Path, now: Callable[[], float] = time.time,
             sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """拍到「被叫停」或「太久没人取」为止。时钟和睡觉都能换，测试里不用真等。

    一拍一个节拍：拍到了才写盘；拍得比节拍慢就跳过节拍不补拍（机器忙时不雪上加霜）。
    """
    interval = 1.0 / params.fps
    frames: list[dict[str, Any]] = []
    stats = {"captured": 0, "skipped_ticks": 0, "grab_errors": 0, "reason": ""}
    take = d / "take"
    hb = d / "heartbeat"
    last_take = _mtime(take) if _mtime(take) is not None else now()

    def _flush(pid: int) -> None:
        _write_index(d, {"pid": pid, **{k: getattr(params, k) for k in ("fps", "width", "quality", "keep", "source")},
                         "frames": frames, "grab_errors": stats["grab_errors"]})

    pid = int(_read_index(d).get("pid") or os.getpid())
    while True:
        t0 = now()
        m = _mtime(take)
        if m is not None and m > last_take:
            last_take = m
        if should_stop():
            stats["reason"] = "stopped"
            break
        if t0 - last_take > params.idle_s:
            stats["reason"] = "idle"
            break
        try:
            img = grab(params.monitor)
        except Exception:
            stats["grab_errors"] += 1
            img = None
        if img is not None:
            try:
                data = _encode(img, params)
            except Exception:
                stats["grab_errors"] += 1
                data = b""
            if data:
                name = f"frame_{int(t0 * 1000)}.jpg"
                tmp = d / (name + ".tmp")
                tmp.write_bytes(data)
                os.replace(tmp, d / name)
                frames.append({"file": name, "ts": round(t0, 3),
                               "sig": hashlib.sha1(data).hexdigest()[:16]})
                while len(frames) > params.keep:
                    old = frames.pop(0)
                    try:
                        (d / str(old["file"])).unlink()
                    except OSError:
                        pass
                stats["captured"] += 1
        _touch(hb)
        _flush(pid)
        elapsed = now() - t0
        if elapsed < interval:
            sleep(interval - elapsed)
        else:
            stats["skipped_ticks"] += 1
    _touch(hb)
    _flush(pid)
    return stats


def run(params: RingParams, *, grab: Callable[[int], Any] | None = None) -> int:
    """采集进程入口。返回码：0 正常收工；3 起不来（原因写在 last_error.txt）。"""
    d = ring_dir()
    if platform.system() != "Darwin":
        _set_error(d, UNSUPPORTED)
        return 3
    import fcntl                      # 只有类 Unix 有：平台判断过了才导入

    try:
        d.mkdir(parents=True, exist_ok=True)
        lock = open(d / "ring.lock", "a+")
    except OSError:
        return 3
    try:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return 0                      # 已经有一份在拍：这份安静退出
    try:
        os.nice(5)                    # 采集不急：机器忙时给引擎让路
    except OSError:
        pass
    try:
        if grab is None:
            from .executor import screen_recording_trusted

            if not screen_recording_trusted():
                _set_error(d, NO_PERMISSION)
                return 3              # 不退回 screencapture 命令行：一次 1.5 秒，撑不起按秒拍
        _set_error(d, "")
        clear_frames(d)
        _write_index(d, {"pid": os.getpid(),
                         **{k: getattr(params, k) for k in ("fps", "width", "quality", "keep", "source")},
                         "frames": [], "grab_errors": 0})
        stop_flag = {"v": False}
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            try:
                signal.signal(sig, lambda *_: stop_flag.__setitem__("v", True))
            except (ValueError, OSError):
                pass
        run_loop(params, grab=grab or (_capture_front if params.source == "front"
                                       else _capture),
                 should_stop=lambda: stop_flag["v"], d=d)
        return 0
    finally:
        clear_frames(d)
        try:
            idx = _read_index(d)
            if int(idx.get("pid") or 0) == os.getpid():
                idx["pid"] = 0
                _write_index(d, idx)
            (d / "heartbeat").unlink()
        except OSError:
            pass
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock.close()
