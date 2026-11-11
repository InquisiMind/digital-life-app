# C3 契约 · 前后端对账差集与接口需求清单

- 契约编号：C3（承接 `specs/mac-app-module-map.md` §4 对账链：C1 页面组件 → C2 后端端点 → 本文差集）
- 审计日期：2026-11-04 · 只读对账（本地代码静态核实 + 云端只读 GET 实测 9 次；写端点零调用）
- 输入：`C1-page-components.md`（22 组件 / 22 唯一端点 / 29 问题）· `C2-backend-api.md`（≈248 端点 / 3 异常 + 2 风险）· `specs/mac-app-functions.md`（功能清单）· `specs/group-rooms.md`（房间端点设计）
- 标记：✅ 匹配可消费 · ⚠️ 形参/归属不符（改前端接线或改端点）· ❌ 双侧缺失（立新端点）· 🗑 建议砍

---

## §1 对账总表（页面在用端点 × 后端清单）

app-shell 实际发起 25 处 fetch/WS/页面请求，去重 **21 个唯一引擎端点**（另 5 处诊断埋点 `/js_err` `/js_rej` `/js_fetch*` 走 nginx 日志，不在引擎路由表，不算对账项）。逐条匹配结论如下。

### 1.1 逐条对账

| # | 页面调用（C1 佐证行号） | 后端登记（C2 节） | 路径/方法 | 入参 | 出参 | 结论 | 备注 |
|---|---|---|---|---|---|---|---|
| 1 | GET `/api/employee/instances`（578, 631） | §C | ✅ | ✅ 无参 | ✅ `instances[]`+`current` | ✅ | `current=7ff1170c(小张)` 实测；页面未消费 `current` 字段（M7 双源之一） |
| 2 | POST `/api/employee/instances`（626） | §C | ✅ | ✅ `display_name` | ⚠️ 201 返回 `ok/display_name/path/hint` **无 id** | ⚠️ | 页面被迫 `display_name===name` 回查匹配（632 重名歧义）——C2 出参应补 `instance_id`，或前端改回查 by path |
| 3 | POST `/api/employee/instances/{id}/active`（777） | §C | ✅ | ✅ `{active:bool}` | ✅ | ✅ | 与 `/api/system/instances/{iid}/active` 冗余双入口（C2-F3），页面只用 employee 形 |
| 4 | PUT `/api/app/instances/{id}/persona`（634, 1239） | §D | ✅ | ✅ `{content}` | ✅ | ✅ | — |
| 5 | GET `/api/app/instances/{id}/persona`（1209） | §D | ✅ | ✅ | ✅ `content` | ✅ | 实测 200* |
| 6 | PUT `/api/app/instances/{id}/meta`（1237） | §D | ✅ | ✅ `{display_name}` | ✅ | ✅ | — |
| 7 | POST `/api/app/instances/{id}/avatar`（1242） | §D | ✅ | ✅ PNG body | ✅ | ✅ | 注意 C2-F2：`/employee/{iid}/assets/*` 被遮蔽，**头像上传成功但网页端 img.src 加载 404**——页面 GET avatar 走 img.src(1206) 实际不可达 |
| 8 | PUT `/api/app/instances/{id}/secrets`（635, 1178） | §D | ✅ | ✅ `{llm_api_key}` | ✅ | ✅ | — |
| 9 | GET `/api/app/instances/{id}/docs`（744） | §D | ✅ | ✅ | ✅ | ✅ | 实测 200*（小满 workspace 有 README.md） |
| 10 | GET `/api/app/instances/{id}/docs/content?name=`（753） | §D | ✅ | ✅ | ✅ | ✅ | — |
| 11 | GET `/api/employee/todos`（712） | §C | ✅ | ✅ 无参 | ✅ | **⚠️ 归属** | bare→默认实例（实测 bare 空 / prefixed(小满) 1 条）；K6 属语义悬空，修法见 §2-K6 |
| 12 | GET `/api/employee/schedules`（729） | §C | ✅ | ✅ 无参 | ✅ | **⚠️ 归属** | 同 #11（本次实测两侧均 5 条，数据巧合，绑定差异同 F1） |
| 13 | GET `/api/employee/sessions?limit=8`（797） | §C | ✅ | ✅ `limit` | ✅ | **⚠️ 归属** | bare=小张（实测空列表），侧栏选小满时抽屉仍读小张（C1-K5 同源） |
| 14 | GET `/api/employee/sessions/{sid}/full`（804） | §C | ✅ | ✅ | ✅ `fallback_db` | ⚠️ | 上游列表已是默认实例数据（#13 连带）；fake id 回落 db 降级合理 |
| 15 | GET `/api/system/skills`（1216，**无 iid**） | §B | ✅ | **⚠️ 缺 `?iid=`** | ⚠️ 少 `subscribed` 字段 | ⚠️ | 实测带 `?iid=` 返回 `subscribed:bool`（小满全 false）——U2 的读侧只差这一个参数 |
| 16 | GET `/api/system/event-types`（1224） | §B | ✅ | ✅ | ✅ | ✅ | 实测 200*；实例级订阅写端点不存在（见 §3-N1） |
| 17 | GET `/api/app/voiceprint`（649） | §D | ✅ | ✅ | ✅ | ✅ | 实测 `enabled=false` |
| 18 | GET `/api/app/corrections`（650） | §D | ✅ | ✅ | ✅ | ✅ | 读可用；**写端点不存在**（U5） |
| 19 | GET `/api/app/metrics`（651） | §D | ✅ | ✅ | ✅ `instances/rss_mb` | ✅ | 注意与恒 500 的 `/api/employee/metrics` 是两个端点（后者 §4-E3） |
| 20 | GET `/internal/voice/settings`（582） | §E | ✅ | ✅ | ✅ | ✅ | 实测 16 个 hub 级键 + `default_instance=小满`；归属注意：除 `tts_voice`（落实例 app.yaml）外全部 hub 级 |
| 21 | POST `/internal/voice/message`（1140） | §E | ✅ | ✅ `text`+`instance?` | ✅ | ✅ | 显式带实例，防抖 `duplicate` 合理 |
| 22 | WS `/internal/voice/ws?instance={selId}`（1038） | §E | ✅ | ✅ | ✅ 15 种下行事件 | ⚠️ | 收集中态（SC03）**无对应下行事件类型**——下行清单无 silent/collect 类事件（U1 半缺，见 §3-N2） |
| 23 | GET `/app`（页面本体） | §E | ✅ | — | ✅ | ✅ | — |
| 24 | GET `/internal/voice/history`（1149, 1255） | §E | ✅ | — | ⚠️ | **⚠️ 归属** | hub 级环形缓冲、无实例参数（voice_ws_routes.py:285 实读确认）→ K5 违反归属不变量，修法见 §3-N3 |
| 25 | （GET avatar 走 `img.src`，1206） | §B-F2 | ❌ 实际 404 | — | — | ⚠️ | 撞 C2-F2 路由遮蔽：`/employee/{iid}/assets/*` 先注册截胡。当前小满无头像故未暴露，**一旦设置头像必现** |

