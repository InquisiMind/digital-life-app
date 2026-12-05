# Implementation Plan: 富消息渲染（Rich Message Rendering）

**Branch**: `007-rich-message-rendering` | **Date**: 2026-12-04 | **Spec**: [spec.md](spec.md)
**Input**: Feature specification from `specs/007-rich-message-rendering/spec.md`（v2，zhp 2026-12-04 三轮拍板）
**Spec Kit Mode**: `full` · 设计产物：[research.md](research.md) · [data-model.md](data-model.md) · [contracts/](contracts/) · [quickstart.md](quickstart.md)

## Summary

桌面窗口「渲染弱」的根因是消息只是一个字符串：气泡直接 `textContent`，附件靠把提示行拼进正文再让前端正则抠，`channel_history` 根本不把账本里已有的附件带给页面，历史只取最近 200 行，出站正文写入时截到 2,000 字。

做法是**一份内容、四个投影**：
1. 给 `send_message` 加输出格式参数（`format=text|markdown`，默认 `text`），由模型自己选——规则定在入口。
2. 账本记录升级为「正文 + 格式 + 附件清单」，正文存全文；模型回看、朗读、屏幕、通道各自从记录投影，互不解析对方的输出。
3. 屏幕投影：页面用一个统一入口渲染 Markdown、本机/外部图片、视频、音频、文件；外部图片默认折叠；链接只许 http(s) 且交给系统浏览器。
4. 历史用 id 游标按需向上翻，一直到第一条。
5. 通道投影：飞书用富文本 `md` 标签保留排版；微信收到 Markdown 直接报错不发送；语音通道的 Markdown 只上屏不朗读。

价值：小满发一份带表格、代码、图片、视频的东西，主人在窗口里直接能看——像豆包那样。

**顺带修掉的既有 bug（zhp 2026-12-04 确认）**：小满经 `send_message(attachments=…)` 发出的附件在单聊窗口从不显示。写入侧 2026-11-10 已接（登记账本 + `attachments_json`，`action_tools.py:2882-2894`），读取侧从未接——`channel_history` 不带附件（`voice_ws_routes.py:982-992`）、`agent_reply` 只有 `text`、前端只能正则抠正文而出站正文没有提示行。回执 `sent:true` 且不提附件，模型以为发到了。本计划把修复切成可先单独交付的切片（见「交付切片」）。

## Technical Context

**Language/Version**: Python 3（运行环境 3.12.14）· 单文件页面 `interfaces/web/app-shell/index.html`（原生 JS，无构建）· Rust（壳事件桥 1 处）

**Primary Dependencies**:
- 新增前端依赖：markdown-it 14.1.1（MIT，仓库 `interfaces/web/employee-console/node_modules/markdown-it/dist/markdown-it.min.js` 的 UMD 包，复制到 `app-shell/vendor/`）
- 复用：aiohttp 3.14.3 `web.FileResponse`（Range/206/416 已支持）· 附件账本 `infrastructure/persistence/instance/attachments.py` · 壳 `open_url` 命令（`mac-app/src/main.rs:913`）· 平台收口 `infrastructure/platform_compat.py`
- 不新增 Python 依赖

**Storage**: 各实例 `state.db` 的 `conversation_log` 表新增 `format TEXT NOT NULL DEFAULT ''`（PRAGMA 判断 + ALTER，存量不迁移）；附件账本与 `apps/<iid>/uploads/` 不变

**Testing**: pytest（新增 4 个测试文件 + 扩 4 个）· `tests-ui/ui_e2e.py` 新增第⑤关（Playwright/Chromium）· `node --check` · `cargo check` · 真实应用窗口人工验收（[quickstart.md](quickstart.md)）

**Affected Layers**: `domain`（记录、投影函数、读页）· `infrastructure`（流式格式识别、事件签名、MIME 表、系统打开）· `interfaces`（工具 schema 与发送路径、飞书 Markdown 投影、页面）· `application`（投影端点、媒体端点）· 壳 `mac-app/src/cloud_voice.rs`（1 处）· `specs/` 文档

**Constraints**:
- 纯文本路径行为不得改变（FR-027）；朗读路径不得改变（US3-2）
- 存量消息显示零差异（FR-017）
- 安全底线：`csp:null` + `withGlobalTauri:true` 的窗口里，消息内容不得成为可执行内容；链接只许 http(s)；外部图片点击前零请求
- 发版：壳与引擎同包发版；本期不改 Rust 逻辑（除事件桥 1 处），真实窗口验收需要含本分支引擎的新包
- 工作区：zhp 有未提交改动与本特性重叠（计划要动的文件里 14 个，见 Complexity and Risk Tracking #1）

## Constitution Check *(mandatory gate)*

Record `PASS`, `N/A`, or a justified exception for each item:

