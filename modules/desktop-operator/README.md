# deskop：Mac 电脑操作

digital-life 的一个标准模块，目录是 `modules/desktop-operator/`。操作这台 Mac 上的桌面应用：先做微信，别的应用给了通用的底座。做法来自对识流 AI 助手的逆向（只读感知 → 动作原语 → 流程 → 安全），在这里收成一个能独立运行、也能被引擎当模块装进来的东西。

- 识流是别人的产品，账号、额度、云端都不碰。这里是**你自己的智能体当大脑**，识流的能力在我们这边重做。
- 默认只对「文件传输助手」动手。别的会话、别的应用，要人在命令行里放行。
- 装进引擎不用改引擎的代码：模块中心「添加模块 → 从目录安装」，读的就是这里的 `module.yaml`。

## 一个内核，三个外壳

```
                 ┌──────────────────────────────────────────────────────────┐
                 │  desktop-operator                                         │
                 │                                                           │
   deskop ──────▶│  service/operator.py  对外只有一个门 dispatch()           │
   （命令行，人）  │   ├ 名单、配额、急停、幂等、两种身份（人 / 智能体）            │
                 │   ├ apps/wechat/driver.py  打开会话、发、读、恢复           │
                 │   ├ events/  入站事件：监听、落盘、推给引擎（gateway、pusher）  │
                 │   └ appops.py  任意应用：体检、菜单、启动、退出、按菜单       │
   MCP ─────────▶│  service/mcp_server.py  给宿主看的 11 个工具               │
   （智能体）      │  service/ipc.py  本地套接字，一问一答                      │
                 └────────────────────────┬─────────────────────────────────┘
                                          │ 只读感知（无障碍树；截图经截图助手）
                 ┌────────────────────────▼─────────────────────────────────┐
                 │  wechat-perception   无障碍树、截图、像素规则、识别          │
                 └───────────────────────────────────────────────────────────┘
```

为什么是常驻服务，而不是每次起一个进程：全机同一时间只能有一个进程在动微信（独占锁）。所以微信只归常驻服务管；命令行和 MCP 都只是它的客户端。命令行在服务没跑时也可以自己临时顶一条命令，做完就退出。

## 常驻服务的两种活法

区别只在一样：带不带引擎的凭据启动。模块自己不存开关。

| | 伴随启动（引擎托管） | 独立启动（按需，或者自管） |
|---|---|---|
| 谁拉起 | 引擎启动时；模块中心的开关打开时 | 任何一次工具调用；`deskop start` |
| 崩溃 | 引擎退避重拉；一起来就死、连续 5 次才熔断，稳定跑过一阵再崩不算 | 下次调用再起 |
| 何时停 | 引擎停止；开关关闭 | 人停；注销 |
| 盯不盯微信消息 | 盯，来了消息推给引擎 | 不盯。要盯用 `deskop monitor on` 自己开 |
| 适用 | digital-life 在用 | 没有 digital-life，或者别的 agent 框架 |

- **开关**就是模块中心那个启停开关。开，等于引擎拉起它并监控；关，等于停进程、网关拒收它的事件。**操作工具不受开关影响**，照常按需：开关关着时小满照样能操作微信和别的应用，只是服务被调用拉起后是待命的，不读微信的会话列表。
- **进程怎么知道该不该监控**：启动时环境里有 `DL_MODULE_TOKEN` 就是监控，没有就是待命。
- **已经在跑一个待命服务时开关被打开**：引擎拉起的那个进程不抢锁，把「开始监控」连同凭据交给待命服务，自己守在旁边；待命服务退出了，它顶上。开关关闭时反过来：把监控收回来，自己退出。
- **急停** `deskop stop` 只停会动应用的动作，和开关无关。

## 能做到什么，验到哪一步

