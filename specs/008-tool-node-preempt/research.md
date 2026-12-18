# Research: 工具节点抢占（慢工具让路）

**Feature Branch**: `008-tool-node-preempt` · **Date**: 2026-12-17 · **Spec**: [spec.md](spec.md)
**Status**: 研究完成，无待澄清项

本文只记「写计划要用的代码事实」和「据此定的设计决定」。行号取自 2026-12-17 工作树。

## 0. 问题在哪一段

会话循环（`infrastructure/ai/agent.py::AIAgent.run_conversation`）分两种节点：

| 节点 | 现状 | 出处 |
| --- | --- | --- |
| 模型思考（LLM 调用） | 清单内新事件到达 → 掐断在飞调用、重拼、重请求（已上线） | `_preempt_watch` agent.py:1821–1852；`except ChatCancelled` 564–591 |
| 等工具（tool 节点） | 严格同步阻塞：`registry.dispatch(...)` 不返回，循环不动 | 三处派发点 agent.py:900、904、921；`ToolRegistry.dispatch` interfaces/tools/registry.py:156–203 |

「有人叫」的清单是 zhp 2026-11-16 定的响应策略：`apps/<id>/config/app.yaml` 的 `response_policy.preempt_kinds`（小满：语音感知、私聊消息、群消息）。全仓只有 `domain/lifecycle/scheduler.py:517–547 _load_preempt_kinds` 一个读取点，没有 schema 校验、没有设置页入口。**所以卡住的那半边正是工具节点**——2026-12-16 小满连发扫大盘命令，七分多钟没回应，就是这一段。

## 1. 关键代码事实

### 1.1 派发与结果处理

- `registry.dispatch` 永远返回 `str`（JSON 文本），自身兜底所有异常（`_dispatch_inner` registry.py:205–259，连 `BaseException` 都转成 `tool_error`）；结果按工具上限截断（缺省 8000 字符，`terminal`/`execute_code` 100_000）。
- 派发前后发界面观测事件 `agent_step`（start / end），end 在结果出来之后才发（registry.py:159–168、193–202）。页面 `interfaces/web/app-shell/index.html:4584` 收到 start 画「进行中」卡、收到 end 画「完成」卡，不按调用号配对。
- 派发之后循环里检视结果的钩子（agent.py:922–953）：
  - `reveals_tools_on` 授予/收回：结果是没有 `preview` 的 JSON 字典就**收回**（`rest` 声明了 `reveals_tools_on=["record_thought"]`）。
  - 语音 `sent` 回写：只认 `send_message` 的结果。
  - 收工哨兵：对结果字符串做子串匹配（`"__l4_block__": true` / `"resting": true`）。
  - 用量记账 `_note_tool_usage`（与内容无关）。
- 工具自身超时：`terminal` 缺省 180 秒、前台最长 600 秒；`execute_code` 300 秒；`web_search` 20 秒。**注册表层面没有超时**，也没法从外面打断一个同步 handler。

### 1.2 「有人叫」的信号怎么到达等工具的线程

- 事件进本进程且 affair 在跑：`_inject_to_running_session`（domain/lifecycle/events.py:867–954）→ 写内存信号池 `signal_new_events`，并且清单内种类会 `_preempt_fire_if_listed`（events.py:830–864）→ 进程内 `fire_cancel` 置 `_cancel_event`。
- 事件在别的进程产生（生产里语音感知在 master，agent 在实例进程）：走敲门分支 → 落**标记文件** `<runtime_home>/preempt/<instance_id>.stamp`（events.py:584–617）→ 实例进程被敲门后巡队列 → 进本进程信号池。
- `_cancel_event` 是「置位后不自动清」的：下一次 `_chat` 开头发现已置位就清掉，注释写明「fire 落在工具节点间隙：本轮 payload 已由 _chat 开头的软注入携带新事件，消费这次重拼意图即可」（agent.py:1824–1828）。
- `_cancel_event` 只在「单事件唤醒 + 清单非空」时注册（scheduler.py:1224–1229 多事件唤醒传空清单；agent.py:240–264）——多事件唤醒没有取消事件可用。
- 信号池条目带 `event_id` / `kind`（domain/lifecycle/session_events.py:38–79）；agent 用 `_injected_signal_event_ids` 记「本 wake 已注入过的事件」（agent.py:314、3457–3477）。

### 1.3 配对不变式——晚到的结果不能挂同一个调用号

