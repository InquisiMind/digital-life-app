# Tasks: 小镇沙盒（Town Sandbox）

**Input**: `specs/006-town-sandbox/spec.md` and `plan.md`
**Branch**: `006-town-sandbox` | **Mode**: lightweight

## Format

Use `- [x] T001 [P?] [US?] Action with exact path and observable completion`.
Mark `[P]` only when tasks touch different files and have no dependency.

## Phase 1: Confirm Scope and Safety

- [x] T001 Re-read `specs/006-town-sandbox/spec.md`、`plan.md`、`.specify/` constitution 与受影响的 current-system 文档；确认 `modules/` 是与基座五层平行的新顶层目录，互不 import
- [x] T002 确认分支上既有未提交改动（143 项）原样保留；记录受影响契约：事件类型 `town.event`、MCP server `town`、身份头 `X-DL-Instance`、实例 `app.yaml` 可选键 `town`；运行时数据只落 `modules/town/data/` 与模块新建的 `apps/<uuid>/`
- [x] T003 确认验证命令：`.venv/bin/python -m pytest tests/town tests/test_agent_definition_l4.py tests/test_mcp_caller_identity.py`；回归 `pytest tests/test_module_gateway.py tests/test_event_subscription_gate.py tests/test_instance_tool_filter.py tests/test_architecture_layers.py`
- [x] T004 For Python changes, load project Python coding, testing, and review standards（`.agents/skills/python-development/`）

## Phase 2: Tests and Contract Guards

- [x] T005 [P] `tests/test_agent_definition_l4.py`：FR-014——`apps/<iid>/persona/L4_PROMPT.md` 存在时 read_l4 返回文件内容，缺失时回退默认；服务路径行为不变
- [x] T006 [P] `tests/test_mcp_caller_identity.py`：FR-046——mcp handler 读 `get_app_instance_id()` 随调用转发；`call_server_tool` 以 headers 携带 `X-DL-Instance`；无实例上下文时不带头（行为与今天一致）；工具参数与名称不携带身份
- [x] T007 [P] `tests/town/test_spec_schema.py`：内置 `xiwang.yaml` 通过校验；缺四要素/非法条件/坏坐标给出可读错误列表（FR-001/002/004）
- [x] T008 [P] `tests/town/test_world_kernel.py`：距离档位阈值（≤1.0 清楚/≤2.5 模糊/≤4.0 只有声音，喊×1.5）；同输入降质 100% 一致、模糊档实词保留率 ≤50% 且带「隐约听到{来处}…」前缀（SC-005）；驱动力衰减与情绪回落/身体→情绪映射；对抗同种子同结果（FR-038）与情绪 ±2 修正；阶段阈值推进与结局优先级（讨伐>陷落>封印>僵持）
- [x] T009 [P] `tests/town/test_service.py`（假引擎 HTTP + 临时目录）：draft 校验循环（不合格重试 ≤3、失败不留半份）；init 原子性（第 5 个居民失败 → 前 4 个回滚、残留 0，FR-008）；reset 保留居民与记忆；restart 重建居民；dissolve 先存档后删除、存档失败中止（FR-009/010）
- [x] T010 [P] `tests/town/test_channel.py`：路由按坐标与声音模式分档、压低声音仅对象听得清（FR-020/021/024）；每听者一份、听不到的不出现在其任何上下文（FR-025）；居民互说不即时唤醒、收件箱合并不丢（FR-023 及边缘）

## Phase 3: Implementation by User Scenario

### 基座补齐（先于一切故事）

**Independent verification**: `pytest tests/test_agent_definition_l4.py tests/test_mcp_caller_identity.py` 全绿

- [x] T011 [P] `domain/identity/agent_definition.py`：read_l4 增加实例回退分支——`apps/<iid>/persona/L4_PROMPT.md` 存在则整段替换（FR-014），服务路径不变
- [x] T012 [P] `interfaces/tools/mcp_tools.py` + `infrastructure/mcp_client.py`：handler 取 `get_app_instance_id()`（与 `express_to_human` 的发送者标注同模式）；`call_server_tool(..., caller=…)` 经 `streamablehttp_client(url, headers={"X-DL-Instance": iid})` 携带（FR-046，按次建连 SDK 原生收 headers）；无身份时不带头
- [x] T013 跑 T005/T006 与四个回归测试，全绿

