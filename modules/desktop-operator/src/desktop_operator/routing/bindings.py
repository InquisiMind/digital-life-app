"""订阅绑定：哪个会话的消息投给哪个 agent 的哪个 session。

绑定表在状态目录的 bindings.json 里（0600），人用 `deskop bind` 维护。会话名一律全匹配
（12-10 王超错发一字的教训：不做模糊、不做前缀）。一个会话可以绑多个 agent（各收一份），
不同 agent 绑不同会话，互不干扰。

这里只管「消息该投给谁」，不管「能不能发」：发消息仍然要过发送名单和放行，
绑定不会悄悄扩大发送权限。
"""

from __future__ import annotations

import json
import os
import re
import secrets
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from desktop_operator.errors import OperatorError

MODES = ("sync", "async", "")
"""投递完等不等发送结果：sync 等在队列里发完再回；async 立刻回「排队中」；空 = 跟 agent 的默认走。"""


@dataclass(frozen=True)
class Binding:
    chat: str
    agent: str
    session: str = ""
    account: str = ""
    mode: str = ""
    id: str = ""
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _clean(value: Any) -> str:
    return str(value or "").strip()


class BindingStore:
    """bindings.json 的读写和匹配。文件坏了就当没有绑定——绝不因为绑定表读不通而拒绝投递或乱投。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._items: list[Binding] = self._load()

    # ---- 读 ----------------------------------------------------------------------------------

    def _load(self) -> list[Binding]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if not isinstance(data, dict):
            return []
        items = []
        for record in data.get("bindings") or []:
            if not isinstance(record, dict):
                continue
            chat, agent = _clean(record.get("chat")), _clean(record.get("agent"))
            if not chat or not agent:
                continue
            mode = _clean(record.get("mode")).lower()
            items.append(Binding(chat=chat, agent=agent, session=_clean(record.get("session")),
                                 account=_clean(record.get("account")), mode=mode if mode in MODES else "",
                                 id=_clean(record.get("id")) or _new_id(), note=_clean(record.get("note"))))
        return items

    def _save(self) -> None:
        payload = {"bindings": [item.to_dict() for item in self._items]}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)

    def all(self) -> list[Binding]:
        return list(self._items)

    def chats(self) -> list[str]:
        seen: list[str] = []
        for item in self._items:
            if item.chat not in seen:
                seen.append(item.chat)
        return seen

    def has(self, chat: str | None) -> bool:
        name = _clean(chat)
        return bool(name) and any(item.chat == name for item in self._items)

    def targets_for(self, chat: str | None) -> list[Binding]:
        name = _clean(chat)
        if not name:
            return []
        return [item for item in self._items if item.chat == name]

    # ---- 写（人） -----------------------------------------------------------------------------

    def add(self, *, chat: str, agent: str, session: str = "", account: str = "", mode: str = "",
            note: str = "") -> Binding:
        name, who = _clean(chat), _clean(agent)
        if not name:
            raise OperatorError("要绑定一个会话：chat 不能空", code="bad_params")
        if not who or not re.fullmatch(r"[A-Za-z0-9._:-]{1,64}", who):
            raise OperatorError("agent 只能是字母数字和 . _ : -，1 到 64 位", code="bad_params")
        mode = _clean(mode).lower()
        if mode not in MODES:
            raise OperatorError("mode 只能是 sync 或 async", code="bad_params")
        for item in self._items:
            if item.chat == name and item.agent == who and item.session == _clean(session):
                raise OperatorError(f"「{name}」已经绑给 {who}" + (f"（session {session}）" if session else ""), code="already_bound",
                                    detail={"id": item.id})
        binding = Binding(chat=name, agent=who, session=_clean(session), account=_clean(account), mode=mode, id=_new_id(),
                          note=_clean(note))
        self._items.append(binding)
        self._save()
        return binding

    def remove(self, ref: str) -> list[Binding]:
        """按绑定编号删一条；给的不是编号就按会话名删这个会话的全部绑定。返回删掉的。"""
        value = _clean(ref)
        if not value:
            raise OperatorError("要指定删哪一条：绑定编号，或会话名", code="bad_params")
        by_id = [item for item in self._items if item.id == value]
        gone = by_id or [item for item in self._items if item.chat == value]
        if not gone:
            raise OperatorError(f"没有 {value} 这条绑定", code="not_found")
        self._items = [item for item in self._items if item not in gone]
        self._save()
        return gone


def _new_id() -> str:
    return "b" + secrets.token_hex(4)


def binding_payload(binding: Binding) -> dict[str, str]:
    """投递时附在事件上的占位符：收件方靠它知道「这条投给谁」。"""
    return {"agent_id": binding.agent, "session_id": binding.session, "account": binding.account}
