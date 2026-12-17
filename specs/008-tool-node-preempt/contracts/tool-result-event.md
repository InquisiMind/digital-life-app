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
      when_block: string
      result: string
      truncated: boolean
      result_file: string
      result_block: string
    description: 慢工具让路后，后台任务的结局作为独立消息回到 TA 手里
    # 结局绝不合并：两个任务两个结局——防抖窗口必须为 0
    debounce_window_s: 0
    merge_policy: latest
    consumption_policy: on_trigger
    # 展示字段（status_label / when_block / result_block）由生产者算好，
    # 模板只排版——SafeFormatter 缺键渲染空串，不留裸占位符
    wake_prompt: |-
      🔧 后台工具有了结局（这是我之前转到后台继续执行的那次调用）。
      工具：{tool}（调用标识：{tool_call_id}）
      结局：{status_label}；{when_block}
      {result_block}
    note: |-
      这是之前转到后台的那次调用的结局，不是新任务：接着处理结果即可；若主人有新话，先回应主人。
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
- 模板里每个占位符都必须是 payload 自带的键（`status_label`、`when_block`、`result_block` 由生产者算好），`SafeFormatter` 缺键渲染空串、不留裸花括号。
- `{result}` 原文不进模板：超长结果的截断、落文件指引都写在 `result_block` 里，四种结局（含没有结果的两种）排版一致。

## 消费者（必须同一个改动里同步）

| 消费者 | 位置 | 要求 |
| --- | --- | --- |
| 会话中途注入 | `infrastructure/ai/agent.py` `_AUTO_CONSUME_SIGNAL_KINDS` | 加入 `tool_result`：全文注入 + 自动消费（信号池路径和扫库路径都认这个集合） |
| 订阅闸 | `domain/lifecycle/events.py` `_ALWAYS_PASSTHROUGH_KINDS` | 加入 `tool_result`：实例自订了订阅清单也不会把结局丢掉 |
| 中途注入文案 | `infrastructure/ai/agent.py::_render_signal_message` | `kind == "tool_result"` 时头写「后台工具结果 - 会话中途送达」，不写「新消息到达 / 已自动标记为已读」 |
| 唤醒渲染 | `domain/lifecycle/heartbeat.py::render_event_facts / render_event_note` | 现成机制，无改动 |
| 多事件清单标题 | `heartbeat.py::_event_title` | 读 `payload.reason`，生产者必带 |
| 巡检夹具 | `tests/test_event_note_channel.py::_min_payload` | 补 `tool_result` 的最小 payload |

## 送达语义

- 实例醒着（affair 在跑且本进程有 wake）：进信号池，下一次 `_chat` 开头注入为 `role="user", tool_name="wake_signal"` 行，事件被消费。
- 实例休息中：`_wake_or_inject` 起后台线程叫醒，这条事件就是唤醒源。
- 断路器熔断 / 叫醒失败：事件留在 `events` 表，60 秒 cron 兜底。
- 送达失败（持久化事务失败）：不消费、不清池，下一次 `_chat` 重试（现有 write-then-show 规则）。

## 不变量

1. 一个 `job_id` 至多产生一条 `tool_result` 事件；`interrupted` 不产生事件。
2. 事件 payload 的 `result` 不超过 8000 字符；超长时 `result_file` 必有且指向实例数据目录下真实存在的文件。
3. `tool_result` 不在任何实例的 `preempt_kinds` 里（内置缺省不含；它不该触发模型思考抢占）。