**小结**：21 个唯一端点，路径/方法 **0 处缺失**（C1 备注的 docs/active 坏端点确已修复）。真差异集中在三类：
①**归属错位 4 处**（#11/12/13/24——bare 形式或 hub 级无实例参数，选实例不生效，F1 实测仍成立）；
②**形参半缺 2 处**（#2 创建出参无 id、#15 skills 缺 `?iid=`）；
③**连带断裂 1 处**（#7/#25 头像上传后加载 404，C2-F2 路由遮蔽）。

### 1.2 闲置清单（后端有、app-shell 未消费；按功能域分组）

> 约定沿用 C2：employee-console / voice-panel / 业务台消费的算"在用"。下列为**完全无前端页面消费**的引擎端点。

| 功能域 | 端点 | 处置建议 |
|---|---|---|
| **死路由/退役** | GET `/api/employee/predictions`（E1 恒 500，实测复现）；GET `/api/employee/wallet`（固定返回退役结构） | 🗑 **删 predictions 路由**（handler 调不存在的方法，无人可用）；wallet 一并删（console dist 未引用） |
| **养育（历史功能）** | POST `/api/employee/nurture`、`/nurture-energy`、`/deltas` | 🗑 或封存：console dist 未引用，功能清单无对应项 |
| **运维面（脚本/人工）** | POST `/api/system/instances/{iid}/affairs/reset`、`/wakes/{id}/abort`、POST `/api/system/gateway/restart`、`/api/system/budget/series`、GET `/api/system/instances/{iid}/wechat-login/*`（3 条） | 保留（运维/接管流程），登记为"非页面面"；wechat-login console 未接，标注归属 |
| **系统面 CRUD（console 在用）** | `/api/system/instances` CRUD 其余、projects、event-types 写、skills reveal | 保留 |
| **声纹工具链（无页面）** | GET/POST/DELETE `/internal/voice/enroll`、`/internal/voice/speakers`×3、`/internal/voice/eval`×4、GET `/internal/voice/events` | enroll/speakers 保留（F-54 将接）；eval×4 无页面无功能清单项 → 🗑 候选（或降为脚本工具） |
| **进程间（不可砍）** | `/internal/voice/push_tts`、`push_event`、`/internal/message-broadcast`、`/internal/perception/trigger`、`/internal/voice/control` | 保留（worker/daemon→master）；broadcast 经 nginx 公网无额外鉴权（C2-F5）需在 C3 代理/网关契约解决 |
| **对外 OpenAI 面** | `/v1/chat/completions`、`/v1/models`、`/health` | 保留（外部消费面） |
| **console 独享** | `/api/employee/*` 其余 ≈50 条（memories/entities/wakes/vitals/budget/social/…） | 保留 |

