"""MCP 工具的登记表。参数说明写在类型标注里，宿主把它放进工具的 JSON Schema。

这个文件故意不写 `from __future__ import annotations`：FastMCP 是在模块的全局名字里求值类型标注的，
延迟求值的字符串里找不到局部导入的 Annotated 和 Field。pydantic 随 mcp 一起来，所以只有装了可选依赖才会导入到这里。
"""

from typing import Annotated, Any

from pydantic import Field

from desktop_operator.service.mcp_server import Remote

__all__ = ["register"]


def _with_identity(params: dict[str, Any], **identity: Any) -> dict[str, Any]:
    """只有调用方真带了身份才把 agent* 这几个键放进去：不带的时候请求形状和从前一模一样。"""
    return {**params, **{key: value for key, value in identity.items() if value is not None}}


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
        role 是 left 对方说的、right 自己发的，按截图里气泡的位置判；自己发过的按台账（我们发过的字）也认得出来（那条的 role_source 是 ledger）。
        null 表示判不出：媒体和系统提示本来就判不出；整批都是 null 且 role_source 是 none，是这一回没截到图，不要当成对方说的。
        会先打开这个会话，于是它的未读被清掉；不在名单里的会话读不了。"""
        return remote.call("read_chat", {"chat": chat, "limit": limit})

    @mcp.tool()
    def wechat_send_message(
        chat: Annotated[str, chat],
        text: Annotated[str, Field(description="消息全文，一条完整消息；不能带换行（发送是模拟人打字，换行会被当成发送键）")],
        client_msg_id: Annotated[str | None, Field(description="调用方生成的去重编号；同一个编号只发一次")] = None,
        keep_open: Annotated[bool, Field(description="发完是否让这个会话开着")] = True,
        agent: Annotated[str | None, Field(description="提交者的 agent id（人用 deskop agents add 登记过）；带上就走发送队列")] = None,
        agent_key: Annotated[str | None, Field(description="agent 的钥匙，和 agent 一起带")] = None,
        session: Annotated[str | None, Field(description="这条消息属于哪个 session；会跟着完成事件回去")] = None,
        mode: Annotated[str | None, Field(description="sync 等发完再回；async 立刻回「排队中」和 msg_id。省略跟 agent 配置")] = None,
    ) -> dict[str, Any]:
        """往一个会话发一条文字。结果 state 三态：sent 发出并核实了；failed 确定没发出去，可以重试；
        unknown 做了动作但核实不了，先 wechat_read_chat 看一眼，不要直接重发。
        不带 agent 时是同步直发（会占着微信，等用户停手）。带 agent + agent_key 时进发送队列：
        async 立刻返回 state=queued 和 msg_id，之后用 wechat_send_result 取结果，或者等宿主收到 deskop.send_finished 事件。"""
        return remote.call("send_message", _with_identity({"chat": chat, "text": text, "client_msg_id": client_msg_id,
                                                          "keep_open": keep_open},
                                                         agent=agent, agent_key=agent_key, session=session, mode=mode))

    @mcp.tool()
    def wechat_send_file(
        chat: Annotated[str, chat],
        path: Annotated[str, Field(description="文件的绝对路径；必须是本机存在的普通文件。图片也走这里，微信按内容自己定型")],
        client_msg_id: Annotated[str | None, Field(description="调用方生成的去重编号；同一个编号只发一次——文件重发就是重复文件")] = None,
        agent: Annotated[str | None, Field(description="提交者的 agent id；带上就走发送队列")] = None,
        agent_key: Annotated[str | None, Field(description="agent 的钥匙，和 agent 一起带")] = None,
        session: Annotated[str | None, Field(description="这条消息属于哪个 session")] = None,
        mode: Annotated[str | None, Field(description="sync 或 async；省略跟 agent 配置")] = None,
    ) -> dict[str, Any]:
        """往一个会话发一个本地文件。结果 state 三态同 wechat_send_message：sent / failed / unknown。
        文件引用写进剪贴板，聊天框里 ⌘V 成文件卡片、回车发送；剪贴板发完立刻还原。默认只放行「文件传输助手」。
        带 agent 身份时同样进发送队列，规则同 wechat_send_message。"""
        return remote.call("send_file", _with_identity({"chat": chat, "path": path, "client_msg_id": client_msg_id},
                                                       agent=agent, agent_key=agent_key, session=session, mode=mode))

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
    def wechat_send_result(
        msg_id: Annotated[str, Field(description="入队时拿到的 msg_id")],
        wait_s: Annotated[float, Field(description="最长等几秒到终态（0 到 120）；0 = 只看现状")] = 0.0,
    ) -> dict[str, Any]:
        """查一条排队消息的现状：queued 还在排、running 正在发、sent 发出了、failed 确定没发出去、unknown 结果不明。
        pending 为 false 就是终态。unknown 先 wechat_read_chat 看一眼，不要直接重发。"""
        return remote.call("send_result", {"msg_id": msg_id, "wait_s": wait_s}, extra_timeout_s=125.0)

    @mcp.tool()
    def wechat_audit(
        trace_id: Annotated[str | None, Field(description="按链路编号拉（入队时返回的 trace_id，或你传进去的那个）")] = None,
        msg_id: Annotated[str | None, Field(description="按排队消息的 msg_id 拉整条链")] = None,
        since: Annotated[int, Field(description="只要序号大于它的；0 = 从头")] = 0,
        limit: Annotated[int, Field(description="最多几条")] = 100,
    ) -> dict[str, Any]:
        """审计：一条链路上发生了什么——收到消息投给了谁（deliver）、谁提交了发送（submit）、开始（start）、
        完成（finish）、通知发没发出去（notify）。名单外的会话名是掩码。"""
        return remote.call("audit", {"trace_id": trace_id, "msg_id": msg_id, "since": since, "limit": limit})