### User Scenario 1 - 一句话定义世界 (Priority: P1)

**Independent verification**: `pytest tests/town/test_spec_schema.py`；draft 工具对一句话产出通过校验、可手改的规格

- [x] T014 [US1] `modules/town/town/spec/schema.py`：规格数据结构 + JSON Schema（设定/背景/地点带坐标/公共规则/数值定义/阶段与结局/居民四要素/行动路径/触发事件/作息/通用事件）
- [x] T015 [US1] `modules/town/town/spec/loader.py`（读取+校验，错误聚合为可读列表）与 `spec/conditions.py`（条件表达式安全求值：world.x、day、need、at… 白名单 AST）
- [x] T016 [US1] `modules/town/town/spec/builtin/xiwang.yaml`：勇者小镇·曦望镇——8 居民（含魔王瓦尔与行动路径）、世界值 封印/安定/威胁、阶段 平静→异变→现身、四结局带优先级
- [x] T017 [US1] `modules/town/town/generate.py`：OpenAI 兼容 chat completions → YAML → Schema 校验 → 带错重试 ≤3；凭据取模块配置
- [x] T018 [US1] `modules/town/town/mcp_server.py`：draft / list / status 建镇工具（对所有无白名单实例可见）

### User Scenario 2 - 初始化并看着居民生活 (Priority: P1)

**Independent verification**: 手写规格 init 8 居民 ≤2 分钟全部可唤醒；页面见位置/数值/行动记录（SC-002/010）

- [x] T019 [US2] `modules/town/town/engine/provision.py`：批量创建居民（每人 5 文件：`app.yaml`[active:false、sort_order:900、town 归属键、whitelist=五行动工具+记忆+休息、prompts_override.town.event]、`secrets.env` 复制建镇者密钥、`event_subscriptions.yaml` 只订 town.event、`persona/LIFE_PERSONA.md`、`persona/L4_PROMPT.md`）；任一失败回滚已建（FR-007/008）；激活走 `/api/system/instances/{iid}/active`
- [x] T020 [US2] `modules/town/town/engine/{http,gateway,mcp_register}.py`：`POST /api/modules` 登记 town.event（频控 600/分，令牌存 data/token）与 `PUT /api/system/mcp-servers/town`，幂等；事件按人错峰投递、被拒补发不丢
- [x] T021 [US2] `modules/town/town/world/{state,clock,needs,emotions,machine,events}.py`：WorldState/ResidentState；时钟 1 日=10800s 五时段、暂停不计、倍率、5s tick（FR-011）；驱动力/情绪规则（FR-032/033/036）；状态机骨架（FR-037/040）
- [x] T022 [US2] `modules/town/town/store.py`：SQLite（WAL）唯一数据访问点——规格、运行态、话语、收件箱、客观记录、路径进度；事件状态可初始化可重置（FR-018）
- [x] T023 [US2] `modules/town/town/service.py` 与 `__main__.py`：init/reset/restart/dissolve/advance 编排；启动即注册、起 MCP+页面、时钟循环；重启后清理上次中断的半成品（边缘）
- [x] T024 [US2] `modules/town/town/engine/prompts.py`：唤醒文案 `{headline}\n\n{body}`，按「身体、情绪、所在与所听、故事进度」组织（FR-035）；通用事件七类只走 town.event（FR-015/016/017）
- [x] T025 [US2] `modules/town/town/web.py` 与 `static/index.html`：地图+居民位置+居民卡（公开字段）+控制条；3s 轮询

### User Scenario 3 - 以小白身份进入并对话 (Priority: P1)

**Independent verification**: 当面问话 ≤1 分钟回应；抽查提示词与工具面 0 出戏（SC-004/006）

