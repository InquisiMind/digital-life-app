# Quickstart: 工具节点抢占（慢工具让路）

**Feature Branch**: `008-tool-node-preempt` · **Date**: 2026-12-17 第一步（故事 1~5 + 配置文件项）；2026-12-18 第二步（故事 6：界面三态 + 设置页开关）

## 它解决什么

小满在等一条要跑一百秒的命令，这时你开口说话。改造前：命令不跑完，她说什么都得等着。改造后：你再给她最多 3 秒，还没完就把命令转到后台，先回应你；命令跑完，结果自动回到她手里。

没人开口时一切照旧——让路是「有人叫了才让」，不是定时器。

## 怎么开

看实例的 `apps/<id>/config/app.yaml`：

```yaml
response_policy:
  preempt_kinds: [perception_signal, message, group_message]   # 「有人叫」清单——有它就生效
```

- 已经配了 `preempt_kinds` 的实例（小满就是：语音、私聊、群聊三种）：**不用动任何东西**，缺省即启用。
- 只想开 / 关：设置 → 通用 →「慢工具让路」开关（第二步，2026-12-18）。改完下一次醒来生效，不用重启；下面的细调仍走配置文件。
- 想关掉或调参：

```yaml
response_policy:
  preempt_kinds: [perception_signal, message, group_message]
  tool_yield:
    enabled: false        # 关闭即原样
    # grace_s: 3          # 有人叫之后再看几秒（0.5 ~ 60）
    # max_runtime_s: 1800 # 后台任务最长运行时间（30 ~ 86400）
    # max_yields: 6       # 一轮行动里最多让路几次（0 ~ 20）
    # max_background: 6   # 同时最多几个后台任务（1 ~ 16）
```

配置每次唤醒时读，改了下一醒就生效，不用动运行数据。要重启引擎的是这套代码本身——第一次部署时重启一次。

## 怎么验

### 自动（第一步交付的测试）

```bash
.venv/bin/python3 -m pytest tests/test_tool_yield.py tests/test_tool_jobs.py \
    tests/test_tool_result_event.py tests/test_response_policy.py -q
```

`tests/test_tool_yield.py` 覆盖会话循环里的行为：没人叫不让路 / 有人叫宽限后让路 / 宽限内返回不出回执 / 宽限从第一条事件算 / 发消息不豁免 / 每轮让路上限 / 名额满了排队（有人叫照样让路、没人叫排队后自己跑） / 重启对账 / 停机登记接线 / 配对清洗不丢结局 / 结局送达不重复 / 线程上下文带得过去 / 各类失败退回照常等。`tests/test_tool_jobs.py` 另有一组「停机」：实例停机时工具以失败返回 → 记成「被重启打断」且不发事件、下次唤醒补送。

2026-12-18 真机实测：下面 1~7 项都在真机上走通过一遍，证据见 [tasks.md](tasks.md) 的 T033。

### 自动（第二步交付的测试）

```bash
.venv/bin/python3 -m pytest tests/test_tool_jobs.py tests/test_tool_step_observer.py \
    tests/test_tool_jobs_console.py tests/test_tool_yield_page.py -q
~/.cache/dl-ui/venv/bin/python3 tests-ui/ui_e2e.py --drawer   # 真浏览器、隔离引擎
```

`tests/test_tool_yield_page.py` 把页面里真实的函数抽进 node 回放：三态行、按任务号认行、晚到的「结束」不清顶部提示行、催重画。

### 手动（任一配了清单的实例）

1. 对它说：`用 terminal 跑 sleep 60，等结果`。
2. 命令跑起来约五秒后，再说一句话。
3. 看日志（`digital-life logs -f` 或 ROOT `var/logs/digital-life.log`）：

| 日志行 | 含义 |
| --- | --- |
| `TOOL_YIELD job=tj_… tool=terminal waited=5.1s grace=3.0s streak=1 queued=False — 转后台，先回应新事件` | 让路了：主循环不再干等，回了「执行中」回执。`queued=True` / 「转后台排队」= 当时后台名额已满，这次先排队、等有空位自动开跑 |
| `TOOL_JOB_DONE job=tj_… tool=terminal status=ok duration=60s event=…` | 命令跑完，结局已作为 `tool_result` 事件送出 |
| `TOOL_JOB_TIMEOUT job=tj_… tool=…` | 到最长运行时间仍未结束，按超时收尾；排队的任务到点没排上也走这条（标题「排队超时，没有执行」；给模型的「返回」下是「后台名额一直占满…这次调用没有执行」） |
| `TOOL_JOB_RECONCILED job=tj_… action=interrupted` | 重启后对账，补了「被重启打断」（进程被硬杀的情形） |
| `TOOL_JOB_RECONCILED job=tj_… action=redelivered status=interrupted` | 正常重启：停机时已记成「被重启打断」（见下行），这次醒来补送进对话 |
| `TOOL_JOB_INTERRUPTED_BY_SHUTDOWN job=tj_… tool=…` | 实例停机时后台命令被一并掐掉，按「被重启打断」记账（不当成工具失败），等下次唤醒补送 |