| 能力 | 真机上 | 说明 |
|---|---|---|
| 会话已经开着时发文字 | ✅ 实测通过 | 后台静默完成，不抢前台，约 1 秒；写入后读回核对，发出后核对气泡 |
| 切到别的会话再发 | ✅ 实测通过（探针阶段） | 没有后台做法：等用户停手 → 微信到前台 1~2 秒 → 带守卫点会话行或搜索结果 → 前台还回去 |
| 读会话末尾的消息 | ✅ 实测通过（常驻服务、命令行、MCP 都验过） | 左右按截图里气泡的位置判，经截图助手截，一次约 0.2 秒。这一回截不到图时左右留空，只有自己发过的标成右侧 |
| 会话列表（名字、未读、预览、时间） | ✅ 实测通过 | 只读无障碍树，10~20 毫秒 |
| 入站事件 | ✅ 机制实测，⏳ 没等到真实消息 | 盯可见的十几行；未读数增加或新行浮上来才报；当前打开的会话另报新气泡的全文；推给引擎网关这一段有单元测试 |
| 同一条消息不重发 | ✅ 实测通过 | 带同一个 `client_msg_id` 再发，直接返回上次的结果 |
| 名单外拒绝、急停 | ✅ 实测通过 | 智能体带 `confirm` 也没用；急停后只读的照常 |
| 经 MCP 发消息 | ✅ 实测通过 | 用官方客户端和 digital-life 自己的环境各验过一遍 |
| 自动切回原会话 | 单元测试 | 我们切过去的会话，2 分钟没人动就找个用户停手的空档切回去 |
| 别的应用：体检、读菜单、启动、退出 | ✅ 实测通过 | 网易云音乐、Finder、备忘录等十几个应用 |
| 别的应用：按菜单项 | ⏳ 没按过 | 会出声音，要你点头 |
| 网易云音乐这类网页界面的应用 | ✗ 界面内做不了 | 它的界面是内嵌浏览器，无障碍树里只有菜单栏；只剩菜单栏和启动、退出 |

微信 4.2.0 / macOS 26.4 / 2 倍屏上验的。换版本后选择器可能要跟着改（都在 `wechat-perception/src/wechat_perception/apps/wechat/selectors.py`）。

## 装和跑

**当 digital-life 的模块**（推荐）：模块中心 → 事件与模块 → 添加模块 → 从目录安装 → 选 `desktop-operator` → 看清授权项 → 确认。或者命令行 `digital-life module install modules/desktop-operator`。装完之后：

- MCP 服务 `deskop` 写进了引擎配置，11 个工具以 `mcp_deskop_` 开头注册进工具面，默认全部可见（见下面"给智能体的那一面"）。
- 操作手册 `skills/mac_desktop_operator/` 进了技能查找链。实例要用，在它的 `app.yaml` 的 `skills:` 里写上 `mac_desktop_operator`。
- 事件类型 `deskop.wechat_message` 并进了注册表。哪些实例被它叫醒，看各实例的事件订阅。
- 开关默认是开的：引擎启动时（或者当时引擎在跑的话立刻）把它拉起来。

**独立跑**：要求 macOS、Python 3.12。模块不装进环境，直接用仓库自带的 `.venv`（依赖都在）：

```bash
cd modules/desktop-operator
./deskop status        # 先看一眼：微信在不在、权限够不够、截图助手编不编得出来
./deskop start         # 把常驻服务拉到后台，待命（工具第一次被调用时也会自己拉）
./deskop monitor on    # 自己开监控：向引擎登记换来令牌，盯微信消息并推给它
```

解释器按这个顺序找：`DESKOP_PYTHON`（人指定的）→ `DL_PYTHON`（引擎拉起本进程时给的，打包版运行目录里没有 `.venv`，靠它）→ 仓库的 `.venv`。不在仓库里的时候还要把 `src/` 加进 `PYTHONPATH`、装上 `mcp` 这个可选依赖。

权限：**辅助功能**必须给（读界面、写输入框、投按键都要）。**录屏**读消息时要，判一条消息是自己发的还是对方发的，看的是气泡在截图里的位置；只发消息、看会话列表不用。权限是按"谁拉起的进程"算的：从终端或 ZCode 里跑，继承它们的授权；被 digital-life 拉起时算 digital-life 的。从仓库启动的开发引擎继承终端的授权；打包后的应用要单独给，这一点还没验过，`deskop status` 最后几行会说清是哪种情况。