- **Layer ownership and dependency direction**: **PASS**。记录与投影规则在 `domain`（`conversation_log.py`、新 `domain/messages/rich_content.py`，纯函数、无 HTTP/UI）；流式识别与平台分支在 `infrastructure`；工具 schema、发送路径、飞书载荷、页面在 `interfaces`；HTTP 端点在 `application`。`domain` 不反向依赖 `interfaces/application`。**例外**：读页函数 `read_channel_page` 落在既有账本模块 `domain/lifecycle/conversation_log.py`（该模块已持有本表全部 SQL 与 sqlite 连接；另起 persistence 模块会把同一张表的 SQL 拆成两处）——记入风险表 #7。
- **Orchestration versus execution boundary**: **PASS**。不动生命周期、调度、执行语义；`format` 是执行工具（`send_message`）的创作参数，格式归一在工具入口完成一次。
- **Contract synchronization**: **PASS**。四条契约全部成文并有对账测试：[send-message-format](contracts/send-message-format.md)（schema ↔ 回执 ↔ 发送路径）、[display-projection](contracts/display-projection.md)（账本 → 端点/事件 → 页面；含壳事件桥）、[history-pagination](contracts/history-pagination.md)（游标）。既有断言 `tests/test_express_multi_channel.py:105` 的参数集随之更新。
- **Mutable runtime data safety**: **PASS**。只做加列（`DEFAULT ''`），不回填、不改写存量行；唯一 INSERT 显式列名，直连 SQL 的读取方显式选列 → 回滚后旧代码对新列无感。自动化全部跑在临时 root（`tests-ui` 隔离引擎、pytest 临时目录），不触真实 `~/Library/Application Support/DigitalLife/root`。
- **Risk-based verification**: **PASS**。按风险分档：高风险（朗读路径、纯文本路径回归、可执行内容注入、截断语义）→ 既有回归套件逐项 + 注入样例 20 条 + 契约测试；中风险（端点、游标）→ aiohttp 端点测试 + 页面断言；只能人工证的（WKWebView 视频播放/拖动、系统浏览器、剪贴板）→ quickstart §4 真实窗口清单，不用 Chromium 结果代替（SC-010）。
- **Documentation synchronization**: **PASS（带记录）**。持久文档改动点：`specs/mac-app-ui-detail.md` §2.3B、`specs/mac-app-module-map.md` §4（新增 C8 行）、`tests-ui/README.md`（第⑤关）。`AGENTS.md`/`CLAUDE.md` 指向的 `docs/development/*`、`docs/architecture/current-system.md` 在磁盘上不存在（仓库已知状况）——不向缺失文件追加内容，记入风险表 #9。
- **Compatibility and simplicity**: **PASS**。默认 `text` 路径零改动；存量行走原路径；JSON 只增字段不改名；无新 Python 依赖；一份 vendor JS（带许可文件）。已知的降级：旧壳配新引擎时 Markdown 先显示为符号、重开窗口恢复——同包发版下不出现。
- **Python quality standards**: **PASS（带记录）**。公开函数带类型标注；SQL 参数化；async 处理器内不做新增阻塞 I/O（`open` 用 `Popen`，文件只 `stat`；sqlite 短连接沿用既有模式，页大小 ≤500）；外部数据在边界校验（`format` 归一、`attachments_json` 解析失败退 `[]`、路径 resolve + `relative_to`）；不做批量格式化。可用检查：pytest、`python -m compileall`；**ruff 未安装**，不为此加依赖——记入风险表 #8。
- **Unrelated work preservation**: **PASS（有前置）**。重叠文件只做定点编辑，不重排、不格式化；绝不 `git add -A`；提交须 zhp 明确批准。实现开工的前置是 zhp 先提交或收起他的未提交改动，或书面同意叠改——风险表 #1。

Exceptions MUST be recorded in Complexity and Risk Tracking before implementation.

## Impact Analysis *(mandatory)*

- **Architecture Boundary Check**: 属主——`domain/lifecycle/conversation_log.py`（记录 schema、写入、读页）、`domain/messages/rich_content.py`（格式归一、提示行拼装/求逆、附件视图、Markdown 本机图片提取；纯函数）、`interfaces/ingress/markdown_post.py`（飞书载荷与分块；纯函数）、`interfaces/tools/action_tools.py`（schema、通道分发）、`interfaces/web/app-shell/index.html`（渲染）、`application/api/voice_ws_routes.py` / `app_config_routes.py`（端点）、`infrastructure/ai/{agent,tool_stream}.py`、`infrastructure/perception/web_voice.py`（事件）、`infrastructure/persistence/instance/attachments.py`（MIME 表）、`infrastructure/platform_compat.py`（系统打开）、`mac-app/src/cloud_voice.rs`（事件桥）。依赖方向：application → domain/infrastructure；interfaces → domain/infrastructure；domain 不依赖 application/interfaces。边界测试：`tests/test_architecture_layers.py`（基座不依赖 business）+ 新测试只经公开函数调用。
- **Contract Impact**:
  | 契约 | 生产方 | 消费方 | 同步改动 |
  |---|---|---|---|
  | `send_message` schema | `action_tools.py` 注册处 | 模型；`tests/test_express_multi_channel.py:105` | 加 `format`（排首位）+ 说明 |
  | `agent_reply` 事件 | `_send_voice_local` → `web_voice.notify_agent_voice_reply`；壳 `cloud_voice.rs` | `index.html` `case "agent_reply"` | 事件加 `format/attachments`；Rust 改整包转发；页面按源码防重 |
  | `reply_delta` 事件 | `agent._notify_voice_reply_delta` | `index.html` `case "reply_delta"` | 加 `format`；Markdown 片段保留空白 |
  | `channel_history` 响应 | `voice_ws_routes._handle_voice_channel_history` | `index.html` `loadHistory/tickHist/_histMsgEl` | 加 `before/limit/has_more/oldest_id` 与 `format/attachments` |
  | 群消息响应 | `app_config_routes.get_group_messages` | `index.html._grpMsgEl` | 与单聊同构的 MessageView |
  | 上传响应 | `_handle_voice_upload` | `index.html uploadAtt/addAttFiles` | `kind` 扩四种、全类型登记 |
  | 账本 `format` 列 | `log_conversation` | 直连 SQL 的群消息读取（PRAGMA 回退） | 选列时按列是否存在回退 |
