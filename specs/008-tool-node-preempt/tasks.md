---
description: "Dependency-ordered implementation tasks for Digital Life"
---

# Tasks: 工具节点抢占（慢工具让路，008-tool-node-preempt）

**Input**: `specs/008-tool-node-preempt/spec.md` and `plan.md`
**Companion artifacts**: [research.md](research.md) · [data-model.md](data-model.md) · [contracts/](contracts/) · [quickstart.md](quickstart.md)

## Format

Use `- [x] T001 [P?] [US?] Action with exact path and observable completion`.
Mark `[P]` only when tasks touch different files and have no dependency.

故事编号对应 spec.md 的 User Story 1–6。**本清单只拆第一步 = US1–US5 + 配置文件项**（zhp 2026-12-17「两个都做」）；
US6（界面三态）与设置页开关在第二步，列在文末「Phase 9」（2026-12-18 追加）。测试任务按仓库约束（行为变更必须带测试）逐故事列出。

**状态（2026-12-18）**：T001–T037 全部完成（T034–T036 是 12-18 白天的文案调整——回执只说事实、系统提示常驻说明撤掉、结局消息换成「调用时间 / 调用入参 / 返回」且入参只留开头；T037 是这版的真机验证）；第一步代码已于 2026-12-18 提交到分支 `008-tool-node-preempt`，**已上真机并逐项验证**（2026-12-17 23:54 首次部署重启；2026-12-18 00:14 部署真机测出来的停机修复后再重启，证据见 T033；2026-12-18 11:11 部署文案定稿版后再重启，证据见 T037）。实际做法与原计划的出入写在各条的「实做」里。第一步的两个提交 2026-12-18 晚已推到公开仓（`git push app HEAD:main`，a9e2b43..ffc6e70）。

**第二步（2026-12-18，zhp「推和开」）**：界面三态 + 设置页开关，T038–T043 做完并按块提交推送（zhp 2026-12-18「搞」；页面逻辑 10 条 + 相关套件 186 过；隔离引擎真实窗口量过）；**真机核对已做完**（2026-12-18，证据记 T046：三态 / 开关 / 让路回归全过）。另：第一步推上去后云端 Windows 测试红了一条（时钟粒度），修复见 T044，已单独提交推送（`1b139e5`），云端三个活全绿。
命令里的 `python3` 实跑均为 `.venv/bin/python3`（系统 python3 没装 pytest）。

## Phase 1: Confirm Scope and Safety

- [x] T001 记录改动前的全量测试基线：`python3 -m pytest -q -rfE` 输出存 `/tmp/dl-008-baseline.txt`，归纳失败家族（已知：zhp 在改的语音线、旧桩不匹配）→ 2846 过 / 26 跳过 / 0 失败
- [x] T002 确认不碰的文件：`infrastructure/perception/web_voice.py`、`asr_tap.py`、`volc_sauc.py`、`interfaces/web/app-shell/settings.html`、`interfaces/web/app-shell/index.html`（第一步不改页面）；引擎重启留给 zhp

---

## Phase 2: Foundational（阻塞后续全部故事）