- `_sanitize_payload_messages`（agent.py:4615–4720）：`tool` 行只按 `tool_call_id` 配对，**不看内容**；配对上的回执行原样保留。但同一个 `tool_call_id` 出现第二条 `tool` 行会被当成孤儿**删掉**（id 用过即弃）。
- 后到的 **user** 行安然无恙：清洗只删孤儿 tool 行、补头部 user；代码里已有同款先例——会话中途的人类事件就落成 `role="user", tool_name="wake_signal"`（agent.py:3929–3977）。
- 历史重载：`role == "tool"` 映射成 API 形状（domain/memory/memory/experience/renderer.py:149–171），user 行照常回放。
- 悬空修复只补**缺失**的结果：`_repair_unanswered_tool_calls`（agent.py:4558–4612）、`_patch_dangling_tool_calls`（scheduler.py:192–229）。回执是真 `tool` 行，两处都不会碰它——**所以回执一旦落库而结局没跟上，历史里会永远写着「执行中」**，这是故事 4 必须有独立账本的原因。

### 1.4 落盘

- 工具行：`self._append_message(session_id, "tool", result, tool_name=…, tool_call_id=…)` → `SessionDB.append_message`（infrastructure/ai/session_db.py:282–335），库是实例的 `state.db`。
- `SessionDB` 的连接 `check_same_thread=False` + `RLock` + WAL + `busy_timeout=5000`（session_db.py:51–66）——**别的线程可以用同一个 `SessionDB` 实例**。
- 事件表也在同一个 `state.db`：事件总线用 `domain/lifecycle/affairs/runtime._conn`（每次操作开一条新连接，events.py:191–196、affairs/runtime.py:185–197）。
- 历史会话里没有任何「后台任务 / 回执」的表或字典；没有测试覆盖「tool 行是非最终结果」。

### 1.5 事件通道

- `emit_event(kind, payload, fire_at=None, channel=None)`（events.py:410）：未注册种类直接 `ValueError`；防抖窗口为 0 不合并；插入 `events` 表后 `_wake_or_inject`。
- `_wake_or_inject`（events.py:525）：affair 在跑且本进程有 wake → 进信号池（下一次 `_chat` 开头注入）；休息中 → 起后台线程叫醒；断路器熔断时留着等 cron；cron 每 60 秒兜底。
- 新增一种事件要动的地方：`config/event_types.yaml` 条目（`wake_prompt` + `note` 模板）；agent.py:4536 `_AUTO_CONSUME_SIGNAL_KINDS`（会话中途「展示全文 + 自动消费」）；events.py:101 `_ALWAYS_PASSTHROUGH_KINDS`（实例自订了订阅清单时不会被丢）；`tests/test_event_note_channel.py::_min_payload`（全 kind 巡检）。
- 没有任何测试写死事件种类的完整清单（只有 `>= 15`）。
- 子代理先例（`docs/design/background-subagent.md`、domain/service/delegate.py:336–366）：结果回传复用 `message` 事件、带 `subagent_report` 标记——那是「代理之间说话」，还往对话账本 `messages.db` 里记一笔；工具结局不是对话消息，不该进对话账本。
- 提示层/事件层渲染：`render_event_facts` / `render_event_note`（domain/lifecycle/heartbeat.py:455–495），模板来自 yaml，`SafeFormatter` 缺字段渲染空串、不留裸占位符。多事件唤醒只列清单 `[eid] 类型 - 标题`，标题取 `payload.reason|text|name`（heartbeat.py:588），模型再 `sense_event_detail` 看全文。
- 会话中途注入的文案 `_render_signal_message`（agent.py:4733–4804）是按「新消息」写的（头「新消息到达」、尾「已自动标记为已读，不强制即时回复」）。

### 1.6 把工具挪到线程，上下文带得过去吗

