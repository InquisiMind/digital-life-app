"""孤儿 worker 收养 + knock 真值契约（2026-11-07 事故根治）。

事故链：壳杀引擎用 kill(-pgid) SIGKILL，worker spawn 时 start_new_session
脱组幸存（保活不连坐，zhp 拍板设计）——但新 master 不认它，_spawn 撞 worker
自身的 pid 单例检查秒退，supervisor respawn 空转到 giving up（22:04:30 三实例
全灭）。事件只能等孤儿 60s 网格 tick 捞起（实证 +32s/+53s），master 敲门把
SIGUSR2 发给已死 Popen 还报 knocked=True（假阳性），快路死了整天无人知。

契约：
  1. pid 文件指向活的同实例 worker → 收养（不 spawn、knock pid 直发送达）
  2. cmdline 不含 --instance <iid>（pid 复用）→ 不收养
  3. pid 文件指向死进程 → 不收养
  4. stop_instance 对 adopted worker 生效（TERM→KILL）
  5. knock_executor 透传钩子返回值（None=旧式钩子保持 True，False=送达失败）
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

from gateway.instance_supervisor import InstanceSupervisor, _InstanceProc


@pytest.fixture
def sup(monkeypatch, tmp_path):
    """隔离 var/run 到 tmp + 干净的 supervisor。"""
    import gateway.instance_supervisor as isup

    monkeypatch.setattr(isup, "_var_run_dir", lambda: tmp_path)
    return InstanceSupervisor()


def _launch_fake_worker(tmp_path: Path, iid: str):
    """起一个 cmdline 含 `--instance <iid>` 的假 worker（独立进程组，同真 worker）。"""
    import subprocess

    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)", "--instance", iid],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    time.sleep(0.3)  # 等进程起稳（ps 可查）
    (tmp_path / f"digital-life-{iid}.pid").write_text(str(proc.pid))
    return proc


class TestAdopt:
    def test_adopt_orphan_from_pid_file(self, sup, tmp_path):
        """活孤儿 → 收养：不 spawn、knock pid 直发送达、_adopted_pids 登记。"""
        import signal

        proc = _launch_fake_worker(tmp_path, "iid-adopt")
        try:
            assert sup._try_adopt("iid-adopt") is True
            assert sup._adopted_pids["iid-adopt"] == proc.pid
            assert sup._procs["iid-adopt"].process is None
            # knock 直发送达（真进程收得到，不抛错）
            assert sup.signal_process("iid-adopt", signal.SIGUSR2) is True
            # _spawn 走收养短路：不创建新 Popen
            import asyncio
            assert asyncio.run(sup._spawn("iid-adopt")) is True
            assert sup._procs["iid-adopt"].process is None
        finally:
            proc.kill()

    def test_no_adopt_when_cmdline_mismatch(self, sup, tmp_path):
        """pid 复用防护：活进程但 cmdline 不含 --instance <iid> → 不收养。"""
        import subprocess

        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            (tmp_path / "digital-life-iid-mix.pid").write_text(str(proc.pid))
            assert sup._try_adopt("iid-mix") is False
            assert "iid-mix" not in sup._adopted_pids
        finally:
            proc.kill()

    def test_no_adopt_when_pid_dead(self, sup, tmp_path):
        """pid 文件指向死进程 → 不收养（走正常 spawn 清单例）。"""
        (tmp_path / "digital-life-iid-dead.pid").write_text("999999999")
        assert sup._try_adopt("iid-dead") is False
        assert "iid-dead" not in sup._adopted_pids

    def test_stop_instance_kills_adopted(self, sup, tmp_path):
        """adopted worker 可被 stop_instance 停掉（前端删实例路径）。"""
        import asyncio

        proc = _launch_fake_worker(tmp_path, "iid-stop")
        sup._try_adopt("iid-stop")
        assert asyncio.run(sup.stop_instance("iid-stop")) is True
        assert proc.poll() is not None  # 已退出
        assert "iid-stop" not in sup._adopted_pids


class TestKnockTruth:
    def test_knock_propagates_hook_false(self, monkeypatch):
        """钩子明确报送达失败 → knocked=False（假阳性根治）。"""
        from domain.lifecycle import executor

        monkeypatch.setattr(executor, "_knock_hook", lambda iid: False)
        assert executor.knock_executor("iid-x") is False

    def test_knock_none_hook_stays_true(self, monkeypatch):
        """旧式无返回值钩子 → 保持 True（向后兼容）。"""
        from domain.lifecycle import executor

        monkeypatch.setattr(executor, "_knock_hook", lambda iid: None)
        assert executor.knock_executor("iid-x") is True

    def test_knock_no_hook_false(self, monkeypatch):
        from domain.lifecycle import executor

        monkeypatch.setattr(executor, "_knock_hook", None)
        assert executor.knock_executor("iid-x") is False