- [x] T003 新建 `domain/lifecycle/response_policy.py`：`ToolYieldPolicy` 冻结数据类（`kinds/enabled/grace_s/max_runtime_s/max_yields/max_background` + `active`）、`load_preempt_kinds`（原 scheduler 实现搬入，保留候选顺序与「首个含清单的文件生效」语义）、`load_tool_yield_policy`（逐键校验，越界回缺省并记 `RESPONSE_POLICY_INVALID` warning，永不抛）；调度器（构造 agent）与 `events._preempt_fire_if_listed`（武装抢占）直接用 `load_preempt_kinds`，`scheduler._load_preempt_kinds` 删除（实做：原计划写的是「薄封装」，一致性检查判为内部兼容垫片——宪法 VII——改为删除，`tests/test_preempt_knock_lane.py` 的 monkeypatch 目标随之改）
- [x] T004 [P] 新建 `tests/test_response_policy.py`：缺省值、缺 `tool_yield` 段即启用、`enabled: false`、清单为空 → `active` 为假、越界/类型错回缺省、服务定义目录优先于实例目录、清单读取原行为不变、两个调用方同源（无垫片）
- [x] T005 [P] `infrastructure/ai/session_db.py`：`tool_jobs` 表进 `SCHEMA_SQL`；新增 `insert_tool_job` / `finish_tool_job` / `set_tool_job_event` / `list_open_tool_jobs`（参数化 SQL，锁内执行并提交）
- [x] T006 `config/event_types.yaml` 新增 `tool_result` 条目（防抖窗口 0、`wake_prompt` + `note`、`context_policy` 同 `instance_restarted`）；`domain/lifecycle/events.py::_ALWAYS_PASSTHROUGH_KINDS` 加 `tool_result`；`infrastructure/ai/agent.py::_AUTO_CONSUME_SIGNAL_KINDS` 加 `tool_result`，`_render_signal_message` 为 `tool_result` 走独立头；`tests/test_event_note_channel.py::_min_payload` 补条目（实做 2026-12-18 改：`note` 去掉，`wake_prompt` 换成只说调用时间 / 调用入参 / 返回，头改成「会话中途送达」，见 T035）
- [x] T007 [P] 新建 `tests/test_tool_result_event.py`：`emit_event("tool_result", …)` 在临时实例上下文里成功；两条结局不被防抖合并；订阅闸对它放行；`_render_signal_message` 不出现「新消息到达 / 已读」；`render_event_facts` / `render_event_note` 无裸占位符且非空（2026-12-18 改：提示层为空——这个事件没有 `note`）；多事件清单标题取 `payload.reason`
- [x] T008 新建 `infrastructure/ai/tool_jobs.py`：`Job`、`start_job`（派发时刻 `copy_context()` + 守护线程 `tool-job-<工具名>`）、`claim_yield`（锁内互斥：结果未到才落 `running` 行并起看门狗）、后台线程收口（结局行 → `emit_event("tool_result")` → 回填事件号）、看门狗超时收口与迟到结果丢弃、`abandon`、`reconcile_tool_jobs`、`classify_result`、`build_result_payload`（超 8000 字符落 `apps/<id>/data/tool_results/<job_id>.txt`）、`render_result_text`（走 yaml 模板，失败给兜底文案）；日志 `TOOL_JOB_DONE` / `TOOL_JOB_TIMEOUT` / `TOOL_JOB_RECONCILED` / `TOOL_JOB_DELIVER_FAILED`（实做：落账或看门狗起不来 → 放弃本次让路、不留痕；另有 `TOOL_JOB_CRASH` / `TOOL_JOB_STORE_FAILED` / `TOOL_JOB_SPILL_FAILED` / `TOOL_JOB_RECONCILE_FAILED` / `TOOL_JOB_LATE_RESULT_DISCARDED`）
- [x] T009 [P] 新建 `tests/test_tool_jobs.py`：正常完成收口（行状态 + 事件 payload + 事件号回填）；结局分类；超长落文件与截断标记；看门狗超时收口且迟到结果被丢弃、后台名额释放；互斥（工具在让路一刻返回 → 不落行不出回执）；落账失败 → `claim_yield` 返回 False 且置 `no_yield`；事件投递失败 → 行留在「已结束未送达」；`reconcile_tool_jobs` 四种行（存活 running 跳过 / 死 running 补 interrupted / 终态未送达补送并记 -1 / 已送达不动）；`SessionDB` 四方法与老库打开即有表（实做另钉：看门狗起不来不留痕、重复任务号被拒、缺表的老库打开即建表）

**Checkpoint**: 策略可读、表可写、事件可发可注入、任务管理器单测全绿——故事实现可以开始

---

## Phase 3: Implementation by User Story

### User Story 1 - 主人一开口，慢工具让路 (Priority: P1) 🎯 MVP

**Goal**: 工具运行期间有人叫 → 宽限内没完就转后台，主循环拿到回执继续。

**Independent Test**: 让路测试——假派发睡 3 秒，0.3 秒时往信号池放一条清单内事件，宽限 0.5 秒：`_run_tool` 约 0.8 秒返回 `(回执, True)`，后台线程仍在跑，`tool_jobs` 多一行 `running`。

- [x] T010 [US1] `infrastructure/ai/agent.py`：`AIAgent` 新增 `tool_yield_policy` 字段（缺省 `None`）与每轮让路计数 `_tool_yield_streak`（`__post_init__` 归零）；新增 `_run_tool(name, arguments, session_id, tool_call_id) -> tuple[str, bool]`（行为表见 `contracts/tool-jobs-api.md` §1；巡视异常置 `no_yield`，永不重复派发）与 `_yield_signalled_since(started, kinds)`（信号池清单内未注入事件 ∪ `peek_preempt_mark`）；工具循环按契约替换两处派发点（普通 + 语音预读），预读的异常兜底分支不动；后台线程没起来 → 原地直接派发（工具尚未执行，不会重复）；`yielded` 初始化
- [x] T011 [US1] `domain/lifecycle/scheduler.py`：构造 `AIAgent(...)` 处加 `tool_yield_policy=load_tool_yield_policy(instance_id)`
- [x] T012 [US1] 新建 `tests/test_tool_yield.py`（会话循环侧，仿 `tests/test_loop_ceiling_graceful_exit.py` 的夹具）：有人叫 → 让路；宽限内返回 → 真实结果且无 `running` 行、无事件；宽限从第一条事件起算（第二条事件不延长）；跨进程标记触发让路；`run_conversation` 端到端——回执落成该调用的 `tool` 行、下一次 `_chat` 的 payload 带着它
- [x] T026 [US1] `tests/test_tool_yield.py` 续（zhp 2026-12-17 定「不设豁免」后补记，FR-008）：发消息走同一条规则（语音预读路径也让路，后台线程读得到预读偏移）；清单外事件、本 wake 已注入的事件、工具起跑前的旧标记都不算「有人叫」；线程起不来 / 巡视异常 → 退回照常等、不重复派发

### User Story 2 - 「执行中」不是结果，结果会自己回来 (Priority: P1)

