# 契约 · 显示投影（引擎 → 页面）

**Feature**: 007-rich-message-rendering · **Date**: 2026-12-04
**两端**: 生产方 = 引擎（`channel_history`、群消息接口、`reply_delta` / `agent_reply` 事件、壳事件桥）；消费方 = `interfaces/web/app-shell/index.html`
**原则**: 「渲染 = 账本的投影」——页面只按记录显示，不从正文解析附件（FR-016）。
**对账测试**: `tests/test_rich_message_endpoints.py`、`tests/test_channel_projection_meta.py`、`tests/test_rich_message_stream.py`、`tests-ui/ui_e2e.py` 第⑤关

---

## 1. 消息视图 MessageView

`GET /internal/voice/channel_history` 的 `items[]` 与 `GET /api/app/groups/{gid}/messages` 的 `messages[]` 同构。

```jsonc
{
  "id": 412,
  "direction": "out",                       // "in" | "out"
  "text": "## 对比\n\n| 项 | A |\n|---|---|\n…",  // 显示投影后的正文（见 §1.2）
  "sender_name": "小满",
  "created_at": "2026-12-04T18:00:00.000+08:00",
  "meta": { "media": "text" },               // 既有字段，语义不变
  "format": "markdown",                      // "text" | "markdown"；存量行省略此键
  "attachments": [                           // AttachmentView[]；存量行省略此键
    { "attachment_id": "local:9f2c…", "name": "对比表截图.png",
      "kind": "image", "size": 20480,
      "url": "/api/app/attachments/local%3A9f2c…/raw",
      "path": "/Users/zx/Downloads/对比表截图.png" }   // US2 起：内联本机图按它对表
  ]
}
```

> `path`（US2 补充，2026-12-05）：markdown 内联本机图要按 `path` 命中本条附件记录
> （见 §4 表），视图须带出源路径。页面只拿 `path` 做**匹配**，地址仍一律用 `url`
> （FR-032 的"不得按 path 拼地址"不变）。

### 1.1 键的存在规则

| 行类型 | `format` | `attachments` | 页面义务 |
|---|---|---|---|
| 新行（`format` 列非空） | 必有 | 必有（可为 `[]`） | 按格式渲染，附件只看 `attachments` |
| 存量行，账本 `attachments_json` 非空（2026-11-10 之后小满发出的附件） | **省略** | **有**（结构化） | 纯文本；附件卡只看 `attachments`——这就是既有 bug 的修复面 |
| 存量行，账本 `attachments_json` 为空 | **省略** | **省略** | 走改造前的路径（纯文本 + 正则附件卡），一字不差 |

页面判定顺序：`format` 缺失 → 纯文本；`attachments` 键存在 → 结构化附件卡；键不存在 → 正则附件卡（原路径）。

### 1.2 `text` 的显示投影

- 行里带结构化附件（`attachments_json` 非空）且正文以「这些附件拼出的提示行」结尾 → 剥掉提示行。
- 其它情况原样返回（全文）。
- 模型读到的账本 `text` 不受影响（FR-018）。

### 1.3 `attachments[].url`

由服务端解析（data-model §3）：已登记 → 附件 raw 端点；未登记但在本实例 `uploads/` 内 → uploads 端点；否则 `""`。页面不得自行按 `path` 拼地址。

## 2. 媒体端点

| 端点 | 变化 | 约定 |
|---|---|---|
| `GET /api/app/attachments/{attachment_id}/raw` | 不变（本期开始被页面使用） | `web.FileResponse`：`Accept-Ranges: bytes`；`Range` → 206；不可满足 → 416；`attachment_id` 需 URL 编码（含 `:` 与 `/`） |
| `GET /internal/voice/uploads?instance=&p=` | 整读改 `web.FileResponse`，MIME 表补全 | 同上；路径越出本实例 `uploads/` → 403（不变） |
| `POST /internal/voice/attachment_open` | **新增** | body `{instance, attachment_id?, path?}`；只接受「已登记附件」或「本实例 `uploads/` 内路径」→ 交给系统默认应用打开；越界 403；不支持的平台 400 |
| `GET /app/vendor/{name}` | **新增** | 白名单仅 `markdown-it.min.js`；其它一律 404；长缓存 |
| `POST /internal/voice/upload` | 所有类型都登记附件 | 返回 `{ok, path, name, kind, size, attachment_id}`；`kind ∈ image\|video\|audio\|file` |

## 3. 实时事件

### 3.1 `reply_delta`（流式增量）

```json
{ "type": "reply_delta", "text": "## 对比\n\n", "format": "markdown" }
```

- `format=text`：`text` 为句界切分并去首尾空白的句子——**与现状一致**。
- `format=markdown`：`text` 为句界切分、**保留空白**的片段；页面累计后整体重渲染。
- 页面义务：缺 `format` 键按 `text` 处理（兼容旧事件）。

