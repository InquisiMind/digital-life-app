# 模块机制 · 设计 v4（模块回归：万能容器，契约必填 × 运行体可选）

> 2026-11-06 · zhp 终版定调：**建生态必须定义模块**；把所有现存事件都定义为模块-事件；模块列表→详情内含事件列表/token/新增事件类型；支持空模块（仅声明，无运行体）。空模块也必填**鉴权+事件**——内容可空，空的是"运行在哪"。
> **v4 = v2 的容器 + v3 的对接面（合题）**：v3 的三个对接面（token+网关 / MCP / skills）保留，降为模块的可选组成部分；"模块"回归为组织与身份单位。运行是否与引擎进程绑定 = manifest 字段（runtime），不再是分类问题。
> 性质：设计文档。Spec Kit Mode: none——实施按 §7 另立任务。

---

## 0. 模块模型：两轴

### 0.1 轴一：必填契约（任何模块都有，包括空模块）

- **身份**：全局唯一模块 ID（= 事件命名空间 + 工具前缀）
- **事件**：本模块声明/拥有的事件类型
- **鉴权**：声明申请的授权书（event_types + rate_limit）→ 引擎签发 token（哈希存储，仅显示一次，撤销即死）

### 0.2 轴二：运行体（可选三态）——"跑在哪/是否与进程绑定"

| runtime | 含义 | 谁能用 |
|---|---|---|
| `inprocess` | activate.py 进程内注册，与引擎同进程 | **仅 first-party**（builtin），随包分发 |
| `external` | 连接器程序在引擎外自跑，持 token 调网关 + 可选 MCP 供手 | 生态/第三方 |
| `none` | 无程序，纯声明 | DIY：自己写脚本发事件；或纯事件类型定义 |

### 0.3 module.yaml（唯一声明文档）

```yaml
name: stock-watcher            # 全局唯一 ID
version: 1.0.0
author: zhp
description: 盯股价异动，跌破关注线叫醒我     # agent 面向，「你」视角
runtime: external              # inprocess | external | none
  # run: "python3 connector/watcher.py"   # cwd=模块目录；managed 时 supervisor 用
  # run_mode: managed | manual             # 托管（引擎拉起+监督）| 自管（用户自己跑）
events:                        # 必填：本模块的事件类型（定义见 events.yaml）
  - stock.price_alert
auth:                          # 必填：申请的授权书
  emit: [stock.price_alert]
  rate_limit: 60/h
config_schema:                 # 可选：业务参数声明（VS Code contributes.configuration 模式）
  - {key: watch_price, type: number, default: 200, title: 关注价}
tools:                         # 可选：供手（MCP server 引用）
  - mcp: stock-mcp
```

### 0.4 运行启动与配置（v4.1，设计方法论六步产出）

**实体抽象**：模块（契约）≠ 运行体（代码）≠ 进程（跑在哪）——三者拆开后，运行情况 = (运行体 × 启动者 × 位置) 的合法组合，收敛为：

| 情况 | 运行体 | 启动者 | 位置 | 面向 |
|---|---|---|---|---|
| ① 内置随引擎 | inprocess | 引擎 load_extensions | 引擎进程内 | first-party |
| ② 托管连接器 | external | 引擎 supervisor（拉起+退避重启） | 本机独立进程 | 普通用户主形态 |
| ③ 自管连接器 | external | 用户自己 | 本机（真远端=桥在本机归②；直连 v2） | DIY/进阶 |
| ④ 纯声明 | none | 无 | — | DIY 最轻 |

**配置三类分治**（每类属主/存储/生命周期不同）：

| 配置实体 | 谁写 | 存哪 | 生命周期 |
|---|---|---|---|
| 对接凭据（token+网关地址） | 引擎签发 | 模块持有，引擎存哈希 | 撤销/轮换即死 |
| 业务参数（config_schema 驱动） | 用户在面板改 | 引擎代存模块数据目录 | 改后重启模块进程生效 |
| 上游凭据（模块连自己世界的 key） | 用户 | 模块自治，引擎不识语义只代为保密存储（UI 脱敏） | 跟随模块 |

