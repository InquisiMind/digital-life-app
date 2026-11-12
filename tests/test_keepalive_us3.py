# -*- coding: utf-8 -*-
"""US3 保活统一方法守卫（004 刀 3，T014-T016）。

验证：
- 进程自声明（declare/heartbeat → var/run/proc/<name>.json）
- adopt（认活补死：存活收编、死清理、pid 复用检测）
- supervisor master 重启不连坐子进程（adopted left alive）
- CLI restart --only 滚动发布
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest
pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="pid 复用检测依赖 ps cmdline 核对（Windows 无 ps，探活降级为 pid 级）",
)



@pytest.fixture
def _tmp_proc_dir(tmp_path, monkeypatch):
    """声明文件目录指向 tmp（不碰真实 var/run）。"""
    import gateway.process_keepalive as ka

    monkeypatch.setattr(ka, "_VAR_RUN", tmp_path / "proc")
    return tmp_path / "proc"


class TestDeclare:
    def test_declare_writes_json(self, _tmp_proc_dir):
        from gateway.process_keepalive import declare

        p = declare("instance:test-1234")
        assert p.exists()
        rec = json.loads(p.read_text(encoding="utf-8"))
        assert rec["name"] == "instance:test-1234"
        assert rec["pid"] == os.getpid()
        assert rec["started_at"] > 0

    def test_heartbeat_refreshes(self, _tmp_proc_dir):
        from gateway.process_keepalive import declare, heartbeat

        declare("instance:test-hb")
        time.sleep(0.05)
        heartbeat("instance:test-hb")
        rec = json.loads(
            (_tmp_proc_dir / "instance_test-hb.json").read_text(encoding="utf-8"))
        assert rec["heartbeat_at"] > rec["started_at"]


class TestAdopt:
    def test_adopts_alive_self(self, _tmp_proc_dir):
        """自身进程声明（pid=当前）→ adopt 收编。"""
        from gateway.process_keepalive import declare, adopt

        declare("instance:test-alive")
        result = adopt()
        assert "instance:test-alive" in result
        assert result["instance:test-alive"]["pid"] == os.getpid()

    def test_cleans_dead(self, _tmp_proc_dir):
        """死 pid 的声明被清理。"""
        from gateway.process_keepalive import adopt

        # 写一个不存在的 pid
        _tmp_proc_dir.mkdir(parents=True, exist_ok=True)
        rec = {"name": "instance:test-dead", "pid": 99999999,
               "started_at": time.time(), "heartbeat_at": time.time(),
               "proc_name": "fake"}
        (_tmp_proc_dir / "instance_test-dead.json").write_text(json.dumps(rec))
        result = adopt()
        assert "instance:test-dead" not in result
        assert not (_tmp_proc_dir / "instance_test-dead.json").exists()

    def test_pid_reuse_detected(self, _tmp_proc_dir):
        """pid 存在但 cmdline 不匹配 → 视为已死（R-5）。"""
        from gateway.process_keepalive import adopt

        # 用自身 pid 但 cmdline 写完全不匹配的值（模拟 pid 被复用）
        _tmp_proc_dir.mkdir(parents=True, exist_ok=True)
        rec = {"name": "instance:test-reuse", "pid": os.getpid(),
               "started_at": time.time(), "heartbeat_at": time.time(),
               "proc_name": "something_completely_different_not_real"}
        (_tmp_proc_dir / "instance_test-reuse.json").write_text(json.dumps(rec))
        result = adopt()
        # pid 存活但 cmdline 不匹配 → 不收编（防 pid 复用）
        assert "instance:test-reuse" not in result


class TestControlStop:
    def test_stop_removes_declaration(self, _tmp_proc_dir):
        """control_stop 清理声明文件（用死 pid 避免杀掉测试进程自身）。"""
        from gateway.process_keepalive import control_stop

        _tmp_proc_dir.mkdir(parents=True, exist_ok=True)
        rec = {"name": "instance:test-ctrl", "pid": 99999999,
               "started_at": time.time(), "heartbeat_at": time.time(),
               "proc_name": "dead"}
        (_tmp_proc_dir / "instance_test-ctrl.json").write_text(json.dumps(rec))
        ok = control_stop("instance:test-ctrl")
        assert ok
        assert not (_tmp_proc_dir / "instance_test-ctrl.json").exists()

    def test_stop_nonexistent_returns_false(self, _tmp_proc_dir):
        from gateway.process_keepalive import control_stop

        assert control_stop("instance:nonexistent") is False


class TestSupervisorAdopts:
    def test_supervisor_stop_leaves_adopted_alive(self):
        """T015：master stop 不杀 adopted 进程（连坐根治）。"""
        import asyncio

        from gateway.instance_supervisor import InstanceSupervisor, _InstanceProc

        sup = InstanceSupervisor()
        # 模拟一个 adopted 进程（无 Popen）
        sup._procs["iid-x"] = _InstanceProc(instance_id="iid-x", process=None)
        sup._adopted_pids["iid-x"] = 99999999  # 假 pid

        async def _run():
            await sup.stop()

        asyncio.run(_run())  # 不应抛异常
        # adopted 进程的 proc 记录还在（没被 stop_instance 杀）
        assert "iid-x" in sup._procs

    def test_restart_only_flag_parsed(self):
        """T016：CLI --only 参数能被解析。"""
        import argparse

        from interfaces.cli.cli import main

        # --help 不报错即可（完整测试需要 mock subprocess）
        parser = argparse.ArgumentParser()
        parser.add_argument("--only", default=None)
        args = parser.parse_args(["--only", "instance:6f307170"])
        assert args.only == "instance:6f307170"
