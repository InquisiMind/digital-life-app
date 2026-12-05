# Research: 富消息渲染（007-rich-message-rendering）

**Date**: 2026-12-04 · **Status**: 已定稿（供 plan.md 引用）
**Input**: [spec.md](spec.md) v2 · 代码精读（行号为 2026-12-04 工作区实况，含 zhp 未提交改动）· 外部文档核对

本文只回答「怎么做、为什么这么做、依据是什么」。做什么见 spec.md，落点与顺序见 [plan.md](plan.md)，字段形状见 [contracts/](contracts/)。

---

## 0. 结论一览

| # | 决策 | 一句话理由 |
|---|---|---|
| D-01 | 渲染库用 markdown-it 14.1.1（MIT），把现成的浏览器包放进 `app-shell/vendor/`，引擎加一条白名单路由提供 | 仓库已有同版本包；无构建步骤；链接/图片校验有现成渲染钩子 |
| D-02 | 流式阶段靠「参数先于正文到达」识别格式，识别不到就按纯文本、全文到达时纠正 | 与 FR-002 逐字对应；不改模型调用协议 |
| D-03 | Markdown 增量按原样带空白下发，前端用累计源码整体重渲染 | 现有句子流会 `strip` 掉换行，列表/表格会被粘死 |
| D-04 | 账本新增 `format` 列（空串=存量），不迁移数据 | 格式是一等属性；塞进 `meta_json` 会被现有投影当成静默注入 |
| D-05 | 账本存全文；模型回看在读取处截断 | FR-019 的字面要求；三处写入截断点明确、读取方都已各自截断 |
| D-06 | 入站附件写进账本结构列；显示投影按「重新拼回提示行再剥掉」去掉正文里的提示行 | 模型读到的文本一字不改；窗口不再靠正则抠正文 |
| D-07 | 历史翻页用消息 id 游标（`before`），专用读页函数 | 现状只取最近 200 行；id 自增且各实例库独立 |
| D-08 | 媒体读取统一走 `web.FileResponse`（已支持 Range），MIME 表收口成一份 | 分段读取是视频拖进度的前提；现在 mp4 被当 octet-stream 整读 |
| D-09 | 外部图片由前端规则折叠：引擎同源的两个媒体路径之外一律视为外部 | 点击前零对外请求可被自动化断言 |
| D-10 | 链接：壳模式走既有 `open_url` 桥，浏览器模式 `window.open` | `main.rs` 已做 http(s) 校验，不新增壳命令 |
| D-11 | 「交给系统应用打开」由引擎端点校验后调系统 `open` | 仓库已有同类先例；不改 Rust |
| D-12 | 壳事件桥把 `agent_reply` 改为整包转发（1 处 Rust） | 现在只转 `type`+`text`，格式/附件在壳模式下会被丢 |
| D-13 | 飞书投影：`post` + 单个 `md` 段落；本机图片先上传换 image_key，外部图片退化为链接；按块切分控 30KB | 飞书官方文档 2026-12-04 复核 |
| D-14 | 微信：Markdown 在发网络请求之前就返回明确报错 | zhp 拍板「直接报错，不转换」 |
| D-15 | 应用群通道同样支持 Markdown（记账+广播都带格式） | US5-7「群房与单聊同一显示规则」 |
| D-16 | 语音通道收到 Markdown：不合成、不登记回声基准，照常上屏落账并计为已发送 | FR-029/FR-030 |
| D-17 | 前端五个渲染入口收敛为一个 `renderMessageBody`，存量行走原路径 | 同一条消息活窗与回放必须长得一样 |
| D-18 | 滚动规则：贴底才自动跟随；翻旧消息时新消息只给提示；向上翻页锚定不跳 | US6 的五条验收 |
| D-19 | 视频用 `<video>` 内嵌，`error` 事件兜底成文件卡 | 不靠猜编码表；真实窗口必须实点 |
| D-20 | 验证载体：pytest 契约测试 + `tests-ui` 新增第⑤关 + 真实壳验收清单 | 沿用仓库四关标准 |

