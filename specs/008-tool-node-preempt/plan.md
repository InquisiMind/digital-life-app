# Implementation Plan: 工具节点抢占（慢工具让路）

**Branch**: `008-tool-node-preempt` | **Date**: 2026-12-17 | **Spec**: [spec.md](spec.md)
**Input**: Feature specification from `specs/008-tool-node-preempt/spec.md`（第一步范围 zhp 2026-12-17 确认；同日定「不设豁免」）
**Spec Kit Mode**: `full` · 设计产物：[research.md](research.md) · [data-model.md](data-model.md) · [contracts/](contracts/) · [quickstart.md](quickstart.md)

## Summary

小满等工具结果时，主人说什么都得等着——会话循环里「模型思考」那一段早就能被新事件打断重想，「等工具」这一段还是严格同步阻塞（2026-12-16 扫大盘七分多钟没回应就是它）。

做法是把「有人叫」这套响应策略从模型节点延伸到工具节点：

1. **让路**：工具派发到后台线程，主循环每 0.2 秒看一眼有没有清单内的新事件在排队。没有就一直等（行为与改造前逐条一致）；有就从那一刻起再给 3 秒，还没完就让它转后台，先回应主人。
2. **回执**：让路时给模型一张「执行中」回执，作为这次调用在对话记录里的那一条答复——原设计写的是「不是结果、不要重复发起」；2026-12-18 措辞调整成只说事实（zhp 定）；系统提示的常驻说明同日整个撤掉，见 tasks.md 的 T034、T035。
3. **回流**：后台跑完，结局（成功/失败/超时）作为一条独立的新事件 `tool_result` 送到模型手里——醒着就在下一次思考时带到，休息中会把它叫醒。消息只说事实：调用时间、调用入参、返回（zhp 2026-12-18 定的格式），不写行为指导。
4. **收尾**：让路的调用记进一张小表，重启后醒来对一次账，没结局的补「被重启打断」，结局没送出的补送。正常重启（整机停机把后台命令一并掐掉）时当场就按「被重启打断」记账，不当成工具失败（2026-12-18 真机实测补）。
5. **排队**（zhp 2026-12-17「做」）：后台名额（缺省 6）满了不卡人——再来的慢工具照样转后台，先排队等空位（先转后台的先上），回执写明在排队。

价值：主人在慢工具运行期间开口，最坏「3 秒 + 一次模型响应」就能得到回应（改造前等于工具的剩余运行时间）；而没人开口时，一切与改造前一模一样。

## Technical Context

**Language/Version**: Python 3（运行环境 3.12，`requires-python >= 3.11`）· 配置为 YAML · 第一步不改前端

**Primary Dependencies**（全部复用，无新增依赖）:
- `interfaces/tools/registry.py::ToolRegistry.dispatch`（后台线程里原样调用；它自己兜底所有异常、截断结果、发 `agent_step` 观测事件）
- 现成的「有人叫」信号：`domain/lifecycle/session_events.py` 信号池与跨进程标记 `peek_preempt_mark`
- 现成的事件通道：`domain/lifecycle/events.py::emit_event` → `_wake_or_inject`（叫醒 / 中途注入 / cron 兜底）
- 现成的会话中途注入与持久化：`AIAgent._inject_signalled_events`、`_inject_due_db_events`、`_consume_human_events`（write-then-show）
- `contextvars.copy_context()`（仓库已有三处同款先例）
- `SessionDB`（`check_same_thread=False` + 可重入锁 + WAL，可跨线程共用）

**Storage**: 实例 `state.db` 新增一张 `tool_jobs` 表（`CREATE TABLE IF NOT EXISTS`，无数据迁移）；结局事件走现有 `events` 表；超长结果正文落 `apps/<id>/data/tool_results/<job_id>.txt`

**Testing**: pytest（同步）；新测试三份 + 既有护栏回归；不做前端改动，无前端检查

**Affected Layers**: `domain/`（策略读取、事件常量、提示词文本）· `infrastructure/`（任务管理器、会话循环、会话库）· `config/`（事件种类 yaml）· `docs/design`

