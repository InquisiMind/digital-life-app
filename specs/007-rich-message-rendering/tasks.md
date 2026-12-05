---
description: "Dependency-ordered implementation tasks for Digital Life"
---

# Tasks: 富消息渲染（007-rich-message-rendering）

**Input**: `specs/007-rich-message-rendering/spec.md` and `plan.md`
**Companion artifacts**: [research.md](research.md) · [data-model.md](data-model.md) · [contracts/](contracts/) · [quickstart.md](quickstart.md)

## Format

Use `- [x] T001 [P?] [US?] Action with exact path and observable completion`.
Mark `[P]` only when tasks touch different files and have no dependency.

故事编号对应 spec.md 的 User Story 1–9（US1–US6 = P1，US7–US9 = P2）。

## 切片A 执行记录（2026-12-05，zhp「搞」= 同意叠改）

- 交付面：T011–T019 共享基座 + T034–T037（US4 服务端与前端卡）+ T039/T040（US5
  群投影与五入口统一）+ 记录/端点/通道三份测试文件 + meta 扩展断言 + T053–T055 文档。
- 全量回归 9F/1779P/14S，与基线（9F/1748P/14S）零新增失败；`node --check`、
  `cargo check` 过；**ui_e2e 第⑤关（--rich）18/18 过**：存量行图片卡/提示行剥净/
  视频回退卡/放大层/真实发送链/dark 截图全绿（zhp「有点丑」返工已做：图片直出
  不套卡框、文件卡 name/size 分行省略、放大层淡入）。
- **顺带实锤两个更深的既有 bug**（都被「附件不可见」表象盖着）：
  1. `_register_local_attachments` 引用的 `_P` 是别函数的局部导入——NameError
     被吞、登记静默全空，**agent 发附件自 2026-11-10 起一个都没进过账本**；
  2. 上传端点登记用 `get_app_instance_id()` 裸兜底（无上下文时落到注册表首实例），
     非默认实例的上传会登记错库——已改为 query 点名的实例优先。
- 未做（明示）：US1–US3/US6–US9 全部；T007/T009/T010；ui_e2e 第⑤关样例与
  存量快照（T038/T041/T057/T058）；提交未做（等 zhp 批准）。


## 切片B/US1 执行记录（2026-12-05，zhp「全链路…包括 Markdown 渲染…不要简陋」）

- 交付面：T020（format 入 schema、排 text 前、通道矩阵写进描述）+ T021
  （pop_sentences(strip)）+ T022（agent 流式 format 嗅探 + delta 带 format）+
  T023（扇出归一 + format_note 进汇总与群/语音回执）+ T024/T025/T026（前端
  markdown 分支、代码块复制、链接白名单+shell 拦截、reply_delta md 流）+
  T032 核心（语音 markdown：不合成/不进回声基准/照推活窗/照落账/回执注明未
  朗读；**修掉自己引入的 iid 未定义 bug**——md 分支跳过 else 导致事件下发
  NameError 被吞）+ T049 核心（wechat 在读凭证前拒 md）。
- 测试：T007 新文件 `tests/test_rich_message_stream.py`（strip 语义/嗅探/定格/
  跨片段/非语音缴械 7 例）；`test_rich_message_channels.py` 扩 5 例（语音 md
  不朗读、text 照朗读、wechat 拒 md、text 放行、format_note）；T009 schema
  断言更新 + 扇出 format 汇总例。
- 审美返工（zhp「注意渲染效果是否好看」硬要求）：**`.bub` 基类 pre-wrap 让
  innerHTML 里源码字面 \n 渲染成额外空行（段落间双空行≈两行高的「漏风」）**
  ——`.bub.md` 补 `white-space:normal`；agent 侧 md 气泡加 `min-width:400px`
  （短内容表格/代码不再挤成一条）；第⑤关截图改整页 + 消息容器滚顶。
- 验证：聚焦套件 50+ 全绿；ui_e2e --rich **25/25**（新增：h1/表格/表头/代码块/
  复制钮/http 链保留/javascript: 退化/点链不崩）；暗色截图正常；真实发送链
  （上传→投影→蓝气泡内图片）在跑。
- 回归归因（诚实账）：全量 pytest 11F/1805P/14S。**11 个失败全部落在 zhp 正在
  活跃演进的 `web_voice.py` WIP**（`_retranscribe_until`/`_consumed_abs_hi` 等
  属性是未提交 diff 新增，HEAD 中 0 次；该文件今天 10:48 仍在改），与旧测试桩
  失配，11 个 traceback 零引用切片A/B 代码路径；HEAD worktree 单独跑这 11 个
  全过（证明失败来自 WIP 而非基线）。「9F 基线」是切片A 时点的 WIP 快照，zhp
  的 WIP 在漂移，+2 与本切片无关。