### 3.2 `agent_reply`（全文收拢）

```json
{ "type": "agent_reply", "text": "<全文源码>", "format": "markdown",
  "attachments": [ AttachmentView… ] }
```

- 页面义务：以全文为准重渲染；同文防重比较**源码**而非 `textContent`；缺 `format`/`attachments` 键按 `text` / 无附件处理。
- 壳模式：`mac-app/src/cloud_voice.rs` 对 `agent_reply` 改为补 `ts` 后整包转发（现状只转 `type`+`text`）。`reply_delta` 已整包转发。

### 3.3 格式识别的时序

| 情形 | 引擎行为 | 页面结果 |
|---|---|---|
| `"format":"markdown"` 出现在 `"text":` 之前 | 首个增量起即带 `format:"markdown"` | 从第一句起按排版显示 |
| 格式键在正文之后才出现 | 之前的增量按 `text`，之后按 `markdown` | 先纯文本，全文到达时一次性纠正 |
| 未写 `format` | 全程 `text` | 纯文本 |

## 4. 页面渲染规则（消费方义务）

一个入口 `renderMessageBody(el, view)`，五处调用：历史回放、更早批次、轮询的两处、实时气泡、群房。

| 内容 | 规则 | FR |
|---|---|---|
| Markdown 元素 | 标题、有序/无序列表、表格、围栏与行内代码、引用、链接、分隔线、粗体、斜体、删除线 | FR-006 |
| 网页标记 | 一律转义为文字显示，不产生元素 | FR-031 |
| 链接 | 只放行 `http:` / `https:`；点击不导航本页，交给系统浏览器（壳 `open_url` 桥 / 浏览器 `window.open`） | FR-007 / FR-031 |
| 代码块 | 右上角复制按钮，复制原始代码文本 | FR-008 |
| 长度 | 全文展开，不折叠、不截断 | FR-009 |
| 本机图片 | 地址命中本条消息的附件记录（按 `path`）→ 用记录的 `url` 直接显示 | FR-010 |
| 外部图片 | 其余地址 → 折叠块显示来源域名，**不输出 `<img src>`**；点击才加载；失败退化为链接 | FR-011 |
| 图片附件 | 缩略图；点击放大，可在本条消息多张图之间切换；Esc / 点遮罩退出 | FR-012 |
| 视频附件 | `<video controls playsinline preload="metadata">`；`error` 或 8 秒内无元数据 → 文件卡 +「交给系统应用打开」 | FR-013 |
| 音频 / 其它文件 | 带类型色块、文件名、大小的卡片；可交给系统应用打开 | FR-014 |
| 存量行 | `format` 缺失 → 改造前路径 | FR-017 |
| 带类型标记的围栏块 | 未知语言按代码块显示，语言名作角标 | FR-033 |
| 打断 | 已显示部分保留并带打断标记，追加在渲染结果之后 | US1-7 |

### 4.1 安全不变量（必须有测试）

1. 消息正文里的 `<script>`、`<img onerror=…>`、`javascript:` 等经渲染后不产生可执行节点（SC-006）。
2. 含外部图片的消息在点击前，页面对外部主机的请求数为 0（SC-006）。
3. 页面请求的媒体地址只落在 `/api/app/attachments/` 与 `/internal/voice/uploads`（FR-032）。
4. `attachment_open` 对未登记、且不在本实例 `uploads/` 内的路径返回 403。

## 5. 滚动义务（与 history-pagination 配套）

- 距底 < 80px 才自动跟随到底；否则新消息只亮「↓ 新消息」提示。
- 向上翻页前插后，锚点元素（翻页前最早已渲染的那条）在视口里的位置不变。

## 6. 对账测试清单

| 断言 | 载体 |
|---|---|
| `channel_history` 新行带 `format`、`attachments[].url`；存量行两者皆无 | `test_rich_message_endpoints.py` |
| 入站行带附件时 `text` 不含提示行；模型读的账本 `text` 仍含 | 同上 |
| `meta.silent`、`meta.card`、`meta.media` 投影不变 | `test_channel_projection_meta.py`（扩） |
| 附件 raw 端点：`Range: bytes=0-99` → 206 + `Content-Range`；越界 → 416；编码 id 可路由 | `test_rich_message_endpoints.py` |
| `attachment_open`：登记件 200、越界 403、他实例 uploads 403 | 同上 |
| `reply_delta`：Markdown 片段保留空白；格式嗅探只认 `"text":` 之前的前缀 | `test_rich_message_stream.py` |
| `agent_reply` 事件带 `format` 与 `attachments` | 同上 |
| 页面：五类内容渲染断言、外部图零请求、注入样例零执行、存量 DOM 快照相等 | `tests-ui/ui_e2e.py` 第⑤关 |
