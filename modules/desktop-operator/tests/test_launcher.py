"""启动脚本 deskop 怎么找解释器：DESKOP_PYTHON → 引擎给的 DL_PYTHON → 仓库的 .venv。

打包版（壳）的运行目录里没有 .venv，靠引擎拉起本进程时给的 DL_PYTHON 兜底，
所以中间那一档必须有；三样都没有时要说清楚找过哪里。

跑法见 conftest.py。脚本复制到临时目录里跑（旁边不放 .venv），免得仓库自己的 .venv 把
"找不到"那一档遮住；src 用软链接指回模块的 src，脚本照常能 import。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

MODULE_DIR = Path(__file__).resolve().parents[1]
LAUNCHER = MODULE_DIR / "deskop"


def _copy_launcher(tmp_path: Path) -> Path:
    """把脚本单独放到一个临时目录（没有 .venv 可找），src 软链接回模块。"""
    (tmp_path / "src").symlink_to(MODULE_DIR / "src", target_is_directory=True)
    script = tmp_path / "deskop"
    shutil.copy(LAUNCHER, script)
    script.chmod(0o755)
    return script


def _run(script: Path, **env: str) -> subprocess.CompletedProcess[str]:
    """只带给定的环境变量跑一次 --help（不碰微信、不起服务）。"""
    return subprocess.run(["/bin/bash", str(script), "--help"], env=dict(env),
                          capture_output=True, text=True, timeout=60)


def test_a_person_can_name_the_interpreter(tmp_path):
    script = _copy_launcher(tmp_path)
    done = _run(script, DESKOP_PYTHON=sys.executable, DL_PYTHON="/nonexistent/python")
    assert done.returncode == 0, done.stderr
    assert "deskop" in done.stdout


def test_the_engine_interpreter_is_the_fallback(tmp_path):
    """打包版运行目录里没有 .venv：引擎拉起本进程时给的 DL_PYTHON 就是要用的那一个。"""
    script = _copy_launcher(tmp_path)
    done = _run(script, DL_PYTHON=sys.executable)
    assert done.returncode == 0, done.stderr
    assert "deskop" in done.stdout


def test_a_persons_choice_wins_over_the_engine(tmp_path):
    script = _copy_launcher(tmp_path)
    marker = tmp_path / "chosen"
    fake = tmp_path / "fake-python"
    fake.write_text(f'#!/bin/sh\ntouch "{marker}"\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    fake.chmod(0o755)
    done = _run(script, DESKOP_PYTHON=str(fake), DL_PYTHON="/nonexistent/python")
    assert done.returncode == 0, done.stderr
    assert marker.exists()


def test_without_any_interpreter_it_says_where_it_looked(tmp_path):
    script = _copy_launcher(tmp_path)
    env = {k: v for k, v in os.environ.items() if k not in ("DESKOP_PYTHON", "DL_PYTHON")}
    done = subprocess.run(["/bin/bash", str(script), "--help"], env=env,
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 2
    assert "DL_PYTHON" in done.stderr and "DESKOP_PYTHON" in done.stderr


def test_the_repo_venv_is_still_the_last_resort(tmp_path):
    """源码仓库里：前两样都没有，就用仓库自带的 .venv（模块目录的上两级，和仓库一个摆法）。"""
    repo = tmp_path / "repo"
    mod = repo / "modules" / "sample"
    mod.mkdir(parents=True)
    venv_bin = repo / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    moved = mod / "deskop"
    shutil.copy(LAUNCHER, moved)
    moved.chmod(0o755)
    (mod / "src").symlink_to(MODULE_DIR / "src", target_is_directory=True)
    # 假的 .venv 里的 python：转给测试进程自己的解释器（它的依赖齐全）
    fake = venv_bin / "python"
    fake.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    fake.chmod(0o755)
    done = subprocess.run(["/bin/bash", str(moved), "--help"], env={}, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
