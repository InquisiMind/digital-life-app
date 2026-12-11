# deskop：Mac 电脑操作

**一个独立的 Mac 应用操作模块**（目录 `modules/desktop-operator/`），当前能力聚焦微信：看会话、读消息、发文字、发文件。对外的关系只有两种——**工具调用**（MCP 9 个工具 / CLI，任何 agent 拿到就能用）和**事件订阅**（选接：来消息推给订阅方，`deskop monitor on --webhook URL` 或对接引擎）。做法来自对识流 AI 助手的逆向（只读感知 → 动作原语 → 流程 → 安全）。2026-12-09 瘦身后聚焦微信一条线：通用应用操作（菜单/启动/事件）收起了对外入口，等有真实场景再接回。

- 识流是别人的产品，账号、额度、云端都不碰。这里是**你自己的智能体当大脑**，识流的能力在我们这边重做。
- 默认只对「文件传输助手」动手。别的会话要人在命令行里放行。
- **最小闭环不需要任何对接**：装好、给权限、连上 MCP，agent 就能读和发。监控是选接的（见「接入」）。

## 接入：三种姿态

| 姿态 | 谁用 | 怎么做 |
|---|---|---|
| 1. 纯工具（最小闭环） | 任何能讲 MCP 的 agent | `./deskop mcp` 挂进宿主 → 9 个工具；订阅用 `events` 工具长轮询。**不强制关联任何 agent**：不带身份直发也行（全局名单、配额、三态结果照管）；`agents add` + agent/key 只是排队、独立配额、完成通知这些多 agent 功能的选件 |
| 2. webhook 订阅（选接） | 常驻的 agent 服务 | 对方给一个收事件的 API → `deskop monitor on --webhook URL [--secret S]`；事件 JSON POST 过去，只带元数据（哪个会话、谁、内容、序号、时间），鉴权 `Authorization: Bearer <secret>`；回话按 HTTP 状态码：2xx 收下 / 404、410 没人 / 401、403、422 拒收（停） / 其余稍后重试 |
| 3. 引擎托管（digital-life） | digital-life 生态 | 模块中心「从目录安装」读 `module.yaml`；引擎注入凭据，事件按实例订阅投递——对接由引擎侧完成，对模块来说只是又一种订阅方（`events/engine.py` 适配器） |

投递的契约在 `src/desktop_operator/events/transport.py`：推送线程只认 `send(sink, payload)` / `send_to(sink, payload, target, type_id=)` 两个回调和三态回话（收下 / 没人 / 重试），订阅方是谁、走什么协议，它一概不知道。

## 一个内核，三个外壳

```
                 ┌──────────────────────────────────────────────────────────┐
                 │  desktop-operator                                         │
                 │                                                           │
   deskop ──────▶│  service/operator.py  对外只有一个门 dispatch()           │
   （命令行，人）  │   ├ 名单、配额、急停、幂等、两种身份（人 / 智能体）            │
                 │   └ apps/wechat/driver.py  打开会话、发、读、恢复           │
   MCP ─────────▶│  service/mcp_server.py  给宿主看的 9 个工具                │
   （智能体）      │  service/ipc.py  本地套接字，一问一答                      │
                 └────────────────────────┬─────────────────────────────────┘
                                          │ 只读感知（截图经常驻截图进程，OCR 用系统 Vision）
                 ┌────────────────────────▼─────────────────────────────────┐
                 │  wechat-perception   截图、像素规则、本机识别（见 PERCEPTION.md）│
                 └───────────────────────────────────────────────────────────┘
```

为什么是常驻服务，而不是每次起一个进程：全机同一时间只能有一个进程在动微信（独占锁）。所以微信只归常驻服务管；命令行和 MCP 都只是它的客户端。命令行在服务没跑时也可以自己临时顶一条命令，做完就退出。

## 常驻服务的两种活法

区别只在一样：带不带引擎的凭据启动。模块自己不存开关。

| | 引擎托管 | 独立（按需） |
|---|---|---|
| 谁拉起 | 引擎启动时；模块中心的开关打开时 | 任何一次工具调用；`deskop start` |
| 崩溃 | 引擎退避重拉；一起来就死、连续 5 次才熔断，稳定跑过一阵再崩不算 | 下次调用再起 |
| 何时停 | 引擎停止；开关关闭 | 人停；注销 |
| 适用 | digital-life 在用 | 没有 digital-life，或者别的 agent 框架 |

