# 鉴权与多租户模型 · 设计 v1

> 2026-11-04 · zhp 拍板：产品用户=**账号密码**；运维后台=**独立域名/端口**（与产品网关物理隔离）。
> 背景：服务将从"单访问码自用"走向"多用户产品"——每个用户只看得到自己创建的实例；zhp 作为运维者有全局管理后台。现状是单访问码全权单因子（无用户概念），bare 接口绑默认实例——多租户语义下属越权级别缺陷，必须先立本模块再扩用户。
> 状态：设计定稿，实现排当前修复批次之后。

---

## 1. 角色与凭据（两套完全隔离）

| | 产品用户 | 运维者（zhp） |
|---|---|---|
| 凭据 | 账号+密码（可配邀请码注册） | 运维账号（独立，与用户库不共表） |
| 载体 | Mac 应用登录页 → 会话 token | 独立域名/端口的运维后台 → 运维会话/Basic |
| 视角 | 仅自己创建的实例 | 全部用户、全部实例 |
| 入口 | Mac 应用内（闭环） | 独立域名/端口（**绝不进产品分发面**） |

隔离铁律：用户 token 在运维后台无效；运维凭据在产品 API 无效；两套会话存储独立。

## 2. 归属模型

- 实例创建时记录 `owner_user`（apps/{id}/config/app.yaml `owner:` 字段 + 集中用户表 `config/users.json`：账号哈希/uid/邀请来源）。
- **归属校验中间件**（唯一评估点）：所有 `/api/employee/{iid}/*`、`/api/app/instances/{id}/*` 在现有实例上下文染色后追加 owner 校验——token 用户 ≠ owner → 404（不泄露存在性）。
- **bare 形式废除**：`/api/employee/todos` 等无实例号形式在多租户下无语义 → 410（迁移期：仍返回默认实例但响应头标 `X-Bare-Deprecated`，产品端已全部改写为 prefixed）。页面侧改写规则已上线（fetch wrapper → prefixed），本条只是服务端兜底语义。

## 3. 会话与传输

- 登录：`POST /api/auth/login {account, password}` → `{ok, token, expires_at}`；`POST /api/auth/register {account, password, invite?}`（邀请码可关）；token 服务端会话表（复用 consulting login 会话先例，独立表不与 customer 混）。
- 传输：页面 fetch wrapper 统一带 `Authorization: Bearer <token>`（与 X-Access-Code 并存过渡，最终 X-Access-Code 退役为运维面/机器码）。
- token 过期：Mac 端 401 → 引导重新登录（登录窗复用首启向导样式）。
- 密码存储：scrypt/PBKDF2 哈希+盐；不存明文；找回=运维者后台重置（v1 不做自助找回）。

## 4. 网关与部署

| 面 | 入口 | 鉴权 |
|---|---|---|
| 产品 API（Mac 应用消费） | 现有域名 `/dlapp/`（nginx） | nginx 校验访问码（过渡）→ 换成校验用户会话（nginx auth_request 打引擎 /api/auth/verify） |
| 运维后台（页面+全局 API） | **独立域名/端口**（如 ops.<domain> 或 :8643 独立 server 块） | 运维账号登录（与用户体系不共表） |
| 运维者本机直连引擎 8642 | 127.0.0.1 绑定不变 | ssh 隧道/本机访问 |

## 5. 分阶段实现

- **阶段 1（鉴权地基）**：users.json + login/register/verify 端点 + owner 归属字段与校验中间件 + bare 废除语义 + Mac 登录页（首启向导插登录步：已有账号登录 / 新用户注册）。
- **阶段 2（运维后台独立）**：独立域名/端口部署运维面（现有 /employee /system 页面+全局 API 迁入），产品网关摘除管理台页面路由。
- **阶段 3（自助化）**：邀请码注册开合、密码自助修改、多设备会话管理。

## 6. 迁移与兼容

- 现有实例（6f307170 小满、7ff1170c 小张等）→ 阶段 1 上线时由运维者后台指定归属（运维动作，逐个绑给对应账号）。
- 过渡期访问码继续可用（等价于"未绑定用户的旧凭据"，只进运维面）；产品用户全部走账号。
- 测试实例与生产用户隔离原则不变（config/voiceprint 等共享数据已有隔离教训）。

## 7. 开放点（实现前需拍板）

1. 账号是否即"昵称"？Mac 端展示用户名用 account 还是另立昵称字段（建议：account 即可，展示名=account）。
2. 一用户实例数上限（建议 v1 不限，观察后再限）。
3. 邀请码：v1 是否开放自助注册（建议：默认关闭，运维者后台手动建账号，邀请码列阶段 3）。


## 8. 身份锚点（user ↔ agent ↔ session，2026-11-04 zhp 追问后定稿）

```
user_id ──拥有（持久，agent app.yaml owner_user）──▶ agent（实例）
   │
   └─登录态（临时，session 表 token）──▶ HTTP 会话
```

- **归属主体 = agent**：`owner_user` 存实例 app.yaml；用户换设备/重置密码不影响归属。
- **凭据主体 = session**：token→uid 只回答"这次请求是谁"，不回答"有什么"。
- **鉴权 = session.uid × agent.owner_user 比对**。不匹配 → 404（不泄露存在性）。
- **agent/worker 是独立调用方**：进程间访问引擎接口（push_tts 等）凭据=实例内部凭据（instance secret），不是用户 token——v1 回环绑定+实例 token 双保险。

