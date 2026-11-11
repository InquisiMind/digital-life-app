# 社区生态接入设计（2026-11-11 zhp 立项）

> 定位：让 digital-life 接入**社区已有的能力生态**（MCP / Skill / CLI），
> 而不是事事自建。自有模块机制（事件授权书/网关校验链）还不成熟且是私有
> 格式——**不作为社区接入的主路径**，定位为深度接入档（P3 观望）。

## 一、生态形态盘点

| 形态 | 社区规模 | 接入成本 | 判定 |
|---|---|---|---|
| **MCP Server** | 数千个（mcpservers.org / mcp.so / glama 排行 + 官方 reference servers） | 中（client+运行体） | **P0 主路径** |
| **Agent Skill**（SKILL.md，Anthropic 开源格式） | 快速起量（anthropics/skills 等） | 极低（落盘+注入索引） | **P1** |
| **CLI 工具** | 几十年生态 | 零（terminal 工具天然可调） | **P2 规范化** |
| HTTP API / OpenAPI | 无限 | 中（OpenAPI→MCP 桥或通用代理） | 观望（有 feishu_call 先例） |
| 自有模块/事件机制 | 私有 | — | P3 深度档（成熟后再推社区） |

## 二、设计原则（四铁律的生态版）

1. **社区标准优先**：能 MCP 就 MCP、能 SKILL.md 就 SKILL.md，零自有包装层。
2. **兼容业界配置格式**：`mcpServers` JSON（ZCode/Claude/Cursor/Codex 同构，
   stdio=command+args+env / http=url+headers）——支持**直接粘贴接入**。
3. **唯一权威不变**：一切能力（tool/MCP/skill）进系统层能力注册表，
   实例订阅双层准入（系统注册 × 实例勾选）——复用 11-06 定案。
4. **凭据三类分治不变**：env 注入（stdio）/ headers（http）/ 配置表单（模块
   config_schema 渲染复用）。

## 三、P0：MCP 接入 + 可接入服务目录（本轮设计详案）

### 3.1 引擎侧：MCP client（新件，中等）

- 双 transport：stdio（子进程，env 注入凭据）+ streamable HTTP（url+headers）。
- 工具命名空间隔离：`mcp__<server>__<tool>` 进工具注册表（与 ZCode 同构），
  注册表唯一权威不变；`get_toolset_for_tool` 返回 `mcp:<server>` 之类 toolset。
- 生命周期：stdio 进程由 **supervisor managed 运行体**托管（模块机制 v4.2
  的运行 4 情况之一：一行伴随、退出语义防雪崩、崩溃自愈）——不新建机制。
- 失败语义：server 连不上=该组工具标不可用（check_fn 模式，与 mss 教训一致：
  **清单必须如实**），不拖垮其余工具。

### 3.2 系统层：可接入服务目录（新 UI 一页）

设置 → 能力注册 →「服务目录」：

- 数据源=出厂 curated 清单（`shared/mcp-catalog.json`，系统层 shared）：
  `{ id, name, desc, transport, command/url, env_schema:[{key,desc,required}],
     needs_key, category }`
- 三个动作：
  1. **一键接入**：写 MCP 注册 + supervisor 拉起 + 实例订阅默认勾选；
  2. **粘贴接入**：直接贴 ZCode/Claude/Cursor 的 `mcpServers` JSON，逐条解析
     入注册（业界格式兼容=最大生态杠杆）；
  3. **凭据表单**：needs_key 的服务按 env_schema 渲染（复用模块 config_schema
     渲染），写入凭据层，永远不回显。
- 目录是**消费面**，与模块机制（生产面）解耦：社区 server 不需要写模块
  授权书，注册即入表。

### 3.3 出厂第一批（curated 清单 v1）

| 服务 | transport | key | 理由 |
|---|---|---|---|
| duckduckgo-mcp | stdio（uvx/单文件） | 零 | **出厂即有搜索**——收束 web_search 死器官问题 |
| fetch（官方 reference） | stdio | 零 | 网页抓取，搜索的配套 |
| memory（官方 reference） | stdio | 零 | 知识图谱记忆样例 |
| sequential-thinking（官方） | stdio | 零 | 推理增强样例 |
| brave-search | stdio | 需 key | 高质量搜索升级档 |
| 博查 | http | 需 key | 中文搜索升级档（现有 web_search 的生态化替身） |

> web_search（博查 tool）处置：DDG MCP 上线后降级为"有 key 才显示"的升级
> 档，工具面如实标注；不删除（已有实例在用其结果语义）。

### 3.4 安全边界

- stdio 子进程=本机任意命令执行面：目录清单里只收开源可信 server；
  **粘贴接入**的 server 接入时展示 command 原文要求确认（与终端工具同档）。
- MCP 工具过既有 security 档位守卫（loose/ask/strict），无豁免。

## 四、P1：Agent Skill 生态（SKILL.md）

- 形态即我们的理念（知识进 skill+自查优于预设工具）：文件夹+SKILL.md
  frontmatter(name/description)+正文+可带脚本，零协议、纯文件。
- 接入=目录约定：系统层 shared skills 目录 + 实例自定义目录（已有播种机制
  6 件），增「导入 SKILL.md 包」动作（解压/指向路径→注入 skill_index）。
- 出厂精选 anthropics/skills 子集；skill 可包装 CLI（见 P2）。

## 五、P2：CLI 规范化（不出新机制）

CLI 天然可调（terminal 工具），缺的只是"知道有什么+怎么用"——即 skill。
规范一条：**推荐 CLI 一律以 skill 形式入册**（用法说明+示例+安全提示），
不新建 CLI 注册表。

## 六、排期建议

- P0 拆三刀：①引擎 MCP client（stdio 先行）+duckduckgo 接入验证搜索闭环；
  ②服务目录页+粘贴接入；③http transport+凭据表单。
- P1/P2 待 P0 落地后复评。
