# Research：关键技术决策记录

## R1 回流总线传输形态（FR-007）

**Decision**: Unix domain socket 直推为主通道，共享队列做兜底对账。
**Rationale**: 语音首包 0.4s 级要求推送 RTT 可忽略（unix socket 本机 RTT <1ms）；队列（现有 events 表模式）保留 seq 对账，满足"推送过绝不重推"铁律的审计面。前端/模块进程各自监听一个 socket（var/run/ 下路径即服务名）。
**Alternatives**: ①纯 DB 队列轮询——延迟不达标（拉间隔就是下限）；②本地 HTTP 内部端口——多一层栈无收益；③纯 socket 无队列——丢审计与兜底。

## R2 敲门信号（FR-001/FR-002）

**Decision**: 复用信号族：SIGUSR1 已占（barge-in），新增 SIGUSR2=敲门。worker 信号处理不直接跑 tick，只 set 一个 Event 把 cron loop 的 sleep 提前打断；循环自带节流（同一实例敲门合并到下一拍）。巡队列 tick 保留为兜底（推+拉双保险）。
**Rationale**: 已有 master→worker 信号路由（supervisor.signal_process 查 pid 表）现成可用；信号轻、不建连接；打断 sleep 的模式改动面最小。darwin/linux 对 SIGUSR2 语义一致。
**Alternatives**: socket 双向化（刀 4 后自然演进，刀 1 先不上——避免两把刀耦合）。

## R3 精力活动记账（FR-014）

**Decision**: 新建轻量记账表 energy_ledger（instance_id, ts, delta, cause），由实例进程在调用计费点顺路追加；精力模块增量读取评估。表结构进 schema init（B8 出生流程）。
**Rationale**: 现状精力引擎的消耗入口本来就集中在调用计费点，改为"写账不计算"成本最低；独立表比复用 flow_event_log 干净（后者是审计流，语义不同）。
**Alternatives**: 复用 flow_event_log——语义混装，查询重。

## R4 agent 进程级常驻与热身接缝（FR-004）

**Decision**: 热身分两截：①进程级只读件（工具注册表、向量索引句柄、模型客户端工厂）在启动序列装载；②agent 对象维持按 wake 构造，但改为从进程级缓存取装备（构造变薄）。
**Rationale**: 现状 agent 每次 wake 重建但工具注册表已进程级共享（ensure_loaded 幂等），说明"装备进程级+agent 轻"是既有方向，热身只是把首次触发从"首醒"挪到"出生"。
**Alternatives**: agent 全局单例——唤醒间状态清洗复杂，收益不明，不做。

## R5 保活统一方法（FR-013）

**Decision**: 约定三件事落成一个小模块：进程自声明（pid 文件+心跳 mtime）、adopt（读清单认活补死）、control（stop/restart 点名）。内建看护=InstanceSupervisor 改造（删"退出停子进程"）；launchd/systemd 单元模板放 scripts/deploy/ 供选用。
**Rationale**: zhp 拍板"给方法，模块调用"；两后端实现同一约定，切换不改业务进程代码。

## R6 双形态等价（FR-017）

**Decision**: 模块一律写成"可组合库"（有 start/stop 与投递入口），进程只是容器：单进程模式=一个容器装全部；多进程=一容器一类。README 增"运行形态"一节（人和 agent 都从 AGENTS.md 能跳到）。
**Rationale**: "多进程是加层不是替代"的实现方式；也是防零丢失的结构保证（同一份模块代码两条路径验证）。
