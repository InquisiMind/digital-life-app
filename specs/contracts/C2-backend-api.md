# C2 契约：云端引擎后端对外 HTTP 接口全量清单 + 健康审计

- 契约编号：C2（specs/mac-app-module-map.md §4：页面↔引擎 API 端点清单，对账方式=清单 vs 引擎路由表逐条匹配）
- 审计日期：2026-11-04；审计方式：本地代码（与云端 /opt/digital-life md5 对账一致）静态扫描 + 云端只读端点 GET 实测
- 云端入口：`https://<云端域名>/dlapp/`（nginx 前缀剥离 → 引擎 8642）；鉴权：nginx 层校验 `X-Access-Code`（无头/错头一律 401 Authorization Required，已实测）
- 引擎进程形态：master 模式（infrastructure/http/server.py `run_master_gateway`，注册全部路由组）；legacy 单进程 `run_gateway` 只注册 employee+broadcast+openai 三组
- 实测规则执行情况：只对只读端点发 GET；POST/PUT/PATCH/DELETE 全部静态登记未调用；`/internal/voice/ws` 未连接（标 ws）；实测实例 id=`6f307170-b126-48d5-b549-663545a2c061`（小满）
- 状态码标注约定：`—` 表示只读实测不适用（写端点，静态登记）；`200*` 表示实测通过

## 0. 路由注册总览（来源文件 → 注册函数）

| 来源文件 | 注册函数 | 前缀/绑定 | 注册数（含双绑定） |
|---|---|---|---|
| application/api/system_routes.py | `add_system_routes`（server.py:1062 调用） | `/api/system/*` + `/employee/{iid}/assets/*` + `/assets/`静态 + SPA(`/system`,`/instance`,`/`) | 36 |
| application/api/employee_console_routes.py | `register`（server.py:1057 调用） | `/api/employee`（bare）**和** `/api/employee/{employee_id}`（prefixed）双绑定同一组 handler + `/employee` 页面路由 | 77×2+5=159 |
| application/api/app_config_routes.py | `add_app_config_routes`（server.py:1106） | `/api/app/*` | 12 |
| application/api/voice_ws_routes.py | `add_voice_ws_routes`（server.py:1099） | `/voice`,`/voice/panel`,`/app`,`/internal/voice/*` | 21 |
| application/api/oauth_routes.py | `register_oauth_routes`（server.py:1067） | `/oauth/feishu/callback` | 1 |
| application/api/broadcast_routes.py | `add_broadcast_routes`（server.py:1073） | `/internal/message-broadcast` | 1 |
| application/api/perception_routes.py | `add_perception_routes`（server.py:1083） | `/internal/perception/trigger` | 1 |
| application/api/voice_sense_routes.py | `add_voice_sense_routes`（server.py:1090） | `/internal/voice/control` | 1 |
| infrastructure/http/openai_api.py | `add_openai_routes`（server.py:1118） | `/v1/*`,`/health` | 3 |
| business/consulting + teamwork（extension.mount_api，server.py:1077） | activate.py 注册的 api_router/admin_router | `/customer`,`/services`,`/api/customer/`,`/api/admin/`,`/teamwork`,`/api/teamwork/` | ≈96 |
| system_routes.py.bak_0921 | （遗留备份，未被任何代码 import） | 无 | 0 |

中间件：employee_console `register()` 往 `app.middlewares` 追加 `_instance_context_middleware` —— 对所有带 `employee_id` 路径参数的请求做三件套染色（`set_instance_context` + `set_current_instance_id` + `os.environ`，finally 复原）。bare 形式（无 employee_id）不染色 → 落到 registry 默认实例（**当前云端默认=小张 7ff1170c，不是小满**，见 §7 发现）。

---

## A. OpenAI 兼容层（infrastructure/http/openai_api.py）

| 方法 | 路径 | 入参 | 出参关键字段 | 副作用 | app-shell | 实测 | 备注 |
|---|---|---|---|---|---|---|---|
| POST | /v1/chat/completions | JSON: `messages[]`(必填非空), `model?`, `stream?`; 鉴权：`API_SERVER_KEY` 配置时需 Bearer | OpenAI 格式 `choices[0].message.content`,`usage`(全 0) | 写（真实调 LLM、烧 token、写 session） | 否 | — | `stream=true` 返回 501 不支持；历史消息只保留 user/assistant 文本 |
| GET | /v1/models | — | `object=list`,`data[0].id=digital-life` | 只读 | 否 | 200* | stub，模型名来自 `API_SERVER_MODEL_NAME` 或默认 |
| GET | /health | — | `{"status":"ok"}` | 只读 | 否 | 200* | 探针用，无依赖检查 |

## B. 系统管理 API（application/api/system_routes.py，`/api/system`）