- **开关**就是模块中心那个启停开关，管的是服务进程的生死，**不影响操作工具**：开关关着时智能体照样能操作微信（服务被调用拉起，待命）。
- **急停** `deskop stop` 只停会动应用的动作，和开关无关。

## 能做到什么，验到哪一步

| 能力 | 真机上 | 说明 |
|---|---|---|
| 切到别的会话发文字（直选：点会话行） | ✅ 实测通过 | 热态约 10 秒发出并核实（2026-12-09，文件传输助手 10.43s）；按人的样子逐段输入、偶尔退回重打，打完读回核对，发出后核对气泡。发送成功后把前台还原给原来的应用（微信内部停在哪个会话不动，切回只留给显式的 `deskop release`）。带换行的文字拒收（逐段输入会把回车当成发送） |
| 发文字（搜索兜底：目标行不在可见列表） | ✅ 实测通过 | 点搜索框 → 清空 → **直接键入**名字（不走剪贴板）→ 结果列表严格同名匹配 → 选中发送。实测约 13 秒（6 字联系人 13.08s）。不滚动导航；整条搜索路不用 Esc |
| 读会话末尾的消息 | ✅ 实测通过 | 左右按截图里气泡的位置判，读回一帧约 0.2 秒（常驻截图进程落地前这里是 17 秒级的互卡重灾区）。截不到图时左右留空，只有自己发过的标成右侧 |
| 会话列表（名字、未读、时间） | ✅ 实测通过 | 截图 + OCR 行扫，名单外的名字掩码 |
| 同一条消息不重发 | ✅ 实测通过 | 带同一个 `client_msg_id` 再发，直接返回上次的结果 |
| 名单外拒绝、急停 | ✅ 实测通过 | 智能体带 `confirm` 也没用；急停后只读的照常 |
| 发送后的前台还原 | ✅ 实测通过 | 发送成功 2 秒后把前台还给原来的应用（失败发送也立刻还） |
| 排队发送（agent 身份，async/sync） | ✅ 部分实测 | 2026-12-10 实弹：async 入队 0.001s 回执，10.0s 发出核实；sync 7.99s 回三态；审计链 submit→start→finish 完整。**完成事件投递与否取决于 agent id 能否对上引擎里的实例**（实测本机 engine 回 `no_active_instance`，审计记 `notify_undelivered`） |
| 按绑定定向投递 | ✅ 单测覆盖，待真机多 agent | 本地隐私规则：引擎里 agent 实例 id 与模块里的 agent id 要对得上才收得到 event |

微信 4.2.1 / macOS 26.4 / 2 倍屏上验的。识别靠系统 Vision（本机、离线、零调用费），不走云端。

## 装和跑

**先说 key：模块本身不需要配任何 key。** 识别是 macOS 系统自带的 Vision（本机、离线），打字点击是系统接口。唯一涉及令牌的是：装进引擎时引擎**自动**签发一个模块令牌（`dlk_…`）并写进凭据文件，人不用管。

**拿到包以后的四步**（压缩包解开是一个 `desktop-operator/` 目录）：

1. **装**：当 digital-life 的模块用 `digital-life module install <目录>`（或模块中心「从目录安装」）；独立跑跳到下面"独立跑"。
2. **给权限**：系统设置 → 隐私与安全性，给**辅助功能**（读界面、打字、点击）和**录屏**（读消息、找会话行要用）授权。授权按"谁拉起的进程"算：引擎托管时给引擎（Digital Life.app），终端跑就给终端。`deskop status` 最后几行会说权限齐不齐。
3. **装命令行工具**：`xcode-select --install`。首次点击、首次截图会现场编译三个小助手（点击助手、单发截图助手、常驻截图进程），各几秒，一次性。
4. **试一把**：`./deskop status` 看现状；`./deskop send 文件传输助手 "你好"` 发一条。默认只放行了文件传输助手；要发给真人会话，`deskop allow 会话名` 放行。

