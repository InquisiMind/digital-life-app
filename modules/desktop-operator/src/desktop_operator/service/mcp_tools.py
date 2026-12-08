"""MCP 工具的登记表。参数说明写在类型标注里，宿主把它放进工具的 JSON Schema。

这个文件故意不写 `from __future__ import annotations`：FastMCP 是在模块的全局名字里求值类型标注的，
延迟求值的字符串里找不到局部导入的 Annotated 和 Field。pydantic 随 mcp 一起来，所以只有装了可选依赖才会导入到这里。
"""

from typing import Annotated, Any

from pydantic import Field

from desktop_operator.service.mcp_server import Remote

__all__ = ["register"]


def register(mcp, remote: Remote) -> None:
    chat = Field(description="会话名。默认只有「文件传输助手」在发送名单里")
    app = Field(description="应用名（如 网易云音乐）、路径或 bundle id")

    @mcp.tool()
    def wechat_status() -> dict[str, Any]:
        """看现状：微信在不在、当前打开的是哪个会话、名单、配额、监控开没开。
        动微信之前先调它——当前开着哪个会话、输入框里有没有没发完的草稿、用户在不在用电脑，都从这里看。"""
        response = remote.call("status")
        if response.get("ok"):
            response["preview"] = True  # 宿主的"开门工具"约定：配了 open_via 的服务靠这一项认调通；本模块不配，留着不碍事
        return response

    @mcp.tool()
    def wechat_sessions(limit: Annotated[int | None, Field(description="最多几行；省略是全部可见的（通常十几行）")] = None) -> dict[str, Any]:
        """微信可见的会话行（名字、未读、时间）。只有名单里的会话给原文，别的名字和预览是掩码 S(长度#哈希)。"""
        return remote.call("sessions", {"limit": limit})

    @mcp.tool()
    def wechat_read_chat(
        chat: Annotated[str | None, Field(description="会话名；省略时读当前打开的那个")] = None,
        limit: Annotated[int, Field(description="几条")] = 10,
    ) -> dict[str, Any]:
        """读一个会话末尾的消息。kind 是 text 文字 / media 图片语音等 / system 系统提示。
        role 是 left 对方说的、right 自己发的，按截图里气泡的位置判；自己发过的另按发送记录也认得出来（那条的 role_source 是 outbox）。
        null 表示判不出：媒体和系统提示本来就判不出；整批都是 null 且 role_source 是 none，是这一回没截到图，不要当成对方说的。
        会先打开这个会话，于是它的未读被清掉；不在名单里的会话读不了。"""
        return remote.call("read_chat", {"chat": chat, "limit": limit})

    @mcp.tool()
    def wechat_send_message(
        chat: Annotated[str, chat],
        text: Annotated[str, Field(description="消息全文，一条完整消息；不能带换行（发送是模拟人打字，换行会被当成发送键）")],
        client_msg_id: Annotated[str | None, Field(description="调用方生成的去重编号；同一个编号只发一次")] = None,
        keep_open: Annotated[bool, Field(description="发完是否让这个会话开着；之后一段时间没操作会自动切回用户原来开着的会话")] = True,
    ) -> dict[str, Any]:
        """往一个会话发一条文字。结果 state 三态：sent 发出并核实了；failed 确定没发出去，可以重试；
        unknown 做了动作但核实不了，先 wechat_read_chat 看一眼，不要直接重发。
        发送前自动清空输入框（残留草稿、识别噪声一并了结，是工具自己的内务）。切换会话要等用户停手，返回 busy 就过一会儿再试。"""
        return remote.call("send_message", {"chat": chat, "text": text, "client_msg_id": client_msg_id, "keep_open": keep_open})

    @mcp.tool()
    def wechat_events(
        since: Annotated[int, Field(description="只要序号大于它的；第一次用 0，之后用上次返回的 latest_seq")] = 0,
        wait_s: Annotated[float, Field(description="最长等几秒才空手返回（0 到 120）；要等消息来就把这里设大，不要反复调用")] = 0.0,
        limit: Annotated[int, Field(description="最多几条")] = 50,
    ) -> dict[str, Any]:
        """取入站事件。kind=preview：某个会话来了新消息，sender 和 text 是按冒号拆的，原文在 preview；
        kind=message：当前打开的会话里的新消息，带全文。只有事件名单里的会话会生成事件。"""
        return remote.call("events", {"since": since, "wait_s": wait_s, "limit": limit}, extra_timeout_s=125.0)

    @mcp.tool()
    def wechat_release() -> dict[str, Any]:
        """把我们切过去的会话切回用户原来开着的那个（要等用户停手）。"""
        return remote.call("release")

    @mcp.tool()
    def app_fingerprint(app: Annotated[str, app]) -> dict[str, Any]:
        """一个应用的无障碍树好不好用：多少元素、多少能按、多少带标识、窗口里有没有内容。只读，用来判断这个应用能不能被操作。"""
        return remote.call("app_fingerprint", {"app": app})

    @mcp.tool()
    def app_menus(app: Annotated[str, app]) -> dict[str, Any]:
        """一个应用的菜单栏有哪些菜单项、快捷键、能不能按。只读。"""
        return remote.call("app_menus", {"app": app})

    @mcp.tool()
    def app_launch(app: Annotated[str, app]) -> dict[str, Any]:
        """启动一个应用（已经开着时把它调到前台）。名单外的应用要人先在命令行里 deskop allow-app 放行。"""
        return remote.call("app_launch", {"app": app})

    @mcp.tool()
    def app_quit(app: Annotated[str, app]) -> dict[str, Any]:
        """请一个应用正常退出（等同 ⌘Q，不强杀）。名单外的应用要人先放行。"""
        return remote.call("app_quit", {"app": app})

    @mcp.tool()
    def app_press_menu(
        app: Annotated[str, app],
        menu: Annotated[str, Field(description="菜单名，如「控制」")],
        item: Annotated[str, Field(description="菜单项的名字，如「播放」；先 app_menus 看一眼")],
    ) -> dict[str, Any]:
        """按一个应用菜单栏里的一项（在后台按，不抢前台；不少应用的菜单项只在前台时生效）。
        按菜单项等于执行那条命令，所以默认一律要人来：配置里 apps.menu 为真后名单里的应用才可以。"""
        return remote.call("app_press_menu", {"app": app, "menu": menu, "item": item})

    @mcp.tool()
    def system_volume(
        action: Annotated[str, Field(description="get 读当前 / up 调大 / down 调小 / set 设到某一格 / mute 静音 / unmute 取消静音")] = "get",
        level: Annotated[int | None, Field(description="action=set 时要设的值，0 到 100")] = None,
    ) -> dict[str, Any]:
        """系统音量，不经过任何应用：放音乐、看视频觉得吵或听不见，就用它。回 result 里有 volume（0-100）和 muted。"""
        return remote.call("system_volume", {"action": action, "level": level})