- **Multi-instance Impact**: 账本、附件账本、uploads 都是按实例分库/分目录。`channel_history` 已按 `?instance=` 设上下文（`voice_ws_routes.py:941`）；新增的 `attachment_views` 与 `attachment_open` 必须按**显式传入的实例**解析，不读 ContextVar 默认实例；群广播把 `format` 写进每个成员各自的库。端点测试含双实例用例（A 实例的 `uploads/` 路径拿到 B 实例打开 → 403）。
- **Runtime Data Safety**: 加列幂等（PRAGMA 判断），在既有 `_ensure_table` 内完成，随首次写入自动生效；无数据回填；无停机步骤。回滚：直接回退代码即可（见 Constitution 第 4 项）。
- **Migration and Compatibility**: 存量行 `format=''` → 纯文本 + 原附件卡路径；`read_conversation` 与五个调用方不动；`channel_history` 只增字段；飞书 `md` 标签「部分样式需最新客户端」；旧壳 + 新引擎的降级见 research D-12。恢复路径：功能均为读取/投影层改动，回退代码后新行被当纯文本显示。
- **Documentation Impact**: 持久文档——`specs/mac-app-ui-detail.md` §2.3B 消息类型表（「小满·长文…可展开/折叠」一行已被 zhp 推翻，改为「小满·排版：按格式渲染、不折叠」，并补附件/视频/外部图片各行）；`specs/mac-app-module-map.md` §4 契约清单新增「C8 富消息投影契约」行（指向本特性 `contracts/`，点名对账测试）；`tests-ui/README.md` 四关表加第⑤关。生命周期分类文档与分类 README 在磁盘上不存在，不追加。
- **Python Quality Impact**: 改动的 Python 面——`conversation_log.py`（加列、写入、读页）、新 `rich_content.py`、新 `markdown_post.py`、`action_tools.py`（schema 与四个通道分支）、`agent.py`/`tool_stream.py`（格式嗅探、空白保留）、`web_voice.py`（签名扩展，带默认值向后兼容）、`attachments.py`（`mime_from_ext`）、`platform_compat.py`（`open_with_system_app`）、两个路由文件。风险与对策——路径穿越（`attachment_open`：`resolve()` + `relative_to` 实例 uploads 根，或已登记附件）；命令注入（参数列表 `Popen`，不经 shell）；不可信 Markdown 只在浏览器端由 `html:false` 的渲染器处理，服务端不解析不执行；类型：公开函数全标注；检查：pytest + `compileall`（ruff 不可用）。

## Project Structure

Use only affected paths from the current repository:

```text
domain/
  lifecycle/conversation_log.py          # 账本：format 列、全文写入、read_channel_page
  messages/rich_content.py               # 新：格式常量与归一、提示行拼装/求逆、附件视图、本机图片提取
infrastructure/
  ai/agent.py                            # reply_delta 带格式（只认 "text": 之前的前缀）
  ai/tool_stream.py                      # pop_sentences(strip=)
  perception/web_voice.py                # notify_agent_voice_reply(…, format, attachments)
  persistence/instance/attachments.py    # mime_from_ext / kind_from_ext
  platform_compat.py                     # open_with_system_app
interfaces/
  tools/action_tools.py                  # schema、通道分发、语音/群/微信/飞书四条投影
  ingress/markdown_post.py               # 新：飞书 post 载荷、按块切分、外部图改链接（纯函数）
  web/app-shell/index.html               # 统一渲染入口、历史翻页、滚动规则
  web/app-shell/vendor/markdown-it.min.js        # 新（+ markdown-it.LICENSE）
application/
  api/voice_ws_routes.py                 # channel_history 投影与游标、上传全类型登记、媒体读取、vendor 路由、attachment_open
  api/app_config_routes.py               # 群消息 MessageView
mac-app/
  src/cloud_voice.rs                     # agent_reply 整包转发
specs/
  007-rich-message-rendering/            # 本特性全部设计产物
  mac-app-ui-detail.md                   # §2.3B
  mac-app-module-map.md                  # §4 C8
tests/
  test_rich_message_record.py            # 新
  test_rich_message_stream.py            # 新
  test_rich_message_channels.py          # 新
  test_rich_message_endpoints.py         # 新
  test_express_multi_channel.py          # 改：参数集断言
  test_channel_projection_meta.py        # 扩
  test_tool_stream.py                    # 扩
  test_chat_stream_dedupe.py             # 扩
tests-ui/
  ui_e2e.py                              # 第⑤关 + 存量 DOM 基线对比
  README.md
```