| 方法 | 路径 | 入参 | 出参关键字段 | 副作用 | app-shell | 实测 | 备注 |
|---|---|---|---|---|---|---|---|
| GET | /api/system/overview | — | `instances[]`(id/display_name/active/energy/runtime_state/process_state/health_state/health_reason/channels/status),`instance_count`,`active_count`,`projects`,`project_count`,`services` | 只读 | 否（employee-console Overview 用） | 200* | 跨实例聚合；status=offline/error/resting/working/idle 复合视觉态 |
| GET | /api/system/instances | — | 同 overview 的 instances[]（多 `id` 字段） | 只读 | 否 | 200* | 与 overview 实例段同源 |
| POST | /api/system/instances | JSON: `display_name`(必填), `tagline?`,`accent_color?`,`avatar?`,`feishu_app_id?`,`feishu_app_secret?`,`glm_api_key?` | `ok`,`instance{id,display_name,spawned,hint}` | 写（init_instance+写 last_active+spawn 子进程） | 否 | — | employee-console 建实例用；spawn 失败提示重启 |
| PATCH | /api/system/instances/{iid} | JSON 白名单: `display_name`,`avatar`,`accent_color`,`tagline` | `ok`,`instance{...}` | 写（app.yaml） | 否 | — | iid 不存在 404；空 updates 400 |
| DELETE | /api/system/instances/{iid} | — | `ok` | **危险**（物理删除 apps/{id}/ 全目录，不可恢复） | 否 | — | 有 supervisor stop + last_active 清理 |
| POST | /api/system/instances/{iid}/wechat-login/qrcode | — | `qrcode_url`,`qrcode_token` | 写（调微信 ClawBot 外部 API + 内存 state） | 否 | — | 502 = 外部 API 失败 |
| GET | /api/system/instances/{iid}/wechat-login/status | — | `status`=`pending/wait/scaned/need_verifycode/confirmed/expired`,`bot_id?`,`token_written?` | 只读（confirmed 时写 secrets.env） | 否 | 200* | 长轮询外部 35s；无 state 时返回 pending |
| GET | /api/system/instances/{iid}/wechat-login/qr-page | `qrcode_url`(必填) | image/png | 只读 | 否 | 400* | 缺参返回 400 "missing qrcode_url"（合理）；依赖 Python qrcode 库 |
| GET | /api/system/projects | `iid?`(按实例过滤) | `projects[]`(id/name/manager/manager_name/positions/viewer_position),`project_count` | 只读 | 否 | 200* | 云端当前 0 项目，返回空数组自洽 |
| POST | /api/system/projects | JSON: `name`(必填),`manager`,`positions?`,`group_chat_id?` | `ok`,`project{...}` | 写（projects/{slug-hex}/） | 否 | — | manager 不在 positions 时自动插 lead 席位 |
| DELETE | /api/system/projects/{pid} | — | `ok`,`todos_cancelled` | **危险**（rmtree 项目目录；todos 标 cancelled 留痕） | 否 | — | 404 = 不存在 |
| GET | /api/system/projects/{pid} | — | `project{...summary + goal/kpis/thesis/files/task_count/task_status}` | 只读 | 否 | 404* | fake pid 404 "project not found"，自洽 |
| GET | /api/system/projects/{pid}/tasks | — | `tasks[]`(含 assignee_name),`task_count` | 只读 | 否 | 200* | fake pid 也返回 200 空数组（不校验 pid 存在，轻微不一致但无害） |
| POST | /api/system/instances/{iid}/affairs/reset | JSON 可选: `abort_stuck_wakes`(默认true),`also_unblock_affair`(默认false) | `ok`,`wakes_aborted`,`affairs_unblocked`,`hint` | 写（runtime_log.db wake 表标 ended） | 否 | — | 解卡运维；不动 lifecycle 状态机 |
| POST | /api/system/instances/{iid}/wakes/{wake_id}/abort | JSON 可选: `reason` | `ok`,`instance_id`,`wake_id` | 写（单条 wake 标 ended） | 否 | — | wake 不存在 404 |
| POST | /api/system/gateway/restart | JSON 可选: `reason` | `ok`,`restart_in_seconds:5` | **危险**（写 .restart_requested 触发全进程重启） | 否 | — | master watcher 检测后 spawn `digital-life restart` |
| POST | /api/system/instances/{iid}/active | JSON: `active`(必填 bool),`reason?` | `ok`,`previous_active`,`active`,`hint` | 写（app.yaml active + spawn/stop 子进程） | 否 | — | 缺 active 字段 400 |
| GET | /api/system/skills | `iid?` | `skills[]`(name/scope/description/global_key/…),`skill_count` | 只读 | **是**（设置页技能列表） | 200* | global_key 格式 `scope/name`（前端拼 content 链接时必须用 global_key 不是 name） |
| POST | /api/system/skills/subscribe | JSON: `iid`,`global_key` 等 | 订阅结果 | 写（实例技能目录） | 否 | — | 带 verdict 校验 |
| POST | /api/system/skills/toggle | JSON: `global_key`(必填),`enabled` | `ok`,`global_key`,`enabled` | 写 | 否 | — | 未找到 404 |
| GET | /api/system/skills/content | `key`(=global_key) | `global_key`,`path`,`content`(SKILL.md 全文) | 只读 | **是**（app-shell 技能详情） | 200* | key 传 name（如 daily_planner）→ 404；必须传 `system/daily_planner` 全 key |
| POST | /api/system/skills/reveal | JSON: `global_key` | `ok`,`path` | 写/外部（仅 macOS Finder 打开目录） | 否 | — | 云端 Linux 上返回错误提示（合理降级） |
| GET | /api/system/event-types | — | `event_types[]`(type_id/display_name/trigger_type/prompt/…) | 只读 | **是**（事件类型列表） | 200* | — |
| POST | /api/system/event-types | JSON: `type_id`(必填),`display_name`,`prompt` 等 | `ok`,`event_type{...}` | 写（事件 manifest） | 否 | — | type_id 校验格式 |
| PUT | /api/system/event-types/{type_id} | JSON: 可更新字段 | `ok`,`event_type` | 写 | 否 | — | — |
| DELETE | /api/system/event-types/{type_id} | — | `ok`,`type_id` | 写（删 manifest） | 否 | — | 不存在 404 |
| GET | /api/system/budget/series | `hours?`(默认24),`bucket?`=hour/day/minute | `buckets[]`(at_iso/input/output/total/input_summary/output_summary/total_summary/count_429),`day_total_used`,`hour_used`,`hours`,`bucket` | 只读 | 否（employee-console Overview 图表） | 200* | 跨实例聚合 budget_log；bucket 非法值回落 hour |
| GET | /employee/{iid:[0-9a-f-]+}/assets/{filename} | — | 文件流（apps/{iid}/assets/*） | 只读 | 否 | 404* | **被遮蔽（见 §7-F2）**：console 的 `/employee/{employee_id}/assets/*` 先注册，UUID 形路径永远命中 console 分支 |
| (static) | /assets/ | — | dist 构建产物 | 只读 | 否（console SPA 用） | 403*（目录）/文件可拉 | `add_static`；目录列出 403 正常 |
| GET | /favicon.ico、/robots.txt | — | 文件 | 只读 | 否 | 404* | 云端 dist 无该文件（注册条件性跳过，aiohttp 默认 404） |
| GET | /system、/system/{tail} | — | console SPA index.html | 只读 | 否 | 200* | vue-router 接管 |
| GET | /instance、/instance/{tail} | — | 同上 | 只读 | 否 | 200* | — |
| GET | / | — | 302 → /system | 只读 | 否 | 302* | — |

## C. 员工控制台 API（application/api/employee_console_routes.py）

**双绑定说明**：`_add_console_api_routes` 被调用两次 —— `/api/employee/*`（bare）与 `/api/employee/{employee_id}/*`（prefixed），同一组 handler。prefixed 形式经中间件染实例上下文；bare 形式落到**默认实例**（当前云端=小张 7ff1170c）。下表"实测"列格式：`bare码 / prefixed码`；bare 与 prefixed 均实测过的标双值，只抽样 prefixed 的标"prefixed 200*（抽样）"。

app-shell 消费约定：app-shell 用 **bare** 路径（todos/schedules/sessions/instances…）+ 显式 id 的 `/api/app/instances/{id}/*`。bare→默认实例的绑定是跨模块风险，见 §7-F1。

| 方法 | 路径（bare 形式；prefixed=在中间插 `/{employee_id}`） | 入参 | 出参关键字段 | 副作用 | app-shell | 实测 | 备注 |
|---|---|---|---|---|---|---|---|
| GET | /api/employee/status | — | `energy`,`segment`,`now`,`affair{affair_id,goal,status,…}` | 只读 | 间接（console 面板） | 200*/200* | bare=小张(85.7)，prefixed=小满(100)，证明双绑定实例绑定差异 |
| GET | /api/employee/sessions | `limit?`(默认20) | `sessions[]`(id/source/started_at/ended_at/message_count/tool_call_count…) | 只读 | **是**（会话列表,limit=8） | 200*/200* | bare（小张）空列表，prefixed（小满）有数据 |
| GET | /api/employee/sessions/{session_id} | — | `session_id`,`messages[]`,`injections[]`,`events[]` | 只读 | 否 | 200* | fake id 也 200 空结构（宽松，不报 404） |
| GET | /api/employee/sessions/{session_id}/raw | — | session JSON 原文 | 只读 | 否 | — / 404*（prefixed fake） | "session JSON not found" |
| GET | /api/employee/sessions/{session_id}/full | — | `session_id`,`messages`,`injections`,`events`,`fallback_db` | 只读 | **是**（会话详情展开） | 200*/200* | fake id 回落 db 聚合（fallback_db:true），合理降级 |
| GET | /api/employee/event-log/runs/{run_id} | — | run 事件流 | 只读 | 否 | 404* | "run not found"，自洽 |
| GET | /api/employee/memories/{name} | `date?` | `content`,`name`,`dates[]` | 只读 | 否（console 记忆页） | 200*（scratchpad/diary）/404*（identity） | name 白名单：consciousness/consciousness_archive/scratchpad/sent_log/plans/daily/rules/context/lessons/insights/user/memory/diary；未知名 404 "unknown memory" |
| GET | /api/employee/memories/{name}/dates | — | `dates[]` | 只读 | 否 | 200* | — |
| GET | /api/employee/events | — | `unconsumed[]`,`consumed[]`(event_id/channel/payload/created_at/…) | 只读 | 否 | 200* | — |
| GET | /api/employee/events/queue | — | `today_events[]`（含 text/due） | 只读 | 否 | 200* | — |
| GET | /api/employee/associations | — | `chunks`,`associations`,`top_links[]`,`sources[]` | 只读 | 否 | 200* | — |
| GET | /api/employee/chunks | `?` 分页 | `chunks[]`,`total` | 只读 | 否 | 200* | — |
| GET | /api/employee/chunks/{id} | — | chunk 详情 | 只读 | 否 | 404* | "not found" |
| GET | /api/employee/tasks | `?` | `tasks[]`(id/title/description/…) | 只读 | 否（console 任务页） | 200* | — |
| GET | /api/employee/tasks/{id} | — | task 详情 | 只读 | 否 | 404* | fake id 404 自洽 |
| GET | /api/employee/tasks/{id}/plans | — | `plans[]` | 只读 | 否 | 200* | fake id 返回空数组（宽松） |
| GET | /api/employee/tasks/{id}/notes | — | `notes[]` | 只读 | 否 | 200* | 同上 |
| GET | /api/employee/predictions | — | 应为预测列表 | 只读 | 否 | **500 / 500** | **死路由**：handler 调 `self.monitor.predictions()`，但 `MonitorConsoleWorkflow` 无该方法（monitor.py 无 predictions 定义）→ AttributeError → aiohttp 500。异常清单 ★E1 |
| GET | /api/employee/schedules | — | `schedules[]`(id/description/enabled/…) | 只读 | **是**（日程列表） | 200* | — |
| GET | /api/employee/calendar | `week_start`(YYYY-MM-DD) | `week_start`,`week_end`,`days[]`(date/weekday/is_today/items) | 只读 | 否（console 日历页） | 200*带参 / **500 缺参** | 缺参时 `calendar("")` → fromisoformat 异常 500 {"error":"Invalid isoformat string: ''"}。异常清单 ★E2 |
| GET | /api/employee/wallet | — | `balance`,`positions`,`note:"wallet removed"` | 只读 | 否 | 200* | 已退役端点，固定返回退役结构（自洽） |
| GET | /api/employee/nurture-log | `hours?`(默认24) | `logs[]` | 只读 | 否 | 200* | — |
| GET | /api/employee/config | — | `sections[]`(key/label/fields) | 只读 | 否（console 配置页） | 200* | — |
| GET | /api/employee/prompts | — | `prompts[]`(name/key/layer/trigger/file) | 只读 | 否 | 200* | — |
| GET | /api/employee/event-types | — | `events[]`(type_id/display_name/trigger_type/…) | 只读 | 否 | 200* | 与 /api/system/event-types 同数据不同字段投影 |
| GET | /api/employee/metrics | — | Prometheus text/plain | 只读 | 否 | **500 / 500** | **charset bug**：`web.Response(body=…, content_type="text/plain; version=0.0.4; charset=utf-8")` 违反 aiohttp 约束（charset 不得内嵌 content_type）→ 恒 500 {"error":"charset must not be in content_type argument"}。异常清单 ★E3 |
| GET | /api/employee/health | — | `status:"ok"`,`checks{energy,healthy}` | 只读 | 否 | 200* | 不 ok 时 503 |
| GET | /api/employee/instances | — | `instances[]`(id/display_name/active),`current` | 只读 | **是**（实例侧栏） | 200* | `current=7ff1170c`（默认实例） |
| GET | /api/employee/alerts | — | `status`,`alerts[]`(type/severity/message/triggered_at) | 只读 | 否 | 200* | — |
| GET | /api/employee/alerts/history | — | 同上 | 只读 | 否 | 200* | — |
| GET | /api/employee/contacts | — | `contacts[]`,`chats[]` | 只读 | 否 | 200* | — |
| GET | /api/employee/todos | `?` | `todos[]`(id/title/description/…) | 只读 | **是**（待办列表） | 200*/200* | bare（小张）空，prefixed（小满）有数据 |
| GET | /api/employee/wakes | `limit?`,`offset?`,`chat_id?` | `wakes[]`,`total`,`has_more` | 只读 | 否（console 唤醒审计） | 200* | — |
| GET | /api/employee/wakes/{wake_id} | — | wake 快照详情 | 只读 | 否 | 404* | fake 404 自洽 |
| GET | /api/employee/wakes/{wake_id}/stream | — | SSE 流（`event:`/`data:` 帧） | 只读 | 否 | 200* | fake wake 也 200 但流内发 `event:error {"error":"wake not found"}`（流内错误而非状态码，前端需按流内事件处理） |
| GET | /api/employee/wakes/{wake_id}/input/{call_seq} | — | `messages[]`,`source:"render_input_for_call"` | 只读 | 否 | 200* | fake 也 200 空数组（宽松） |
| GET | /api/employee/entities | `?` | `entities[]`,`total` | 只读 | 否 | 200* | — |
| GET | /api/employee/entity-health | — | `total_entities`,`with_profile[]`,`missing_profile_high_value[]`,`missing_aliases[]`,`missing_type[]`,`suggested_merges[]` | 只读 | 否 | 200* | — |
| GET | /api/employee/entities/{name} | — | 实体详情 | 只读 | 否 | 404* | fake 404 |
| GET | /api/employee/projects | — | `projects[]` | 只读 | 否 | 200* | — |
| GET | /api/employee/projects/{project_id} | — | 项目详情 | 只读 | 否 | 404* | fake 404 |
| GET | /api/employee/projects/{project_id}/tasks | — | `tasks[]` | 只读 | 否 | 200* | fake 也 200 空（宽松） |
| GET | /api/employee/budget | — | `hour{used,limit,resets_at}`,`day{…}`,`energy{current,segment…}` | 只读 | 否（console 预算面板） | 200* | — |
| GET | /api/employee/budget/series | `hours?`,`bucket?` | 同 /api/system/budget/series 单实例版 | 只读 | 否 | 200* | — |
| GET | /api/employee/vitals/series | `hours?` | `samples[]`,`events[]`,`hours` | 只读 | 否 | 200* | — |
| GET | /api/employee/social/status | — | `authorized`,`alive`,`oauth_url` | 只读 | 否（console 社交接管页） | 200* | bare 返回小张 oauth_url（state=7ff1170c） |
| POST | /api/employee/tasks | JSON task 字段 | 创建结果 | 写 | 否 | — | — |
| POST | /api/employee/tasks/{id}/plans | JSON plan 字段 | 创建结果 | 写 | 否 | — | — |
| POST | /api/employee/nurture | `action` | 结果 | 写（养育操作） | 否 | — | — |
| POST | /api/employee/nurture-energy | JSON | 结果 | 写 | 否 | — | — |
| POST | /api/employee/deltas | JSON | 结果 | 写 | 否 | — | — |
| POST | /api/employee/schedules | JSON schedule | 创建结果 | 写 | 否 | — | — |
| POST | /api/employee/instances | `display_name`(或`name`,≤64字) | `ok`,`display_name`,`path`,`hint`（201） | 写（init_instance） | **是**（新建实例向导） | — | 名空/超长 400 |
| POST | /api/employee/instances/{instance_id}/active | `{active:bool}` | toggle 结果 | 写（spawn/stop 子进程） | **是**（实例开关） | — | 与 /api/system/instances/{iid}/active 语义重复（两套入口） |
| POST | /api/employee/contacts | JSON contact | `ok` | 写 | 否 | — | — |
| POST | /api/employee/contacts/{id}/block | `{blocked,reason?}` | `ok`,`id`,`blocked` | 写（黑名单） | 否 | — | — |
| POST | /api/employee/contacts/merge | `{source_id,target_id}` | `ok` | 写（合并+删 source） | 否 | — | 缺参 400 |
| POST | /api/employee/todos | JSON todo | 创建结果 | 写 | 否 | — | — |
| POST | /api/employee/entities/{name}/profile | JSON profile | `ok` | 写 | 否 | — | **PUT 与 POST 注册同一 handler**（冗余双方法） |
| POST | /api/employee/entities/merge | JSON | `ok` | 写（实体合并） | 否 | — | — |
| POST | /api/employee/entities/{name}/prune | JSON | `ok` | 写（实体清理） | 否 | — | — |
| POST | /api/employee/projects | JSON | 创建结果 | 写 | 否 | — | — |
| POST | /api/employee/projects/{project_id}/tasks | JSON | 创建结果 | 写 | 否 | — | — |
| POST | /api/employee/social/revoke | — | `ok`,`note` | 写（删 social.env + 停项目） | 否 | — | — |
| PATCH | /api/employee/tasks/{id} | JSON 字段 | `ok` | 写 | 否 | — | — |
| PATCH | /api/employee/tasks/{id}/plans/{pid} | JSON | `ok` | 写 | 否 | — | — |
| PATCH | /api/employee/schedules/{schedule_id} | JSON | `ok` | 写 | 否 | — | — |
| PATCH | /api/employee/config | JSON | `ok` | 写（实例配置） | 否 | — | — |
| PATCH | /api/employee/prompts/{name} | JSON | `ok` | 写（prompt 文件） | 否 | — | — |
| PATCH | /api/employee/contacts/{id} | `name?/notes?/kind?/platform_ids?` | `ok`,`contact` | 写 | 否 | — | — |
| PATCH | /api/employee/chats/{chat_id}/notes | `{notes}` | `ok` | 写 | 否 | — | 窗口不存在 404 |
| PATCH | /api/employee/todos/{todo_id} | JSON | `ok` | 写 | 否 | — | — |
| PATCH | /api/employee/projects/{project_id}/tasks/{task_id} | JSON | `ok` | 写（update_deliverable） | 否 | — | — |
| DELETE | /api/employee/schedules/{schedule_id} | — | `ok` | 写（删日程） | 否 | — | — |
| DELETE | /api/employee/contacts/{id} | — | `ok`,`id` | 写（删联系人，连带 platform_ids） | 否 | — | — |
| DELETE | /api/employee/todos/{todo_id} | — | `ok` | 写（删待办） | 否 | — | — |
| PUT | /api/employee/entities/{name}/profile | JSON | `ok` | 写 | 否 | — | 与 POST 同 handler |

