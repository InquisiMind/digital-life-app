# C1 · app-shell 页面组件清单与问题清单（只读审计）

> 审计对象：`interfaces/web/app-shell/index.html`（实际 1258 行，单文件 HTML+CSS+JS）
> 审计日期：2026-11-04 · 只读，不改代码
> 契约背景：`specs/mac-app-module-map.md` §4（C1 页面↔壳 IPC：shell-ctl/shell-ack/v-ev/v-st；C2 页面↔引擎 API：端点清单 + `api()` 帮助函数）
> 归属不变量：`specs/mac-app-functions.md` §0「资产在系统定义，能力在实例挂载，关系在会话发生；每个配置项必须能答出属于哪个实体」

---

## §1 组件表

按 DOM 结构 + JS 代码块划分，共 **22 个组件**。行号均为 index.html 实测行号。
「端点」列已逐一与引擎路由表核对（`application/api/employee_console_routes.py`、`application/api/app_config_routes.py`、`application/api/system_routes.py`、`application/api/voice_ws_routes.py`），**页面调用的 22 个唯一端点全部存在、方法匹配**（模块地图教训 13 的 docs/active 两端点已补齐）。

| # | 组件 | DOM 锚点(id) | JS 函数/符号 | 依赖接口(fetch/WS) | 依赖壳事件 | 归属实体 | 问题标注 |
|---|---|---|---|---|---|---|---|
| C01 | 页面↔壳桥 shellCall | —（纯事件） | `shellCall`(1070) `bridgeWarm`(1057) 桥探针(1058-1068) | — | emit `shell-ctl` / listen `shell-ack` / listen `v-ev`(1051)；命令词表：`autostart_status`/`autostart_set`/`voice_start`/`voice_stop` | 应用/壳 | **契约冲突 K1**：C1 清单中的 `v-st` 事件页面从未监听（grep 0 处）；shellCall 超时 4000ms vs 契约探针「3 秒内收 ack」（K3） |
| C02 | fetch wrapper（访问码注入+诊断埋点） | — | `window.fetch` 猴子补丁(551-561) `AC`/`URL_AC`/`_origFetch`(547-550) | 诊断端点 `/js_err` `/js_rej` `/js_fetch(_ok/_err)`（nginx 日志，不在 C2 清单） | — | 应用 | **契约冲突 K2**：C2 规划「fetch 全走 api() 帮助函数吃清单」，现为 25 处裸 fetch + 猴子补丁；X-Access-Code 头页面注入 + 代理注入双写（模块地图教训 7 的 owner 冲突点仍在） |
| C03 | 主题三态/应用偏好 | `#sysOverlay` 内 `input[name=th3]`(438) | 主题监听(685-691) 启动恢复(692-694)；localStorage `dl_theme` | — | — | 系统（应用偏好）✓ | 脆弱耦合：以 radio 的 `nextElementSibling.textContent` 当值（686） |
| C04 | 侧栏实例列表 | `#side` `#instList` `#btnSys`(283-298) | `loadInstances`(576) `renderInstances`(590) `switchInstance`(607) `myInstances`/`addMy`(1169-1170) `avColor`/`AV_GRADS`(569-575) | GET `/api/employee/instances`(578)；GET `/internal/voice/settings`(582, 读 default_instance) | — | 实例（导航）✓ | **混杂 M1**：renderInstances 读语音全局 `running`(598,605)、switchInstance 写 `ws`/`setStatus`/`loadHistory`(611-614)；**坏引用 B1**：`ws._inst`(614) 属性从未被赋值 →「语音绑定中」永远显示 selId 的名字而非实际绑定实例；双源真相 M7：`dl_my` localStorage 收编 vs 云端 current |
| C05 | 新增实例向导 | `#btnNew` `#newInstForm` `#newName` `#newPersona` `#newKey` `#newCancel` `#newOk`(288-295) | newOk handler(619-643) | POST `/api/employee/instances`(626)；PUT `.../persona`(634)；PUT `.../secrets`(635)；GET `/api/employee/instances` 回查(631) | — | 实例 ✓（人设/Key→实例） | 回查新实例靠 `display_name===name` 匹配（632）→ 重名歧义；创建响应体疑似未带 id 才需回查（C2 应把创建出参写进清单） |
| C06 | 会话头 + ⋯菜单 | `#cAv` `#cName` `#cSt` `#btnDrawer` `#btnDots` `#hdrMenu` `#mCfg` `#mDrawer`(301-315) | ⋯菜单 handler(1163-1166) | — | — | 实例表现 + 会话（两层实体） | **混杂 M6**：`#cSt` 一个元素承载两类实体状态——实例在线态（侧栏/配置抽屉写）与语音连接态（生命周期写）；CSS `#hdrMenu` 双重定义冲突（79 行 vs 409 行，后者生效）（M5） |
| C07 | tabs（对话/待办/日程/文档） | `.tab[data-tab]`(316-321) `.pane[data-pane]`(324-326) | tab click handler(698-708) | —（分发到 C08-C10） | — | 实例数据 | **契约冲突 K4**：头注释(5-6)称「文档tab→待引擎能力」，实际 docs tab 已接线 loadDocs（注释/实现漂移） |
| C08 | 待办面板 | `.pane[data-pane=todo]` | `loadTodos`(709-725) | GET `/api/employee/todos`(712) | — | 实例数据（assignee=me）**归属不明 K6**：请求不带实例参数，靠引擎侧"当前实例"解析（employee_console_routes.py:1128-1130），页面选中实例与引擎当前实例无同步机制 | 只读：checkbox 渲染了但无 change handler（勾选不落库，占位） |
| C09 | 日程面板 | `.pane[data-pane=sched]` | `loadSched`(726-740) | GET `/api/employee/schedules`(729) | — | 实例数据，同 K6 归属不明 | **错误吞没**：catch 分支文案是「暂无日程」(739) 而非「加载失败」→ 网络错误伪装成空态 |
| C10 | 文档面板 | `.pane[data-pane=docs]` | `loadDocs`(741-766) | GET `.../instances/{selId}/docs`(744)；GET `.../docs/content?name=`(753) | — | 实例数据（工作区）✓ **全页唯一带实例参数的 tab** | 无 |
| C11 | 消息气泡（用户/代理/系统/分隔） | 动态建（`#msgs` 容器 697） | `clearEmpty`(871) `addUserMsg`(872) `addAgentMsg`(877) `addSysLine`(882) `addHistSep`(883) | — | — | 会话 ✓ | **坏引用 B7**：`addAgentMsg`(879) 与 `setTyping`(914) 硬编码「小满」→ 多实例下代理气泡名字错误 |
| C12 | 语音草稿/回复渲染 | 动态建 | `ensureDraft`(887) `renderDraft`(894) `dropDraft`(895) `settleDraft`(896) `markDraftBlocked`(904) `setTyping`(912) `ensureReply`(919) `replyAddSeg`(920) `replySetText`(921) `closeReply`(922)；全局 `draft`/`typingEl`/`curReply`(886-918) | — | 经 C17 分派驱动 | 会话 ✓ | **混杂 M2 核心**：`draft/typingEl/curReply` 被 dispatchVoiceEvent 直读直写、被 endSession(1110) 直调 |
| C13 | 三态转写条 | `#stripZone` `#stListen`(`#stLText1`/`#stLText2`) `#stCollect`(`#stCMeta`/`#stCDone`/`#stCBody`) `#stBlk`(`#stBlkTx`)(328-348) | 聆听态写(997-999) 旁人态写(1027-1029) | — | `v-ev` 驱动 | 会话 ✓ | **占位未接线 U1（最重）**：收集中态整块死 UI——`#stCollect/#stCMeta/#stCDone/#stCBody` 零 JS 引用、dispatchVoiceEvent 无 silent/collect 分支（995 注释自认「服务端有 silent 事件时再点亮」）、「说好了，收口」按钮无 handler；**坏引用 B6**：`#stLText1`(331) id 从未被 `$()` 引用，998 行用 querySelector 硬编码「已发 0 段」→ SC02 计数冻结为 0 |
| C14 | 输入行（麦克风/静音/文本/发送） | `#micBtn` `#micIcon` `#muteBtn` `#textIn` `#sendBtn`(350-357) | `sendText`(1133) mic handler(1114-1125) `setMicMuted`(1126) | POST `/internal/voice/message`(1140) | — | 会话 ✓ | **坏引用 B5**：静音在壳模式下是死按钮——`setMicMuted` 只改本地 `mediaStream` track(1127)，TAURI 模式 mediaStream 为 null 且 shellCall 词表无 mute 命令 → UI 变色无实效；**U8**：语音绑别实例时 confirm 后只 `endSession(true)` 不自动 startSession(1122) →「切换」需二次点击麦克风；`confirm()` 在 WKWebView 的可用性未验证（风险） |
| C15 | 语音采集（AudioWorklet PCM 上行） | — | `WORKLET_CODE`(925-930) `startCapture`(932) `stopCapture`(941)；`mediaStream/audioCtx/workletNode`(931) | WS 二进制帧（网页模式） | — | 应用/壳（网页模式专用） | **混杂 M8**：`if(TAURI_MODE)` 双路径 if/else 散布于 C01/C14/C15/C17/C20 五个组件（模块地图根因 2 的实例）；`mediaStream` 被 setMicMuted 跨组件读(1127) |
| C16 | TTS 播放队列（纪元防串音） | — | `ensureTts`(950) `reportPlay`(952) `reportEnd`(953) `stopAllAudio`(954) `enqueueAudio`(955) `schedulePlay`(960) `playNext`(963)；`ttsCtx/audioQueue/currentSource/audioEpoch/endTimer/curSeq/sched`(949,959) `ttsFrames`(951) | —（消费 WS ArrayBuffer） | — | 会话 ✓ | **坏引用 B4**：`curSeq` 仅声明(949)从不赋值 → `stop_tts` 分支(1024) 的 `tts_interrupted_at_seq` 上行协议永远发不出（死协议路径）；`ttsFrames` 被分派跨组件重置(992) |
| C17 | 语音会话生命周期 + 事件分派 | — | `dispatchVoiceEvent`(989-1034，15 分支巨型 switch) `connectWS`(1036) `startSession`(1083) `endSession`(1098) `scheduleReconn`(983) `setStatus`(979) `setMic`(980) `setAgentSt`(982)；`ws/running/wantSession/micMuted/reconnN/reconnT`(978) `voiceBoundInst/voiceBoundName`(541) | WS `/internal/voice/ws?instance={selId}`(1038) | 收 `v-ev`；发 `voice_start`(1087)/`voice_stop`(1104) | 会话 ✓ | **混杂核心 M2**：单函数直改 7 个组件的 DOM/全局（draft/stBlk/stListen/turns/cSt/muteBtn/textIn/sendBtn）；**坏引用 B2**：`voiceBoundName` 赋值(1089)后零读取（死变量）；TAURI 模式壳断连无页面感知事件（v-ev 无连接态类型，未接线） |
| C18 | 执行过程抽屉 | `#drawer` `#turns` `#drawerClose` `#btnDrawer`(307-309, 400-405) | `pollDetail`(794) `drawerAdd`(848) `drawerLive`(787) `turnInput`(854) `turnStep`(859) `turnOut`(865)；`detailTimer`(786) `curTurn`(853) | GET `/api/employee/sessions?limit=8`(797)；GET `/api/employee/sessions/{sid}/full`(804) | — | **归属不明 K5**：sessions 是 employee 级全局最新会话、不带实例参数 → 抽屉内容不随选中实例切换，违反「会话在实例上发生」的归属不变量 | **坏引用 B3**：`drawerLive`(787) 定义后零调用（死代码）；`curTurn/turnInput/turnStep/turnOut` 被分派(1000,1016,1017)与 sendText(1137) 跨组件调用；只渲染 `items[0]` 最新会话；8s setInterval 常驻(845) |
| C19 | 实例配置抽屉 | `#cfgDrawer` `#cfgClose` `#cfgActive` `#cfgName` `#cfgAvImg` `#cfgAvFile` `#cfgPersona` `#cfgMsg` `#cfgSave` `#cfgSkills` `#cfgEvents`(360-397) | `openCfg`(1196) `loadCfgSkills`(1214) `loadCfgEvents`(1222) cfgSave handler(1233) cfgActive handler(773)；`cfgDrawer`(1194) `avatarFile`(1230) | GET/PUT `.../{selId}/persona`(1209/1239)；PUT `.../{selId}/meta`(1237)；POST `.../{selId}/avatar`(1242)；GET avatar 走 img.src(1206)；PUT `.../secrets`（经 saveKeyFor，1178）；POST `/api/employee/instances/{selId}/active`(777)；GET `/api/system/skills`(1216)；GET `/api/system/event-types`(1224) | — | 实例 ✓（persona=人、meta/avatar=表现、secrets=模型档案、配置落 apps/{id}——页内 cfgfoot 自证 395） | **混杂 M4**：`#cfgClose` 监听器注册 3 次（770、771、1195 完全重复）；**混杂 M3**：与执行抽屉互斥靠互相摸对方 DOM（842-843 读 cfgDrawer、1199-1200 读 drawer）；**占位未接线 U2/U3**：「技能启用」「事件订阅」区只列系统目录、无实例级开关（引擎已有 `/api/system/skills/toggle`、`/skills/subscribe` 路由未接）→ 标题承诺的挂载关系不可编辑；**归属歧义**：`cfgActive` 把进程运行态（在线/已拉起，1205 注释）当实例配置项展示，「启用实例」文案与「未拉起视为未启用」逻辑混用配置态/运行态 |
| C20 | 系统设置浮层 | `#sysOverlay` `#sysClose` `#sysStats` `#vpSw` `#vpList` `#corrList` `#autoSw`(420-446) | btnSys handler(644-673) autoSw handler(676-684) | GET `/api/app/voiceprint`(649)；GET `/api/app/corrections`(650)；GET `/api/app/metrics`(651) | `autostart_status`(670,1059) `autostart_set`(679) | 系统 ✓（声纹库=人档/系统级，符合 §0；纠错对=**归属答不出**：页面放系统浮层、路径 /api/app/，属系统还是实例无声明——C2 应标注） | **占位未接线 U4**：`#vpSw` 只回显 enabled，未接 PUT `/api/app/voiceprint`（引擎已有写路由 app_config_routes.py:216）；**U5**：ASR 纠错对标注「编辑随下一批」、记忆引擎区纯占位文案；**瑕疵**：sysStats 先写「健康数据加载失败」再被 metrics 覆盖(652-655)，文案与实际内容（实例数/内存）不符；`#btnSys` title(297) 称「窗口随设置写 API 上线」与浮层实际可用矛盾（注释漂移） |
| C21 | 首启向导 | `#welcome` `#wKey` `#wUse` `#wNew`(447-457) | `finishWelcome`(1174) `saveKeyFor`(1175) wUse/wNew handler(1185-1191) | PUT `.../instances/{id}/secrets`(1178) | — | 实例初始化 + 应用状态（`dl_welcomed` 存壳本地 localStorage 而非云端，双源 M7） | **U7**：F-01 规格为 420×660 三步向导（specs/mac-app-functions.md §1），实现缩水为单卡两按钮（规格漂移）；`wUse` 依赖 `instances` 已加载，loadInstances 未返回时 `xm` 为 undefined 只 finishWelcome（异步竞态，静默跳过收编） |
| C22 | 全局工具 | — | `toast`(563) `esc`(542) `hhmm`(543) 错误回传埋点(538-539) | `/js_err` `/js_rej` | — | 应用 | toast appendChild 到 `$("main")`(565)（对会话布局节点的位置耦合） |

