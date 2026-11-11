# 005 · 任务清单（依赖序）

## M1 守卫模块 + 路径白名单

- [ ] T1 `infrastructure/security/guard.py`：`normalize_path()`（resolve/`..`/symlink）
      + `check_path_write()`（白名单=工作区+授权目录；deny=引擎代码目录）+ 结构化错误
- [ ] T2 实例配置 `security.*` 字段（config_center FIELDS + PerceptionConfig 之外的
      security 段读取）
- [ ] T3 内置工具风险标注表（L0-L4 映射，显式清单）+ `register_tool` 加 `risk` 字段
      （自注册一律 L4）
- [ ] T4 agent.py 工具分发入口统一接守卫（L1+ 写路径过 `check_path_write`）
- [ ] T5 单测：归一化/白名单边界/deny 集合/结构化错误文案

## M2 授权卡全链

- [ ] T6 守卫加授权决策状态机（auth_request 生成/挂起/超时 deny）
- [ ] T7 WS 下行 auth_request + 回传路由（voice_ws_routes 同源通道或独立）
- [ ] T8 前端授权卡组件（时间线内联四选）+ shell/网页两模式通路
- [ ] T9 session 级决定存储 + allow_pattern 持久化写配置
- [ ] T10 E2E：询问档弹卡→deny→agent 继续对话；allow_pattern→同类不再弹

## M3 seatbelt 沙箱

- [ ] T11 profile 生成器（工作区+授权目录+网络开关；内容 hash 缓存）
- [ ] T12 L2 执行类 subprocess 接 `sandbox-exec`（fail-closed）
- [ ] T13 永不自动名单（高危命令模式注册表+强制确认逻辑）
- [ ] T14 沙箱 E2E（本地 macOS：越权 touch→EPERM；工作区内→成功）

## M4 设置 UI + 审计 + 验收

- [ ] T15 系统设置：安全三档 + 白名单查看/撤销 UI
- [ ] T16 守卫拦截/授权决定落 flow logs
- [ ] T17 全量验收（spec 验收口径逐条）+ 现有测试回归
- [ ] T18 文档：docs/architecture/security-model.md（三层防御模型沉淀）
