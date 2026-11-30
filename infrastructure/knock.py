"""跨进程敲门：没有 supervisor 的进程经 master 的 HTTP knock 端点通知实例执行进程。

背景（004-lifecycle-single-executor 刀 1）：事件本体始终在共享队列里，"敲门"
只是让**归属实例的执行进程**尽快巡队列的加速通知——有损安全，发不通由 cron
tick 兜底。master 自己持有 supervisor（直接发 SIGUSR2）；服务 worker 与实例
进程没有 supervisor，经 ``POST /api/system/instances/{iid}/knock`` 中转。端口
由 supervisor spawn 时注入 env ``DIGITAL_LIFE_GATEWAY_PORT``（下级 worker 沿
env 继承链获得）。
"""

from __future__ import annotations

import json
import logging
import os
import urllib.request

logger = logging.getLogger(__name__)

_KNOCK_TIMEOUT_S = 3.0


def knock_via_master(instance_id: str) -> bool:
    """经 master 的 knock 端点通知 ``instance_id`` 的执行进程巡队列。

    返回 True 仅当 master 明确回 ``{"ok": true}``（信号已发给活着的进程）。
    未配置端口 / 请求失败 / master 回 ok=false 一律 False——调用方不得因此
    阻塞 emit 路径，事件留在队列等 cron tick。
    """
    port = (os.environ.get("DIGITAL_LIFE_GATEWAY_PORT") or "").strip()
    if not port or not instance_id:
        return False
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/system/instances/{instance_id}/knock",
            method="POST",
            data=b"{}",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=_KNOCK_TIMEOUT_S) as resp:
            return json.loads(resp.read().decode()).get("ok") is True
    except Exception as exc:  # noqa: BLE001 —— 有损通知，失败走 cron 兜底
        logger.debug("KNOCK_VIA_MASTER failed for %s: %s", str(instance_id)[:8], exc)
        return False


__all__ = ["knock_via_master"]