### 归属检查小结（§0 不变量）

- **能答出归属**：实例配置抽屉（C19 全部端点带 {id}）、文档（C10）、声纹库（C20，系统级）、主题/自启（C03/C20，系统级）。
- **答不出/答错**：待办/日程（C08/C09，不带实例参数，语义悬在页面选中与引擎当前之间）；执行过程抽屉（C18，全局最新会话）；ASR 纠错对（C20，无归属声明）；语音历史（`/internal/voice/history` 为 hub 级全局环形缓冲，voice_ws_routes.py:286-293，页面切换实例后展示的仍是同一份全局历史，K5）。

---

## §2 全局符号清单 + 共享矩阵

顶层声明（`<script>` 535-1256 内，grep 实测；多声明符 let 按成员拆列）。**共 72 个符号，其中 19 个被 ≥2 个组件共享**。

| 符号 | 行 | 类型 | 共享组件数 | 使用组件 |
|---|---|---|---|---|
| `$` | 540 | const fn | 22 | 全部 |
| `esc` | 542 | const fn | 6 | C04/C05/C08/C09/C10/C19/C20 |
| `hhmm` | 543 | const fn | 2 | C11/C12/C18 |
| `voiceBoundInst` | 541 | let | 2 | C17(写) / C14 mic handler(读) |
| `voiceBoundName` | 541 | let | **0（死变量 B2）** | 仅写(1089) |
| `IS_TAURI` | 544 | const | 1 | 基础层 |
| `TAURI_MODE` | 545 | const | 5 | C01/C02/C15/C17/C20 |
| `URL_AC`/`AC`/`_origFetch` | 547-550 | const | 1 | C02 |
| `toast` | 563 | fn | 4 | C04/C10/C19/C20 |
| `instances` | 568 | let | **6** | C04/C05/C14/C17/C19/C21（全文 34 处引用） |
| `selId` | 568 | let | **7** | C04/C07/C08*/C10/C14/C17/C19（28 处引用；*C08 经由 loadTodos 无参——恰是 K6） |
| `selName` | 568 | let | 3 | C04/C17/C19（可能过期：openCfg 直读 1203） |
| `AV_GRADS`/`avColor` | 569/574 | const | 1 | C04 |
| `loadInstances` | 576 | fn | 3 | C04/C19(1248)/boot(1254) |
| `renderInstances` | 590 | fn | 3 | C04/C19(781)/C17(1111) |
| `switchInstance` | 607 | fn | 2 | C04/C21(1187) |
| `msgsEl` | 697 | const | 4 | C07/C11/C12/C04(611)（20 处引用） |
| `loadTodos`/`loadSched`/`loadDocs` | 709/726/741 | fn | 1 | C07 |
| `detailTimer` | 786 | let | 1 | C18 |
| `drawerLive` | 787 | fn | **0（死代码 B3）** | 无调用 |
| `pollDetail`/`drawerAdd` | 794/848 | fn | 1-2 | C18 |
| `curTurn` | 853 | let | 3 | C18(写)/C17 分派(1009,1018)/C14(1137) |
| `turnInput`/`turnStep`/`turnOut` | 854/859/865 | fn | 3 | C18(定义)/C17(1000,1016,1017)/C14(1137) |
| `draft` | 886 | let | 3 | C12/C17(997-1010)/C17 endSession(1110) |
| `typingEl` | 911 | let | 3 | C12/C17/C14 |
| `curReply` | 918 | let | 2 | C12/C17 |
| `WORKLET_CODE` | 925 | const | 1 | C15 |
| `mediaStream` | 931 | let | 2 | C15/C14 setMicMuted(1127) |
| `audioCtx`/`workletNode` | 931 | let | 1 | C15 |
| `ttsCtx`…`curSeq`,`sched` | 949/959 | let ×8 | 2（经 stopAllAudio/ensureTts） | C16/C17(1093,1025,1108)；`curSeq` 死(B4) |
| `ttsFrames` | 951 | let | 2 | C16/C17(992 重置) |
| `ws` | 978 | let | 3 | C17/C04(614，B1 坏引用)/C15(938) |
| `running` | 978 | let | **5** | C17/C04(598,605,614)/C15(938)/C14(1115,1130,1135)/C19(782)（13 处引用） |
| `wantSession`/`reconnN`/`reconnT` | 978 | let | 1 | C17 |
| `micMuted` | 978 | let | 2 | C17/C14 |
| `setStatus` | 979 | fn | 4 | C17/C04(605,614)/C19(782)/C16(经 setAgentSt) |
| `setMic`/`setAgentSt`/`scheduleReconn` | 980-983 | fn | 1-2 | C17/C16 |
| `dispatchVoiceEvent` | 989 | fn | 2 | C17(WS onmessage)/C01(v-ev) |
| `connectWS` | 1036 | fn | 1 | C17 |
| `bridgeWarm` | 1057 | let | 1 | C01 |
| `shellCall` | 1070 | fn | 3 | C01/C17(1087,1104)/C20(670,679,1059) |
| `startSession`/`endSession` | 1083/1098 | fn | 1 | C14 mic handler |
| `setMicMuted` | 1126 | fn | 2 | C14/C17(994,1102) |
| `sendText` | 1133 | fn | 1 | C14 |
| `loadHistory` | 1149 | fn | 2 | C04 switchInstance(612)/boot(1255) |
| `myInstances`/`addMy` | 1169/1170 | fn | 3 | C04(585,592)/C05(636)/C21(1187) |
| `welcomeEl`/`finishWelcome`/`saveKeyFor` | 1173-1175 | const/fn | 1 | C21 |
| `cfgDrawer` | 1194 | const | 2 | C19/C18 互斥(842-843) |
| `openCfg`/`loadCfgSkills`/`loadCfgEvents` | 1196-1222 | fn | 1 | C19/C06(1165 openCfg) |
| `avatarFile` | 1230 | let | 1 | C19 |