---

## 1. 现状诊断（为什么「渲染弱」）

三处缺口，对应 spec 的「消息是字符串」根因：

1. **呈现层**：气泡直接 `bub.textContent = text`（`index.html:3678/4995/4713`），没有任何排版渲染；无 `<video>`、无链接化、无人机图片放大。
2. **协议层**：消息 = `str`。入站附件由通道入口拼进正文（`domain/lifecycle/conversation_log.py:279-289`，形如 `[附件·图片] 名字（attachment_id=…） → 路径`），前端再用正则从正文抠（`index.html:4797-4818 attachCards`）。
3. **投影层**：
   - `channel_history` 只回 `id/direction/text/sender_name/created_at/meta`（`voice_ws_routes.py:982-992`），**不带账本里已有的 `attachments_json`**。后果：小满经 `send_message(attachments=…)` 发出的图片/视频在单聊窗口里从不显示（出站正文没有提示行，正则也抠不到）。
   - 该接口固定 `read_conversation(platform="voice", limit=200, offset=0)`（`:943`），「查看更早」只是在这 200 行内分页（`index.html:5001-5043`）。
   - 出站正文写入时 `text[:2000]`（`action_tools.py:2891`、`:2708`），入站同样（`conversation_log.py:169`）——显示用的就是这份被截断的文本。
   - 壳模式下事件桥只转发 `agent_reply` 的 `type/text`（`mac-app/src/cloud_voice.rs:1342 emit_ev`），`reply_delta` 走 `_ => emit_raw`（`:1374`）整包转发。

另有两个现状被本设计依赖，记录在此：打包后的壳窗口加载的是引擎页面 `http://127.0.0.1:{port}/app`（`main.rs:547`，`WebviewUrl::External`），不是内置资源；`/api/app/attachments/{aid}/raw`（`app_config_routes.py:968`）已用 `web.FileResponse`，但**前端目前无人调用**（全仓库只有路由注册一处）。

---

## 2. 逐项决策与依据

### D-01 渲染库：markdown-it 14.1.1，本地 vendor

- **事实**：`interfaces/web/employee-console/node_modules/markdown-it/dist/markdown-it.min.js`（123,524 字节，文件头 `/*! markdown-it 14.1.1 … @license MIT */`，UMD，全局名 `markdownit`，含 linkify-it 等依赖）。业务页已有 vendor 先例：`business/teamwork/web/vendor/marked.min.js`、`business/consulting/web/customer/vendor/marked.min.js`。
- **做法**：复制为 `interfaces/web/app-shell/vendor/markdown-it.min.js` + 同目录放 `markdown-it.LICENSE`（MIT 要求随副本保留版权与许可声明）；引擎新增 `GET /app/vendor/{name}`，白名单只放行这一个文件，长缓存；页面用 `<script src="/app/vendor/markdown-it.min.js?v=14.1.1">` 引入。app-shell 是无构建的单文件页面，由 `/app` 路由整文件提供（`voice_ws_routes.py:88-92`），没有静态目录路由，所以必须加这一条。
- **初始化参数**：`html:false`（网页标记一律转义显示）、`linkify:true`（裸网址成链接，仍过 D-10 校验）、`breaks:true`（单换行即换行，与纯文本气泡的 `white-space:pre-wrap` 观感一致）、`typographer:false`。
- **否决项**：
  - *marked*：业务页在用，但链接/图片校验要改渲染器内部，且与员工控制台（markdown-it）形成两套。
  - *手写 `_mdHtml`*（`index.html:4924`，人设卡专用）：不支持表格/围栏代码，扩展即重造。
  - *服务端渲染*：要新增 Python 依赖、前端无法增量渲染、接口与呈现耦合。

### D-02 流式格式识别：参数先于正文 → 首句即正确；后到 → 全文纠正