- Python ≥ 3.11 线程不自动继承 ContextVar；仓库已有三处 `copy_context()` 先例：唤醒线程本体（scheduler.py:1488–1491）、记忆预取 `facade._submit_with_context`、唤醒后整理线程（scheduler.py:1733–1756）。
- 工具在执行中**读**的上下文（实例身份、会话号、事件窗口、事件平台、模型上下文等约 10 个）全在派发前就设好了——**派发那一刻拷一份即可**。唯一顺序敏感的是发消息的语音预读偏移（agent.py:898 在派发前才设），同样被「派发时拷」覆盖。
- 工具在执行中**写**且别人事后读的 ContextVar 只有一个：`send_message` 里 `set_current_conversation_id` → `sense_conversation` 读（action_tools.py:1529、sense_tools.py:398）。后台跑完的 `send_message` 写不到主线程上下文，后续 `sense_conversation` 的智能缺省退回唤醒时的窗口——影响很轻，记入风险表。
- 其余「工具里 set 再用」的都是同一次调用内自洽（`computer_tools.py:252`、`domain/todos/crud.py:603`）。
- 没加锁的模块级可变状态：注册表 `_tools`（`register_tool` 工具会热加载）、几个 `+=` 计数器、发消息的回复上下文镜像字典（本来就是为跨线程设计的）。后台最多一个任务 + 前台一个，并发面很小；丢一次计数无害。
- SQLite 层安全：要么每次新连接，要么 `check_same_thread=False` + 可重入锁。
- 没有工具依赖主线程或信号；`run_async` 在裸线程里走 `asyncio.run` 分支（和今天的唤醒线程一样）。

### 1.7 测试与提示词

- 循环测试模板：`tests/test_loop_ceiling_graceful_exit.py`（假 `_chat` + `monkeypatch.setattr(tool_registry, "dispatch", …)` + `session_db=None` + lambda 桩）。
- 抢占相关：`tests/test_preempt_response_policy.py`、`test_preempt_knock_lane.py`、`test_first_call_depth.py`、`test_preempt_event_merge.py`。
- 配对护栏：`tests/test_agent_wake_repair.py`、`test_payload_pairing_invariant.py`、`test_tool_context_compaction.py`。
- 边界护栏：`tests/test_architecture_layers.py`（基座层不得 import business）、`tests/test_tool_face_consistency.py`。
- conftest 没有实例上下文夹具，各测试自己设/复位 `set_current_instance_id`，并把 `get_app_instance_id` 打成空串避免写真实 `apps/`。
- 模型须知的位置：`L4_LIFECYCLE_PROMPT`（domain/identity/system_prompts/__init__.py:11–51）是全局静态文本，头部纪律写明「必须静态以吃 prefix cache」；调度器拼系统提示 `_full_system = L4 + persona + 服务级附加`（scheduler.py:1171–1175）。

### 1.8 模型读不到调用编号（2026-12-18 实测）

- **请求侧**：运行时发给模型的 `messages` 里，assistant 的 `tool_calls[].id` 和 tool 消息的 `tool_call_id` 都在（小满最近的 dump 里两边逐字相等，形如 `call_00_` + 22 位）；服务商不给编号时运行时补 `call_<序号>`，所以编号一定有。
- **模型侧**：用小满当时在用的模型（百炼 `deepseek-v4.1-flash-1214`，`chat_completions`）做对照实验——同一段合成对话（一次 terminal 调用 + 工具返回），分别问「上次调用的入参」「上次调用的编号」「回执里写的是几点转后台」，各三遍：入参 3/3 答对，编号 3/3 答「看不到」，回执时间 2/3 答对（一次空）。即服务商把请求渲染成模型输入时滤掉了 `tool_call_id`；工具返回的**正文**模型读得到。zhp 让我自查：我自己（本会话的模型）不去查工具也看不到自己历次调用的编号，靠先后顺序配对。
- **结论**（zhp「不认的话参数要写清楚了」「基本就定稿了」）：结局消息不带调用编号（带了也是噪音）；模型认「哪次调用」靠入参和调用时间（与回执里的 `started_at` 同一个值）。入参不原样重复全文（模型自己刚写过的，小满最近约 3000 次调用里 terminal 中位 166 字符、execute_code 中位 499、最长 2500 多），每个参数只留开头 300 字符。
- **怎么复测**：直接调同一个接口；钥匙在数据根 `config/local.yaml` 的 `custom_providers[bailian-tokenplan].api_key`（实例目录 `secrets.env` 的 `LLM_API_KEY` 不是这把，会 401）。

## 2. 设计决定

### D1 让路规则：有人叫才算，宽限从第一条新事件起算