**当 digital-life 的模块**（推荐）：模块中心 → 事件与模块 → 添加模块 → 从目录安装 → 选 `desktop-operator` → 看清授权项 → 确认。或者命令行 `digital-life module install modules/desktop-operator`。

**独立跑**：要求 macOS、Python 3.12。模块不装进环境，直接用仓库自带的 `.venv`。脱离仓库要自己装依赖：`numpy`、`pydantic`、`pyobjc`（带 framework-Quartz / framework-ApplicationServices / framework-Cocoa）；走 MCP 再加 `mcp`。首次使用现场编译助手，都要系统的命令行工具。

```bash
cd modules/desktop-operator
./deskop status        # 先看一眼：微信在不在、权限够不够、截图路走的哪条
./deskop start         # 把常驻服务拉到后台，待命（工具第一次被调用时也会自己拉）
```

解释器按这个顺序找：`DESKOP_PYTHON`（人指定的）→ `DL_PYTHON`（引擎拉起本进程时给的）→ 仓库的 `.venv`。不在仓库里的时候把 `src/` 加进 `PYTHONPATH`。

权限是 macOS 的隐私墙（TCC）在管：**按"哪个应用拉起的进程"+ 每台机器记**。从终端跑就算终端的授权；被宿主 app 拉起就算宿主的；换一种跑法就要再给一次（责任进程不同）。**没法程序化授予**——这正是这面墙存在的意义，只有人在系统设置里（或系统弹窗上）点头才算数；企业批量部署唯一的例外是 MDM 描述文件预授权。模块自己会把疼压到最小：首次真用到才弹窗，常驻截图进程让录屏授权一次就稳（不会每帧重问），`deskop status` 会明说缺哪项（`ax_trusted` / `capture_allowed`）。

**截图路**：常驻服务优先走一个**常驻截图进程**（`src/wechat_perception/native/capture_resident.m`，stdin 每行一个请求、回一帧像素，见 PERCEPTION.md"已知限制"），它坏了或编不出来自动落回**单发截图助手**（`capture.m`，每帧起一个进程、截完就退），再不行才本进程直接截。三个助手都编进 `~/Library/Caches/wechat-perception/`；`deskop status` 的"截图"一行会说当前走哪条。

## 命令行

```
deskop status                       现状：微信、当前会话、名单、配额、权限、截图
deskop sessions [--limit N] [--raw] 会话列表（名单外的是掩码；--raw 给原文）
deskop read [会话] [--limit N]       读末尾的消息。会打开这个会话，于是它的未读被清掉
deskop send 会话 "正文" [--id 编号] [--yes]
deskop release                      切回用户原来开着的会话
deskop clear                        清空当前输入框里的草稿（只有人能用）
deskop allow 会话 / disallow 会话     放行、收回（可以写掩码 S(长度#哈希)）
deskop stop [原因] / resume          急停、解除（状态目录里放一个 STOP 文件）
deskop bind add 会话 --to agent [--session id] [--mode sync|async]
deskop bind rm 绑定编号|会话 / bind list
deskop agents add 名字 [--chats 会话...] [--mode async] [--per-minute N] [--per-day N]
deskop agents rotate 名字 / rm 名字 / set 名字 [--enable|--disable] / list
deskop queue [--limit N]            发送队列现状
deskop result msg_id [--wait 秒]    查一条排队消息的现状
deskop audit [--trace 编号] [--msg-id 编号] [--since N] [--limit N]
deskop start / stop-service / serve  常驻服务（后台 / 停 / 就在这个终端里跑）
deskop mcp                          当 MCP 服务（stdio），给宿主接
deskop tools / config show|init|path
```

全局选项：`--json` 输出 JSON；`--raw` 不打掩码；`--agent` 按智能体的身份调一遍，看看它会看到什么；`--standalone` 不走常驻服务；`--home 目录` 换状态目录。

发消息的结果有三种，命令行的退出码都是 0，因为"没发出去"也是一次明确的回答：

- `sent`：发出并核实了。
- `failed`：确定没发出去（自己写进去的字已经清掉），可以重发。
- `unknown`：做了动作但核实不了。**先读一眼，不要直接重发。**