**Structure decision**: 记录的真相只有一个地方（账本），所以格式列与读页放在既有账本模块，不另起表或另起 persistence 层；投影规则是领域规则（「显示用的正文不含提示行」「只有 text 才能朗读」），放 `domain/messages/rich_content.py`，让工具、端点、事件三处共用同一份规则；飞书载荷是无 I/O 的协议换算，放 `interfaces/ingress/`（通道适配层），与 `text_segmenter.py` 同族；平台相关的「用系统应用打开」收口在仓库约定的 `platform_compat.py`；页面保持单文件无构建，渲染库走 vendor + 白名单路由（业务页 vendor `marked` 的既有做法）。

## Implementation Approach

依赖顺序：后一条都依赖前一条。每阶段末尾的测试必须绿才进下一阶段。

**交付切片**（阶段是依赖顺序，切片是可以单独停下来提交的粒度）：

| 切片 | 内容 | 取自 | 可单独交付的理由 |
|---|---|---|---|
| **A · 小满发出的附件可见**（修既有 bug） | 账本格式列与附件视图函数；`agent_reply` 带 `attachments` + 壳桥整包转发；`channel_history` 带 `attachments`；媒体读取改 `FileResponse`；前端附件卡（图片/视频/音频/文件、放大查看）并接入五处入口 | 阶段 1.1–1.5、3.1、3.4、5.1–5.3、5.6、6.0、6.3、6.5 | 不依赖 Markdown；对存量行按「有 `attachments` 键就看结构、没有才走正则」兼容，老消息不受影响 |
| **B · Markdown 与格式** | `format` 参数、流式格式识别、通道投影（语音不朗读/微信报错/飞书 md）、页面 Markdown 渲染与安全规则 | 阶段 2、3.2–3.3、4、5.4、6.1–6.2、6.4、6.7 | spec 的 P1 主体 |
| **C · 历史翻页与滚动** | id 游标读页、自动向上加载、锚点不跳、到头/重试提示、新消息不打断 | 阶段 1.6、5.1、6.6、6.8 | 只动读取端点与页面滚动逻辑 |
| **D · 收尾** | 交给系统应用打开、vendor 路由、文档 | 阶段 5.4–5.5、7 | — |

zhp 若想让 bug 修复先上线，做完切片 A 即可停下来提交（提交仍需他批准）。

### 阶段 0 · 前置

1. zhp 提交或收起工作区未提交改动，或书面同意在其之上叠改。**计划要动的文件里有 14 个已在未提交改动范围内**（2026-12-04 `git status` 实测）：`domain/lifecycle/conversation_log.py`、`domain/lifecycle/scheduler.py`、`infrastructure/ai/agent.py`（+207 行）、`infrastructure/ai/tool_stream.py`、`infrastructure/perception/web_voice.py`、`interfaces/tools/action_tools.py`（373 行变动）、`interfaces/web/app-shell/index.html`、`application/api/voice_ws_routes.py`、`application/api/app_config_routes.py`、`mac-app/src/cloud_voice.rs`、`specs/mac-app-ui-detail.md`、`tests/test_express_multi_channel.py`、`tests/test_tool_stream.py`、`tests/test_chat_stream_dedupe.py`（未跟踪）。设计文档里的行号都是这份工作区实况，提交后需按新行号重新对位（符号名不变）。
2. 确认基线：在 HEAD 上跑 `python3 -m pytest` 与 `tests-ui/ui_e2e.py`，记下既有失败项（已知：`test_tool_face_consistency` 的跨测试污染），作为后续对照。

### 阶段 1 · 记录层（domain）— FR-016、FR-017、FR-019

1. `conversation_log._ensure_table`：`CREATE TABLE` 加 `format TEXT NOT NULL DEFAULT ''`；`PRAGMA table_info` 判断后 `ALTER`。
2. `log_conversation(format: str = "text")`，INSERT 带列；默认值保证十个既有调用方零改动。
3. `record_voice_inbound`：`log_conversation(..., attachments=attachments or None, format=format)`；去掉 `text[:2000]`。`submit_voice_channel_message(format=…)` 透传。
4. 提示行拼装从 `submit_voice_channel_message` 原样搬到 `rich_content.compose_attachment_hint(atts)`，原处改为调用（行为不变）；`strip_attachment_hint(text, atts)` 为其确定性求逆。
5. `rich_content.py`：`FORMAT_TEXT/FORMAT_MARKDOWN`、`normalize_format(raw) -> (format, note|None)`、`attachment_views(atts, instance_id) -> list[dict]`、`local_image_paths(markdown) -> list[str]`。
6. `read_channel_page(conversation_id, *, after_id=0, before_id=0, limit=80) -> (rows, has_more)`；`read_conversation` 不动。
7. `_send_app_group`、`_send_voice_local` 两处出站写入去掉 `text[:2000]`（随阶段 4 接线，此处先不改）。

