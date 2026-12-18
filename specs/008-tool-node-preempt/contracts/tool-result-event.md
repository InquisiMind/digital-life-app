# Contract: `tool_result` 事件（后台工具结果）

**Feature**: 008 工具节点抢占 · **Date**: 2026-12-17 · 数据形状见 [../data-model.md](../data-model.md)

## 生产者

唯一生产者是后台任务收口（`infrastructure/ai/tool_jobs.py`）：

| 时点 | `status` | 说明 |
| --- | --- | --- |
| 后台线程里工具返回 | `ok` / `error` | 结局行先落 `tool_jobs`，再 `emit_event("tool_result", payload)` |
| 到最长运行时间仍未返回 | `timeout` | 同上；迟到结果丢弃 |
| 醒来对账发现任务不活在内存里 | `interrupted` | **不发事件**，直接把同一份 payload 渲染成文本写进当前对话 |

调用形态：`emit_event("tool_result", payload)`，在实例上下文里（`instance_channel` ContextVar 已设）调用，不带 `fire_at`、不带 `channel`。

## 注册（`config/event_types.yaml`）

```yaml
  tool_result:
    display_name: 后台工具结果
    trigger_type: system
    trigger_description: 一次被转到后台的工具调用有了结局（成功、失败、超时）——把结果送回给 TA
    priority: 6
    payload_schema:
      job_id: string
      tool: string
      tool_call_id: string
      session_id: string
      status: string
      status_label: string
      reason: string
      started_at: string
      duration_s: integer
      queue_wait_s: integer
      when_block: string
      arguments: string
      result: string
      truncated: boolean
      result_file: string
      result_block: string
    description: 慢工具让路后，后台任务的结局作为独立消息回到 TA 手里
    # 结局绝不合并：两个任务两个结局——防抖窗口必须为 0
    debounce_window_s: 0
    merge_policy: latest
    consumption_policy: on_trigger
    # 消息只说事实：调用时间、调用入参、返回（zhp 2026-12-18 定的格式）。
    # 不写行为指导，也不设当轮提示（note）。入参与返回由生产者截好，模板只排版
    # ——SafeFormatter 缺键渲染空串，不留裸占位符
    wake_prompt: |-
      后台工具调用结果返回了
      调用时间：{started_at}
      调用入参：
      {arguments}
      返回：
      {result_block}
    context_policy:
      include_history: true
      max_turns: 12
      include_rules: false
      include_daily: false
      include_consciousness: true
      include_session_digests: true
      include_entity_recall: true
      include_proactive_policy: false
      include_recent_sent: false
      include_vector_recall: false
```

- 防抖窗口必须为 0：`_apply_debounce` 对窗口为 0 的种类直接放行。
- 模板里每个占位符都必须是 payload 自带的键：给模型看的只有 `started_at`、`arguments`、`result_block` 三项；`status_label` / `when_block` / `reason` 等其余字段给事件清单、日志和界面用，不进消息。`SafeFormatter` 缺键渲染空串、不留裸花括号。
- `{result}` 原文不进模板：超长结果的截断说明写在 `result_block` 里；没有结果的结局（超时、被重启打断、排队超时）`result_block` 是一句原因，四种结局排版一致。
- `arguments` 是调用入参的展示文本，由 `tool_jobs.arguments_text` 产出——每个参数「键: 开头」、压成一行、「；」隔开，每个参数只留开头 300 字符、整条最多 600 字符，有省略在末尾注明。库里存的是入参原文（`dump_arguments` → `tool_jobs.arguments_json`），进程被硬杀后对账补送时再简化。
- 不带调用编号：`tool_call_id` 在 payload 里（事件清单 / 界面用），但不进消息——服务商把请求渲染成模型输入时把它滤掉了，模型读不到（2026-12-18 实测，见 research.md §1.8）。模型认「哪次调用」靠入参开头和调用时间。
- 没有提示层：这个事件不设 `note`，`render_event_note` 对它返回空串——结局到达的那一轮不多出任何指导模型怎么做的话。
- 注册表给不出这份模板时（没登记，或只会给通用的「我醒了」），`tool_jobs.render_result_text` 用模块自己的兜底，格式不变。

## 消费者（必须同一个改动里同步）

| 消费者 | 位置 | 要求 |
| --- | --- | --- |
| 会话中途注入 | `infrastructure/ai/agent.py` `_AUTO_CONSUME_SIGNAL_KINDS` | 加入 `tool_result`：全文注入 + 自动消费（信号池路径和扫库路径都认这个集合） |
| 订阅闸 | `domain/lifecycle/events.py` `_ALWAYS_PASSTHROUGH_KINDS` | 加入 `tool_result`：实例自订了订阅清单也不会把结局丢掉 |
| 中途注入文案 | `infrastructure/ai/agent.py::_render_signal_message` | `kind == "tool_result"` 时头只写 `[#<eid> · 会话中途送达]`（正文第一行「后台工具调用结果返回了」就是标题），不写「新消息到达 / 已自动标记为已读」；`[#<eid> · ` 前缀留给投递去重计数 |
| 唤醒渲染 | `domain/lifecycle/heartbeat.py::render_event_facts` | 现成机制，无改动；提示层 `render_event_note` 对它返回空串（没有 `note`） |
| 多事件清单标题 | `heartbeat.py::_event_title` | 读 `payload.reason`，生产者必带 |
| 巡检夹具 | `tests/test_event_note_channel.py::_min_payload` | 补 `tool_result` 的最小 payload |

## 送达语义

- 实例醒着（affair 在跑且本进程有 wake）：进信号池，下一次 `_chat` 开头注入为 `role="user", tool_name="wake_signal"` 行，事件被消费。
- 实例休息中：`_wake_or_inject` 起后台线程叫醒，这条事件就是唤醒源。
- 断路器熔断 / 叫醒失败：事件留在 `events` 表，60 秒 cron 兜底。
- 送达失败（持久化事务失败）：不消费、不清池，下一次 `_chat` 重试（现有 write-then-show 规则）。

## 不变量

1. 一个 `job_id` 至多产生一条 `tool_result` 事件；`interrupted` 不产生事件。
2. 事件 payload 的 `result` 不超过 8000 字符；超长时 `result_file` 必有且指向实例数据目录下真实存在的文件。`arguments` 每个参数不超过 300 字符、整条不超过 600 字符加一句省略说明。
3. `tool_result` 不在任何实例的 `preempt_kinds` 里（内置缺省不含；它不该触发模型思考抢占）。