**Goal**: 回执明确不是结果；结局作为独立消息回流；模型说明里讲到它。

**Independent Test**: 让路后让后台任务跑完：`emit_event` 收到 `tool_result`，payload 带任务号/工具/调用号/结局/耗时/结果；回执行 + 结局 user 行一起过 `_sanitize_payload_messages` 与 `_repair_unanswered_tool_calls` 不丢不乱。

- [x] T013 [US2] `infrastructure/ai/agent.py`：派发后 `reveals_tools_on` 授予/收回钩子加 `yielded` 守卫（回执不带 `preview`，不能当「预览消失」收回）
- [x] T014 [US2] ~~`domain/identity/system_prompts/__init__.py` 新增 `TOOL_YIELD_PROMPT`；`scheduler.py` 拼系统提示处追加~~（**2026-12-18 撤回**：zhp「不要啥都往系统提示词塞，你之前塞的都去掉」——整块删除、调度器接线一并拿掉，`system_prompts` 文件回到改造前逐字节一样，见 T035）
- [x] T015 [US2] `tests/test_tool_yield.py` 续：回执行 + 结局 user 行过 `_sanitize_payload_messages` / `_repair_unanswered_tool_calls` 后原样保留；结局经 `_inject_signalled_events` 落成 `role=user, tool_name=wake_signal` 行；`reveals_tools_on` 工具被让路时不触发 `revoke`；（原「`TOOL_YIELD_PROMPT` 生效时在系统提示里」一组用例，2026-12-18 换成「不动系统提示」的护栏）；后台线程里 `get_app_instance_id()` 读得到实例号（上下文副本生效）（实做另钉：结局经真实事件总线注入、回滚后不重复送达）

### User Story 3 - 没人开口时一切照旧 (Priority: P1)

**Goal**: 功能关闭、清单为空、或没人叫时，行为与改造前逐字一致。

**Independent Test**: 策略为 `None` / `enabled: false` / 清单为空时，`_run_tool` 直接走 `registry.dispatch`，不起线程、不落表、不发事件；慢工具无人叫时拿到真实结果。

- [x] T016 [US3] `tests/test_tool_yield.py` 续：策略 `None`、未启用、清单为空、无实例号 → 派发路径不变（monkeypatch 的 `dispatch` 在原线程被直接调用，不起后台线程）；无人叫的慢工具返回真实结果、`tool_jobs` 无行、无事件；系统提示不追加说明；既有循环回归 `tests/test_loop_ceiling_graceful_exit.py`、`tests/test_rest_card_wakeup_flow.py` 保持通过

### User Story 4 - 重启之后不留悬账 (Priority: P2)

**Goal**: 每条「执行中」最终恰有一条结局；重启后醒来对账补齐。

**Independent Test**: 预置一行 `running`（内存里没有对应任务）→ 新唤醒装好历史后，`messages` 多一条「被重启打断」的结局消息并落库，行状态变 `interrupted`；终态未送达的行被补送并记 `event_id=-1`。

- [x] T017 [US4] `infrastructure/ai/agent.py`：新增 `_reconcile_tool_jobs(messages)`（`session_db` 为空 / 无实例号直接返回；`deliver` 回调把文案以 `role=user, tool_name=wake_signal` 追加到 `messages` 并 `_append_message` 落库、审计 `recall`）；`run_conversation` 装好历史与唤醒提示之后调用，整体 try/except 只记 debug
- [x] T018 [US4] `tests/test_tool_yield.py` 续：唤醒对账——死 `running` → `interrupted` + 文案入 `messages` 与库；终态未送达 → 补送 + `event_id=-1`；已送达行不动；存活任务不被误判；对账抛异常不影响唤醒继续
- [x] T032 [US4] 停机收口（2026-12-18 真机验证测出来后补）：正常重启时主进程收尾给实例整组进程发停止信号，后台命令与实例同一瞬间被掐、工具返回「失败、退出码 -15」，原实现把它当工具失败照实回流（模型只好瞎猜原因）。改法：`infrastructure/http/server.py` 实例信号处理器在置停机标志前调 `tool_jobs.note_instance_stopping(instance_id)`；`infrastructure/ai/tool_jobs.py` 收口时「已登记停机 + 工具失败」按 `interrupted` 记账、不发事件（`_close(…, emit=False)`，日志 `TOOL_JOB_INTERRUPTED_BY_SHUTDOWN`），下次唤醒对账补送——与进程被硬杀同一条路。测试：`tests/test_tool_jobs.py` 新增 `TestShutdown` 五条（停机时失败 → interrupted 且无事件 / 下次唤醒补送 / 停机前跑完的照常收口 / 没停机时失败仍是工具失败 / 按实例隔离）、`tests/test_tool_yield.py` 新增信号处理器接线一条；四个文件 127 个全过，全量 3041 过 / 26 跳过 / 0 失败；规格 US4 / FR-007 / 边界、契约、data-model、quickstart、设计文档、计划同步

### User Story 5 - 不来回拉扯 (Priority: P2)

**Goal**: 一轮行动里让路有上限；后台名额有上限。

