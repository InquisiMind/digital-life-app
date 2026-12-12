# 契约 · 发消息的输出格式（作者契约）

**Feature**: 007-rich-message-rendering · **Date**: 2026-12-04
**两端**: 生产方 = 模型（调 `send_message` 时自己选格式）；消费方 = 发送路径（`interfaces/tools/action_tools.py`）
**对账测试**: `tests/test_rich_message_channels.py`、`tests/test_express_multi_channel.py`

zhp 的定案：「从输入端让他知道了他输出的时候要以怎样的形式输出，他自己写的那个参数。」规则定在入口，不在事后剥符号。

---

## 1. 工具 schema（最终形态）

`format` 排在 `text` 之前——流式阶段靠「格式先于正文到达」识别（见 display-projection §3.3）。其余参数一字不改。

```jsonc
{
  "name": "send_message",
  "parameters": {
    "type": "object",
    "properties": {
      "format": {
        "type": "string",
        "default": "text",
        "description": "输出格式。'text'（默认）：纯文本，语音通道会朗读。'markdown'：只显示不朗读——支持表格、代码块、列表、链接、图片；语音通道收到 markdown 只上屏不出声，需要口头说明时另发一条 text。微信通道不支持 markdown（直接报错、不送达）。"
      },
      "text":   { "...": "不变" },
      "channel": { "...": "不变" },
      "attachments": { "...": "描述末尾补「视频/音频也会在桌面窗口内显示」" },
      "wait_reply": { "...": "不变" }
    },
    "required": ["text"]
  }
}
```

不加 `enum`：各模型服务对 `enum` 的处理不一，非法取值的行为由本契约 §2 的归一规则定义（FR-005），不交给服务端校验。

## 2. 取值归一（在扇出之前做一次）

| 模型给的值 | 归一结果 | 回执 |
|---|---|---|
| 未给 / `""` / `"text"`（大小写、首尾空白不敏感） | `text` | `format: "text"` |
| `"markdown"`（大小写、首尾空白不敏感） | `markdown` | `format: "markdown"` |
| 其它 | `text` | `format: "text"` + `format_note: "format=<原值> 无法识别，已按纯文本发送"` |

## 3. 工具说明里必须出现的两句话

- **Markdown 只显示不朗读**：「markdown：只显示不朗读……需要口头说明时另发一条 text。」（FR-003）
- **各通道支持情况与后果**（FR-004），写进主描述：

```
输出格式 format（默认 text）：text 像说话，语音通道会朗读；markdown 只显示不朗读，适合对比表格、代码块、步骤清单、带链接的资料。
各通道：桌面窗口、应用群、飞书支持 text/markdown 和附件；微信只收 text——发 markdown 会直接报错、不送达，也不支持附件。
```

## 4. 通道能力与执行规则

| 通道 | 格式 | 附件 | 执行规则 |
|---|---|---|---|
| `customer:*_voice` | text / markdown | image / video / audio / file | **R-Speech**：只有 `format=text` 可进入 `speak()`。`markdown`：不合成、不登记回声基准、不取提前播报偏移；照常上屏（`agent_reply` 事件）、落账（全文 + `format` + 附件）、返回 `sent:true` |
| `app:group:*` | text / markdown | 同上 | 自己账本与每个成员账本都记 `format`；事件 payload 带 `format` |
| `feishu:*` | text / markdown | 走飞书上传（现状不变） | **R-Feishu**：`markdown` → `msg_type:"post"`，`content=[[{"tag":"md","text":<md>}]]`；正文里的本机图片先传 `im/v1/images` 并把路径替换为 `![alt](image_key)`；外部图片 `![alt](http…)` 改写为 `[alt](url)`；按空行（围栏代码块之外）分块，每块请求体 ≤30KB；单个块本身超限 → 该通道 `sent:false` 并说明。`text` 路径不变 |
| `wechat:*` | 仅 text | 不支持 | **R-WeChat**：`markdown` 在读取凭证与 `context_token` **之前**返回 `sent:false`，`not_sent_reason:"format_unsupported"`，错误文案：「wechat 通道只支持纯文本（format=text），Markdown 不会送达。请去掉 format=markdown 后重发。」 |