测试：`tests/test_rich_message_record.py`——加列幂等；`format` 缺省为 `text`；存量行读出 `format==''`；入站带附件时账本 `attachments_json` 非空且 `text` 仍含提示行；`strip_attachment_hint` 只剥尾部且与拼装互逆；`normalize_format` 三类取值；`attachment_views` 的 `url` 三级解析；`local_image_paths`。

### 阶段 2 · 模型读侧护栏 — FR-018、FR-019

1. `domain/lifecycle/scheduler._fetch_stream_msgs` 的 conversation_log 回退分支：`platform IN ('voice','app')` 的行 `text[:2000]`（SELECT 加列 `platform`）。
2. 其余读取方核对一遍已有截断（`sense_conversation` 300、`read_window_context` 200、`read_recent_sent_from_db` 200、控制台预览 60）——只核对不改。

测试：扩 `tests/test_chat_stream_dedupe.py`——voice 行 3,000 字在流水里被截到 2,000；feishu 行不截。

### 阶段 3 · 事件载体与流式格式 — FR-002

1. `web_voice.notify_agent_voice_reply(instance_id, text, format="text", attachments=None)`：事件带两键（缺省行为不变）；`_record_history` 仍记全文。
2. `tool_stream.TextFieldSentenceStream.pop_sentences(strip: bool = True)`：`strip=False` 时片段保留空白。
3. `agent._maybe_voice_early_speak`：喂片段后、吐句前，在 `"text":` 之前的原始前缀上嗅探 `"format"\s*:\s*"(\w+)"`（找到即定格）；`_notify_voice_reply_delta(text, fmt)` 事件带 `format`；`markdown` 走 `pop_sentences(strip=False)`。纯文本分支逐行不变。
4. `mac-app/src/cloud_voice.rs`：`"agent_reply"` 分支补 `ts` 后 `emit_raw`。

测试：扩 `tests/test_tool_stream.py`（`strip=False` 保留换行、`emitted_chars` 记账不变）；新 `tests/test_rich_message_stream.py`（格式在前→首增量带 markdown；格式在后→之前为 text；未写→text；正文里含 `"format"` 字样不误判；`agent_reply` 事件形状）；`cd mac-app && cargo check`。

### 阶段 4 · 作者契约与通道投影 — FR-001、FR-003、FR-004、FR-005、FR-024 至 FR-030、FR-033（作者侧）

1. `attachments.py`：`mime_from_ext(ext)`、`kind_from_ext(ext)`；`action_tools._register_local_attachments` 改引，补音频，记录 `size`，返回 `(atts, failed)`。
2. `interfaces/ingress/markdown_post.py`：`build_markdown_post`、`split_markdown_blocks(md, max_bytes)`（围栏外空行切）、`external_images_to_links(md)`。
3. schema：`format` 排首位（类型 string、默认 text、说明见契约 §1）；主描述追加格式与通道说明（契约 §3）；`attachments` 说明补一句。
4. `_handle_send_message`：`normalize_format` 一次，写入每个 `per_args["format"]`；汇总带 `format_note`。
5. `_express_one`：取 `_fmt`；`wechat:` 分支发前检查（R-WeChat）；`app:group:` → `_send_app_group(channel, text, attach_files, fmt)`；语音 → `_send_voice_local(…, fmt=)`；飞书直发分支加 `markdown` 子路径（R-Feishu：本机图上传换 image_key → 外部图改链接 → 分块 → `post`；沿用 `_send_segments_in_loop` 与私聊 `<at>` 剥离）。
6. `_send_voice_local(…, fmt)`：`markdown` → 不合成、不取提前播报偏移、不登记回声基准；`notify_agent_voice_reply(iid, text, fmt, views)`；`log_conversation(text=<全文>, format=fmt, attachments=…)`；回执按契约 §5。`text` 路径不改。Markdown 里的本机图片并入附件登记（R-MarkdownImages）。
7. `_send_app_group(…, fmt)`：自己账本与 `submit_voice_channel_message(format=fmt)`；事件 payload 带 `format`；群房投影见阶段 5。
8. 回执统一加 `format`；非法取值带 `format_note`。

测试：新 `tests/test_rich_message_channels.py`（契约 §6 全表）；改 `tests/test_express_multi_channel.py:105` 为 `{format, text, channel, attachments, wait_reply}`；回归：`tests/test_express_required_target.py`、`tests/test_feishu_segmented_send.py`、`tests/test_feishu_prefix_refactor.py`、`tests/test_attachment_multimodal.py`。

### 阶段 5 · 投影端点与媒体 — FR-007（后端侧）、FR-013 至 FR-017、FR-020 至 FR-023（服务端）、FR-032

