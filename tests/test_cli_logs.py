"""`digital-life logs` / `logs -f`：看日志不能依赖 tail（Windows 没有）。"""
from __future__ import annotations

import argparse

import interfaces.cli.cli as cli


def _follow(log, monkeypatch, capsys, *, on_first_sleep, lines=10, rounds=2):
    monkeypatch.setattr(cli, "LOG_FILE", log)
    seen = {"n": 0}

    def fake_sleep(_seconds):
        seen["n"] += 1
        if seen["n"] == 1:
            on_first_sleep()

    monkeypatch.setattr(cli.time, "sleep", fake_sleep)
    assert cli._follow_log(lines=lines, poll_s=0, stop=lambda: seen["n"] >= rounds) == 0
    return capsys.readouterr().out


def test_follow_log_prints_the_tail_then_what_gets_appended(tmp_path, monkeypatch, capsys):
    log = tmp_path / "digital-life.log"
    log.write_bytes(b"a\nb\nc\n")

    def append():
        with open(log, "ab") as f:
            f.write("d\n中文日志\n".encode())

    out = _follow(log, monkeypatch, capsys, on_first_sleep=append, lines=2)
    assert out == "b\nc\nd\n中文日志\n"


def test_follow_log_keeps_a_character_split_across_two_reads_whole(tmp_path, monkeypatch, capsys):
    """一个汉字三个字节，可能上一轮读到一半：不能打成乱码再重打一遍。"""
    log = tmp_path / "digital-life.log"
    log.write_bytes(b"x\n")
    char = "中".encode()

    def first_half():
        with open(log, "ab") as f:
            f.write(char[:1])

    def second_half():
        with open(log, "ab") as f:
            f.write(char[1:] + b"\n")

    monkeypatch.setattr(cli, "LOG_FILE", log)
    rounds = {"n": 0}

    def fake_sleep(_seconds):
        rounds["n"] += 1
        (first_half if rounds["n"] == 1 else second_half)()

    monkeypatch.setattr(cli.time, "sleep", fake_sleep)
    # 三轮：第一轮读到前半个字（解码器先攒着），第二轮读到后半截，第三轮收尾
    cli._follow_log(lines=10, poll_s=0, stop=lambda: rounds["n"] >= 3)
    assert capsys.readouterr().out == "x\n中\n"


def test_follow_log_follows_a_rotated_log_from_its_start(tmp_path, monkeypatch, capsys):
    """半夜轮转：同名文件换成了新的（更短）。得认出来从头跟，不能卡在旧位置。"""
    log = tmp_path / "digital-life.log"
    log.write_bytes(b"old-1\nold-2\nold-3\nold-4\n")

    def rotate():
        log.write_bytes(b"new-1\nnew-2\n")        # 直接覆盖成更短的新文件

    out = _follow(log, monkeypatch, capsys, on_first_sleep=rotate)
    assert out == "old-1\nold-2\nold-3\nold-4\nnew-1\nnew-2\n"


def test_follow_log_waits_for_a_log_that_does_not_exist_yet(tmp_path, monkeypatch, capsys):
    log = tmp_path / "digital-life.log"

    def create():
        log.write_bytes(b"first\n")

    out = _follow(log, monkeypatch, capsys, on_first_sleep=create)
    assert out == "first\n"


def test_logs_follow_never_shells_out_to_tail(monkeypatch):
    """Windows 没有 tail：follow 分支不许再 subprocess 调它。"""
    calls = []
    monkeypatch.setattr(cli.subprocess, "call", lambda *a, **k: calls.append(a) or 0)
    monkeypatch.setattr(cli, "_follow_log", lambda lines: 7)
    assert cli._logs(argparse.Namespace(follow=True, lines=5)) == 7
    assert calls == []


def test_logs_follow_treats_ctrl_c_as_a_normal_exit(monkeypatch):
    def interrupted(_lines):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_follow_log", interrupted)
    assert cli._logs(argparse.Namespace(follow=True, lines=5)) == 0


def test_logs_without_follow_still_prints_the_tail(tmp_path, monkeypatch, capsys):
    log = tmp_path / "digital-life.log"
    log.write_text("一\n二\n三\n", encoding="utf-8")
    monkeypatch.setattr(cli, "LOG_FILE", log)
    assert cli._logs(argparse.Namespace(follow=False, lines=2)) == 0
    assert capsys.readouterr().out == "二\n三\n"


def test_logs_and_status_read_utf8_files_even_when_the_system_default_is_not(tmp_path):
    """`digital-life logs` / `status` 读的文件是按 UTF-8 写的（日志的文件处理器、start 写的
    状态文件），读的一边必须钉住 UTF-8。不钉的话，Windows 上没开 UTF-8 模式时按系统代码页
    解：中文日志全是乱码，碰上代码页里没有的字节直接解不开（2026-12-12 移植复查抓到）。

    本进程已经在跑、默认编码改不了，所以另起一个解释器，把它的默认编码掰成不是 UTF-8
    （和云端 Windows 的引擎测试一样），照命令行的读法读一遍按 UTF-8 写的文件。"""
    import json
    import os
    import subprocess
    import sys
    import textwrap
    from pathlib import Path

    meta = tmp_path / "digital-life.json"
    log = tmp_path / "digital-life.log"
    pidfile = tmp_path / "digital-life.pid"
    meta.write_text(json.dumps({
        "pid": 4242, "started_at": 0.0, "log": str(log),
        "runtime_home": str(tmp_path / "数据 目录"), "api_port": 8643,
    }, indent=2, ensure_ascii=False), encoding="utf-8")    # 写法同 cli._start
    log.write_text("一\n二\n数据 那一行\n", encoding="utf-8")  # 「数据」的 UTF-8 字节在 cp1252 里有未定义的

    script = textwrap.dedent("""
        import argparse, contextlib, io, json, locale, os, sys
        from pathlib import Path
        import interfaces.cli.cli as cli

        meta, log, pidfile = (Path(p) for p in sys.argv[1:4])
        cli.META_FILE, cli.LOG_FILE, cli.PID_FILE = meta, log, pidfile
        pidfile.write_text(str(os.getpid()))      # 「主进程在跑」= 这个子进程自己
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli._status(argparse.Namespace())
        print(json.dumps({
            "encoding": locale.getpreferredencoding(False),
            "tail": cli._tail_log(2), "port": cli._meta_api_port(),
            "status": out.getvalue(), "rc": rc,
        }))
    """)
    repo = Path(__file__).resolve().parents[1]
    env = {k: v for k, v in os.environ.items() if k != "PYTHONIOENCODING"}
    env.update(PYTHONUTF8="0", PYTHONCOERCECLOCALE="0", LC_ALL="C", LANG="C",
               PYTHONPATH=str(repo), PYTHONDONTWRITEBYTECODE="1")
    done = subprocess.run(
        [sys.executable, "-X", "utf8=0", "-B", "-c", script, str(meta), str(log), str(pidfile)],
        cwd=str(repo), env=env, capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]
    got = json.loads(done.stdout.strip().splitlines()[-1])
    if got["encoding"].lower().replace("-", "") == "utf8":
        import pytest
        pytest.skip(f"这台机器上没法把默认编码掰成非 UTF-8（得到 {got['encoding']}）")
    assert got["tail"] == "二\n数据 那一行", got
    assert got["port"] == 8643 and got["rc"] == 0 and "api_port=8643" in got["status"], got
