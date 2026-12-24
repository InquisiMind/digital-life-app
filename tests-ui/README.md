# tests-ui · 交互界面 E2E 能力（四关标准自动化载体）

zhp 四关测试标准（frontend-screenshot-review memory）落到一条命令：

| 关 | 内容 | 载体 |
|---|---|---|
| ①静态 | 内联 JS 逐块 `node --check` | 每次运行前置强制（弯引号级语法炸弹死在这） |
| ②渲染 | 双主题真实数据截图 → 人工审美自查 | `artifacts/home-{light,dark}.png` |
| ③交互 | 实例列表/页签/执行过程抽屉/收音菜单真实点击 | harness 内置冒烟 |
| ④端到端 | 假麦克风播真实录音 → ASR 断句 → 对话流落账 | `--voice`（网络+豆包凭据） |

## 用法

```bash
# 一次性工具链（独立 venv 在 ~/.cache/dl-ui/venv，绝不进仓库 .venv/安装包）
tests-ui/bootstrap.sh

# 冒烟（①②③）：自起隔离引擎（临时 root + 随机端口），不碰使用中的实例
~/.cache/dl-ui/venv/bin/python3 tests-ui/ui_e2e.py

# 全链（①②③④）：假麦克风播真实录音走豆包 ASR→断句→落账
~/.cache/dl-ui/venv/bin/python3 tests-ui/ui_e2e.py --voice

# 附着已有引擎（如壳的 8765）做只读冒烟；调试留引擎 --keep
~/.cache/dl-ui/venv/bin/python3 tests-ui/ui_e2e.py --attach http://127.0.0.1:8765
```

## 设计要点

- **隔离**：默认 `DIGITAL_LIFE_ROOT=临时目录` 起引擎，模板实例从
  `mac-app/resources/apps-template` 拷入；退出即毁（`--keep` 留查）。
  测试期间装/卸都不影响真实实例。
- **凭据**：`--voice` 从真实 root 注入 `perception.doubao` 两件套到临时 root
  （凭据只落本机临时目录，run 完即删；不入 git）。
- **音源**：假麦克风用 Chromium `--use-file-for-fake-audio-capture` 播
  真实录音（自动取真实 root 最新 `apps/*/data/perception/*.wav`，或 `--wav` 指定）。
- **零 JS 错误门**：pageerror + console.error 全量捕获（js_fetch 404 白名单），
  页面带病上线在这关死。
- **venv 隔离**：Playwright/Chromium 装仓库外（package-local.sh 排除表只认
  `.venv`，测试依赖进仓库 venv 会撑大引擎安装包）。

## 边界与后续

- 壳（Tauri 原生）模式无法用 Playwright 覆盖——壳侧验证走
  隔离壳实例 + computer-use（见 memory: voice-ready-signal-race）。
- SenseVoice 本地 ASR 档未下载模型，④暂走豆包云链；模型就位后可加
  `--local-asr` 免网免凭据档。
- 待扩：设置页 iframe（settings.html）冒烟、群聊/多实例切换流、
  截图基线 diff（防 CSS 回归）。

## 5. 富消息渲染门（007 切片A，2026-12-05 已落地：`--rich`）

种子三行（存量带附件=既有 bug 修复面 / 新格式视频行 / 纯存量文本行）直写
隔离引擎的实例库，页面断言：结构化附件卡上窗、提示行剥净、缩略图真加载
（raw 端点 200）、视频回退文件卡、点图交给系统看图打开（attachment_open，
页内灯箱已退役）、**真实发送链**（setInputFiles
→ sendText → 上传落账 → 投影出卡）+ dark 主题截图。投影侧契约由 pytest
富消息三件套锁定；两处改动须一起过：

| 层 | 门 | 命令 |
|---|---|---|
| 投影契约 | pytest 富消息三件套全绿 | `pytest tests/test_rich_message_{record,endpoints,channels}.py` |
| 页面渲染 | ① node --check + ⑤富消息门 | `tests-ui/ui_e2e.py --rich` |

产物截图：`artifacts/rich-cards.png`（light）、`rich-cards-dark.png`（dark）、
`rich-open.png`（点图→交接给系统看图）、`rich-sent.png`。

## 6. 执行过程门（2026-12-11 已落地：`--drawer`）

zhp 两问：①展开旧步骤在看，新消息一来就被拽到底、点开的行自己合上；
②思考过程看不到。②的根因在接口存档路径漏带 `reasoning`，由 pytest 锁；
这里守页面侧——拿到 `reasoning` 就画且画全文、重画不清看的人的视图。

隔离 root 自建一个**不占进程的实例**（`active: false`，apps-template 为空也能跑），
经仓库 `.venv` 跑 `SessionDB` 落一段带思考的会话；页面开着时再往库里追加轮次，
模拟「唤醒还在跑」。

| 层 | 门 | 命令 |
|---|---|---|
| 接口存档路径 | pytest 回归 | `pytest tests/test_console_session_full_payload.py` |
| 页面行为 | ① node --check + ⑥执行过程门 | `tests-ui/ui_e2e.py --drawer` |

守的行为：思考行上窗且全文不截断（>1500 字）、分段保留；往上翻后新内容不挪
视线、展开态不丢、抽屉头亮「↓ 新内容」；在底部时跟随最新；关了再开=定位到最新。
产物截图：`artifacts/drawer-think.png`、`drawer-new-pill.png`。

已知边界：隔离引擎下 `/full` 的存档查找按**代码根**解析（`ROOT_DIR/apps`），
恒走 DB 回落——存档路径带不带 `reasoning` 只有上面的 pytest 守，这关守不到。

## 7. 模式切换门（2026-12-12 已落地：`--mode`）

zhp 两问：①收音菜单里「待机」「聆听」位置互换（待机紧挨对话）；②点麦克风按钮
加双击——对话 ⇄ 待机互换，其余状态（聆听/静音/未开启）双击回对话。单击照旧
不做事，点选状态走悬停菜单。

| 守什么 | 怎么守 |
|---|---|
| 菜单顺序 | ⑦A 悬停后读菜单项：对话/待机/聆听/静音 |
| 双击去向 | ⑦B 把 `recPopPick` 换成桩，六种起点各真双击一次，记下去向；单击必须不触发 |
| 真实切换链 | ⑦C 还原真函数，拦 `session_state` / `session_control` 两个端点：徽标、月亮/麦克风图标、提示、记忆（`dl_voice_mode`）、发给引擎的指令 |

会话状态是页面内伪造的（`running=true` + 两个端点拦在页面侧），不开真 WS、
不碰引擎语音会话。产物截图：`artifacts/mode-menu.png`、`mode-persist.png`。

对照实验做法（不碰工作树）：拿内存里拼的「撤掉改动」页面变体经 `page.route`
顶替 `/app` 再跑这道门——两项都撤抓 15 条、只撤换位抓 1 条（⑦A）、只撤双击抓
14 条、原样全过。踩过的坑：`page.route` 的处理函数收 **两个** 参数
`(route, request)`，写成 `lambda r, d=doc:` 会被第二个参数顶掉默认值；变体页
要和主流程一样先种 `dl_welcomed` 跳过首启向导，否则向导盖住按钮。