引擎托管的时候，`deskop stop-service` 停不掉常驻服务：引擎会把它重新拉起来（改了配置就是这样生效的）。要它停，在模块中心关掉开关。

## 给智能体的那一面

装进引擎后智能体看到 9 个工具：

| 工具 | 做什么 |
|---|---|
| `mcp_deskop_status` | 看现状：微信在不在、当前打开的是哪个会话、名单、配额。动微信之前先调它 |
| `mcp_deskop_sessions` | 会话列表（名单外是掩码） |
| `mcp_deskop_read_chat` | 读末尾的消息 |
| `mcp_deskop_send_message` | 发文字（三态结果）。模拟人打字：逐段出现，偶尔退回重打；不能带换行。带 `agent`+`agent_key` 时进发送队列 |
| `mcp_deskop_send_file` | 发一个本地文件（图片也走这里）：文件引用进剪贴板，聊天框 ⌘V、回车；剪贴板发完还原。三态结果同发文字 |
| `mcp_deskop_events` | 取入站事件：事件名单里的会话来了新消息。`wait_s` 可以长等，不要空转轮询；引擎开着监控时来消息会直接叫醒实例 |
| `mcp_deskop_send_result` | 查一条排队消息发到哪了（`queued`/`running`/`sent`/`failed`/`unknown`） |
| `mcp_deskop_audit` | 按 `trace_id` 或 `msg_id` 拉一条链路的记录 |
| `mcp_deskop_release` | 切回用户原来开着的会话 |

## 订阅、队列与审计（0.8.0）

三样东西解决「多个 agent 各管各的会话」：

**收件路由。** `deskop bind add 张三 --to xiaoman --session s-1` 之后，张三的消息只投给 `xiaoman`
（payload 里带 `agent_id`/`session_id`，收件方不用自己猜）；没绑定的会话照旧广播。一个会话可以绑多个
agent，各收一份；绑定的会话自动进事件名单。每条目标各自记投递进度（`deliveries.json`），一个 agent
掉线不堵别人的；引擎回「实例在线但没订阅」时留游标等它订阅，回「实例不在线」才翻篇。

**发送队列。** `deskop agents add xiaoman --chats 张三` 发一把钥匙（只显示一次，盘上只存哈希）。
agent 带 `agent`+`agent_key` 调 `send_message`/`send_file`：`mode=async` 立刻回 `{state:"queued", msg_id, position}`，
单 worker 按提交顺序一条条发（不会两个 agent 抢微信），发完推 `deskop.send_finished` 事件给提交者；
`mode=sync` 等发完再回。同一个 `client_msg_id` 只入队一次。agent 能发的会话是**额外收紧**（仍然过全局名单/放行）
并可设每分钟/每天配额。服务重启时没发完的标 `unknown`、绝不自动重发。队列日志只记长度和哈希，正文不落盘。

**审计。** `audit.jsonl` 一行一个动作：`deliver`（消息投给了谁）、`submit`/`start`/`finish`（谁交的、发成没成）、
`notify`/`notify_undelivered`（完成事件送没送到）。同一个 `trace_id` 从入队串到通知。查询：
`deskop audit --trace 编号`、`wechat_audit` 工具。

**这层身份是什么、不是什么。** 钥匙解决归属、配额、路由，不是防同机恶意进程的硬边界（同一个用户下的进程
能伪造参数）。要硬隔离得把 MCP 从 stdio 换成 HTTP——引擎对 HTTP 会注入 `X-DL-Instance` 头，身份不用调用方自报。

**监控（事件叫醒）是选接的**：不接监控，工具照常能读能发（最小闭环）。要接就给一个订阅方：`deskop monitor on --webhook URL`（通用），或对接引擎（托管启动自带凭据；人也可以 `deskop monitor on --gateway` 自己开）。事件名单默认只有文件传输助手。服务重启后监控还在。2026-12-09 收窄拍板的其余部分不变：通用应用操作（`app_*`）、系统音量仍收着，等有真实场景再按需接回（`appops.py` 底座还在）。

放行、急停这些只有人能做的操作**没有**做成 MCP 工具（`allow`/`disallow`/`stop`/`resume`/诊断的 `debug_ocr`/`debug_red` 都是 human_only）：智能体那一侧根本没有这个口子。独立的清框工具已删（12-10 定案）：发送流程自己无条件清框（先清再发），智能体平时要清框用原子动作（`screen_key` 的 cmd+a、delete）就够了。