**Independent Test**: 每轮让路计数到上限后，慢工具再遇到有人叫也不让路；后台名额占满时，再来的慢工具排队，有人叫照样让路（2026-12-17 晚由「照常等」改成排队）。

- [x] T019 [US5] `tests/test_tool_yield.py` 续：`max_yields` 用尽后不再让路；`max_background` 占满时第二个慢工具不让路且拿到真实结果（这一条后来由 T028 改成排队）；新建 agent（新一轮行动）计数归零；`max_yields: 0` 等同关闭
- [x] T027 [US5] 上限缺省调整（zhp 2026-12-17：工具执行「几个都好，比如五六个」）：每轮让路上限与后台并发上限缺省 3 / 1 → 6 / 6，`max_background` 合法范围 1~4 → 1~16；名额占满时当时仍是照常在前台等（同日晚由 T028 改成排队）；新增两个用例（先后撞上有人叫的两个慢工具都转后台 / 名额占满退回直接派发，按缺省值泛化），规格、契约、设计文档同步；全量重跑 3013 过 / 26 跳过 / 0 失败
- [x] T028 [US5] 后台名额满了改成排队（zhp 2026-12-17「做」）：`infrastructure/ai/tool_jobs.py` 任务线程派发前先取名额——满了排队、先转后台的先上；名额只数在跑的（含没让路的）；回执带 `queued` 与排队说明；排队到截止按「排队超时，没有执行」收口且不派发；payload 加 `queue_wait_s`，用时文案附「其中排队 N 秒」
- [x] T029 [US5] `infrastructure/ai/agent.py`：`_run_tool` 去掉「名额占满就直接派发」的分支（每轮让路上限那条保留）；日志加 `queued=`；`config/event_types.yaml` 的 payload_schema 加 `queue_wait_s`
- [x] T030 [US5] 测试：`tests/test_tool_jobs.py` 新增排队一组四个；`tests/test_tool_yield.py` 名额满改成排队两例；四个文件 121 个全过、连跑 8 遍稳定
- [x] T031 [US5] 规格（US5、FR-003 / 010 / 011 / 012、边界）、计划（做法与风险表）、两份契约、data-model、quickstart、设计文档同步

---

## Phase 4: Documentation and Delivery

- [x] T020 新建 `docs/design/tool-node-preempt.md`（背景 → 规则 → 数据与事件 → 配置 → 已知边界，仿 `docs/design/background-subagent.md` 骨架）
- [x] T021 聚焦检查：`python3 -m pytest tests/test_tool_yield.py tests/test_tool_jobs.py tests/test_response_policy.py tests/test_tool_result_event.py tests/test_event_note_channel.py -q`；`python3 -m compileall -q` 改动模块；`ruff check` / `ruff format --check` 新模块（工具不可用则记未验证）（实做：`ruff` 走 `uvx ruff`、用户级规则集；实质规则干净；`ruff format --check` 不是本仓库门禁，既有文件本就不过）
- [x] T022 护栏回归：`tests/test_architecture_layers.py`、`tests/test_tool_face_consistency.py`、`tests/test_event_flow_contract.py`、`tests/test_registry_sync.py`、`tests/test_packaging_stage.py`、`tests/test_preempt_response_policy.py`、`tests/test_preempt_knock_lane.py`、`tests/test_first_call_depth.py`、`tests/test_preempt_event_merge.py`、`tests/test_midsession_event_render.py`、`tests/test_midsession_inject_regression.py`、`tests/test_agent_wake_repair.py`、`tests/test_payload_pairing_invariant.py`、`tests/test_tool_context_compaction.py`、`tests/test_loop_ceiling_graceful_exit.py`、`tests/test_rest_card_wakeup_flow.py`（182 过）
- [x] T023 全量回归 `python3 -m pytest -q -rfE`，与 T001 基线按失败家族对比，结论写回本文件

  **T023 结论（2026-12-17）**：改动前基线 2846 过 / 26 跳过 / 0 失败（`/tmp/dl-008-baseline.txt`）；改动后全量 **3011 过 / 26 跳过 / 0 失败**（132 秒；去掉垫片之后的终跑，输出 `/tmp/dl-008-full-final.txt`）。**没有新的失败家族**。净增的 165 条里 114 条是本 feature 的四个新测试文件（31 + 37 + 20 + 26）；其余净增 51 条不在本线的文件里——同一工作树里另一会话同期在改话语归档与语音测试（那三个文件现在共 69 条，基线时已有多少无从回查），不属本线、未触碰。稳定性：四个新文件连跑 8 遍全绿；护栏回归 182 过。同日晚两次调整（上限 6 / 6、名额满了改成排队）之后重跑：**3018 过 / 26 跳过 / 0 失败**（新增 5 个用例），四个新文件 121 个连跑 8 遍全绿，护栏 210 过（含事件巡检）。
