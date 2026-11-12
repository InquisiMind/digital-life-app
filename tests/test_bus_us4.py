# -*- coding: utf-8 -*-
"""US4 回流总线测试（004 刀 4，T017）。

验证：信封构造/解析、BusServer 监听+handler+ACK、BusClient 发送+seq 对账、
旧 seq 不重执行（绝不重推铁律）。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="bus 走 AF_UNIX（open_unix_connection）——Windows 等价（命名管道）v0.2 接线",
)


BUS_DIR = Path("/tmp") / "digital-life-bus"


@pytest.fixture(autouse=True)
def _bus_dir():
    """每个测试前清空总线 sock 目录（生产路径 /tmp/digital-life-bus/）。"""
    BUS_DIR.mkdir(parents=True, exist_ok=True)
    for f in BUS_DIR.glob("*.sock"):
        f.unlink(missing_ok=True)
    yield
    for f in BUS_DIR.glob("*.sock"):
        f.unlink(missing_ok=True)


class TestEnvelope:
    def test_roundtrip(self):
        from infrastructure.bus.envelope import make_envelope, parse_envelope

        env = make_envelope("voice", "speak", {"text": "你好"}, seq=42)
        raw = env.to_json()
        back = parse_envelope(raw)
        assert back.target == "voice"
        assert back.kind == "speak"
        assert back.payload == {"text": "你好"}
        assert back.seq == 42

    def test_default_payload(self):
        from infrastructure.bus.envelope import make_envelope

        env = make_envelope("feishu", "send")
        assert env.payload == {}
        assert env.seq == 0


class TestBusRoundtrip:
    def test_send_and_receive(self):
        """客户端发信封 → 服务端 handler 收到 → ACK 回。"""
        from infrastructure.bus.server import BusServer
        from infrastructure.bus.client import BusClient

        received: list = []

        def handler(env):
            received.append(env)
            return {"echo": env.payload.get("text", "")}

        async def _run():
            server = BusServer("test-target", handler)
            ok = await server.start()
            assert ok

            client = BusClient(timeout_s=3.0)
            ack = await client.send("test-target", "speak", {"text": "hello"})
            assert ack["ok"] is True
            assert ack["echo"] == "hello"
            assert len(received) == 1
            assert received[0].kind == "speak"
            await server.stop()

        asyncio.run(_run())

    def test_seq_monotonic_no_reexecute(self):
        """旧 seq 不重执行（绝不重推铁律）。"""
        from infrastructure.bus.server import BusServer
        from infrastructure.bus.client import BusClient

        executed: list[int] = []

        def handler(env):
            executed.append(env.seq)
            return {}

        async def _run():
            server = BusServer("seq-test", handler)
            await server.start()

            # 手动发旧 seq（模拟重投）
            client = BusClient(timeout_s=3.0)
            # 先发 seq=1,2,3
            for i in range(1, 4):
                from infrastructure.bus.envelope import make_envelope

                reader, writer = await asyncio.open_unix_connection(
                    str(BUS_DIR / "seq-test.sock"))
                env = make_envelope("seq-test", "test", {}, seq=i)
                writer.write((env.to_json() + "\n").encode())
                await writer.drain()
                await reader.readline()
                writer.close()

            assert executed == [1, 2, 3]

            # 重投 seq=2 → server._last_seq=3 → 2<=3 → stale ACK 不执行
            reader, writer = await asyncio.open_unix_connection(
                str(BUS_DIR / "seq-test.sock"))
            env = make_envelope("seq-test", "test", {}, seq=2)
            writer.write((env.to_json() + "\n").encode())
            await writer.drain()
            ack_line = await reader.readline()
            writer.close()

            ack = json.loads(ack_line.decode())
            assert ack["ok"] is True
            assert ack.get("stale") is True
            assert executed == [1, 2, 3]  # 没重执行
            await server.stop()

        asyncio.run(_run())

    def test_client_error_when_not_listening(self):
        """目标未监听 → 明确报错。"""
        from infrastructure.bus.client import BusClient

        async def _run():
            client = BusClient(timeout_s=1.0)
            ack = await client.send("nonexistent", "test", {})
            assert ack["ok"] is False
            assert "not listening" in ack["error"]

        asyncio.run(_run())

    def test_handler_exception_returns_error_ack(self):
        """handler 抛异常 → ACK 带 error，不崩服务端。"""
        from infrastructure.bus.server import BusServer
        from infrastructure.bus.client import BusClient

        def bad_handler(env):
            raise RuntimeError("handler boom")

        async def _run():
            server = BusServer("err-test", bad_handler)
            await server.start()
            client = BusClient(timeout_s=2.0)
            ack = await client.send("err-test", "test", {})
            assert ack["ok"] is False
            assert "handler boom" in ack["error"]
            await server.stop()

        asyncio.run(_run())


class TestBusClientSeq:
    def test_seq_increments(self):
        from infrastructure.bus.client import BusClient

        s1 = BusClient.next_seq()
        s2 = BusClient.next_seq()
        assert s2 > s1
