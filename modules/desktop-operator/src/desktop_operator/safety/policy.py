"""安全策略。所有"该不该做"的判断都在这一层，流程代码只管"怎么做"。

两把锁：调用方那边的确认（比如 digital-life 对没登记的工具逐次确认），和这里的内容约束——
哪个会话允许发、发多快、急停令牌在不在、同一个请求会不会发两遍。
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from desktop_operator.config import AppsPolicy, EventPolicy, SendPolicy
from desktop_operator.errors import NeedsConfirmation, NotAllowed, QuotaExceeded

ALLOW = "allow"
CONFIRM = "confirm"
DENY = "deny"


def same_chat(a: str | None, b: str | None) -> bool:
    return a is not None and b is not None and a.strip() == b.strip()


@dataclass
class ChatPolicy:
    """会话级白名单。allowlist 来自配置；granted 是本次运行里由人临时放行的（`deskop allow`）。"""

    send: SendPolicy
    events: EventPolicy
    granted: set[str] = field(default_factory=set)

    def decide(self, chat: str) -> str:
        name = (chat or "").strip()
        if not name:
            return DENY
        if any(same_chat(name, item) for item in (*self.send.allowlist, *self.granted)):
            return ALLOW
        if self.send.mode == "assist":
            return CONFIRM
        return DENY

    def check_send(self, chat: str) -> None:
        decision = self.decide(chat)
        if decision == ALLOW:
            return
        masked = mask(chat)
        if decision == CONFIRM:
            raise NeedsConfirmation(f"这个会话不在发送白名单里，要人先放行（deskop allow {masked} 或把名字写进配置）",
                                    detail={"chat": masked, "how": "allow"})
        raise NotAllowed("这个会话不在发送白名单里", detail={"chat": masked})

    def decide_read(self, chat: str) -> str:
        """读一个会话：发送白名单或事件白名单里有它就行。"""
        name = (chat or "").strip()
        if not name:
            return DENY
        if any(same_chat(name, item) for item in (*self.send.allowlist, *self.events.allowlist, *self.granted)):
            return ALLOW
        return CONFIRM if self.send.mode == "assist" else DENY

    def check_read(self, chat: str) -> None:
        decision = self.decide_read(chat)
        if decision == ALLOW:
            return
        masked = mask(chat)
        if decision == CONFIRM:
            raise NeedsConfirmation("读这个会话要先放行：它不在白名单里", detail={"chat": masked, "how": "allow"})
        raise NotAllowed("这个会话不在白名单里，不读", detail={"chat": masked})

    def allows_events(self, chat: str) -> bool:
        return any(same_chat(chat, item) for item in self.events.allowlist)

    def grant(self, chat: str) -> None:
        self.granted.add((chat or "").strip())

    def revoke(self, chat: str) -> None:
        self.granted.discard((chat or "").strip())


@dataclass
class AppPolicy:
    """微信之外的应用的口子。名单里写名字或 bundle id，对上哪个都算。"""

    apps: AppsPolicy
    granted: set[str] = field(default_factory=set)

    def decide(self, identities: Iterable[str], *, menu: bool = False) -> str:
        """启动、退出：名单里的放行。按菜单项：还得 apps.menu 为真。其余都要人点头。"""
        names = {n.strip() for n in identities if n and n.strip()}
        listed = bool(names & {*self.apps.allowlist, *self.granted})
        if listed and (not menu or self.apps.menu):
            return ALLOW
        return CONFIRM

    def check(self, identities: Iterable[str], *, menu: bool = False, action: str = "操作") -> None:
        identities = tuple(n for n in identities if n)
        if self.decide(identities, menu=menu) == ALLOW:
            return
        shown = sorted(set(identities))
        if self.decide(identities) == ALLOW:  # 名单里有，只是"按菜单项"这把锁没开
            raise NeedsConfirmation(f"{action}这个应用要按菜单项，默认得人来：配置里 apps.menu 为真后名单里的应用才可以",
                                    detail={"app": shown, "how": "apps.menu"})
        raise NeedsConfirmation(f"{action}这个应用不在名单里，要人先放行（deskop allow-app <应用>，或写进配置的 apps.allowlist）",
                                detail={"app": shown, "how": "allow-app"})


class Quota:
    """发送节奏：每会话最小间隔，加每分钟、每小时、每天的滑动窗口上限。"""

    def __init__(self, policy: SendPolicy, *, clock: Callable[[], float] = time.time) -> None:
        self.policy = policy
        self._clock = clock
        self._sends: list[float] = []
        self._last_by_chat: dict[str, float] = {}

    def check(self, chat: str, now: float | None = None) -> None:
        now = self._clock() if now is None else now
        last = self._last_by_chat.get(chat)
        if last is not None and now - last < self.policy.per_chat_min_interval_s:
            raise QuotaExceeded(f"这个会话发得太快，间隔不到 {self.policy.per_chat_min_interval_s:g} 秒",
                                detail={"window": "per_chat", "retry_after_s": round(self.policy.per_chat_min_interval_s - (now - last), 1)})
        for name, limit, seconds in (("minute", self.policy.per_minute, 60), ("hour", self.policy.per_hour, 3600), ("day", self.policy.per_day, 86400)):
            used = sum(1 for ts in self._sends if now - ts < seconds)
            if used >= limit:
                raise QuotaExceeded(f"发送太频繁：每{name}最多 {limit} 条", detail={"window": name, "limit": limit, "used": used})

    def acquire(self, chat: str) -> None:
        now = self._clock()
        self.check(chat, now)
        self._sends.append(now)
        self._last_by_chat[chat] = now

    def restore(self, stamps: list[float], last_by_chat: dict[str, float] | None = None) -> None:
        """从发送记录里恢复计数（常驻服务重启后配额不该清零）。"""
        cutoff = self._clock() - 86400
        self._sends = sorted(ts for ts in stamps if ts >= cutoff)
        self._last_by_chat = dict(last_by_chat or {})

    def snapshot(self) -> dict[str, int]:
        now = self._clock()
        return {name: sum(1 for ts in self._sends if now - ts < seconds)
                for name, seconds in (("minute", 60), ("hour", 3600), ("day", 86400))}


def mask(text: str | None) -> str:
    """掩码：只留长度和短哈希。和感知模块的 S(长度#哈希) 是同一种写法，两边的日志能对上。"""
    import hashlib

    if text is None:
        return ""
    text = str(text)
    if not text:
        return ""
    return f"S({len(text)}#{hashlib.sha1(text.encode('utf-8')).hexdigest()[:6]})"


def text_hash(text: str) -> str:
    import hashlib

    return hashlib.sha1((text or "").encode("utf-8")).hexdigest()[:12]