**共享矩阵证据（混杂判定）**：19/72 符号跨组件共享，占 26%。共享密度最高的三个符号 `instances`(34 处引用)、`selId`(28 处)、`msgsEl`(20 处) 横跨导航/会话/配置/生命周期四个域——任何一处改动的影响面无法局部推断。

---

## §3 组件间通信方式统计

四种通道在单文件内的使用量（grep 实测）：

| 通道 | 用量 | 说明 |
|---|---|---|
| **① 全局变量直读/写** | **19 个共享符号、约 190 处引用**（selId 28 + instances 34 + running 13 + msgsEl 20 + ws 12 + draft 10 + curReply 6 + curTurn 5 + cfgDrawer 5 + wantSession 5 + selName 7 + detailTimer 4 + micMuted 4 + reconnN/T 7 + voiceBoundInst 3 + ttsFrames 3 + mediaStream 3 + avatarFile 3 + …） | **主导通道**。dispatchVoiceEvent 一个函数直改 7 个组件的状态（M2） |
| **② DOM 直接改（跨组件摸对方 DOM）** | `$()` 116 处 + `querySelector` 28 处 + `createElement` 22 处 = **166 处 DOM 操作点**；其中明确的跨组件 DOM 写：分派→`#cSt/#muteBtn/#textIn/#sendBtn/#stBlk/#stListen/#turns`（993,998,999,1011,1028,1041）、侧栏→`#cSt`（605,614）、配置抽屉→`#cSt`（782）、执行抽屉↔配置抽屉互斥 classList 互摸（842-843, 1199-1200） | 无任何组件封装层，全部裸摸 |
| **③ 事件桥（壳）** | `shellCall` 调用 5 处（670,679,1059,1087,1104）+ emit `shell-ctl` 1 + listen `shell-ack` 1 + listen `v-ev` 1 + WS `/internal/voice/ws` 1 = **9 处**；命令词表仅 4 条（autostart_status/autostart_set/voice_start/voice_stop） | 收敛最好的一层；但契约中的 `v-st` 0 处（K1），旧 invoke 通道仅存注释（1069） |
| **④ fetch（引擎 HTTP）** | **25 处调用 / 22 个唯一端点**（instances×3、persona×2[634,1239]、secrets×2[635,1178]、docs×2、其余×1）+ WS×1 + 诊断埋点×5（/js_err 等）+ img.src avatar 1 处；全部经 C02 猴子补丁注入 X-Access-Code | 端点全部与引擎路由核实匹配；但未按 C2 规划走 `api()` 清单函数（K2） |

