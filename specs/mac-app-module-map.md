# Mac 端模块地图与契约账本 · v1

> 性质：架构复盘（2026-11-04，zhp"梳理模块关系/审视框架"指令）。
> 本文回答三件事：①模块现在**实际**长什么样（不是设计书上的样子）②今天每一个坑**归属哪个模块**（验证"一秒定位"可行）③跨模块通道的**契约清单**——契约缺失就是坑的来源。
> 维护约定：每次跨模块改动，先改这份账本再动代码；每个通道必须有对账测试。

---

## 1. 模块地图（现状实况）

```
┌─ 桌面壳（Rust，mac-app/；macOS / Windows 双端）────┐
│ main.rs        主流程（平台无关）：窗口/托盘 + 事件桥  │
│                (shell-ctl/ack) + 引擎监护 + 升级铺根   │
│ platform/      平台差异唯一归口（2026-12-12 双端解耦）：│
│                mod.rs 接口 + 能力声明；macos.rs /     │
│                windows.rs 各自实现                    │
│ cloud_voice.rs 语音连接器（仅 macOS 编译）：ws+麦克风+播放│
│ packaging/stage_common.py 出包公共步骤（两端共用一份）：│
│                带什么/不带什么/清洗/安检/自检          │
│ tests/installer_smoke.py 安装包体检（云端真装真跑）     │
│ capabilities   remote IPC 契约（ACL）             │
│ Info.plist     TCC 权限声明（麦克风）              │
└──────┬───────────────┬───────────────────────────┘
       │ 初始化脚本注入 window.__DL_SHELL__（能力声明）
       │ fetch(被代理改写) │ event: shell-ctl→ack / v-ev←
       ▼                ▼
┌─ 页面 app-shell/index.html（HTML+CSS+JS 单文件）──┐
│ 14 个 fetch 端点硬编码 │ dispatchVoiceEvent 渲染 │
│ 不猜系统：语音走哪条链/自启/窗口样式只看能力声明      │
│ fetch wrapper 自动带访问码（与代理注入冲突过）      │
└──────┬───────────────────────────────────────────┘
       │ 代理 → /dlapp/ + X-Access-Code → nginx → :8642
       ▼
┌─ 云端引擎（/opt/digital-life，master + worker 进程）┐
│ voice_ws_routes   ws + push_event/push_tts + API  │
│ web_voice.py      hub（master 侧会话账本）          │
│ voice_output.py   speak/TTS（worker 侧，跨进程推回）│
│ employee/app_config/system routes                    │
│ platform_compat.py 引擎侧平台差异唯一归口（探活/收树/│
│                    子进程窗口语义/系统变量/UTF-8）    │
└───────────────────────────────────────────────────┘
       ↑ systemd unit（venv/绑址）+ nginx conf（map/前缀）+ 手工 scp（无账本）
```

**平台差异的归口（2026-12-12 zhp 定则：双端必须解耦，差异收进独立模块，壳与核心逻辑分开，
方便双端同步）**——全仓只认这几处，别处出现 `cfg(target_os)` / `sys.platform` 分支就是走私：

| 层 | 归口 | 里面管什么 | 两端公共的部分 |
|---|---|---|---|
| 壳 | `mac-app/src/platform/{mod,macos,windows}.rs` | 数据根、解释器路径、引擎环境（C12）、进程隔离与收树、探活与 pid 核映像、信号、stderr 落盘、窗口装饰与权限、菜单/托盘、单实例 | `main.rs` 主流程一份 |
| 页面 | 壳注入的 `window.__DL_SHELL__`（能力声明） | 页面不写平台判断，只读声明 | 语音路由/自启/窗口样式一份代码 |
| 引擎 | `infrastructure/platform_compat.py` | 探活（含 pid 核映像）、进程命令行查询（收编遗留 worker、找在跑的 master）、收树、超时收尾、子进程窗口语义、系统变量、引擎环境（C12）、shell 命令 | 业务代码只调它 |
| 出包 | `mac-app/packaging/stage_common.py` | 清单、清洗、安检、自检 | `package-local.sh` / `package-windows.sh` 只留解释器与签名 |

## 2. 今天全部 14 坑 → 模块归属表（"一秒定位"验证）