启动者裁决：supervisor 放**引擎侧**不放壳侧——引擎常驻（004 master 统一躯体），壳可能先退；MCP 的 stdio 子进程同由 client 管理先例。v1 一级功能：F01 supervisor、F02 schema 配置面板、F03 token 轮换；明确不做：壳管进程（F07）、按需运行（F06）、远程直连（F08→v2）。

### 0.5 进程注册与对接标准（"伴随系统运行"的标准化，v4.2）

manifest runtime 段（external 型）：

```yaml
runtime:
  kind: external
  run_mode: managed              # managed（引擎拉起+监督伴随）| manual（用户自跑）
  run: "python3 connector/watcher.py"   # 启动命令，cwd=模块目录
  restart: { max_backoff: 60s }  # 可选，默认 1s→60s 指数退避
```

**七条对接标准**（作者照做即可伴随系统运行）：

1. **拿配置**：引擎拉起时双通道注入——环境变量 `DL_MODULE_TOKEN / DL_GATEWAY_URL / DL_MODULE_DIR` + `<data_dir>/connection.json` 同内容文件；业务参数与上游凭据在 `<data_dir>/config.json`（引擎按 config_schema 校验写入，模块只读）
2. **发事件**：唯一接口 `POST {DL_GATEWAY_URL}/module-gateway/v1/events`，Bearer token
3. **日志**：stdout/stderr 引擎全收，落该模块日志文件（面板可看）
4. **退出语义**：0=正常停止（不重启）；非 0=崩溃（退避重启）；连续失败→标记 failed 停止重试（防雪崩，面板红点）
5. **停止**：引擎先 SIGTERM 宽限 5s 再 SIGKILL；连接器应优雅退出
6. **伴随运行**：`run_mode: managed` = 引擎启动时按序拉起、常驻伴随、引擎停止时反向全停——一行声明的标准行为，模块不自写守护
7. **语言无关**：任何能跑进程+发 HTTP 的实现均可（python/node/bash/二进制）

### 0.6 配置渲染文档（config_schema）与两级连锁（v4.2）

**config_schema 渲染规则**：type 决定控件（number→数字框 / select→下拉 / bool→开关 / secret→脱敏密码框），default 预填；引擎按 schema 校验写入 `<data_dir>/config.json`；模块详情页自动出现"配置"分区。作者一份 yaml，表单白得。

**两级启用的连锁**：

```
系统级（引擎，一份）                      实例级（每个 agent，各一套）
模块启用开关（总闸）            ──┐
模块授权书（token→能说什么）      │ 总闸断，       实例订阅面（这个 agent 听什么）
模块业务配置（全局一份）        ──┘ 下面全失效     实例工具面（这个 agent 能用哪些手）
```

- 事件到达 = 模块启用 ✓ × 类型在授权书 ✓ × 该实例订阅 ✓ → 才进唤醒决策。模块停用 = 总闸断：事件不进总线、工具全部消失，实例侧零改动（订阅面保留，重启即恢复）。
- 模块业务配置引擎级一份，实例差异靠订阅表达；per-instance 配置覆盖列 v2。
- **设置页 = builtin 模块配置渲染的聚合页**：语音/飞书/作息的现有设置项即各 builtin 模块的 config_schema（我们写 schema），外部模块同机制（作者写 schema）——一套渲染两种填充，最终设置页与模块详情同皮。内置模块配置重（系统级设置）、外部模块轻（token+少量参数），是同一机制的自适应结果。

### 0.7 工具注册与归属（解耦原则，v4.2）

- **工具注册表 = 唯一权威**：工具定义（name/schema/toolset/check_fn）必须活在全局注册表，这是"工具定义还是得有的"的落点。
- **归属 = 元数据不是绑定**：工具条目带 `module` 字段（与事件全归属同招，复用同一模式）——基座核心工具归属"基座"（无模块）、builtin 工具归对应模块、MCP 工具归提供它的模块、独立 MCP server 不挂任何模块照样存在。
- **显示**：模块详情页展示"本模块贡献的工具"——按归属过滤的视图，不是工具的存储地；工具的注册/注销/schema 只在注册表手里。
- **解耦保证**：agent 用工具不问出身（工具面由实例级 toolset/check_fn 决定）；模块不是工具存在的必要条件。

