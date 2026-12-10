"""ObjC 自动释放池：长活线程里每轮用一个，pyobjc 的对象才不会越积越多。

12-10 事故（同事机 80GB）：监听线程按 0.5 秒一轮调感知，界面树关着时每轮
截图+识别（CGImage、Vision 请求）。pyobjc 只有在主线程才自带释放池，工作线程
不建的话这些对象全部压到线程结束时才放——线程永不结束，footprint 一路涨
（本机复现：服务 10 分钟 footprint 从 ~70MB 到 ~2.9GB，RSS 却看不出）。
用法：每轮工作包一层 `with autorelease():`。非 macOS（跑测试）直接透传。
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator


@contextmanager
def autorelease() -> Iterator[None]:
    try:
        import objc
    except ImportError:
        yield
        return
    with objc.autorelease_pool():
        yield