**闲置结论**：真正该砍的是 **predictions（死）+ wallet（退役）** 两条铁案；nurture×3、voice eval×4 是灰区（无页面无功能清单项，按 Z"没有的功能不定开"原则建议砍或移脚本）；其余闲置均有明确消费者归属。

---

## §2 29 个前端问题 × 后端能力对照

判定口径：**[修前端]** = 后端能力已存在，改页面接线即可；**[双侧缺]** = 要立新端点/协议扩展；**[重构]** = 混杂/坏引用类，不涉及接口；**[壳侧]** = 涉及 Mac 壳 IPC 词表（C1 契约），不涉及引擎 HTTP。

### A 级 · 坏引用（7）

| 编号 | 判定 | 后端能力对照 / 修法 |
|---|---|---|
| B1 | [重构] | `voiceBoundInst`（541）已在前端持有正确数据，纯前端改读它 |
| B2 | [重构] | 死变量删除 |
| B3 | [重构] | 死代码删除 |
| B4 | [重构] | WS 上行协议 `tts_playback` 已有 seq 字段位（C2 §E），前端补 `curSeq` 赋值即可，无需引擎改动 |
| B5 | [壳侧] | 壳 IPC 词表只有 4 条命令，缺 mute 类命令（C1 §1-C01 词表实证）→ C1 契约补 `voice_mute/unmute` + 壳 `cloud_voice.rs` 实现；引擎侧不用动（服务端本就自行判回声/静默） |
| B6 | [重构] | 纯前端 id 引用修复 |
| B7 | [重构] | 前端改读 `selName`（已有全局） |

### B 级 · 契约冲突（6）