怎么用写在操作手册里：`skills/mac_desktop_operator/SKILL.md` 总册 + `references/wechat.md`。

## 安全

两种身份。命令行是**人**；MCP 一律是**智能体**，`confirm` 参数不朝它开放。

- **名单。** 发送名单在配置里，默认只有文件传输助手。名单外的会话：智能体拿到 `needs_confirmation`（带怎么办），人可以 `deskop allow` 长期放行，或者这一次带 `--yes`。
- **配额。** 同一会话至少隔 3 秒；每分钟 10、每小时 60、每天 200 条。
- **幂等。** 同一个 `client_msg_id` 只发一次；上次是 `sent` 或 `unknown` 的，再来直接返回上次的结果；上次明确 `failed` 的会真的重试。
- **急停。** `deskop stop`，或者直接在状态目录里放一个 `STOP` 文件。所有会动应用的操作都拒绝，读照常。
- **不碰用户的东西。** 输入框里有草稿就不覆盖；写入前后都核对标题栏是不是那个会话（严格同名——别名扩展救回来的候选也不靠包含关系混过核验）；真点击之前有三道守卫（目标在前台、这个点上是谁的控件、控件类型对不对）；抢前台之前先等用户停手；用完把前台还回去。
- **独占。** 全机同一时间只有一个进程在动微信（文件锁）。
- **掩码。** 名单外的会话名、预览、消息，在输出和日志里都是 `S(长度#哈希)`。发送记录只存正文的哈希。要原文得显式配置 `privacy.expose_names`。
- **令牌。** 订阅凭据（引擎令牌、webhook 的 secret）只在环境变量和状态目录的 `gateway.json`（权限 0600）里，不进日志，不进给智能体看的结果。

## 几条硬约束

**监不监控、截不截图，机制说了算，配置只管参数。** 服务不在自己进程里截图（详见 PERCEPTION.md"已知限制"：这台机器上截图经系统 replayd、按可执行路径认客户端，同路径并发互踢；单发截图死一次还会留 ~10 秒残留会话，密集连拍会撞上自己上一发）。对策是常驻截图进程：一个长活进程 = 一个会话永不散场，权限模型和单发版一样，零新弹窗。`DESKOP_RESIDENT_CAPTURE=0` 可整体关掉（关了自动落回单发助手）。

**验证在产生数据的层做，不跑到前端显示层。** 发送内容的核对靠读回（截图+OCR 判框里的字），搜索框的词靠键入后结果刷新来判进没进去——不为一个自己写进剪贴板的字符串去截屏，也不用剪贴板（2026-12-09 定调）。

**搜索兜底的边界**：只点搜索框、键入、读结果，**不滚动导航**；整条搜索路**禁 Esc**（收场用点空白处）；结果匹配**严格同名**——"张三"吃不进"张三丰"，别名救不回来的就报错让人改参数。

**常驻服务只归一个。** 第二个起不来（独占锁），会告诉你谁占着。

**锁屏时什么都做不了。** 锁屏后感知停摆。`status` 会明说"屏幕锁定"。无人值守要把系统的自动锁定关掉。

**切会话没有后台做法。** 要等用户停手、微信到前台 1~2 秒，再把前台还回去。用户一直在用电脑就返回 `busy`。

**读一个会话会清掉它的未读。**

## 配置

状态目录默认是 `~/Library/Application Support/desktop-operator`（`DESKOP_HOME` 或 `--home` 可改）。`deskop config init` 生成一份 `config.json`，没写的用默认值：

```json
{
  "send":      {"allowlist": ["文件传输助手"], "mode": "assist", "per_chat_min_interval_s": 3, "per_minute": 10, "per_hour": 60, "per_day": 200},
  "foreground": {"allowed": true, "idle_keyboard_s": 1.2, "idle_mouse_s": 0.5, "idle_wait_timeout_s": 12},
  "privacy":   {"expose_names": false, "trace_text": false}
}
```