**R-Attachments**：`kind ∈ image|video|audio|file`，由扩展名经统一 MIME 表判定；登记失败的文件在回执 `attachments_error` 里点名（现状是静默跳过）。

**R-MarkdownImages**：`format=markdown` 时，源码里 `![alt](/abs/本机路径.png)` 指向的存在的图片文件由系统登记为附件（与 `attachments=` 合并、按路径去重）。路径的两种写法都认：裸串（不含空白和括号），或尖括号包住的 `![alt](<C:/Users/me/a b.png>)`——路径带空格、括号时**必须**用后者（markdown 的规矩：裸串里出现空白就不算图片，页面的解析器同样不认）；目标按网址写法做过百分号转义的（`%20`、`%E5…`）按还原后的路径算。Windows 路径用正斜杠写（`C:/…`，反斜杠在 markdown 里是转义符）。页面按还原后的路径对附件记录（2026-12-12 补：此前带空格/非 ASCII 的路径两端都对不上）。

**R-TextUnchanged**：`format=text` 时所有通道的行为与改造前一致（FR-027）——文本路径不得出现以 `format` 为条件的分支。

**R-Independent**：多通道扇出时各通道独立；某一路因格式报错不影响其它路，汇总沿用「已发送到 N/M 个通道」（FR-028）。

## 5. 回执形状

单通道成功（语音通道示例；其它通道在其现有回执上加 `format`）：

```json
{ "sent": true, "channel": "customer:zhp_voice", "format": "markdown",
  "text_length": 1830,
  "note": "排版内容已显示在对话窗口（未朗读）。",
  "segments_sent": 1, "segments_total": 1,
  "attachments": [ { "attachment_id": "local:9f2c…", "name": "对比表截图.png", "kind": "image", "registered": true } ] }
```

通道不支持格式：

```json
{ "sent": false, "channel": "wechat:dm:xxx@im.wechat", "format": "markdown",
  "not_sent_reason": "format_unsupported",
  "error": "wechat 通道只支持纯文本（format=text），Markdown 不会送达。请去掉 format=markdown 后重发。" }
```

多通道扇出：`results[]` 每项带各自的 `format`，外层不变。

## 6. 契约测试清单

| 断言 | FR |
|---|---|
| schema 的属性集合 = `{format, text, channel, attachments, wait_reply}`，`format` 在 `text` 之前，`default` 为 `text` | FR-001 |
| 说明文字含「只显示不朗读」与各通道支持/后果 | FR-003 / FR-004 |
| `format="Markdown"`、`" markdown "` → `markdown`；`"html"` → `text` 且回执带 `format_note` | FR-005 |
| 语音通道 `format=markdown`：`speak` 未被调用、`notify_agent_voice_reply` 收到 `format="markdown"`、账本行 `format="markdown"` 且 `text` 为全文、回执 `sent:true` | FR-029 / FR-030 / FR-019 |
| 语音通道 `format=text`：与现有测试行为逐项一致 | FR-027 / FR-029 |
| 微信 `format=markdown`：未发网络请求、未读凭证、`sent:false`、文案正确 | FR-025 |
| 微信带附件：正文照发 + `attachments_error`（现状） | FR-026 |
| 飞书 `format=markdown`：请求体 `msg_type=post`，`content` 解析后是单个 `md` 段落；本机图片被替换为 image_key；外部图片变链接；>预算自动分块且不切在围栏内 | FR-024 |
| 飞书 `format=text`：请求体与改造前一致（`msg_type=text`） | FR-027 |
| `[桌面, 微信]` 扇出一条 Markdown：桌面 `sent:true`、微信 `sent:false` | FR-028 |