**Constraints**:
- 不动 zhp 在改的文件（`infrastructure/perception/web_voice.py`、`asr_tap.py`、`volc_sauc.py`、`interfaces/web/app-shell/settings.html`）。
- 功能关闭或清单为空时，派发路径必须与改造前逐字一致。
- 线程杀不掉：超时只能「收口结局、释放名额、丢弃迟到结果」，真实资源回收依赖工具自身超时。
- 回执与结局的落点必须过得了现有的配对清洗与悬空修复（结局不能挂同一个 `tool_call_id`）。
- （2026-12-18 作废）原计划往系统提示追加一个静态块——zhp「不要啥都往系统提示词塞」，整块撤掉，本功能不动系统提示。

## Constitution Check *(mandatory gate)*

- **Layer ownership and dependency direction**: **PASS** — 策略读取与数据类在 `domain/lifecycle/response_policy.py`（与原 `_load_preempt_kinds` 同层同职责）；提示词文本在 `domain/identity/system_prompts`；任务管理器与会话循环改动在 `infrastructure/ai`（`AIAgent` 本来就在这里，且已依赖 `interfaces.tools.registry`）。不新增跨层反向依赖。
- **Orchestration versus execution boundary**: **N/A** — 不动 `domain/orchestration`；工具执行仍在 `interfaces/tools`，调度循环在 `infrastructure/ai`。
- **Contract synchronization**: **PASS** — 新事件种类的生产者与全部消费者同批改动（yaml 条目、`_AUTO_CONSUME_SIGNAL_KINDS`、`_ALWAYS_PASSTHROUGH_KINDS`、`_render_signal_message`、巡检夹具），清单见 [contracts/tool-result-event.md](contracts/tool-result-event.md)；配置键见 [contracts/response-policy-config.md](contracts/response-policy-config.md)；进程内接口见 [contracts/tool-jobs-api.md](contracts/tool-jobs-api.md)。多实例：任务表按实例库天然隔离，后台线程带实例上下文副本，事件在实例通道里发。
- **Mutable runtime data safety**: **PASS** — 新表只增不改既有表；不改任何 `apps/{id}/data/` 既有数据；超长结果文件写在引擎自己的数据目录下、以任务号命名；回退 = 代码回退，残留的 `tool_jobs` 行无人读取。
- **Risk-based verification**: **PASS** — 并发、持久化、事件契约三处属高风险，各有专项测试（互斥协议、对账、超时、事件注册与注入）；另跑既有配对/抢占/事件护栏。
- **Documentation synchronization**: **PASS（带一条不可用记录）** — 持久文档落 `docs/design/tool-node-preempt.md`（配置、事件契约、已知边界都在里面）。`docs/development/`、`docs/architecture/current-system.md`、`docs/README.md` 在本检出里不存在，无从更新，记为不可用而非已通过。
- **Compatibility and simplicity**: **PASS** — 最小连贯改动：一个新模块、一张新表、一种新事件、若干处接线；不做兼容垫层，不加豁免声明（zhp 2026-12-17）。
- **Python quality standards**: **PASS** — 新增公开接口带类型标注；外部输入（yaml 配置值、事件 payload）在读取点/生产点校验；SQL 全参数化；宽捕获只放在有明确兜底语义的边界（后台线程体、对账单条、事件投递），每处都有日志。`docs/development/python-*.md` 在本检出缺失，以 `.agents/skills/python-development` 的规则为准；ruff 实测走 `uvx ruff`（用户级规则集），新增与改动文件的实质规则干净，`ruff format --check` 不是本仓库门禁（既有文件本就不过）。
- **Unrelated work preservation**: **PASS** — 工作树里混着 zhp 的在改文件和本会话早先的改动（日志按时间清理、双渲染修复），一律不碰、不 stash、不回退。

## Impact Analysis *(mandatory)*