- **决定**：工具派发到后台线程，主循环每 0.2 秒看一眼「有没有清单内的新事件在排队」。没有 → 一直等到工具自己返回（行为与改造前逐条一致）。有 → 从看到的第一条算起再给宽限（缺省 3 秒）；宽限内返回按正常结果处理，仍未返回才让路。后续事件不延长宽限。
- **理由**：这就是 zhp 要的动态阈值——阈值不是「工具跑了几秒」，而是「有人叫了之后再给几秒」。没人叫时永不触发，故事 3 的安全带自然成立。
- **信号取两处并集**：① 内存信号池里有「清单内种类、且本 wake 未注入过」的事件（进程内路径，也是 zhp 说的「事件队列」）；② 跨进程标记文件的 mtime 晚于工具起点（别的进程产生的事件，master 落标记，比等敲门往返快）。两处都是只读窥视。`_cancel_event` 不用：多事件唤醒时它根本没注册，且它是电平信号分不清新旧。
- **不用「固定阈值」**：每个工具都定时转后台会让快工具也多绕一轮模型，整体更慢，还平白多出「执行中」。
- **备选**：直接复用 `_cancel_event`（多事件唤醒不可用）；等宽限前先查数据库里有没有到期未注入的事件（敲门往返是毫秒级，下一次 `_chat` 开头本来就会扫库，不值得多一次查询）。

### D2 回执就是这次调用的那条答复；结局另走一条独立消息

- **决定**：让路时给模型一张回执（JSON：`status=running`、任务号、工具名、开始时间、一句说明），由循环按现有路径落成这次调用的 `tool` 行。后台跑出的真实结果**不再**挂这个调用号，而是作为一条独立的 user 消息送达。
- **理由**：见 1.3——同号第二条 `tool` 行会被清洗删掉；user 行是代码里现成的「会话中途到达」形态，三条路径（重载、清洗、压缩）都已验证安全。
- **回执要避开的坑**：不含 `preview`（否则触发 `reveals_tools_on` 收回）→ 派发后钩子对「已让路」的结果跳过；不含 `__l4_block__` / `resting` / `sent` 键。
- **备选**：让结局改写回执行（违背「一次调用恰有一条答复」，且旧结果已被 `_write_log` 和审计写走）。

### D3 结局走新事件种类 `tool_result`，不复用 `message`

- **决定**：新增事件种类 `tool_result`（后台工具结果），payload 带任务号、工具、调用号、结局、耗时、结果正文（超长落文件）。会话中途到达时全文注入并自动消费；实例休息中到达时叫醒。文案分两层：事件层（yaml `wake_prompt`，落历史）+ 提示层（yaml `note`，只在当轮可见）。会话中途注入的头不写「新消息到达 / 已读」。
- **理由**：`events` 表本身是持久账本——任务完成到送达之间重启，结果不丢（FR-006）；叫醒、注入、防抖、cron 兜底全是现成的。结局不是人和代理之间的对话，不该像子代理回传那样进对话账本。
- ** Consumers 同步**：yaml 条目、`_AUTO_CONSUME_SIGNAL_KINDS`、`_ALWAYS_PASSTHROUGH_KINDS`、`_render_signal_message` 分支、巡检夹具。
- **备选**：复用 `message`（见上）；不建事件、直接往会话写一条 user 行（实例休息时没人叫醒它，重启前的窗口也会丢）。

### D4 重启收尾靠一张「后台任务」表

- **决定**：`state.db` 新增 `tool_jobs` 表（任务号、实例、会话、工具、调用号、起止、结局、事件号），让路时记一行 `running`，收尾时更新。每次唤醒装好历史后对一次账：`running` 却不在我这个进程的内存里 → 补「被重启打断」；结局已落盘但事件没发出去 → 直接把结局送进当前对话。
- **理由**：回执是真 `tool` 行，现有两处悬空修复都不会补它（1.3）；扫消息表猜「哪条回执没结局」要靠正文模糊匹配，脆。表很小，一行任务一行，也是第二步界面三态的数据源。
- **落账顺序**：先写结局行、再发事件、最后记事件号。进程若在「写行」与「发事件」之间死掉，行是「已结束未送达」，下次唤醒对账时直接送达——不会出现「先发了事件、行还写着 running」导致既补一条假的「被打断」又收到真结果的局面。
- **备选**：JSON 文件每个任务一份（查询与原子性都不如表）；只放内存（重启即忘，故事 4 做不到）。

### D5 后台线程带一份上下文副本

