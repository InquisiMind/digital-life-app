"""tests 公共 conftest。

Windows 收集期排除：只剩「与平台无关的既有隔离债」。2026-11-13 移植探底期还
整文件排除过 test_worker_adopt.py（当时认领遗留 worker 直接调 ps，Windows 上
永远不认领）。2026-12-12 认领改走 platform_compat（Windows 用 CIM 查命令行）
之后放开——「Windows 上也认得出遗留 worker」要靠云端真跑这个文件来验。
"""
import sys

if sys.platform == "win32":
    collect_ignore = [
        # 既有隔离债（非平台问题）：泄漏线程/全局态跨测试污染——见记忆账本
        # test-isolation-debt（本地 mac 全量同样挂，单跑全过）
        "test_midsession_inject_regression.py",
    ]