- **现状**：`infrastructure/ai/agent.py:1178-1247 _maybe_voice_early_speak` 只处理 `tool_index==0 && name=="send_message"`；`TextFieldSentenceStream.feed(args_fragment)` 累积原始参数 JSON，`safe_text_prefix` 解码 `text` 最长安全前缀（`tool_stream.py:29-61`），按句吐 `reply_delta`。
- **做法**：
  1. 工具 schema 把 `format` 排在 `text` 之前（模型通常按 schema 顺序写参数）。
  2. 每次喂片段后、吐句之前，在**`"text":` 之前的原始参数前缀**里找 `"format"\s*:\s*"(\w+)"`；找到即为定格，找不到按 `text`。只在前缀里找，可避免正文里出现 `"format":"…"` 字样时误判（JSON 字符串内的引号带反斜杠，本就匹配不上，双重保险）。
  3. `reply_delta` 事件带 `format`；`agent_reply` 带最终 `format` 与附件，前端以全文为准重渲染。
- **为什么够用**：这正是 FR-002 的两种情形。格式先到 → 首句起正确（SC-007 的 ≥9/10）；格式后到 → 全文到达时一次性纠正。不依赖模型「一定会按顺序写」，也不改工具调用协议。
- **假设与风险**：模型是否稳定先写 `format`，只有实测能回答（SC-007）。若实测偏低，后续可把 `format` 提为 `required`——本期不做，记入 plan 风险表。

### D-03 Markdown 增量保留空白

- `pop_sentences()` 里 `sentence = self._pending[:cut].strip()`（`tool_stream.py:118`），换行在句界被吃掉。纯文本气泡这样无妨（现状如此），但 Markdown 的段落/列表/表格靠空行与行首符号区分。
- **做法**：给 `pop_sentences` 加 `strip: bool = True` 参数；Markdown 走 `strip=False`，块按原样下发；前端为当前回复累计源码（`replySrc`），每个增量到达后用源码整体重渲染。3,000 字源码重渲染一次在毫秒级，用 `requestAnimationFrame` 合并即可。
- **纯文本路径零改动**：默认参数保持原行为，朗读/回显基准/提前播报偏移的记账不变。
- **细节**：未闭合的围栏代码块在流式中会先以符号形态闪现。前端渲染前把「最后一个未闭合围栏起」的尾部暂扣，闭合后再出现。

### D-04 账本格式列：`format TEXT NOT NULL DEFAULT ''`

- **事实**：`conversation_log._ensure_table`（`conversation_log.py:443-480`）已有两列靠 `PRAGMA table_info` + `ALTER TABLE ADD COLUMN` 补列的先例（`meta_json`、`attachments_json`）。`channel_history` 投影把 meta 里除 `media/card` 外的键一律塞进 `silent`（`voice_ws_routes.py:979-981`），前端据此走静默注入渲染（`index.html:4977-4982`）。
- **做法**：新增 `format` 列，取值 `''`（存量）| `text` | `markdown`；`log_conversation(format=…)` 默认 `text`；不回填存量。
- **否决 `meta_json`**：格式是 spec Key Entities 的一等属性；放进 meta 必须同时改投影的 `silent` 归并逻辑，否则一条 Markdown 消息会被当成静默注入块渲染。

### D-05 全文入库、读时截断

写入侧现状（只有这三处截断）：

| 位置 | 方向 | 现状 |
|---|---|---|
| `action_tools.py:2891` `_send_voice_local` | 出（语音） | `text[:2000]  # 截断防 prompt 膨胀` |
| `action_tools.py:2708` `_send_app_group` | 出（群） | `text[:2000]` |
| `conversation_log.py:169` `record_voice_inbound` | 入（语音/群） | `text[:2000]` |

其余写入方（飞书出站 `:1279`、微信出站 `:3092`、ingress 入站 `handler.py:761/828`、广播、onboarding）都存全文。

读取侧现状：