目录形态：

```
<name>/
├── module.yaml                # 唯一声明（装前可见，不 import 代码即可读）
├── events.yaml                # 事件类型定义（payload_schema/debounce/wake_prompt，§2）
├── activate.py                # 仅 runtime: inprocess（first-party）
└── connector/                 # 仅 runtime: external（连接器程序 + README，引擎外跑）
```

---

## 1. Mod 管理器逻辑映射（调研结论）

| Mod 管理器（Vortex/MO2） | 本设计对应 |
|---|---|
| staging 目录 + metadata manifest，启停不删文件 | modules 目录 + module.yaml；启停走 modules.json，内容与状态分离 |
| 部署模型二选一（MO2 虚拟化 / Vortex 链接部署） | 运行体三态（runtime 字段）——把"部署在哪"也声明化 |
| 唯一 mod ID + 版本 | 唯一模块 ID + `<module>.<event>` 命名空间 + 工具前缀守卫 |
| 文件覆盖冲突检测 / 加载顺序 | **不需要**——命名空间隔离天然无文件冲突、事件无覆盖关系；只做 ID 冲突守卫 |
| profile 启停 | modules.json 单一状态源，重启生效（v1） |

结论：mod 管理器最重的两块（文件冲突、加载顺序）在我们的命名空间模型下结构性消失，只需保留 manifest/启停/守卫三件。

---

## 2. 事件机制（说清楚，沿用 v3 定稿）

- **事件 = 世界事实 = agent 被唤醒的唯一原因**；语音转写/飞书消息/定时器/连接器上报全归一。
- **事件类型声明（events.yaml）**：payload_schema / debounce_window_s / merge_policy / priority / consumption_policy / **wake_prompt 模板**——一条 yaml 拿全唤醒线。
- **唤醒链**：提交 → 写账 → 防抖 → 两层准入 → 风暴抑制 → `_wake_or_inject`（空闲唤醒 / 工作注入 / 排队）。
- **两层准入**：①源授权（token→类型白名单，谁有资格说）②实例订阅（谁想听，既有 `_subscription_allows`）。全接管 ≠ 全唤醒，订阅面即准入面。
- **全归属（v4 新增）**：所有现存事件归属 builtin 模块（语音/飞书/调度/…）——注册表加 `module` 元数据字段，**不重命名，零迁移**；新事件类型强制 `<module>.<event>` 命名空间。

---

## 3. 对接面（保留 v3，降为模块的组成）

| 需求 | 形态 | 在模块里的位置 |
|---|---|---|
| 推事件叫醒 agent | token + 网关 `POST /module-gateway/v1/events`（Bearer） | auth 授权书 + runtime=external/none |
| 供工具给 agent | MCP server（业界标准，引擎已有 mcp_client） | tools 字段 |
| 教 agent 知识 | skills（def 文件） | 模块目录可捆绑 skills/ |

注册协议不变：Mac 端添加模块 → 读 module.yaml 展示授权项 → 用户确认 → 本地管理 API 签发 token（仅显示一次）→ 运行时 Bearer 调网关 → 撤销即死。特权分离不变：模块只有发言权，行动权在 agent，供手走 MCP。

---

## 4. 管理 UI：模块列表 → 模块详情（zhp v4 口径）

- **模块列表**：全部模块（builtin / external / none 三态徽章），装了什么一目了然。
- **模块详情**：
  - 事件列表（本模块的类型 + 各自触发次数/最近触发）
  - token 管理（签发/轮换/撤销）
  - 新增事件类型（给该模块加类型 = 扩授权书）
  - 工具（MCP）清单
  - 启停开关
- 基座 builtin 模块同列其中（含语音/飞书/作息/闹钟…）——产品自解释：用户看到的就是"我的生命由哪些模块组成"。

---

## 5. 信任边界（不变）

- `inprocess` = 边界内 = 君子协定（first-party 专属，生态永远不开这扇门）。
- `external` / `none` = 边界外 = token 硬闸。
- 网关 v1 只绑 127.0.0.1；外部设备的桥进程跑本机、桥再连设备；LAN/远程连接器 v2（TLS+配对码）。