另有一条**未入册通道**：localStorage（`dl_ac`/`dl_theme`/`dl_my`/`dl_welcomed`，10 处读写）——页面内部状态持久化 + 与壳的 ?ac= 交接，未出现在任何契约清单中。

**量化结论**：混杂度 = ①190 处全局共享 + ②166 处裸 DOM（含约 15 处跨组件互摸）≫ ③9 处事件桥 + ④25 处 fetch。组件边界靠「代码注释分节（/* ═══ ═══ */）」而非任何结构约束维持，属模块地图根因 2「app-shell = 结构+样式+逻辑+业务单文件」的实证。

---

## §4 问题汇总（按严重度排序：坏引用 > 契约冲突 > 混杂 > 占位未接线）

### A 级 · 坏引用（7 项，引用不存在的属性/变量/函数/能力）

| 编号 | 问题 | 行号佐证 |
|---|---|---|
| **B1** | `ws._inst` 属性全文从未赋值，`switchInstance` 里 `(ws&&ws._inst\|\|selId)` 恒等于 selId → 「语音绑定中：X」永远显示当前选中实例而非实际语音绑定实例；正确数据源是已有全局 `voiceBoundInst`（1089 已写） | 614 |
| **B2** | `voiceBoundName` 只写不读（死变量），与 voiceBoundInst 同行声明却从未参与任何逻辑 | 541, 1089 |
| **B3** | `drawerLive(kind,text)` 函数定义后零调用（死代码，疑似被 turnInput/pollDetail 取代后遗留） | 787 |
| **B4** | `curSeq` 永不被赋值（恒 null）→ `stop_tts` 分支里 `tts_interrupted_at_seq` 上行消息永不可达（打断序列号协议断线，打断恢复全靠服务端推断） | 949, 1023-1025 |
| **B5** | 壳模式（TAURI）下静音按钮是死按钮：`setMicMuted` 只 `mediaStream.getAudioTracks()`（壳模式恒 null），shellCall 词表无 mute 类命令 → 用户看到按钮变红但语音照常上行 | 1126-1129, 1070-1082 |
| **B6** | `#stLText1` id（331）从未被 `$()` 引用；998 行以 `querySelector(".st")` 改文案且硬编码「已发 0 段」→ SC02 的分段计数冻结为 0，与三态条文案自相矛盾 | 331, 997-999 |
| **B7** | 代理气泡/typing 指示硬编码「小满」（879, 914）→ 选中其它实例时气泡署名错误（归属坏引用：会话头是实例 N，气泡永远是实例「小满」） | 879, 914 |

