"""错误类型。每个都带一个稳定的 code，上层把它变成结构化的结果，不靠匹配文字。"""

from __future__ import annotations

from typing import Any


class OperatorError(Exception):
    """所有可预期的失败的基类。detail 里放给调用方看的结构化补充。"""

    code = "error"

    def __init__(self, message: str, *, code: str | None = None, detail: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code
        self.detail: dict[str, Any] = dict(detail or {})

    def to_dict(self) -> dict[str, Any]:
        return {"ok": False, "code": self.code, "error": str(self), **({"detail": self.detail} if self.detail else {})}


class Stopped(OperatorError):
    """急停令牌在：所有会动微信的操作都不做，只读的照常。"""

    code = "stopped"


class NotAllowed(OperatorError):
    """这个会话不在允许范围内。"""

    code = "not_allowed"


class NeedsConfirmation(OperatorError):
    """这个会话在白名单外，要人先放行。"""

    code = "needs_confirmation"


class QuotaExceeded(OperatorError):
    code = "quota_exceeded"


class Busy(OperatorError):
    """另一个进程正占着微信（常驻服务在跑，或者别的命令在执行）。"""

    code = "busy"


class HostUnavailable(OperatorError):
    """微信没运行、没开窗口、屏幕锁着，或者没有辅助功能和录屏权限。"""

    code = "host_unavailable"


class WrongChat(OperatorError):
    """要写入时，当前打开的不是指定的会话。"""

    code = "wrong_chat"


class DraftConflict(OperatorError):
    """输入框里有用户自己的草稿，不覆盖。"""

    code = "draft_conflict"


class ChatBlocked(OperatorError):
    """微信内嵌面板（视频号/小程序半屏，非 OS 窗）盖住聊天侧右半，发送与核验都不可信。"""

    code = "chat_blocked"


class ChatChanged(OperatorError):
    """发送途中当前会话被切走。立刻停手不按发送键；落进别人输入框的字，能对上的清掉，混了别人草稿的不动。"""

    code = "chat_changed"


class VerificationFailed(OperatorError):
    """动作做了，但没观察到预期的结果。state 为 unknown 时不要盲目重试。"""

    code = "verification_failed"

    def __init__(self, message: str, *, state: str = "failed", detail: dict[str, Any] | None = None) -> None:
        super().__init__(message, detail={"state": state, **(detail or {})})


class SwitchFailed(OperatorError):
    """没能切到指定的会话。"""

    code = "switch_failed"


class Unsupported(OperatorError):
    """这台机器或这个应用不支持这个操作。"""

    code = "unsupported"
