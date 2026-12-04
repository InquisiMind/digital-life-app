# 模块接入指南

一个目录、一份声明，从模块中心装进去，引擎那边不用改代码。设计在 `specs/ecosystem-module-mechanism.md`（§0.3 声明、§0.5 对接标准、§0.7 目录形态），本文是照做的那一份。

第一个照这条路装进去的是 deskop（Mac 电脑操作，`modules/desktop-operator/`）。要接新模块，照它的目录抄最快。

## 一、目录长什么样

```
modules/<名字>/
├── module.yaml      唯一声明。装之前引擎只读它，不执行模块的任何代码
├── events.yaml      可选：事件类型的定义，和 config/event_types.yaml 同形
├── skills/          可选：捆绑技能，每个一个目录，里面是 SKILL.md
├── …                连接器程序、MCP 服务、命令行，随作者
└── tests/           作者自己的测试，引擎不跑
```

放在仓库的 `modules/` 下，模块中心的「从目录安装」会把它列成候选；放在别处就填路径。

## 二、module.yaml

```yaml
name: deskop                  # 必填。同时是模块 ID 和事件的命名空间
version: 0.1.0
author: zhp
description: 一两句话，写给智能体看的：这个模块干什么
runtime:
  kind: external              # external（独立进程）| none（只有声明）| inprocess（仅引擎自己的模块）
  run_mode: managed           # managed：引擎拉起并监督 | manual：用户自己跑
  run: ./deskop serve         # 启动命令。相对路径按模块目录算；工作目录就是模块目录
  restart: {max_backoff: 60s} # 可选：崩溃后重拉的退避上限，默认 60 秒
events: [deskop.wechat_message]   # 这个模块会发的事件类型。可以空
auth:
  rate_limit: 120             # 每分钟最多发多少条，默认 60
config_schema: []             # 业务参数，有则详情页自动出现配置表单
tools:
  - mcp: deskop               # 随模块装的 MCP 服务
    transport: stdio          # stdio | http（写了 url 就默认 http）
    command: ./deskop         # 相对模块目录
    args: ["mcp"]
    # open_via: <裸工具名>     # 可选：工具组的开门工具。十来个工具别设，见下面"工具组"
  - mcp: town                 # 只写名字：引用一个别处已经配好的服务，安装时不碰它
cli: ./deskop                 # 可选：模块自带的命令行，详情页展示
```

| 字段 | 要不要 | 说明 |
|---|---|---|
| `name` | 必填 | 小写字母、数字、连字符。模块 ID 由它来，事件类型必须以 `<name>.` 开头 |
| `version` `author` `description` | 建议写 | `description` 是给智能体看的 |
| `runtime.kind` | 有 `run` 时可省，默认 `external` | 第三方模块只能 `external` 或 `none` |
| `runtime.run_mode` | 有 `run` 时可省，默认 `manual` | 引擎不替作者决定去拉起一个进程，要托管就明写 `managed` |
| `runtime.run` | 托管时必填 | 首个词是模块目录下的文件就解析成绝对路径，否则交给 `PATH` |
| `runtime.restart.max_backoff` | 可选 | `60`、`60s`、`2m`、`1.5h` 都行，归一成秒 |
| `events` | 必填，可以是空列表 | 每项是类型 ID，或带定义的映射 `{id, display_name, payload_schema, wake_prompt, …}`。也可以写进 `auth.emit`，二选一 |
| `auth.rate_limit` | 可选 | 整数，每分钟 |
| `config_schema` | 可选 | 每项 `{key, type, default, title}`，`type` 决定控件 |
| `tools` | 可选 | 每项一个 MCP 服务，见第六节 |
| `cli` | 可选 | 相对模块目录的路径 |

`events` 只写 ID 时，定义从 `events.yaml` 里拿：

```yaml
event_types:
  deskop.wechat_message:
    display_name: 微信来消息
    payload_schema: {kind: string, chat: string, text: string}
    wake_prompt: "微信「{chat}」来消息了：{text}"    # 实例被叫醒时看到的话，花括号里是 payload 的字段
```

声明读不通时预览会逐条说出原因，安装按钮不会亮。

## 三、运行时契约