| 编号 | 判定 | 对照 |
|---|---|---|
| K1 | [重构]（契约对齐） | `v-st` 零消费 → 二选一：删契约声明，或壳补发。与后端无关 |
| K2 | [重构]（契约消费） | `api()` 帮助函数属前端结构改造；C2 清单本身已是事实（本文 §1 证明 21 端点全部真实存在） |
| K3 | [重构]（契约对齐） | 4s vs 3s 数值统一，壳侧/契约文件改 |
| K4 | [重构] | 页头注释漂移，改注释 |
| K5 | **[双侧缺→半]** | history 端点存在但 **hub 级无实例参数**（voice_ws_routes.py:285 实读）。归属不变量要求会话在实例上发生 → 引擎加 `?instance=` 过滤（§3-N3），前端带参 |
| K6 | **[修前端]** | 后端**已有**实例绑定形式：prefixed `/api/employee/{iid}/todos|schedules|sessions`（实测 bare 空 vs prefixed 小满有数据）。无需新端点，页面切 prefixed 形式即可 |

### C 级 · 混杂（8）

| 编号 | 判定 | 对照 |
|---|---|---|
| M1-M6、M8 | [重构] | 全局共享/DOM 互摸/双路径，不涉及接口 |
| M7 | [重构+契约] | 双源真相本身是前端收敛；其中 `dl_ac vs 代理注入头` 落到 **C3 代理契约**（module-map §4-C3：鉴权 owner=代理唯一）——是通道契约决策，非引擎端点 |

### D 级 · 占位未接线（9）

| 编号 | 判定 | 对照 |
|---|---|---|
| U1 | **[双侧缺]**（半） | 三态之二死 UI。分段机制服务端已有（`forward_min_chars=200`/`forward_pause_s`/`done_silence_s`，DEFAULT_SETTINGS 实读），但**下行协议无"收集中"事件类型**（15 种下行里无 silent/collect 类）→ 需引擎补事件（§3-N2）+ 前端补分支。旁人已拦态（`other_speaker`）协议已有，纯前端缺分支 → 该半 [修前端] |
| U2 | **[修前端]** | **关键核实**：实例级技能授予读写后端**全链路已有**——GET `/api/system/skills?iid=` 返回 `subscribed`（实测确认）+ POST `/api/system/skills/subscribe`（Body `{instance_id, skill, subscribed}`，写 app.yaml skills，system_routes.py:1971 带归属校验）。`/skills/toggle` 是**系统级**全局启停，不是实例开关——页面该接的是 subscribe。零后端工作量 |
| U3 | **[双侧缺]** | 事件类型注册表 CRUD 已有（系统级）；**实例订阅写端点不存在**（grep system_routes/employee_routes 零命中，subscriptions.yaml 无 API 面）→ §3-N1 |
| U4 | **[修前端]** | PUT `/api/app/voiceprint` 已存在（app_config_routes.py:216 实读），页面只差接开关 |
| U5 | **[双侧缺]** | 纠错对：GET 已有，**写端点不存在**（不属 config_center FIELDS、不属 DEFAULT_SETTINGS，感知 yaml 只能手改）→ §3-N4；记忆引擎区（recall_mode）：**[双侧缺]** → §3-N6 |
| U6 | **[修前端]** | PATCH `/api/employee/todos/{todo_id}` + POST + DELETE 全部已有（C2 §C）；页面补 change handler。注意必须切 prefixed 形式，否则写也落默认实例 |
| U7 | [重构] | 三步向导缩水属 UI 实现；接口面（POST instances + PUT persona + PUT secrets）已够用 |
| U8 | [重构] | 纯前端流程（confirm 后对新实例 startSession） |
| U9 | [重构] | title 注释漂移 |

**统计**：修前端/壳 17 · 双侧缺 3（U1 半、U3、U5）· 重构 9。

---

## §3 功能清单视角的接口需求

过一遍 `specs/mac-app-functions.md` 全部功能点，只列**功能需要但当前无任何端点提供**的项。先说被推翻/确认的三条背景候选：

