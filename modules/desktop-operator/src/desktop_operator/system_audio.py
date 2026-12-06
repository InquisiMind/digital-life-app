"""系统音量：读、调大调小、静音。走 macOS 自己的音量设置，不经任何应用。

机器能不能出声是这一层的；具体放什么歌是应用层（网易云音乐走它的"控制"菜单，见技能分册）。
用 osascript 一行命令读写（CoreAudio 的 pyobjc 绑定很繁琐，这里没有非用它不可的理由）；
跑的命令全是固定字符串拼一个校验过的整数，没有注入面。
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from typing import Any

from desktop_operator.errors import OperatorError

Runner = Callable[..., subprocess.CompletedProcess[str]]

STEP = 6
"""up/down 一步的格数（满分 100 格）。"""


def _osascript(source: str, *, runner: Runner) -> str:
    try:
        done = runner(["/usr/bin/osascript", "-e", source], capture_output=True, text=True, timeout=5)
    except Exception as exc:  # noqa: BLE001 - 超时、找不到 osascript 都归成一种
        raise OperatorError(f"调音量失败：{exc}", code="volume_error") from exc
    if done.returncode != 0:
        raise OperatorError(f"调音量失败：{(done.stderr or '').strip()[:120]}", code="volume_error")
    return (done.stdout or "").strip()


def read(*, runner: Runner = subprocess.run) -> dict[str, Any]:
    """当前音量和静音状态。"""
    raw = _osascript("get volume settings", runner=runner)  # 形如 output volume:42, output muted:false, ...
    fields: dict[str, str] = {}
    for part in raw.split(","):
        if ":" in part:
            key, value = part.split(":", 1)
            fields[key.strip()] = value.strip()
    try:
        return {"volume": int(fields["output volume"]), "muted": fields["output muted"] == "true"}
    except (KeyError, ValueError) as exc:
        raise OperatorError("读音量读回来的格式对不上", code="volume_error") from exc


def set_volume(level: int, *, runner: Runner = subprocess.run) -> dict[str, Any]:
    if not 0 <= level <= 100:
        raise OperatorError("音量要在 0 到 100 之间", code="bad_params")
    _osascript(f"set volume output volume {int(level)}", runner=runner)
    return read(runner=runner)


def set_muted(muted: bool, *, runner: Runner = subprocess.run) -> dict[str, Any]:
    _osascript(f"set volume output muted {'true' if muted else 'false'}", runner=runner)
    return read(runner=runner)


def adjust(delta: int, *, runner: Runner = subprocess.run) -> dict[str, Any]:
    current = read(runner=runner)
    target = max(0, min(100, current["volume"] + delta))
    if target == current["volume"]:
        return current
    return set_volume(target, runner=runner)
