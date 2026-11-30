"""模块入口：登记 → 起服务（页面 + /mcp）→ 时钟循环（5s tick）。

    cd modules/town && ../../.venv/bin/python -m town
"""

from __future__ import annotations

import argparse
import asyncio
import logging

import town.config as config
import town.world.clock as clock
from town.mcp_server import build_app, register_with_engine, service

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
logger = logging.getLogger("town.main")


async def _ticker(stop: asyncio.Event) -> None:
    """每 TICK_SECONDS 推进一次世界：跨时段则 advance；顺带错峰投递收件箱。"""
    svc = service()
    while not stop.is_set():
        try:
            svc.tick(now=clock_now())
        except Exception:  # noqa: BLE001 — tick 失败不拖垮进程，下一轮重试
            logger.exception("town tick failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=clock.TICK_SECONDS)
        except asyncio.TimeoutError:
            pass


def clock_now() -> float:
    import time

    return time.time()


def main() -> None:
    parser = argparse.ArgumentParser(description="小镇沙盒模块")
    parser.add_argument("--port", type=int, default=config.listen_port())
    parser.add_argument("--skip-register", action="store_true",
                        help="跳过向引擎登记（调试页面时用）")
    args = parser.parse_args()

    if not args.skip_register:
        register_with_engine(args.port)
        logger.info("已向引擎登记模块与 MCP server（端口 %s）", args.port)

    from town.engine.gateway import STAGGER_SECONDS

    svc = service()
    svc._deliverer().interval = STAGGER_SECONDS

    app = build_app()
    stop = asyncio.Event()

    async def _serve():
        import uvicorn

        task = asyncio.create_task(_ticker(stop))
        config_uvicorn = uvicorn.Config(app, host="127.0.0.1", port=args.port, log_level="warning")
        server = uvicorn.Server(config_uvicorn)
        try:
            await server.serve()
        finally:
            stop.set()
            task.cancel()

    logger.info("小镇沙盒启动：页面 http://127.0.0.1:%s/  · MCP /mcp", args.port)
    asyncio.run(_serve())


if __name__ == "__main__":
    main()