**截图助手**：常驻服务不在自己的进程里截图（原因见"几条硬约束"），每截一帧起一个单独的小程序，截完就退。它是 `wechat-perception/src/wechat_perception/native/capture.c`，第一次用到时现场编译，放进 `~/Library/Caches/wechat-perception/`。编译要系统的命令行工具（`xcode-select --install`）；没装的话不报错，只是读消息时判不出左右，`deskop status` 里"截图"那一行会明说是哪种情况。

## 命令行

```
deskop status                       现状：微信、当前会话、名单、配额、监控、权限、截图
deskop sessions [--limit N] [--raw] 会话列表（名单外的是掩码；--raw 给原文）
deskop read [会话] [--limit N]       读末尾的消息。会打开这个会话，于是它的未读被清掉
deskop send 会话 "正文" [--id 编号] [--yes] [--release]
deskop events [--since 序号] [--wait 秒]   入站事件；--wait 是长等
deskop monitor on [--gateway 地址] [--token 令牌] / off / status
                                    监控：盯事件名单里的会话，来了消息推给引擎。人开的，服务重启后还在
deskop allow 会话 / disallow 会话     放行、收回（名单外的会话；可以写掩码 S(长度#哈希)）
deskop allow-app 应用 / disallow-app 应用
deskop release                      切回用户原来开着的会话
deskop stop [原因] / resume          急停、解除（状态目录里放一个 STOP 文件）
deskop apps fingerprint|menus|launch|quit|press-menu 应用 …
deskop start / stop-service / serve  常驻服务（后台 / 停 / 就在这个终端里跑）
deskop mcp                          当 MCP 服务（stdio），给宿主接
deskop tools / config show|init|path
```

全局选项：`--json` 输出 JSON；`--raw` 不打掩码；`--agent` 按智能体的身份调一遍，看看它会看到什么；`--standalone` 不走常驻服务（服务在跑时要先停掉它）；`--home 目录` 换状态目录。

发消息的结果有三种，命令行的退出码都是 0，因为"没发出去"也是一次明确的回答：

- `sent`：发出并核实了。
- `failed`：确定没发出去（自己写进去的字已经清掉），可以重发。
- `unknown`：做了动作但核实不了。**先读一眼，不要直接重发。**

引擎托管的时候，`deskop stop-service` 停不掉常驻服务：引擎会把它重新拉起来（改了配置就是这样生效的）。要它停，在模块中心关掉开关。

## 给智能体的那一面

装进引擎后智能体看到 11 个工具：

| 工具 | 做什么 |
|---|---|
| `mcp_deskop_wechat_status` | 看现状：微信在不在、当前打开的是哪个会话、名单、配额、监控。动微信之前先调它 |
| `mcp_deskop_wechat_sessions` | 会话列表（名单外是掩码） |
| `mcp_deskop_wechat_read_chat` | 读末尾的消息 |
| `mcp_deskop_wechat_send_message` | 发文字（三态结果） |
| `mcp_deskop_wechat_events` | 取入站事件，可以长等 |
| `mcp_deskop_wechat_release` | 切回用户原来开着的会话 |
| `mcp_deskop_app_fingerprint` / `_menus` | 一个应用好不好操作、有哪些菜单项（只读） |
| `mcp_deskop_app_launch` / `_quit` / `_press_menu` | 启动、退出、按菜单项（名单外的要人放行） |

**11 个工具默认全部可见，不设开门工具。** 试过工具组的做法（`open_via: wechat_status`，平时只露一个，调通才放出其余）：2026-12-04 在壳上实测，智能体只能按名字点查工具，门后的 `app_*` 它根本不知道存在，让它看网易云音乐就去走命令行了。十来个工具的说明占不了多少上下文，可见比省要紧。真嫌多，在各实例的工具面上按需收。

放行、急停、开关监控这些只有人能做的操作**没有**做成 MCP 工具：智能体那一侧根本没有这个口子。

怎么用写在操作手册里：`skills/mac_desktop_operator/SKILL.md` 是总册，`references/` 下三本分册（微信、网易云音乐、别的应用），每本标了哪些真机验过。

**入站事件**：监控开着时，事件名单里的会话（默认只有文件传输助手）来了消息，模块推一条 `deskop.wechat_message` 给引擎网关，`instance` 填 `*`，由实例的订阅决定谁被叫醒。引擎不在时事件攒在本地收件箱，回来后补推；落下超过 10 分钟的不再推。引擎拒收（令牌无效、模块停用）时监控自动停下，原因在 `deskop status` 里。

