"""回流总线服务端（004 刀 4）——模块侧监听器。

每个持有出口的模块（语音前端 / 飞书适配）启动一个 BusServer 监听
var/run/bus/<target>.sock，收到信封后调 handler 回调。

handler 签名：(envelope: Envelope) -> dict（返回值作为 ACK 回给客户端）。
"""
from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import Any, Callable

from infrastructure.bus.envelope import Envelope, parse_envelope

logger = logging.getLogger("gateway.bus.server")


def _sock_path(target: str) -> Path:
    # AF_UNIX path max ~104 chars（macOS）——项目路径可能超长，用 /tmp 短路径
    d = Path("/tmp") / "digital-life-bus"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{target}.sock"


class BusServer:
    """一个模块的回流总线监听器（unix socket）。"""

    def __init__(self, target: str, handler: Callable[[Envelope], dict]):
        self.target = target
        self.handler = handler
        self._server: asyncio.AbstractServer | None = None
        self._last_seq = 0

    async def start(self) -> bool:
        """开始监听。sock 已被占时先清理（旧进程残留）。"""
        path = _sock_path(self.target)
        if path.exists():
            path.unlink()  # 旧 sock 清理

        async def _on_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            await self._handle_conn(reader, writer)

        try:
            self._server = await asyncio.start_unix_server(_on_conn, path=str(path))
            logger.info("BusServer %s listening on %s", self.target, path)
            return True
        except Exception as exc:
            logger.error("BusServer %s failed to start: %s", self.target, exc)
            return False

    async def stop(self) -> None:
        if self._server:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        _sock_path(self.target).unlink(missing_ok=True)
        logger.info("BusServer %s stopped", self.target)

    async def _handle_conn(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """单连接处理：收 JSON 信封 → handler → 回 ACK。

        短连接模式（客户端一次连接发一条收一条 ACK 后断开）。服务端
        write ACK → drain → close + wait_closed 确保数据送达（最小回声
        实测的可靠时序）。
        """
        try:
            line = await reader.readline()
            if not line:
                return
            try:
                env = parse_envelope(line.decode("utf-8").strip())
            except Exception:
                writer.write(b'{"ok":false,"error":"bad_envelope"}\n')
                await writer.drain()
                writer.close()
                await writer.wait_closed()
                return

            # seq 对账：同 target 单调递增；旧 seq 是重投 → 直接 ACK 不执行
            if env.seq <= self._last_seq:
                logger.debug("BusServer %s: stale seq=%d (last=%d), ack without exec",
                             self.target, env.seq, self._last_seq)
                writer.write(b'{"ok":true,"stale":true}\n')
                await writer.drain()
                writer.close()
                await writer.wait_closed()
                return

            self._last_seq = env.seq
            try:
                result = self.handler(env)
                if asyncio.iscoroutine(result):
                    result = await result
                ack = {"ok": True, **(result if isinstance(result, dict) else {})}
            except Exception as exc:
                logger.warning("BusServer %s handler error: %s", self.target, exc)
                ack = {"ok": False, "error": str(exc)[:200]}
            import json as _json

            writer.write((_json.dumps(ack, ensure_ascii=False) + "\n").encode("utf-8"))
            await writer.drain()
            writer.close()
            await writer.wait_closed()
        except Exception:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    @property
    def last_seq(self) -> int:
        return self._last_seq
