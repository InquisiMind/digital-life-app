---
name: mac_desktop_operator
description: 操作这台 Mac 上的微信和别的应用（mcp_deskop_*）。动微信前先调 wechat_status 看现状，再看分册。
version: 0.1.0
platforms: [macos]
---

# Mac 电脑操作

一组工具，让这台 Mac 上的微信和别的应用替你动手：看会话、读消息、发文字、启动和退出应用、按菜单项。
**判断是你的事，工具只负责动手。** 每一步先看现状，再决定下一步。

## 动手之前先看现状

先调 `mcp_deskop_wechat_status`。它不是门槛（本组的工具都是现成的），但不看它就动手容易出错：

它回的东西里先看这几项：

| 看什么 | 在哪 | 什么意思 |
|---|---|---|
| 微信能不能用 | `wechat.available`、`wechat.problem` | `false` 时 `problem` 说原因：没运行、没权限、屏幕锁定 |
| 现在开着哪个会话 | `chat.open`、`chat.pinned` | `pinned` 不为空，是我们切过去的，还没切回去 |
| 输入框是不是空的 | `chat.input_empty` | `false` 表示用户有没发完的草稿，不要覆盖 |
| 用户在不在用电脑 | `foreground.user_idle` | 切换会话要等他停手 |
| 监控开没开 | `monitor.watching` | 没开时不会有新的事件产生 |

只操作别的应用、不碰微信时，可以不调它，直接用 `app_*`：先 `app_fingerprint` 看这个应用好不好操作、`app_menus` 看有哪些菜单项，再决定按不按。

## 工具

| 工具 | 干什么 | 动不动东西 |
|---|---|---|
| `mcp_deskop_wechat_status` | 现状 | 只读 |
| `mcp_deskop_wechat_sessions` | 微信会话列表：名字、未读、预览、时间 | 只读 |
| `mcp_deskop_wechat_read_chat` | 读一个会话末尾的消息 | 会打开那个会话，于是清掉它的未读 |
| `mcp_deskop_wechat_send_message` | 往一个会话发一条文字 | 发消息 |
| `mcp_deskop_wechat_events` | 取入站事件，可以长等 | 只读 |
| `mcp_deskop_wechat_release` | 把我们切过去的会话切回用户原来开着的 | 切会话 |
| `mcp_deskop_app_fingerprint` | 一个应用好不好操作：无障碍树里有多少元素、多少能按 | 只读 |
| `mcp_deskop_app_menus` | 一个应用的菜单栏有哪些菜单项、快捷键 | 只读 |
| `mcp_deskop_app_launch`、`mcp_deskop_app_quit` | 启动、退出一个应用 | 会动 |
| `mcp_deskop_app_press_menu` | 按菜单栏里的一项 | 会动，等于执行那条命令 |

别的宿主接这个 MCP 服务时，名字前面没有 `mcp_deskop_`：`wechat_status`、`app_launch`。

## 规矩

1. **发消息的结果有三种。** `sent` 发出并核实了；`failed` 确定没发出去，可以重试；`unknown` 做了动作但核实不了，先 `read_chat` 看一眼，不要直接重发。
2. **每条消息带自己的 `client_msg_id`。** 同一个编号只发一次；重试沿用同一个编号。
3. **名单外的会话和应用动不了，这不是故障。** 你会拿到 `needs_confirmation`，结果里带着是谁（`detail.chat` 或 `detail.app`）和怎么办（`detail.how`）。原样告诉用户，由他在命令行里放行。你自己放行不了，也不要绕。
4. **切换会话要把微信调到前台一两秒。** 用户正在用电脑时工具回 `busy`：等十几秒再试，三次不行就告诉用户。不要连着重试。
5. **输入框里有用户的草稿时不覆盖**，你会拿到 `draft_conflict`。告诉他，等他处理。
6. **读一个会话会清掉它的未读。** 只想知道有没有新消息，先看 `sessions` 的未读数，别急着打开。
7. **等消息用 `events` 的 `wait_s` 长等**，一次最长 120 秒，不要反复短轮询。宿主开着监控时，微信来消息会直接把你叫醒，不用自己等。
8. **名单外的会话名是掩码**，长得像 `S(2#ab12cd`。被拒绝时把结果里的 `message` 原样转告用户就够了，里面有这个掩码和放行的命令。
9. **用完收尾。** 我们切过去的会话，调 `wechat_release` 切回去；不调也行，两分钟没人动会自动切回。

## 分册

| 分册 | 什么时候看 |
|---|---|
| `references/wechat.md` | 发消息、读消息、看会话、等消息 |
| `references/netease-music.md` | 操作网易云音乐：只能走菜单栏 |
| `references/generic-app.md` | 操作别的应用：先体检，再决定能不能操作 |

每本分册开头都写了哪些在真机上验过、哪些没有。没验过的，做之前先跟用户说一声。

## 现在做不到的

- 点界面上的按钮、在应用的输入框里打字、滚动、截图。看屏幕用 `sense_image`。通用操作是下一步，用无障碍树做。
- 网页界面的应用（网易云音乐这类）的界面内部，只有它的菜单栏能用。
- 屏幕锁定时什么都做不了，`wechat_status` 里 `foreground.screen_locked` 会明说。
