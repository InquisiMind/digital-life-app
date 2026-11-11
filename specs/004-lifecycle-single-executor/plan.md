# Implementation Plan: 实例生命周期唯一执行者（Lifecycle Single Executor）

**Branch**: `004-lifecycle-single-executor` | **Date**: 2026-11-02 | **Spec**: [spec.md](spec.md)
**Input**: Feature specification from `specs/004-lifecycle-single-executor/spec.md`

## Summary

把唤醒执行权收归实例进程：触发模块只投事件+敲门（刀 1），实例进程出生即穿装备消除冷启动（刀 2），保活改统一方法消灭连坐（刀 3），工具调用走跨进程回流总线保住"回"（刀 4），触发模块进程化+身份显式化（刀 5），服务型 agent 池化（刀 6）。每刀独立交付、按搬家对账表零丢失验证。单进程模式保留为等价形态（模块=可组合库，进程只是容器）。

## Technical Context

**Language/Version**: Python 3（现有运行时）
**Primary Dependencies**: 现有 aiohttp/asyncio、sqlite、信号机制（SIGUSR1 先例）、gateway 三模式入口
**Storage**: SQLite（事件队列/会话/新增 energy_ledger 记账表、回流对账 seq）+ unix domain socket（回流推送）+ pid/心跳文件（保活声明）
**Testing**: pytest + 双进程冒烟（tests/e2e 既有模式）+ 17 事件端到端矩阵
**Affected Layers**: gateway/（进程容器与保活）、domain/lifecycle/（dispatch 判定、接续）、infrastructure/（http/server 进程装配、scheduler cron、perception voice_output 回流）、interfaces/cli/（发布命令）、docs/、README/AGENTS
**Constraints**: 语音首包 ~0.4s 不回退；生产部署单独授权；单进程模式行为等价；分支上有未提交的语音 WIP（见风险表 R-1）

## Constitution Check *(mandatory gate)*

- **Layer ownership and dependency direction**: PASS——dispatch 决策留在 domain/lifecycle，信号/socket/pid 等技术件在 infrastructure，进程装配在 gateway；业务仍只经 activate 钩子接入。
- **Orchestration versus execution boundary**: PASS——本 plan 正是把"执行"收敛到实例进程，orchestration 语义不变。
- **Contract synchronization**: PASS——新增契约（回流信封、敲门信号、保活声明、energy_ledger）producer/consumer 同刀同改；事件类型清单单一来源不动。
- **Mutable runtime data safety**: PASS——不动 apps/{id}/data 既有结构；energy_ledger 为新表走 schema init，含回滚（表可弃，精力可从 flow log 重建口径）。
- **Risk-based verification**: PASS——每刀带单测+冒烟，刀 1/4 另有 E2E；见 Verification Plan。
- **Documentation synchronization**: PASS——README/AGENTS 增双形态一节（FR-017），docs/architecture/current-system.md 随刀 5 更新。
- **Compatibility and simplicity**: PASS——单进程模式保留；legacy 行为（worker 内飞书+闹钟）在刀 5 前不破坏。
- **Python quality standards**: PASS——按 python-development 工作流实施、python-review 收尾。
- **Unrelated work preservation**: 例外记录——见风险表 R-1（语音 WIP 未提交，刀 4 涉及同文件）。

## Impact Analysis *(mandatory)*

- **Architecture Boundary Check**: 触发/执行分离是新边界；守卫=双跑者检测测试（同实例同时刻仅一个进程持唤醒日志）+ 基座禁 import business 不变。
- **Contract Impact**: 新契约四处（回流信封/敲门/保活声明/energy_ledger）；既有事件 17 种语义不变但 dispatch 路径变——所有 emit 调用点（3+3+若干）需过对账表第五节矩阵。
- **Multi-instance Impact**: 核心——接续判定/唤醒锁随执行权唯一化自动正确；worker 内身份空气在刀 5 前保留合法。
- **Runtime Data Safety**: energy_ledger 新表；回流 seq 对账沿用"绝不重推"；无既有数据迁移。
- **Migration and Compatibility**: 单进程模式全程可用作回滚形态；每刀可独立回滚（刀序解耦：2 不依赖 1，4 是 5 的前置，6 依赖 5）。
- **Documentation Impact**: README"运行形态"、AGENTS SPECKIT 块、docs/architecture/current-system.md（刀 5 后）、docs/operations/instances.md（保活/发布）。
- **Python Quality Impact**: 改动面集中在 lifecycle/进程装配；信号处理与 socket 服务需注意线程/loop 边界；每刀跑 focused pytest + 全量回归。

## Project Structure

```text
gateway/                      # 进程容器与保活（main.py 三模式、instance_supervisor→收编式、process 声明）
domain/lifecycle/             # dispatch 执行者判定（events.py）、接续与唤醒锁（scheduler.py，不动语义）
domain/vital/                 # 精力模块化（engine 迁出 cron tick→独立模块进程宿主）
infrastructure/http/server.py # 进程装配：worker 热身+敲门信号；master 摘除就地唤醒
infrastructure/perception/    # voice_output 回流客户端化（刀 4）
infrastructure/bus/           # 回流总线（新：信封、socket 服务端/客户端、seq 对账）
interfaces/cli/               # digital-life restart --only（发布点名）
scripts/deploy/               # launchd/systemd 单元模板（可选后端）
docs/ + README + AGENTS.md    # 双形态文档
tests/                        # dispatch 矩阵、双跑者守卫、17 事件端到端、E2E 语音
```

