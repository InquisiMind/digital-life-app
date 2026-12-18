# Data Model: 工具节点抢占（慢工具让路）

**Feature Branch**: `008-tool-node-preempt` · **Date**: 2026-12-17 · **Spec**: [spec.md](spec.md) · **Research**: [research.md](research.md)

本 feature 新增三样数据：一张持久表（后台任务）、两种消息形态（执行中回执、工具结果消息）、一组配置。存储全部落在实例自己的 `state.db` / `events` 表里，不新增库文件。

## 实体一：后台任务（ToolJob）

一次被转到后台继续执行的工具调用。内存里一个对象，`state.db` 里一行。

| 字段 | 类型 | 存储 | 说明 |
| --- | --- | --- | --- |
| `job_id` | str | 表主键 | `tj_` + 12 位十六进制；回执与结局消息都带它 |
| `instance_id` | str | 表 | 所属实例（事件通道、对账都按它隔离） |
| `session_id` | str | 表 | 让路发生时的会话；只做溯源——结局送到实例当下在跑的会话（事件通道按实例，不按会话） |
| `tool_name` | str | 表 | 工具名 |
| `tool_call_id` | str | 表 | 对应模型那次调用的号 |
| `arguments` | dict | 仅内存 | 工具参数（后台线程执行用）；原文另以 `arguments_json` 落表 |
| `started_at` | float（epoch 秒） | 表 | 转后台的时刻（排队时间从这里算；真正开始派发的时刻只在内存里，`dispatch_started_at`） |
| `deadline_at` | float（epoch 秒） | 表 | `started_at + max_runtime_s` |
| `status` | str | 表 | 见下方状态机 |
| `payload_json` | str \| NULL | 表 | 结局消息的 payload（结局落盘那一刻写入） |
| `arguments_json` | str \| NULL | 表（2026-12-18 补列） | 调用入参原文（一行 JSON，`tool_jobs.dump_arguments`）；让路落行时写入——结局消息要带「调用入参」，进程被硬杀后对账补送时靠它。库里只存原文，给模型看的那一刻才按 `arguments_text` 简化 |
| `event_id` | int \| NULL | 表 | 结局事件的号；`-1` = 没走事件、直接送进了对话；`NULL` = 还没送达 |

### 表定义（加进 `SessionDB.SCHEMA_SQL`，`CREATE TABLE IF NOT EXISTS`，老库打开即有）

```sql
CREATE TABLE IF NOT EXISTS tool_jobs (
    job_id        TEXT PRIMARY KEY,
    instance_id   TEXT NOT NULL,
    session_id    TEXT NOT NULL,
    tool_name     TEXT NOT NULL,
    tool_call_id  TEXT,
    started_at    REAL NOT NULL,
    deadline_at   REAL NOT NULL,
    status        TEXT NOT NULL,
    payload_json  TEXT,
    arguments_json TEXT,
    event_id      INTEGER
);
```

`arguments_json` 是 2026-12-18 补的列：`SessionDB` 打开时发现表里没有它就 `ALTER TABLE tool_jobs ADD COLUMN`（和 `messages` 补列同一个做法），旧行读出来是空。

### 状态机

```
            让路（claim_yield，与「结果到达」互斥，同一把锁下二选一）
  [内存中] ───────────────────────────► running（已落表）
     │                                      │
     │ 宽限内返回                            ├─ 工具返回 ──► ok | error
     ▼                                      ├─ 到最长运行时间 ──► timeout
  （正常结果，不落表）                        ├─ 实例停机时工具以失败返回 ──► interrupted（不发事件，下次唤醒补送）
                                            └─ 进程被硬杀 ──► interrupted（下次唤醒对账时补）
```

- `running`：后台线程在跑。只有让路了的任务才有这一行；宽限内返回的工具不留任何痕迹。
- `ok` / `error`：工具返回。结局行先写、再发 `tool_result` 事件、最后回填 `event_id`。
- `timeout`：到最长运行时间仍未返回。结局行 + 事件照常，后台线程随工具自身超时结束，迟到结果丢弃。排队中的任务到点仍没排上也是 `timeout`（清单标题「<工具> 排队超时，没有执行」；消息里「返回」下写「后台名额一直占满，排队 N 秒仍没轮到，这次调用没有执行」），线程不再派发。
- `interrupted`：两条来路，结局相同（清单标题「被重启打断，没有结果」；消息里「返回」下写「引擎在它跑完前重启，没有结果」）。① 实例进程收到停机信号后工具以失败返回（整机停机把工具子进程一并掐掉，2026-12-18 真机实测）——后台线程当场记账，不发事件，`event_id` 留空；② 醒来对账时发现 `running` 却不活在内存里（进程被硬杀）。两条都由对账在下一次唤醒时直接写进当前对话，记 `event_id = -1`。停机前刚好跑完的是真结果，照常走 `ok` / `error`。