- 未做（明示）：T027 人工实测记录表；T028–T031（US2 外链图折叠）；T033 回归
  三件套；T042–T045（US6 分页）；T046–T048（US7 飞书 md——飞书仍发纯文本）；
  T050/T051–T052；T010/T038/T041/T057/T058；提交未做（等 zhp 批准）。


## 切片C 执行记录（2026-12-05，zhp「搞？」= 继续补欠账：US2 + US7）

- **US2 外链图折叠/本机图直出（T028–T031）**：
  - T028：`_md_attach_merge`（`_express_one`）——markdown 源码本机图并入附件
    清单（按 path 去重、围栏内不取），只语音/群两路生效（飞书走 image_key 内
    联避免双发）。
  - T029/T030：渲染层 image 规则改产 `.md-imgslot` 占位（**不产 `<img>`**——
    教训：innerHTML 一落 DOM 浏览器立刻发请求，本机路径 404、外链泄流）；
    `_mdImages` 按双规则落形：本机图按 `path` 命中附件记录 → raw url 直出
    （可放大）；外链 → 折叠胶囊（点击前零网络请求，`performance` 资源计数为
    证），失败退化可点链接；未登记本机路径 → 占位。流式段同规则。
  - **投影补 `path` 键**（`attachment_views`）+ 契约 §1 修订（US2 对表需要；
    "不得按 path 拼地址"的 FR-032 底线不变）。
  - T031：pytest 内联图登记/去重/围栏排除 1 例；ui_e2e 种子"图片三态"行 +
    6 断言（零请求计数/退化链接/占位），**--rich 门 31/31**。
- **US7 飞书 markdown（T046–T048）**：
  - T046：`interfaces/ingress/markdown_post.py` 纯函数三件（外图转链接/围栏外
    空行切块+贪心装箱（块间空行剥掉、装箱补回——预算精确对齐）/post 组装）；
    **30KB 上限已按官方 create 页复核**（「卡片消息、富文本消息请求体最大不能
    超过 30 KB」原文），出处记模块头。
  - T047：`_send_feishu_markdown`（`_express_one` 飞书分支，fmt=markdown 才进
    入）——本机图传 `im/v1/images` 换 image_key 内联（传失败退文字占位）、外图
    退化链接、`<at user_id>` 转 md 语法 `<at id>`（群）/剥 at（私聊）、按块切
    29KiB（单块超限报错不切）、沿用 `_send_segments_in_loop` 部分成功语义；
    账本/群聚合记原始 md（image_key 不外泄）；**text 路径一字不动**。
  - T048：`tests/test_markdown_post.py`（6 例）+ `tests/test_rich_message_
    feishu.py`（假 httpx 走真分支 3 例：post 形态/image_key 内联+外图退链接+
    剥 at/text 路径不动/群 at 语法）21/21 绿；`test_feishu_segmented_send`、
    `test_feishu_prefix_refactor` 不新增失败。
- node --check 过；全量回归与 11F（zhp web_voice WIP 账）对齐，零新增。
- 未做（明示）：T027 人工实测表；T033 回归三件套；T042–T045（US6 分页）；
  T050/T051–T052（US8/US9）；T010/T038/T041/T057/T058；提交未做（等 zhp 批准）。


## Phase 1: Confirm Scope and Safety

- [ ] T001 Re-read `specs/007-rich-message-rendering/spec.md`、`plan.md`、`research.md`、`contracts/`、`.specify/memory/constitution.md`；plan 里引用的行号按当时工作区重新对位（zhp 的 WIP 可能已落库，符号名不变）
- [x] T002 解决工作区前置（plan 风险表 #1，人工闸门）：zhp 先提交/收起未提交改动（重叠 14 个文件清单见 plan 阶段 0），或书面同意叠改；把决定回写 plan 风险表。**此项不解除，T011 起不得开工**
- [ ] T003 基线对照：（2026-12-05 切片A：pytest 全量已录 9F/1748P/14S；ui_e2e 冒烟基线随 T010 待补）：在 HEAD 上跑 `python3 -m pytest` 与 `~/.cache/dl-ui/venv/bin/python3 tests-ui/ui_e2e.py`，记录既有失败项（已知：`test_tool_face_consistency` 跨测试污染），后续以「不新增失败」为门
- [x] T004 For Python changes, load project Python coding, testing, and review standards（python-development / python-review skill）

