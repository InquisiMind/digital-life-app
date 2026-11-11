"""回流总线客户端（004 刀 4）——实例侧发送器。

实例进程调工具（express_to_human / send_chat_message）时，经此客户端
向持有出口的模块（语音前端 / 飞书适配）投递回流信封。

连接策略：短连接（每次 connect→send→recv ACK→close）。音频旁路可选
（payload 里放文件路径，不走 socket body）。
"""
from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any

from infrastructure.bus.envelope import Envelope, make_envelope

logger = logging.getLogger("gateway.bus.client")


def _sock_path(target: str) -> Path:
    return Path("/tmp") / "digital-life-bus" / f"{target}.sock"


class BusClient:
    """回流总线发送器（实例侧）。"""

    # seq 是实例级的（不是 target 级）——一个实例可能向多个 target 发
    _seq = 0

    def __init__(self, timeout_s: float = 5.0):
        self.timeout_s = timeout_s

    @classmethod
    def next_seq(cls) -> int:
        cls._seq += 1
        return cls._seq

    async def send(self, target: str, kind: str, payload: dict | None = None) -> dict[str, Any]:
        """投递一个回流信封，等待 ACK。"""
        env = make_envelope(target, kind, payload, seq=self.next_seq())
        path = _sock_path(target)
        if not path.exists():
            return {"ok": False, "error": f"bus target {target} not listening ({path})"}
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(str(path)),
                timeout=self.timeout_s,
            )
            writer.write((env.to_json() + "\n").encode("utf-8"))
            await writer.drain()

            line = await asyncio.wait_for(reader.readline(), timeout=self.timeout_s)
            writer.close()
            import json

            return json.loads(line.decode("utf-8").strip()) if line else {"ok": False, "error": "no_ack"}
        except FileNotFoundError:
            return {"ok": False, "error": f"bus target {target} sock vanished"}
        except asyncio.TimeoutError:
            return {"ok": False, "error": f"bus target {target} ack timeout {self.timeout_s}s"}
        except Exception as exc:
            return {"ok": False, "error": f"bus send to {target} failed: {exc}"}

    def send_sync(self, target: str, kind: str, payload: dict | None = None) -> dict[str, Any]:
        """同步版 send（在线程池里跑 asyncio loop）。"""
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                # 已有 loop（如从 aiohttp handler 调用）→ 用 run_in_executor
                import concurrent.futures

                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                    future = pool.submit(asyncio.run, self.send(target, kind, payload))
                    return future.result(timeout=self.timeout_s + 2)
            return asyncio.run(self.send(target, kind, payload))
        except RuntimeError:
            return asyncio.run(self.send(target, kind, payload))
        except Exception as exc:
            return {"ok": False, "error": f"bus send_sync failed: {exc}"}
