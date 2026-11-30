# 小镇沙盒（town module）

外置模块：一句话定义一个世界 → 批量创建「居民」实例（普通的 Digital Life 实例，
被沙盒隔离）→ 居民按作息与事件自主生活 → 用户以「新人」身份进镇对话，居民不知道
用户是人类。一局有头有尾（阶段推进到结局），可重置 / 重开 / 解散。

对应特性：`specs/006-town-sandbox/`（spec / plan / tasks）。

## 形态与边界

- 独立进程，与基座五层**互不 import**：事件走模块网关、工具走机器级 MCP、
  实例文件按 `apps/<uuid>/` 文件契约写。
- 对基座的全部改动只有两处（zhp 2026-11-29 拍板）：
  1. **FR-014** 实例级 L4 覆盖（`persona/L4_PROMPT.md` 整段替换，`domain/identity/agent_definition.py`）；
  2. **FR-046** MCP 工具调用附带调用者身份（`X-DL-Instance` 头，引擎注入、模型不填写不可伪造，
     与发言工具的发送者标注同模式）。

## 启动

```bash
# 引擎先跑起来
.venv/bin/digital-life start

# 模块（首次会自动向引擎登记：POST /api/modules + PUT mcp-servers/town）
modules/town/run.sh                # 等价：cd modules/town && ../../.venv/bin/python -m town
# 可选参数：--port 8790（默认读 TOWN_PORT / config.yaml 的 port）
```

登记幂等：token 只在首次注册时明文返回一次，之后存 `modules/town/data/token`
（丢失会自动 rotate 取新的一把）。`modules/town/data/` 不入 git。

模型凭据（一句话生成用，与引擎同款 OpenAI 兼容端点），任选其一：

```bash
export TOWN_LLM_API_KEY=...  TOWN_LLM_MODEL=glm-5.2  TOWN_LLM_BASE_URL=https://open.bigmodel.cn/api/coding/paas/v4
# 或写 modules/town/config.yaml：{ llm_api_key: ..., llm_model: ..., port: 8790 }
```

没有凭据也能玩：用内置世界「勇者小镇·曦望镇」（`use_builtin_world` → `init`）。

## 使用（对建镇助手，如小满，说人话即可）

- `mcp_town_draft("建一个勇者小镇，八个居民", 8)` → 生成可手改的世界规格 YAML（存 `data/specs/`）
- `mcp_town_use_builtin_world()` → 直接采用内置世界
- `mcp_town_init(builder="小满")` → 批量创建 8 个居民实例并启动世界（任一失败整体回滚）
- `mcp_town_status()` → 世界值 / 阶段 / 居民 / 时钟
- `mcp_town_pause / resume / set_speed` → 暂停、继续、调速（1 游戏日 = 3 真实小时）
- `mcp_town_reset()` → 世界值与事件回初始，居民与记忆保留
- `mcp_town_restart(builder=...)` → 重开一局（居民重建、记忆清零）
- `mcp_town_dissolve(confirm=true)` → **先存档全部居民**（`data/archives/`），再批量停止并删除

页面：<http://127.0.0.1:8790/> —— 地图、居民卡、时间线、以「小白」身份走/说（3 秒轮询）。

## 世界在跑什么

- **居民** = 普通实例，每人 5 个文件（app.yaml 无通道、白名单只含 5 个行动工具 + 记忆 + 休息；
  secrets.env 复制建镇者的模型密钥；event_subscriptions 只订 `town.event`；
  LIFE_PERSONA.md 入戏人格；L4_PROMPT.md 实例级覆盖生命周期提示词——不出现「人类/主人」）。
- **事件** 只有 `town.event` 一种，载荷 `{kind, headline, body}`，唤醒提示词 `{headline}\n\n{body}`。
  开场 / 时段到点 / 被搭话 / 世界异变 / 个体触发 / 对抗结果 / 结局 全走它。
- **对话通道**：通道存客观原话；按坐标距离路由——≤1.0 清楚、≤2.5 占位符残话
  （带「隐约听到{来处}…」）、≤4.0 只有声音、更远听不到；喊 ×1.5，压低声音只有指定对象听得清。
  居民互说不即时唤醒（合并进下一次醒来）；用户当面说得清的人即时被唤醒。
- **判定** 全部确定可复现（随机种子 = 镇 id + 记录序号 + 参与者）；模型只选择行动。

## 故障排查

| 症状 | 处置 |
|---|---|
| 模块起不来 `引擎不可达` | 先 `.venv/bin/digital-life start`；或 `TOWN_ENGINE_URL` 指对端口（默认 8642） |
| 居民不动 | 看 `digital-life logs -f` 里 `GATEWAY_EVENT` 日志；确认居民 `apps/<iid>/config/app.yaml` `active: true` |
| 工具面没有 mcp_town_* | 引擎日志里查 MCP server `town` 热载；模块必须先于居民启动 |
| 「你不是本镇居民」 | 调用者头（X-DL-Instance）没到——确认引擎是新代码（FR-046），且调用者是居民实例 |
| token 泄漏/想换 | 删 `modules/town/data/token` 后重启模块（自动 rotate），或在引擎模块中心撤销 |
| 想清掉一切 | `dissolve`；残留实例可用「模块中心」的删除或 `DELETE /api/system/instances/<iid>` |

## 测试

```bash
.venv/bin/python -m pytest tests/town tests/test_agent_definition_l4.py tests/test_mcp_caller_identity.py
# 回归：tests/test_module_gateway.py tests/test_event_subscription_gate.py
#       tests/test_instance_tool_filter.py tests/test_architecture_layers.py
```
