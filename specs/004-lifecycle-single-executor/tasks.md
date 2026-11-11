---
description: "Dependency-ordered implementation tasks for Digital Life"
---

# Tasks: 实例生命周期唯一执行者（Lifecycle Single Executor）

**Input**: `specs/004-lifecycle-single-executor/spec.md` 和 `plan.md`
**Branch**: `004-lifecycle-single-executor`
**刀序依赖**: US1（收权）与 US2（热身）互不依赖可并行；US3（保活）独立；US4（回流）依赖 R-1 落定；US5（模块化）依赖 US3+US4；US6（池化）依赖 US5。
**本轮价值取向（2026-11-03 zhp 拍板"宜早不宜迟"）**: 多实例内存痛点激活本 spec——US6 验收须含"多个人实例共享统一躯体，新增实例边际成本≈配置数据"；US1+US2 组合即"master 统一执行躯体"的首个可交付形态。

## Format

Use `- [ ] T001 [P?] [US?] Action with exact path and observable completion`.
Mark `[P]` only when tasks touch different files and have no dependency.

## Phase 1: Confirm Scope and Safety

- [ ] T001 重读 spec.md/plan.md/constitution 与 docs/architecture/current-system.md 中受影响章节，确认六刀边界未漂移
- [ ] T002 盘点工作区未提交语音 WIP（R-1）：列出与刀 1（events.py/scheduler.py）与刀 4（voice_output/web_voice）的同文件冲突面；刀 1 开工前将 WIP 提交为基线（须 zhp 点头提交）
- [ ] T003 确认验证命令与验收证据口径：focused pytest + 全量 + 双跑者守卫 + SC-001~006；语音首包 ~0.4s 基线口径写死在刀 4 验收
- [ ] T004 载入 python-development / python-testing-and-review 工作流标准

## Phase 2: Tests and Contract Guards

- [ ] T005 [P] 刀 1 守卫测试：tests/ 新增双跑者检测（同实例同窗口仅一个进程出现 WAKE_SESSION 日志）+ dispatch 执行者判定矩阵（是/非执行者 × 事件类，含敲门信号路径）
- [ ] T006 [P] 对账表守卫：以 checklists/migration-inventory.md 为源新增清单单一来源测试（17 事件类型 × 路由真实请求遍历），先于任何刀落地（FR-016）
- [ ] T007 迁移/兼容验证任务：单进程模式等价性测试（FR-017）框架先行——同一 17 事件矩阵在单进程容器跑通的定义测试

## Phase 3: Implementation by User Scenario

### User Scenario 1 - 会话不再分叉错序（唤醒收权）(Priority: P1)

**Independent verification**: `python3 -m pytest tests/ -k "dispatch or dual_runner"` 全绿；双进程冒烟显示 master 只投递+敲门、实例进程独占 WAKE_SESSION 日志

- [ ] T008 [US1] domain/lifecycle/events.py：WAKE_OR_INJECT 增执行者判定——本进程持有该实例执行者身份才 dispatch 唤醒，否则仅投递+敲门（master 无身份→自动只投递）
- [ ] T009 [US1] 敲门通道：master emit 后经 supervisor.signal_process 发 SIGUSR2；worker 信号处理只 set Event 打断 cron sleep，循环内节流合并（R-2 信号风暴防护）
- [ ] T010 [US1] 同步消费方：supervisor/心跳文件/日志字段的执行者标注；跑 focused 验证并清失败

### User Scenario 2 - 重启后首响无冷启动（出生穿装备）(Priority: P2)

**Independent verification**: 重启后首个唤醒日志无工具装载行；首响时延对比稳态差 <0.5s

- [ ] T011 [P] [US2] run_instance_gateway 启动序列（schema init 后）增 warmup：工具注册表/向量索引/模型客户端工厂装载 + 可选空请求暖管道
- [ ] T012 [P] [US2] AIAgent 构造改取进程级装备缓存（ensure_loaded 幂等已有，改触发时机）；tests/ 首醒无装载断言
- [ ] T013 [US2] master 统一执行躯体路径（本轮新增价值取向）：唤醒的 L4 执行在 master 进程内直接跑的开关与验收——工具装载进程级缓存下，个人实例免常驻进程（每实例省 ~250MB）

### User Scenario 3 - 保活与发布分离，重启不连坐 (Priority: P3)

**Independent verification**: 重启 master N 次，实例进程 pid 不变断言（SC-003）；`digital-life restart --only <name>` 滚动发布演练（SC-004）

