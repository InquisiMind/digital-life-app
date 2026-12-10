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

    @mcp.tool()
    def wechat_status() -> dict[str, Any]:
        """看现状：微信在不在、当前打开的是哪个会话、名单、配额。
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
        keep_open: Annotated[bool, Field(description="发完是否让这个会话开着")] = True,
    ) -> dict[str, Any]:
        """往一个会话发一条文字。结果 state 三态：sent 发出并核实了；failed 确定没发出去，可以重试；
        unknown 做了动作但核实不了，先 wechat_read_chat 看一眼，不要直接重发。
        发送前自动清空输入框（残留草稿、识别噪声一并了结，是工具自己的内务）。切换会话要等用户停手，返回 busy 就过一会儿再试。"""
        return remote.call("send_message", {"chat": chat, "text": text, "client_msg_id": client_msg_id, "keep_open": keep_open})

    @mcp.tool()
    def wechat_send_file(
        chat: Annotated[str, chat],
        path: Annotated[str, Field(description="文件的绝对路径；必须是本机存在的普通文件。图片也走这里，微信按内容自己定型")],
        client_msg_id: Annotated[str | None, Field(description="调用方生成的去重编号；同一个编号只发一次——文件重发就是重复文件")] = None,
    ) -> dict[str, Any]:
        """往一个会话发一个本地文件。结果 state 三态同 wechat_send_message：sent / failed / unknown。
        文件引用写进剪贴板，聊天框里 ⌘V 成文件卡片、回车发送；剪贴板发完立刻还原。默认只放行「文件传输助手」。"""
        return remote.call("send_file", {"chat": chat, "path": path, "client_msg_id": client_msg_id})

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

    # ---- 通用场景兜底（不认识应用；微信收发请用上面的 wechat_* 专用工具） ----

    @mcp.tool()
    def screen_enter(
        app: Annotated[str, Field(description="应用名或 bundle id，如 微信 / com.tencent.xinWeChat")],
    ) -> dict[str, Any]:
        """【看图操作模式入口】把目标应用切到前台并锁定它的窗口。

        开了视觉跟随（set_vision_follow，source=deskop）后，你每一轮都会自动收到
        该应用的打标实时截图：每个文字元素带描边和编号角标（如 e70）——看图认目标、
        念它旁边的编号，screen_click("e70") 即可；图上没有编号的东西（漏识别、
        空白处）才用图边缘 0–400 刻度报坐标。干完记得 set_vision_follow(enabled=false)。"""
        return remote.call("enter", {"app": app})

    @mcp.tool()
    def screen_scene() -> dict[str, Any]:
        """【通用兜底】把当前前台应用的窗口拍成「场景包」，专用工具做不了的界面操作用它。

        返回一张图（上半=窗口全图，下半=鼠标周边放大查看窗）+ 编号清单。
        图上每个文字元素有描边和编号角标；清单与角标严格一比一（编号/类型/文字，
        文字是明文，可能有 OCR 错字——以图上真实文字为准）。
        决定点哪里：看图认出目标 → 报它的编号（screen_click("e70")，模块点精确中心）；
        图上没有编号的东西（没识别出的、要点的空白处）→ 对照图边缘 0–400 刻度报 x·y。
        点击前模块会重验目标还在不在，变了会拒点并要求重新 screen_scene。"""
        return remote.call("scene")

    @mcp.tool()
    def screen_click(
        spec: Annotated[str, Field(description="点哪里：e70（图上编号角标，主路）或 120·176（0–400 坐标兜底，x 在前 y 在后）")],
    ) -> dict[str, Any]:
        """按场景包点一下前台应用。主路报图上认出的编号角标（如 "e70"，模块点它的精确中心）；
        图上没有编号的目标才对照边缘刻度报坐标（如 "120·176"，0–400 整数）。
        点之前模块会重验目标还在（变了拒点并要求重新 scene，不要硬点）。"""
        return remote.call("click", {"spec": spec})

    @mcp.tool()
    def screen_type(
        text: Annotated[str, Field(description="要打的字，一整段")],
    ) -> dict[str, Any]:
        """往前台应用的输入焦点打字（真实按键逐字投给前台进程）。先用 screen_click 点中输入框再打。"""
        return remote.call("type", {"text": text})

    @mcp.tool()
    def screen_key(
        spec: Annotated[str, Field(description="键名，可带修饰键：return、escape、tab、delete、cmd+a、cmd+v 这种写法")],
    ) -> dict[str, Any]:
        """给前台应用按一个键或组合键。"""
        return remote.call("key", {"spec": spec})

    @mcp.tool()
    def screen_scroll(
        clicks: Annotated[int, Field(description="滚几格：正数向下、负数向上，一格约三行")],
        at: Annotated[str | None, Field(description="可选，滚动位置 x·y（0–400）；省略滚窗口中部")] = None,
    ) -> dict[str, Any]:
        """在前台窗口里滚轮滚动。"""
        return remote.call("scroll", {"clicks": clicks, "at": at})

    @mcp.tool()
    def screen_drag(
        fr: Annotated[str, Field(description="起点：e70（图上编号角标）或 120·176（0–400 坐标）")],
        to: Annotated[str, Field(description="终点：同 fr 的写法")],
    ) -> dict[str, Any]:
        """按住从起点拖到终点（拖滑块、拖窗、框选）。先用 screen_scene 拿场景包，起点终点报编号或坐标。"""
        return remote.call("drag", {"fr": fr, "to": to})
