"""微信界面元素的选择器表。

微信界面的全部知识集中在这张表里，别的模块只按名字取。首选标识符，回退用标题加角色；标识符在微信 4.2.0 上实测稳定。
"""

from __future__ import annotations

from wechat_perception.ax_provider import Selector

SESSION_LIST_ID = "session_list"
MESSAGE_LIST_ID = "chat_message_list"
BUBBLE_ID = "chat_bubble_item_view"
INPUT_ID = "chat_input_field"
CHAT_NAME_ID = "current_chat_name_label"

VIRTUAL_CELL = "virtual_cell"
"""列表为了实现滚动而放的占位节点，位置和尺寸都是零，处处都要跳过。"""

SELECTORS: dict[str, Selector] = {
    # 左侧导航栏的"聊天"按钮。应用和窗口的标题也叫"微信"，所以必须限定为按钮。
    "chat_entrance": Selector("chat_entrance", title="微信", role="AXButton"),
    "session_list": Selector("session_list", identifier=SESSION_LIST_ID),
    "search_field": Selector("search_field", title="搜索", role="AXTextArea"),
    "chat_name": Selector("chat_name", identifier=CHAT_NAME_ID),
    "message_list": Selector("message_list", identifier=MESSAGE_LIST_ID),
    "input": Selector("input", identifier=INPUT_ID),
    "send_button": Selector("send_button", title="发送", role="AXButton"),
}
