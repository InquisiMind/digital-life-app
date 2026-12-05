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
（raw 端点 200）、视频回退文件卡、放大层开/关、**真实发送链**（setInputFiles
→ sendText → 上传落账 → 投影出卡）+ dark 主题截图。投影侧契约由 pytest
富消息三件套锁定；两处改动须一起过：

| 层 | 门 | 命令 |
|---|---|---|
| 投影契约 | pytest 富消息三件套全绿 | `pytest tests/test_rich_message_{record,endpoints,channels}.py` |
| 页面渲染 | ① node --check + ⑤富消息门 | `tests-ui/ui_e2e.py --rich` |

产物截图：`artifacts/rich-cards.png`（light）、`rich-cards-dark.png`（dark）、
`rich-lightbox.png`、`rich-sent.png`。
