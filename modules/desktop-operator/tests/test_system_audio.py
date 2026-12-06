"""系统音量：读写、加减、静音。全部用假的 osascript 运行器，不碰真音量。"""

from __future__ import annotations

import subprocess

import pytest
from desktop_operator import system_audio
from desktop_operator.errors import OperatorError


class FakeRunner:
    """假装是 subprocess.run：记下跑过的 osascript 源码，维护一个假音量。"""

    def __init__(self, volume: int = 40, muted: bool = False, fail: str = "") -> None:
        self.volume, self.muted, self.fail = volume, muted, fail
        self.sources: list[str] = []

    def __call__(self, args, capture_output, text, timeout) -> subprocess.CompletedProcess[str]:  # noqa: ANN001
        source = args[-1]
        self.sources.append(source)
        if self.fail:
            return subprocess.CompletedProcess(args, 1, "", self.fail)
        if source == "get volume settings":
            state = f"output volume:{self.volume}, output muted:{'true' if self.muted else 'false'}, alert volume:100"
            return subprocess.CompletedProcess(args, 0, state, "")
        if source.startswith("set volume output volume"):
            self.volume = int(source.rsplit(" ", 1)[1])
            return subprocess.CompletedProcess(args, 0, "", "")
        if source.startswith("set volume output muted"):
            self.muted = source.endswith("true")
            return subprocess.CompletedProcess(args, 0, "", "")
        return subprocess.CompletedProcess(args, 1, "", "没这句")


def test_read_parses_the_volume_settings() -> None:
    runner = FakeRunner(volume=37, muted=True)
    assert system_audio.read(runner=runner) == {"volume": 37, "muted": True}


def test_set_only_takes_0_to_100_and_reports_back() -> None:
    runner = FakeRunner()
    assert system_audio.set_volume(72, runner=runner)["volume"] == 72
    with pytest.raises(OperatorError) as exc:
        system_audio.set_volume(101, runner=runner)
    assert exc.value.code == "bad_params"
    with pytest.raises(OperatorError):
        system_audio.set_volume(-1, runner=runner)
    assert runner.volume == 72  # 越界的没落下去


def test_adjust_clamps_at_both_ends_and_skips_noop() -> None:
    runner = FakeRunner(volume=0)
    assert system_audio.adjust(-system_audio.STEP, runner=runner)["volume"] == 0
    assert [s for s in runner.sources if s.startswith("set")] == []  # 已经在 0：不再写
    runner.volume = 99
    assert system_audio.adjust(system_audio.STEP, runner=runner)["volume"] == 100
    assert system_audio.adjust(system_audio.STEP, runner=runner)["volume"] == 100


def test_mute_round_trip() -> None:
    runner = FakeRunner()
    assert system_audio.set_muted(True, runner=runner)["muted"] is True
    assert system_audio.set_muted(False, runner=runner)["muted"] is False


def test_failures_come_back_as_volume_error() -> None:
    runner = FakeRunner(fail="sh: osascript 不见了")
    with pytest.raises(OperatorError) as exc:
        system_audio.read(runner=runner)
    assert exc.value.code == "volume_error"
    runner2 = FakeRunner()
    runner2.sources.append("get volume settings")
    # 输出格式对不上也归成 volume_error：直接给一个坏 runner
    class Bad(FakeRunner):
        def __call__(self, args, capture_output, text, timeout):  # noqa: ANN001
            return subprocess.CompletedProcess(args, 0, "看不懂", "")

    with pytest.raises(OperatorError) as exc2:
        system_audio.read(runner=Bad())
    assert exc2.value.code == "volume_error"