| 读取方 | 用途 | 现有截断 |
|---|---|---|
| `sense_tools.py:419` sense_conversation | 模型回看 | 每条 300 字（`:424`） |
| `conversation_log.py:666` read_window_context | 事件附带上下文 | 每条 200 字（`:694`） |
| `conversation_log.py:607` read_recent_sent_from_db | 最近发出 | 每条 200 字 |
| `scheduler.py:344` `_fetch_stream_msgs`（conversation_log 回退分支） | 近期流水注入 + 发送前拦截 | **无截断**（此前靠写入截断兜底） |
| `app_config_routes.py:1476/1533/1625` | 控制台预览 / 群房消息 | 预览 60 字；群房全文 |

- **做法**：三处写入截断删除；`_fetch_stream_msgs` 的 conversation_log 回退分支加读取上限 2,000 字，**只对 `platform IN ('voice','app')` 的行生效**（这两族以前就是写入时截到 2,000，读时上限对旧行是空操作；其他平台从未截断，保持不截）。
- **否决「另存一份显示副本列」**：FR-019 写明「截断只发生在供模型回看的读取时」；两份正文还会让「哪份是事实」重新变成问题。

### D-06 入站附件入账本 + 显示投影剥提示行

- **现状**：`submit_voice_channel_message` 把附件拼成提示行进 `text_out`（供模型感知路径），`record_voice_inbound` 把 `attachments` 交给 `messages` 表的 `record_inbound`（`conversation_log.py:150-159`），但随后 `log_conversation(...)` **没有传 attachments**（`:164-172`）——账本的 `attachments_json` 对入站恒为 `[]`。
- **做法**：
  1. `record_voice_inbound` 调 `log_conversation` 时带上 `attachments` 与 `format`。
  2. 提示行的拼装抽成单一函数 `compose_attachment_hint(atts)`（从 `submit_voice_channel_message` 原样搬出，行为不变），其逆运算 `strip_attachment_hint(text, atts)`：按结构化附件**重新拼出提示行**，正文以它结尾则剥掉。确定性求逆，不是模糊正则。
  3. 模型读到的文本不变（账本 `text` 仍含提示行，事件 payload 不变）——FR-018 / US5-5。
- **存量行**：没有结构化附件、`format=''` → 走前端原路径（正则抠提示行），显示与改造前一致（FR-017）。
- **存量行里已经落了附件的**（2026-11-10 之后小满经 `send_message(attachments=…)` 发出的图片/视频/文件）：`format=''` 但 `attachments_json` 非空——投影照常给出 `attachments`，页面按结构化附件卡显示。**这是 zhp 2026-12-04 确认的既有 bug**：写入侧 2026-11-10 接了（`action_tools.py:2882-2894`，注释「→对话窗口附件卡」），读取侧从未接（`channel_history` 不带、`agent_reply` 只有 `text`、正则抠不到），回执 `sent:true` 不提附件，模型以为发到了。plan 的切片 A 先修它。

### D-07 历史游标：id

- `id INTEGER PRIMARY KEY AUTOINCREMENT`（`conversation_log.py:454`），各实例库独立自增；页面已有「切实例游标归零」的约定（`index.html:5019`）。现有 `read_conversation` 按 `created_at DESC LIMIT/OFFSET`（`:584`）。
- **做法**：新增专用函数 `read_channel_page(conversation_id, *, after_id=0, before_id=0, limit=80)`：`after` 取 `id > after` 升序；`before` 取 `id < before` 降序再翻转；多取一行判 `has_more`。`read_conversation` 原样不动（五个调用方零影响）。
- **否决 offset 翻页**：翻页期间有新消息落库会错位/重复；id 游标无此问题，且命中主键。

### D-08 媒体读取：FileResponse + 统一 MIME 表