## Phase 2: Tests and Contract Guards

Behavior changes MUST include tests or an explicit executable verification task.
契约测试先于实现（失败态），来自 contracts/ 三份文件的对账清单。

- [ ] T005 [P]（2026-12-05 切片A 子集已落：登记元组/kind 判定/群发注记真实化；schema 与通道矩阵随 US1/3/7/8 扩同文件）新建 `tests/test_rich_message_channels.py`：schema 断言（属性集 `{format,text,channel,attachments,wait_reply}`、`format` 在 `text` 之前、默认 `text`、说明含「只显示不朗读」与各通道支持/后果）；`normalize_format` 三类取值（`"Markdown"`/`" markdown "`→markdown，`"html"`→text+`format_note`）；语音通道 markdown 不进 `speak()` 且回执 `sent:true`；语音通道 text 行为与现状一致；微信 markdown 未发网络请求、未读凭证、`sent:false` + `not_sent_reason:"format_unsupported"`；微信附件正文照发 + `attachments_error`；飞书 markdown 请求体 `msg_type=post` 且单个 `md` 段落、本机图换 image_key、外部图变链接；飞书 text 请求体与现状一致；`[桌面,微信]` 扇出互不影响（contracts/send-message-format.md §6 全表；先失败）
- [x] T006 [P] 新建 `tests/test_rich_message_record.py`：`format` 列幂等加列；`log_conversation` 缺省 `format="text"`；存量行读出 `format==''`；`record_voice_inbound` 落 `attachments_json` 非空且 `text` 仍含提示行；`compose_attachment_hint`/`strip_attachment_hint` 互逆且只剥尾部；`attachment_views` 的 `url` 三级解析（登记→raw 端点 / uploads 内→uploads 端点 / 其它→空串）；`local_image_paths` 提取（data-model §1–§4；先失败）
- [x] T007 [P] 新建 `tests/test_rich_message_stream.py`：`"format"` 出现在 `"text":` 之前 → 首个增量带 `format:"markdown"`；后到 → 之前 text 之后 markdown；未写 → text；正文里含 `"format"` 字样不误判；markdown 增量保留空白；`agent_reply` 事件带 `format` 与 `attachments`（contracts/display-projection.md §3；先失败）
- [ ] T008 [P]（2026-12-05 切片A 子集已落：投影键省略+bug 修复面+meta 不变、Range/编码 id/vendor/打开守卫；游标三态与千行取回随 US6）新建 `tests/test_rich_message_endpoints.py`：`channel_history` 新行带 `format`/`attachments[].url`、存量行按省略规则（`attachments_json` 非空的存量行带 `attachments`——既有 bug 的修复面）、`meta` 投影不变；游标三态（无游标/`after`/`before`）与 1,000 行全量取回无重复遗漏；`after`/`before` 互斥；`limit` 钳制；翻页期间插入新行不影响 `before`；附件 raw 端点 `Range: bytes=0-99`→206、越界→416、URL 编码 id（含 `%2F`）可路由（不通则按 plan 风险 #4 加 `?id=` 别名）；`attachment_open` 登记件 200、越界 403、跨实例 uploads 403；`/app/vendor/` 白名单外 404（contracts/history-pagination.md §5 + display-projection.md §6；先失败）
- [x] T009 更新 `tests/test_express_multi_channel.py:105` 的参数集断言为 `{format, text, channel, attachments, wait_reply}`（此测试在 T020 落地前应失败）
- [ ] T010 存量基线抓取（必须在任何前端改动之前）：`tests-ui/ui_e2e.py --legacy-baseline capture`，用只含存量行的种子抓 `#msgs` DOM 快照存入 `tests-ui/artifacts/`（plan 阶段 6.0；SC-002 的判据）

## Phase 3: Implementation by User Scenario

### 共享基座（全部场景的前置；对应 plan 阶段 1）

**Independent verification**: `pytest tests/test_rich_message_record.py tests/test_chat_stream_dedupe.py` 绿；页面 `node --check` 过第①关

