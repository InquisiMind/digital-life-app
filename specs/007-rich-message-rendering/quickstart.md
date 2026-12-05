# Quickstart: 富消息渲染验收 walkthrough

**Feature**: 007-rich-message-rendering · **Date**: 2026-12-04

自动化能证到哪、哪里必须动手，这张清单说清楚。每一步都对应 spec 的验收场景或成功标准。

---

## 0. 两条路

| 路 | 怎么开 | 能验什么 |
|---|---|---|
| **A · 浏览器** | 开发引擎起在 8642：`.venv/bin/digital-life restart`，打开 `http://127.0.0.1:8642/app` | 排版显示、图片、附件卡、历史翻页、飞书/微信通道（看回执）、朗读规则 |
| **B · 真实应用窗口** | 用本分支出包装上（`mac-app/build.sh`），从启动台开 | **视频播放与拖进度、链接在系统浏览器打开、代码复制到剪贴板、外部图片点击前零请求**——这几项 `tests-ui` 的 Chromium 代替不了（SC-010） |

> 注意：打包后的壳窗口加载的仍是引擎页面（`http://127.0.0.1:8765/app`），所以 B 路需要的是**含本分支引擎的新包**，不是旧包配新页面。

## 1. 先跑自动化（两条路都先过）

```bash
.venv/bin/python3 -m pytest tests/test_rich_message_record.py tests/test_rich_message_channels.py \
  tests/test_rich_message_stream.py tests/test_rich_message_endpoints.py \
  tests/test_express_multi_channel.py tests/test_channel_projection_meta.py \
  tests/test_tool_stream.py tests/test_voice_barge_cut.py tests/test_chat_stream_dedupe.py \
  tests/test_architecture_layers.py
~/.cache/dl-ui/venv/bin/python3 tests-ui/ui_e2e.py        # 四关 + 新增第⑤关「富消息」
(cd mac-app && cargo check)                               # 壳事件桥那一处改动
```

## 2. 造数（不依赖模型也能看显示）

对**开发 root** 里的某个实例写几条带格式与附件的消息（只在测试实例上做）：

```bash
DIGITAL_LIFE_ROOT=<开发 root> .venv/bin/python3 - <<'EOF'
import struct, zlib
from domain.lifecycle import conversation_log as cl
from infrastructure.config import get_project_root, set_current_instance_id
from infrastructure.persistence.instance import attachments as A

iid = "<测试实例 id>"
set_current_instance_id(iid)
up = get_project_root() / "apps" / iid / "uploads" / "20261204"
up.mkdir(parents=True, exist_ok=True)
def chunk(t, d): return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
       + chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00")) + chunk(b"IEND", b""))   # 1x1 红点
(up / "dot.png").write_bytes(png)
att = A.register_attachment(instance_id=iid, source="local", source_key="seed-dot",
                            mime="image/png", local_path=str(up / "dot.png"))
ch = "customer:zhp_voice"
cl.log_conversation(platform="voice", conversation_id=ch, chat_type="dm", direction="out",
                    text="# 标题\n\n| 项 | 值 |\n|---|---|\n| A | 1 |\n\n```python\nprint('hi')\n```\n\n[链接](https://open.feishu.cn)\n\n![本机图](%s)" % (up / "dot.png"),
                    sender_name="小满", format="markdown",
                    attachments=[{"attachment_id": att.attachment_id, "name": "dot.png",
                                  "path": str(up / "dot.png"), "kind": "image", "size": len(png)}])
EOF
```

SC-001 要每类 3 条：排版文本、图片、视频、链接、文件——视频放一个 `.mp4` 到该实例 `uploads/` 并同样登记（`mime="video/mp4"`，`kind="video"`）；文件用 `.pdf`（`application/pdf`，`kind="file"`）。

## 3. 逐条验收（A 路）