托管的进程照这七条做，就能跟着引擎走。和规范 §0.5 是同一份话。

1. **拿凭据**：引擎拉起时给下面这些环境变量，同时在数据目录放一份同样内容的 `connection.json`。

   | 变量 | 内容 |
   |---|---|
   | `DL_MODULE_TOKEN` | 令牌。发事件时当 Bearer 用。别写进日志 |
   | `DL_GATEWAY_URL` | 引擎地址，形如 `http://127.0.0.1:8642` |
   | `DL_MODULE_DIR` | 模块的数据目录 `config/module_data/<模块ID>/` |
   | `DL_PYTHON` | 引擎自己用的解释器。拉起 MCP 服务的进程时也带。用 Python 写的模块，启动脚本拿它兜底：打包版的运行目录里没有 `.venv`，写死找 `.venv` 的脚本在壳里起不来 |

2. **拿业务参数**：`<DL_MODULE_DIR>/config.json`，引擎按 `config_schema` 写，模块只读（见第七节的例外）。
3. **发事件**：`POST <DL_GATEWAY_URL>/module-gateway/v1/events`，请求体 `{"type": "<类型>", "payload": {...}, "instance": "*"}`，头 `Authorization: Bearer <令牌>`。`instance` 填 `*` 是送给所有订阅了这个类型的实例，模块不用记实例编号。回话：

   | 状态 | 意思 | 模块该怎么办 |
   |---|---|---|
   | 201 | 收下了 | — |
   | 401 | 令牌无效 | 停。多半是被撤销或轮换了 |
   | 403 | 模块被停用，或这个类型没授权 | 停。开关在引擎手里 |
   | 404 | 引擎里没登记这个类型 | 停。先从目录装 |
   | 422 | payload 不合格 | 停。是模块自己的毛病 |
   | 429 | 超过 `rate_limit` | 过一会儿再发 |
   | 409 | 没有订阅的实例在线，或被管道拒了 | 这一条跳过，别堵着后面的 |
   | 连不上、5xx | 引擎不在 | 攒着，退避重试 |

4. **日志**：标准输出和标准错误引擎全收，落 `<DL_MODULE_DIR>/connector.log`。模块中心详情页能看尾部，接口是 `GET /api/modules/<id>/logs`。
5. **退出码**：`0` 是自己要停，引擎不重拉；非 `0` 是崩溃，引擎退避重拉（1 秒起翻倍，到 `restart.max_backoff` 为止）；一起来就死、连续 5 次，熔断成 `failed`，等人来点「重启进程」。跑够 60 秒再崩的不算连续失败。
6. **停止**：引擎先发 `SIGTERM`，5 秒内没退就 `SIGKILL`。收到 `SIGTERM` 就该收摊，退出码用 `0`。
7. **别的东西**：工作目录是模块目录；标准输入是空的，别去读；语言不限，能跑进程、能发 HTTP 就行。

进程的状态在模块中心看得到：

| 状态 | 意思 |
|---|---|
| 待拉起 | 登记了，还没轮到 |
| 运行中 | 进程在 |
| 崩溃，等待重拉 | 非 0 退出，在退避 |
| 熔断，已停止重试 | 连续 5 次一起来就死。详情页「重启进程」复位 |
| 已自行退出 | 自己退了（退出码 0）。开关还开着，但引擎不重拉；「重启进程」或保存配置会再拉起 |
| 已停止 | 开关关了 |
| 缺凭据，未拉起 | 令牌被撤销了。轮换后恢复 |

## 四、装进去

三条路，走的是同一套接口：

- **模块中心**：设置 → 事件与模块 → 添加模块 → 从目录安装 → 选候选（或填路径）→ 看授权项 → 确认安装。
- **命令行**：`digital-life module install modules/<名字>`（先 `digital-life module preview <路径>` 只看不动）。
- **接口**：`POST /api/modules/preview` 和 `POST /api/modules/install`，传 `{"path": "<目录>"}`。候选清单是 `GET /api/modules/discover`。

确认之后引擎按顺序做六件事：