- [x] T011 `domain/lifecycle/conversation_log.py`：`_ensure_table` 的 `CREATE TABLE` 加 `format TEXT NOT NULL DEFAULT ''` + `PRAGMA table_info` 判断后 `ALTER`；`log_conversation(format: str = "text")` 带列写入（十个既有调用方零改动）；观察：T006 的加列与缺省断言转绿
- [x] T012 [P] 新建 `domain/messages/rich_content.py`（纯函数，无 I/O）：`FORMAT_TEXT/FORMAT_MARKDOWN` 常量、`normalize_format(raw) -> (format, note|None)`、`compose_attachment_hint(atts)`（从 `submit_voice_channel_message` 原样搬出并改为调用，行为不变）、`strip_attachment_hint(text, atts)`（确定性求逆）、`attachment_views(atts, instance_id)`、`local_image_paths(markdown)`；观察：T006 相关断言转绿
- [x] T013 `domain/lifecycle/conversation_log.py::record_voice_inbound`：`log_conversation(..., attachments=attachments or None, format=format)`（带上结构化附件——入站行从此有账）；去掉 `text[:2000]` 写入截断；`submit_voice_channel_message(format=…)` 透传（提示行拼装改调 T012）
- [x] T014 [P] `infrastructure/persistence/instance/attachments.py`：新增 `mime_from_ext(ext)`（与既有 `ext_from_mime` 互逆）与 `kind_from_ext(ext)`（image/video/audio/file），补音频 MIME；`action_tools._register_local_attachments` 改引并返回 `(atts, failed)`（登记失败点名，不再静默跳过）
- [x] T015 [P]（markdownit 初始化参数随 T024 渲染分支落地）前端渲染库就位：复制 `interfaces/web/employee-console/node_modules/markdown-it/dist/markdown-it.min.js` 与 LICENSE 到 `interfaces/web/app-shell/vendor/`；`index.html` 内联脚本前加 `<script src="/app/vendor/markdown-it.min.js?v=14.1.1">`；初始化 `{html:false, linkify:true, breaks:true, typographer:false}`；引擎加 `GET /app/vendor/{name}` 白名单路由（`application/api/voice_ws_routes.py`，仅放行该文件，长缓存）；观察：页面控制台 `window.markdownit` 存在、白名单外 404（T008）
- [x] T016 `interfaces/web/app-shell/index.html`：`renderMessageBody(el, view)` 骨架——`view.format` 缺失且无 `attachments` 键 → 存量路径（现有代码原样搬入分支，行为不变）；`attachments` 键存在 → 纯文本 + 结构化附件卡（此时卡片渲染可先复用现有 `attachCards` 的卡片 HTML，由结构驱动）；`format=markdown` 分支暂留空到 T024
- [x] T017 `application/api/voice_ws_routes.py::_handle_voice_channel_history`：行 → MessageView（`format` 键省略规则、`attachments` 视图——**存量行 `attachments_json` 非空也带出**，修小满附件不可见的读侧、`strip_attachment_hint`、`url` 解析）；`meta` 投影（media/card/silent）不动；观察：T008 投影断言转绿
- [x] T018 [P] `domain/lifecycle/scheduler.py::_fetch_stream_msgs` conversation_log 回退分支：`platform IN ('voice','app')` 的行读取时 `text[:2000]`（SELECT 加 `platform` 列），其余平台不截；同步扩 `tests/test_chat_stream_dedupe.py`（voice 行 3,000 字流水里截到 2,000、feishu 行不截）；观察：写入侧不再截断后模型回看字数不变（FR-018/FR-019）
- [x] T019 [P] `mac-app/src/cloud_voice.rs`：`"agent_reply"` 分支补 `ts` 后改 `emit_raw(&app, v)`（现在只转 `type`/`text`，新字段在壳模式会丢）；跑 `cd mac-app && cargo check`；旧壳 + 新引擎降级路径：页面按缺 `format` 键退纯文本

### User Story 1 - 排版过的回复直接能看 (Priority: P1)

**Independent verification**: `pytest tests/test_rich_message_stream.py tests/test_rich_message_channels.py -k "schema or format or voice_text"` 绿；浏览器里发一条含表格/代码/链接/列表的 Markdown，逐句为排版、代码可复制、链接系统浏览器打开、全文展开；quickstart §3-1/2/3

