"""真机装配。只有 macOS 上才有的东西（Quartz、ApplicationServices、真的微信）都从这一个文件进。

找微信窗口不用 NSWorkspace 的登记表：不跑 run loop 的进程里它是旧值（微信重启后还报旧的 pid）。
这里用进程表找 pid、用窗口服务器的列表找窗口，每次都是现值。
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

from wechat_perception.types import Box, WindowTarget

from desktop_operator import appops, front
from desktop_operator.apps.wechat.driver import MacBackend, MacWrites, WeChatDriver
from desktop_operator.config import Config
from desktop_operator.errors import HostUnavailable, OperatorError

WECHAT_PROCESS = "WeChat"
WECHAT_BUNDLE_ID = "com.tencent.xinWeChat"


def wechat_pid() -> int | None:
    pids = front.process_pids(WECHAT_PROCESS)
    return pids[0] if pids else None


def wechat_version() -> str:
    try:
        return appops.locate(WECHAT_BUNDLE_ID).version
    except OperatorError:
        return ""


def resolve_window(pid: int) -> WindowTarget:
    """微信的主窗口：普通层、面积最大的那个。在屏的优先。"""
    from wechat_perception.target import _screen_scale

    mine = [w for w in front.SystemFront().windows(all_windows=True)
            if w.get("pid") == pid and w.get("layer", 0) == 0 and w.get("bounds") and _area(w["bounds"]) > 100]
    if not mine:
        raise HostUnavailable("微信在运行，但找不到它的主窗口（被关掉了、最小化了，或在别的桌面空间）")
    pool = [w for w in mine if w.get("onscreen")] or mine
    best = max(pool, key=lambda w: _area(w["bounds"]))
    bounds: Box = tuple(float(v) for v in best["bounds"])  # type: ignore[assignment]
    return WindowTarget(
        pid=pid,
        bundle_id=WECHAT_BUNDLE_ID,
        app_name=str(best.get("name") or WECHAT_PROCESS),
        window_id=int(best["id"]),
        title=str(best.get("title") or ""),
        bounds=bounds,
        scale=_screen_scale(bounds),
        on_screen=bool(best.get("onscreen")),
    )


def _area(box: Any) -> float:
    return max(0.0, float(box[2]) - float(box[0])) * max(0.0, float(box[3]) - float(box[1]))


def facts() -> dict[str, Any]:
    """机器此刻的几个事实。每一项单独兜底：读不到就不报，不能因为一项把 status 拖垮。"""
    out: dict[str, Any] = {}
    try:
        from wechat_perception import target as target_module

        out["screen_locked"] = bool(target_module.screen_locked())
    except Exception:  # noqa: BLE001
        pass
    try:
        current = front.SystemFront().current()
        out["front_app"] = current.name if current is not None else None
    except Exception:  # noqa: BLE001
        pass
    try:
        import ApplicationServices as AS

        out["ax_trusted"] = bool(AS.AXIsProcessTrusted())
    except Exception:  # noqa: BLE001
        pass
    try:
        import Quartz

        out["capture_allowed"] = bool(Quartz.CGPreflightScreenCaptureAccess())
    except Exception:  # noqa: BLE001
        pass
    return out


class Host:
    """按配置装配一个真的微信流程对象。微信不在时抛 HostUnavailable。

    capture 是感知怎么截图。常驻服务必须是 helper（截图助手）：python 进程只要自己截过一次图，同一个解释器的别的进程
    （一次性的命令、宿主自己的截图工具）再截图就每次卡 30 秒（见 wechat_perception.frame._capture_lease）。做完就退的进程可以用 auto。
    """

    def __init__(self, config: Config, capture: str = "helper") -> None:
        self.config = config
        self.capture = capture

    def build_driver(self, policy: Any, quota: Any, stop: Any, send_log: Any, tracer: Any) -> WeChatDriver:
        from wechat_perception.fusion import Perceiver

        pid = wechat_pid()
        if pid is None:
            raise HostUnavailable("微信没有在运行")
        perceiver = Perceiver(target=resolve_window(pid), capture=self.capture, vlm=self._vlm())
        return WeChatDriver(
            perceiver, MacBackend(pid, foreground=self.config.foreground), MacWrites(pid),
            policy=policy, quota=quota, stop=stop, send_log=send_log, tracer=tracer,
            foreground=self.config.foreground, send_policy=self.config.send,
        )

    def _vlm(self) -> Any:
        """视觉模型：优先配置文件里的 vlm 段，其次环境变量 WX_PERCEPTION_VISION_*，都没有就是 None
        （搜索候选退回 OCR 规则兜底）。"""
        import json as _json

        from wechat_perception.vlm_provider import VLMConfig, VLMProvider

        v = self.config.vlm
        if v.base_url and v.api_key and v.model:
            options: dict = {}
            if v.options_json.strip():
                try:
                    loaded = _json.loads(v.options_json)
                    if isinstance(loaded, dict):
                        options = loaded
                except ValueError:
                    logger.warning("vlm.options_json 不是合法 JSON，忽略")
            return VLMProvider(VLMConfig(base_url=v.base_url.rstrip("/"), api_key=v.api_key, model=v.model, options=options))
        from_env = VLMConfig.from_env()
        return VLMProvider(from_env) if from_env is not None else None

    def facts(self) -> dict[str, Any]:
        from desktop_operator.idle import user_idle_seconds

        out = {"wechat_pid": wechat_pid(), "wechat_version": wechat_version(), "platform": "macOS"}
        out.update(facts())
        try:
            keyboard, mouse = user_idle_seconds()
            out["user_idle"] = keyboard is not None and mouse is not None and keyboard >= self.config.foreground.idle_keyboard_s and mouse >= self.config.foreground.idle_mouse_s
        except Exception:  # noqa: BLE001
            out["user_idle"] = None
        return out
