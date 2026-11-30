# Implementation Plan: 小镇沙盒（Town Sandbox）

**Branch**: `006-town-sandbox` | **Date**: 2026-11-29 | **Spec**: [spec.md](spec.md)
**Input**: Feature specification from `specs/006-town-sandbox/spec.md`
**Mode**: lightweight — 本文件只含技术基线与必过检查，不做 research / data-model / contracts 分册。

## Summary

用户一句话定义一个世界，系统把它初始化成若干「居民实例」（普通的 Digital Life 实例），在一个隔离沙盒里按作息和事件自主行动；用户以「小白」角色进入，居民不知道用户是人类。

技术路线：一个外置模块（独立进程 `modules/town/`）承担世界内核、对话通道、页面与引擎对接；居民是普通实例，由基座提供唤醒、记忆与休息；基座只改两处——让普通实例也能用 `persona/L4_PROMPT.md` 整段替换生命周期提示词（FR-014）；MCP 工具调用附带调用者身份（FR-046，与发言工具的发送者标注同模式，zhp 2026-11-29 拍板）。

## Technical Context

**Language/Version**: Python 3.12（仓库 `.venv`），不新增第三方依赖
**Primary Dependencies**: `mcp`（官方 SDK，FastMCP + Streamable HTTP，已在 `.venv`）、`aiohttp`/`httpx`（引擎对接与模型调用）、`PyYAML`、`jsonschema`、标准库 `sqlite3`
**Storage**: `modules/town/data/town.db`（SQLite，WAL）；存档 `modules/town/data/archives/`；令牌 `modules/town/data/token`。整个 `data/` 不入 git。
**Testing**: pytest；模块测试在 `tests/town/`，基座改动测试在 `tests/test_agent_definition_l4.py` 与 `tests/test_mcp_caller_identity.py`
**Target Platform**: macOS 本机，单用户
**Project Type**: 外置模块（独立进程）+ 一处基座改动
**Performance Goals**: 页面状态刷新 ≤ 5 秒；用户当面问话在「台」空闲时 ≤ 1 分钟得到回应
**Constraints**: 每个居民每游戏日 ≤ 8 次唤醒；所有判定确定可复现；居民提示词与工具面零出戏
**Scale/Scope**: 一个镇、8 个左右居民、14 个游戏日一局

## Constitution Check

*lightweight：只做与本次改动相关的检查。*

- **架构边界**：基座五层不 import 模块；模块也不 import 基座（纯外部：HTTP + `apps/` 文件契约）。`tests/test_architecture_layers.py` 只查 `business.*`，新增顶层目录 `modules/` 不触发。
- **契约影响**：新增事件类型 `town.event`（经模块注册接口登记，不改基座事件文件）；新增机器级 MCP server `town`（写 `config/local.yaml`）；实例 `app.yaml` 新增可选键 `town`（标记归属，便于清理）；MCP 转发新增调用者身份头 `X-DL-Instance`（引擎加、小镇读，模型不填写也不可伪造）。
- **多实例**：居民实例 `sort_order: 900`，避免被当成默认实例；各自独立数据目录；共用一把模型密钥，限流时会一起停（已知，接受）。
- **运行时数据**：模块只写自己创建的 `apps/<uuid4>/` 与 `modules/town/data/`；解散先走导出接口再走删除接口；不触碰既有实例。
- **兼容性**：FR-014 只增加一个回退分支，服务级覆盖行为不变。没有工具白名单的实例（小满）会看到小镇工具——其中「建镇」工具正是给它用的。
- **验证**：纯函数单测（规格校验、降质、距离、驱动力、状态机）；引擎对接用假 HTTP 与临时目录；基座改动各有单测（`tests/test_agent_definition_l4.py`、`tests/test_mcp_caller_identity.py`）；回归 `tests/test_module_gateway.py`、`tests/test_event_subscription_gate.py`、`tests/test_instance_tool_filter.py`、`tests/test_architecture_layers.py`。
- **文档**：`modules/town/README.md`（注册、启动、使用）；特性文档在 `specs/006-town-sandbox/`。

## Project Structure

### Documentation (this feature)

```text
specs/006-town-sandbox/
├── plan.md              # 本文件
├── spec.md              # 需求规格
├── checklists/requirements.md
└── tasks.md             # 任务清单
```

### Source Code (repository root)