| # | 操作 | 应当看到 | 对应 |
|---|---|---|---|
| 1 | 打开会话 | 表格是表格、代码块带复制按钮、链接可点、本机图直接显示；全文展开无折叠 | US1-1/5/6 |
| 2 | 点链接 | 浏览器新标签打开，窗口不跳转 | US1-4 |
| 3 | 点代码块复制，到别处粘贴 | 粘出的是原始代码 | US1-8 |
| 4 | 把消息里的本机图路径换成 `https://example.com/x.png` 再发一条 | 图片处是带域名的折叠块；开发者工具网络面板里对 example.com **零请求**；点击后才加载 | US2-2/3/4 |
| 5 | 重开会话 | 显示与发送时一致 | US5-1 |
| 6 | 让小满（或用 §2 的方式）发一条 3,000 字 Markdown | 当次与重开后都是全文 | SC-009 |
| 7 | 往上滚到顶 | 自动接上更早一段，眼前那条不跳；到头出现「已经到最早了」 | US6-1/2/3 |
| 8 | 翻旧消息时来一条新消息 | 位置不动，出现「↓ 新消息」 | US6-5 |
| 9 | 打开 3 个改造前的会话逐条看 | 与改造前一样，附件卡照旧 | SC-002 |

需要真实模型的两项（语音会话里）：

| # | 操作 | 应当看到 | 对应 |
|---|---|---|---|
| 10 | 语音会话中让它发一条 Markdown 表格 | 逐句出现时即为排版（记下 10 条里首句正确的条数，目标 ≥9）；不出声；之后发一条纯文本照常朗读 | US3-1/2、SC-003/007 |
| 11 | 让它同一条 Markdown 同时发桌面和飞书 | 桌面排版正常；飞书里表格/代码/列表保留 | US7-1、SC-005 |

通道回执（不需要模型，直接看工具回执即可）：微信 + `format=markdown` → `sent:false` + 明确文案；微信 + 附件 → 正文照发 + `attachments_error`。

## 4. 逐条验收（B 路 · 真实窗口）

| # | 操作 | 应当看到 | 对应 |
|---|---|---|---|
| 1 | 拖一段 mp4 进对话框发送 | 气泡里出现播放器，点击即播 | US4-1 |
| 2 | 把进度拖到未缓冲的位置 | 2 秒内从新位置起播 | US4-2、SC-004 |
| 3 | 拖一个 `.mkv`/`.avi` | 退化为文件卡，注明无法在窗口内播放；点「交给系统应用打开」由系统应用打开 | US4-4、FR-014 |
| 4 | 发三张图 | 缩略图；点开可左右切；Esc 退出 | US4-5 |
| 5 | 点 Markdown 里的链接 | 系统默认浏览器打开 | US1-4 |
| 6 | 点代码块复制 | 剪贴板里是代码 | US1-5 |
| 7 | 含外部图片的消息 | 折叠；点击前系统无对外连接（可用 Little Snitch/活动监视器抽查） | US2-3 |
| 8 | 200MB 以内的视频 | 上屏到出现画面 ≤3 秒 | SC-004 |

## 5. 成功标准对照

| SC | 证据 |
|---|---|
| SC-001 | `tests-ui` 第⑤关通过 + §3-1 |
| SC-002 | 第⑤关「存量 DOM 快照相等」+ §3-9 |
| SC-003 | `tests/test_rich_message_channels.py`（Markdown 不合成）+ §3-10 |
| SC-004 | §4-2/8（真实窗口实测计时） |
| SC-005 | `tests/test_rich_message_channels.py`（载荷）+ §3-11 |
| SC-006 | 第⑤关注入样例 20 条零执行、外部图零请求 |
| SC-007 | §3-10 的 10 条记录 |
| SC-008 | 端点测试千条翻到头 + 第⑤关锚点偏移 0 |
| SC-009 | §3-6 |
| SC-010 | `tests-ui/ui_e2e.py` 全过 + §4 |