- **Architecture Boundary Check**: 新增 `domain/lifecycle/response_policy.py`（只读 yaml、无 I/O 依赖倒置，与原调度器里的读取函数同性质）；`infrastructure/ai/tool_jobs.py` 依赖 `domain.lifecycle.events`（函数内惰性导入，避免导入环）与 `interfaces.tools.registry`（同 `agent.py` 既有先例）。边界护栏 `tests/test_architecture_layers.py` 回归。
- **Contract Impact**: 事件 `tool_result`——生产者 `tool_jobs.py`；消费者四处同批改（见上）。配置 `response_policy.tool_yield.*`——读取点一处、文档一处。（原计划的提示词 `TOOL_YIELD_PROMPT` 已于 2026-12-18 撤回：不动系统提示。）会话库四个新方法——调用方只有 `tool_jobs.py`。`scheduler._load_preempt_kinds` 整体搬入 `response_policy.load_preempt_kinds`，两个调用方（调度器构造 agent、`events._preempt_fire_if_listed`）直接用它——不留兼容垫片（宪法 VII），`tests/test_preempt_knock_lane.py` 的 monkeypatch 目标随之改。
- **Multi-instance Impact**: 后台任务登记按 `instance_id` 分桶；后台线程用派发时刻的上下文副本，`emit_event` 落在让路发生的那条实例通道上；`tool_jobs` 表在每个实例自己的 `state.db` 里，对账只看本实例。
- **Runtime Data Safety**: 见 Constitution 第四条。兼容：旧版本引擎跑过一阵再升回来，期间留下的 `running` 行会在下一次唤醒对账时被收成 `interrupted`——不会永久悬着。
- **Migration and Compatibility**: 功能缺省启用，但只对配了 `preempt_kinds` 的实例生效；`tool_yield.enabled: false` 即原样。没有既有「回执」数据需要迁移。
- **Documentation Impact**: 新增 `docs/design/tool-node-preempt.md`（背景 → 规则 → 数据 → 配置 → 已知边界，仿 `docs/design/background-subagent.md` 的章节骨架）。本检出没有 `docs/design/README.md` 可登记；`AGENTS.md` 的 SPECKIT 在办登记改为 008。
- **Python Quality Impact**: 新增/改动的 Python 面：`response_policy.py`（配置校验）、`tool_jobs.py`（线程、锁、SQLite、事件投递、文件写入）、`session_db.py`（参数化 SQL）、`agent.py`（派发点替换 + 两个方法）、`events.py`（常量）、`scheduler.py`（两处接线）、`system_prompts/__init__.py`（常量）。类型/错误/并发风险按上面的专项测试覆盖。
- **界面影响（第一步）**: 不改页面。后台任务跑完时 `registry.dispatch` 照常发 `agent_step end`，步骤卡从进行中变为显示结果。

## Project Structure

```text
config/
  event_types.yaml                      # 新增 tool_result 条目
domain/
  identity/system_prompts/__init__.py   # （2026-12-18 撤回：不新增任何块，文件回到改造前）
  lifecycle/response_policy.py          # 新增：ToolYieldPolicy + 两个读取函数（preempt_kinds 的读取从调度器搬来）
  lifecycle/events.py                   # _ALWAYS_PASSTHROUGH_KINDS 加 tool_result；抢占武装处改读 response_policy
  lifecycle/scheduler.py                # 删 _load_preempt_kinds（搬入 response_policy）；构造 agent 一处接线（不动系统提示）
infrastructure/
  ai/agent.py                           # AIAgent 字段；TOOL_YIELD_POLL_S；_run_tool / _yield_signalled_since / _reconcile_tool_jobs；两处派发点；钩子守卫；_render_signal_message 分支；_AUTO_CONSUME_SIGNAL_KINDS
  ai/session_db.py                      # tool_jobs 表 + 四个方法
  ai/tool_jobs.py                       # 新增：后台任务管理器
  http/server.py                        # 实例信号处理器：停机登记（note_instance_stopping）
docs/
  design/tool-node-preempt.md           # 新增持久设计文档
tests/
  test_tool_yield.py                    # 新增：会话循环侧
  test_tool_jobs.py                     # 新增：任务管理器 + 会话库 + 对账
  test_tool_result_event.py             # 新增：事件契约
  test_response_policy.py               # 新增：配置读取
  test_event_note_channel.py            # 巡检夹具补 tool_result
  test_preempt_knock_lane.py            # monkeypatch 目标改到 response_policy
```