1. 登记或者更新。**重复安装等于更新声明，令牌不变。**
2. 写 `connection.json`。第一次安装才有令牌，页面上只显示那一次。
3. 事件类型并入注册表。
4. 声明里的 MCP 服务写进 `config/local.yaml` 的 `mcp.servers`，带一个 `module` 标记，立刻热载。
5. 捆绑技能进技能查找链。
6. 托管而且启用的，立刻拉起。之后随引擎启动和停止。

卸载是反着来：停进程、撤掉本模块声明的 MCP 服务（只引用的不动）、清凭据、删记录、注销事件类型、清数据目录。

**什么时候生效**。引擎是「主进程 + 每个实例一个执行进程」，工具表和事件类型表每个进程各一份、启动时按文件装。主进程收到安装请求，自己的两张表当场改；各实例进程在**下一拍唤醒开始前**对一次账（读三份小文件，没变就过去），变了才把新工具、新事件类型、改过的模板跟过来（`infrastructure/registry_sync.py`）。所以装完不用重启引擎，也不用重启实例：实例下一次醒来就看得见。技能不走这条路，查查找链时现读。

对账的两条规矩，写模块时用得上：

- 工具按 server 增量对：新加的、改过的 server 重新枚举，没动的一个都不重连；从配置里删掉的 server 注销工具。
- 枚举不起来的 server 记一笔，同一份配置不会每拍重试：隔一分钟再试，连着失败就一次比一次稀（最长五分钟一次）；配置文件再变过（比如在设置页再保存一次）马上重试。模块比引擎起得慢、中途停过一会儿，都能自己跟上来。

## 五、开关、令牌、配置

- **开关**在模块中心。关：停进程，网关拒收它的事件。开：按登记表现状拉起。
- **令牌**可以轮换（写新的 `connection.json`，托管的重启）和撤销（清凭据，进程停，重拉的条件没了）。
- **配置**：`config_schema` 声明了什么，详情页就有什么表单。保存写 `config.json`，内容变了才重启进程。

## 六、工具

工具是 MCP 服务带进来的。声明在 `tools` 里的服务，装的时候写进引擎配置，工具名是 `mcp_<服务名>_<工具名>`，归属标记是这个模块。哪个实例能用，还是照引擎原来的规矩：在实例的工具面（toolset、白名单）里放行。

几个可以随声明的键：

| 键 | 作用 |
|---|---|
| `open_via` | 工具组的开门工具，见下 |
| `exclude_tools` | 不注册这个服务里的哪几个工具 |
| `description_notes` | 给个别工具补说明（键是工具的裸名） |
| `instance_hidden` `service_only` | 和手工配置 MCP 服务时的同名键一样 |

**工具组**。一个服务带十来个工具时，每个实例的工具面上都挂着它们，说明占上下文。`open_via` 让它们平时只露一个：开门工具照常可见，其余的只在开门工具调通之后才放进这一轮的可用面，这一场唤醒内有效。"调通"的信号是开门工具这一次的结果最外层带 `preview: true`；没有 `preview`（没调通）就把放出去的收回来。这是引擎已有的"条件暴露"（V6）：`rest` 给出睡前提示卡之后放出 `record_thought`，用的是同一个信号，没有新机制。

**什么时候别用。** 智能体翻工具清单只能按名字点查，门后的工具它不知道存在。所以开门工具得是"用户绕不开的那一个"：用户问什么都会先经过它。2026-12-04 壳上实测的反例：Mac 电脑操作模块把 `wechat_status` 设成开门工具，问微信的事没问题；让它去看网易云音乐的菜单，它找不到门后的 `app_menus`，改走命令行了。十来个工具就别设，默认全部可见；真有几十个再考虑，并且开门工具的名字要让人一眼看出"调了它能放出什么"。

```yaml
tools:
  - mcp: deskop
    transport: stdio
    command: ./deskop
    args: ["mcp"]
    open_via: status          # 工具的裸名，不是 mcp_<服务名>_status
```

`command` 是直接执行的程序，不经 shell：写程序本身，参数写进 `args`（连参数一起写在 `command` 里也行，会归到 `args` 前面）。`runtime.run` 才是交给 shell 的命令行。相对路径在安装时都换成绝对路径。

## 七、技能和配置放哪