- **事实**：aiohttp 3.14.3 `web_fileresponse.py` 的 `prepare` 处理 `If-Range`（:315）、Range 解析含后缀范围（:346）、416 带 `Content-Range: bytes */size`（:328-373）、206（:378）、`Accept-Ranges: bytes`（:403）。
- **现状**：`_handle_voice_upload_read` 整文件 `p.read_bytes()`，MIME 表无 mp4（`voice_ws_routes.py:733-738`）→ 视频拖进度必须整文件下载、且以 octet-stream 送达。MIME/类型判定散在三处（同文件 `_UPLOAD_EXTS`:581、`_handle_voice_upload`:680 的 kind、`action_tools._register_local_attachments`:2642-2660）。
- **做法**：
  1. `infrastructure/persistence/instance/attachments.py` 增 `mime_from_ext(ext)`（与既有 `ext_from_mime` 互逆），三处判定都改引它。
  2. `_handle_voice_upload_read` 改 `web.FileResponse`（沿用显式 Content-Type）。
  3. 上传时**所有**类型都登记附件账本（现在只有图片登记，`voice_ws_routes.py:680-707`），`_UPLOAD_EXTS` 补音频扩展名，`kind` 扩为 `image|video|audio|file`。
  4. 投影里的 `url` 解析顺序：有 `attachment_id` → 附件 raw 端点；否则路径在本实例 `uploads/` 内 → uploads 端点；否则 `url` 为空串（卡片不可点）。
- **待证**：附件 id 形如 `upload:20261204/121212-foo.png`（`attachments.py:184`），URL 编码后含 `%2F`。aiohttp 对匹配值做 `_unquote_path_safe`（`web_urldispatcher.py:486/1269`），理论上可行，但仓库里还没有人走过这条路——端点测试必须覆盖编码 id；若路由不认 `%2F`，回退方案是同处理器加一条 `?id=` 查询参数别名路由。

### D-09 外部图片折叠

- 判定只在「图片地址是否指向引擎自己的媒体路径」：`/api/app/attachments/…`、`/internal/voice/uploads?…` 为本机；其余（含 `file:`、`data:`、任意绝对/相对路径）一律外部。本机路径写在 Markdown 里时（`![图](/Users/x/a.png)`），必须能在**本条消息的附件记录**里按 `path` 匹配到，才换成记录里的 `url` 显示；匹配不到显示「无法显示的图片」占位（US2-6）。
- 外部图渲染为 `<button class="extimg">`（显示域名），不输出 `<img src>`；点击才插入 `<img>`。Playwright 用 `page.route` 统计并中止外部请求，点击前必须为 0（SC-006）。

### D-10 链接打开

- 渲染层：`link` 规则只放行 `http:`/`https:`（`new URL()` 解析后判协议），其余协议把链接文字按纯文本输出（不可点，US9-2）。
- 点击层：拦截默认跳转；`TAURI_MODE` 下 `shellCall({cmd:"open_url", url})`（`index.html:4371-4386`）——Rust 端 `main.rs:913-925` 已校验只收 http(s)；浏览器模式 `window.open(url,"_blank","noopener")`。

### D-11 交给系统应用打开：引擎端点

- 先例：`application/api/system_routes.py:1706` 在引擎里 `Popen(["open","-R",…])` 在访达揭示导出包。
- **做法**：新增 `POST /internal/voice/attachment_open`，body `{instance, attachment_id? , path?}`；校验「已登记附件，或路径在本实例 `uploads/` 内」（FR-032 同范围）→ `infrastructure/platform_compat.py` 增 `open_with_system_app(path)`（该模块是仓库约定的平台分支唯一收口：macOS `open` / Linux `xdg-open` / Windows `start`）。参数列表调用、不经 shell。
- **否决新增 Rust `open_path` 命令**：需要重建壳并复制一份路径白名单到 Rust；且 `<a download>` 在 WKWebView 不可靠（`system_routes.py:1690` 注释已实证），不能靠下载代替。

### D-12 壳事件桥

