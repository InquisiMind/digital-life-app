# Data Model: 富消息渲染（007-rich-message-rendering）

**Date**: 2026-12-04 · **Input**: [spec.md](spec.md) Key Entities · [research.md](research.md)

spec 的四个实体「消息 / 附件 / 通道 / 投影」加一个「历史游标」，落到下面的结构。字段形状的对外约定见 [contracts/](contracts/)，本文解释它们是什么、为什么这样定。

---

## 1. 消息记录（账本行）

存储：各实例 `state.db` 的 `conversation_log` 表（属主 `domain/lifecycle/conversation_log.py`）。

| 字段 | 类型 | 说明 | 本期变化 |
|---|---|---|---|
| `id` | INTEGER 自增主键 | 兼作历史游标 | — |
| `platform` | TEXT | `voice` / `app` / `feishu` / `wechat` … | — |
| `conversation_id` | TEXT | 通道 ID | — |
| `chat_type` | TEXT | `dm` / `group` | — |
| `direction` | TEXT | `in` / `out` | — |
| `text` | TEXT | **全文**。出站=发送源码（Markdown 时即 Markdown 源码）；入站=人类原文+附件提示行（模型感知投影，现状保留） | 不再在写入时截到 2,000 字 |
| `sender_name` | TEXT | | — |
| `created_at` | TEXT | ISO 毫秒 | — |
| `meta_json` | TEXT | 既有结构化元数据（`media`/`card`/静默注入） | 不动 |
| `attachments_json` | TEXT | 附件记录数组（见 §2） | 入站行也开始写（此前恒为 `[]`） |
| **`format`** | TEXT | `''`（存量）/ `text` / `markdown` | **新增列** |

**DDL**（沿用 `_ensure_table` 的 PRAGMA 判断 + `ALTER`，新库直接建在 `CREATE TABLE` 里）：

```sql
ALTER TABLE conversation_log ADD COLUMN format TEXT NOT NULL DEFAULT '';
```

**不迁移数据**：存量行 `format=''`，表示「没有格式记录」，显示按纯文本、附件卡走原路径（FR-017）。

**回滚安全**：所有写入都经 `log_conversation`（唯一的 INSERT，显式列名）；直连 SQL 的读取方都显式选列。旧代码对新列无感，回退版本后新行被旧代码当纯文本读出，不报错。

### `format` 的归一

| 模型给的值 | 入库 | 回执提示 |
|---|---|---|
| 缺省 / `"text"` / `""` | `text` | 无 |
| `"markdown"`（大小写、首尾空白不敏感） | `markdown` | 无 |
| 其它 | `text` | `format_note`: 「format=X 无法识别，已按纯文本发送」 |

---

## 2. 附件记录 AttachmentRecord

`attachments_json` 的元素。描述「独立于正文的内容对象」（spec Key Entities）。

```json
{
  "attachment_id": "upload:20261204/121212-屏幕录制.mp4",
  "name": "屏幕录制.mp4",
  "path": "/Users/me/Library/Application Support/DigitalLife/root/apps/<iid>/uploads/20261204/121212-屏幕录制.mp4",
  "kind": "video",
  "size": 18342112
}
```

| 字段 | 必有 | 说明 |
|---|---|---|
| `attachment_id` | 是（可为 `""`） | 附件账本主键。主人上传件自本期起所有类型都登记；小满发的本机文件由 `_register_local_attachments` 登记 |
| `name` | 是 | 展示名 |
| `path` | 是 | 本机绝对路径。窗口**不**按它读文件，只用它在 Markdown 源码里把 `![..](path)` 对应到记录 |
| `kind` | 是 | `image` / `video` / `audio` / `file`，由扩展名经统一 MIME 表判定 |
| `size` | 是 | 字节数；未知为 0 |

**来源**：
- 主人拖拽/粘贴上传：`POST /internal/voice/upload` 产出 `{path, name, kind, size, attachment_id}`，随消息提交。
- 小满 `attachments=[路径]`：发送时登记。
- Markdown 里写的本机图片 `![alt](/abs/x.png)`：发送时由系统登记并并入本条消息的附件记录（spec Assumptions 第 4 条）；同一个路径与 `attachments=` 重复时去重。

---

## 3. 附件视图 AttachmentView

显示投影里给页面的形态——页面只认它，不自己拼地址（FR-032：只按登记结果读取）。

```json
{
  "attachment_id": "local:9f2c…",
  "name": "对比表截图.png",
  "kind": "image",
  "size": 20480,
  "url": "/api/app/attachments/local%3A9f2c…/raw"
}
```

`url` 由服务端投影按顺序解析：

| 顺序 | 条件 | `url` |
|---|---|---|
| 1 | `attachment_id` 非空 | `/api/app/attachments/{URL 编码的 attachment_id}/raw`（支持 Range） |
| 2 | 路径在本实例 `apps/<iid>/uploads/` 内 | `/internal/voice/uploads?instance=<iid>&p={URL 编码路径}`（支持 Range） |
| 3 | 其它 | `""` —— 卡片不可点、显示「文件已不在本地」 |

---