**Structure decision**: 执行者判定是生命周期域规则→domain；信号/socket 是技术件→infrastructure；进程怎么装→gateway；业务零改动（继续走 activate 钩子）。

## Implementation Approach

**刀 1 唤醒收权（P1，治事故）**
1. domain/lifecycle/events.py：WAKE_OR_INJECT 增加执行者判定——本进程持有该实例执行者身份才允许 dispatch 唤醒，否则仅投递+敲门。执行者身份=run_instance_gateway 已设的实例上下文（master 不持有→自动只投递）。
2. 敲门：master emit 后经 supervisor.signal_process 发 SIGUSR2；worker 信号处理只 set Event 打断 cron loop 的 sleep，循环内节流合并。
3. 守卫测试：双跑者检测（同实例同窗口仅一个进程出现 WAKE_SESSION）；dispatch 判定矩阵单测（是/非执行者 × 事件类）。

**刀 2 出生热身（P2，治冷启动）**
1. run_instance_gateway 启动序列（schema init 之后）增 warmup：工具注册表、向量索引、模型客户端工厂装载，可选空请求暖管道。
2. agent 构造改取进程级装备缓存（ensure_loaded 幂等性已在，改触发时机）。
3. 验证：重启后首醒日志无装载行；首响对比稳态。

**刀 3 保活统一方法（P3，治连坐）**
1. 新模块：进程自声明（pid+心跳）、adopt（认活补死）、control（点名 stop/restart，发布期间可暂停对某名字的拉起）。
2. InstanceSupervisor 改造：删"退出停子进程"；master 重启后 adopt 存活进程。
3. CLI：`digital-life restart --only <name>` 滚动发布。
4. scripts/deploy/ 放 launchd/systemd 模板（同约定的另一后端）；README/AGENTS 写双形态（FR-017）。

**刀 4 回流总线（P4，保住"回"）**
1. infrastructure/bus/：信封（target/kind/payload/seq）、unix socket 服务端（前端/飞书模块各监听一个）、客户端、seq 对账（绝不重推）。
2. voice_output 播放侧迁至语音前端进程（合成留实例侧与流式输出耦合）；打断在前端本地判（播放在哪打断在哪，红利）。
3. 飞书发送类工具调用走同一总线（target=飞书模块）。
4. E2E：语音对话延迟对比基线（~0.4s）+打断用例。
   ⚠ 前置：R-1（语音 WIP）须先落定。

**刀 5 模块进程化（P5，解耦终态）**
1. 模块改可组合库（start/stop+投递入口），单进程容器=全装（legacy 入口保留）；多进程容器分装。
2. 飞书适配进程（一进程多 bot，事件显式标 instance）；闹钟进程（alarms/routines/服务到期）；精力模块进程（vitals 迁出 run_l4_tick，输入=energy_ledger+睡醒状态，只报数）。
3. run_extension_jobs（业务 scheduler jobs）迁业务宿主；钩子 12 种按对账表 D 节归位。
4. 守卫：17 事件端到端矩阵+路由请求遍历+清单单一来源测试。

**刀 6 服务池化（P6）**
1. 执行壳池：N 个常驻壳（预热装备+空白身份），基于刀 5 身份显式化。
2. 激活=挂人格（persona/记忆/会话句柄映射），service_create/service_sessions 改走池；空闲回收=卸载数据壳回池。
3. 验证：创建→可对话时延（无进程启动成分）；壳切换隔离测试。

## Verification Plan *(mandatory)*

- **Focused checks**: 刀 1 dispatch 矩阵与双跑者守卫；刀 2 首醒无装载断言；刀 3 重启 N 次 pid 不变断言；刀 5 清单单一来源测试。
- **Python checks**: 每刀 focused pytest（python-development 工作流）+ 全量 `python3 -m pytest`。
- **Boundary/contract checks**: 基座禁 import business 守卫（既有）；回流 seq 对账测试；17 事件端到端矩阵（对账表第五节）。
- **Broader checks**: 刀 1/4 双进程真实冒烟（tests/e2e 语音真流）；刀 6 服务池真会话。
- **Acceptance evidence**: SC-001 24h 混合触发对账；SC-002 重启首响盲测；SC-003 pid 断言；SC-004 滚动发布演练；SC-005 语音延迟对比报告；SC-006 激活时延。

## Complexity and Risk Tracking

| Exception or Risk | Why Needed | Mitigation and Verification |
| --- | --- | --- |
| R-1 语音 WIP 未提交（voice_ws_routes/voice_output/web_voice 等有工作区改动） | 刀 4 与 WIP 同文件，直接动会踩未提交工作 | 刀 4 开工前请 zhp 落定 WIP（提交或暂存基线）；对齐后以最新工作树为基线 |
| R-2 敲门信号风暴（高频语音事件连发 SIGUSR2） | 语音句级事件密集 | 信号只打断 sleep+循环内合并到一拍；冒烟观测信号频率 |
| R-3 单进程/多进程双形态漂移 | FR-017 等价性要求 | 模块=可组合库单一实现，两种容器共用；17 事件矩阵两形态各跑一遍 |
| R-4 回流总线语音延迟回退 | 合成/播放跨进程拆开可能加跳数 | E2E 延迟对比基线，不达标则合成侧也迁前端进程（备选已留） |
| R-5 adopt 误判（pid 复用） | pid 清单与进程名核对 | 声明含进程名+启动时间戳，adopt 时内核级核对（ps） |
