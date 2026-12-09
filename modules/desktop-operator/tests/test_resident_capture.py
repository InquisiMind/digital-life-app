"""常驻截图进程客户端的行为测试。

不碰真的截图进程（那要录屏权限和机器状态），用一个说同样协议的 Python 小脚本
扮演常驻进程：能正常出帧、能回 WXER、能当场死掉、能装死不回——四张牌盖住
客户端的全部失败语义。跑法和整个套件一样：仓库根目录 .venv/bin/python -m pytest。
"""

from __future__ import annotations

import os
import stat

import pytest

from wechat_perception import frame
from wechat_perception.errors import FrameError

FAKE_RESIDENT = """\
import os, struct, sys, time

HEADER = struct.Struct(">4sB3xIII")

def emit(w, h):
    stride = w * 4
    sys.stdout.buffer.write(HEADER.pack(b"WXCG", 1, w, h, stride))
    sys.stdout.buffer.write(bytes(range(256))[: stride * h].ljust(stride * h, b"\\x00"))
    sys.stdout.buffer.flush()

def fail():
    sys.stdout.buffer.write(HEADER.pack(b"WXER", 0, 0, 0, 0))
    sys.stdout.buffer.flush()

for line in sys.stdin:
    line = line.strip()
    if line == "quit":
        break
    if line == "ok:8,4":
        emit(8, 4)
    elif line == "bad":
        fail()
    elif line == "die":
        os._exit(9)
    elif line == "hang":
        time.sleep(30)
    else:
        fail()
"""


@pytest.fixture()
def resident_client(tmp_path, monkeypatch):
    """指向假进程的客户端：resident_path 直接给脚本（带 shebang、可执行），
    build_resident 不许被调用（调了说明可用性判断写错了）。"""
    script = tmp_path / "fake-resident"
    script.write_text(f"#!/usr/bin/env python3\n{FAKE_RESIDENT}", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    monkeypatch.setattr(frame, "resident_path", lambda: script)
    monkeypatch.setattr(frame, "build_resident", lambda **_: pytest.fail("不该走到编译"))
    client = frame._ResidentCapture(timeout_s=2.0)
    yield client
    client._kill()


def _caps_env(monkeypatch):
    monkeypatch.setenv(frame.RESIDENT_DISABLE_ENV, "1")


def test_正常出帧按头解像素(resident_client, monkeypatch):
    _caps_env(monkeypatch)
    rgba, width, height = resident_client.capture("ok:8,4")
    assert (width, height) == (8, 4)
    assert rgba.shape == (4, 8, 4)
    # 前 128 字节依序填充：像素 (3,7) 第一字节在偏移 124，第四字节（alpha）在 127
    assert rgba[0, 0, 0] == 0 and rgba[3, 7, 0] == 124 and rgba[3, 7, 3] == 127
    # 第二张直接复用同一个进程（没有反复拉起）
    rgba2, _, _ = resident_client.capture("ok:8,4")
    assert rgba2.shape == (4, 8, 4)


def test_wxer按没截到处理且进程还活着(resident_client, monkeypatch):
    _caps_env(monkeypatch)
    with pytest.raises(FrameError, match="没截到"):
        resident_client.capture("bad")
    rgba, _, _ = resident_client.capture("ok:8,4")  # 同一个进程继续服务
    assert rgba.shape == (4, 8, 4)


def test进程当场死掉杀掉重拉一次再服务(resident_client, monkeypatch):
    _caps_env(monkeypatch)
    # 一发 "die" 就吃掉两轮：死进程 → EOF 重拉 → 新进程再吃 die 又死 → 放弃
    with pytest.raises(FrameError, match="连续两轮没成"):
        resident_client.capture("die")
    # 下一发请求会用再拉起的新进程，正常出帧
    rgba, _, _ = resident_client.capture("ok:8,4")
    assert rgba.shape == (4, 8, 4)


def test装死超时杀掉重拉(resident_client, monkeypatch):
    _caps_env(monkeypatch)
    resident_client._timeout_s = 0.3
    rgba, _, _ = resident_client.capture("ok:8,4")
    assert rgba.shape == (4, 8, 4)
    first_pid = resident_client._proc.pid
    with pytest.raises(FrameError):
        resident_client.capture("hang")  # 两轮都装死：重拉后仍然装死 → 放弃（进程已杀）
    rgba, _, _ = resident_client.capture("ok:8,4")  # 下一发请求再拉新进程
    assert resident_client._proc is not None and resident_client._proc.pid != first_pid  # 确实换过进程
    assert rgba.shape == (4, 8, 4)


def test总开关关掉直接失败(monkeypatch):
    monkeypatch.setenv(frame.RESIDENT_DISABLE_ENV, "0")
    with pytest.raises(FrameError, match="被关闭"):
        frame._RESIDENT.capture("ok:8,4")