- [ ] T014 [US3] 新模块：进程自声明（pid+心跳+进程名+启动时间戳，R-5 adopt 内核级核对）、adopt 认活补死、control 点名 stop/restart
- [ ] T015 [US3] InstanceSupervisor 改造：删"退出停子进程"；master 重启后 adopt 存活进程
- [ ] T016 [US3] interfaces/cli/ 增 `digital-life restart --only <name>`；scripts/deploy/ 放 launchd/systemd 单元模板（FR-013 双后端）

### User Scenario 4 - 拆分后"回"不断（工具调用回流总线）(Priority: P4)

**Independent verification**: E2E 语音延迟对比基线（首包 ~0.4s 不回退）+ 打断用例通过；回流 seq 对账零重推测试

**前置**: T002（R-1 语音 WIP 落定）完成

- [ ] T017 [US4] infrastructure/bus/ 新建：回流信封（target/kind/payload/seq）、unix socket 服务端/客户端、seq 对账（绝不重推，复用队列铁律）
- [ ] T018 [US4] voice_output 播放侧迁至语音前端进程（合成留实例侧与流式输出耦合）；打断在前端本地判（播放在哪打断在哪）
- [ ] T019 [US4] 飞书发送类工具调用走同一总线（target=飞书模块）；E2E 双进程真实冒烟（tests/e2e 语音真流）

### User Scenario 5 - 触发模块进程化拆分 (Priority: P5)

**Independent verification**: 17 事件端到端矩阵（对账表第五节）在多进程容器全绿；钩子 12 种按对账表 D 节归位

- [ ] T020 [US5] 模块改可组合库（start/stop+投递入口）；单进程容器=全装（legacy 入口保留），多进程容器分装
- [ ] T021 [US5] 飞书适配进程（一进程多 bot，事件显式标 instance——FR-008 身份显式化）；闹钟进程（FR-009 无业务语义）；精力模块进程（FR-014 energy_ledger 记账+只报数不决策）
- [ ] T022 [US5] run_extension_jobs 迁业务宿主；钩子 12 种归位；17 事件矩阵双形态各跑一遍（R-3）

### User Scenario 6 - 服务型 agent 热壳池化，激活无冷启动 (Priority: P6)

**Independent verification**: 创建→可对话时延（无进程启动成分，SC-006）；壳切换隔离测试；**本轮新增：多个人实例（同事各自的小满）挂同一壳池，新增实例边际成本=配置数据（非 ~250MB 进程）**

- [ ] T023 [US6] 执行壳池：N 个常驻壳（预热装备+空白身份），基于 US5 身份显式化
- [ ] T024 [US6] 激活=挂人格（persona/记忆/会话句柄映射）；service_create/service_sessions 改走池；空闲回收=卸载数据壳回池
- [ ] T025 [US6] 多实例（个人实例+服务实例）共池验收：内存对比报告（常驻 N 实例 vs 现状每实例一进程）+ 壳切换 ContextVar 隔离测试

## Phase 4: Polish & Cross-Cutting Concerns

- [ ] T026 README/AGENTS 增双形态一节（FR-017：单进程简化模式与多进程分层模式的选择方法）；docs/architecture/current-system.md 随刀 5 更新
- [ ] T027 docs/operations/instances.md 更新保活/发布（adopt/restart --only）；对账表 checklists/migration-inventory.md 全表勾完并冻结为验收证据
- [ ] T028 全量 `python3 -m pytest` + python-review 收尾（findings-first）；SC-001 24h 混合触发对账与 SC-002 重启首响盲测执行

## Dependency Graph

```
US1(收权) ─┐
US2(热身) ─┴→ US4(回流, 需R-1落定) → US5(模块化, 亦需US3) → US6(池化)
US3(保活) ─────────────┘
Phase2 守卫（T005/T006/T007）先于所属刀的实施任务
```

## Parallel Execution Examples

- T008/T009（events.py vs supervisor 信号）同刀不同文件可并行
- T011/T012（warmup 序列 vs 装备缓存）可并行
- T005/T006/T007 三个守卫测试互不相干

## Implementation Strategy

MVP = Phase1+Phase2 + US1 + US2（含 T013 master 统一躯体开关）——这一步直接消除双跑事故 + 冷启动 + 个人实例常驻进程内存三大痛点；US3 安全网跟上后才动 US4/US5 的深水区；US6 是终态收口，验收含本轮多实例内存目标。
