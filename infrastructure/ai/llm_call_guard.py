"""LLM 调用的在飞看护：有人在叫，这次在飞调用就必须结束。

契约（2026-12-24 zhp 拍板「改看护职责」）：

1. **看见即立契，守到真结束。** 看护看见「清单内、模型没见过的事件在等」
   （或进程内取消），就立下「这次调用必须结束」（``PreemptGuard.abort``），
   然后守到调用真的结束才退——不是打一枪就走。
2. **掐的办法是关连接，连接建好之前够不着。** 够不着（请求刚发出、还在
   建连/握手的那几十毫秒）就等它建好再掐。等的时候不动连接池——httpcore 的
   ``pool.close()`` 会把连接从池里摘走，在「还没建好」时关了，这条在飞连接
   从此谁也找不到（2026-12-24 19:30 实弹：看护打空，请求干等到 60 秒读超时
   才重发；12-17 起同样卡法 11 次，每次整 60 秒）。
3. **发包前主人再看一眼**（``PreemptGuard.stale_before_send``）：有人在叫，
   这一包就不发了。

分工：看护只管掐连接；client 的开和关归调用的主人（2026-12-25 起主人是
``llm_transport`` 的独占借用：一次调用借一个 client，用完连接健康才还）。墙钟预算
耗尽是另一条出口（``agent._force_close_client``），与这里无关。
"""
from __future__ import annotations

import logging
import socket
import threading
import time
from typing import Any, Callable

import httpx

from domain.lifecycle.session_events import (
    register_arrival_event,
    unregister_arrival_event,
)

logger = logging.getLogger(__name__)

_IDLE_POLL_S = 0.2        # 没人叫时的兜底轮询（到达门铃即醒，轮询只管丢铃）
_RETRY_POLL_S = 0.02      # 打空后等连接建好的重试间隔
_LANDED_GRACE_S = 1.0     # 打中之后给调用多久自己收场（超了只记一笔，不再动手）


def shutdown_inflight_sockets(client: "httpx.Client | None") -> int:
    """掐断在飞连接：给 client 名下每条连接的裸 socket 做 shutdown，返回掐着了几条。

    0 = 一条都没够着——连接还没建好（httpcore 要等 TCP+TLS 都完成才把连接
    对象挂出来，在那之前 socket 藏在建连函数的局部变量里，外面摸不到），或者
    client 已经收走。

    为什么是 shutdown 不是 close：阻塞中的 recv/send 见到 shutdown 立刻抛错；
    close 只是关文件描述符，另一个线程里阻塞着的读不一定醒，描述符编号还
    可能被别的 socket 复用。沿私有链摸（httpcore 1.0.9 实测：
    ``client._transport._pool._connections[*]._connection._network_stream._sock``），
    任一环节缺失/版本漂移都按「没够着」算。本函数可能跑在 Timer / 看护线程
    里，与请求完成有竞窗（后到打在已退出的 client 上是 no-op），绝不能让
    异常逃出去。
    """
    landed = 0
    try:
        pool = client._transport._pool  # type: ignore[union-attr]
        connections = list(getattr(pool, "_connections", None) or [])
    except Exception:
        return landed
    for conn in connections:
        try:
            sock = conn._connection._network_stream._sock
            sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            continue
        landed += 1
    return landed