**Structure decision**: 「有人叫」的规则属于生命周期调度域，读取函数紧挨原 `_load_preempt_kinds` 的层；后台任务的管理是会话循环的执行细节，和 `AIAgent` 同包；表跟着会话库走（它本来就是 `state.db` 的属主，且连接可跨线程共用）。

## Implementation Approach

1. **策略读取**（`domain/lifecycle/response_policy.py`）：`ToolYieldPolicy` 冻结数据类 + `load_preempt_kinds` + `load_tool_yield_policy`（逐键校验、越界回缺省、永不抛）。调度器的 `_load_preempt_kinds` 搬到这里，两个调用方直接用。测试：缺省、越界回退、关闭、清单为空、服务定义两跳路径。
2. **会话库**（`session_db.py`）：`tool_jobs` 表进 `SCHEMA_SQL`；`insert_tool_job` / `finish_tool_job` / `set_tool_job_event` / `list_open_tool_jobs`。测试：建表、增改查、老库打开即有表。
3. **事件种类**：`config/event_types.yaml` 加 `tool_result`；`_AUTO_CONSUME_SIGNAL_KINDS`、`_ALWAYS_PASSTHROUGH_KINDS` 加项；`_render_signal_message` 加分支；巡检夹具补最小 payload。测试：注册可发、防抖不合并、订阅闸放行、中途注入文案、单事件唤醒渲染、巡检通过。
4. **任务管理器**（`infrastructure/ai/tool_jobs.py`）：`Job`、`start_job`（上下文副本 + 守护线程；后台名额满了线程先排队、先来的先上）、`claim_yield`（互斥协议）、收口（结局行 → 事件 → 回填事件号）、看门狗超时（排队的到点没排上同样收口、不派发）、`reconcile_tool_jobs`、payload 组装与超长落文件、`render_result_text`。测试：完成收口、超时与迟到结果丢弃、互斥（工具在让路一刻返回）、落账失败回退、投递失败后对账补送、超长落文件、结局分类、排队四组（有空位才派发 / 先来先上 / 到截止不派发 / 用时注明排队）。停机登记：`note_instance_stopping` / `is_instance_stopping`，实例信号处理器在置停机标志前调用（`infrastructure/http/server.py`）；收口时「已登记停机 + 工具失败」按 `interrupted` 记账、不发事件。测试五条 + 信号处理器接线一条（2026-12-18 真机实测后补）。
5. **会话循环**（`agent.py`）：`tool_yield_policy` 字段与每轮让路计数；`_run_tool`（行为表见契约）与 `_yield_signalled_since`；两处派发点替换（预读兜底分支不动）；`reveals_tools_on` 钩子加 `yielded` 守卫；`run_conversation` 装好历史后调 `_reconcile_tool_jobs`。测试：没人叫不让路且对话记录逐字一致、有人叫让路、宽限内返回、宽限从第一条事件算、每轮让路上限、后台名额满了照样让路（排队）与没人叫排队后自己跑、跨进程标记触发、派发后钩子不被回执误触、回执行 + 结局 user 行过得了清洗与悬空修复、线程里读得到实例上下文。
6. **不动系统提示**（2026-12-18 zhp 改定）：原计划的常驻说明整个撤掉；回执和结局消息只说事实。测试换成「不许再多出任何说明」的护栏。
7. **文档与登记**：`docs/design/tool-node-preempt.md`；`AGENTS.md` SPECKIT 块。
8. **回归**：聚焦测试 → 事件/抢占/配对/边界护栏 → 全量与改动前基线对比。

## Verification Plan *(mandatory)*