## 9. 解耦框架：凭据/策略/执行三层分离（2026-11-04 zhp"逻辑解耦么"追问后定稿）

| 层 | 职责 | 不知道的事 |
|---|---|---|
| ① 凭据层（infrastructure/auth） | 账号/会话/token 签发与验证 | 任何业务路由 |
| ② 策略层（路由声明） | 每条路由注册时声明 `auth=` 与 `owner_scope=` | 如何验证 |
| ③ 执行层（统一中间件） | 读声明→校验→注入 uid→owner_scope 时比对归属 | 具体路由语义 |

**默认 deny**：未声明策略的路由一律拒绝。新增功能注册时一行声明，零改动鉴权代码。

## 10. 调用方域矩阵（"是否所有接口都要鉴权"的正解：全有策略，策略各异）

| 调用方 | 凭据 | 策略 | 归属校验 |
|---|---|---|---|
| 页面用户 | user token | user + owner_scope | 必做 |
| Mac 壳（语音 ws/代理） | 同用户 token | user + owner_scope | 必做 |
| worker/daemon 进程 | 实例内部凭据 | internal（回环+实例 token） | 不适用 |
| 运营者 | operator session | operator | 全局无限制 |
| 外部程序（OpenAI 面） | API key（既有 API_SERVER_KEY） | public-with-key | 按 key 绑定 |
| 登录/健康探针 | 无 | public | 不适用 |


## 11. session 两层语义与数据隔离（2026-11-04 zhp 追问后核实定稿）

### 11.1 session 两层

| 层 | 是什么 | 鉴权关系 |
|---|---|---|
| **登录 session**（人类） | 登录态：token→uid | 鉴权的唯一凭据面。成功→发 token 进应用；失败→踢回登录页（v1 无访客模式：云端对话产品未登录无可用功能，直接登录页最简单最安全；"本地演示访客"列 v2 可选） |
| **agent session**（实例执行） | wake session（tx_xxx）/语音 ws session/生命周期 affair | **不对外鉴权**——API 面没有按 session id 操作的入口，外部不可直达；归属由 agent 归属覆盖（agent 属于谁，它的 session 就属于谁） |

### 11.2 数据隔离现状核实（已按 agent 挂钩，结构不动）

| 数据 | 存储 | 多租户判定 |
|---|---|---|
| 消息/对话/记忆/待办/日程/项目/affairs/vitals | `apps/{id}/data/*.db` **每实例物理独立** | ✅ 天然按 agent 挂钩——只需 owner 访问控制，不改表结构 |
| 事件总线 events 表 | 每实例 state.db 内，channel=`instance:{id}` 前缀双保险 | ✅ 同上（实测 6f307170 库 1796 条全为本实例 channel） |
| 声纹注册样本 | `apps/{id}/data/voiceprint.npy` per-instance | ✅ |
| **声纹质心注册表** | `config/voiceprint/speaker_registry.json` **系统级共享** | 🔴 唯一要改结构的共享表：多租户下改 per-user（`config/voiceprint/users/{uid}/registry.json`）——用户 A 的声纹不得进用户 B 的识别环境（历史上该表已被测试数据污染过一次，共享面越大越危险） |
| budget_log | 每实例 state.db | ✅；`/api/system/budget/series` 聚合面属运营面（运维鉴权） |
| 用户表/登录会话表 | 无（新增 users.json + 会话存储） | 新建（§3） |

**结论**：zhp 判断正确——消息历史/待办/项目等**和 agent 挂钩即可，不改结构**。要动的只有：声纹共享表 per-user 化 + 新增两张鉴权表。

### 11.3 鉴权流程（zhp 口径定稿）

凭证输入 → 校验 → 成功发 token 进应用；失败 → 踢回登录页（v1 无访客模式）。

### 11.4 后端结构改造总清单（多租户视角）

1. infrastructure/auth（凭据层，新）
2. auth_routes（login/register/logout/verify，新）
3. owner 归属中间件 + bare 废除（middleware 默认 deny + 路由声明策略）
4. 声纹质心表 per-user 化
5. 语音 ws 连接带 token（连接时校验，同中间件）
6. nginx：产品面 auth_request + /dlapp/internal/* deny
7. 运维后台独立端口（8443 ssh 隧道，阶段 2 独立域名）
8. 存量实例 owner 绑定（运维后台动作）


> **⚠️ 适用范围修正（2026-11-05，二次）**：云端组件最终=**代理计费网关**（specs/local-first-architecture.md §9）——注册仅为计费统计（充值/余额/代理 key），非数据隔离；游客不注册也完整使用本机（BYOK）。
> **⚠️ 适用范围修正（2026-11-05）**：本设计面向"云端多租户 SaaS"形态。架构终态已定稿为**全本地**（specs/local-first-architecture.md §8）——单机形态下设备主人=所有实例主人，本机回环访问不需要登录体系；本设计仅**信箱网关的轻量账号**与**运维后台独立鉴权**两处仍然适用，owner 归属中间件/登录页/bare 废除等不再需要。