- **「设置写 API」候选 → 大部分已存在，不必新立**。`PATCH /api/employee/config`（config_center.py）就是事实上的统一设置写 API：FIELDS 白名单 55 键、env/yaml 分路、secret 保护、readonly 拦截、`restart_required` 标注。已覆盖：**F-36 模型档案全字段**（model.name/provider/base_url/vision/summary/embeddings + LLM_API_KEY）、**F-37 飞书凭据**（messenger.app_id/FEISHU_APP_SECRET/feishu_domain）、**F-53 ASR 供应商凭据**（voice.stream_asr_provider/xfyun/doubao 全套）、perception.*、social.takeover.*、runtime 调参。**functions §6.1 #1 应改写为"扩展 config_center FIELDS 覆盖缺口"，而非新立 `PUT /console/settings/{module}`**。缺口（FIELDS 没有的键）见 N4/N5/N6。
- **「群房间」候选 → 设计已在** `specs/group-rooms.md` §3（6 端点 + 出口工具），本文照录为 N7，不重复设计。
- **「skills 授予写接口」候选 → 已存在**（POST `/api/system/skills/subscribe`，§2-U2 核实），页面技能启用开关只差接线。

### 3.1 需求清单（N1–N9，按优先级）

**N1 · 实例事件订阅写接口** ❌ 双侧缺 · P1 · 对应 F-34
- 现状：`/api/system/event-types` 只有注册表 CRUD；实例订阅关系（subscriptions/events 挂载）无任何 API 面。
- 提议：`PUT /api/system/instances/{iid}/event-subscriptions` Body `{items:[{type_id, subscribed}]}` → Out `{ok, subscriptions:[{type_id, subscribed}]}`；落点 instance `app.yaml`（与 skills 同法）。或低成本路线：给 config_center 加 `events.subscribed` FIELDS 键复用 PATCH config。语义：开关→触发即按该 type 的 wake_prompt 唤醒、allowed_tools 收窄；邮件类 type 未接入→读侧标 `available:false` 供置灰（诚实原则）。

**N2 · 语音"收集中"下行事件** ❌ 协议扩展 · P1 · 对应 F-11.1 三态之二 / SC03/SC04
- 现状：服务端已有静默期分段（forward_min_chars/pause）与先行投递，但 WS 下行 15 种事件里没有让前端点亮收集中卡的事件；`/internal/voice/history` 也记不到 pending 态。
- 提议：WS 下行新增 `{"type":"collecting","sent_n":N,"pending_n":M,"pending_chars":K}`（分段数变化即推）+ 收口时既有 `event_sent` 收束；前端三态卡（`#stCollect`）按它点亮，`stCDone` 按钮发既有关键词哨兵等价上行（复用 text 通道）。旁人态 `other_speaker` 已有，无需新增。

**N3 · 语音历史按实例过滤** ⚠️ 端点扩展 · P1 · 对应 K5 / C1 归属小结
- 现状：GET `/internal/voice/history` hub 级环形缓冲，无实例参数（voice_ws_routes.py:285 实读），切换实例展示同一份历史。
- 提议：GET `/internal/voice/history?instance={iid}` → 过滤该实例会话条目（hub 内按会话实例标记过滤）；无参保持现状兼容 voice-panel。同病同修：页面 loadHistory 带参。

**N4 · ASR 纠错对 / 热词写接口** ❌ 双侧缺 · P2 · 对应 F-53 / U5
- 现状：读有（GET `/api/app/corrections`），写无；`asr_text_corrections` 存感知 yaml（infrastructure/perception/config.py:184）、`stream_asr_hotword_id`（web_voice.py:449）均不在 config_center FIELDS，只能手改文件。
- 提议（二选一，推荐 a）：a) config_center 增 FIELDS：`perception.asr_text_corrections`（dict）+ `perception.asr_hotword_id`；b) 专端点 `PUT /api/app/corrections` Body `{pairs:[{wrong,right}]}`。生效语义：新 ASR 会话生效（与 voiceprint PUT 同口径，hint 明示）。