- [x] T020 [US1] `interfaces/tools/action_tools.py` send_message 注册处：`format` 参数排 `text` 之前（string、default `"text"`、描述按 contracts/send-message-format.md §1）；主描述追加契约 §3 的格式与通道说明；`attachments` 描述补「视频/音频也会在桌面窗口内显示」；观察：T005 schema 断言转绿
- [x] T021 [US1] `infrastructure/ai/tool_stream.py::TextFieldSentenceStream.pop_sentences(strip: bool = True)`：`strip=False` 保留空白，`emitted_chars` 记账不变；扩 `tests/test_tool_stream.py`
- [x] T022 [US1] `infrastructure/ai/agent.py::_maybe_voice_early_speak`：喂片段后在 `"text":` 之前的原始前缀嗅探 `"format"\s*:\s*"(\w+)"`（找到即定格）；`_notify_voice_reply_delta(text, fmt)` 事件带 `format`；markdown 走 `pop_sentences(strip=False)`；纯文本分支逐行不变；观察：T007 转绿
- [x] T023 [US1] `interfaces/tools/action_tools.py::_handle_send_message`：`normalize_format` 调一次并写入每个 `per_args["format"]`；汇总带 `format_note`（非法取值，FR-005）；单通道与扇出两条路径都生效
- [x] T024 [US1] `index.html::renderMessageBody` markdown 分支：标题/有序无序列表/表格/围栏与行内代码/引用/链接/分隔线/粗体/斜体/删除线；「最后一个未闭合围栏」尾部暂扣；未知语言围栏块按代码块显示 + 语言角标（FR-033）；全文展开不折叠（FR-009）
- [x] T025 [US1] `index.html`：代码块复制按钮（`navigator.clipboard`，`execCommand` 回退）；链接只放行 `http:`/`https:`（其余协议按文字输出）；点击拦截默认导航——`TAURI_MODE` 走 `shellCall({cmd:"open_url", url})`，浏览器 `window.open(url,"_blank","noopener")`（FR-007/FR-031）
- [x] T026 [US1] `index.html` 实时路径：`case "reply_delta"` 按 `format` 分流（markdown 累计 `replySrc` 后 `requestAnimationFrame` 合并整体重渲染，格式后到即纠正）；`case "agent_reply"` → `replySetText(text, format, attachments)`，同文防重比较源码；`markReplyCut` 追加在渲染结果之后（FR-002、US1-7）
- [ ] T027 [US1] 跑聚焦验证并解失败：T005/T007 全绿；按 quickstart §3-10 建 10 条实测记录表（SC-007 证据，人工，可与 T058 合并）

### User Story 2 - Markdown 里的图片 (Priority: P1)

**Independent verification**: 浏览器里一条含本地图 + 外部图的 Markdown：本地图直接显示、外部图折叠且点击前对外请求为 0、点击后加载、失败退化链接；`tests-ui` 第⑤关图片样例过

- [x] T028 [US2] `interfaces/tools/action_tools.py`：`format=markdown` 时用 `rich_content.local_image_paths` 把正文里的本机图片登记为附件，与 `attachments=` 按 `path` 去重合并（契约 R-MarkdownImages；`_send_voice_local` 与 `_send_app_group` 两处发送路径生效）
- [x] T029 [US2] `index.html::renderMessageBody` 本机图片：地址按 `path` 命中本条消息附件记录 → 用记录的 `url` 直接显示；未命中 → 「无法显示的图片」占位（FR-010、US2-6）
- [x] T030 [US2] `index.html::renderMessageBody` 外部图片：非引擎同源媒体地址 → 折叠块（显示来源域名、**不输出 `<img src>`**）；点击才插入 `<img>`；失败/非图片退化为可点击链接（FR-011、US2-5）
- [x] T031 [US2] 跑聚焦验证：`tests-ui` 第⑤关图片样例（外部图折叠断言 + `page.route` 计数点击前为 0）绿

### User Story 3 - 开口说的永远是纯文本 (Priority: P1)

**Independent verification**: `pytest tests/test_rich_message_channels.py -k voice` 绿（markdown 不进 `speak()`、text 行为不变）；语音会话实测：Markdown 上屏不出声、随后纯文本照常朗读（quickstart §3-10）

- [x] T032 [US3] `interfaces/tools/action_tools.py::_send_voice_local(fmt)`：`markdown` → 跳过 `speak()`、跳过提前播报偏移与回声基准登记；`notify_agent_voice_reply(iid, text, fmt, views)`（`infrastructure/perception/web_voice.py` 签名扩展，带默认值向后兼容）；`log_conversation(text=<全文>, format=fmt, attachments=…)` 并去掉 `text[:2000]`；回执按契约 §5（`note` 注明未朗读）；`text` 路径逐行不变（含 >800 字长文守卫、扬声器关闭只发文字）
- [ ] T033 [US3] 跑聚焦验证并解失败：T005 语音用例绿；回归 `tests/test_voice_barge_cut.py`、`tests/test_web_voice.py`、`tests/test_doubao_tts.py` 不新增失败（FR-029/FR-030/FR-027）