1. `_handle_voice_channel_history`：解析 `before/limit`；通道解析不变；`read_channel_page`；行 → MessageView（`format` 省略规则、`attachments` 视图、`strip_attachment_hint`）；`meta` 投影不动；响应加 `has_more/oldest_id`。
2. `app_config_routes.get_group_messages`：同一投影函数产出 MessageView（PRAGMA 回退选列）。
3. `_handle_voice_upload`：所有类型登记附件；`_UPLOAD_EXTS` 补音频；`kind` 四种；响应加 `size`。`_handle_voice_upload_read`：`web.FileResponse` + `mime_from_ext`。
4. 新路由 `GET /app/vendor/{name}`（白名单 `markdown-it.min.js`，长缓存）。
5. 新路由 `POST /internal/voice/attachment_open`；`platform_compat.open_with_system_app(path)`。
6. `get_attachment_raw` 不改；端点测试覆盖编码 id 可路由（D-08 待证项），不通过则加 `?id=` 别名路由。

测试：新 `tests/test_rich_message_endpoints.py`（投影形状与键省略规则；游标三态与 1,000 行全量取回无重复；翻页期间插入不影响；Range 206/416；编码 id；`attachment_open` 200/403/双实例；vendor 白名单 404）；扩 `tests/test_channel_projection_meta.py`（`media/card/silent` 不变）；回归：`tests/test_shell_silent_flush_isomorphic.py`、`tests/test_shell_voice_event_instance_guard.py`、`tests/test_attachment_multimodal.py`。

### 阶段 6 · 页面 — FR-002、FR-006 至 FR-015、FR-020 至 FR-023、FR-031、FR-033

0. **先抓基线**：`ui_e2e.py` 加 `--legacy-baseline capture`，用只含存量行的种子在改动前的页面上抓 `#msgs` DOM 快照。
1. vendor：复制 `markdown-it.min.js` + 许可文件；`index.html` 在内联脚本前加 `<script src="/app/vendor/markdown-it.min.js?v=14.1.1">`；初始化 `html:false, linkify:true, breaks:true, typographer:false`。
2. `renderMessageBody(el, view)`：
   - `view.format` 缺失 → 存量分支（原代码原样搬入）。
   - `text` → `textContent` + 结构化附件卡。
   - `markdown` → 渲染规则：链接只放行 http(s)（其余按文字输出）；本机图片按 `path` 命中本条附件记录则用其 `url`，未命中给「无法显示的图片」占位；其余地址输出折叠块（域名、无 `<img src>`）；点击才插入 `<img>`，失败退化为链接；代码块加复制按钮（`navigator.clipboard`，回退 `execCommand`）；未闭合围栏的尾部暂扣；未知语言的围栏块显示语言角标。
3. 附件卡：图片网格 + 缩略图 + 放大查看层（本条消息内切换，Esc/遮罩退出）；视频 `<video controls playsinline preload="metadata">`，`error`/8 秒超时 → 文件卡；音频与文件卡（类型色块、文件名、大小、「交给系统应用打开」→ `attachment_open`）；`url` 为空的记录显示「文件已不在本地」。上传侧 `attKind` 扩四种。
4. 实时：`case "reply_delta"` 按 `format` 分流（markdown 累计 `replySrc` 后 `requestAnimationFrame` 合并重渲染；途中格式变化则用累计源码整体纠正）；`case "agent_reply"` → `replySetText(text, format, attachments)`，同文防重比较源码；`markReplyCut` 追加在渲染结果之后。
5. 五处入口改走 `renderMessageBody`：`_histMsgEl`、`tickHist` 两处、实时气泡、`_grpMsgEl`。
6. 历史与滚动：状态机与算法按 history-pagination §3（自动向上翻页 + 锚点校正 + 到头提示 + 失败重试 + 首屏未溢出续载 + 保留顶部按钮兜底）；贴底才自动跟随；不贴底时「↓ 新消息」。
7. 链接点击：拦截默认导航；`TAURI_MODE` → `shellCall({cmd:"open_url", url})`；否则 `window.open(url,"_blank","noopener")`。
8. 主题：新增元素在 light/dark 两套变量下都要有取值（`tests-ui` 第②关截图自查）。

测试：`node --check`（第①关）；`ui_e2e.py` 第⑤关——种子含：排版 3 条（表格/代码/链接/列表）、图片 3 条（本机 Markdown 图、多图附件、外部图）、视频 3 条（mp4、mkv、缺失文件）、链接 3 条、文件 3 条（pdf/mp3/大文件名）、存量行若干、1,000+ 行；断言：无原始格式符号、外部图折叠且点击前外部请求 0、点击后加载、`<video>` 存在与 `error` 回退、放大层可开可切、代码复制内容正确、20 条注入样例零执行、存量 DOM 快照与基线逐字节相等、滚到顶出现「已经到最早了」且锚点偏移 0、失败重试胶囊。

### 阶段 7 · 文档与收尾 — Constitution 第 6 项

1. `specs/mac-app-ui-detail.md` §2.3B：改「小满·长文」行，补「小满·排版（Markdown）」「附件·图片/视频/音频/文件」「外部图片」行。
2. `specs/mac-app-module-map.md` §4：新增 C8 行。
3. `tests-ui/README.md`：四关表加第⑤关与 `--legacy-baseline` 用法。
4. 全量验证（见下）；真实窗口验收（quickstart §4）由 zhp 执行或授权代做。