class PreemptGuard:
    """一次模型调用的看护。

    主人（发请求的线程）这样用::

        guard = PreemptGuard(instance_id=..., cancelled=..., has_new_event=...)
        guard.start(client)            # 看护线程起跑
        if guard.stale_before_send():  # 发包前最后一眼
            raise ChatCancelled(...)
        ...发请求...
        guard.finish()                 # finally 里：调用结束了，看护随之退出

    ``cancelled``：进程内取消信号有没有亮（``Event.is_set``）。
    ``has_new_event``：队列里有没有清单内、模型没见过的事件在等（真值 = 有）。
    两者都是每次现问——门铃只管「尽快看」，事实由它们定，丢铃最多退回一个
    轮询周期。
    """

    def __init__(
        self,
        *,
        instance_id: str | None,
        cancelled: Callable[[], bool],
        has_new_event: Callable[[], Any],
    ) -> None:
        self._instance_id = instance_id
        self._cancelled = cancelled
        self._has_new_event = has_new_event
        self._bell = threading.Event()
        self._done = threading.Event()
        # 「这次调用必须结束」。看护立契后置位；主人在发包前和网络异常分支看它。
        self.abort = False
        self._thread: threading.Thread | None = None

    def start(self, client: "httpx.Client") -> None:
        """起看护线程（守护线程；调用结束由主人 ``finish`` 收口，不杀线程）。"""
        self._thread = threading.Thread(
            target=self._run, args=(client,), daemon=True, name="llm-preempt-guard",
        )
        self._thread.start()

    def finish(self) -> None:
        """主人收尾：调用已结束（正常返回或抛错都算），看护随之退出。"""
        self._done.set()

    def join(self, timeout: float | None = None) -> None:
        """等看护线程退出（测试与收尾用；主人发请求的路上不要调）。"""
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)

    def stale_before_send(self) -> bool:
        """发包前最后一眼：有人在叫（看护已立契 / 进程内取消 / 队列里有没读的
        事件）→ 这次调用不该再发。返回 True 时已立契。

        发请求前的拼装要零点几秒，那段时间里到的事件不在这包里；看护线程
        可能还没轮到看，所以主人在这儿自己看一眼，不发明知已经过期的请求。
        """
        if self._done.is_set():
            return False
        if not (self.abort or self._cancelled() or self._has_new_event()):
            return False
        self.abort = True
        return True

    # ── 看护线程 ────────────────────────────────────────────────────────────

    def _run(self, client: "httpx.Client") -> None:
        try:
            if not self._watch():
                return
            self._enforce(client)
        except Exception:
            # 看护是旁路：自己出了错不能拖累在飞调用，但要留痕——此刻在飞
            # 调用没人掐，只能等它自己的超时。
            logger.warning("LLM preempt guard failed", exc_info=True)

    def _watch(self) -> bool:
        """守着有没有人在叫。True = 该立契了；False = 调用已正常结束。"""
        register_arrival_event(self._instance_id, self._bell)
        try:
            while True:
                self._bell.clear()
                if self._cancelled():
                    return True
                if self._done.is_set():
                    return False
                if self._has_new_event():
                    return True
                self._bell.wait(_IDLE_POLL_S)
        finally:
            unregister_arrival_event(self._instance_id, self._bell)

    def _enforce(self, client: "httpx.Client") -> None:
        """立契并守到调用结束：够不着连接就等它建好接着掐，不关连接池。"""
        self.abort = True
        if self._done.is_set():
            return
        began = time.monotonic()
        landed = shutdown_inflight_sockets(client) > 0
        missed = not landed
        while not landed:
            # 打空：连接还没建好（或调用已经自己结束）。等一拍再看，不动 client。
            if self._done.wait(_RETRY_POLL_S):
                break
            landed = shutdown_inflight_sockets(client) > 0
        ended_ms = int((time.monotonic() - began) * 1000)
        if missed:
            # 打空是少见事（事件恰落在请求刚起跑的几十毫秒里），留一笔事实：
            # 等了多久才够着，或者调用是不是自己先结束了。
            logger.info(
                "LLM preempt guard: first shot missed (connection not ready), %s %d ms",
                "landed after" if landed else "call ended first after",
                ended_ms,
            )
        if not landed:
            return
        # 着了：阻塞中的读/写立刻抛错，主人走网络异常分支。给调用一点时间
        # 自己收场，没收场只记一笔——看护不再动手（再关 client 就又回到
        # 「把在飞连接摘走」的老问题）。
        if not self._done.wait(_LANDED_GRACE_S):
            logger.warning(
                "LLM preempt guard: shot landed but the call is still alive after %d ms",
                int(_LANDED_GRACE_S * 1000),
            )


__all__ = ["PreemptGuard", "shutdown_inflight_sockets"]