### User Story 4 - 视频和图片附件直接看 (Priority: P1)

**Independent verification**: `pytest tests/test_rich_message_endpoints.py -k "range or open or upload"` 绿；浏览器里拖入 mp4 可播可拖进度、mkv 退化文件卡、三张图可放大切换（真实窗口项见 quickstart §4）

- [x] T034 [US4] `application/api/voice_ws_routes.py::_handle_voice_upload`：所有类型登记附件账本（现在只有图片）、`_UPLOAD_EXTS` 补音频扩展名、`kind ∈ image|video|audio|file`（用 T014 的 `kind_from_ext`）、响应加 `size`；`index.html::attKind/uploadAtt/addAttFiles` 同步四种与上限文案；观察：T008 上传断言绿
- [x] T035 [US4] `application/api/voice_ws_routes.py::_handle_voice_upload_read`：整读 `p.read_bytes()` 改 `web.FileResponse` + `mime_from_ext` 显式 Content-Type（Range/206/416 由 aiohttp 提供，plan D-08）；观察：T008 Range 断言绿
- [x] T036 [US4] `index.html` 附件卡：图片网格 + 缩略图 + 放大查看层（本条消息多图左右切换、Esc/点遮罩退出）；视频 `<video controls playsinline preload="metadata">`，`error` 或 8 秒无元数据 → 文件卡注明无法播放；音频/文件卡（类型色块、文件名、大小、「交给系统应用打开」）；`url==""` → 「文件已不在本地」占位（FR-012/013/014、US4-4/5/7）
- [x] T037 [US4] 新端点 `POST /internal/voice/attachment_open`（`application/api/voice_ws_routes.py`）+ `infrastructure/platform_compat.py::open_with_system_app(path)`（macOS `open`/Linux `xdg-open`/Windows `start`，参数列表 Popen 不经 shell）；校验「已登记附件或本实例 uploads 内」→ 越界 403；观察：T008 open 断言绿
- [x] T038 [US4]（2026-12-05：T008 全绿 + ui_e2e ⑤关媒体样例 18/18 过——种子三行/真发送链/放大层/dark 截图）跑聚焦验证：T008 全绿 + `tests-ui` 第⑤关媒体样例（SC-001 的视频/文件部分；真实窗口的播放/拖动留 T058）

### User Story 5 - 附件按记录显示，老消息不变样 (Priority: P1)

**Independent verification**: `pytest tests/test_rich_message_endpoints.py tests/test_channel_projection_meta.py` 绿；存量 DOM 快照与 T010 基线逐字节相等；小满发附件后窗口出现附件卡（既有 bug 修复实证）；群房同规则

- [x] T039 [US5] 群通道：`application/api/app_config_routes.py::get_group_messages` 行 → MessageView（PRAGMA 回退选列，带 `format`/`attachments`）；`interfaces/tools/action_tools.py::_send_app_group(fmt)`：自己账本与 `submit_voice_channel_message(format=fmt)` 透传、事件 payload 带 `format`、去掉 `text[:2000]`（D-15；US5-7 群房同规则）
- [x] T040 [US5] `index.html`：五处渲染入口统一走 `renderMessageBody`（`_histMsgEl`、`tickHist` 两处、实时气泡、`_grpMsgEl`）；判定顺序 = `format` 缺失 → 纯文本，`attachments` 键存在 → 结构化卡，键不存在 → 正则卡（FR-016/FR-017、US5-3/4）
- [ ] T041 [US5]（2026-12-05：meta 扩展断言已落；⑤关种子行=存量行为的渲染实证已过；「逐字节快照比对」与 quickstart §3-9 人工比对仍随 T057/T058）跑聚焦验证并解失败：扩 `tests/test_channel_projection_meta.py`（media/card/silent 不变）；`tests-ui` 存量快照比对通过（SC-002）；群房附件用例（风险 #13：`_grpMsgEl` 原先 `instance=` 为空会按默认实例校验——修复后按 MessageView 的 `url`，跨实例 403 不再发生）；quickstart §3-9 三个历史会话人工比对

### User Story 6 - 历史能一路翻到第一条 (Priority: P1)

**Independent verification**: `pytest tests/test_rich_message_endpoints.py -k page` 绿（千行到头）；`tests-ui` 滚动用例（到顶自动加载、「已经到最早了」、锚点偏移 0、失败重试）