和 digital-life 自己的守卫怎么配合：它没登记过的工具一律按 L4 处理。默认的 `loose` 档全自动；`ask` / `strict` 档下每次调用都会先弹授权卡。也就是两层：它的守卫管"这次调用许不许"，这里的名单管"哪些会话、哪些应用、多快"。

## 安全

两种身份。命令行是**人**；MCP 一律是**智能体**，`confirm` 参数不朝它开放。

- **名单。** 发送名单、事件名单、应用名单都在配置里，默认只有文件传输助手。名单外的会话：智能体拿到 `needs_confirmation`（带怎么办），人可以 `deskop allow` 长期放行，或者这一次带 `--yes`。
- **配额。** 同一会话至少隔 3 秒；每分钟 10、每小时 60、每天 200 条。
- **幂等。** 同一个 `client_msg_id` 只发一次；上次是 `sent` 或 `unknown` 的，再来直接返回上次的结果；上次明确 `failed` 的会真的重试。
- **急停。** `deskop stop`，或者直接在状态目录里放一个 `STOP` 文件。所有会动应用的操作都拒绝，读和事件照常。
- **不碰用户的东西。** 输入框里有草稿就不覆盖；写入前和读回后都核对标题栏是不是那个会话；真点击之前有三道守卫（目标在前台、这个点上是谁的控件、控件类型对不对）；抢前台之前先等用户停手；用完把前台还回去。
- **独占。** 全机同一时间只有一个进程在动微信（文件锁）。
- **掩码。** 名单外的会话名、预览、消息，在输出和日志里都是 `S(长度#哈希)`。发送记录只存正文的哈希。要原文得显式配置 `privacy.expose_names`。
- **令牌。** 引擎给的令牌只在环境变量和状态目录的 `gateway.json`（权限 0600）里，不进日志，不进给智能体看的结果。

## 几条硬约束

**监不监控由启动方式决定，不由配置决定。** 被工具调用拉起来的待命服务不读微信的会话列表，一个字节都不读。想让它一直盯着消息，走引擎的开关，或者 `deskop monitor on`。

**常驻服务不在自己的进程里截图，用截图助手。** 这台机器（macOS 26.4）上，截图不直接找窗口服务器，而是经系统的 `replayd`，它按可执行文件的路径认客户端。同一个可执行文件的两个进程都截过图，就会互相把对方顶掉：后到的那个每次截图要卡满 30 秒才失败。几个虚拟环境共用同一个 Python 解释器，所以"常驻服务在自己进程里截图"会把 digital-life 自己的截图也一起拖住。现在的做法：每截一帧起一个单独编译的小程序，截完就退，不和任何常驻的 Python 进程冲突；像素和进程内截图逐点一样，一帧 0.1 秒左右。真机上验过：服务在跑并且读过之后，同一个解释器的别的 python 进程截图 0.005~0.04 秒（以前 30 秒才失败）。查证记录在设计笔记（工作区 `wechat-desktop-operator/PERCEPTION.md` 第 11 节），没有随模块放进仓库。

**常驻服务只归一个。** 第二个起不来（独占锁），会告诉你谁占着。

**锁屏时什么都做不了。** 应用锁屏后无障碍树只剩窗口壳。`status` 会明说"屏幕锁定"。无人值守要把系统的自动锁定关掉。

**切会话没有后台做法。** 要等用户 3 秒没碰键盘、半秒没动鼠标，微信到前台 1~2 秒，再把前台还回去。用户一直在用电脑就返回 `busy`。

**读一个会话会清掉它的未读。**

## 配置

状态目录默认是 `~/Library/Application Support/desktop-operator`（`DESKOP_HOME` 或 `--home` 可改）。`deskop config init` 生成一份 `config.json`，没写的用默认值：