- **Focused checks**:
  - `.venv/bin/python3 -m pytest tests/test_tool_yield.py tests/test_tool_jobs.py tests/test_response_policy.py tests/test_tool_result_event.py -q`（含名额排队一组）
  - `tests/test_event_note_channel.py`（全 kind 巡检含新种类）
- **Python checks**: `python3 -m compileall -q` 改动的七个模块；`ruff check` / `ruff format --check` 只对新模块与改动文件（工具不可用则如实记未验证）。
- **Boundary/contract checks**: `tests/test_architecture_layers.py`、`tests/test_tool_face_consistency.py`、`tests/test_event_flow_contract.py`、`tests/test_registry_sync.py`、`tests/test_packaging_stage.py`；事件与抢占护栏 `tests/test_preempt_response_policy.py`、`test_preempt_knock_lane.py`、`test_first_call_depth.py`、`test_preempt_event_merge.py`、`test_midsession_event_render.py`、`test_midsession_inject_regression.py`；配对护栏 `tests/test_agent_wake_repair.py`、`test_payload_pairing_invariant.py`、`test_tool_context_compaction.py`；循环回归 `tests/test_loop_ceiling_graceful_exit.py`、`tests/test_rest_card_wakeup_flow.py`。
- **Broader checks**: 全量 `python3 -m pytest`，与改动前同一工作树的基线按「失败家族」对比（基线里已有 zhp 在改的语音线与旧桩两族红，不按条数比）。
- **Acceptance evidence**:
  - SC-001（有人叫后 3 秒 + 一次响应内回应）↔ 让路测试：信号到达后 `grace_s` 内返回回执、后台线程仍在跑。
  - SC-002（没人叫逐条一致）↔ 关闭/空清单/无信号三组测试断言派发路径与对话记录不变。
  - SC-003（每条回执恰有一条结局）↔ 完成收口、超时、对账补「被打断」、投递失败补送、停机收口五组测试。
  - SC-004（宽限内返回 100% 不出回执）↔ 宽限内返回测试断言无 `running` 行、无事件。
  - SC-005（关闭/未配置零变化）↔ 既有抢占、配对、事件护栏全绿 + 全量基线无新家族。
  - 真机（2026-12-18，zhp「完整整体测试验证到真机之后，算结束」授权由 agent 部署、重启并验证）：让路 + 结局回流、没人叫对照、正常重启对账、名额满了排队，逐项在真机走一遍，证据记在 tasks.md。

## Complexity and Risk Tracking

