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

from gateway.instance_supervisor import InstanceSupervisor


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
        """活孤儿 → 收养：不 spawn、knock 直发、_adopted_pids 登记。

        两个平台都真跑：进程命令行的查法在兼容层（POSIX=ps，Windows=CIM），
        这里验的就是「Windows 上也认得出遗留 worker」。"""
        proc = _launch_fake_worker(tmp_path, "iid-adopt")
        try:
            assert sup._try_adopt("iid-adopt") is True
            assert sup._adopted_pids["iid-adopt"] == proc.pid
            assert sup._procs["iid-adopt"].process is None
            # knock：POSIX 信号直发、真进程收得到。Windows 没有 SIGUSR2，收养的进程
            # 又不是自己拉起的、没有 stdin 管道 → 敲不到（False），事件由 worker
            # 巡队列 tick 兜底。信号号一律引兼容层常量（Windows 上是 None）
            from infrastructure.platform_compat import IS_WINDOWS, KNOCK_SIGNUM
            assert sup.signal_process("iid-adopt", KNOCK_SIGNUM) is (not IS_WINDOWS)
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

    def test_dead_pid_costs_no_command_line_query(self, sup, tmp_path, monkeypatch):
        """pid 文件指向死进程 → 根本不去查命令行。

        查命令行在 Windows 上要起一次 PowerShell（冷启动数秒），而硬杀留下的
        pid 文件是常态——每次启动都白等这几秒。先用便宜的探活挡掉。"""
        import gateway.instance_supervisor as isup

        asked = []
        monkeypatch.setattr(isup, "process_command_line", lambda pid: asked.append(pid))
        (tmp_path / "digital-life-iid-dead2.pid").write_text("999999999")
        assert sup._try_adopt("iid-dead2") is False
        assert asked == []

    def test_stop_instance_kills_adopted(self, sup, tmp_path):
        """adopted worker 可被 stop_instance 停掉（前端删实例路径）。"""
        import asyncio

        proc = _launch_fake_worker(tmp_path, "iid-stop")
        sup._try_adopt("iid-stop")
        assert asyncio.run(sup.stop_instance("iid-stop")) is True
        # 走完了才报的「已停」：紧接着问，进程确实已经退出。Windows 上终止是发起即返回、
        # 退出码先写上、收尾在后——报成功之前要等的是收完尾（platform_compat.pid_gone），
        # 这条断言就是它的端到端
        assert proc.poll() is not None, "报了「已停」，进程却还在"
        assert "iid-stop" not in sup._adopted_pids


class TestStopWaitsForRealExit:
    """停实例：进程「真走完」才报成功。Windows 上终止是发起即返回——退出码先写上、
    进程还在收尾（文件、端口还在它名下），报早了，紧接着删实例目录就撞上。
    这里把「走没走完」交给用例说了算；真 Windows 上的端到端见上面 test_stop_instance_kills_adopted。"""

    @pytest.fixture
    def win(self, sup, monkeypatch):
        import gateway.instance_supervisor as isup
        import infrastructure.platform_compat as pc

        state = {"gone": False, "sent": []}

        async def _no_sleep(_seconds):      # 等待不真睡：每一段照样走满轮数，只是不等钟
            return None

        monkeypatch.setattr(pc, "IS_WINDOWS", True)
        monkeypatch.setattr(isup, "term_pid", lambda pid: state["sent"].append("term") or True)
        monkeypatch.setattr(isup, "hard_kill_tree", lambda pid: state["sent"].append("kill") or True)
        monkeypatch.setattr(isup, "pid_gone", lambda pid: state["gone"])
        monkeypatch.setattr(isup.asyncio, "sleep", _no_sleep)
        sup._adopted_pids["iid-x"] = 4242
        return state

    def test_reports_stopped_only_once_the_process_is_really_gone(self, sup, win):
        import asyncio

        assert asyncio.run(sup.stop_instance("iid-x")) is False     # 两发都发了，人还在：不虚报
        assert win["sent"] == ["term", "kill"]
        assert "iid-x" in sup._adopted_pids                          # 登记留着：下次还能再停

        win["gone"] = True
        assert asyncio.run(sup.stop_instance("iid-x")) is True
        assert "iid-x" not in sup._adopted_pids

    def test_escalates_to_hard_kill_only_if_term_does_not_finish(self, sup, win, monkeypatch):
        """TERM 之后走完了就不用硬杀；迟迟不走完才升级成整树硬杀。"""
        import asyncio

        import gateway.instance_supervisor as isup

        win["gone"] = True
        assert asyncio.run(sup.stop_instance("iid-x")) is True
        assert win["sent"] == ["term"]

        win.update(sent=[], gone=False)
        monkeypatch.setattr(isup, "pid_gone", lambda pid: "kill" in win["sent"])   # 硬杀之后才走完
        sup._adopted_pids["iid-x"] = 4242
        assert asyncio.run(sup.stop_instance("iid-x")) is True
        assert win["sent"] == ["term", "kill"]
        assert "iid-x" not in sup._adopted_pids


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