- [x] T024 跑 `speckit-analyze` 一致性检查并处理发现；勾选任务、更新 `AGENTS.md` SPECKIT 状态（查出 12 条：内部兼容垫片那条（宪法 VII）连同 F1–F6 的措辞已改；文档索引登记在本检出不可用、界面三态留第二步、两条低级别措辞保留）
- [x] T025 向 zhp 汇报（大白话）：做了什么、怎么验、真机验证步骤、已知边界、第二步是什么（实做：当时写的是「重启引擎由 zhp 来」；2026-12-18 zhp 以 `/goal 完整整体测试验证到真机之后，算结束` 授权由 agent 部署、重启并验证，见 T033）
- [x] T033 真机部署与逐项验证（2026-12-17 夜 ~ 12-18 凌晨；zhp「完整整体测试验证到真机之后，算结束」）

  **部署**：只读预演发现整树同步只会动 2 个代码文件（`tool_jobs.py`、`agent.py`）+ 1 个事件登记表，删除 0 个 → 改为定点拷贝，不跑 `--delete`。另查出 `mac-app/sync-root.sh` 排除 `/config`：真机的 `config/event_types.yaml` 还是 12-11 的旧版、没有 `tool_result`（引擎从数据根读它）——单独拷过去，并用 `GET /api/app/instances/<id>/event-templates` 向运行中的引擎确认已登记。被覆盖的旧文件备份在数据根外 `…/DigitalLife/backups/20261217-pre-sync-008-queue/`、`20261218-pre-sync-008-shutdown/`。

  **整体测试**：最终树全量 3018 过 / 26 跳过 / 0 失败（`/tmp/dl-008-full-deploy.txt`）；隔离引擎界面端到端 `ui_e2e.py --rich --drawer --mode --dup --label` 91/91；用 App 包自带运行时对上真机的 `.py` 做导入检查通过。引擎两次重启都在空档（每个实例最后一条锁记录=解锁、无工具子进程）：23:54:09（首次部署）、00:14:30（停机修复后），均确认新进程、两实例起来、无报错、真机文件未被回滚。

  **真机验证**（给小满发消息走 `POST /internal/voice/message`，与窗口打字同一条路；库只读）：
  1. **让路 + 结局回流（23:56，过）**：23:56:13 `sleep 45` 起跑；5 秒后插话；23:56:21 `TOOL_YIELD … waited=8.3s grace=3.0s streak=1 queued=False`；23:56:23 她答了话（对话记录里这次调用的答复是 `status: running` 回执，没当结果用、没重发）；23:56:58 `TOOL_JOB_DONE status=ok duration=45s event=6789`，结局事件把她叫醒（`WAKE_LOCK_ACQUIRED reason=tool_result`），23:57:00 主动汇报「那条 sleep 45 跑完了，输出原样：「sleep 45 done」，退出码0」。
  2. **没人叫对照（23:59，过）**：`sleep 20` 全程没人说话 → 无 `TOOL_YIELD`、无回执、`tool_jobs` 无新行，对话记录里直接是 `{"output": "sleep 20 done", "exit_code": 0}`。
  3. **重启对账第一次（00:00–00:01，测出问题）**：让路后重启，结局被记成 `status=error`（`exit -15`），小满说「被掐掉了…像是弹窗打断了」→ T032 修复、重新部署。
  4. **正常重启（00:17，过）**：00:17:15 让路 → 00:17:25 重启，`TOOL_JOB_INTERRUPTED_BY_SHUTDOWN job=tj_76ac9707bac2`，行= `interrupted` 未送达、重启后没有被平白叫醒；00:17:45 一句话叫醒 → `TOOL_JOB_RECONCILED … action=redelivered status=interrupted`，记录里是「结局：被重启打断，没有结果…引擎在它跑完前重启了」，她答「后台任务被引擎重启打断，没拿到回执」。
  5. **硬杀 worker（00:19，过）**：让路后 `kill -9` 实例进程，master 4.8 秒后拉起；行仍是 `running`；一句话叫醒 → `TOOL_JOB_RECONCILED job=tj_ab461e0d8c6f action=interrupted`，结局「被重启打断，没有结果」，行= `interrupted` / `event_id=-1`。
  6. **名额满了排队（00:21，过）**：临时把小满的 `tool_yield.max_background` 改成 1（原件两处备份，验完逐字节写回）。第一条 `sleep 60`：`TOOL_YIELD … queued=False`；她随即发起第二条 `sleep 20`，不报错、在队列里等（此刻只有第一条命令真在跑）；再插一句 → `TOOL_YIELD job=tj_cf5a9f3055ab … streak=2 queued=True — 转后台排队`。00:22:04 第一条 `TOOL_JOB_DONE duration=60s`，第二条自动开跑，00:22:24 `TOOL_JOB_DONE duration=70s`（其中排队约 50 秒），两条结局都作为事件送出。