| Exception or Risk | Why Needed | Mitigation and Verification |
| --- | --- | --- |
| 后台线程杀不掉（线程无法终止，到点只能收口结局） | Python 线程没有安全的终止手段；把工具搬进可杀的子进程要重做整套上下文传递，超出第一步 | 到最长运行时间即收口结局、释放后台名额、丢弃迟到结果；重活工具自带超时（10 分钟级）远短于缺省 30 分钟。超时测试钉住行为；给子进程类工具加「协作式截止」列为后续加强项 |
| 后台名额占满时退回「照常等」会把卡人带回来 | 原计划名额占满即直接派发（FR-011 旧文）；zhp 2026-12-17 问明后定「做」排队 | 任务线程先等空位、先转后台的先上；回执带 `queued`；排队计入最长运行时间，到点没排上按「排队超时、没有执行」收口且不派发。取名额在「任务锁 + 模块锁」内一次判定，杜绝两个排队的抢到同一个名额、或看门狗关掉后仍派发。测试：有空位才派发 / 先来先上 / 到截止不派发 / 用时注明排队 / 循环层名额满照样让路、没人叫排队后自己跑 |
| `send_message` 在后台线程写的 ContextVar 不回传主线程 | 线程上下文是副本（唯一一处「工具里写、别处读」的变量） | 只影响之后 `sense_conversation` 的智能缺省（退回唤醒时的窗口）；发消息通常瞬间返回，碰不到让路。记入设计文档已知边界 |
| 发消息被让路后模型若重发同文，语音尾部可能重念 | 语音预读账本在主循环线程，后台收口不回写 | 回执里写明不要重发；属模型判断 + 极窄时序，不做特例（zhp：发消息卡满宽限也该让路） |
| 收工休息若卡满宽限，哨兵迟到成一条结局消息 | `rest` 的收工哨兵靠同步返回识别 | `rest` 正常毫秒级返回，3 秒宽限内碰不到；不做豁免（zhp 2026-12-17）。记入已知边界 |
| 回执落库失败或巡视异常时的半截状态 | 让路涉及线程、库、事件三方 | 互斥协议在同一把锁下二选一；落账失败即放弃让路照常等；巡视异常置 `no_yield` 且**绝不重复派发**。测试覆盖「工具在让路一刻返回」与「落账失败」 |
| 进程在「写结局行」与「发事件」之间退出 | 两步无法跨连接做成一个事务 | 落账顺序定为先写行后发事件：最坏是「结局已落盘未送达」，下次唤醒对账直接补送；不会出现假的「被打断」+ 真结果并存 |
| 正常重启时后台命令被整机停机掐掉，被当成工具失败照实回流 | 主进程收尾给实例整组进程发停止信号，工具子进程与实例同一瞬间被掐、返回「失败、退出码 -15」；2026-12-18 真机实测：模型拿到后瞎猜原因 | 实例信号处理器先登记停机，后台线程收口时「已登记停机 + 失败」按「被重启打断」记账、不发事件，下次唤醒对账补送；登记先于置停机标志（收尾一启动子进程就可能已返回）。测试五条 + 接线一条 |
| 晚到的 `agent_step end` 清掉页面顶部「正在…」提示行 | 第一步不改页面；end 事件由后台线程照常发出 | 第二步根治（2026-12-18）：步骤事件带任务号，页面按号认行；转到后台那一步晚到的 end 不动界面，结局由 `tool_job` 事件报。`tests/test_tool_yield_page.py` 守着 |
| 同一步画两行、结局落不到对应的那一行 | 后台任务线程里的步骤事件有两个来路（派发观测 + 任务管理器） | 派发观测看到「当前线程在跑后台任务」就让位；实例号照旧交给安全守卫。`tests/test_tool_step_observer.py` |
| 带状态标的调用行把入参摘要挤到第二行 | 760 宽实测：行高 32→44、拖一条孤尾巴 | 工具名 + 状态占一行，摘要只占剩下的宽度、放不下就省略；不带状态标的行照旧。量测见 tasks.md T043 |
| 让路通知拖住「先回应人」 | 通知要经主进程转给页面，有 5 秒超时 | 通知走守护线程，在任务锁外发；投递失败只记 debug，界面靠时间线重画兜底 |
| 页面拿不到「工具此刻真在跑」的信号 | 时间线是从对话记录推断的 | 判据 = 这一轮还没返回行且不到 30 分钟；超过的写「没有返回」，不冒充「执行中」 |
| Windows 上跨进程标记漏判（云端测试红） | 系统时钟约 15.6 毫秒走一格、与文件修改时间同源，起跑后一瞬间落的标记 mtime 等于起点 | 判「起跑之后」留 20 毫秒余量；本机回归测试复现机制。已单独提交推送 1b139e5（tasks.md T044） |
| 结局正文超 8000 字符只带一段 | 结果正文走事件 payload，100K 级结果整段进消息太重 | 落文件 + 消息里给位置；前台路径不受影响。测试覆盖落文件与截断标记 |
| 多事件唤醒里也让路（不受「单事件」闸限制） | 那道闸是为「不掐断批量唤醒的在飞思考」设的；让路不掐任何调用 | 多事件唤醒里主人开口同样会被工具卡住，正是要修的问题；防风暴由独立的每轮让路计数兜底 |
| 全量基线本身有红（zhp 在改的语音线、旧桩不匹配） | 工作树里混着在改文件 | 按「失败家族」对比而非条数；新家族即回归 |
| 文档体系在本检出里不全 | `docs/development/`、`docs/architecture/current-system.md` 缺失 | 持久规则写进 `docs/design/tool-node-preempt.md`；缺失文档记为不可更新 |