## 4. 消息视图 MessageView

页面消费的完整形状，见 [contracts/display-projection.md](contracts/display-projection.md)。与账本行的差别只有三处：

1. `text` 经过**显示投影**：行里带结构化附件时，剥掉正文末尾由这些附件拼出的提示行（`strip_attachment_hint`，确定性求逆）。
2. `format`：账本 `''` → **省略该键**（页面据此走纯文本）；`text` / `markdown` 原样。
3. `attachments`：账本 `attachments_json` 非空 → AttachmentView 列表（**不论 `format` 是否为空**——2026-11-10 之后小满发出的附件落在存量行里，之前从未被投影到窗口，本期一并修掉）；为空且 `format` 非空 → `[]`；为空且 `format` 为空 → 省略该键。

---

## 5. 四个投影

同一条记录面向四个对象，各自从记录派生、互不解析对方的输出（spec Key Entities「投影」）。

| 投影 | 读者 | 从记录怎么来 | 本期是否改变 |
|---|---|---|---|
| 模型回看 | 模型（sense_conversation、近期流水、事件附带上下文） | 读 `text`（入站行自带提示行；出站行无附件行）；各自在读取处截断（300/200/2,000 字） | **不变**。只是出/入站的 2,000 字上限从写入时挪到 `voice`/`app` 行的读取时 |
| 朗读 | TTS | 仅当 `format == text` 才进 `speak()`；`markdown` 任何情况不进 | Markdown 新增；纯文本路径不变 |
| 屏幕 | 桌面窗口（单聊、群房） | MessageView：`text` 剥提示行 + `format` + `attachments` 视图 | 新增格式与附件结构 |
| 通道 | 飞书 / 微信 / 应用群成员 | 见 §6 | 飞书新增 `post+md`；微信新增发前报错；群新增格式透传 |

---

## 6. 通道能力（静态，写进工具说明并在发送路径执行）

| 通道 | 支持的格式 | 附件 | Markdown 到达该通道时的投影 |
|---|---|---|---|
| `customer:*_voice`（桌面单聊窗口） | `text` `markdown` | image / video / audio / file，窗口内显示 | 屏幕：上屏、落账、**不朗读**，计为已发送 |
| `app:group:*`（应用群） | `text` `markdown` | 同上，落各成员账本 | 记录 `format`；事件 payload 带 `format` |
| `feishu:*` | `text` `markdown` | 走飞书上传（现状） | `post` 消息，单个 `md` 段落；本机图片先上传换成 `![alt](image_key)`；外部图片改写为链接；按空行分块控请求体 ≤30KB |
| `wechat:*` | `text` | 不支持 | **不发送**，回执明确报错，提示改用纯文本重发 |

---

## 7. 历史游标与页

**服务端**（`read_channel_page(conversation_id, *, after_id=0, before_id=0, limit=80)`，只读）：

| 调用形态 | 查询 | 返回顺序 | 用途 |
|---|---|---|---|
| 无游标 | 该通道最新 `limit` 条 | id 升序 | 首屏 |
| `after_id = A` | `id > A`，至多 500 条 | id 升序 | 增量轮询 / 活窗收口 |
| `before_id = B` | `id < B`，取最新 `limit` 条 | id 升序 | 向上翻页 |

多取一行判断 `has_more`；`oldest_id` = 本页第一条的 id。

**客户端状态**（单聊窗口，切实例时全部复位）：

| 状态 | 含义 |
|---|---|
| `histChAfter` | 增量游标（现有）：已渲染的最新 id |
| `histOldestId` | 已渲染的最早已加载 id，下一次 `before` 用它 |
| `histHasMore` | 服务端说还有更早的 |
| `histLoading` | 有在途的翻页请求（防重复） |
| `histEnded` | 已到最早一条，之后不再请求 |
| `histError` | 上次翻页失败，等待重试 |

**「加载更早」状态机**：

```
idle ──(滚到顶部附近 / 点按钮 / 首屏未溢出)──▶ loading
loading ──成功且 has_more──▶ idle
loading ──成功且无更早──────▶ ended      （顶部插入一次「已经到最早了」）
loading ──失败──────────────▶ error      （顶部出现「点击重试」）
error ──重试────────────────▶ loading
```

---

## 8. 页面内的内容状态

**外部图片**（Markdown 里的非本机图片）：

```
folded（显示来源域名，无 <img>） ──点击──▶ loading ──成功──▶ shown
                                             └─失败/非图片──▶ 显示为可点击链接
```

`folded` 状态下页面不向该地址发任何请求（US2-3）。

**视频附件**：

```
probing（<video preload="metadata">，最长 8 秒） ──loadedmetadata──▶ playable
                                                   └─error / 超时──▶ fallback-card（文件卡 + 「交给系统应用打开」）
```

**链接**：渲染时只放行 `http:` / `https:`；其余协议的链接文字按纯文本输出，不生成 `<a>`。

**带类型标记的围栏块**（FR-033）：` ```map ` 这类未知语言照常渲染为代码块，语言名显示在块角标；将来接地图时在渲染规则里按 `language-<类型>` 分派，不改消息形态。