- [x] T034 [US2] 回执说明措辞调整（2026-12-18，zhp 看过回执原文后定）：只说事实，不带行为指导，也不用「主人」这类称呼——`RECEIPT_NOTE`「本次调用耗时超过阈值，已转为后台继续执行，执行完成后系统会告知你。」、`QUEUED_RECEIPT_NOTE`「后台名额已满，这次调用已排队，等有空位会自动开始执行；执行完成后系统会告知你。」；（中间一版把另外两处提示里的「主人」换成了「回应人」；同日稍后这两处提示都整个去掉，见 T035。）`tests/test_tool_jobs.py` 两处断言改成逐字锁定；规格（US1 场景 1、FR-003、边界一条）、数据模型、契约、设计文档同步。（2026-12-18 11:11 上真机，验证见 T037）
- [x] T035 [US2] 不动系统提示 + 结局消息只说事实（2026-12-18，zhp「不要啥都往系统提示词塞，你之前塞的都去掉。这个事情不需要系统常驻」「结局到达时就简单提一下，调用参数、返回结果就行」）：① 删 `TOOL_YIELD_PROMPT` 整块和 `scheduler._append_tool_yield_prompt`（含调用点）——`system_prompts/__init__.py` 回到改造前逐字节一样，策略只用来构造 agent；② 事件登记表 `tool_result` 的 `wake_prompt` 换成「后台工具调用结果返回了 / 调用时间 / 调用入参 / 返回」，`note` 删掉（结局到达那一轮不再多出任何指导语）；③ 调用入参进结局消息：`tool_jobs.arguments_text`（当时是一行 JSON 截断；同日改成只留开头，见 T036），`build_payload` 加 `arguments`，让路落行时写 `tool_jobs.arguments_json`（`SessionDB` 打开时给老库补列），进程被硬杀后对账补送也带得上；没有结果的结局在「返回」下一句说清原因，不再写「自行决定是否重做」这类话；④ 中途送达的头改成 `[#<eid> · 会话中途送达]`（正文第一行就是标题），注册表给不出模板时用模块自己的兜底、格式不变。测试：`tests/test_tool_yield.py` 的「模型须知」一组换成 `TestSystemPromptUntouched`（不许再多出说明），`test_tool_jobs.py` / `test_tool_result_event.py` / `test_event_note_channel.py` 的断言改成锁新格式，新增入参截断、老库补列、兜底格式三条；聚焦 152 过；规格（US2、FR-005、FR-014、边界一条）、数据模型、三份契约、计划、设计文档同步。（2026-12-18 11:11 上真机，验证见 T037）
- [x] T036 [US2] 结局消息的入参简化 + 不给调用编号（2026-12-18，zhp「调用入参简化一些？我担心重复太多」「模型认不认那个 toolCallID？认的话 id 给他也还行，不行的话就参数要写清楚了」）：先用小满在用的模型实测——问入参 3/3 答对、问编号 3/3「看不到」、问回执时间 2/3 答对，定稿不给编号（zhp「基本就定稿了」）；`tool_jobs.arguments_text` 改成每个参数「键: 开头」、压成一行（每个参数留开头 300 字符、整条最多 600，省略了在末尾注明，没有入参是「（无）」）；库里的 `arguments_json` 改存入参原文（`dump_arguments` / `load_arguments`），对账补送时再简化——以后要让入参写详细些只改展示、不动数据。测试：`test_tool_jobs.py` 新增简化规则、上限、原文往返三条，相关断言改锁新文本；聚焦 138 过；规格（FR-005、边界一条）、数据模型、两份契约、研究记录 §1.8、设计文档同步。（2026-12-18 11:11 上真机，验证见 T037）
- [x] T037 [US2] 文案定稿版的真机验证（2026-12-18，zhp「继续推动，做和提交」）。部署：只拷 6 个引擎文件到数据根（`infrastructure/ai/tool_jobs.py`、`infrastructure/ai/session_db.py`、`infrastructure/ai/agent.py`（只打本线两块，真机上别人的改动原样保留）、`domain/lifecycle/scheduler.py`、`domain/identity/system_prompts/__init__.py`、`config/event_types.yaml` 手动拷），旧文件备份在数据根外 `backups/20261218-pre-sync-008-args/`；包内运行时导入检查 12 个模块全过（含别的线当天放在真机、尚未生效的语音文件）；拿真机库的副本试过老库补列；11:11:13 等空档正常重启，旧进程 14 秒退完，壳 11:11:25 拉起新引擎，重启后两个日志零报错。证据：
  1. **让路 + 回执（11:20，过）**：让她跑 `sleep 40`，第 6 秒插一句话 → `TOOL_YIELD job=tj_e466856ff322 tool=terminal waited=9.2s grace=3.0s streak=1 queued=False`；回执（`messages` id 104527）`{"status": "running", "job_id": "tj_e466856ff322", "tool": "terminal", "started_at": "2026-12-18 11:20:17", "note": "本次调用耗时超过阈值，已转为后台继续执行，执行完成后系统会告知你。"}`。
  2. **结局消息（11:20:57，过）**：任务账 `status=ok event_id=6865`，库里入参原文 `{"command": "sleep 40", "timeout": 60}`；送进对话的唤醒原因正文是「后台工具调用结果返回了 / 调用时间：2026-12-18 11:20:17 / 调用入参： / command: sleep 40；timeout: 60 / 返回： / {"output": "", "exit_code": 0}」，没有一句指导语。
  3. **系统提示（过）**：重启后头 3 份请求的 system 消息里搜「慢工具让路」0 命中。
  4. **小满的应对**：拿到回执后没有重复发起，直接 `rest`（理由写的是「等 sleep 40 后台跑完，回来再报输出」）；结局到了被叫醒，发来「sleep 40 跑完了，40 秒，退出码 0…」。

