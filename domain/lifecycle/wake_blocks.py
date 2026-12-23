"""唤醒前缀带的取料块（2026-12-23 zhp「很多查询可以并行去查，查完一起组装」）。

前缀带的每一块都是**只读取料**（读文件、查库、跑业务 provider），彼此没有依赖；
原来的写法是登记一块当场算一块（`scheduler._pre()`），总耗时=各块相加。
这里把「取什么」和「怎么取」分开：

  - `BLOCKS`：声明表，**列表顺序就是最终注入顺序**（前缀缓存的稳定性靠它，
    不靠执行顺序——这也是这段以前串行写的唯一真实约束）；
  - `run_blocks()`：并行扇出、逐块计时、逐块兜底，返回按声明顺序排好的结果。

线程细节：每块提交时各拷一份 contextvars（实例身份、会话 id 都在里面）——
不带上下文的话，线程里解析出来的是环境变量/默认实例，查的是别人家的库。
写法与 `domain/memory/memory/recall/unified/facade.py::_submit_with_context` 一致。

失败语义与老的 `_pre()` 完全一致：单块抛异常只记一条 debug、丢自己，其余照旧。
"""
from __future__ import annotations

import contextvars
import logging
import time
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import Any, Callable

logger = logging.getLogger(__name__)

# 前缀带的最长等待：取料是本地读，正常几十~几百毫秒；超过这个数就是有块出问题了，
# 缺的那块空着走（老语义：取不到就不注入），但整轮唤醒不陪等。
BLOCKS_WAIT_S = 3.0
_MAX_WORKERS = 8


@dataclass
class Block:
    """一块取料：tag=注入用的 sys_tool 名（空=只取料、不注入）。

    `note`：账上用的名字（tag 为空时用它，比如经历流那种「取完料给后面拼」的块）。
    `needs`：依赖的块名（声明顺序由调用方保证；这里只做记录，不参与调度）。
    """

    render: Callable[["BlockContext"], Any]
    tag: str = ""
    needs: tuple[str, ...] = ()
    note: str = ""

    def __hash__(self) -> int:      # dataclass 带 render 不可哈希，按 tag/note 认
        return hash((self.tag, self.note))


@dataclass
class BlockContext:
    """取料时能拿到的输入（全部只读）。"""

    instance_id: str = ""
    session_id: str = ""
    reason: str = ""
    session_db: Any = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class BlockResult:
    tag: str
    body: Any
    ms: float
    ok: bool = True
    note: str = ""


def _key(b: Block) -> str:
    """块在结果表里的键：tag 优先，没 tag 用 note（经历流这类只取料的块）。"""
    return b.tag or b.note or "(untagged)"


def run_blocks(blocks: list[Block], ctx: BlockContext, *,
               wait_s: float = BLOCKS_WAIT_S,
               ledger: Any = None) -> list[BlockResult]:
    """并行取料，返回**按 blocks 顺序**排好的结果（空块也算，body="" ）。

    `ledger`：可选的 wake_legs.WakeLegs；给了就把每块耗时记成 block 读数。
    """
    if not blocks:
        return []
    if len(blocks) == 1:
        return [_render_one(blocks[0], ctx, ledger)]

    results: dict[str, BlockResult] = {}
    pool = ThreadPoolExecutor(max_workers=min(len(blocks), _MAX_WORKERS),
                              thread_name_prefix="wake-block")
    try:
        futures = {}
        for b in blocks:
            # 每块各拷一份上下文：同一个 Context 不能被两个线程同时 run
            futures[_key(b)] = pool.submit(contextvars.copy_context().run,
                                           _render_one, b, ctx, ledger)
        done, pending = wait(futures.values(), timeout=wait_s)
        for b in blocks:
            fut = futures[_key(b)]
            if fut in done:
                try:
                    results[_key(b)] = fut.result()
                except Exception as exc:      # _render_one 自己兜底了，这里再兜一层
                    logger.debug("wake block %s failed: %s", _key(b), exc)
                    results[_key(b)] = BlockResult(b.tag, "", 0.0, ok=False, note=b.note)
            else:
                fut.cancel()
                logger.warning("wake block %s exceeded %.1fs — skipped", _key(b), wait_s)
                results[_key(b)] = BlockResult(b.tag, "", wait_s * 1000.0, ok=False,
                                               note=b.note)
    finally:
        # 不等掉队的块：它们的读是只读的，后台自己跑完丢结果即可
        pool.shutdown(wait=False, cancel_futures=True)
    return [results[_key(b)] for b in blocks]


def _render_one(b: Block, ctx: BlockContext, ledger: Any) -> BlockResult:
    t0 = time.perf_counter()
    body: Any = ""
    ok = True
    try:
        body = b.render(ctx)
        if body is None:
            body = ""
        elif isinstance(body, str):
            body = body.strip()          # 注入块按文本拼，两头空白不要
        # 非 str（经历流 dict / 扩展 provider 的 list）原样带出，由调用方拼
    except Exception as exc:
        ok = False
        body = ""
        logger.debug("wake block %s render failed: %s", _key(b), exc)
    ms = (time.perf_counter() - t0) * 1000.0
    if ledger is not None:
        try:
            ledger.block(_key(b), ms)
        except Exception:
            pass
    return BlockResult(b.tag, body, ms, ok, note=b.note)


def blocks_from_specs(specs: list[tuple[str, Callable[[], str]]]) -> list[Block]:
    """把老的 `(tag, 无参 render)` 形状转成 Block 表（取料不需要 ctx 的块用）。

    顺序原样保留——声明顺序就是注入顺序。
    """
    return [Block(tag=tag, render=lambda _ctx, fn=fn: fn()) for tag, fn in specs]