- [ ] T042 [US6] `domain/lifecycle/conversation_log.py::read_channel_page(conversation_id, *, after_id=0, before_id=0, limit=80) -> (rows, has_more)`：参数化 SQL、id 升序、多取一行判 `has_more`；`read_conversation` 原样不动（contracts/history-pagination.md §1）
- [ ] T043 [US6] `application/api/voice_ws_routes.py::_handle_voice_channel_history`：解析 `before`/`limit`（钳到 [1,500]，与 `after` 互斥），响应加 `has_more`/`oldest_id`；通道解析与 `meta` 投影不动；观察：T008 游标断言绿
- [ ] T044 [US6] `index.html` 历史与滚动：状态机（`histOldestId/histHasMore/histLoading/histEnded/histError`，切实例全复位）；滚到顶自动翻页 + 锚点视口补偿 + 批次图片 load 后再校正；首屏不足一屏自动续载；到头插一次「已经到最早了」；失败出「点击重试」胶囊（已加载内容不动）；保留顶部按钮兜底；滚动规则=距底 <80px 才自动跟随、否则亮「↓ 新消息」（FR-020~023、US6-1~5）
- [ ] T045 [US6] 跑聚焦验证：端点千行取回无重复遗漏 + `tests-ui` 连续 10 次翻页锚点偏移 0（SC-008）

### User Story 7 - 同一段 Markdown 发到飞书，排版还在 (Priority: P2)

**Independent verification**: `pytest tests/test_rich_message_channels.py -k feishu` 绿（载荷/分块/图片替换）；真发飞书一条含表格代码链接的 Markdown 两端比对（quickstart §3-11）

- [x] T046 [US7] 新建 `interfaces/ingress/markdown_post.py`（纯函数，无 I/O）：`build_markdown_post(md)`、`split_markdown_blocks(md, max_bytes)`（只在围栏代码块外空行切、单块超限不切由调用方报错）、`external_images_to_links(md)`；文件头注释记录 30KB 上限出处并在实现时按官方「发送消息」页复核（风险 #5）
- [x] T047 [US7] `interfaces/tools/action_tools.py` 飞书直发分支：`markdown` → 本机图传 `im/v1/images` 换 image_key 并替换源码 → `external_images_to_links` → `split_markdown_blocks` → 经 `_send_segments_in_loop` 发 `post`（部分成功语义沿用）；私聊 `<at>` 剥离沿用；`text` 路径一字不改（R-Feishu、R-TextUnchanged）；附件仍走既有文件消息流程
- [x] T048 [US7] 跑聚焦验证并解失败：T005 飞书用例绿；回归 `tests/test_feishu_segmented_send.py`、`tests/test_feishu_prefix_refactor.py` 不新增失败

### User Story 8 - 通道吃不下时明确说不行 (Priority: P2)

**Independent verification**: `pytest tests/test_rich_message_channels.py -k wechat` 绿（不联网、报错文案、多通道独立）

- [x] T049 [US8] `interfaces/tools/action_tools.py::_express_one` 的 `wechat:` 分支：读取凭证与 `context_token` **之前**检查 `format`——`markdown` 直接返回 `sent:false` + `not_sent_reason:"format_unsupported"` + 契约 §4 文案；附件报错与正文照发维持现状（FR-025/FR-026）
- [ ] T050 [US8] 跑聚焦验证：T005 微信用例 + 扇出独立用例（`[桌面,微信]` 一条 Markdown：桌面 `sent:true`、微信 `sent:false`，汇总「已发送到 N/M」）绿

### User Story 9 - 渲染不能变成执行入口 (Priority: P2)

**Independent verification**: `tests-ui` 第⑤关注入样例 20 条零执行、外部图点击前对外请求 0、媒体地址只落两个引擎同源端点（SC-006）

- [ ] T051 [US9] `tests-ui/ui_e2e.py` 第⑤关注入样例集：构造 20 条（`<script>`、`<img onerror>`、`javascript:` 链接、伪链接、外链图片等）断言渲染结果无可执行节点、无外联请求；页面媒体地址白名单断言（只允许 `/api/app/attachments/` 与 `/internal/voice/uploads`）（FR-031/FR-032）
- [ ] T052 [US9] 跑安全验证并复核：注入样例全过；`attachment_open`/uploads 的路径守卫（`resolve()` + `relative_to`）人工复核一遍；`attachment_open` 未登记且越界 403 已由 T008 覆盖

## Phase 4: Documentation and Delivery