---

## Phase 9: 第二步——界面三态 + 设置页开关（zhp 2026-12-18「推和开」）

范围 = US6 / FR-015 + FR-016 的设置页开关。两处页面文件（`interfaces/web/app-shell/index.html`、
`settings.html`）里混着别的会话没提交的改动——只在上面加本线的块，提交时按块拼（T002「第一步不改页面」到此为止）。

- [x] T038 [US6] 后台任务给页面发带任务号的事件（`infrastructure/ai/tool_jobs.py`：`_step_event` / `_announce_yield` / `_announce_end`，`PAGE_BRIEF = 140`；让路通知走守护线程，主循环不等界面）；步骤事件在任务线程里只留一个来路（`domain/lifecycle/runtime_context/__init__.py` 加 `set_current_tool_job_id` / `get_current_tool_job_id`；`interfaces/tools/registry.py::dispatch` 的观测看到「当前线程在跑后台任务」就不发，实例号照旧留给安全守卫——观测让位不等于守卫失明）→ `tests/test_tool_jobs.py::TestPageEvents`（8 条）+ `tests/test_tool_step_observer.py`（4 条）
- [x] T039 [US6] 按会话查后台任务结局的接口：`GET /api/employee/sessions/{id}/tool-jobs`（`application/console/session.py::tool_jobs`，只读、老的库没有这张表就是空；`application/api/employee_console_routes.py` 挂路由）→ `tests/test_tool_jobs_console.py`
- [x] T040 [US6] 设置项登记：`application/console/config_center.py` 加 `response_policy.tool_yield`（boolean，缺省开，不用重启；写实例 `app.yaml`，同段别的键不动）→ `tests/test_tool_jobs_console.py`
- [x] T041 [US6] 页面「执行过程」三态（`interfaces/web/app-shell/index.html`）：① 时间线「调用」行——没有返回行 = 执行中（走秒；同一轮里排在前一步后面的 = 等前一步）；返回是「执行中」回执 = 已转后台（排队中），结局按任务号查 T039 的接口：还在跑 / 已结束（带返回开头 1500 字）/ 失败（带结局的说法）；有真返回照旧 ✓；超过 30 分钟没动静的写「没有返回」，不冒充「执行中」；② 实时步骤行按任务号认（带任务号的另起一行——同名的前后两次调用并成一行的话，前一次的结局就没处落）；③ 转到后台那一步晚到的「结束」不动界面——顶部「正在…」提示行不再被清（第一步的已知毛病）；④ 工具起了 / 转后台 / 结束都催时间线重画（节流 150ms；后两者强制——结局不往对话记录里落新消息，签名感知不到）→ `tests/test_tool_yield_page.py`（10 条：页面里真实的函数抽进 node 回放；每条规矩做过「改坏对照」）
- [x] T042 [US6] 设置页「通用」加一行开关「慢工具让路」（`settings.html`，写 T040 的键；每次醒来生效）
- [x] T043 [US6] 真实窗口量测（zhp「只换皮不算优化；动手前先量」）：隔离引擎 + 同一份种子数据，壳窗口缺省 980×680 / 最小 760×560 各量一遍。量出一处要收的——带状态标的行在 760 宽下把入参摘要挤到第二行（行高 32→44，还拖一条孤尾巴）→ 定成「工具名 + 状态占一行，摘要只占剩下的宽度、放不下就省略」，不带状态标的行照旧；收后两个尺寸下 7 行全部 32px、不折行、不溢出。设置页开关与标题同行、说明 1~2 行（页面原有的 6px 横向溢出与这次无关，改前就有）。实时回放按实锤时序喂事件，复现「提示行被清」并确认修掉。测试台 `ui_e2e.py --drawer` 26/26、零脚本错误。前后对照图在 `tests-ui/artifacts/s008/`（不入库）
- [x] T044 [US2] 云端 Windows 测试红的一条（2026-12-18 推送后 CI `engine-windows-test`：`test_cross_process_preempt_mark_counts_as_a_call` 报 `KeyError: 'status'`）：Windows 系统时钟约 15.6 毫秒才走一格、且与文件修改时间同源，工具起跑后一瞬间落的跨进程标记 mtime 等于起点值，严格「晚于」把它当旧账漏掉 → `infrastructure/ai/agent.py::PREEMPT_MARK_CLOCK_SLACK_S = 0.02`；回归测试在本机复现机制（把标记的 mtime 设成起点 → 修前漏判）。zhp 点头后（2026-12-18「搞」）单独提交推送 `1b139e5`——只带时钟修复的 5 个改动块（同一批文件里第二步的块留给下一个提交），副本全量 2927 过 / 29 跳过 / 0 失败。**云端验证（追记）**：运行 #50232242084 三个活全绿（`engine-windows-test` / `windows-build` / `release-gate`），此前红的 `test_cross_process_preempt_mark_counts_as_a_call` 不再红
- [x] T045 [US4] 排队测试的时序漏洞（2026-12-18 全量里撞上一次：`TestQueue::test_waiter_does_not_dispatch_until_a_slot_frees`）：测试只等了「后来那条排上队」，没等「先起那条真开跑」——拿到名额和开始派发之间有一小段空当，机器忙时线程会被挂起几十毫秒。用「每步故意放慢 400 毫秒」的 pytest 插件确定性复现（修前这条必挂、整份文件挂 4 条）→ `_wait_dispatched`：两个起占位任务的辅助函数等到真派发再返回；两条「用时 0 秒」这类对机器快慢敏感的断言改成只断言格式 / 和任务账一致。修后整份文件正常速度连跑 3 遍全过、极端放慢下 58/58
- [x] T046 [US6] 第二步上真机并核对（zhp 2026-12-18「搞」；2026-12-18 做完）。上真机：9 个文件（5 个整文件 + 3 个共享文件按「真机现有 + 本线的块」现拼 + `agent.py` 真机现有 + 时钟修复）定点拷贝，备份在 `backups/20261218-pre-sync-008-step2/`；上线版先在「真机代码副本 + 上线文件」上过 8 份测试 173 条、包内解释器导入检查过。14:26 别的会话重启过一次（载的是拷贝前的旧代码），14:47 我挑空档重启载入（等空档一次即中、旧进程 11 秒退干净、语音会话自恢复）。核对（quickstart 第 8~10 项）：
  - **第 8 项三态**：真机实测 `TOOL_YIELD job=tj_859f241044d0 tool=terminal waited=11.8s grace=3.0s` → 页面那条调用行先后显示「执行中 58 秒」→「已转后台 29 秒」（走秒）→「✓ 已结束」，三张截图零脚本错误；`TOOL_JOB_DONE … status=ok duration=90s event=6920`；结局按约定格式进对话记录（调用时间 / 调用入参 `command: sleep 90；timeout: 150` / 返回开头）；她的思考与发言确认「转后台等通知、收到回执」。
  - **第 10 项开关**：设置 API 翻关 → `app.yaml` 落 `response_policy.tool_yield.enabled: false`（同段 `preempt_kinds` 原样）→ 重跑 sleep 45 + 说话：**无 `TOOL_YIELD`**、照旧等命令跑完（前台回执正常），页面照常显示「执行中 N 秒 → ✓」；翻回开 → `enabled: true`。
  - **第 9 项**：真机数据里没有「连结局都没有」的天然标本（被打断的旧调用页面如实显示「已结束」并带结局说法）——规矩由页面回放单测咬住（改坏对照过），真机相邻真态核验通过。
  - 第二步推送 `ce0d9a4` 后云端 Windows 红 5 条：页面回放测试喂 node 的脚本没显式按 UTF-8 编码（Windows charmap 编不了中文，Mac 缺省 UTF-8 本地一直绿）→ `a796a48` 修复。

