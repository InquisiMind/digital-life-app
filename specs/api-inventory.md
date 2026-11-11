# Digital Life 接口清单（产品版）

> 2026-11-04 · 面向产品评审。前端（Mac 应用）与云端引擎之间的**全部接口**，按功能模块分组。
> 每条：一句话说明 ｜ 使用方 ｜ 状态。
> 状态图例：✅ 正常在用 · ⚠️ 有问题（附说明）· 🧟 闲置（后端有、没人用）· 🔌 内部通道（产品勿动）· 🚫 已下线
> 详细工程版见 specs/contracts/C1（前端组件）、C2（后端全量 248 端点）、C3（对账差集，生成中）。

---

## 〇、先说三个真问题（按影响排序）

| # | 问题 | 产品感受 | 状态 |
|---|---|---|---|
| 1 | **多实例数据串台**：页面选了实例 A，待办/日程/会话列表读的却是实例 B 的（接口按"服务端默认实例"返回，跟界面选择无关） | "逻辑绝对有大问题"的实感来源；选谁看到的数据都不对 | 🔴 未修，本文 §2 末给方案 |
| 2 | **实例头像显示不出来**：设置了头像，网页端 404（两个路由重名打架，头像路由被遮蔽） | 设置头像无效 | 🔴 未修 |
| 3 | **管理台 Prometheus 指标接口恒 500**（编码参数写法错误）——注意：Mac 应用健康条用的是另一个接口（/api/app/metrics），是好的；坏的只影响管理台监控抓取 | 管理台监控图无数据 | 🔴 未修 |

---

## 一、实例管理

| 接口 | 干什么 | 使用方 | 状态 |
|---|---|---|---|
| GET /api/employee/instances | 实例列表（侧栏） | Mac 应用·侧栏 | ⚠️ 正常返回，但"当前实例"字段指默认实例（问题①根源之一） |
| POST /api/employee/instances | 新建实例 | Mac 应用·新增实例向导 | ✅ |
| POST /api/employee/instances/{id}/active | 启用/停用实例（拉起/停止进程） | Mac 应用·配置抽屉 | ✅（注意：与系统管理面同语义接口并存两套，见附录问题） |
| PUT /api/app/instances/{id}/meta | 改名字 | Mac 应用·配置抽屉 | ✅ 立即生效 |
| POST /api/app/instances/{id}/avatar | 换头像（PNG ≤5MB） | Mac 应用·配置抽屉 | ⚠️ 上传成功，但**显示走问题②的路由**，前端加载不出来 |
| DELETE /api/system/instances/{id} | 删除实例（物理删目录，不可恢复） | 管理台（网页控制台） | ✅（危险操作，无二次防护） |

## 二、语音对话（实时语音）

| 接口 | 干什么 | 使用方 | 状态 |
|---|---|---|---|
| GET /internal/voice/ws (WebSocket) | 语音主通道：上行麦克风音频，下行逐字转写/成句/打断/回复/语音块 | Mac 应用·麦克风 | ✅（壳原生客户端，E2E 实证） |
| POST /internal/voice/push_tts | 语音块跨进程回推（回复音频送回正在听的人） | 引擎内部 | 🔌 |
| POST /internal/voice/push_event | 回复文字/思考流/执行明细跨进程回推 | 引擎内部 | 🔌 |
| GET /internal/voice/history | 对话流恢复（打开应用时显示最近对话） | Mac 应用·对话区 | ✅ |
| GET /internal/voice/settings / POST 同路径 | 语音设置读/存（音色、语速、灵敏度、断句模式） | Mac 应用·设置 | ✅ |
| POST /internal/voice/message | **文字对话入口**（打字发给实例，走同一唤醒链路） | Mac 应用·输入行 | ✅ |
| GET /internal/voice/events | 会话判定调试日志（灵敏度调参用） | 完整控制台（已退役） | 🧟 |
| POST /internal/voice/control | 语音状态机控制（专注/对话/休眠） | 快捷键/引擎工具 | 🔌 |

## 三、声纹与识别

