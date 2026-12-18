# Contract: 响应策略配置（`response_policy`）

**Feature**: 008 工具节点抢占 · **Date**: 2026-12-17

位置：`apps/<id>/config/app.yaml`（服务型实例先看服务定义目录下的 `app.yaml`，再看实例目录——沿用原 `scheduler._load_preempt_kinds` 的候选顺序）。

```yaml
response_policy:
  preempt_kinds: [perception_signal, message, group_message]
  tool_yield:
    enabled: true
    grace_s: 3
    max_runtime_s: 1800
    max_yields: 6
    max_background: 6
```

## 键

| 键 | 类型 | 缺省 | 合法范围 | 含义 |
| --- | --- | --- | --- | --- |
| `preempt_kinds` | list[str] | `[]` | 已注册的事件种类 | 「有人叫」清单。模型思考抢占（已有）和工具让路（新）**共用这一份** |
| `tool_yield.enabled` | bool | `true` | — | `false` = 关闭即原样 |
| `tool_yield.grace_s` | number | `3` | 0.5 ~ 60 | 有人叫之后，再给工具几秒 |
| `tool_yield.max_runtime_s` | number | `1800` | 30 ~ 86400 | 后台任务最长运行时间 |
| `tool_yield.max_yields` | int | `6` | 0 ~ 20 | 一轮行动里最多让路几次；`0` 等同不让路 |
| `tool_yield.max_background` | int | `6` | 1 ~ 16 | 同一实例同时最多几个后台任务（缺省 zhp 2026-12-17 定：「几个都好，比如五六个」） |

## 读取点

- 模块：`domain/lifecycle/response_policy.py`
  - `load_preempt_kinds(instance_id) -> list[str]`：原 `scheduler._load_preempt_kinds` 的实现搬到此处；两个调用方（调度器构造 agent、`events._preempt_fire_if_listed`）直接用它，原函数删除、不留兼容垫片（宪法 VII）。
  - `load_tool_yield_policy(instance_id) -> ToolYieldPolicy`：冻结数据类，`kinds` 直接取上一条的返回值。
- 每次唤醒构造 agent 时读一次（`domain/lifecycle/scheduler.py` 构造 `AIAgent` 处）。
- 没有 schema 校验层。设置页开关（第二步，2026-12-18）：配置中心登记字段 `response_policy.tool_yield`（boolean，缺省开，不用重启），写实例 `app.yaml` 的 `tool_yield.enabled`，同段别的键不动；宽限、上限等细调仍只走配置文件。

## 校验与回退

读取点逐键校验：类型不对或越界 → 该键回缺省并记一条 `RESPONSE_POLICY_INVALID` warning；整段读不出来（文件缺失 / YAML 坏了 / 不是字典）→ 全缺省。**任何情况下不抛异常打断唤醒。**

## 生效规则

```
active = tool_yield.enabled is True and len(preempt_kinds) > 0
```

- `active` 为假：工具派发路径与改造前逐字一致（直接 `registry.dispatch`），不建线程、不落表、不发事件。`active` 为真也不改系统提示——这个功能在任何情况下都不往系统提示里加东西（zhp 2026-12-18）。
- `active` 为真但某次调用让不了路（本轮让路次数已满 / 后台线程没起来）：同样走原路径——直接 `registry.dispatch`，不起线程；对话记录与改造前一致。不报错、不算超时：工具照常跑完或到它自己的超时，只是这段时间有人叫也不让路。
- 后台名额已占满**不算「让不了路」**：再来的慢工具照样起后台线程，只是线程先排队等空位（先来的先上）；有人叫且宽限用完照样让路，回执带 `queued: true`。`max_background` 管的是同时几个在跑，不是同时几个能被接受。

- **服务定义里写了 `tool_yield` 整段的实例**：读取取「第一个带这一段的文件」（定义目录在前），设置页开关写的是实例配置，会被定义文件压住——页面上看着是关了、实际没变。普通实例（小满）不涉及。

## 变更影响面（同一个改动里同步）

| 面 | 位置 |
| --- | --- |
| 读取点 | `domain/lifecycle/response_policy.py`（新）、`domain/lifecycle/scheduler.py`（构造 agent 处；不碰系统提示） |
| 持久文档 | `docs/design/tool-node-preempt.md`「配置」一节 |
| 设置页开关（第二步，2026-12-18） | `application/console/config_center.py`（字段登记）、`interfaces/web/app-shell/settings.html`（「通用」页一行开关，PATCH `/api/employee/config`）；行为测试 `tests/test_tool_jobs_console.py` |