### C-b 页面路由（web_prefix=`/employee`，同一文件）

| 方法 | 路径 | 出参 | 副作用 | app-shell | 实测 | 备注 |
|---|---|---|---|---|---|---|
| GET | /employee | 302 → /employee/{default_employee_id}/ | 只读 | 否 | 302* | 默认=小张 7ff1170c |
| GET | /employee/ | 同上 | 只读 | 否 | — | 同 handler |
| GET | /employee/{employee_id} | 302 → +"/" | 只读 | 否 | — | — |
| GET | /employee/{employee_id}/ | console SPA index.html（注入 `window.__EMPLOYEE_CONSOLE__={apiBase:"/api/employee/{iid}",…}`） | 只读 | 否（console 面板宿主） | 200* | 前端页面内的 API 全走 apiBase=**prefixed** 形式 |
| GET | /employee/{employee_id}/assets/{filename} | console dist 静态文件 | 只读 | 否 | 404* | 路径模板遮蔽 /employee/{iid}/assets/*（§7-F2） |

## D. Mac app 配置写 API（application/api/app_config_routes.py，`/api/app`）

| 方法 | 路径 | 入参 | 出参关键字段 | 副作用 | app-shell | 实测 | 备注 |
|---|---|---|---|---|---|---|---|
| GET | /api/app/instances/{instance_id}/persona | — | `ok`,`content`(LIFE_PERSONA.md 全文) | 只读 | **是**（人设编辑回填） | 200* | instance_id 正则校验 `[0-9a-fA-F-]{8,64}`；文件不存在返回 `content:""` |
| PUT | /api/app/instances/{instance_id}/persona | JSON: `content`(≤200k) | `ok`,`hint:"下次唤醒生效"` | 写 | **是**（保存人设） | — | 超长 400 |
| PUT | /api/app/instances/{instance_id}/meta | JSON: `display_name`(1-64字) | `ok`,`hint:"立即生效"` | 写（app.yaml 行级替换，保注释） | **是**（改名） | — | 空名/超长 400 |
| POST | /api/app/instances/{instance_id}/avatar | body=PNG 二进制(≤5MB) | `ok` | 写（persona/avatar.png） | **是**（头像上传） | — | 空 body/超限 400；不校验图片格式 |
| GET | /api/app/instances/{instance_id}/secrets | — | `ok`,`has_llm_key` | 只读 | **是**（密钥状态灯） | 200* | 只回布尔，不回密钥值（安全） |
| PUT | /api/app/instances/{instance_id}/secrets | JSON: `llm_api_key`(必填) | `ok`,`had_previous`,`hint` | 写（secrets.env 行级替换） | **是**（填密钥） | — | 空值 400 |
| GET | /api/app/instances/{instance_id}/docs | — | `ok`,`root`,`docs[]`(name/size/mtime/mtime_hm) | 只读 | **是**（文档 tab） | 200* | 工作区 /opt/digital-life-workspace/{name}/，按 mtime 倒序 |
| GET | /api/app/instances/{instance_id}/docs/content | `name`(必填,单层文件名,.md/.txt) | `ok`,`name`,`content`(≤200k) | 只读 | **是**（文档预览） | 200* | 非法名 400/不存在 404（路径穿越防护已实测命名规则） |
| GET | /api/app/voiceprint | — | `ok`,`enabled`,`speakers[]`(speaker_id/label/anchors) | 只读 | **是**（声纹开关状态） | 200* | 云端 enabled=false（voiceprint 关） |
| PUT | /api/app/voiceprint | JSON: `enabled` | `ok`,`hint:"立即生效（新会话）"` | 写（voice_sense.yaml） | 否（app-shell 只读用） | — | — |
| GET | /api/app/corrections | — | `ok`,`pairs[]`(wrong/right) | 只读 | **是**（ASR 纠错展示） | 200* | — |
| GET | /api/app/metrics | — | `ok`,`instances`,`rss_mb` | 只读 | **是**（引擎健康条） | 200* | rss_mb Linux 按 /1024 计算，量纲正确 |

## E. 语音会话（application/api/voice_ws_routes.py）

| 方法 | 路径 | 入参 | 出参关键字段 | 副作用 | app-shell | 实测 | 备注 |
|---|---|---|---|---|---|---|---|
| GET | /voice | — | 410 文本"voice web console retired" | 只读 | 否 | 410* | 2026-11-04 下线网页语音台，防第二客户端抢会话；/internal/voice API 保留 |
| GET | /voice/panel | — | HTML（380×520 菜单栏面板） | 只读 | 否（Mac 壳加载） | 200* | — |
| GET | /app | — | HTML（app-shell 主窗口） | 只读 | **是**（app-shell 页面本体） | 200* | — |
| GET | /internal/voice/ws | `instance?`(缺省用 config 默认) | 下行 JSON：hello/partial/sentence/echo_dropped/event_sent/agent_step/thinking_delta/agent_reply/tts_segment/stop_tts/barge_in/other_speaker/asr_error/error/stopped；上行：PCM 二进制帧、`{"type":"stop"}`、`{"type":"tts_playback"}` | 写（建立 RTASR 会话） | **是**（实时语音流） | ws（未连接，按约标注） | 无默认实例且无 ?instance → 下发 error 后关闭 |
| GET | /internal/voice/settings | — | `settings{ambient,tts_voice,tts_rate,barge_sensitivity,…}`,`voices[]`,`rates[]`,`sensitivities[]`,`instances[]`,`default_instance` | 只读 | **是**（设置回填） | 200* | — |
| POST | /internal/voice/settings | JSON: 设置子集 | `ok`,`settings`(应用后) | 写（hub 内存设置，进程内） | **是**（保存设置） | — | 非法 JSON 400 |
| GET | /internal/voice/events | — | `events[]`（会话判定事件，调试用） | 只读 | 否 | 200* | — |
| GET | /internal/voice/history | — | `history[]`(kind=user/agent/interrupt,text,ts) | 只读 | **是**（对话流恢复） | 200* | hub 级环形缓冲，跨会话存活 |
| POST | /internal/voice/enroll | query `instance?`；body=PCM 16k/16bit/mono ≥5s | `ok`,`enrolled` | 写（声纹注册） | 否 | — | 失败必须带 error 文案（区分模型不可用 vs 有效语音不足） |
| GET | /internal/voice/enroll | query `instance?` | `ok`,`enrolled` | 只读 | 否 | 200* | 无默认实例场景仍返回（取自当前实例） |
| DELETE | /internal/voice/enroll | query `instance?` | 删除结果 | 写（删声纹） | 否 | — | DELETE 复用 GET handler（按 method 分支） |
| POST | /internal/voice/message | JSON: `text`(必填),`instance?` 等 | `ok`,`event_id` | 写（文本→事件→唤醒实例） | **是**（文字对话入口） | — | 重复文本 200 + `ok:false,error:"duplicate"`（防抖）；非法 body/text/instance 400 |
| POST | /internal/voice/push_tts | JSON: `instance`,`audio` 等 | `ok` | 写（worker 跨进程推 TTS→ws） | 否（worker 进程间用） | — | — |
| POST | /internal/voice/push_event | JSON: `instance`,`event` | `ok` | 写（worker 推事件→ws） | 否（进程间） | — | — |
| GET | /internal/voice/speakers | query `instance?` | `ok`,`speakers[]`(speaker_id/label/role/count/interactions) | 只读 | 否 | 200* | — |
| POST | /internal/voice/speakers | JSON: `speaker_id`(必填),`role?`,`label?` | `ok`,`speakers[]` | 写（角色/标签） | 否 | — | 缺 speaker_id 400 |
| DELETE | /internal/voice/speakers | query `instance?` | `ok`,`cleared:true` | 写（清空声纹库） | 否 | — | — |
| GET | /internal/voice/eval | query `instance?` | `ok`,`script`,`dataset…`（评测样本脚本与状态） | 只读 | 否 | 200* | — |
| POST | /internal/voice/eval/sample | query `kind`=user/noise/other；body=PCM ≥5s | `ok`,`seconds`,`dataset` | 写（存样本 raw） | 否 | — | kind 非法 400 |
| POST | /internal/voice/eval/label | JSON label | `ok`,`dataset` | 写 | 否 | — | — |
| POST | /internal/voice/eval/run | query `regenerate?` | `ok`,`eval` | 写（跑声纹评测） | 否 | — | — |

## F. OAuth（application/api/oauth_routes.py）

| 方法 | 路径 | 入参 | 出参 | 副作用 | app-shell | 实测 | 备注 |
|---|---|---|---|---|---|---|---|
| GET | /oauth/feishu/callback | `code`(必填),`state`(=instance_id) | 成功/失败 HTML 页 | 读改（code 换 token → 写 apps/{iid}/config/social.env） | 否 | 400* | 缺 code 返回 400 HTML "缺少 code 参数"（实测）；redirect_uri 硬编码 localhost:8642 —— 云端浏览器回调会打到本机而非云端（见 §7-F4） |

## G. 服务间 internal 端点（独立小文件）

| 方法 | 路径 | 来源文件 | 入参 | 出参关键字段 | 副作用 | app-shell | 实测 | 备注 |
|---|---|---|---|---|---|---|---|---|
| POST | /internal/voice/control | voice_sense_routes.py | JSON: `action`=`focus/dialog/dormant/status/start_session/stop_session`, `instance_id?` | `ok`,`state`,`action` | 写（AudioSenseService 状态机） | 否 | — | 服务未注入时 503；**只注册了 POST，无 GET** |
| POST | /internal/perception/trigger | perception_routes.py | JSON: `source`(必填), `instance_id?`, `frame_paths?/audio_path?/audio_segment_paths?/media_path?` 或 `result{}` 直传, `session_id?/chat_id?` | `ok`,`event_id`,`perception_ok`,`summary`,`frames_used`,`asr_ok`,`vision_ok`；空结果 `ok:true,skipped:true` | 写（emit perception_signal 事件，唤醒实例） | 否 | — | 缺 source 400；空感知结果不唤醒（防幻觉烧 token）；实例上下文三件套染色后 finally 复原 |
| POST | /internal/message-broadcast | broadcast_routes.py | JSON: `from_instance_id`,`from_display_name`,`chat_id`,`text`,`msg_ref`,`source_platform` | `ok`,`delivered` 等 | 写（消息总线投递） | 否 | — | 结果 ok=false 时 HTTP 400；注释声明"不需鉴权（内网/同机）"，但经 nginx 公网暴露时同样无额外鉴权（见 §7-F5） |

## H. 业务扩展挂载（business/consulting + teamwork，经 infrastructure/extension.mount_api）

> 说明：业务面，app-shell 不消费。本节登记路径模板（静态扫描），仅抽样实测（标记 *），未逐条实测。子应用经 `add_subapp` 挂载：`/api/customer/`、`/api/admin/`、`/api/teamwork/`。

**consulting 客户台（business/consulting/api_customer.py，18 条 + 页面）**

| 方法 | 路径 | 备注 | 实测 |
|---|---|---|---|
| GET | /customer | 客户台页面 | 200* |
| (static) | /customer-assets 静态（add_static×2） | 前端资源 | 未测 |
| GET | /api/customer/verify | 需登录会话 | 401*（未登录被正确拒） |
| POST | /api/customer/login | 登录（写会话） | — |
| POST | /api/customer/logout | 登出 | — |
| GET/POST | /api/customer/model-config | 个人模型配置读/写 | — |
| GET | /api/customer/templates | 模板列表 | — |
| GET/POST | /api/customer/sessions | 会话列表/发起 | — |
| GET | /api/customer/sessions/{customer_id}/messages | 消息 | — |
| GET | /api/customer/sessions/{customer_id}/team | 团队 | — |
| GET | /api/customer/sessions/{customer_id}/files | 附件列表 | — |
| GET | /api/customer/sessions/{customer_id}/attachment-raw | 附件原文 | — |
| POST | /api/customer/sessions/{customer_id}/attachments | 上传附件 | — |
| GET | /api/customer/sessions/{customer_id}/activity | 动态 | — |
| POST | /api/customer/sessions/{customer_id}/close | 关闭会话 | — |
| GET | /services | 服务台配置页（Agent 注册管理） | 200* |

**consulting 服务管理（services_admin_routes.py 9 条 + agent_admin_routes.py 29 条 + api_admin.py 19 条 → 同挂 /api/admin/ 子应用）**

| 方法 | 路径（/api/admin/ 前缀） | 备注 | 实测 |
|---|---|---|---|
| GET | /services | 服务实例列表 | 200*（`{ok:true,services:[]}`） |
| GET | /services/{service_id} | 服务详情 | — |
| POST | /services/{service_id}/status | 状态变更 | — |
| PATCH | /services/{service_id}/config | 配置 | — |
| GET | /services/{service_id}/sessions、/todos、/schedules | 服务运行数据 | — |
| GET | /services/{service_id}/wake-policies；PUT 同路径 | 唤醒策略读写 | — |
| GET | /defs | 服务定义列表 | — |
| GET | /defs/{def_id}/config | 定义配置 | — |
| GET | /agent-defs/{def_id}/file-versions；GET /content；POST /restore | 文件版本 | — |
| GET/PUT | /agent-defs/{def_id}/profile | 人设 | — |
| GET | /agent-defs/{def_id}/skills；GET/PUT/DELETE /skills/{name}；POST /skills/{name}/toggle；POST /skills/upload；GET /skills/{name}/download,/files,/file | 技能管理 | — |
| GET/PUT | /agent-defs/{def_id}/tools | 工具面 | — |
| GET/PUT | /model-config、/agent-def-groups | 全局模型配置/分组 | — |
| GET/POST | /agent-defs、DELETE /agent-defs/{def_id}、GET/POST /agent-defs/{def_id}/avatar、GET/PUT /subscriptions、GET/PUT /events | 定义 CRUD | — |
| GET | /tools | 工具清单 | — |
| GET | /projects；GET /projects/{pid}/group,/files,/activity；POST /projects/{pid}/members；DELETE /projects/{pid}/members/{service_id}；POST /projects/{pid}/watchdog；PATCH /projects/{pid}/config | 项目管理 | — |
| GET | /templates；GET/PUT /templates/{tid}；PUT /structured；POST /archive、/restore；GET /versions、/versions/content | 模板管理 | — |

**teamwork 协作台（business/teamwork/api.py，17 条 + 页面）**

| 方法 | 路径 | 备注 | 实测 |
|---|---|---|---|
| GET | /teamwork | 协作台页面 | 200* |
| GET | /api/teamwork/catalog | 员工目录 | 200*（`{ok:true,employees:[]}`） |
| GET | /api/teamwork/bootstrap | 启动数据 | — |
| GET | /api/teamwork/groups；GET /groups/{gid}；GET /groups/{gid}/messages；POST /groups/{gid}/close | 群会话 | — |
| GET/POST | /api/teamwork/sessions | 会话列表/发起 | — |
| PATCH | /api/teamwork/sessions/{sid} | 改会话 | — |
| GET | /api/teamwork/sessions/{sid}/messages,/team,/files,/members/{member_id},/attachment-raw | 会话数据 | — |
| POST | /api/teamwork/sessions/{sid}/attachments,/close | 上传/关闭 | — |

---

## §7 异常与发现清单（红标）

**E1【死路由·500】GET /api/employee/predictions（bare+prefixed 双 500，已实测）**
employee_console_routes.py:471 调 `self.monitor.predictions()`，但 `MonitorConsoleWorkflow`（application/console/monitor.py）没有 `predictions` 方法 → AttributeError → 500 "Server got itself in trouble"。前端无消费者所以无用户可见故障，属遗留死代码路由，建议删路由或补实现。

**E2【缺参即 500】GET /api/employee/calendar（已实测）**
`week_start` 缺省值 `""` 直接传 `monitor.calendar()` → `datetime.fromisoformat('')` 抛异常 → 500 `{"error":"Invalid isoformat string: ''"}`。带参（如 `week_start=2026-11-02`）正常 200。console 日历页始终带参所以线上未暴露；端点自身不健壮。

**E3【恒 500】GET /api/employee/metrics（已实测）**
Prometheus 端点构造 `web.Response(content_type="text/plain; version=0.0.4; charset=utf-8")` 触发 aiohttp 约束错误（charset 必须走 charset 参数）→ 异常被 catch → 恒 500 `{"error":"charset must not be in content_type argument"}`。Prometheus 抓取一直拿不到指标。

**F1【跨模块绑定风险】bare `/api/employee/*` 落默认实例，app-shell 全用 bare 形式（已实测证明）**
app-shell（interfaces/web/app-shell/index.html）的 todos/schedules/sessions/status 等全部用 bare 路径；本地代理（mac-app/src/main.rs）只做 `/dlapp` 前缀改写 + Host 改写 + 访问码注入，**不改写 employee 前缀**。实测：bare status=小张（energy 85.7）、prefixed 小满=100；bare todos/sessions 空、prefixed 有数据；`/api/employee/instances` 的 `current=7ff1170c`（小张）。结论：app-shell 的 bare 读写永远落在默认实例（当前小张），**多实例选择在 app-shell 上对这些 bare 端点不生效**（侧栏"选中小满"但待办/日程/会话读的是小张）。persona/docs/meta 等 `/api/app/instances/{id}/*` 是显式 id 所以正确。这是 C2↔C3 契约缺口，需要在代理层或 app-shell 层补 employee 绑定。

**F2【路由遮蔽】`/employee/{iid}/assets/*` 实例资源路由永远不可达（已实测 404）**
employee_console 的 `/employee/{employee_id}/assets/{filename}`（console dist 资源）在 server.py:1057 先注册；system_routes 的 `/employee/{iid:[0-9a-f-]+}/assets/{filename}`（实例头像等）后注册。aiohttp 按注册顺序匹配 → UUID 形路径永远命中 console 分支 → 实例 avatar 资源 404（实测 avatar.png 404）。当前小满 avatar 为空所以无感知，一旦设置头像，网页端加载不出来。

**F3【冗余绑定】`/api/system/instances/{iid}/active` 与 `/api/employee/instances/{instance_id}/active` 两套同语义入口；`entities/{name}/profile` PUT+POST 同 handler** —— 维护时改一处漏一处的风险。

**F4【云端回调地址】`get_oauth_url` redirect_uri 硬编码 `http://localhost:8642/oauth/feishu/callback`** —— 云端部署下飞书授权后会回调到用户本机而非云端引擎（除非端口转发），social/status 返回的 oauth_url 已证实该值。

**F5【鉴权面】引擎进程本身零鉴权**：所有 `/api/*`、`/internal/*`、`/v1/*` 在 aiohttp 层无任何校验（openai 仅可选 `API_SERVER_KEY`）；`/internal/message-broadcast` 注释明确"不需鉴权"。当前安全完全依赖 nginx 的 X-Access-Code 单因子 + 全端点同权（一个访问码 = 全部读写删权限，包括 DELETE /api/system/instances）。无 per-endpoint 权限分级。

---

## §8 汇总

### ① 总端点数 / 实测通过数 / 异常清单

- **引擎核心逻辑端点（去重后 method+path 模板）**：153 个
  - A OpenAI 3 + B system 36（含 SPA/静态 6）+ C employee 77（+页面 5）+ D app-config 12 + E voice 21 + F oauth 1 + G internal×3
  - 双绑定重复：employee 77 个端点各注册 2 次（bare+prefixed），合计注册 159
- **业务扩展端点**：≈95 个（customer 18+页面、admin 57、teamwork 17+页面）
- **合计逻辑端点：≈248**；合计路由注册 ≈331
- **实测**：只读 GET 类实测 **68 次**（含缺参/fake-id 边界），通过 64，异常 3（predictions/calendar 缺参/metrics），另 1 次 410 为预期下线信号，非异常。写端点 0 次调用。
- **异常清单（3 项功能异常 + 2 项结构风险）**：E1 predictions 500（死路由）、E2 calendar 缺参 500、E3 metrics 恒 500；F1 bare 端点绑默认实例（app-shell 多实例失效）、F2 实例资源路由被遮蔽。

### ② 页面在用端点数（app-shell 消费）

app-shell（interfaces/web/app-shell/index.html）直接消费 **23 个**：
- GET×12：/api/employee/instances、/api/employee/todos、/api/employee/schedules、/api/employee/sessions、/api/employee/sessions/{id}/full、/internal/voice/settings、/internal/voice/history、/api/app/voiceprint、/api/app/corrections、/api/app/metrics、/api/app/instances/{id}/persona、/api/app/instances/{id}/docs、/api/app/instances/{id}/docs/content、/api/system/skills、/api/system/event-types
- 写×7：POST /api/employee/instances、POST /api/employee/instances/{id}/active、PUT persona、PUT meta、PUT secrets、POST avatar、POST /internal/voice/message
- ws×1：/internal/voice/ws；页面本体：GET /app
（注：GET 类列出 15 条含 docs/content 与 persona；合计 fetch 调用 23 处）

employee-console 网页（/employee/{iid}/，apiBase=prefixed）消费另外 ~50 个 /api/employee/{iid}/* 端点；voice-panel 页消费 /internal/voice/*。

### ③ 无消费者的闲置端点清单（app-shell 视角；console/business 消费的算"在用"）

完全无前端页面消费（仅服务间/外部调用或死代码）：
- GET /api/employee/predictions（死路由 E1，无人可用）
- GET /api/employee/wallet（已退役固定返回）
- POST /api/employee/nurture、/nurture-energy、/deltas（console dist 当前页面未引用，历史养育功能入口）
- /internal/voice/push_tts、/internal/voice/push_event（仅 worker 进程间投递，非前端）
- /internal/voice/eval/sample、/eval/label、/eval/run、GET /internal/voice/eval（声纹评测工具链，无页面）
- /internal/message-broadcast（进程间）、/internal/perception/trigger（daemon→master）、/internal/voice/control（工具/按键→master）
- /v1/chat/completions、/v1/models、/health（对外 OpenAI 兼容面，浏览器页面不用）
- /api/system/instances/{iid}/wechat-login/*（微信接管流程，console dist 未见引用，可能为脚本/人工流程保留）