| 接口 | 干什么 | 使用方 | 状态 |
|---|---|---|---|
| GET /api/app/voiceprint | 声纹开关状态 + 人档列表 | Mac 应用·系统设置 | ✅（云端当前关着，因锚点曾被测试数据污染，已清空待正式注册） |
| PUT /api/app/voiceprint | 开/关声纹 | Mac 应用·系统设置 | ✅ |
| POST /internal/voice/enroll (GET/DELETE 同路径) | 声纹注册：上传跟读音频 / 查状态 / 清除 | 引擎工具·注册流程 | ✅（界面暂无入口，走引擎指令） |
| GET/POST/DELETE /internal/voice/speakers | 声纹人档管理（角色/标签/清空） | 引擎内部 | 🧟（无界面） |
| GET /api/app/corrections | ASR 纠错词对（"卓兴"→" Jupiter" 这类显示） | Mac 应用·系统设置 | ✅ |
| /internal/voice/eval 系列（4 条） | 声纹质量评测工具链 | 评测脚本 | 🧟 |

## 四、对话记录与执行明细

| 接口 | 干什么 | 使用方 | 状态 |
|---|---|---|---|
| GET /api/employee/sessions?limit=8 | 最近会话列表 | Mac 应用·执行明细抽屉 | ⚠️ 受问题①影响（读的是默认实例） |
| GET /api/employee/sessions/{id}/full | 一次会话的完整明细（输入→思考→工具→输出） | Mac 应用·执行明细抽屉 | ⚠️ 同上 |
| GET /api/employee/status | 实例当前状态（精力/段位/手头事务） | 管理台面板 | ⚠️ 同上 |

## 五、待办与日程

| 接口 | 干什么 | 使用方 | 状态 |
|---|---|---|---|
| GET /api/employee/todos | 待办列表 | Mac 应用·待办 tab | ⚠️ 受问题①影响 |
| POST /api/employee/todos、PATCH/DELETE /api/employee/todos/{id} | 待办增改删 | 管理台/引擎工具 | ✅（界面暂无入口） |
| GET /api/employee/schedules | 日程列表 | Mac 应用·日程 tab | ⚠️ 受问题①影响 |
| POST/PATCH/DELETE /api/employee/schedules… | 日程增改删 | 管理台/引擎工具 | ✅（界面暂无入口） |
| GET /api/employee/calendar?week_start= | 周历视图 | 管理台日历页 | ⚠️ 不带参数直接 500（健壮性） |
| GET /api/employee/wakes 系列（4 条） | 唤醒审计（谁在何时被什么唤醒） | 管理台 | ✅ |

## 六、工作文档

| 接口 | 干什么 | 使用方 | 状态 |
|---|---|---|---|
| GET /api/app/instances/{id}/docs | 工作区文档列表（md/txt，按修改时间倒序） | Mac 应用·文档 tab | ✅ |
| GET /api/app/instances/{id}/docs/content?name= | 读单篇正文 | Mac 应用·文档 tab 点开 | ✅ |
| ——写接口（保存/新建/删除文档） | **不存在** | — | 🚫 缺失：文档 tab 现在只能看不能写；agent 用 write_file 写的文件会出现在列表里 |

## 七、实例配置（人设/技能/密钥）

| 接口 | 干什么 | 使用方 | 状态 |
|---|---|---|---|
| GET/PUT /api/app/instances/{id}/persona | 人设读/写（Markdown，下次唤醒生效） | Mac 应用·配置抽屉 | ✅ |
| GET /api/app/instances/{id}/secrets | 密钥状态灯（只回"有没有"，不回密钥本身） | Mac 应用·配置抽屉 | ✅ |
| PUT /api/app/instances/{id}/secrets | 保存模型 API Key（立即生效） | Mac 应用·向导/配置抽屉 | ✅ |
| GET /api/system/skills | 技能清单（全局技能库） | Mac 应用·配置抽屉 | ✅ |
| GET /api/system/skills/content?key= | 技能详情（SKILL.md 全文） | Mac 应用·配置抽屉 | ✅ |
| POST /api/system/skills/toggle | 技能启用/停用 | 管理台 | ✅ 能力已在（Mac 应用里技能列表目前只读展示，启用开关待接线这条） |
| GET/POST/PUT/DELETE /api/system/event-types | 事件类型管理 | Mac 应用·配置抽屉（只读展示） | ✅ |
| GET/POST /api/customer/model-config | 个人模型配置（服务台客户视角） | 咨询台 | ✅ |

