"""滚动采集（ring）回归——替身抓屏 + 可拨的时钟，不碰真屏、不真等。

覆盖三件事：拍出来的帧按时间排、按张数裁、内容相同的相邻帧只算一张；
「没人取就自己退、有人取就一直拍」；叫起来 / 收工 / 起两份的边界。
"""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from desktopctl import __main__ as cli
from desktopctl import ring

SRC = Path(ring.__file__).resolve().parents[1]


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("DESKTOPCTL_HOME", str(tmp_path / "home"))
    return ring.ring_dir()


class Clock:
    """可拨的钟：睡多久就走多久。"""

    def __init__(self, t: float = 1_700_000_000.0) -> None:
        self.t = t
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += s


def make_grab(values):
    """按剧本出图：数字=画面亮度；异常=这一拍拍失败。剧本用完后再要就一直给最后一张。"""
    from PIL import Image

    state = {"i": 0, "last": 0}

    def grab(monitor: int):
        if state["i"] < len(values):
            v = values[state["i"]]
            state["i"] += 1
        else:
            v = state["last"]
        if isinstance(v, BaseException):
            raise v
        state["last"] = v
        return Image.new("RGB", (64, 40), (v % 256, v % 256, v % 256))

    return grab


def stop_after(n: int):
    state = {"i": 0}

    def should_stop() -> bool:
        state["i"] += 1
        return state["i"] > n

    return should_stop


def run(params, values, ticks, clock=None, grab=None):
    clock = clock or Clock()
    d = ring.ring_dir()
    d.mkdir(parents=True, exist_ok=True)
    ring._write_index(d, {"pid": os.getpid(), "frames": []})
    stats = ring.run_loop(params, grab=grab or make_grab(values), should_stop=stop_after(ticks),
                          d=d, now=clock.now, sleep=clock.sleep)
    return stats, clock


# ── 拍出来的帧 ─────────────────────────────────────────────────────────────

def test_frames_land_in_time_order_and_only_newest_kept(home):
    stats, _ = run(ring.RingParams.make(keep=3), [10, 20, 30, 40, 50], ticks=5)
    assert stats["captured"] == 5
    files = sorted(home.glob("frame_*.jpg"))
    assert len(files) == 3                              # 只留最近 3 张
    frames = ring.latest(10)["frames"]
    assert len(frames) == 3
    assert [Path(f["path"]).name for f in frames] == [p.name for p in files]   # 旧→新
    assert all(Path(f["path"]).is_file() for f in frames)
    assert frames[0]["age_s"] > frames[1]["age_s"] > frames[2]["age_s"]


def test_identical_neighbour_frames_count_once(home):
    run(ring.RingParams.make(keep=8), [10, 10, 10, 20, 20], ticks=5)
    picked = ring.latest(8)["frames"]
    assert len(picked) == 2                             # 静止的屏不必让模型看三遍
    assert ring.latest(1)["frames"] == [picked[-1]]    # 只要一张=最新那张


def test_latest_returns_the_last_n(home):
    run(ring.RingParams.make(keep=8), [1, 2, 3, 4, 5, 6], ticks=6)
    picked = ring.latest(4)["frames"]
    assert len(picked) == 4
    assert picked[-1] == ring.latest(8)["frames"][-1]


def test_latest_touches_take_and_skips_missing_files(home):
    run(ring.RingParams.make(keep=8), [1, 2, 3], ticks=3)
    first = ring.latest(3)["frames"]
    Path(first[0]["path"]).unlink()
    assert (home / "take").is_file()                    # 取帧=有人在用
    assert len(ring.latest(3)["frames"]) == 2


def test_capture_errors_do_not_stop_the_roll(home):
    stats, _ = run(ring.RingParams.make(keep=8),
                   [OSError("display gone"), 7, RuntimeError("x"), 9], ticks=4)
    assert stats["captured"] == 2 and stats["grab_errors"] == 2
    assert len(ring.latest(8)["frames"]) == 2