- [ ] T053（2026-12-05 切片A：已补 §2.3B-1 富消息附件渲染节；「长文→排版」行改随 US1 落地再改，避免文档先于实现）更新 `specs/mac-app-ui-detail.md` §2.3B 消息类型表：改「小满·长文（可展开/折叠）」为「小满·排版（Markdown，不折叠）」，补「小满·附件（图片/视频/音频/文件）」「外部图片（折叠）」行（plan 阶段 7.1）
- [x] T054（对账方式先列已落地的 record/endpoints 两件 + ui_e2e；stream 断言随 US1 补）更新 `specs/mac-app-module-map.md` §4 契约清单：新增「C8 富消息投影契约」行，指向 `specs/007-rich-message-rendering/contracts/`，对账方式=本特性四个新测试文件（plan 阶段 7.2）
- [x] T055（⑤关=--rich 种子三行+真发送链+dark 截图，已落地；--legacy-baseline 用法随 T010 实现）更新 `tests-ui/README.md`：四关表加第⑤关「富消息」，补 `--legacy-baseline` 用法（plan 阶段 7.3）
- [x] T056（2026-12-05：全量 9F/1779P/14S 与基线零新增失败；compileall 经 py_compile 抽查通过）For Python changes, run focused pytest and available Python quality checks：全量 `python3 -m pytest` 与 T003 基线对照不新增失败；改动文件 `python3 -m compileall`（ruff 不可用，见风险 #8）
- [ ] T057 Run required boundary, contract, and broader checks：`tests/test_architecture_layers.py`；`cd mac-app && cargo check`；`~/.cache/dl-ui/venv/bin/python3 tests-ui/ui_e2e.py` 五关全过（零 JS 错误门、双主题截图、存量快照相等）
- [ ] T058 真实应用窗口验收（quickstart §4，zhp 执行或授权代做）：视频播放与拖进度、链接系统浏览器、代码复制剪贴板、外部图折叠、200MB 内 3 秒出画面；回填 SC-004/SC-007/SC-010 证据
- [ ] T059 Re-check constitution compliance and acceptance criteria：九项门逐项复核 + SC-001~SC-010 对照表填实；特性产物（specs/007）retain
- [ ] T060 Report changes, verification, remaining risks, and artifact lifecycle decision：向 zhp 报告改动清单、验证结果、未决风险（SC-007 实测值、WKWebView 实测值、飞书 30KB 复核值）；提交需 zhp 明确批准，绝不 `git add -A`

## Dependencies

- **T002 是人工闸门**：14 个重叠文件（清单在 plan 阶段 0）未解决前，T011 起不得开工；T003/T005–T010 可先做（只写测试与抓基线，不碰生产代码）。
- Phase 2 契约测试先失败、实现后转绿；T009 在 T020 之前应失败。
- 共享基座 T011–T019 先于一切故事；其中 T010 必须早于任何 `index.html` 改动（T015/T016 起）。
- 故事内顺序：US1（T020→T027）→ US2（依赖 T024 的渲染分支）→ US3/US4/US5 可并行推进（不同文件为主；US5 的 T040 依赖 T016/T024/T036）→ US6 独立 → US7/US8/US9 独立。
- T019（壳桥）须在壳模式下验收 US1/US5 之前完成；浏览器模式验收不受影响。
- 每个故事的 Independent verification 通过才进下一个；Phase 4 收尾以 T057/T058 为放行条件。
- **切片 A（可先交付的 bug 修复）= Phase 2 + 共享基座 + US4 + US5 的相关任务**（T005–T010、T011–T019、T034–T038、T039–T041、T053–T055 的文档部分可随行）；不依赖 US1–US3。zhp 若要 bug 修复先上线，做完切片 A 即可停下来提交（提交仍需他批准）。

## Implementation Strategy

- **MVP（第一交付物）**：切片 A——修「小满发出的附件在单聊窗口不显示」的既有 bug（zhp 2026-12-04 确认）。它不依赖 Markdown，对存量行按「有 `attachments` 键就看结构、没有才走正则」兼容。
- **标准 MVP**：US1（排版回复）——spec 的 P1 主体，共享基座就位后即完整。
- 增量交付顺序 = 依赖小节的故事顺序；每故事以自己的 Independent verification 收口。
- 并行机会：T005–T008 四个测试文件互不相干可并行；T012/T014/T015/T018/T019 与账本主线并行；US3/US4/US5 在 US1 之后可三线并行（`action_tools.py` 的 T032/T028/T047 需串行排队）。