- **技能**：`skills/<技能名>/SKILL.md`，和引擎自己的技能同一个格式（frontmatter 里 `name`、`description`）。装了就在查找链里；实例要用，在它的 `app.yaml` 的 `skills:` 里写上名字。
- **配置的例外**。规范说业务参数放 `<DL_MODULE_DIR>/config.json`，由引擎代存。有一种模块不要这么做：它的进程既会被引擎托管拉起，也会被别的东西按需拉起（比如每次工具调用）。两种启动方式必须读到同一份配置，而按需拉起的那个进程拿不到 `DL_MODULE_DIR`。这种模块把配置放自己的状态目录，`config_schema` 留空。deskop 就是这样。

## 八、管理面接口

| 方法与路径 | 做什么 |
|---|---|
| `GET /api/modules` | 列表，带进程状态、工具数、技能 |
| `GET /api/modules/discover` | `modules/` 下的候选，声明读不通的也列，带原因 |
| `POST /api/modules/preview` | 读声明，返回授权项。不改任何东西 |
| `POST /api/modules/install` | 从目录安装 |
| `PATCH /api/modules/{id}` | `{"enabled": true/false}`：开关 |
| `POST /api/modules/{id}/restart` | 重启托管进程 |
| `GET /api/modules/{id}/logs` | 日志尾部 |
| `POST /api/modules/{id}/rotate` `…/revoke` | 轮换、撤销令牌 |
| `GET` `PUT /api/modules/{id}/config` | 读、存业务参数 |
| `DELETE /api/modules/{id}` | 卸载 |
| `POST /module-gateway/v1/events` | 模块发事件的网关 |

命令行是同一套：`digital-life module list|status [id]|preview <路径>|install <路径>|enable <id>|disable <id>|uninstall <id>`。端口不是默认值时，`--api-port` 写在 `module` 后面、子命令前面（`digital-life module --api-port 8642 list`）。

## 九、排错

| 现象 | 先看哪 |
|---|---|
| 预览报错 | 报错就是原因，逐条改 |
| 装了没起来 | 列表里的进程状态；详情页的日志尾部 |
| 一起就熔断 | 日志尾部多半是找不到解释器、缺权限。工作目录是模块目录，相对路径从那里算。Python 模块的启动脚本别写死找 `.venv`，兜底用 `DL_PYTHON`（源码仓库里跑才是 `.venv`） |
| 状态是待凭据 | 令牌被撤销过，轮换一下 |
| 事件发了没反应 | 模块开关、类型在不在授权书里、实例有没有订阅这个类型（409 就是没人订阅） |
| 装完了实例还说没有这个工具、不认识这个事件类型 | 实例进程日志里找 `MCP tools synced` 和 `EVENT_TYPES_SYNCED`（每拍唤醒前对账时打的）。没有：看下一行 |
| 对账时 server 枚举失败 | 日志里 `MCP sync server <名字> failed`。修好之后最多等五分钟，实例自己会再试；想马上试，在设置页把 MCP 配置再保存一次 |
| 实例看不到工具 | 实例的工具面放行 `mcp` 这个 toolset 没有；带 `open_via` 的先调开门工具 |
| 实例不用模块的工具，改走命令行 | 工具是不是藏在开门工具后面了（`open_via`）。模型只能按名字点查，门后的它找不到；十来个工具就别设 |
| 实例用不了技能 | `app.yaml` 的 `skills:` 里写了没有 |

## 十、照着 deskop 抄的清单

1. 建目录 `modules/<名字>/`，写 `module.yaml`，`events` 只写 ID，定义放 `events.yaml`。
2. 进程启动时读三个环境变量；没有令牌就当自己是按需拉起的，照常干活。
3. 事件先落盘再发，连不上就攒着；401、403、404 停下来，把原因留给用户看。
4. `SIGTERM` 里收摊，退出码 `0`；想被重拉就用非 0。
5. 有 MCP 服务就写进 `tools`。十来个工具别设 `open_via`，默认全部可见；真有几十个再考虑（见上面"工具组"）。
6. 写一本 `skills/<名字>/SKILL.md`，标清哪些真机验过。
7. 最小可装的样例在 `tests/test_module_install.py` 的 `make_module`，三十行。
