"""发消息的 agent：谁能发、能发给谁、用什么节奏。钥匙只存哈希。

agents.json 在状态目录里（0600），人用 `deskop agents` 维护。一个 agent 的 chats 是它能发的会话
（仍然要过全局发送名单/放行：这里是「额外收紧」，不是「额外放开」）。key 是调用方带来的凭证，
用途是归属、配额、路由——不是防止同机进程伪造的硬边界，这一点在 README 里写明了。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from desktop_operator.errors import NotAllowed, OperatorError

ID_RE = re.compile(r"[A-Za-z0-9._:-]{1,64}")
DEFAULT_MODES = ("sync", "async")


def hash_key(key: str) -> str:
    return hashlib.sha256(("deskop:" + key).encode("utf-8")).hexdigest()


def new_key() -> str:
    return "dk_" + secrets.token_urlsafe(24)


@dataclass(frozen=True)
class Agent:
    id: str
    key_sha256: str
    chats: tuple[str, ...] = ()
    """它允许发的会话；空 = 只能发全局名单里的（和没有 agent 时一样）。"""
    mode: str = "async"
    """默认同步还是异步。单次调用可以覆盖。"""
    per_minute: int = 0
    per_day: int = 0
    enabled: bool = True
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["chats"] = list(self.chats)
        return out

    def public(self) -> dict[str, Any]:
        out = self.to_dict()
        out.pop("key_sha256", None)
        out["key_set"] = bool(self.key_sha256)
        return out

    def allows(self, chat: str) -> bool:
        return any(chat.strip() == item.strip() for item in self.chats)


class AgentStore:
    """agents.json 的读写、发放钥匙、验证身份。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._items: dict[str, Agent] = {item.id: item for item in self._load()}

    def _load(self) -> list[Agent]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if not isinstance(data, dict):
            return []
        items = []
        for record in data.get("agents") or []:
            if not isinstance(record, dict):
                continue
            ident = str(record.get("id") or "").strip()
            if not ID_RE.fullmatch(ident):
                continue
            mode = str(record.get("mode") or "async").strip().lower()
            items.append(Agent(
                id=ident, key_sha256=str(record.get("key_sha256") or ""),
                chats=tuple(str(v).strip() for v in (record.get("chats") or []) if str(v).strip()),
                mode=mode if mode in DEFAULT_MODES else "async",
                per_minute=int(record.get("per_minute") or 0), per_day=int(record.get("per_day") or 0),
                enabled=bool(record.get("enabled", True)), note=str(record.get("note") or ""),
            ))
        return items

    def _save(self) -> None:
        payload = {"agents": [self._items[key].to_dict() for key in sorted(self._items)]}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)

    # ---- 读 ----------------------------------------------------------------------------------

    def all(self) -> list[Agent]:
        return [self._items[key] for key in sorted(self._items)]

    def get(self, ident: str | None) -> Agent | None:
        return self._items.get(str(ident or "").strip())

    def verify(self, ident: str | None, key: str | None) -> Agent:
        """调用方带来的身份对不上就抛。没给身份时返回一个空 agent（调用方维持旧行为）。"""
        ident = str(ident or "").strip()
        if not ident:
            if str(key or "").strip():
                raise OperatorError("给了 agent_key 但没给 agent：两个要一起带", code="bad_params")
            return Agent(id="", key_sha256="")
        agent = self._items.get(ident)
        if agent is None:
            raise NotAllowed("没有这个 agent", code="unknown_agent", detail={"agent": ident})
        if not agent.enabled:
            raise NotAllowed("这个 agent 被停用了", code="agent_disabled", detail={"agent": ident})
        if not key or not hmac.compare_digest(agent.key_sha256, hash_key(str(key))):
            raise NotAllowed("agent 的 key 不对", code="bad_key", detail={"agent": ident})
        return agent

    # ---- 写（人） -----------------------------------------------------------------------------

    def add(self, ident: str, *, chats: tuple[str, ...] = (), mode: str = "async", per_minute: int = 0,
            per_day: int = 0, note: str = "") -> tuple[Agent, str]:
        ident = str(ident or "").strip()
        if not ID_RE.fullmatch(ident):
            raise OperatorError("agent 只能是字母数字和 . _ : -，1 到 64 位", code="bad_params")
        if ident in self._items:
            raise OperatorError(f"agent {ident} 已经有了", code="already_exists")
        mode = (mode or "async").strip().lower()
        if mode not in DEFAULT_MODES:
            raise OperatorError("mode 只能是 sync 或 async", code="bad_params")
        key = new_key()
        agent = Agent(id=ident, key_sha256=hash_key(key), chats=tuple(str(v).strip() for v in chats if str(v).strip()),
                      mode=mode, per_minute=max(0, int(per_minute or 0)), per_day=max(0, int(per_day or 0)),
                      note=str(note or ""))
        self._items[ident] = agent
        self._save()
        return agent, key

    def rotate(self, ident: str) -> tuple[Agent, str]:
        agent = self._items.get(str(ident or "").strip())
        if agent is None:
            raise OperatorError(f"没有这个 agent：{ident}", code="not_found")
        key = new_key()
        self._items[agent.id] = Agent(id=agent.id, key_sha256=hash_key(key), chats=agent.chats, mode=agent.mode,
                                      per_minute=agent.per_minute, per_day=agent.per_day, enabled=agent.enabled,
                                      note=agent.note)
        self._save()
        return self._items[agent.id], key

    def remove(self, ident: str) -> Agent:
        agent = self._items.pop(str(ident or "").strip(), None)
        if agent is None:
            raise OperatorError(f"没有这个 agent：{ident}", code="not_found")
        self._save()
        return agent

    def set(self, ident: str, *, chats: tuple[str, ...] | None = None, mode: str | None = None,
            per_minute: int | None = None, per_day: int | None = None, enabled: bool | None = None) -> Agent:
        agent = self._items.get(str(ident or "").strip())
        if agent is None:
            raise OperatorError(f"没有这个 agent：{ident}", code="not_found")
        if mode is not None and mode not in DEFAULT_MODES:
            raise OperatorError("mode 只能是 sync 或 async", code="bad_params")
        self._items[agent.id] = Agent(
            id=agent.id, key_sha256=agent.key_sha256,
            chats=agent.chats if chats is None else tuple(str(v).strip() for v in chats if str(v).strip()),
            mode=agent.mode if mode is None else mode,
            per_minute=agent.per_minute if per_minute is None else max(0, int(per_minute)),
            per_day=agent.per_day if per_day is None else max(0, int(per_day)),
            enabled=agent.enabled if enabled is None else bool(enabled), note=agent.note)
        self._save()
        return self._items[agent.id]


__all__ = ["Agent", "AgentStore", "DEFAULT_MODES", "hash_key", "new_key"]
