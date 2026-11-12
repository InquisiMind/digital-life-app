"""tests 公共 conftest。

Windows 收集期排除（2026-11-13 移植探底期）：整文件测试 POSIX 原生机制
（ps -p/killpg/start_new_session/信号路由 mock）——Windows 上机制本体已由
infrastructure/platform_compat 等价实现，这些文件断言的是 POSIX 原生路径；
Windows 等价断言随 CI 失败清单（ci-report 分支回路）逐个补。
"""
import sys

if sys.platform == "win32":
    collect_ignore = [
        "test_worker_adopt.py",   # ps -p cmdline 校验/killpg/start_new_session 原生语义
    ]