## 八、系统与监控

| 接口 | 干什么 | 使用方 | 状态 |
|---|---|---|---|
| GET /api/app/metrics | 引擎健康条（实例数/内存） | Mac 应用·系统设置 | ✅ 实测正常 |
| GET /api/employee/metrics | Prometheus 监控指标（给抓取系统用） | 管理台监控 | 🔴 恒 500（编码参数写法错误，一行修复） |
| GET /api/employee/health | 实例健康自检 | 管理台 | ✅ |
| GET /api/system/overview、/api/system/instances | 全系统实例聚合视图 | 管理台总览 | ✅ |
| GET /api/system/budget/series、/api/employee/budget 系列 | Token 预算/消耗曲线 | 管理台 | ✅ |
| POST /api/system/gateway/restart | 重启整个引擎（5 秒后生效） | 管理台 | ✅（危险） |
| POST /api/system/instances/{id}/affairs/reset、/wakes/{id}/abort | 卡死事务解卡运维 | 运维 | ✅ |
| GET /health、/v1/models、POST /v1/chat/completions | 对外 OpenAI 兼容面（给第三方程序调用实例） | 外部程序 | ✅（stream 不支持） |

## 九、页面与入口

| 接口 | 干什么 | 使用方 | 状态 |
|---|---|---|---|
| GET /app | Mac 应用主页面本体 | Mac 壳 | ✅ |
| GET /voice/panel | 菜单栏快速面板 | Mac 壳·托盘菜单 | ✅ |
| GET /voice | ~~网页语音控制台~~ | — | 🚫 已下线（410），防第二客户端抢语音会话 |
| GET /employee/{id} | 网页管理台（完整控制台 SPA） | 浏览器 | 🚫 待退役（specs/console-retirement.md 刀1，能力迁移账本已定） |
| GET /customer、/teamwork、/services | 咨询客户台/协作台/服务管理台 | 对应产品面 | ✅（独立产品线，不在退役范围） |
| GET /oauth/feishu/callback | 飞书授权回调 | 飞书 | ⚠️ 回调地址硬编码 localhost，云端部署下授权会失败 |

## 十、内部通道（产品勿动）

`/internal/message-broadcast`（实例间消息总线）· `/internal/perception/trigger`（感知触发→唤醒）——引擎内部使用；注意二者目前在公网入口暴露，仅靠访问码单因子保护（见附录 A-5）。

---

## 附：业务台接口（独立产品面，不属 Mac 应用）

咨询客户台 `/api/customer/*`（18 条：登录/会话/附件/模型配置）· 服务管理台 `/api/admin/*`（57 条：服务定义/技能管理/项目/模板）· 协作台 `/api/teamwork/*`（17 条：群会话/员工目录）——已登记于 specs/contracts/C2-backend-api.md §H。

## 附：全部问题清单与处置建议

| # | 问题 | 建议 | 工作量 |
|---|---|---|---|
| ① | 多实例数据串台（bare 接口绑默认实例） | 前端 fetch 包装器统一把 /api/employee/* 改写为带选中实例 id 的形式（一条规则修全部 8 个受影响接口） | 小 |
| ② | 头像路由被遮蔽 404 | 调整两处路由注册顺序（一行） | 极小 |
| ③ | metrics 恒 500 | aiohttp charset 参数写法修正（一行） | 极小 |
| ④ | calendar 缺参 500 | 加默认值（本周一） | 极小 |
| ⑤ | predictions 死路由 500 | 删路由（无消费者） | 极小 |
| ⑥ | 技能开关界面未接线 | 接 POST /api/system/skills/toggle | 小 |
| ⑦ | 文档只能看不能写 | 新增 PUT /api/app/instances/{id}/docs/content | 小 |
| ⑧ | 删除实例无防护 | 删除前强制二次确认（前端已有）+ 可选"导出后删" | 中 |
| ⑨ | 飞书回调地址硬编码 localhost | 回调地址进配置 | 小 |
| ⑩ | 全部接口共享一个访问码、无权限分级（一个码能删任何实例） | 访问码分读/写两级；DELETE 类单独授权 | 中 |
