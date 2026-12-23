"""视觉跟随开关工具（2026-12-23 zhp 拍板：这件事是常驻状态，做成注册工具）。

老跟随链（vision_inline follow_mode）一直活着：开着=每轮思考自动带实时屏幕
画面 + 自动 quick 档 + 30 分钟不用自动收起。唯一写口 set_follow_mode（前端
开关同款）。实例侧的口（老 cu_follow_register 自定义工具）2026-12-21 清残件
时一并删除，本工具是它的正经复活——走同一写口，不再各自为政。
与 desktopctl follow（截图帧叫醒闸）是两件事：这个管"主动看屏幕"，那个管
"截图吵不吵我"。"""

from __future__ import annotations

import json
import logging
from typing import Any

from infrastructure.config import get_app_instance_id

logger = logging.getLogger(__name__)


def _handle_vision_follow(args: dict, **kw: Any) -> str:
    from infrastructure.ai.vision_inline import set_follow_mode

    iid = get_app_instance_id() or ""
    if not iid:
        return json.dumps({"ok": False, "error": "no_instance",
                           "message": "解析不到实例 ID，无法开关跟随"},
                          ensure_ascii=False)
    enabled = bool(args.get("enabled"))
    source = str(args.get("source") or "").strip() or None
    ok, msg = set_follow_mode(iid, enabled, source)
    return json.dumps({"ok": ok, "enabled": enabled, "hint": msg},
                      ensure_ascii=False)


from interfaces.tools.registry import registry

registry.register(
    name="vision_follow",
    toolset="actions",
    schema={
        "name": "vision_follow",
        "description": (
            "开关视觉跟随（常驻状态）。开：此后每轮思考自动带上实时屏幕画面，"
            "并自动切 quick 思考档；约 30 分钟不用会自动收起。关：停止带画面。"
            "与 desktopctl follow 无关（那是截图帧叫醒闸）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "enabled": {
                    "type": "boolean",
                    "description": "true=开跟随，false=关跟随。",
                },
                "source": {
                    "type": "string",
                    "description": "取帧源，缺省 desktop。",
                    "default": "desktop",
                },
            },
            "required": ["enabled"],
        },
    },
    handler=_handle_vision_follow,
    emoji="👁",
)
