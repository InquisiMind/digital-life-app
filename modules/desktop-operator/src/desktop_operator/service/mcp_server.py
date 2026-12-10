"""MCP 服务（stdio）。

宿主（digital-life 这类）把它当子进程拉起来，看到的是一组带说明的工具。它自己不碰微信：
每个工具都转给常驻服务，并且一律以 agent 的身份——名单外的会话它动不了，confirm 参数也不暴露给它。
常驻服务没在跑时，第一次调用会把它拉到后台。
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Any

from desktop_operator.service import ipc
from desktop_operator.config import Config
from desktop_operator.service import launch
from desktop_operator.service.operator import AGENT, TOOLS

logger = logging.getLogger(__name__)

SERVER_NAME = "deskop"

INSTRUCTIONS = """操作这台 Mac 上的微信。现在能做的：
- 微信：看会话列表、读消息、发文字、发文件（图片也走发文件）、等入站事件。默认只允许对「文件传输助手」动手；别的会话要人在命令行里 `deskop allow` 放行。
规矩：
- send_message / send_file 的结果有三态。unknown 不是失败也不是成功：先 wechat_read_chat 看一眼，不要直接重发。给每条消息带 client_msg_id，同一个编号只发一次（文件重发就是重复文件）。
- 切换会话要等用户停手，微信会到前台一两秒。返回 busy 就是用户正在用电脑，过一会儿再试。
- needs_confirmation / not_allowed 不是故障，是安全策略：把情况告诉用户，由他决定要不要放行。
- 入站事件用 wechat_events 的 since 序号接着取；wait_s 可以长等，不要空转轮询。
- 微信来消息时，宿主开着监控的话会直接叫醒你（事件 deskop.wechat_message），不用为了等消息一直轮询。
- 动微信之前先调 wechat_status 看现状：当前开着哪个会话、输入框里有没有草稿、用户在不在用电脑。
- 通用兜底（screen_* 一族，不认识应用，对前台窗口动手）：微信专用工具做不了的界面操作、或它们报错时才用——先 screen_scene 拿场景包（打标图：文字元素带编号角标 eN，清单与角标一比一），主路是看图认目标、screen_click 报它的 e编号；图上没有编号的（漏识别、空白处）才用边缘 0–400 刻度报 x·y。输入用 screen_type（先点中输入框），按键用 screen_key，滚动用 screen_scroll。点击前模块会重验界面没变，变了会拒点，重新 scene 再来。
"""

EXPOSED = ("status", "sessions", "read_chat", "send_message", "send_file", "events", "release",
           "enter", "scene", "click", "type", "key", "scroll", "drag")
"""智能体能调的操作（Operator 那边的名字）。登记在 mcp_tools.py 里；没有 allow、stop 这些只有人能做的。"""

TOOL_NAMES = ("wechat_status", "wechat_sessions", "wechat_read_chat", "wechat_send_message", "wechat_send_file", "wechat_events", "wechat_release",
              "screen_enter", "screen_scene", "screen_click", "screen_type", "screen_key", "screen_scroll", "screen_drag")
"""宿主看到的名字。digital-life 里还会再加一层前缀：mcp_<服务名>_<工具名>。"""


class Remote:
    """转到常驻服务的那一头。任何失败都收成统一的结构，不朝 MCP 抛异常。"""

    def __init__(self, config: Config) -> None:
        self.config = config

    def call(self, method: str, params: dict[str, Any] | None = None, *, extra_timeout_s: float = 0.0) -> dict[str, Any]:
        if not launch.ensure_running(self.config):
            return {"ok": False, "error": {"code": "service_unavailable",
                                           "message": f"常驻服务起不来。看 {Path(self.config.home) / 'service.log'}（多半是辅助功能权限，或别的进程占着微信）"}}
        try:
            return ipc.call(self.config.socket_path, method, dict(params or {}), caller=AGENT,
                            timeout_s=ipc.DEFAULT_TIMEOUT_S + extra_timeout_s)
        except (OSError, ValueError) as exc:
            return {"ok": False, "error": {"code": "service_unavailable", "message": f"连不上常驻服务：{exc}"}}


def build(remote: Remote) -> Any:
    """装出 FastMCP 的服务对象。mcp 是可选依赖，所以在这里才导入。"""
    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError as exc:  # pragma: no cover - 取决于装没装可选依赖
        raise SystemExit("MCP 服务要装可选依赖：uv sync --extra mcp（或 pip install 'desktop-operator[mcp]'）") from exc
    missing = [name for name in EXPOSED if name not in TOOLS]
    assert not missing, missing
    from desktop_operator.service.mcp_tools import register

    mcp = FastMCP(SERVER_NAME, instructions=INSTRUCTIONS)
    register(mcp, remote)
    return mcp


def main() -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    config = Config().load()
    build(Remote(config)).run(transport="stdio")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