| # | 坑 | 应归属模块 | 解耦后的定位信号 |
|---|---|---|---|
| 1 | 云端页面旧版（无 dispatchVoiceEvent） | **交付/版本账本** | "本地 repo 与云端行为不一致" → 查对账 |
| 2 | ws 只认 ws:// 不认 http:// | **壳/语音连接器** | 连接探针报 scheme → 连接器 |
| 3 | ws 握手头要自己拼（库契约） | **壳/语音连接器**（缺封装层） | 握手 4xx/协议错 → 连接器封装 |
| 4 | invoke 被 ACL 拦 | **壳/IPC 契约**（capabilities） | "not allowed by ACL" → IPC 契约层 |
| 5 | 代理单线程饿死一切 | **壳/本地代理** | 导航 200 但 API 全哑 → 代理并发 |
| 6 | keep-alive 绕过改写→502 | **壳/本地代理** | 仅第 2+ 个请求坏 → 代理改写语义 |
| 7 | 重复访问码头→401 | **鉴权注入点**（页面 wrapper 与代理双注入） | 401 且头重复 → 注入 owner 冲突 |
| 8 | 页面 JS 语法错→整页死 | **页面构建/校验门** | 白屏无 boot → 页面静态检查 |
| 9 | 云端代码缝合怪→agent 降级绕钩子 | **部署对账 + 投递桥** | 前端收不到回复 → 先对账再查桥 |
| 10 | 麦克风全零静音（TCC） | **壳/打包清单** | peak=0 且页面正常 → 权限声明 |
| 11 | systemd 用错 venv 缺 numpy | **部署单元配置** | ws 即崩 + ModuleNotFound → unit 依赖 |
| 12 | 声纹锚点被测试数据污染 | **数据隔离（voiceprint store）** | 声纹误判 → 共享数据被测试写入 |
| 13 | 页面引用不存在端点（docs/active） | **页面↔引擎 API 契约对账** | 页面功能"加载失败" → 端点对账表 |
| 14 | 三种页面↔壳通道并存（invoke废/fetch/event） | **IPC 契约**（通道增殖） | 通道行为不一致 → 契约收敛 |

**结论**：14/14 可归属，无一个"查半天"是必要的——缺的是这张表和每列第三条（定位信号）。

## 3. 四类结构性根因

1. **契约不存在**：页面↔壳（命令/事件清单）、页面↔引擎（端点清单）、交付物↔云端（版本账本）——三条通道都没有机器可读的契约，全靠"我记得"。
2. **职责混合**：本地代理 = 传输泵 + HTTP 语义改写；app-shell = 结构+样式+逻辑+业务单文件；voice_output = 进程内直调与跨进程投递双路径 if/else 散布。
3. **环境差异未抽象**：TCC（裸二进制 vs .app）、进程拓扑（in-process vs worker）、云/本地（venv/路径）——差异藏在运行时行为里而不是配置声明里。
4. **验证层级错位**：node --check ≠ 运行时健康；编译通过 ≠ 通道连通；单测 ≠ E2E。**每层缺一个一秒自检探针**。

## 4. 契约清单（要立的账本）

