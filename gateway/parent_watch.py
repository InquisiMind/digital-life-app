"""父进程死亡守护——壳-引擎完全收拢（2026-11-08 zhp 拍板：壳和进程必须一体）。

背景：worker/伴生进程 spawn 用 start_new_session 独立进程组（supervisor stop
"杀整组"语义保留），而壳退出走 SIGKILL master 进程组——master 瞬死无法善后，
独立组的 worker 逸出成孤儿。收音类应用孤儿不安全（无头外放 TTS、脱管采集），
此前"保活不连坐"语义就此废止：壳不在场，引擎树必须死透。

机制：worker 引导入口起 1s 轮询守护线程，PPID 变 1（父死被 launchd 收养）
即自发 SIGTERM——走既有 signal handler 优雅收尾（落库/状态回滚）后退出；
TERM 后 30s 仍活着（优雅收尾卡死）则 os._exit 强杀兜底，绝不外放。

覆盖：master 崩溃（无论怎么死）同样触发；正常重启时 supervisor 先显式杀
worker 再退 master，守护不会误触发。supervisor 的 _try_adopt 保留为兜底
（守护线程失灵时的旧worker 收养路径）。
"""

from __future__ import annotations

import logging
import os
import signal
import threading
import time

logger = logging.getLogger(__name__)

_GRACE_S = 30.0   # TERM 优雅收尾的兜底上限，超时强杀


def watch_parent_and_die(poll_s: float = 1.0, stop: "threading.Event | None" = None) -> "threading.Thread":
    """起守护线程：PPID 变 1（父死）→ 自发 SIGTERM 优雅退出，超时强杀。

    ``stop``：可选停机事件（测试用——线程泄漏到后续测试会在它们的 patch
    窗口内误触发兜底 _exit，11-09 实证杀死整个 pytest 进程；生产不传）。
    """
    logger.info("parent-death watchdog armed (poll=%ss)", poll_s)
    thread = threading.Thread(target=_loop, args=(poll_s, stop), name="parent-death-watch", daemon=True)
    thread.start()
    return thread


def _loop(poll_s: float, stop: "threading.Event | None" = None) -> None:
    while not (stop is not None and stop.is_set()):
        try:
            orphaned = os.getppid() == 1
        except Exception:
            orphaned = False
        if orphaned:
            logger.warning("parent-death watchdog: master 已死（PPID=1）→ 自发 SIGTERM 收拢退出")
            _term_self_then_hard_exit()
            return
        time.sleep(poll_s)


def _term_self_then_hard_exit() -> None:
    try:
        os.kill(os.getpid(), signal.SIGTERM)
    except Exception:
        os._exit(0)   # TERM 都发不出（极端）→ 立即死，绝不外放/采集
    deadline = time.time() + _GRACE_S
    while time.time() < deadline:
        time.sleep(1.0)   # 优雅收尾跑着（handler 会退出进程）；活着才需要兜底
    logger.warning("parent-death watchdog: 优雅收尾 %ss 未退出 → os._exit 强杀", _GRACE_S)
    os._exit(0)