- `send.mode`：`assist` 是名单内直接发、名单外要人放行；`deny` 是只读，谁都不能发。
- `foreground.allowed` 设成 `false`：完全不抢前台，于是只能在已经开着的会话里发。
- `foreground.idle_keyboard_s` / `idle_wait_timeout_s`：抢前台前等用户停手的门槛和上限。等不到不抢前台，快速报「你正忙」。
- 发送成功 2 秒后自动把前台还原给原来的应用（不动微信内部会话）；切回会话只留给显式的 `deskop release`。
- 改完配置要重启常驻服务才生效：`deskop stop-service`。引擎托管时它会由引擎重新拉起；待命的下一次调用再起。

配置放在模块自己的状态目录，不放在引擎的模块数据目录：常驻服务有两种启动方式，两边必须读到同一份配置，所以 `module.yaml` 里 `config_schema` 留空。

状态目录里还有：`sends.jsonl`（每条发送记录，幂等和配额恢复靠它，带每步计时）、`trace.jsonl`（每一步的轨迹，默认只有掩码和计数）、`grants.json`（放行过的会话）、`gateway.json`（订阅凭据：引擎令牌或 webhook）、`service.log`、`STOP`。引擎托管时进程的输出另有一份：`config/module_data/deskop/connector.log`。

## 路线

**微信这条线做深**：发送提速（现在热态 ~10s，目标是并进感知节拍后往 5 秒压）；读消息与会话列表更细（引用、回复这类富消息还没解）；无障碍树残支全摘（感知已经 CV 主路，树还在兜底位）。

**通用能力收着等场景**：appops 底座（体检、菜单、启动、退出）和系统音量 2026-12-09 从对外面收掉了。等有真实场景（网易云搜歌、Chrome 读页这类）再按需接回，每软件一张适配表的做法不变（详见 git 历史里的路线表）。

## 没验的、做不了的

- ~~被 digital-life 打包后的应用拉起时的权限归属~~ 已于 2026-12-04 在本机验过：壳托管的进程 `ax_trusted`/`capture_allowed` 为真、助手截图正常——前提是那台机器上给壳 app 本身授过权；**新机器上仍要人给一次，换宿主（终端 ↔ 壳）要再给一次**。
- **截图的老接口。** 按窗口 id 截还在用系统标"已弃用"的 `CGWindowListCreateImage`（它的语义是连被遮挡的窗口也照拍，SC 给不了）；矩形快道已经换 ScreenCaptureKit（macOS 15.2+，不排 replayd 的队）。哪天系统真把老接口拿掉，要给窗口路换方案。
- **真实来消息的推送链路**随事件流一起收掉了；机制还在 git 历史，需要时再接回。
- 媒体和系统提示判不出左右，`role` 为空，不拿更前面那条冒充。
- 预览只有开头一段；全文只在当前打开的会话里读得到。

## 目录

```
desktop-operator/
  module.yaml                 模块声明：给引擎读的那一个文件
  deskop                      入口：命令行、常驻服务、MCP 服务都从这里进
  skills/mac_desktop_operator/  操作手册：SKILL.md 总册 + references/wechat.md
  src/desktop_operator/
    service/operator.py       对外的门：谁能做什么、掩码、急停
    service/ipc.py            本地套接字
    service/mcp_server.py     MCP 服务；mcp_tools.py 是工具登记表；launch.py 把服务拉到后台
    apps/wechat/driver.py     微信流程（直选/搜索两路、读回核验）；host.py 是真机装配
    appops.py front.py idle.py keys.py click.py axact.py   底座原语（对外入口已收）
    safety/                   policy.py 名单与配额；state.py 急停、记录、锁、轨迹
    cli.py                    deskop
  src/wechat_perception/      只读感知；截图助手在 native/（单发 capture.c + 常驻 capture_resident.m），见 PERCEPTION.md
  tests/                      228 个用例，不依赖 macOS 框架（假的微信、假的机器事实、假的引擎）
  scripts/mcp_smoke.py        MCP 联调：用官方客户端走一遍，--send 才真发一条
```

```bash
cd <仓库根目录>
.venv/bin/python -m pytest modules/desktop-operator/tests
.venv/bin/python modules/desktop-operator/scripts/mcp_smoke.py            # 只读联调；加 --send 才真往文件传输助手发一条
```