---

## Dependencies

- T003/T005/T006 互不依赖（不同文件），可并行；T004/T007 分别紧随 T003/T006。
- T008 依赖 T003（策略类型）、T005（表与方法）、T006（事件种类）；T009 紧随 T008。
- T010 依赖 T008；T011 依赖 T003；T012–T019、T026 都依赖 T010（同一测试文件按故事续写）。
- T017 依赖 T008 的 `reconcile_tool_jobs`。
- T020 可在 T010 之后任何时点写；T021–T023 在全部实现任务之后。
- T028–T031（名额满了排队）在 T008 / T010 之后做，2026-12-17 同日完成。
- T032（停机收口）在 T008 / T017 之后，2026-12-18 真机验证时补做；T033 在全部实现任务之后。
- T039 / T040 / T041 依赖 T038（页面按任务号认行，号得由任务线程给）；T042 依赖 T040；T043 在 T041 / T042 之后；T044 独立于第二步；T046 在 T038–T045 提交推送之后。

## Implementation Strategy

**MVP = US1**：T003 → T005 → T006 → T008 → T010 → T011 → T012。这一串跑通，「主人开口 → 慢工具让路」就在测试里立住了。

然后按 US2 → US3 → US4 → US5 逐个补齐（US3 的测试本来就是 US1 的对照组，可与 US2 并行写）。每个故事完成即跑一次聚焦测试；全部完成后跑护栏与全量。

**关掉即原样**是整个 feature 的安全带：任何一步让「策略为空」的路径多出一个分支，US3 的测试立刻红。

## Checkpoint

全部任务完成后：
- 聚焦与护栏测试全绿；全量与基线无新失败家族。
- `docs/design/tool-node-preempt.md` 在库；`AGENTS.md` 登记指向 008 的最新状态。
- 真机验证（2026-12-18 已由 agent 在 zhp 授权下做完，见 T033；quickstart.md「怎么验」保留为以后改动后的手动核对清单）。
- 第二步：已按块提交推送（zhp 2026-12-18「搞」）并上真机核对完（T046）；quickstart「怎么验」保留为以后改动后的手动核对清单。
- 2026-12-18 第二步回归：全量 3217 过 / 26 跳过 / 0 失败（第一次跑撞上 test_tool_jobs 一条排队测试的时序漏洞，已修，见 tasks.md T045）。