- `cloud_voice.rs:1342`：`"agent_reply" => emit_ev(&app,"agent_reply",&text)`，`emit_ev` 只组 `{"type","text","ts"}`（`:178-181`）。新引擎发出的 `format/attachments` 在壳模式会丢，前端只能按纯文本显示。
- **做法**：该分支改为补 `ts` 后 `emit_raw(&app, v)`（`emit_raw` 已存在，`:183`）。前端对缺 `format` 的 `agent_reply` 按 `text` 处理——旧壳配新引擎时 Markdown 会先显示为符号、重开窗口后从账本投影恢复正确；壳与引擎同包发版，此降级只在混版时出现。
- `reply_delta` 走 `_ => emit_raw`（`:1374`），已整包转发，无需改。
- 可验证性：`cargo`/`rustc` 在 `~/.cargo/bin`，`mac-app/target` 已有 debug/release 产物，实现期跑 `cargo check`。

### D-13 飞书投影

**官方文档（2026-12-04 复核，`create_json.md` 官方 Markdown 版）**：
- 富文本 `post` 的 `md` 标签：「支持 CommonMark 0.31 + GFM 常用语法，包括表格、任务列表、删除线、自动链接等能力。除此之外，飞书还额外支持 @ 用户、@ 所有人和图片等扩展语法。」
- 「`md` 标签会独占一个或多个段落，不能与其他标签在同一行。」
- 图片：「`![alt](img_v3_xxx)` … 链接地址只需要传图片 Key 字符串」——只认飞书 image_key。
- 不支持：Setext 标题、缩进代码块、任意 raw HTML、邮箱自动链接；表格不可嵌套、表格内不可放图；表格/引用前后必须空行。
- `@` 语法：`<at user_id="ou_xxx"></at>`（现有自动 @ 替换产出的正是这个形态，`action_tools.py:720`）。
- 请求体上限：文本 150KB、富文本/卡片 30KB（来自官方「发送消息」文档的检索摘要，实现时以官方页面再核一次）。

**现状**：`send_message` 发飞书不走适配器，而是工具内直连 `im/v1/messages`（`action_tools.py:837-1184`），`msg_type:"text"`、按 4,000 字分段（`:1066/1117`）。适配器 `FeishuAdapter.send` 也是纯文本（`feishu.py:431/464`）。

**做法**：
- `interfaces/ingress/markdown_post.py`（纯函数，无 I/O）：
  - `build_markdown_post(md) -> dict`：`{"zh_cn":{"title":"","content":[[{"tag":"md","text":md}]]}}`。
  - `split_markdown_blocks(md, max_bytes) -> list[str]`：只在围栏代码块之外的空行处切；单个块本身超限则不切、由调用方报错。
  - `to_external_links(md)`：把 `![alt](http…)` 改写成 `[alt](url)`（外部图不由本系统抓取，US7-4）。
- 工具内 Feishu 分支：`format=markdown` 时先用 `_send_feishu_file_messages` 同款直连把本机图片传 `im/v1/images` 拿 image_key，源码里对应路径替换成 `![alt](image_key)`；发 `post`；私聊路径沿用 `<at>` 剥离（`:1085-1099`）；分块发送沿用 `_send_segments_in_loop` 的部分成功语义。附件（`attachments=` 参数）仍走既有「文本发完后逐个传文件消息」流程，不变。
- 纯文本飞书路径一字不改（US7-5）。

### D-14 微信：发前报错

- `_express_one` 的 `wechat:` 分支（`action_tools.py:817-823`）在调用 `_send_wechat_clawbot` 之前检查 `format`；为 `markdown` 直接返回 `{"sent":false, "channel":…, "error":"wechat 通道只支持纯文本（format=text），Markdown 不会送达。请去掉 format=markdown 后重发。", "not_sent_reason":"format_unsupported"}`，不触碰网络与 `context_token`。
- 多通道扇出（`_handle_send_message`:436-463）里这一路 `sent=false` 且不带拦截语义 → 其余通道照发，汇总为「已发送到 N/M 个通道」（US8-4）。

### D-15 群通道支持 Markdown

