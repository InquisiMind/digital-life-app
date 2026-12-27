"""tests 公共 conftest。

Windows 收集期排除：只剩「与平台无关的既有隔离债」。2026-11-13 移植探底期还
整文件排除过 test_worker_adopt.py（当时认领遗留 worker 直接调 ps，Windows 上
永远不认领）。2026-12-12 认领改走 platform_compat（Windows 用 CIM 查命令行）
之后放开——「Windows 上也认得出遗留 worker」要靠云端真跑这个文件来验。
"""
import sys

import pytest

if sys.platform == "win32":
    collect_ignore = [
        # 既有隔离债（非平台问题）：泄漏线程/全局态跨测试污染——见记忆账本
        # test-isolation-debt（本地 mac 全量同样挂，单跑全过）
        "test_midsession_inject_regression.py",
    ]


@pytest.fixture(autouse=True)
def _pin_standby_detector(monkeypatch):
    """待机探测器选型钉在 hotword（2026-12-11 四模式）：缺省档 kws 要装唤醒词
    模型，单测不该依赖跑测试的机器有没有——kws 档的用例自己显式选 kws 并
    打桩构建（tests/test_standby_kws.py）。"""
    monkeypatch.setenv("DIGITAL_LIFE_STANDBY_DETECTOR", "hotword")

@pytest.fixture(autouse=True)
def _seal_real_master(monkeypatch):
    """单测不得打到真机 master。

    2026-12-25 事故：shell 里 export 的 API_SERVER_PORT=8765 被 pytest 继承，
    ``voice_output.speak()`` → ``_speak_via_master`` 把用例里的假天气文本真的
    投进了真机语音通道，屋里连着播了好几遍。钉成 1 号端口：连接被拒即返回
    False，要连 master 的用例自己显式 monkeypatch.setenv。
    """
    monkeypatch.setenv("API_SERVER_PORT", "1")
    # 光封端口还不够：pytest 若从实例 shell 里继承了 worker 身份，speak() 会走
    # 「提交 master」分支（B5），本进程不再本地入队——用例就测不到本地路径了。
    monkeypatch.delenv("L4_INSTANCE_ID", raising=False)
    monkeypatch.delenv("DIGITAL_LIFE_INSTANCE_ID", raising=False)
