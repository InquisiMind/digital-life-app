"""操作层自己的类型。坐标沿用感知模块的约定：全局屏幕逻辑点，左上角为原点。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from wechat_perception.types import Box, Point  # noqa: F401 - 对外转出，调用方只认这一处

__all__ = ["Box", "Point", "SendResult", "SessionSnapshot"]


@dataclass(frozen=True)
class SendResult:
    """一次发送的结果。state 三态：sent 发出并核实了；failed 确定没发出去；unknown 做了动作但核实不了，不要盲目重试。"""

    state: str
    chat: str
    text: str = ""
    client_msg_id: str = ""
    mode: str = ""
    seconds: float = 0.0
    reason: str = ""
    steps: list[str] = field(default_factory=list)
    detail: dict[str, Any] = field(default_factory=dict)
    replayed: bool = False

    def to_dict(self, *, mask: Any = None) -> dict[str, Any]:
        out = {
            "state": self.state,
            "chat": mask(self.chat) if mask else self.chat,
            "chars": len(self.text),
            "client_msg_id": self.client_msg_id,
            "mode": self.mode,
            "seconds": round(self.seconds, 2),
            "reason": self.reason,
            "steps": list(self.steps),
            "replayed": self.replayed,
            **self.detail,
        }
        return out


@dataclass(frozen=True)
class SessionSnapshot:
    """某一刻的会话列表：每行带未读数、预览、时间。"""

    rows: list[dict[str, Any]]
    total_unread: int
    visible: int
    current_chat: str | None = None
    input_value: str | None = None
    send_enabled: bool | None = None
    input_focused: bool | None = None