### B 级 · 契约冲突（6 项）

| 编号 | 问题 | 佐证 |
|---|---|---|
| **K1** | C1 契约事件 `v-st` 页面零监听（grep 0 处）→ C1 四事件中壳→页面下行只有 v-ev 被消费；要么删契约要么补接线，当前为「契约声明与实现不对账」 | index.html 全文 vs specs/mac-app-module-map.md:68 |
| **K2** | C2 规划「页面 fetch 全走 api() 帮助函数吃端点清单」——实现为 25 处裸 fetch + window.fetch 猴子补丁；端点知识仍硬编码散布在 14 个函数里，无清单消费 | specs/mac-app-module-map.md:69,80 vs index.html 25 处 fetch |
| **K3** | shellCall 超时 4000ms，契约探针标准「3 秒内收 ack」——数值不对齐（探针按 3s 判绿、页面按 4s 放弃，边界行为不一致） | 1080 vs module-map:68 |
| **K4** | 页头范围声明「文档tab/设置窗→待引擎能力」（5-6 行）与实现矛盾：docs tab 已接线（741-766）、系统设置浮层已实现（420-446）——文档即契约，声明漂移 | 5-6 vs 316-326, 420-446 |
| **K5** | `/internal/voice/history` 为 hub 级全局环形缓冲（引擎注释「跨会话存活」，voice_ws_routes.py:286-293），页面 loadHistory 不带实例参数且在 selId 确定前并发调用（1255 行 boot 与 576 行 loadInstances 竞态）→ 展示的「历史」与选中实例无绑定；C2 清单若不标注该端点为 hub 级，即归属违约 | 1149-1160, 1254-1255 |
| **K6** | `/api/employee/todos`、`/api/employee/schedules` 请求不带实例参数（712, 729），引擎按「当前实例 assignee=me」解析（employee_console_routes.py:1128-1130）；页面选中实例与引擎「当前实例」之间无同步机制 → 待办/日程归属语义悬空 | 712, 729 vs employee_console_routes.py:1128 |

