# Data Model：新增数据形态

## 1. energy_ledger（精力活动记账，新表）

| 字段 | 含义 |
|---|---|
| id | 自增主键 |
| instance_id | 实例 |
| ts | 记账时间 |
| delta | 精力变化（消耗为负） |
| cause | 成因（call/model/tool 等） |

- 写者：实例进程计费点；读者：精力模块（增量评估段位/initiative）。
- 校验：只追加不改；表可弃（口径可从 flow log 重建）→ 天然回滚。

## 2. 回流信封（总线消息，不落库、seq 落对账）

| 字段 | 含义 |
|---|---|
| target | 目标模块名（voice-frontend / feishu / …） |
| kind | 动作种类（speak / send / stop …） |
| payload | 内容（文本/音频块/消息结构） |
| seq | 单调流水号（对账用，绝不重推） |

## 3. 保活声明（var/run/ 文件约定）

| 字段 | 含义 |
|---|---|
| name | 进程名（=socket 名 = 发布点名单位） |
| pid | 进程号 |
| started_at | 启动时间戳（防 pid 复用误判） |
| heartbeat | 心跳 mtime（声明"活着"） |

## 4. 壳池映射（服务池化，P6）

| 字段 | 含义 |
|---|---|
| service_id | 服务实例 |
| shell_slot | 壳槽位（哪个常驻壳） |
| persona_ref / memory_ref / session_ref | 人格三件套的句柄 |
| mounted_at | 挂载时间（空闲回收计时） |

约束：一壳一时一实例（切换必先卸载）。