---

## 6. 内置模块化路线（渐进）

1. **元数据归属先行**（零代码抽离）：注册表加 `module` 字段，把现存事件/工具归属到虚拟 builtin 模块——管理 UI 立刻有完整模块视图。
2. **代码抽离分批**（解耦难度序）：IM 通道适配器（最干净）→ 闹钟功能（调度机制留基座）→ 作息/体征（慎动，疑似自主神经系统）。
3. 抽离走既有 extension registry 的 business 式 activate（`builtin/` 根），不在 v1 关键路径。

---

## 7. v1 实施清单

> **进度（2026-12-04）**：G5 ✅ 接线完成——引擎启动时拉起全部托管模块、停止时全停（`infrastructure/http/server.py`），监督器补了按登记表对齐、重启、日志落盘、真实网关端口、cwd=模块目录、无令牌不拉起、稳定运行后再崩不累计熔断、`runtime.restart.max_backoff`。G3 ✅ 「添加模块 → 从目录安装」：预览授权项 → 确认 → 登记或更新（令牌不变）→ 写凭据文件 → 事件并入注册表 → 声明的 MCP 服务写入配置并热载 → 捆绑技能进查找链 → 托管且启用的立刻拉起；列表和详情带进程状态、日志尾部、工具清单、模块命令行、「重启进程」。G4 ✅ 对接文档 =《模块接入指南》（`docs/operations/modules/module-integration-guide.md`），示范 = deskop（`modules/desktop-operator/`，第一个走完整条链的真实模块）。另补三样通用能力：MCP 工具组 `open_via`、网关 `instance: "*"` 广播、`digital-life module` 命令行（和页面同一套接口）。还有一个接入时才暴露的缺口一并补了：引擎是「主进程 + 每个实例一个执行进程」，工具表和事件类型表各一份、启动时按文件装，热载只到主进程——现在执行进程每拍唤醒前对一次账（`infrastructure/registry_sync.py`），装完模块实例下一次醒来就看得见，不用重启。决策记录 ADR-0004。
>
> **进度（2026-11-06）**：G1/G2 ✅ 已实现（`infrastructure/module_store.py` + `application/api/module_routes.py` + event_registry 归属字段，`tests/test_module_gateway.py` 12 绿；server.py 已挂载）；G5 supervisor 类 ✅ 已实现（`infrastructure/connector_supervisor.py`，`tests/test_connector_supervisor.py` 6 绿）**待启动接线**；G3 ✅ Mac 端落地——设置页独立 `interfaces/web/app-shell/settings.html`（iframe 挂 index.html，飞书式左分区导航+右内容面板；列表/详情/添加/token 签发/启停/config_schema 表单/事件总览全通，浏览器端到端实测），与父壳 postMessage 四桥（init/close/主题/声纹进度）+ 自启 shellCall RPC；G4 未动。遗留：index.html 残留无用设置样式块（清理项）；主题/鉴权 helper 两文件同源副本，后续抽 shell.css/api.js。

| 任务 | 内容 | 验收探针 |
|---|---|---|
| G1 模块网关 | token 签发/撤销 + 校验链（token→授权书→payload_schema→订阅→限速） | 合法→入账唤醒；错 token→401；越权→403；撤销→401 |
| G2 模块归属元数据 | 事件/工具注册表加 `module` 字段，现存全归属 builtin 虚拟模块 | 管理 UI 模块列表完整呈现，事件全部有归属 |
| G3 模块面板 | Mac 端：列表+详情（事件/token/新增事件类型/启停/**config_schema 配置表单**/运行状态） | 添加 none 模块→拿 token→脚本发事件→详情见活动 |
| G5 连接器 supervisor | 引擎侧托管拉起+退避重启+状态上报（run_mode=managed） | 杀掉托管连接器进程→自动复活；改 config→进程自动重启生效 |
| G4 对接文档+示范 | 事件机制一页 + 可跑例子（股价连接器 15 行）+ 真实示范 | 新手 30 分钟跑通；示范连接器真实唤醒 agent |
