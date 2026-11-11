"""服务 worker — 一次性进程：处理一个服务的到期事件后退出。

与实例进程的差异（设计文档 v1.1 特性 1 / 6.2）：
  - 实例进程长驻（通道 adapter + 60s cron 线程）；服务 worker 随消息拉起、
    处理完即释放，不留常驻。
  - 身份：进程内 ContextVar/env 全部指向 service_id；路径中枢把它解析到
    apps/{agent_def_id}/services/{service_id}/，事件/会话/记忆天然隔离。
  - 串行：DB lease（services 表库）保证同一服务同时只有一个 worker。
    调度循环 spawn 时把 lease holder 通过 L4_SERVICE_LEASE_HOLDER 传给
    worker；手工直跑时自取 holder，撞租即退。

生命周期不需要状态机：记忆在库、消息在队列，worker 挂了由调度循环重拉。
"""

from __future__ import annotations

import json
import logging
import os

logger = logging.getLogger("gateway.service_worker")


def run_service_worker(service_id: str) -> int:
    """处理该服务的到期事件。返回进程退出码。"""
    from infrastructure.config import (
        reset_current_instance_id,
        set_current_instance_id,
    )
    from infrastructure.persistence import services_registry

    svc = services_registry.lookup_service(service_id)
    if svc is None:
        logger.error("SERVICE_WORKER_EXIT service_id=%s reason=not_registered", service_id)
        return 1
    if svc.get("status") != services_registry.SERVICE_STATUS_ACTIVE:
        logger.info(
            "SERVICE_WORKER_EXIT service_id=%s reason=archived", service_id
        )
        return 0

    holder = (
        os.environ.get("L4_SERVICE_LEASE_HOLDER", "").strip()
        or f"worker:{os.getpid()}"
    )
    stale = services_registry.DEFAULT_LEASE_STALE_SECONDS
    # 单条原子 upsert：无租→插入；本人持有→续租；他人持有且未超时→False。
    if not services_registry.try_acquire_lease(service_id, holder, stale):
        existing = services_registry.get_lease(service_id)
        logger.warning(
            "SERVICE_WORKER_EXIT service_id=%s reason=lease_held_by=%s",
            service_id, existing["holder"] if existing else "?",
        )
        return 0

    # 身份切换：路径中枢（state.db/persona/配置）与事件层（channel 前缀）
    # 两套 ContextVar 都要指到服务——与 run_l4_tick 的 per-instance 姿势一致。
    os.environ["DIGITAL_LIFE_INSTANCE_ID"] = service_id
    cfg_token = set_current_instance_id(service_id)
    # 执行权声明（004 刀 1；2026-11-09 归属参数化）：只声明**自己的服务
    # 归属**——worker 消费自己的到期事件（spawn 任务）就地执行；替 owner
    # 落账的事件（report/message 回执）在归属判定下天然是非执行者→走
    # _wake_or_inject 的敲门分支通知 owner 实例进程。此前 set_wake_executor(True)
    # 全量声明 + set_wake_suppressed 抑制的组合是双补丁：执行权闸放行了
    # 不该放行的 owner 事件、抑制又把敲门一起杀掉（report 只能等 cron，
    # zhp 实锤"比亚迪股价测试慢"根因）。zhp 拍板：去掉特判，回归一般事件。
    from domain.lifecycle.executor import set_wake_executor

    set_wake_executor(service_id)

    # 敲门钩子（2026-11-09 子代理回执快路）：worker 是非 owner 执行体——
    # 它替 owner 落账的事件（report/message）不能就地起 owner 的 wake，但
    # 要能"敲门"通知 owner 实例进程尽快巡队列。本进程没有 supervisor，经
    # master 的 HTTP knock 端点中转（端口由 supervisor spawn 时注入 env，
    # 子代理 worker 自 service worker 继承）。通知有损安全：失败静默，
    # owner 的 cron tick 兜底。
    from domain.lifecycle.executor import register_knock_hook

    def _knock_via_master(instance_id: str) -> bool:
        port = (os.environ.get("DIGITAL_LIFE_GATEWAY_PORT") or "").strip()
        if not port:
            return False
        try:
            import urllib.request

            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/system/instances/{instance_id}/knock",
                method="POST",
                data=b"{}",
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                return json.loads(resp.read().decode()).get("ok") is True
        except Exception as exc:  # noqa: BLE001 —— 有损通知，失败走 cron 兜底
            logger.debug("KNOCK_VIA_MASTER failed for %s: %s", instance_id[:8], exc)
            return False

    register_knock_hook(_knock_via_master)
    evt_token = None
    try:
        # 业务扩展（事件类型/工具/闸等）必须在本进程激活——master 靠组合根
        # 访问器惰性加载，worker 直连调度器不经过那些访问器；不加载则
        # todo_assigned/project_stall 等业务事件在注册表缺失，wake 全部
        # 误落 birth 兜底（2026-10-08 实测"任务解锁唤醒显示第一次醒来"）。
        from infrastructure.extension import load_extensions

        load_extensions()

        from domain.lifecycle.events import (
            pop_due_events,
            reset_instance_context,
            reset_wake_suppressed,
            set_instance_context,
            set_wake_suppressed,
        )

        evt_token = set_instance_context(service_id)

        from domain.lifecycle.affairs.runtime import init_db

        init_db()

        from domain.orchestration.lifecycle_orchestration.bootstrap.runtime import (
            ensure_life_affair,
        )

        # 引导期抑制进程内叫醒：首次运行建 life affair 会产生 birth 事件，
        # worker 自己就是唯一的叫醒者，不需要（也不该）再起后台 wake 线程。
        sup_token = set_wake_suppressed(True)
        try:
            affair_id = ensure_life_affair(skip_birth=True)
        finally:
            reset_wake_suppressed(sup_token)

        due = pop_due_events(limit=50, fresh_only=True)   # 只取从未 wake 过的；库存走注入
        if not due:
            logger.info(
                "SERVICE_WORKER_EXIT service_id=%s reason=no_due_events", service_id
            )
            return 0

        from domain.lifecycle.scheduler import wake_digital_life
        from domain.lifecycle.wakeup_policy import choose_reason

        reason = choose_reason(due)
        logger.info(
            "SERVICE_WORKER_WAKE service_id=%s reason=%s events=%d",
            service_id, reason, len(due),
        )
        result = wake_digital_life(affair_id, reason=reason, pending_events=due)
        ok = not (isinstance(result, dict) and result.get("error"))
        logger.info(
            "SERVICE_WORKER_EXIT service_id=%s reason=done ok=%s", service_id, ok
        )
        return 0 if ok else 1
    except Exception:
        logger.exception(
            "SERVICE_WORKER_EXIT service_id=%s reason=crashed", service_id
        )
        return 1
    finally:
        if evt_token is not None:
            from domain.lifecycle.events import reset_instance_context

            reset_instance_context(evt_token)
        reset_current_instance_id(cfg_token)
        services_registry.release_lease(service_id, holder)
