# Contracts：三条新契约

## C1 回流总线（工具调用 → 模块出口）

- 传输：unix domain socket，路径 var/run/bus-{module}.sock；每模块一个服务端。
- 消息：回流信封（见 data-model.md §2），seq 单调、消费即移除、**绝不重推**。
- 语音类要求推送语义（连接即推，不得轮询）；兜底对账走 seq 差集补投（仅未到达的）。

## C2 敲门信号（触发模块 → 实例进程）

- 信号：SIGUSR2（SIGUSR1 已被 barge-in 占用）。
- 语义：仅"尽快看一眼队列"；处理端不执行业务，只打断巡队列 sleep；循环内合并节流。
- 兜底：巡队列 tick 永远保留（推+拉双保险）。

## C3 保活统一方法（进程 ↔ 看护后端）

- 声明：进程启动写 var/run/{name}.pid + 心跳；退出时删除声明。
- 看护接口：adopt()（认活补死，pid+started_at 内核级核对）；stop(name)；restart(name)；pause(name)/resume(name)（发布协商）。
- 后端：内建看护（收编式 InstanceSupervisor）与 launchd/systemd（scripts/deploy/ 模板）实现同一接口；业务进程只调用，不感知后端。
- 禁止语义：任何后端不得"父进程退出连坐子进程"。
