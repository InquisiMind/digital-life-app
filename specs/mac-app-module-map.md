# Mac 端模块地图与契约账本 · v1

> 性质：架构复盘（2026-11-04，zhp"梳理模块关系/审视框架"指令）。
> 本文回答三件事：①模块现在**实际**长什么样（不是设计书上的样子）②今天每一个坑**归属哪个模块**（验证"一秒定位"可行）③跨模块通道的**契约清单**——契约缺失就是坑的来源。
> 维护约定：每次跨模块改动，先改这份账本再动代码；每个通道必须有对账测试。

---

## 1. 模块地图（现状实况）

```
┌─ Mac 壳（Rust，mac-app/）────────────────────────┐
│ main.rs        窗口/托盘 + 事件桥(shell-ctl/ack)  │
│                + 本地代理(18420)                  │
│ cloud_voice.rs 语音连接器：ws 客户端+麦克风+播放  │
│ capabilities   remote IPC 契约（ACL）             │
│ Info.plist     TCC 权限声明（麦克风）              │
└──────┬───────────────┬───────────────────────────┘
       │ fetch(被代理改写) │ event: shell-ctl→ack / v-ev←
       ▼                ▼
┌─ 页面 app-shell/index.html（HTML+CSS+JS 单文件）──┐
│ 14 个 fetch 端点硬编码 │ dispatchVoiceEvent 渲染 │
│ fetch wrapper 自动带访问码（与代理注入冲突过）      │
└──────┬───────────────────────────────────────────┘
       │ 代理 → /dlapp/ + X-Access-Code → nginx → :8642
       ▼
┌─ 云端引擎（/opt/digital-life，master + worker 进程）┐
│ voice_ws_routes   ws + push_event/push_tts + API  │
│ web_voice.py      hub（master 侧会话账本）          │
│ voice_output.py   speak/TTS（worker 侧，跨进程推回）│
│ employee/app_config/system routes                    │
└───────────────────────────────────────────────────┘
       ↑ systemd unit（venv/绑址）+ nginx conf（map/前缀）+ 手工 scp（无账本）
```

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

## 5. 工作方式约定（回答"怎么让你有这个思维"）

这不是"思维"，是**机制**。缺的四条，立起来：

1. **改动影响面声明**：每次跨模块改动，动手前先输出三行——动哪些模块/断言哪些契约/验证哪些探针。zhp 见到缺声明可以直接打回。
2. **契约即文件**：C1-C6 落盘为 specs 或 contracts/*.json，代码消费清单而不是硬编码（页面 `api()` 帮助函数吃 C2 清单）。
3. **探针门槛**：每个通道一个一秒自检（C1 echo、C3 keep-alive×10、C4 对账脚本、C5 验机），交付=探针全绿，不给"编译过了就算完"留位置。
4. **报错先归属**：以后我报问题必须带模块归属（"壳/代理"而不是"有个问题"），归属不了=模块地图有洞=先补地图。