不变式（测试要钉住）：

1. 一个 `job_id` 从 `running` 出发只走到一个终态，终态不回退、不重复。
2. 每个终态行最终 `event_id` 非空（真事件号或 `-1`）。
3. 让路判定与结果到达互斥：同一时刻只发生一个（见「并发协议」）。
4. 「结局已落盘但 `event_id` 为空」只能出现在「进程在两步之间退出」「事件投递失败」或「实例停机收口（有意不发事件）」三种情形，由对账收口。
5. 同一时刻占着后台名额在跑的任务不超过 `max_background`；排队中的任务到截止仍没排上则不派发。

### 并发协议（主循环线程 ↔ 后台线程 ↔ 看门狗）

三方共用任务对象上的一把锁，临界区里只做标志位读写：

| 谁 | 临界区内做什么 | 临界区外做什么 |
| --- | --- | --- |
| 后台线程（工具返回时） | 记下结果；读「是否已让路且未收口」 | 是 → 写结局行、发事件 |
| 主循环（宽限用完时） | 结果没到 → 写 `running` 行、标记已让路、起看门狗 | 出回执 |
| 看门狗（到最长运行时间） | 结果没到且未收口 → 标记已收口 | 写 `timeout` 结局行、发事件 |
| 后台线程（派发前取名额） | 任务已被看门狗关掉 → 不派发；否则在跑数小于 `max_background` 且没有更早的在排队 → 占一个名额、记派发时刻 | 都不满足 → 标记「排队中」，睡 `SLOT_POLL_S` 再看 |

锁的顺序恒为「任务锁 → 模块锁 / 库锁」，反向不存在，不会死锁。后台名额只数「正占着名额在跑」的任务（含没让路的），排队的不算；结果出来或收口即还回。

## 实体二：执行中回执

对话记录里**这次调用的那一条答复**（`messages` 表 `role='tool'` 行，`tool_call_id` 即该调用的号）。内容是一段小 JSON：

```json
{"status": "running", "job_id": "tj_…", "tool": "terminal",
 "started_at": "2026-12-17 20:15:03",
 "note": "本次调用耗时超过阈值，已转为后台继续执行，执行完成后系统会告知你。"}
```

还在排队等后台名额的回执多一个 `"queued": true` 键，`note` 换成「后台名额已满，这次调用已排队，等有空位会自动开始执行；执行完成后系统会告知你」。

说明只说事实，是 zhp 2026-12-18 定的措辞；这个功能不改系统提示，也不写行为指导。

约束：
- 必须小（远小于 8000，不会被截断、不触发旧结果压缩的 100 字符门槛之外的任何特殊处理）。
- 不得含 `preview` / `sent` / `__l4_block__` / `resting` 键——派发后的钩子靠它们判断。
- 只出现一次：同一 `tool_call_id` 的第二条 `tool` 行会被 `_sanitize_payload_messages` 当孤儿删掉，所以结局不碰这个号。

## 实体三：工具结果消息

把后台任务的结局送到模型手里的独立消息。一个 payload，三种投影：

| 投影 | 何时 | 形态 |
| --- | --- | --- |
| `tool_result` 事件的 payload | 结局产生时 | `events` 表一行（持久） |
| 唤醒提示 / 会话中途注入的 user 行 | 送达时 | `messages` 表 `role='user', tool_name='wake_signal'`；文案由 yaml `wake_prompt` 渲染 |
| 多事件唤醒的清单行 | 与别的到期事件一起叫醒 | `[eid] 后台工具结果 - <reason>`，模型 `sense_event_detail` 看全文 |

### payload 字段