**N5 · 飞书订阅会话写接口（subscriptions.yaml）** ❌ 双侧缺 · P2 · 对应 F-37
- 现状：contacts CRUD/merge/block 已有；但「订阅会话 chips（粘贴 chat_id）」的 subscriptions.yaml per-instance 无 API 面（employee_console_routes.py:798 注释确认"每实例自管 subscriptions.yaml"，即无端点）。
- 提议：`GET/PUT /api/app/instances/{iid}/subscriptions` → Out/In `{chat_ids:[...]}`（或 `{chats:[{chat_id,label}]}`）；写后按既有订阅唤醒链生效，经 F-34 事件开关过滤。

**N6 · memory.recall_mode 键** ❌ 双侧缺 · P3 · 对应 F-56
- 现状：FTS5+向量双路 RRF 已实现但无模式键（functions E-24 确认），无端点。
- 提议：先引擎加 `memory.recall_mode: lexical|hybrid` 键（默认 lexical，Z 拍板）→ 再 config_center 加 FIELDS。UI 不先行（先引擎后 UI）。

**N7 · 群房间 6 端点** ❌ 双侧缺 · P1（排期在 v1.1 后）· 对应 F-10.1 群组操作 / F-10.2 建群 / F-12 / F-40~42
- 按 `specs/group-rooms.md` §3 照录：`POST /api/rooms`、`GET /api/rooms`、`GET /api/rooms/{id}/events?after_seq=`、`POST /api/rooms/{id}/messages`、`PUT /api/rooms/{id}/members`、`DELETE /api/rooms/{id}` + 进程内 consult/notify/notify_room。已有成文设计，不重设。

**N8 · 实例复制参数** ❌ 双侧缺（小） · P2 · 对应 F-10.1 复制
- 现状：POST `/api/system/instances` / `/api/employee/instances` 均只建空白实例（system_routes.py:1079 实读，无 copy 参数）；DELETE 已有（functions §6.1 #5 的"删除端点核实"**已结案：存在**）。
- 提议：POST `/api/system/instances` 增可选 Body `copy_from:{iid}`（拷 persona/skills/app.yaml，不拷数据目录）→ Out 增 `copied_from`。

**N9 · 工作区文档写接口** ❌ 双侧缺 · P1 · 对应 F-11.3「新建」/ U5 相邻
- 现状：docs 只有 GET 列表 + GET content（读侧 ✅，functions §6.1 #7 的"列表 API 待接线"**已过时，列表/读已上线**）；写无。
- 提议：`PUT /api/app/instances/{iid}/docs/content` Body `{name, content}`（≤200k，命名/白名单校验与 GET content 同口径防穿越）→ Out `{ok, name, size}`。只做新建/覆盖单层 .md/.txt，不做目录操作（不定开原则）。

### 3.2 已核实为「不缺接口」的功能点（免重复立项）

| 功能点 | 结论 |
|---|---|
| F-01 首启向导 | 接口链已有（POST instances + PUT persona + PUT secrets）；缺的是壳 /setup 页 UI |
| F-30 人设 | functions 状态「写 ⚠️」**过时**——PUT persona 已上线，页面已接 |
| F-31 技能启用 | 全链路已有（GET?iid+POST subscribe），纯前端接线（U2） |
| F-35 语音 | POST `/internal/voice/settings` 已有；注意归属：tts_voice=实例级（写回 app.yaml），ambient/attention/灵敏度=hub 级（voice_sense.yaml）——F-35 文案"音色/语速/attention 同接口"应标注归属差异，否则违反 §0 不变量 |
| F-36 模型档案 | functions 状态「写 ⚠️」**过时**——PATCH config 的 model.* FIELDS 已可写（prefixed 形式绑定正确实例） |
| F-37 联系人本体 | contacts CRUD/block/merge/DELETE 已有；仅订阅 chips 缺（N5） |
| F-38/F-57 洞察/健康 | 只读端点全有（budget/wakes/memories/entities/associations/chunks/health/metrics） |
| F-50 技能上传 | **半缺**：上传仅存在于业务 admin 子应用（`/api/admin/agent-defs/{id}/skills/upload`，business 面）；系统配置页所接的 `/api/system/*` 面无上传端点。functions 状态 ✅ 引用的是 admin 面——需拍板：系统面补 `POST /api/system/skills/upload`，或系统页直接跳 admin 面（P2 决策项） |
| F-51 事件注册 | CRUD 全有（系统级） |
| F-52 自启/主题 | 主题 ✅；自启=壳侧 autostart_set（词表已有，B5 同层），无引擎端点需求 |
| F-54 声纹 | 开关写已有（PUT voiceprint，待接线）；多人结构已有（speakers[] 多档）；**补录多人化**：enroll 端点 query 只有 `instance`，需加 `speaker_id/label` 参数（P3 小改） |
| 删除实例 | DELETE `/api/system/instances/{iid}` 存在（functions §6.1 #5 结案）——但注意 F5：单访问码=全权，二次确认即删的安全前提是壳层鉴权，C3 代理契约要背 |