def test_slow_capture_skips_ticks_instead_of_catching_up(home):
    clock = Clock()

    def slow(monitor):
        clock.t += 2.5                                   # 一拍要 2.5 秒，节拍是 1 秒
        return make_grab([5])(monitor)

    stats, clock = run(ring.RingParams.make(fps=1.0), [], ticks=3, clock=clock, grab=slow)
    assert stats["skipped_ticks"] == 3 and clock.sleeps == []


# ── 什么时候退 ─────────────────────────────────────────────────────────────

def test_exits_by_itself_when_nobody_takes(home):
    stats, clock = run(ring.RingParams.make(idle_s=60), [3], ticks=10_000)
    assert stats["reason"] == "idle"
    assert clock.now() - 1_700_000_000.0 >= 60          # 没人取满 idle_s 才退


def test_keeps_rolling_while_someone_takes(home):
    clock = Clock()
    take = home / "take"

    def grab(monitor):
        if clock.now() % 3 < 1:
            take.touch()                                # 每 3 秒有人来取一次
        return make_grab([3])(monitor)

    stats, _ = run(ring.RingParams.make(idle_s=5), [], ticks=20, clock=clock, grab=grab)
    assert stats["reason"] == "stopped" and stats["captured"] == 20


def test_stopped_is_reported(home):
    stats, _ = run(ring.RingParams.make(), [1, 2], ticks=2)
    assert stats["reason"] == "stopped" and stats["captured"] == 2


# ── 叫起来 / 收工 / 起两份 ────────────────────────────────────────────────

def test_params_are_clamped(home):
    p = ring.RingParams.make(fps=100, width=10, quality=1, keep=0, idle_s=0, monitor=-3)
    assert (p.fps, p.width, p.quality, p.keep, p.idle_s, p.monitor) == (
        ring.MAX_FPS, ring.MIN_WIDTH, ring.MIN_QUALITY, 1, 5.0, 0)
    assert ring.RingParams.make(fps="x", idle_s=float("nan")).fps == 1.0
    assert ring.RingParams.make().to_argv()[:2] == ["--fps", "1.0"]


def test_ensure_starts_once_then_reports_alive(home, monkeypatch):
    spawned = []
    monkeypatch.setattr(ring, "_spawn_daemon",
                        lambda argv: spawned.append(argv) or type("P", (), {"pid": 4242})())
    params = ring.RingParams.make(fps=2.0)
    out = ring.ensure(params)
    assert out == {"ok": True, "alive": "starting", "started": True, "pid": 4242}
    assert spawned[0][-2 - len(params.to_argv()):] == ["ring", "run", *params.to_argv()]   # 参数个数会扩（如 --source），从尾部对齐
    assert (home / "take").is_file()                     # 叫起来那一刻算有人要

    # 采集进程起来了：写下自己的进程号、拍了心跳
    home.mkdir(parents=True, exist_ok=True)
    ring._write_index(home, {"pid": os.getpid(), "fps": 2.0, "frames": []})
    (home / "heartbeat").touch()
    assert ring.status()["alive"] is True
    again = ring.ensure(params)
    assert again == {"ok": True, "alive": True, "started": False, "pid": os.getpid()}
    assert len(spawned) == 1                            # 在拍就不重复叫


def test_stale_heartbeat_or_dead_pid_means_not_alive(home):
    home.mkdir(parents=True)
    ring._write_index(home, {"pid": os.getpid(), "frames": []})
    old = time.time() - 60
    (home / "heartbeat").touch()
    os.utime(home / "heartbeat", (old, old))
    assert ring.status()["alive"] is False               # 进程在、心跳停了
    ring._write_index(home, {"pid": 999_999_999, "frames": []})
    (home / "heartbeat").touch()
    assert ring.status()["alive"] is False               # 心跳新、进程没了


def test_spawn_failure_comes_back_as_reason(home, monkeypatch):
    def boom(argv):
        raise OSError("no such interpreter")

    monkeypatch.setattr(ring, "_spawn_daemon", boom)
    out = ring.ensure(ring.RingParams.make())
    assert out["ok"] is False and out["error"].startswith("ring_spawn_failed")
    assert "ring_spawn_failed" in (home / "last_error.txt").read_text(encoding="utf-8")


