---
name: mac_desktop_operator
description: 操作这台 Mac 上的微信（desktop-wechat CLI）。动微信前先调 status 看现状。
version: 0.5.0
platforms: [macos]
---

# Mac 微信操作

一组命令，让这台 Mac 上的微信替你动手：看会话、读消息、发文字、发文件。
**判断是你的事，工具只负责动手。** 每一步先看现状，再决定下一步。
通用电脑操作（任何 app）走 `desktopctl`，见技能 `mac_computer_control`。

## 动手之前先看现状

先调 `desktop-wechat status`。它不是门槛，但不看它就动手容易出错：

| 看什么 | 在哪 | 什么意思 |
|---|---|---|
| 微信能不能用 | `wechat.available`、`wechat.problem` | `false` 时 `problem` 说原因：没运行、没权限、屏幕锁定 |
| 现在开着哪个会话 | `chat.open`、`chat.pinned` | `pinned` 不为空，是我们切过去的，还没切回去 |
| 输入框是不是空的 | `chat.input_empty` | `false` 表示用户有没发完的草稿，不要覆盖 |
| 用户在不在用电脑 | `foreground.user_idle` | 切换会话要等他停手 |

## 命令

| 命令 | 干什么 | 动不动东西 |
|---|---|---|
| `desktop-wechat status` | 现状 | 只读 |
| `desktop-wechat sessions` | 微信会话列表：名字、未读、时间 | 只读 |
| `desktop-wechat read [会话]` | 读一个会话末尾的消息（省略=当前打开的） | 会打开那个会话，于是清掉它的未读 |
| `desktop-wechat send <会话> <文字>` | 往一个会话发一条文字 | 发消息 |
| `desktop-wechat send-file <会话> <路径>` | 发一个本地文件（图片也走这里） | 发消息 |
| `desktop-wechat events` | 取入站事件（监控开着才有） | 只读 |
| `desktop-wechat result <msg_id>` / `queue` | 查一条排队消息发到哪了 | 只读 |
| `desktop-wechat audit` | 按 trace_id / msg_id 拉一条链路的记录 | 只读 |
| `desktop-wechat release` | 把我们切过去的会话切回用户原来开着的 | 切会话 |

语法细节 `desktop-wechat --help` 现场查。放行会话、急停、清草稿、绑定订阅、发 agent
钥匙只有人能做（`desktop-wechat allow / disallow / stop / bind / agents`）——你自己
放行不了，也不要绕。

## 发消息：直发还是排队

`send` 默认直发：同步，调用会一直占到发完（几秒），中途用户抢电脑会回 `busy`。
重试沿用同一个 `--id`（去重编号）：同一个编号只发一次。

人给过你 agent 身份（`desktop-wechat agents add` 生成的 agent id 和 key）时可以排队：
立刻返回 `state=queued`、`msg_id`、`position`，你接着干别的，发完用
`desktop-wechat result <msg_id>` 查终态——完成事件可能到不了你，别假设它一定发成功。

## 规矩

1. **发消息的结果有三种。** `sent` 发出并核实了；`failed` 确定没发出去，可以重试；
   `unknown` 做了动作但核实不了，先 `read` 看一眼，不要直接重发。排队的 `queued`
   不是结果——它还没发。
2. **名单外的会话动不了，这不是故障。** 你会拿到 `needs_confirmation`，结果里带着
   是谁（`detail.chat`）和怎么办（`detail.how`）。原样告诉用户，由他在命令行里放行。
3. **切换会话要把微信调到前台一两秒。** 用户正在用电脑时工具回 `busy`：等十几秒再试，
   三次不行就告诉用户。不要连着重试。
4. **输入框里有用户的草稿时不覆盖**，你会拿到 `draft_conflict`。告诉他，等他处理。
5. **读一个会话会清掉它的未读。** 只想知道有没有新消息，先看 `sessions`，别急着打开。
6. **名单外的会话名是掩码**，长得像 `S(2#ab12cd`。被拒绝时把结果里的 `message` 原样
   转告用户就够了。
7. **用完收尾。** 我们切过去的会话，调 `release` 切回去。
8. **消息发不出去不要换着说法硬试。** 先看失败原因：名单外就找人放行，`busy` 就等
   用户，屏幕锁定就告诉他。

## 兜底：手动操作微信界面（desktopctl）

desktop-wechat 不可用、或要操作微信界面本身（搜索、点候选、看画面）时才走这路：

1. `desktopctl windows` 找微信窗号 → `activate` 前置。
2. `click --target "微信左上角的搜索框"` → `type --target 搜索框` 输名字。
3. `screenshot` 确认搜索结果出现，**点结果项打开聊天**（别只按回车——搜索框里的
   回车可能被输入法吃掉）。
4. **点聊天输入框聚焦**再 `type`，回车单独 `key --key Return` 发。
5. 发之前 `desktopctl read-title --expect <目标会话名>` 对账——发错群断在这里。
6. `screenshot` 确认绿色气泡出现，闭环。

坑（11/14 实测仍适用）：type 里的 `\n` 不可靠，文字和回车拆两步；不点输入框直接
打字会落空（`focused_by_click:false` 就是预警）。

## 分册

| 分册 | 什么时候看 |
|---|---|
| `references/wechat.md` | 发消息、读消息、看会话的细节 |

## 现在做不到的

- 事件推送只在**引擎开着监控**时才有；监控没开就定时调 `sessions` 看未读，别空转轮询。
- 操作微信之外的应用走 `desktopctl`（见 `mac_computer_control`）。