## 需求追溯（FR → 阶段 → 证据）

| FR | 阶段 | 证据 |
|---|---|---|
| FR-001 格式选项默认 text | 4 | `test_rich_message_channels.py` schema 断言 |
| FR-002 流式以最终格式为准 | 3、6 | `test_rich_message_stream.py`；SC-007 人工记录 |
| FR-003 说明：不朗读 | 4 | schema 说明文本断言 |
| FR-004 说明：通道支持 | 4 | 同上 |
| FR-005 非法取值 | 4 | `normalize_format` + 回执 |
| FR-006 渲染元素 | 6 | 第⑤关 |
| FR-007 链接系统浏览器 | 5、6 | 第⑤关（拦截导航）+ quickstart §4-5 |
| FR-008 代码复制 | 6 | 第⑤关 + quickstart §4-6 |
| FR-009 不折叠不截断 | 1、6 | `test_rich_message_record.py`（全文入库）+ 第⑤关 |
| FR-010 本机图片直接显示 | 4、5、6 | `attachment_views` + 第⑤关 |
| FR-011 外部图片折叠 | 6 | 第⑤关外部请求计数 |
| FR-012 缩略图/放大/切换 | 6 | 第⑤关 |
| FR-013 视频内嵌/回退 | 5、6 | Range 测试 + 第⑤关 + quickstart §4-1~3 |
| FR-014 音频/文件卡 | 4、5、6 | 端点 + 第⑤关 |
| FR-015 分段读取 | 5 | 206/416 测试 |
| FR-016 记录格式与附件 | 1、5、6 | 记录测试 + 投影测试 |
| FR-017 存量不变样 | 1、5、6 | 键省略规则 + 存量 DOM 快照 + quickstart §3-9 |
| FR-018 模型回看不变 | 1、2 | 流水截断测试 + `sense_conversation` 既有测试 |
| FR-019 全文保存 | 1、2、4 | 记录测试 + SC-009 |
| FR-020 翻到第一条 | 5、6 | 千行取回 + 第⑤关 |
| FR-021 位置不跳 | 6 | 锚点偏移断言 |
| FR-022 到头提示 | 5、6 | `has_more` + 第⑤关 |
| FR-023 失败可重试 | 6 | 第⑤关 |
| FR-024 飞书排版 | 4 | 载荷测试 + quickstart §3-11 |
| FR-025 微信报错 | 4 | 通道测试 |
| FR-026 附件报错正文照发 | 4 | 既有测试 + `attachments_error` 点名 |
| FR-027 纯文本不变 | 全部 | 回归套件 + SC-002 |
| FR-028 多通道独立 | 4 | 通道测试 |
| FR-029 只有 text 朗读 | 4 | `speak` 未被调用断言 |
| FR-030 语音通道 Markdown 上屏入账 | 3、4 | 事件形状 + 账本行断言 |
| FR-031 不可执行/链接限 http(s) | 6 | 20 条注入样例 |
| FR-032 读取范围 | 5 | `attachment_open` 403 + 媒体地址断言 |
| FR-033 带类型围栏块 | 6 | 第⑤关（` ```map ` 样例） |

## Verification Plan *(mandatory)*

- **Focused checks**:
  - 新：`tests/test_rich_message_record.py`、`tests/test_rich_message_stream.py`、`tests/test_rich_message_channels.py`、`tests/test_rich_message_endpoints.py`
  - 扩/改：`tests/test_express_multi_channel.py`、`tests/test_channel_projection_meta.py`、`tests/test_tool_stream.py`、`tests/test_chat_stream_dedupe.py`
  - 回归（纯文本路径不得变）：`tests/test_express_required_target.py`、`tests/test_feishu_segmented_send.py`、`tests/test_feishu_prefix_refactor.py`、`tests/test_voice_barge_cut.py`、`tests/test_web_voice.py`、`tests/test_shell_silent_flush_isomorphic.py`、`tests/test_shell_voice_event_instance_guard.py`、`tests/test_attachment_multimodal.py`、`tests/test_doubao_tts.py`
  - 文档检查：契约文件与 schema/事件/响应逐项对得上（契约测试即检查）
- **Python checks**: 先跑上面的聚焦集合；再对改动文件 `python3 -m compileall`；最后全量 `python3 -m pytest`，与阶段 0 记下的既有失败项对照，不新增失败。ruff 不可用（风险表 #8）。
- **Boundary/contract checks**: `tests/test_architecture_layers.py`；`cd mac-app && cargo check`；`node --check`（`ui_e2e.py` 第①关）。
- **Broader checks**: `~/.cache/dl-ui/venv/bin/python3 tests-ui/ui_e2e.py` 五关全过（零 JS 错误门、双主题截图人工自查、存量 DOM 快照相等）；真实应用窗口按 quickstart §4 逐条实点（视频、拖进度、系统浏览器、剪贴板、外部图）——这一项不以 Chromium 结果代替。
- **Acceptance evidence**:

  | SC | 证据 |
  |---|---|
  | SC-001 | 第⑤关五类内容 ×3 全过；quickstart §3-1 |
  | SC-002 | 存量 DOM 快照逐字节相等；quickstart §3-9 三个真实会话 |
  | SC-003 | `test_rich_message_channels.py`（Markdown 不合成）；quickstart §3-10 |
  | SC-004 | quickstart §4-2/8 真实窗口计时 |
  | SC-005 | 载荷测试；quickstart §3-11 飞书实收 |
  | SC-006 | 第⑤关注入 20 条零执行、外部图零请求 |
  | SC-007 | quickstart §3-10 的 10 条记录（≥9 条首句正确） |
  | SC-008 | 端点测试千行到头；第⑤关连续 10 次翻页锚点偏移 0 |
  | SC-009 | 记录测试 + quickstart §3-6 |
  | SC-010 | `ui_e2e.py` 全过 + quickstart §4 |

## Complexity and Risk Tracking

| Exception or Risk | Why Needed | Mitigation and Verification |
|---|---|---|
| #1 zhp 未提交改动与本特性重叠：计划要动的文件里 14 个已在改动范围内（见阶段 0 清单；`action_tools.py` 373 行、`agent.py` 207 行） | 同一批文件他在改，且改动量大 | **2026-12-05 已解除**：zhp 回复「搞」= 同意在其 WIP 之上叠改（T002 闸门通过）；实现只做定点编辑、每阶段跑回归、不 `git add -A`；提交仍需他批准 |
| #2 模型不一定先写 `format` → 首句排版正确率（SC-007）不达标 | 流式只能依据已到达的参数 | 契约已定义后到的纠正路径（全文到达时一次性纠正，US1-3）；quickstart 记录 10 条实测；若 <9/10，后续把 `format` 提为 `required`（本期不做，改动面小） |
| #3 WKWebView 的视频编码支持、`navigator.clipboard` 写入未在本机自动化覆盖 | `tests-ui` 是 Chromium | `<video>` 用 `error`/超时兜底成文件卡；复制有 `execCommand` 回退；quickstart §4 真实窗口实点是放行条件 |
| #4 附件 id 含 `:` 与 `/`，编码后的路由从未在仓库里走过 | `attachment_id = f"{source}:{source_key}"` | 端点测试第一项就测编码 id；不通则加 `?id=` 别名路由（同一处理器，一处改动） |
| #5 飞书 30KB 上限来自官方文档检索摘要；`md` 标签部分样式需新客户端 | 文档未逐字复核 | 实现时以官方「发送消息」页面复核并写进 `markdown_post.py` 注释；分块预算留余量；超限单块明确报错不静默截断 |
| #6 语音/群通道的自动 @ 替换会产出 `<at>` 标签（既有 wart） | 非飞书通道用不上该标记 | Markdown 在非飞书通道沿用朗读侧同款剥离；纯文本维持现状（FR-027）；记录在 research §4-6，不在本期扩大 |
| #7 读页函数落在 `domain/lifecycle/conversation_log.py`（domain 内的 persistence 既有先例） | 该模块已持有本表全部 SQL；拆出会造成双属主 | 新函数只读、参数化 SQL、不引入新的 I/O 形态；`test_architecture_layers.py` 通过；记录为对「domain 不含持久化」原则的局部例外 |
| #8 ruff 未安装 | 环境现状 | `compileall` + pytest 代替；不为此加依赖；如 zhp 希望启用 ruff，另起任务 |
| #9 AGENTS.md/CLAUDE.md 指向的 `docs/*` 治理文档磁盘上不存在 | 仓库已知状况 | 文档改动落在实际存在的 `specs/` 与 `tests-ui/README.md`；不向缺失文件追加 |
| #10 壳与引擎需同包发版，否则 Markdown 在旧壳里先显示为符号 | Rust 事件桥只转 `type/text` | 1 行 Rust 改动 + `cargo check`；页面按缺 `format` 键退纯文本；重开窗口从账本投影恢复 |
| #11 滚动规则改变影响纯文本消息（翻旧消息时不再被拽到底） | US6-5 明确要求 | 属 spec 要求的行为，非回归；贴底观看时与现状一致；第⑤关与 quickstart §3-8 验证 |
| #12 存量 uploads 端点改 `FileResponse` 后，点旧视频卡会在浏览器里播放而非下载 | 统一分段读取 | 卡片外观不变（SC-002 只比显示）；行为只会更好；如 zhp 不接受，可对无 `format` 的记录保留整读 |
| #13 既有 bug（小满发出的附件不显示）在切片 A 之前，群房里的附件卡也应实测确认 | `_grpMsgEl` 调 `attachCards(el, text, null)` → 卡片地址 `instance=` 为空 → 服务端按**默认实例**的 uploads 根校验；非默认实例的文件会被 403 | 切片 A 把群房也接到统一渲染入口（地址取自 MessageView 的 `url`，按实例解析）；第⑤关加一条群房用例；实测结论回写本表。**2026-12-05 化解面已落地**：`_grpMsgEl` 改走 `renderMessageBody`，卡片地址只消费服务端投影的 `att.url`（raw 端点按登记记录寻址，不再依赖页面拼 `instance=`）；真实窗口实测仍归 T058 |