```text
modules/town/                     # 外置模块：小镇沙盒
├── README.md                     # 注册、启动、使用、故障排查
├── run.sh                        # 用仓库 .venv 启动
├── .gitignore                    # data/
└── town/                         # Python 包
    ├── __main__.py               # 入口：注册、启动 MCP 与页面、时钟循环
    ├── config.py                 # 环境变量与本地配置（引擎地址、端口、模型凭据、仓库根）
    ├── spec/                     # 世界规格
    │   ├── schema.py             # 规格的数据结构与 JSON Schema
    │   ├── loader.py             # 读取 + 校验，给出可读的错误列表
    │   ├── conditions.py         # 条件表达式的安全求值（world.x、day、has(item)…）
    │   └── builtin/xiwang.yaml   # 勇者小镇·曦望镇
    ├── generate.py               # 一句话生成：组装提示词 → 调模型 → 校验 → 重试
    ├── world/                    # 世界内核（纯函数、确定性）
    │   ├── state.py              # WorldState / ResidentState，由规格初始化
    │   ├── clock.py              # 游戏时钟：时段、暂停、调速
    │   ├── distance.py           # 坐标 → 听觉档位
    │   ├── degrade.py            # 占位符降质
    │   ├── speech.py             # 对话通道路由
    │   ├── needs.py              # 身体驱动力
    │   ├── emotions.py           # 情绪
    │   ├── rules.py              # 行动合法性、消耗、效果；对抗判定
    │   ├── machine.py            # 状态机：时钟、剧情、行动路径、结局、生命周期
    │   └── events.py             # 通用事件 → 出站事件
    ├── engine/                   # 与引擎的对接（有副作用）
    │   ├── http.py               # 引擎 HTTP 客户端
    │   ├── gateway.py            # 事件投递：轮流上台、错峰、重试
    │   ├── provision.py          # 批量创建/激活/存档/删除居民实例
    │   ├── mcp_register.py       # 登记 MCP server
    │   └── prompts.py            # 渲染人格、L4 覆盖、事件文案
    ├── store.py                  # SQLite：唯一的数据访问点
    ├── service.py                # 用例编排：draft / init / reset / restart / dissolve / advance / 用户动作 / 工具调用
    ├── mcp_server.py             # FastMCP：行动工具与建镇工具
    ├── web.py                    # 页面路由与 JSON 接口
    └── static/index.html         # 零构建页面

tests/
├── town/                         # 模块测试（conftest.py 把 modules/town 加进 sys.path）
└── test_agent_definition_l4.py   # 基座改动：实例级 L4 覆盖
```

**Structure Decision**: 单独的顶层目录 `modules/town/`，与基座五层平行、互不 import；测试沿用仓库的 `tests/`。

## Key Design Decisions

1. **居民 = 普通实例。** 每人 5 个文件：`config/app.yaml`（`active: false`、名字与角色、`sort_order: 900`、`model.follow_default`、`agent.reasoning_depth: quick`、无通道、不播种技能、`tools.whitelist` 只含五个行动工具与记忆工具、`town` 归属键）、`config/secrets.env`（复制建镇助手的模型密钥）、`config/event_subscriptions.yaml`（只订阅 `town.event`）、`persona/LIFE_PERSONA.md`、`persona/L4_PROMPT.md`。不写 `routines.yaml`（`routine` 不在放行名单，订阅闸会拦掉）；不写 `born_at`（不触发出生唤醒）。
2. **调用者身份**（替代初版「轮流上台」，2026-11-29 zhp 否掉时间窗猜测）。MCP 调用本身不带身份，但引擎知道调用者——唤醒按实例进行，`get_app_instance_id()` 现成（发言工具 `express_to_human` 的发送者就是这么标注的，`interfaces/tools/action_tools.py:523`）。桥接层把实例 ID 放进 HTTP 头 `X-DL-Instance`：`interfaces/tools/mcp_tools.py` 的 handler 读上下文传出；`infrastructure/mcp_client.py` 按次建连，`streamablehttp_client(url, headers=…)` 原生收 headers（SDK 1.30）。小镇在 MCP 入口套几行的 Starlette 中间件，把头读进 contextvar。模型不填写、不可伪造；居民可并行醒，无需任何释放定时器；小镇顺带获得按人限流与按人日志。
3. **对话通道。** 通道存客观原话；路由按说话者与听者的坐标距离与声音模式决定档位：平常 ≤ 1.0 清楚、≤ 2.5 模糊、≤ 4.0 只有声音；喊的阈值乘 1.5；压低声音只有对象听得清，同地点他人只知「在低声说话」。降质以话语序号为种子：模糊档每个非标点字符以 0.4 的概率保留，数字换成「几」，被挖掉的连续字符合并成「……」，再加「隐约听到{来处}有人好像在说：」的前缀。
4. **投递规则。** 时段到点、被搭话、世界异变、个体触发、对抗结果统一在居民下一次醒来时并入正文；只有用户当面说的话单独即时投递。事件类型只有一个 `town.event`，载荷是扁平的 `{kind, headline, body}`，唤醒提示词就是 `{headline}\n\n{body}`。
5. **时钟。** 快进：1 游戏日 = 10800 真实秒，五个时段各 2160 秒；暂停时长不计入；速度为倍率。连接器每 5 秒检查一次是否跨过时段边界。
6. **判定。** 随机数全部以 `(镇 id, 记录序号, 参与者)` 为种子；对抗为「攻 + 骰子」对「防 + 骰子」；情绪对攻防做 ±2 的修正。
7. **生成。** 走 OpenAI 兼容的 chat completions（与引擎同一个端点，凭据在模块配置里），模型只输出 YAML；用 JSON Schema 校验，不合格带错误重试，最多 3 次。
8. **页面。** 用 FastMCP 的自定义路由挂在同一个端口：`/` 页面、`/api/town/*` JSON 接口、`/mcp` 工具入口。页面每 3 秒轮询。
9. **模块登记。** 首次启动时：`POST /api/modules`（登记模块与 `town.event`，频控 600/分钟，令牌只显示一次，存到 `data/token`）；`PUT /api/system/mcp-servers/town`；二者都幂等。
10. **建镇工具对所有人可见。** `draft`、`init`、`list`、`status`、`reset`、`restart`、`dissolve` 不在居民白名单里，是给建镇助手（小满）用的；居民只看到 `look`、`go`、`say`、`do`、`give`。

## Complexity Tracking

无。唯一的基座改动（FR-014）是对既有约定的补全，不是新的抽象。