---

## §4 契约现状总结

### ✅ 干净可直接消费（零改动）

`/api/app/instances/{id}/*` 全套读写（persona/meta/avatar/secrets/docs 读）——全页唯一显式带 id 的端点族，归属不变量模范；`/api/system/skills?iid=` + `subscribe`（F-31 全链路）；`/api/system/event-types` CRUD；`/internal/voice/settings|ws|message`（语音主链路）；`/api/employee/instances` + `instances/{id}/active`；`/api/app/voiceprint|corrections|metrics` 读侧；OpenAI 面。

### 🔧 要修（前端/壳接线，后端零工作量，共 12 项）

1. **K6/F1 归属修**（最高价值）：todos/schedules/sessions×2 全部切 prefixed `/api/employee/{selId}/...` 形式（实测 bare 落小张）；顺带 U6 待办勾选接 PATCH（同切 prefixed）。
2. U2 技能开关：GET 补 `?iid=` + toggle 改接 POST subscribe。
3. U4 声纹开关接 PUT voiceprint。
4. #2 创建回查：等后端补出参 id 或改按 path 回查。
5. B4/B6/B7/B1 前端坏引用；U8 切换后自动 startSession。
6. B5 + K1/K3：壳 IPC 词表补 mute、v-st 二选一、超时数值统一（C1 契约修订）。
7. K2：页面 fetch 收敛 `api()` 吃 C2 清单（结构改造，随混杂重构一起做）。

### 🏗 要建（新端点/协议，共 9 项需求）

P1：N2 收集中事件、N3 history?instance、N7 房间（设计已有）、N9 docs 写。
P2：N1 事件订阅写、N4 纠错/热词写（推荐并入 config_center FIELDS）、N5 subscriptions 写、N8 copy_from、F-50 技能上传系统面拍板。
P3：N6 recall_mode、F-54 enroll 多人化参数。
**统一设置写 API 不新立**——PATCH `/api/employee/config` 即是，走"扩 FIELDS"路线补 N4/N5/N6。

### 🗑 要砍 / 要修（后端侧）

**砍**：GET `/api/employee/predictions`（死路由 E1，**直接删，无任何消费方**）；GET `/api/employee/wallet`（退役固定返回）；灰区候选：nurture×3、voice eval×4（无页面无功能清单项，按"不定开"原则移脚本或删）。
**修**：E2 calendar 缺参 400 化（缺参不该 500）；E3 metrics charset bug（Prometheus 一直抓不到）；**C2-F2 路由遮蔽**（头像上传成功但页面加载 404，一设头像必现，改注册顺序或给实例资源换 `/api/app/instances/{id}/avatar/raw`）；C2-F3 冗余双入口收敛；C2-F5 鉴权面声明（单码全权 + broadcast 公网裸奔 → 落 C3 代理/网关契约）。

### 契约账本动作（收尾）

C2 需同步三处出参/参数修订：创建实例出参加 `instance_id`；skills GET 标注 `?iid=` 必带；history 标注 hub 级（修订后加 `?instance=`）。functions §6.1 待接线清单按本文 §3.2 结案 3 条（#1 改写、#5 删除已核实、#7 文档列表已上线只剩写）。