- [x] T026 [US3] `modules/town/town/world/{distance,degrade,speech}.py`：通道存客观原话（FR-019）；路由按坐标+声音模式；降质种子=话语序号，每非标点字符 p=0.4 保留、数字→几、连空→……（FR-020/021/022/024）
- [x] T027 [US3] `modules/town/town/mcp_server.py`：look/go/say/do/give 五工具（FR-026~030），说明与返回含「听不清，走近才能听清」；调用者身份取 `X-DL-Instance`（FR-046）；非法行动给可理解原因（FR-031）
- [x] T028 [US3] `modules/town/town/engine/gateway.py`：用户当面发言即时投递该居民（FR-023）；居民互说入收件箱不唤醒
- [x] T029 [US3] 用户角色：无实例，页面建立名字/身份/数值，走听说做事经 service（FR-041）；附近无人时提示（边缘）
- [x] T030 [US3] 入戏审查：L4 覆盖/人格/工具描述 0 处「人类/主人/向人类表达」，对居民一律「发言」（FR-013）；用 T005 之外的抽查断言固化

### User Scenario 4 - 剧情推进到结局并重开 (Priority: P2)

**Independent verification**: 缩短剧本（低阈值、少天数）跑到结局；重开后世界值/事件 100% 回初始

- [x] T031 [US4] `world/machine.py`：行动路径步进（条件判定，完整路径只有本人知道）；对抗「攻+骰 vs 防+骰」，种子=(镇 id,记录序号,参与者)，情绪 ±2，双方收结果（FR-039）
- [x] T032 [US4] 阶段推进：世界值越阈值→异变事件全体通知（FR-040）；结局按优先级取一，时钟停止不再发行动事件；14 日到期记僵持
- [x] T033 [US4] restart：重建居民实例（记忆清零）、世界值/事件回初始；运行中改规格不生效并页面提示（边缘）

### User Scenario 5 - 批量管理与存档 (Priority: P2)

**Independent verification**: 解散后实例/进程残留 0，存档完整可恢复（SC-008）

- [x] T034 [US5] 暂停/继续/调速（暂停期顺延时段边界，FR-011）；reset（世界回初始、居民与记忆保留，FR-009）
- [x] T035 [US5] dissolve：先逐个 `GET /api/system/instances/{iid}/export` 存 `data/archives/`，全部成功才逐个 `DELETE`；任一失败中止删除；有居民正在醒来则等待或超时（边缘）

### User Scenario 6 - 导演视角 (Priority: P3)

**Independent verification**: 默认页面搜不到魔王秘密；打开开关可见完整设定与客观记录流

- [x] T036 [US6] 页面开关 + `/api/town/*` 视角参数：默认只出公开字段（FR-044）；导演视角出秘密、路径进度与客观记录（FR-043 关系字段）

## Phase 4: Documentation and Delivery

- [x] T037 `modules/town/README.md`：注册、启动（`run.sh` 用仓库 .venv）、建镇→初始化→进入→重开→解散流程、故障排查（令牌只显一次/频控/端口）；模块 `.gitignore` 排除 `data/`
- [ ] T038 文档路由：目标文档在盘上不存在（仓库已知缺失：docs/* 多被 gitignore）——模块文档以 `modules/town/README.md` + `specs/006-town-sandbox/` 为准；待基座文档重建时补「外置模块」一节
- [x] T039 For Python changes, run focused pytest：`pytest tests/town tests/test_agent_definition_l4.py tests/test_mcp_caller_identity.py`，再跑四个回归测试
- [x] T040 Re-check constitution：基座仅 FR-014/FR-046 两处改动；`tests/test_architecture_layers.py` 仍绿；SC-001~010 逐条对照记录证据
- [ ] T041 验证运行（zhp 在场）：起引擎与模块，跑一个游戏日（8 居民、对话通道、页面观察），记录 SC-003/009 实测值
- [ ] T042 Report changes, verification, remaining risks, and artifact lifecycle decision（不提交——分支上的提交需 zhp 明确要求）

## Dependencies

- T011–T013（基座）先于 US2/US3 的一切实现。
- T014–T018（US1）先于 init；T019 起依赖规格可加载。
- T026–T028（通道与工具）依赖 T021 的世界状态与 T022 的存储。
- 每个故事先过自己的 Independent verification，再进 Phase 4。