| 契约 | 内容 | 对账方式 |
|---|---|---|
| C1 页面↔壳 IPC | 事件名/payload/ack 协议（shell-ctl,shell-ack,v-ev,v-st）+ 权限归属 | 壳启动自检：发 echo 事件 3 秒内收 ack |
| C2 页面↔引擎 API | 端点清单（方法/路径/入参/出参）——页面 fetch 全部走 `api()` 帮助函数而非裸 fetch | 对账测试：清单 vs 引擎路由表逐条匹配 |
| C3 代理语义 | 改写规则（前缀/头/连接语义/鉴权 owner=代理唯一） | 代理自检：连续 10 个 keep-alive 请求全 200 |
| C4 交付账本 | repo↔云端文件版本（md5 清单落盘） | 部署后跑对账脚本，输出差异清单 |
| C5 壳资源清单 | Info.plist 权限/capabilities/版本 | 打包后自动验机脚本 |
| C6 数据隔离 | 声纹/实例数据测试写副本不写生产 | 测试守卫：断言生产数据路径未变 |
| C7 模块接入契约 | module.yaml 字段 + 运行时契约（三个环境变量、退出码、SIGTERM、网关回话）——《模块接入指南》docs/operations/modules/ | tests/test_module_install.py 装一个测试模块走一遍；deskop 从前端从目录装一遍 |
| C8 富消息显示投影 | 消息记录 → MessageView 投影（format/attachments 键省略规则、附件视图 url 三级解析、提示行确定性求逆）——specs/007-rich-message-rendering/contracts/display-projection.md；页面渲染安全底线：附件地址只消费服务端投影 att.url、消息内容不成为可执行 HTML | tests/test_rich_message_endpoints.py（投影契约/Range/编码 id/vendor/打开守卫）+ tests/test_rich_message_record.py（账本契约）；页面改动跑 ui_e2e 门槛 ①（node --check） |
| C9 壳↔页面能力握手（2026-12-12） | 壳在文档起始注入 `window.__DL_SHELL__ = {os, native_voice, voice_autostart}`（`platform::page_init_script`，仅对本机回环页面注入）；页面只读声明决定语音走哪条链、是否自启收音、窗口样式，**不在页面里判断操作系统**。壳换能力只改 `platform::page_capabilities()` 一处 | `mac-app/src/platform/mod.rs` 单测（声明带全页面路由用到的每个键 / 声明与编译进去的语音后端一致 / 注入脚本带来源守卫）；页面侧 `tests-ui/ui_e2e.py`；云端装包体检读真实页面核对（C11） |
| C10 出包清单（2026-12-12） | `mac-app/packaging/stage_common.py` 是「包里带什么、不带什么」的单一来源：引擎顶层目录、任何层级排除名与凭据面文件（`.env*`/`.envrc`/私钥证书）、`config/` 顶层本机状态与凭据面（module_data/modules.json/活配置/声纹…）、刻意要带的 gitignore 路径（voice-panel/；models/ 另按**权重白名单**只带引擎真会读的文件）、瘦身排除表、构建机身份置换的机制（每条必须等长，含全大写与 UTF-16LE 形态；**身份值不入库**——只住本机的 `identity.local.txt`，入库的是假值模板 `identity.example.txt`；`scrub` 没表即停，只有云端产线用 `--allow-missing` 声明「没表是预期的」，跳过并写明没洗）。两条产线脚本只留解释器与签名，一律调它。三道闸的底线是**「没扫到」不算通过**：路径不存在、空目录、读不了的文件、指向包外的软链、拿别的包顶替包里缺的依赖 | tests/test_packaging_stage.py：清单逐项 + 权重白名单 + 从零重建 + **两条产线脚本必须调公共模块、清洗表不许抄回脚本** + 必备清单点名的文件必须入库 + 排除名不误伤运行目录 + 清洗表每条等长 + scrub/residue 对「没扫到」的处理 + 身份表缺失/有错/声明可跳过三种走向 + 公开的源码里不许有身份值与本机路径 + 安全网路径确实被 git 忽略 + verify 三条分支 |
| C11 安装包体检（2026-12-12） | `mac-app/tests/installer_smoke.py`：装上 → 启动 → /health、出厂预置、/app、指标接口 → 页面能力声明与截图（带重试，等 WebView2 冷启动）→ 日志硬伤 → 硬杀壳不留孤儿 → 单实例 → 末轮日志 → 卸载 → 卸载残留；逐项 ✅/⚠️/❌ 成报告。按两种安装路径各跑一遍（`plain` 纯英文 / `zh` 中文用户名：带空格+中文）。体检自己的底线同 C10：查不到进程就停、检查手段出错记在该项名下、收尾失败不盖结论 | tests/test_installer_smoke.py（假引擎 + 假 WebView2 调试口验通过/不通过走向；装/卸/查进程/杀进程换成假的，在 mac 上把全流程控制流走一遍；两条真 PowerShell 用例只在 Windows 上跑）；云端 `.github/workflows/windows.yml` 的 lifecycle 真装真跑，`release-gate` 汇总「引擎测试 + 壳单测 + 出包体检」给出可用结论 |
| C12 引擎环境（2026-12-12） | 两个拉起点给引擎的环境是同一份约定、跨语言各写一遍：壳 `platform::engine_env()`（Rust）与引擎 `engine_child_env()`（Python）都给 `PYTHONUTF8=1`、`PYTHONIOENCODING=utf-8`、`PYTHONPYCACHEPREFIX=%LOCALAPPDATA%\DigitalLife\cache\bytecode`（缓存挪出安装目录，卸载才卸得净；拿不到绝对路径就不设）。macOS 两边都不给 | tests/test_platform_compat.py：拿 Rust 源码对账——键集合、两个定值、缓存目录层级，两边必须一致；macOS 两边都必须是空 |

## 5. 工作方式约定（回答"怎么让你有这个思维"）

这不是"思维"，是**机制**。缺的四条，立起来：

1. **改动影响面声明**：每次跨模块改动，动手前先输出三行——动哪些模块/断言哪些契约/验证哪些探针。zhp 见到缺声明可以直接打回。
2. **契约即文件**：C1-C6 落盘为 specs 或 contracts/*.json，代码消费清单而不是硬编码（页面 `api()` 帮助函数吃 C2 清单）。
3. **探针门槛**：每个通道一个一秒自检（C1 echo、C3 keep-alive×10、C4 对账脚本、C5 验机），交付=探针全绿，不给"编译过了就算完"留位置。
4. **报错先归属**：以后我报问题必须带模块归属（"壳/代理"而不是"有个问题"），归属不了=模块地图有洞=先补地图。
