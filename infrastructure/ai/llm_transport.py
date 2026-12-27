"""模型调用的连接保温：一次模型调用借一条连接，用完还给下一次调用。

为什么要有它（2026-12-25）：`_chat` 每次调用都新建 httpx.Client，每次都付
一遍 TCP + TLS 握手（真机实测 43 + 87 = 130 毫秒）。一次唤醒里常有几次模型
调用（中间夹着工具），间隔几秒到几十秒，连接其实还热着。

形状（三条规矩）：

1. **独占借用。** 调用从保温池借走一个 client（池里没有就新建），借出期间
   只有这一个调用碰它。看护（llm_call_guard.PreemptGuard）掐连接、墙钟
   看门狗（agent._force_close_client）关 client，动的都是这次调用自己借的
   那条——池里别的连接不受牵连，所以「掐连接不关连接池」的契约原样成立。
2. **健康才还。** 调用结束时，client 的连接池里还留着一条「空闲、没过期、
   对端没关」的连接才还回池里，否则关掉丢弃。判据与 httpcore 自己挑连接
   用的是同一组状态（is_idle / is_available / has_expired）。被掐断的、
   超时出错的、流没读完就走的，连接都已经不在空闲态，自然丢弃。
3. **零字节断线当场重发。** 借来的是热连接时，对端可能恰好在这一刻收走
   了它（对端的保活时间比我们短）。请求发出去了、对端还没开始回连接就断了
   （is_dead_keepalive：连接层面的失败，超时不算）——这说明请求没被处理，
   换一条新连接立刻重发一次：不退避、不计重试次数。「回了一半才断」不走
   这条路（内容可能已经出声）。

进程 fork 之后池作废（子进程手里的 socket 是父进程的），借之前按 pid 对账。
只保温真 httpx.Client（测试替身用完即关）。开关 DIGITAL_LIFE_LLM_CONN_REUSE=0
回到「每次新建」；保活时长 DIGITAL_LIFE_LLM_KEEPALIVE_S（缺省 75）。

归还时不等看护/看门狗线程退场：两者都只认「这次调用借的那个 client」，
归还发生在它们收到「调用结束」之后；就算它们慢一拍，结果也只是把一条
已经闲置的连接关掉——下一次借用按健康判据会把它丢掉，不会带病上岗。
"""
from __future__ import annotations

import logging
import os
import threading
from contextlib import contextmanager
from typing import Any, Callable, Iterator

import httpx

logger = logging.getLogger(__name__)

# 真身在这里钉死：测试会把 httpx.Client 换成替身，那时再用 httpx.Client 比
# 类型就会把替身也当成真的。
_REAL_CLIENT = httpx.Client

WARM_MAX = 2                      # 保温池最多留几个 client（一次只用一个，留余量）
DEFAULT_KEEPALIVE_S = 75.0
DEAD_KEEPALIVE_MARK = "Server disconnected without sending a response"

_lock = threading.Lock()
_warm: list = []
_pid = os.getpid()


def enabled() -> bool:
    """开关：DIGITAL_LIFE_LLM_CONN_REUSE=0（off/false/no 同义）回到每次新建。"""
    return (os.environ.get("DIGITAL_LIFE_LLM_CONN_REUSE", "1").strip().lower()
            not in ("0", "off", "false", "no"))


def keepalive_s() -> float:
    try:
        return float(os.environ.get("DIGITAL_LIFE_LLM_KEEPALIVE_S", DEFAULT_KEEPALIVE_S))
    except (TypeError, ValueError):
        return DEFAULT_KEEPALIVE_S


def limits() -> httpx.Limits:
    """一次调用只用一条连接：池里至多留一条空闲的，闲置超过保活时长作废。"""
    return httpx.Limits(max_keepalive_connections=1, keepalive_expiry=keepalive_s())


def is_dead_keepalive(exc: BaseException, *, responding: bool = False) -> bool:
    """是不是「热连接被对端收走」：连接层面的失败（超时不算），而且对端还没开始回。

    ``responding`` = 对端已经开始回（至少响应头到了）。没开始回就断 = 请求没被
    处理；回了一半才断是另一回事（内容可能已经出声），不算。
    HTTPS 下没开始回就断，不管对端是直接关、重置、还是发关闭通知，httpx 报的
    都是 DEAD_KEEPALIVE_MARK 那一句；裸 HTTP 下重置报的是 ReadError、和
    「回了一半被重置」长得一样，所以不能只看异常原文，还要看对端开始回没有。
    """
    if responding or isinstance(exc, httpx.TimeoutException):
        return False
    if isinstance(exc, httpx.NetworkError):
        return True
    return (isinstance(exc, httpx.RemoteProtocolError)
            and DEAD_KEEPALIVE_MARK in str(exc))


class Lease:
    """借出中的连接。``client`` 归这次调用独占；``reused`` = 它是上一次调用
    用过的（热连接）——只有这种情况才可能出现规矩 3 的零字节断线。"""

    __slots__ = ("client", "reused")

    def __init__(self, client: Any, reused: bool) -> None:
        self.client = client
        self.reused = reused


@contextmanager
def lease(make: Callable[[], Any]) -> Iterator[Lease]:
    """借一个 client：池里有健康的就拿热的，没有就 ``make()`` 新建；用完按规矩 2 归还。"""
    client = None
    reused = False
    try:
        if enabled():
            client = _take()
        if client is None:
            client = make()
            logger.debug("LLM conn: new")
        else:
            reused = True
            logger.info("LLM conn: warm")
        yield Lease(client, reused)
    finally:
        if client is not None:
            _give_back(client)


def reset() -> None:
    """清空保温池（测试与收尾用）。"""
    with _lock:
        stale, _warm[:] = _warm[:], []
    for c in stale:
        _discard(c)


def warm_count() -> int:
    with _lock:
        return len(_warm)


def _take():
    """从池里取一个还健康的 client；没有返回 None。"""
    with _lock:
        _reap_if_forked_locked()
        while _warm:
            client = _warm.pop()
            if _reusable(client):
                return client
            _discard(client)
    return None


def _give_back(client: Any) -> None:
    """用完归还：开关开着、是真 client、池里还留着健康空闲连接 → 还回池里；
    否则关掉丢弃。"""
    if (enabled() and type(client) is _REAL_CLIENT
            and not client.is_closed and _reusable(client)):
        with _lock:
            if len(_warm) < WARM_MAX:
                _warm.append(client)
                return
    _discard(client)


def _reusable(client: Any) -> bool:
    """client 的连接池里有没有一条「空闲、可分配、没过期（含对端已关）」的连接。"""
    try:
        connections = list(client._transport._pool._connections)
    except Exception:
        return False
    for conn in connections:
        try:
            if conn.is_idle() and conn.is_available() and not conn.has_expired():
                return True
        except Exception:
            continue
    return False


def _discard(client: Any) -> None:
    try:
        client.close()
    except Exception:
        pass


def _reap_if_forked_locked() -> None:
    """pid 变了 = 这是 fork 出来的子进程：池里的 socket 是父进程的，全丢掉重来。"""
    global _pid
    pid = os.getpid()
    if pid != _pid:
        _pid = pid
        stale, _warm[:] = _warm[:], []
        for c in stale:
            _discard(c)


__all__ = ["Lease", "lease", "limits", "enabled", "keepalive_s", "is_dead_keepalive", "reset"]