- **决定**：`contextvars.copy_context()` 在**派发那一刻**拷，线程里 `ctx.run(...)` 调 `registry.dispatch`。线程是守护线程，命名 `tool-job-<工具名>`。
- **理由**：1.6——工具读的上下文全在派发前设好；三处现成先例。
- **已知边界**：线程杀不掉。到最长运行时间仍没结束时，按超时收尾、释放后台名额、丢弃迟到结果；真实资源回收依赖工具自身超时（重活 `terminal`/`execute_code` 都有，且远短于 30 分钟缺省值）。

### D6 配置：挂在现有响应策略下，缺省即启用

- **决定**：`response_policy.tool_yield.{enabled, grace_s, max_runtime_s, max_yields, max_background}`，读取点挨着 `_load_preempt_kinds`（同一个 `app.yaml`、同一套候选路径）。「有人叫」清单直接用 `preempt_kinds`；清单为空整体不生效；`enabled: false` 关闭即原样。未写 `tool_yield` 段时取缺省值并**启用**。
- **理由**：FR-009 规定两处用同一份清单；zhp 要的就是小满立刻有这个能力（她已配清单），缺省启用才不必去改她的运行数据。别人没配清单的实例零变化。
- **备选**：缺省关闭（得改小满的 `app.yaml` 才生效，多一步人工）。

### D7 模型须知：按实例条件追加的静态块（2026-12-18 撤回）

- **现行决定**：不加模型须知——这个功能不动系统提示（zhp 2026-12-18「不要啥都往系统提示词塞」「一堆干扰指导模型行为的话」）。回执一句说明，结局消息只报调用时间、调用入参、返回；`system_prompts` 回到改造前的样子。故事 2 第 6 条相应改成「系统提示逐字一致」。
- **原决定**：一段静态文本 `TOOL_YIELD_PROMPT`，只在功能对该实例生效时由调度器追加到系统提示末尾；回执自身也带一句说明。
- **理由**：改全局 `L4_LIFECYCLE_PROMPT` 会让没开这个功能的实例也多读一段用不上的话、还白白打掉一次 prefix cache；条件追加对它们零影响，对开了的实例仍是静态块。
- **备选**：写进 L4（上述问题）；只写在回执里（模型第一次遇到前没有预期，故事 2 第 6 条要求说明里讲到）。

### D8 不设「不让路」豁免

- **决定**：所有工具走同一条规则，没有豁免清单、不给工具加声明。
- **理由**：zhp 2026-12-17：「从通用型的角度去看……理论上没有什么应该是需要豁免的；rest 只是很快就执行完了，发消息也一样；如果发消息本身就要花很多秒，那我也要卡它的。」收工休息、发消息在宽限内就返回，实际不会出现「执行中」。
- **留下的两处小边界（记风险表，不做特例）**：发消息被让路后若模型重发同文，语音尾部可能重念一遍（回执已写明别重发）；收工休息若真卡满宽限，哨兵会迟到成一条结局消息（正常毫秒级返回，碰不到）。

### D9 第一步不动页面

- **决定**：界面沿用现状——步骤卡在工具真正跑完前显示进行中，跑完收到真实的 end 事件后显示结果。三态卡（进行中带时长 / 已转后台 / 已结束带摘要）是第二步（故事 6）。
- **理由**：zhp 定的第一步 = 故事 1~5；页面每动一处渲染都要同步改 `tests/test_shell_voice_row_single_entry.py` 的回放桩，单独排更稳。

### D10 与模型思考抢占的关系

- 工具让路**不**受「单事件唤醒」闸限制：那道闸是为「不掐断批量唤醒的在飞思考」设的；让路不掐任何在飞调用，只是不再干等，多事件唤醒里主人开口照样会被工具卡住。
- 防风暴计数各自独立：模型思考那边的 `_preempt_streak` / `_preempt_disabled` 原样不动；让路这边是每轮行动一个计数，超过上限本轮不再让路。
- 让路后 `_cancel_event` 若是置位状态，下一次 `_chat` 开头按现有逻辑清掉，不会空烧一轮。

## 3. 风险与未决（已写进 plan.md 风险表）

- 线程不可杀（D5 已知边界）。
- `send_message` 的 `set_current_conversation_id` 在后台线程写了不回传（1.6）。
- 发消息让路后的语音账本、收工休息卡满宽限（D8）。
- 第一步里晚到的 end 事件会清一下页面顶部的「正在…」提示行（下一次思考流到来即恢复）。
- 结果正文超长：超过 8000 字符（注册表缺省上限）落文件，事件里只带这一段 + 文件位置；比前台直接进上下文少了一截，模型要看全文得多一次读文件。