### C 级 · 混杂（7 项）

| 编号 | 问题 | 佐证 |
|---|---|---|
| **M1** | 19/72 顶层符号跨 ≥2 组件共享（详 §2 矩阵）；`selId/instances/running/msgsEl` 四个符号横跨 4+ 组件 | §2 |
| **M2** | `dispatchVoiceEvent` 989-1034 单函数 15 分支，直改 7 个组件的 DOM 与全局（draft/stBlk/stListen/turns/cSt/muteBtn/textIn/sendBtn）——分派器是全页耦合枢纽 | 989-1034 |
| **M3** | 两个抽屉互斥靠互相摸对方 DOM：btnDrawer handler 读 `cfgDrawer`（842-843），openCfg 读 `$("drawer")`（1199-1200）——双向耦合、无互斥管理者 | 839-847, 1196-1201 |
| **M4** | `#cfgClose` 监听器注册 3 次（770、771 两行逐字重复 + 1195 再注册）——复制粘贴痕迹 | 769-771, 1195 |
| **M5** | CSS 重复/冲突定义 3 组：`body.tauri .sideTop`（50 与 73）、`#hdrMenu`（79 的 top:44px vs 409 的 top:40px，后者生效）、`.agentRow`（78 的 padding-top:14px vs 121 的 padding:10px 14px 6px 覆盖）；且样式散布 3 个 `<style>` 块（14/408/460） | 50,73,78-79,121,408-419,460-533 |
| **M6** | `#cSt` 单元素承载实例在线态与语音连接态两个实体的状态，被侧栏/配置抽屉/生命周期三方写 →「在线 · 点麦克风开始」与「连接断开，重试中」互相覆盖 | 605, 614, 782, 979-992 |
| **M7** | 双源真相 4 处：`dl_my`（本地收编名单）vs 云端 instances/current；`dl_welcomed`（本地）vs 云端实例已存在；`dl_ac`（壳 ?ac= → 本地）vs 代理注入头；`selName`（全局缓存）vs instances 最新 display_name | 548-549, 585, 1169-1174, 1203 |
| **M8** | `if(TAURI_MODE)` 云/本地双路径散布 5 个组件（桥/采集/输入/生命周期/设置）——模块地图根因 3「环境差异藏在运行时行为里」的页面侧实证 | 669,677,1050,1058,1072,1085,1103 |