- `_send_app_group(channel, text, attach_files)`（`action_tools.py:2666`）→ 增加 `fmt`：自己账本 `log_conversation(format=fmt)`；广播 `submit_voice_channel_message(format=fmt)` 透传到成员账本与事件 payload（成员 agent 据此知道正文是 Markdown 源码）。
- 群房接口 `GET /api/app/groups/{gid}/messages`（`app_config_routes.py:1596-1655`）目前把 `attachments_json` 原串丢给前端而前端从不读（`index.html` 全文无 `attachments_json` 消费）；改为与单聊同构的 MessageView（带 `format`、`attachments`，`text` 经显示投影）。

### D-16 语音通道收到 Markdown

- `_send_voice_local`（`action_tools.py:2769-2932`）：`fmt=="markdown"` 时跳过 `speak()`、跳过提前播报偏移与回声基准登记（没有声音就没有回声）；`notify_agent_voice_reply(iid, text, fmt, attachments)` 照常；`log_conversation(text=<全文>, format=fmt, attachments=…)`；返回 `sent:true`，`note` 写明「排版内容已显示在对话窗口，未朗读」。
- 纯文本路径逐行不变（含 >800 字只念首句的长文守卫 `:2832-2838`、扬声器关闭只发文字 `:2808-2814`）。
- 等待回复计时：代码里 `awaiting_reply` 闹钟只在飞书直发路径设置（`action_tools.py:1299-1350`），语音通道的纯文本现状即如此；Markdown 与之「一致」即满足 US3-5。
- 流式侧：`_maybe_voice_early_speak` 自 2026-11-10 起本就只推显示不再发声（`agent.py:1238-1245`），Markdown 的增量显示与纯文本同源同路，只是带 `format`。

### D-17 前端统一渲染入口

现状一条消息有五个渲染入口，各自拼装：`_histMsgEl`（回放/更早批次，`:4975`）、`tickHist` 会话中分支（`:4690`）、`tickHist` 非会话分支（`:4703-4715`）、ws `reply_delta/agent_reply`（`:4222-4231`）、群房 `_grpMsgEl`（`:1955`）。

- 新增 `renderMessageBody(el, view)`：`view.format` 缺失 → 存量路径（原代码原样搬入分支，行为不变）；`text` → `textContent` + 结构化附件卡；`markdown` → 渲染 + 结构化附件卡。附件卡/放大查看/视频/文件卡/外部图折叠都只在这一处实现。
- `replySetText(text, format, attachments)` 的同文防重改为比较源码（Markdown 气泡的 `textContent` 不等于源码）。
- 打断标记 `markReplyCut` 在 Markdown 气泡上追加到渲染结果之后（US1-7）。

### D-18 滚动与按需加载

- 现状：`addUserMsg/addAgentMsg/replyAddDelta` 每次都 `scrollTop = scrollHeight`（`:3679/3737/3939`），主人翻旧消息时会被新消息拽到底。
- 规则：
  - **贴底跟随**：距底 < 80px 才自动滚到底；主人自己发送的消息、以及贴底观看时的流式回复照常跟随。
  - **新消息提示**：不贴底时新消息只更新 `#newMsgPill`（「↓ 新消息」），点击滚到底。
  - **向上翻页**：`scrollTop < 120px` 且 `has_more` 且不在加载中 → `GET …&before=<最早已加载 id>&limit=80`；渲染前记录锚点元素（当前最早已渲染消息）的视口位置，前插后按高差补偿 `scrollTop`；批次内图片 `load` 后再做一次锚点校正。
  - **首屏不足一屏**：加载后若内容未溢出且 `has_more`，自动续载直到溢出或到头（否则滚动事件永不触发）。
  - **到头**：顶部插入一次「已经到最早了」，之后不再请求。
  - **失败**：顶部出现「加载更早的消息失败 · 点击重试」胶囊，已加载内容不动。
- 顶部「查看更早的消息」按钮保留为兜底入口（与自动加载同一函数）。

### D-19 视频内嵌与回退