4. 对照对话记录（会话详情）：那次 `terminal` 调用的结果是一张 `status: running` 的回执，说明是「本次调用耗时超过阈值，已转为后台继续执行，执行完成后系统会告知你。」；约 60 秒后多了一条「后台工具调用结果返回了」的消息——只有调用时间、调用入参、返回三段，入参每个参数只留开头（形如 `command: sleep 60`），跟着小满对结果的汇报。系统提示里不该有任何相关说明：在 `apps/<实例>/data/sessions_dumps/` 最近一份请求的 system 消息里搜「慢工具让路」，应为 0。
5. 没人叫的对照：再让它跑一次 `sleep 20`，期间不说话——不出 `TOOL_YIELD`，对话记录里直接是命令结果。
6. 重启的对照：让路之后（出了 `TOOL_YIELD`）等她这一轮收工，再重启引擎——重启后对她说一句话，这一醒的对话记录里应有一条结局消息，「返回」下面写着「引擎在它跑完前重启，没有结果」（日志先有 `TOOL_JOB_INTERRUPTED_BY_SHUTDOWN`，醒来时 `TOOL_JOB_RECONCILED … action=redelivered status=interrupted`）。注意别在她回话的半途重启：会被记成「系统重启打断了我上一个工作段」，那是另一件事。
7. 排队的对照（可选）：把 `max_background` 临时改成 1，等下一醒；让小满同时开两条慢命令，期间说一句话——第二条的回执带 `"queued": true`，日志是 `queued=True — 转后台排队`；第一条跑完后第二条自动开跑；结局消息和平时格式一样（调用时间 / 调用入参 / 返回），排了多久只记在日志和任务账里。验完把配置改回去。
8. 界面三态（第二步）：重复第 1~2 步，同时开着「执行过程」。那条 `terminal` 的行应先是「执行中 N 秒」，让路后变「已转后台 N 秒」（当时后台名额满了则是「已转后台 · 排队中」）；命令跑完后变成 ✓「已结束」，点开能看到返回结果和后台用时。她转去回你话的时候，顶部「正在…」提示行不该被清空（第一步的毛病是后台那条晚到的「结束」把它清掉）。
9. 历史会话里没跑完的调用写「没有返回」，不写「执行中」。
10. 设置页开关：设置 → 通用 →「慢工具让路」关掉 → `apps/<实例>/config/app.yaml` 里多出 `response_policy.tool_yield.enabled: false`（同段别的键不动）；再跑第 1~2 步，不出 `TOOL_YIELD`、照旧等命令跑完；打开后恢复。
11. 模型思考被抢（LLM 调用看护，2026-12-24「改看护职责」）：趁她在回话（模型正在生成）再说一句话——日志里 `CHAT_PREEMPTED` 那行紧跟一行 `LLM preempt cut: …`，从上一个请求 dump 的时刻到它不超过 2 秒，她随后带着你的新话重答。自动对照：`.venv/bin/python3 -m pytest tests/test_llm_preempt_guard.py -q`（打空后等连接建好再掐、打空不清连接池、发包前丢弃都在里面）。上线后过一天再看一次账：掐断耗时里不该再有 60 秒的（查法见 `docs/design/tool-node-preempt.md` 3.1 末尾的日志行）。

## 已知边界（第一步）

- 后台线程杀不掉：到最长运行时间仍未结束时结局按超时回流、名额释放，但那个线程要等工具自己的超时才真正结束（`terminal` 前台最长 10 分钟、`execute_code` 5 分钟，都短于 30 分钟缺省值）。
- 后台同时最多 6 件、一轮里最多转 6 个到后台（缺省，zhp 2026-12-17）。名额满了不卡人：再来的慢工具照样转后台，先排队等空位（先转后台的先上），回执里带 `queued: true`；没人叫时它也排在队里等，轮到了自己跑。排队时间算在 30 分钟里，排到点仍没轮到就按超时收口（标题「排队超时，没有执行」）。一轮里转满 6 个之后，再来的慢工具照常在前台等——不报错、不算超时，这是防模型来回重发的刹车。
- 界面（第二步，2026-12-18 已做）：「执行过程」里每次调用一行三态——执行中（走秒）/ 已转后台（结局按任务号查）/ 已结束（带返回开头）。两条边界：服务型实例如果在**服务定义**里写了 `tool_yield` 整段，设置页开关写的是实例配置、会被定义文件压住（小满不涉及）；页面通知只送到「抽屉开着」的那个窗口，丢了靠时间线重画兜底。
- 结果超过 8000 字符时只把这一段送进消息，全文落在实例数据目录 `tool_results/` 下，消息里给文件位置。
