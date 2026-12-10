---
name: mac_desktop_operator
description: 操作这台 Mac 上的微信（mcp_deskop_*）。动微信前先调 status 看现状。
version: 0.3.0
platforms: [macos]
---

# Mac 电脑操作

一组工具，让这台 Mac 上的微信替你动手：看会话、读消息、发文字。
**判断是你的事，工具只负责动手。** 每一步先看现状，再决定下一步。

## 动手之前先看现状

先调 `mcp_deskop_status`。它不是门槛，但不看它就动手容易出错：

| 看什么 | 在哪 | 什么意思 |
|---|---|---|
| 微信能不能用 | `wechat.available`、`wechat.problem` | `false` 时 `problem` 说原因：没运行、没权限、屏幕锁定 |
| 现在开着哪个会话 | `chat.open`、`chat.pinned` | `pinned` 不为空，是我们切过去的，还没切回去 |
| 输入框是不是空的 | `chat.input_empty` | `false` 表示用户有没发完的草稿，不要覆盖 |
| 用户在不在用电脑 | `foreground.user_idle` | 切换会话要等他停手 |

## 工具

| 工具 | 干什么 | 动不动东西 |
|---|---|---|
| `mcp_deskop_status` | 现状 | 只读 |
| `mcp_deskop_sessions` | 微信会话列表：名字、未读、时间 | 只读 |
| `mcp_deskop_read_chat` | 读一个会话末尾的消息 | 会打开那个会话，于是清掉它的未读 |
| `mcp_deskop_send_message` | 往一个会话发一条文字 | 发消息 |
| `mcp_deskop_send_file` | 往一个会话发一个本地文件（图片也走这里） | 发消息 |
| `mcp_deskop_events` | 取入站事件（监控开着才有） | 只读 |
| `mcp_deskop_send_result` | 查一条排队消息发到哪了 | 只读 |
| `mcp_deskop_audit` | 按 trace_id / msg_id 拉一条链路的记录 | 只读 |
| `mcp_deskop_release` | 把我们切过去的会话切回用户原来开着的 | 切会话 |

别的宿主接这个 MCP 服务时，名字前面没有 `mcp_deskop_`：`status`、`send_message`。

放行会话、急停、清草稿、绑定订阅、发 agent 钥匙只有人能做（命令行 `deskop allow / stop / bind / agents`），
没有对应的工具——你自己放行不了，也不要绕。

## 发消息：直发还是排队

不带 `agent` 调 `send_message` 就是直发：同步，调用会一直占到发完（几秒），中途用户抢电脑会回 `busy`。

人给过你 agent 身份（`deskop agents add` 生成的 agent id 和 key）时带上 `agent` + `agent_key`：

- `mode=async`（默认）：立刻返回 `state=queued`、`msg_id`、`position`。你接着干别的；
  发完宿主会收到 `deskop.send_finished` 事件（带同一个 `msg_id` 和 session），也可以自己用 `wechat_send_result` 查。
- `mode=sync`：等发完再返回，结果和直发一样是三态。

排队是给「多个 agent 同时想发」用的：消息按提交顺序一条条发，不会互相抢微信。同一条消息带同一个
`client_msg_id`，重复提交不会发两遍。

## 规矩

1. **发消息的结果有三种。** `sent` 发出并核实了；`failed` 确定没发出去，可以重试；`unknown` 做了动作但核实不了，先 `read_chat` 看一眼，不要直接重发。排队的 `queued` 不是结果——它还没发。
2. **每条消息带自己的 `client_msg_id`。** 同一个编号只发一次；重试沿用同一个编号。
3. **名单外的会话动不了，这不是故障。** 你会拿到 `needs_confirmation`，结果里带着是谁（`detail.chat`）和怎么办（`detail.how`）。原样告诉用户，由他在命令行里放行。带了 agent 身份也只能发它被允许的会话（`chat_not_granted`）。
4. **切换会话要把微信调到前台一两秒。** 用户正在用电脑时工具回 `busy`：等十几秒再试，三次不行就告诉用户。不要连着重试。
5. **输入框里有用户的草稿时不覆盖**，你会拿到 `draft_conflict`。告诉他，等他处理。
6. **读一个会话会清掉它的未读。** 只想知道有没有新消息，先看 `sessions`，别急着打开。
7. **名单外的会话名是掩码**，长得像 `S(2#ab12cd`。被拒绝时把结果里的 `message` 原样转告用户就够了，里面有这个掩码和放行的命令。
8. **用完收尾。** 我们切过去的会话，调 `wechat_release` 切回去。
9. **消息发不出去不要换着说法硬试。** 先看失败原因：名单外就找人放行，`busy` 就等用户，屏幕锁定就告诉他。
10. **排队消息的完成事件可能到不了你**（agent id 对不上实例时引擎回 409，审计里记 `notify_undelivered`）。async 发出后，隔一会儿用 `wechat_send_result` 确认一下终态，别假设它一定发成功。

## 分册

| 分册 | 什么时候看 |
|---|---|
| `references/wechat.md` | 发消息、读消息、看会话 |

分册开头写了哪些在真机上验过、哪些没有。没验过的，做之前先跟用户说一声。

## 现在做不到的

- 事件推送、等新消息：`wechat_events` 在（2026-12-10 接回）。只在**引擎开着监控**时才有事件流；监控没开就定时调 `sessions` 看未读，别空转轮询。
- 操作微信之外的应用（启动、菜单、音量）：对外入口收掉了，等有真实场景再接回。
- 屏幕锁定时什么都做不了，`status` 里会明说。
