"""desktop 源的滚动本事（2026-12-24）——desktopctl ring 命令行用替身，不碰真屏。

锁定：在拍就取现成；没在拍就叫一次、等第一帧；起不来 / 拍不出要记住一阵，
不能每一轮都白等（白等会吃掉「最多等 1 秒」的预算，帧就带不上了）。
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from infrastructure.ai import vision_sources as vs

DEAD = {"ok": True, "alive": False, "frames": []}
STARTED = {"ok": True, "alive": "starting", "started": True, "pid": 4242}


class FakeCtl:
    """替身 desktopctl：按剧本回答；每次问什么记在 calls 里。"""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, *a, **k):
        argv = list(a[0])
        self.calls.append(tuple(argv[1:]))            # 去掉启动器路径：("ring","latest",…)
        ans = self.answers.pop(0) if self.answers else {}
        if isinstance(ans, Exception):
            raise ans
        return SimpleNamespace(returncode=0, stdout=json.dumps(ans) if isinstance(ans, dict) else ans,
                               stderr="")


@pytest.fixture
def rig(monkeypatch, tmp_path):
    monkeypatch.setattr(vs, "_desktopctl_ctl", lambda: Path("/fake/desktopctl/ctl"))
    monkeypatch.setattr(vs, "_ring_backoff_until", 0.0)
    clock = {"m": 0.0}                       # 睡多久走多久：等第一帧的循环靠它到点收手

    def _sleep(s: float) -> None:
        clock["m"] += s

    monkeypatch.setattr(vs, "time", SimpleNamespace(time=lambda: 1_000.0,
                                                    monotonic=lambda: clock["m"], sleep=_sleep))
    files = []
    for i in range(4):
        p = tmp_path / f"frame_{i}.jpg"
        p.write_bytes(b"\xff\xd8" + bytes([i]))
        files.append(p)
    return files


def _info(files, ages, **extra):
    return {"ok": True, "alive": True, "frames": [
        {"path": str(p), "ts": 1.0, "age_s": a} for p, a in zip(files, ages)], **extra}


def _ctl(monkeypatch, *answers):
    fake = FakeCtl(*answers)
    monkeypatch.setattr(vs, "subprocess", SimpleNamespace(run=fake))
    return fake


def test_takes_fresh_frames_from_a_rolling_collector(monkeypatch, rig):
    ctl = _ctl(monkeypatch, _info(rig, [3.0, 2.0, 1.0, 0.4]))
    out = vs._desktop_follow_frames("i1", 4, fps=2.0)
    assert [f["name"] for f in out] == ["frame_0.jpg", "frame_1.jpg", "frame_2.jpg", "frame_3.jpg"]
    assert [f["age_s"] for f in out] == [3.0, 2.0, 1.0, 0.4] and out[0]["kind"] == "image"
    assert ctl.calls == [("ring", "latest", "--n", "4")]       # 在拍：只问一句，不叫起


def test_newest_frame_too_old_means_not_rolling(monkeypatch, rig):
    ctl = _ctl(monkeypatch, _info(rig, [12.0, 11.0, 10.0, 9.0]))
    assert vs._desktop_follow_frames("i1", 4, fps=1.0) is None
    assert ctl.calls == [("ring", "latest", "--n", "4")]       # 进程在、却没新帧：不瞎叫，交上层现拍


def test_dead_collector_is_started_and_first_frames_waited_for(monkeypatch, rig):
    ctl = _ctl(monkeypatch, DEAD, STARTED, DEAD, _info(rig, [0.3]))
    out = vs._desktop_follow_frames("i1", 4, fps=2.0)
    assert out and len(out) == 1                                # 刚起：先给一张也好过现拍
    assert ctl.calls == [
        ("ring", "latest", "--n", "4"),
        ("ring", "ensure", "--fps", "2.0", "--width", "1024", "--quality", "55", "--keep", "8"),
        ("ring", "latest", "--n", "4"),
        ("ring", "latest", "--n", "4"),
    ]


def test_never_coming_first_frame_gives_up_within_budget(monkeypatch, rig):
    ctl = _ctl(monkeypatch, DEAD, STARTED)
    assert vs._desktop_follow_frames("i1", 4, fps=1.0) is None
    # 等到 0.8 秒的预算用完为止：0.2 秒一问 → 问 4 次后收手
    assert ctl.calls.count(("ring", "latest", "--n", "4")) == 5


def test_spawn_failure_is_remembered_so_later_calls_do_not_wait(monkeypatch, rig):
    ctl = _ctl(monkeypatch, DEAD, {"ok": False, "error": "ring_unsupported_platform"})
    assert vs._desktop_follow_frames("i1", 4, fps=1.0) is None
    assert vs._ring_backoff_until > 0
    ctl = _ctl(monkeypatch, DEAD)
    assert vs._desktop_follow_frames("i1", 4, fps=1.0) is None
    assert ctl.calls == [("ring", "latest", "--n", "4")]       # 这回不再叫起、不再等


def test_collector_without_capture_permission_is_remembered(monkeypatch, rig):
    _ctl(monkeypatch, DEAD, STARTED,
         {"ok": True, "alive": True, "frames": [], "grab_errors": 3,
          "error": "ring_no_screen_recording_permission"})
    assert vs._desktop_follow_frames("i1", 4, fps=1.0) is None
    assert vs._ring_backoff_until > 0


def test_frames_that_are_too_old_or_gone_are_dropped(monkeypatch, rig):
    Path(rig[2]).unlink()
    ctl = _ctl(monkeypatch, _info(rig, [200.0, 2.0, 1.0, 0.3]))
    out = vs._desktop_follow_frames("i1", 4, fps=1.0)
    assert [f["name"] for f in out] == ["frame_1.jpg", "frame_3.jpg"]


def test_no_desktopctl_means_no_rolling(monkeypatch, rig):
    monkeypatch.setattr(vs, "_desktopctl_ctl", lambda: None)
    assert vs._desktop_follow_frames("i1", 4, fps=1.0) is None


@pytest.mark.parametrize("answer", [subprocess.TimeoutExpired(cmd="ctl", timeout=6), "not json at all",
                                    json.dumps([1, 2, 3]), ""])
def test_unreadable_answers_are_none(monkeypatch, rig, answer):
    _ctl(monkeypatch, answer)
    assert vs._desktop_follow_frames("i1", 4, fps=1.0) is None


def test_ring_on_and_ring_off_say_the_right_things(monkeypatch, rig):
    ctl = _ctl(monkeypatch, STARTED, {"ok": True, "stopped": True, "pid": 4242})
    monkeypatch.setattr(vs, "_ring_backoff_until", 999.0)
    vs._desktop_ring_on("i1", 1.5)
    vs._desktop_ring_off("i1")
    assert ctl.calls[0] == ("ring", "ensure", "--fps", "1.5", "--width", "1024",
                            "--quality", "55", "--keep", "8")
    assert ctl.calls[1] == ("ring", "stop")
    assert vs._ring_backoff_until == 0.0                       # 人亲手开了：给一次重新起的机会


def test_ring_on_failure_is_remembered_too(monkeypatch, rig):
    _ctl(monkeypatch, {"ok": False, "error": "ring_spawn_failed: OSError"})
    vs._desktop_ring_on("i1", 1.0)
    assert vs._ring_backoff_until > 0