### D 级 · 占位未接线（9 项）

| 编号 | 问题 | 佐证 |
|---|---|---|
| **U1** | **收集中三态整块死 UI**：`#stCollect/#stCMeta/#stCDone/#stCBody`（334-342）零 JS 引用；dispatchVoiceEvent 无 silent/collect 事件分支（995 注释自认「演示默认关」）；「说好了，收口」按钮无 handler。F-11.1 规格的三态之二不可达 | 334-342, 995, 989-1034 |
| **U2** | 配置抽屉「技能启用」区只列 `/api/system/skills` 目录（无实例级开关/勾选）；引擎已有 `/api/system/skills/toggle`、`/skills/subscribe` 路由未接 → 标题承诺的「启用」不可操作 | 391-392, 1214-1221 vs system_routes.py 路由表 |
| **U3** | 「事件订阅」区同 U2：只列 `/api/system/event-types`，无订阅关系编辑 | 393-394, 1222-1229 |
| **U4** | `#vpSw` 声纹开关只回显 GET 结果，未接 PUT `/api/app/voiceprint`（引擎写路由已存在 app_config_routes.py:216）→ 开关拨动无落盘 | 429, 656 vs app_config_routes.py:216 |
| **U5** | ASR 纠错对标注「编辑随下一批」纯展示（433）；记忆引擎区整块占位文案（442-443） | 433, 442-443 |
| **U6** | 待办 checkbox 渲染了但无 change handler → 勾选纯视觉，不落库 | 721 |
| **U7** | F-01 首启向导规格（420×660、三步：名字头像/人设/Key、步骤条）缩水为单卡两按钮 + 一个 Key 输入框 | 447-457 vs mac-app-functions §1 |
| **U8** | 语音绑定切换：confirm 确认后只 `endSession(true)`，不自动对新实例 startSession → 「确定切换」实际是「确定停掉」，需二次点击麦克风才在新实例上开 | 1114-1125 |
| **U9** | `#btnSys` title「窗口随设置写 API 上线（下一版本）」与浮层实际可打开矛盾（注释漂移，误导后续维护者以为按钮未实现） | 297, 644-673 |

### 备注（正向确认）

- 页面调用的 **22 个唯一端点全部与引擎路由核实匹配**（含方法）：模块地图教训 13 记载的 `docs`、`active` 坏端点已修复（app_config_routes.py:212-213、employee_console_routes.py:1479）。
- `esc()` 转义覆盖 user 内容注入面（sidebar/todos/sched/docs/cfg/sys 全走 esc），innerHTML 注入风险受控。
- C1 通道本体（shell-ctl/shell-ack req-id 关联 + 4s 超时兜底 + ?bridge_probe 自检徽标 1058-1068）实现质量良好，是四通道中唯一有自检探针的。

---

## 附 · 文件与范围

- 审计文件：`interfaces/web/app-shell/index.html`（1258 行）
- 引擎路由核对：`application/api/{employee_console_routes,app_config_routes,system_routes,voice_ws_routes}.py`
- 契约背景：`specs/mac-app-module-map.md` §4、`specs/mac-app-functions.md` §0/§1
- 本文件为只读审计产物，未改动任何代码。