def test_stop_clears_frames_even_if_process_already_gone(home):
    home.mkdir(parents=True)
    run(ring.RingParams.make(), [1, 2, 3], ticks=3)
    ring._write_index(home, {**ring._read_index(home), "pid": 999_999_999})
    out = ring.stop()
    assert out["ok"] is True and out["stopped"] is False
    assert list(home.glob("frame_*.jpg")) == []
    assert ring._read_index(home)["pid"] == 0
    assert ring.latest(3)["frames"] == []


def test_second_collector_backs_off_while_one_holds_the_lock(home):
    home.mkdir(parents=True)
    lock = open(home / "ring.lock", "a+")
    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        assert ring.run(ring.RingParams.make(fps=10), grab=make_grab([1, 2, 3])) == 0
    finally:
        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        lock.close()
    assert list(home.glob("frame_*.jpg")) == []          # 没抢到锁就一张没拍


def test_real_collector_process_rolls_and_leaves_clean_on_stop(home):
    """真起一个采集进程（替身抓屏）：拍到帧、心跳在、stop 之后帧和进程都收干净。"""
    code = (
        "import os, sys\n"
        "from PIL import Image\n"
        "from desktopctl import ring\n"
        "state = {'n': 0}\n"
        "def grab(monitor):\n"
        "    state['n'] += 1\n"
        "    return Image.new('RGB', (64, 40), (state['n'] % 256, 0, 0))\n"
        "sys.exit(ring.run(ring.RingParams.make(fps=10, idle_s=20, keep=4), grab=grab))\n"
    )
    env = {**os.environ, "DESKTOPCTL_HOME": str(home.parent), "PYTHONPATH": str(SRC)}
    # 照生产的样子起：拉起它的那个进程（shell）马上退出，它过继给系统——
    # 直接当本测试的子进程会留成僵尸，量不出「真的收工了」
    script = home.parent / "daemon.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(code, encoding="utf-8")
    subprocess.run(["/bin/sh", "-c",
                    f"nohup '{sys.executable}' '{script}' >/dev/null 2>&1 &"],
                   env=env, check=True)
    deadline = time.time() + 10.0
    while time.time() < deadline and len(ring.latest(4)["frames"]) < 3:
        time.sleep(0.1)
    out = ring.latest(4)
    assert len(out["frames"]) >= 3 and out["alive"] is True
    pid = out["pid"]
    time.sleep(0.5)
    assert len(list(home.glob("frame_*.jpg"))) <= 4        # 只留最近几张
    stopped = ring.stop()
    assert stopped["stopped"] is True and stopped["pid"] == pid
    assert ring._pid_alive(pid) is False
    assert list(home.glob("frame_*.jpg")) == []
    assert ring.status()["alive"] is False


# ── 命令行 ─────────────────────────────────────────────────────────────────

def test_cli_queries_answer_json_without_waking_capture_stack(home, capsys):
    assert cli.main(["ring", "status"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["alive"] is False and out["pid"] is None
    assert cli.main(["ring", "latest", "--n", "3"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["frames"] == [] and out["count"] == 0
    # 查询在路上不背 Quartz/mss/PIL：单独一个进程里核
    code = ("import sys; from desktopctl.__main__ import main; "
            "main(['ring', 'status']); "
            "print(int('mss' in sys.modules), int('PIL' in sys.modules), int('Quartz' in sys.modules))")
    env = {**os.environ, "DESKTOPCTL_HOME": str(home.parent), "PYTHONPATH": str(SRC)}
    r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True,
                       text=True, timeout=30)
    assert r.stdout.strip().splitlines()[-1] == "0 0 0"


def test_cli_reports_ensure_failure_as_exit_code(home, monkeypatch, capsys):
    def boom(argv):
        raise OSError("x")

    monkeypatch.setattr(ring, "_spawn_daemon", boom)
    assert cli.main(["ring", "ensure", "--fps", "99"]) == 3
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False and out["error"].startswith("ring_spawn_failed")