- `<video controls playsinline preload="metadata" src="{url}">`；监听 `error` 事件、以及 8 秒内既无 `loadedmetadata` 也无 `error` 的超时 → 替换为文件卡并注明「无法在窗口内播放」。不维护「哪些编码能播」的猜测表。
- 分段读取靠 D-08。SC-004 的 3 秒出画面/2 秒内跳转只能在真实窗口验证（`tests-ui` 是 Chromium）。

### D-20 验证载体

| 层 | 载体 | 覆盖 |
|---|---|---|
| 域 | `tests/test_rich_message_record.py` | 格式归一、提示行求逆、读页游标、全文入库、存量行语义 |
| 模型读侧 | 扩 `tests/test_chat_stream_dedupe.py` | 读时截断只作用于 voice/app 行 |
| 通道 | `tests/test_rich_message_channels.py` | 语音 Markdown 不合成、微信报错不联网、飞书载荷与分块、非法取值、多通道独立；改 `tests/test_express_multi_channel.py:105` 的参数集断言 |
| 流式 | 扩 `tests/test_tool_stream.py` + `tests/test_rich_message_stream.py` | 空白保留、格式嗅探只认 text 之前的前缀、`agent_reply` 事件带格式与附件 |
| 端点 | `tests/test_rich_message_endpoints.py` + 扩 `tests/test_channel_projection_meta.py` | 投影形状、游标三态、Range 206/416、编码 id、越权打开 403、跨实例 |
| 界面 | `tests-ui/ui_e2e.py` 第⑤关 | 五类内容各 3 样例、外部图零请求、注入样例零执行、存量 DOM 快照相等、千条翻到头 |
| 真实窗口 | [quickstart.md](quickstart.md) 清单 | 视频、链接、剪贴板、外部图折叠、滚动不跳 |

存量零差异（SC-002）的自动化做法：在第 6 阶段动前端之前，用只含存量行的种子数据抓一份 `#msgs` 的 DOM 快照作为基线；改完后同一种子再抓一份，逐字节相等。外加真实应用里 3 个历史会话的人工比对。

---

## 3. 工具说明文字（FR-003 / FR-004 的落点）

主描述追加一段，`format` 参数描述如下（最终文字以 [contracts/send-message-format.md](contracts/send-message-format.md) 为准）：

```
输出格式 format（默认 text）：
- text：像说话。语音通道会朗读。
- markdown：只显示不朗读——桌面窗口/群/飞书按排版显示；语音通道收到 markdown 只上屏不出声。
  需要口头说明时，另发一条 text。
各通道：桌面窗口与应用群、飞书支持 text/markdown 与附件；微信只收 text——发 markdown 直接报错不送达，也不支持附件。
```

## 4. 未决与风险（带入 plan 风险表）

1. **模型是否先写 `format`** 决定 SC-007 的首句正确率——只能实测。
2. **WKWebView 编解码与剪贴板**：本机只有 Chromium 自动化，视频播放/拖动、`navigator.clipboard` 写入必须在真实窗口实点。
3. **飞书**：`md` 标签「部分样式需要升级到最新客户端版本查看」；30KB 上限来自检索摘要，实现时复核。
4. **附件 id 含 `/` 的路由**：理论可行、未经仓库验证（D-08）。
5. **与 zhp 未提交改动的重叠**：`interfaces/tools/action_tools.py`、`application/api/voice_ws_routes.py`、`interfaces/web/app-shell/index.html`、`specs/mac-app-ui-detail.md` 都在他的工作区改动之内——实现须等他先提交或收起改动，或经他同意在其之上叠改。
6. **既有 wart（不在本期范围，仅记录）**：自动 @ 替换对语音/群通道也会产出 `<at user_id="ou_…"></at>`（`action_tools.py:691-724`），纯文本气泡今天就会原样显示；朗读侧 `voice_output.py:179-180` 会剥掉。Markdown 在非飞书通道沿用朗读侧同款剥离，避免排版被标签撕开；纯文本维持现状（FR-027）。
