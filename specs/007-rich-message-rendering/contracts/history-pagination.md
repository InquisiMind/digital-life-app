# 契约 · 历史按需加载（游标分页）

**Feature**: 007-rich-message-rendering · **Date**: 2026-12-04
**两端**: 生产方 = `GET /internal/voice/channel_history`（`application/api/voice_ws_routes.py`）；消费方 = 单聊窗口
**要解决的问题**: zhp 实测「只能加载一部分，加载到一定程度就没了」——现状服务端固定取最近 200 行，窗口的「查看更早」只是在这 200 行内分页。
**对账测试**: `tests/test_rich_message_endpoints.py`、`tests-ui/ui_e2e.py` 第⑤关

---

## 1. 请求

```
GET /internal/voice/channel_history?instance=<iid>[&after=<id>][&before=<id>][&limit=<n>]
```

| 参数 | 默认 | 语义 |
|---|---|---|
| `instance` | — | 实例 ID（不变） |
| `after` | `0` | 增量游标：只取 `id > after` 的行（现有语义不变） |
| `before` | `0` | **新增**。翻页游标：只取 `id < before` 的行，取其中最新的 `limit` 条 |
| `limit` | 首屏/翻页 `80`，增量 `500` | 单次上限；服务端钳制到 `[1, 500]` |

`after` 与 `before` 互斥；同时给出时忽略 `after`。

通道的选取规则不变：该实例 `voice` 平台最近一条 `customer:*` 通道，无则回落旧通道。

## 2. 响应

```jsonc
{
  "ok": true,
  "channel": "customer:zhp_voice",
  "items": [ MessageView… ],        // 一律按 id 升序；形状见 display-projection.md §1
  "has_more": true,                 // before 模式：是否还有比本页更早的行；其它模式为 false
  "oldest_id": 57                   // 本页第一条的 id（items 为空时为 null）
}
```

| 调用形态 | `items` | `has_more` |
|---|---|---|
| 无游标 | 该通道最新 `limit` 条 | 是否还有更早的 |
| `after=A` | `id > A` 的行（至多 500 条） | 增量结果是否被 500 截断 |
| `before=B` | `id < B` 中最新的 `limit` 条 | 是否还有更早的 |

`ok`、`channel`、`items[].id/direction/text/sender_name/created_at/meta` 对旧调用方保持可用——只增字段，不改不改名。

## 3. 页面算法

```
首屏：GET …&after=0&limit=80
      histOldestId = items[0].id；histHasMore = has_more
      若内容未撑出滚动条且 has_more → 自动续载（否则滚动事件永不触发）

向上翻页（scrollTop < 120px 且 histHasMore 且非加载中）：
      anchor = 当前最早已渲染的消息元素；top0 = anchor 视口位置
      GET …&before=histOldestId&limit=80
      成功：把新页渲染到 anchor 之前；scrollTop += (anchor 新位置 − top0)
            批次内图片 load 后再做一次同样的校正
            histOldestId = oldest_id；has_more 为 false → 顶部插入一次「已经到最早了」
      失败：顶部出现「加载更早的消息失败 · 点击重试」，其余状态不变

增量（现有 3 秒轮询不变）：GET …&after=histChAfter
```

状态机见 [data-model.md §7](../data-model.md)。

## 4. 不变量

1. 一直向上翻一定能到达这段对话的第一条（SC-008）：`has_more=false` 当且仅当本页第一条之前该通道再无行。
2. 翻页不改变主人正在看的位置（US6-2）：以锚点元素的视口位置为判据，连续 10 次翻页偏移为 0。
3. 主人在向上翻时到达的新消息不拽动滚动位置（US6-5）。
4. 切实例时游标、`has_more`、加载态全部复位。

## 5. 对账测试清单

| 断言 | 层 |
|---|---|
| 造 1,000+ 行：首屏 80 条升序、`has_more=true`；逐页 `before` 直到 `has_more=false`，取回的 id 集合 = 全集，无重复无遗漏 | pytest |
| `after` 与 `before` 互斥；`limit` 钳制 | pytest |
| 翻页期间插入新行，不影响 `before` 结果 | pytest |
| 群通道行、其它实例的行不混入 | pytest |
| 页面：千条会话滚到顶自动加载直至出现「已经到最早了」；锚点偏移 0；失败后出现重试胶囊且已加载内容不变 | `tests-ui` |
