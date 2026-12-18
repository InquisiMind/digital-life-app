# Repository Guidelines

This is the concise AI-agent entry point for Digital Life.

Chinese version: [AGENTS.zh.md](AGENTS.zh.md). Detailed Claude guidance: [CLAUDE.md](CLAUDE.md).

## Quick Context

Digital Life is an event-driven autonomous LLM agent runtime. The system turns human messages, timers, routines, and initiative triggers into lifecycle events so an agent can continue work across wakeups.

## Progressive Loading

- Start with [CLAUDE.md](CLAUDE.md) for hard rules and commands.
- Follow [docs/development/development-workflow.md](docs/development/development-workflow.md) for every implementation task.
- Apply [docs/development/spec-kit-policy.md](docs/development/spec-kit-policy.md) before implementation.
- Use [docs/ai/context-loading-guide.md](docs/ai/context-loading-guide.md) to choose task-specific docs.
- Use [docs/architecture/current-system.md](docs/architecture/current-system.md) for current module responsibilities.
- Use [docs/development/commands-and-testing.md](docs/development/commands-and-testing.md) for commands and tests.
- For Python changes, load [docs/development/python-coding-standards.md](docs/development/python-coding-standards.md) and [docs/development/python-testing-and-review.md](docs/development/python-testing-and-review.md).
- Use [docs/operations/instances.md](docs/operations/instances.md) for instance operations.

## Before Implementation

Declare `Spec Kit Mode: full | lightweight | none` and a reason. Load
`specs/{feature}/` only for the active `full` or `lightweight` task. Those modes
authorize the official numbered Spec Kit branch; ordinary tasks do not create
branches unless explicitly requested.

For Python implementation or refactoring, use the project `python-development`
workflow. For Python review, use `python-review` and keep the review findings-first.

## Architecture Snapshot

- `gateway/` — runtime entry and instance supervisor.
- `interfaces/` — CLI, Feishu ingress, tools, skills, employee-console frontend.
- `application/` — use cases, normalized message workflow, console APIs, ingress checks, event service.
- `domain/` — lifecycle, memory, orchestration, execution semantics, feedback, identity, projects, flow logs.
- `infrastructure/` — AI runtime, HTTP, persistence, scheduler, config, filesystem, observability, extension registry.
- `business/{app}/` — business applications on top of the base runtime. The extension
  registry is the only coupling: `business/*/activate.py` registers tool modules, HTTP
  routes, admin endpoints, scheduler jobs, event types, event gates, tool-face policies,
  workspace providers, and rest context into the base.
- `apps/{id}/` — per-instance persona, config, memories, and runtime data.

## Commands

```bash
digital-life start
digital-life restart
digital-life status
digital-life logs -f
digital-life stop
python3 -m pytest
```

Do not use legacy Hermes gateway commands for this repository.

<!-- SPECKIT START -->
For active `full` or `lightweight` Spec Kit work, read the current feature plan
after applying the Spec Kit gate. Do not load feature plans for ordinary tasks.

Active feature plan: [specs/008-tool-node-preempt/plan.md](specs/008-tool-node-preempt/plan.md)
(tool-node preemption 慢工具让路; branch `008-tool-node-preempt`; status: **step 1 implemented 2026-12-17, deployed to the live machine and verified there 2026-12-18** (zhp「完整整体测试验证到真机之后，算结束」; T001–T037 done; step 1 pushed to the public repo (app main, a9e2b43..ffc6e70) 2026-12-18; full suite 3041 passed / 26 skipped / 0 failed; live engine running it since 2026-12-18 00:14; 2026-12-18 follow-up per zhp「不要啥都往系统提示词塞」= system prompt untouched, result message states facts only (call time / head of the arguments / return), call id withheld because the model cannot read it (verified), deployed to the live machine 11:11 and verified there, T034–T037); 第一步=让路 / 执行中回执 / 结果回流 tool_result 事件 / 重启对账（正常重启与进程被硬杀两条路都收成「被重启打断，没有结果」）/ 护栏（每轮让路 6 次、后台同时 6 个，名额满了排队）+ response_policy.tool_yield 配置; 第二步（2026-12-18 实现：界面三态 + 设置页开关，T038–T043，按块提交推送 ce0d9a4（+编码修复 a796a48），**已上真机核对完** = tasks.md T046）；云端 Windows 测试红 1 条的修复（T044，时钟粒度）已单独提交推送 1b139e5，云端全绿; 不设工具豁免（zhp 2026-12-17）; 设计产物 research.md / data-model.md / contracts/ / quickstart.md 同目录; 真机验证证据在 tasks.md 的 T033，以后改动手动核对清单 = quickstart.md「怎么验」)
Queued (landed locally, not pushed): [specs/007-rich-message-rendering/plan.md](specs/007-rich-message-rendering/plan.md)
(rich message rendering; branch `007-rich-message-rendering`; 切片A/B/C 已于 2026-12-05 落本地提交; US6/US8/US9 + T027/T058 未做)
Queued (planning complete, not active): [specs/004-lifecycle-single-executor/plan.md](specs/004-lifecycle-single-executor/plan.md)
(lifecycle single executor; branch `004-lifecycle-single-executor`; status: planning complete; 六刀：唤醒收权→出生热身→保活→回流总线→模块进程化→服务池化；搬家对账表 checklists/migration-inventory.md 是零丢失唯一账本)
<!-- SPECKIT END -->