| 字段 | 类型 | 必有 | 说明 |
| --- | --- | --- | --- |
| `job_id` | str | 是 | 任务号 |
| `tool` | str | 是 | 工具名 |
| `tool_call_id` | str | 是 | 对应调用的号 |
| `session_id` | str | 是 | 溯源 |
| `status` | str | 是 | `ok` / `error` / `timeout` / `interrupted` |
| `status_label` | str | 是 | 成功 / 失败 / 超时未结束 / 被重启打断，没有结果 |
| `reason` | str | 是 | 一句话标题，如「terminal 执行完毕（成功）」（多事件清单的标题） |
| `started_at` | str | 是 | 转后台的时刻（`YYYY-MM-DD HH:MM:SS`）——消息里的「调用时间」；排过队的从这里起算总用时 |
| `duration_s` | int | 是 | 用时秒（含排队）；`timeout` 记最长运行时限，`interrupted` 记 `-1` |
| `queue_wait_s` | int | 是 | 排队等后台名额花了多久；没排过队为 `0`，排队到截止没排上记最长运行时限 |
| `when_block` | str | 是 | 给事件清单 / 日志 / 界面用的一行（不进消息）：「开始于 …，用时 N 秒」，排过队附「（其中排队 M 秒）」；超时 / 排队超时 / 被打断各有措辞 |
| `arguments` | str | 是 | 调用入参的展示文本，消息里的「调用入参」：每个参数「键: 开头」、压成一行、「；」隔开，每个参数只留开头 300 字符、整条最多 600 字符，有省略在末尾注明（`arguments_text`） |
| `result` | str | 是 | 结果正文的内联部分；超过 8000 字符只留前 8000；`timeout` / `interrupted` 为空串 |
| `truncated` | bool | 是 | 正文是否被截 |
| `result_file` | str | 是 | 完整结果落的文件（绝对路径）；没落文件为空串 |
| `result_block` | str | 是 | 「返回：」下面的内容：结果原文，落了文件时附一行文件位置；没有结果时是一句原因（超时 / 排队超时 / 被重启打断 / 结局内容没留住） |

给模型看的只有 `started_at` / `arguments` / `result_block` 三项——zhp 2026-12-18 定的格式，只说事实：

```
后台工具调用结果返回了
调用时间：{started_at}
调用入参：
{arguments}
返回：
{result_block}
```

不写行为指导，也没有提示层（事件不设 `note`）。

**入参是模型认出「这是哪次调用」的依据，所以不带调用编号**：`tool_call_id` 在 payload 里（事件清单 / 界面用），但不进消息——服务商把请求渲染成模型输入时把它滤掉了，模型读不到（2026-12-18 用小满在用的模型实测，见 research.md §1.8），它读得到的只有消息正文。入参也不原样重复全文（那是模型自己刚写过的，zhp「担心重复太多」），只留能认出来的开头；`started_at` 与回执里的 `started_at` 是同一个值。其余字段（`status_label` / `reason` / `when_block` / 用时等）给事件清单、日志和界面用，不进消息；`result` 原文不进模板（截断与落文件在 `result_block` 里交代）。

结局判定：结果能解析成 JSON 字典且顶层 `error` 为真值、或 `status` 是 `error` / `timeout` → `error`；其余（含非 JSON 文本）→ `ok`。

### 外键关系

```
assistant(tool_calls[id=X]) ──► tool(tool_call_id=X, 回执, 含 job_id=J)      （让路那一刻）
                                   └────────────────► user(wake_signal, payload.job_id=J)   （结局送达时）
tool_jobs[J] ── event_id ──► events[eid]（kind=tool_result, payload.job_id=J）
```

结局消息与回执靠 `job_id` 关联；结局不再引用 `tool_call_id` 作为配对键。

## 实体四：配置（`apps/<id>/config/app.yaml`）

```yaml
response_policy:
  preempt_kinds: [perception_signal, message, group_message]   # 已有：「有人叫」清单，两处共用
  tool_yield:                                                    # 新增，整段可省
    enabled: true          # false = 关闭即原样
    grace_s: 3             # 有人叫之后再看几秒
    max_runtime_s: 1800    # 后台任务最长运行时间
    max_yields: 6          # 一轮行动里最多让路几次
    max_background: 6      # 同时最多几个后台任务
```

校验（读取点做，越界或类型不对就回缺省并记一条 warning，不抛异常打断唤醒）：

| 键 | 缺省 | 合法范围 |
| --- | --- | --- |
| `enabled` | `true` | 布尔 |
| `grace_s` | `3` | 0.5 ~ 60 |
| `max_runtime_s` | `1800` | 30 ~ 86400 |
| `max_yields` | `6` | 0 ~ 20 |
| `max_background` | `6` | 1 ~ 16 |

生效条件：`enabled` 为真且 `preempt_kinds` 非空。

## 不变式汇总

- 一条 `tool_call_id` 至多一条 `tool` 行（回执或真实结果，二选一）。
- 一条回执（`status=running`）最终对应恰好一条 `tool_result` 消息（四种终态之一），重启也成立。
- 没让路的工具调用：不写 `tool_jobs`、不发事件、对话记录与改造前逐字一致。
