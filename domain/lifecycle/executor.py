"""进程唤醒执行权（004-lifecycle-single-executor 刀 1；2026-11-09 归属参数化）。

唯一执行者原则：**按事件归属实例判定**——事件的唤醒只允许由归属实例的
执行进程执行。

- 执行者进程启动时声明 ``set_wake_executor(...)``：
  - 实例 worker / legacy 单进程入口：声明归属实例 id（或 True=全部，仅
    master 统一执行模式）——``_wake_or_inject`` 对归属事件就地派发唤醒；
  - 一次性服务 worker：只声明**自己的 service_id**——它替 owner 落账的
    事件（report 等）在归属判定下天然是"非执行者"→ 走敲门，绝不会在
    ephemeral 进程里起 owner 的唤醒线程（此前靠 set_wake_suppressed
    抑制 + 敲门被一起抑制 = report 只能等 cron，zhp 实锤"比亚迪测试
    慢"根因；2026-11-09 zhp 拍板：去掉特判，回归一般事件路径）。
- 触发模块进程（master：网页语音 / 感知 / 控制台 / 业务 HTTP 面）不设标志
  （默认 False）—— emit 事件后只"敲门"通知实例进程尽快查看队列，绝不在
  本进程内起唤醒线程。这是 2026-11-02 session 错序事故（master 与 worker
  双跑者各续各的会话）的结构性修复：唤醒并发控制与接续判定是进程内存态，
  只有执行者唯一，它们才正确。

敲门是有损通知：进程边界内只保证"尽快"，不保证不丢；事件本体始终在共享
队列里，实例进程的巡队列 tick 是兜底（推+拉双保险）。钩子由宿主进程启动时
注册（master 用 supervisor 的信号路由发 SIGUSR2；服务/子代理 worker 没有
supervisor，经 master 的 knock 端点中转），domain 不感知传输方式。
"""

from __future__ import annotations

import logging
from typing import Callable

logger = logging.getLogger(__name__)

# 本进程执行的归属集合。空集=非执行者（默认拒绝：新进程天然无执行权，
# 只有显式声明的进程才可能执行唤醒 —— 加新触发模块进程不会意外
# reintroduce 双跑者）。{"*"}=全部实例（master 统一执行模式专用）。
_wake_executor_ids: set[str] = set()

# 敲门钩子：宿主进程注册的"通知实例进程尽快看队列"的实现（可为 None）。
_knock_hook: Callable[[str], None] | None = None


def set_wake_executor(enabled: bool | str | list[str] | tuple[str, ...]) -> None:
    """声明本进程执行哪些归属的唤醒（进程启动时调用一次）。

    True=全部（仅 master 统一执行模式）；str/list=归属实例 id 列表；
    False/空=注销（默认）。
    """
    global _wake_executor_ids
    if enabled is True:
        _wake_executor_ids = {"*"}
    elif not enabled:
        _wake_executor_ids = set()
    elif isinstance(enabled, str):
        _wake_executor_ids = {enabled}
    else:
        _wake_executor_ids = {str(i) for i in enabled}


def is_wake_executor() -> bool:
    """本进程是否执行任何归属的唤醒（兼容旧调用）。"""
    return bool(_wake_executor_ids)


def is_wake_executor_for(instance_id: str) -> bool:
    """本进程是否为该归属实例的唤醒执行者（_wake_or_inject 判定用）。"""
    if not instance_id:
        return False
    return "*" in _wake_executor_ids or instance_id in _wake_executor_ids


def register_knock_hook(hook: Callable[[str], None] | None) -> None:
    """注册敲门实现（宿主进程启动时调用；None 可注销）。

    钩子签名 ``(instance_id: str) -> None``，实现需自身容错（跨进程
    通知失败属正常，事件仍有队列兜底），异常不应抛回调用方。
    """
    global _knock_hook
    _knock_hook = hook


def knock_executor(instance_id: str) -> bool:
    """通知实例的执行者进程"队列里有新事件，尽快查看"。

    返回值=钩子的送达结果（2026-11-07 修正：此前无条件 True，信号发给已死
    进程也报成功，快路死了整天无人知）。钩子返回 None（旧式钩子只报"已调
    用"）时保持 True 兼容；False 表示未注册钩子或钩子明确报送达失败。
    失败静默（debug 日志），由实例进程的巡队列 tick 兜底，绝不因敲门失败
    阻塞 emit 路径。
    """
    hook = _knock_hook
    if hook is None:
        return False
    try:
        result = hook(instance_id)
    except Exception as exc:  # noqa: BLE001 —— 敲门是有损通知，任何失败都兜底
        logger.debug("knock_executor(%s) failed: %s", instance_id, exc)
        return False
    return True if result is None else bool(result)