```json
{
  "send":     {"allowlist": ["文件传输助手"], "mode": "assist", "per_chat_min_interval_s": 3, "per_minute": 10, "per_hour": 60, "per_day": 200},
  "events":   {"allowlist": ["文件传输助手"], "poll_interval_s": 0.5, "debounce_s": 1.5},
  "foreground": {"allowed": true, "idle_keyboard_s": 3, "idle_mouse_s": 0.5, "idle_wait_timeout_s": 60},
  "privacy":  {"expose_names": false, "trace_text": false},
  "apps":     {"allowlist": [], "menu": false},
  "auto_release_s": 120
}
```

- `send.mode`：`assist` 是名单内直接发、名单外要人放行；`deny` 是只读，谁都不能发。
- `foreground.allowed` 设成 `false`：完全不抢前台，于是只能在已经开着的会话里发。
- `apps.allowlist` 里写应用名或 bundle id；按菜单项另有一把锁 `apps.menu`，默认关着。
- `auto_release_s`：我们切过去的会话，多少秒没人动就切回去；`0` 是不自动切回。
- 改完配置要重启常驻服务才生效：`deskop stop-service`。引擎托管时它会由引擎重新拉起；待命的下一次调用再起。

配置放在模块自己的状态目录，不放在引擎的模块数据目录：常驻服务有两种启动方式，两边必须读到同一份配置，所以 `module.yaml` 里 `config_schema` 留空。

状态目录里还有：`sends.jsonl`（每条发送记录，幂等和配额恢复靠它）、`inbox.jsonl`（入站事件，先落盘再推）、`push.json`（事件推到哪儿了）、`gateway.json`（人自己开监控时引擎给的令牌）、`trace.jsonl`（每一步的轨迹，默认只有掩码和计数）、`grants.json`（放行过的会话和应用）、`service.log`、`STOP`。引擎托管时进程的输出另有一份：`config/module_data/deskop/connector.log`，模块中心的详情页能看它的尾部。

## 没验的、做不了的

- **真实来消息的整条链路没验。** 监听、落盘、推给网关的每一段都测过，但还没等到一条真的消息从手机发进来、实例被叫醒。
- **被 digital-life 打包后的应用拉起时的权限归属。** 从仓库启动的开发引擎和 ZCode 的终端里验的；打包应用的"责任进程"是它自己，要单独给辅助功能和录屏权限（截图助手那时也算它拉起的）。
- **按菜单项**会出声，没按过。
- **截图助手用的是系统标成"已弃用"的老截图接口。** macOS 15 起不再推荐，现在按 macOS 14 的目标编译还能用。哪天系统真把它拿掉，要在助手里换成 ScreenCaptureKit：只改助手这一个文件，外面不动。
- 事件里的"发送者"是从预览按冒号拆出来的，私聊的内容里带冒号会拆错，原文在 `preview` 字段。
- 预览只有开头一段；全文只在当前打开的会话里读得到。

## 目录

```
desktop-operator/
  module.yaml events.yaml     模块声明：给引擎读的那一个文件，加事件类型的定义
  deskop                      入口：命令行、常驻服务、MCP 服务都从这里进
  skills/mac_desktop_operator/  操作手册：SKILL.md 总册，references/ 三本分册
  src/desktop_operator/
    service/operator.py       对外的门：谁能做什么、掩码、急停、监控开关、自动切回
    service/ipc.py            本地套接字
    service/mcp_server.py     MCP 服务；mcp_tools.py 是工具登记表；launch.py 把服务拉到后台
    apps/wechat/driver.py     微信流程；host.py 是真机装配
    events/                   入站：watcher.py 监听，inbox.py 落盘，gateway.py 连引擎，pusher.py 推事件
    appops.py                 任意应用；front.py idle.py keys.py click.py axact.py 是原语
    safety/                   policy.py 名单与配额；state.py 急停、记录、锁、轨迹
    cli.py                    deskop
  src/wechat_perception/      只读感知；截图助手是它里面的 native/capture.c，见 PERCEPTION.md
  tests/                      326 个测试，不依赖 macOS 框架（假的微信、假的机器事实、假的引擎）
  scripts/mcp_smoke.py        MCP 联调：用官方客户端走一遍，--send 才真发一条
```

```bash
cd <仓库根目录>
.venv/bin/python -m pytest modules/desktop-operator/tests
.venv/bin/python modules/desktop-operator/scripts/mcp_smoke.py            # 只读联调；加 --send 才真往文件传输助手发一条
```
