# ADR-0004：模块机制补全——从目录安装、托管连接器接线、工具组
- 状态：accepted ｜ 日期：2026-12-04 ｜ 提案人：ZCode ｜ 决策人：zhp（2026-12-04 方案批准）

## 背景与动机
模块机制的声明、登记、令牌、事件网关、模块中心页面早就在（规范 §7 的 G1/G2/G3），
两处却没兑现：监督器类写好了没接线，页面上的"托管——引擎拉起并监督，崩溃自动重启"
是句空话；登记时不写 connection.json，监督器读不到凭据；没有"从目录安装"，
作者得手填名字和事件。

deskop（Mac 电脑操作）是第一个真实的外部模块。zhp 的原则：按标准模块接入，
接入有问题就改接入逻辑；核心是通用化，不打补丁；下一个模块接入时走一样的路。

## 决策
1. **作者侧一个目录一份声明**（`module.yaml`，外加 `events.yaml`、`skills/`）。
   **引擎侧一个入口装完**：读声明校验 → 把授权项给用户看 → 确认 → 登记或更新
   （重装 = 更新声明，令牌不变）→ 写凭据文件 → 事件并入注册表 → 声明的 MCP 服务
   写入配置并热载 → 捆绑技能进查找链 → 托管且启用的立刻拉起。
2. **监督器接线**：引擎启动拉起全部托管模块，停止时全停。退出语义照规范 §0.5：
   0 = 自己要停，不重拉；非 0 = 崩溃，退避重拉；一起来就死连续 5 次熔断；
   跑够 60 秒再崩的不算连续失败。
3. **通用能力补四样，没有一样是为某个模块写的**：MCP 工具组 `open_via`（开门工具
   调通才放出其余工具，复用既有的 `service_only` 和 V6 条件暴露）；网关
   `instance: "*"` 送给所有订阅的实例；模块技能层；`digital-life module` 命令行。
   `open_via` 留给工具真多的服务。deskop 自己不设：2026-12-04 壳上实测，门后的
   工具智能体找不到（`tool_more` 只在授权面里找，开门前它们不在），让它看别的应用
   就改走命令行了。十来个工具默认全部可见，平时只在低频索引里占名字。
4. **引擎里不出现任何模块专用代码。** deskop 的东西全在 `modules/desktop-operator/`。
5. **配置的例外**：一个模块的进程既会被引擎托管、也会被别的东西按需拉起时，
   配置放模块自己的状态目录，`config_schema` 留空——两种启动方式必须读到同一份配置。
6. **执行进程每一拍唤醒前对账**。引擎是「主进程 + 每个实例一个执行进程」，工具表和
   事件类型表每个进程各一份、启动时按文件装。"热载"只改了收到请求的主进程，实例进程
   得等到重启才看得见新工具、新事件类型——装完模块并不算生效。补一个通用对账
   （`infrastructure/registry_sync.py`，挂在实例 tick 循环上）：工具表按 `local.yaml`
   增量对齐，没动的 server 不重连；事件类型表重放模块事件文件和全局模板覆写两层，
   出厂定义和扩展点的类型不动。顺带让管理页改 MCP 配置、改全局唤醒模板在工作进程
   模式下也真的不用重启。主进程装模块时自己当场热载，不走对账。
   枚举失败的 server 按退避重试：一分钟起、连败翻倍、封顶五分钟，配置文件一变马上试。
7. **在打包版（壳）上跑通**（2026-12-04）。代码经 `mac-app/sync-root.sh` 进壳，路上补了
   三处通用的坑：同步脚本的排除规则锚定到根目录（`/apps` 而不是 `apps`——不带斜杠的
   `apps` 把模块里叫 `apps` 的子包也漏掉了）；`register_module_event_type` 容忍
   `module_event_types.yaml` 里的空表（`event_types: null`，注销过模块的引擎就是这副样子，
   之前一登记就崩）；引擎拉起子进程时带 `DL_PYTHON`（引擎自己用的解释器，用 Python 写的
   模块启动脚本拿它兜底，不再依赖模块目录上两级正好有个 `.venv`）。

## 备选方案
- 给 deskop 写专门的接入胶水（一段配置 + 专用拉起逻辑）：违背"按标准模块接入"，
  下一个模块还得再写一遍。弃。
- 监督器先不接，让模块自己守护：规范 §0.5 第 6 条明说"模块不自写守护"；
  崩溃重拉、随引擎启停都落在引擎外，没人管。弃。
- 工具组做成新的工具类型：既有的 `service_only` + `reveals_tools_on` 已经能表达
  "开门之后才放出"，只缺声明处。不做新类型。
- 装完模块让主进程重启各实例进程：现成的方法就能做，但每装一个模块所有实例闪断一次，
  正在进行的对话被打断。弃。
- 主进程给实例进程发信号通知重载：要新开一条跨进程通道（Windows 上还没有信号，
  得扩 stdin 那条敲门通道）。执行进程每拍自己读三份小文件更简单，也不怕信号丢。弃。
- 枚举失败的 server 只认配置文件变化才重试：模块用 HTTP 方式接 MCP、比引擎起得慢时，
  实例第一次没连上就一直没有这个模块的工具，除非有人去改一次配置或重启实例。弃；
  改成定时退避重试，每拍都试则会把叫醒拖慢（枚举一次最长 60 秒）。
- deskop 用 `open_via` 做成工具组（平时只露 `wechat_status`，调通才放出其余 10 个）：
  省不了多少上下文（低频索引本来就只列名字），却让门后的工具找不到。弃，见决策 3。

## 影响面
新增：`infrastructure/module_manifest.py`、`infrastructure/registry_sync.py`、
`docs/operations/modules/module-integration-guide.md`、`modules/desktop-operator/`、
`tests/test_module_install.py`、`tests/test_registry_sync.py`。
修改：`infrastructure/module_store.py`、`infrastructure/connector_supervisor.py`、
`application/api/module_routes.py`、`application/api/system_routes.py`、
`infrastructure/http/server.py`、`infrastructure/scheduler/cron_runner.py`、
`interfaces/tools/mcp_tools.py`、`interfaces/skills/__init__.py`、
`interfaces/tools/skills_tool.py`、`interfaces/cli/cli.py`、`interfaces/web/app-shell/settings.html`、
`domain/lifecycle/events.py`、`domain/lifecycle/event_registry.py`。
下线：`computer_*` 7 件进 `interfaces/tools/__init__.py` 的裁剪清单，代码保留。

## 验证方式
- `tests/test_module_install.py`（28）、`tests/test_connector_supervisor.py`（8）、
  `tests/test_registry_sync.py`（18，其中提示层那 1 个在提示层合入前自动跳过）、
  `tests/test_module_gateway.py`（16，其中 2 个盯着"事件表为空也能登记"）。
- 从前端走一遍：模块中心 → 从目录安装 deskop → 开关关开 → 杀进程看自动重拉 →
  重启引擎看自动拉起 → 重装看令牌不变。
- deskop 自己的测试：`.venv/bin/python -m pytest modules/desktop-operator/tests`（332，
  其中 5 个是启动脚本找解释器的、1 个盯着声明不设开门工具）。
- 壳上（2026-12-04）：从目录安装 → 托管进程在跑（用的是壳自带的解释器）、11 个工具、
  事件类型登记、辅助功能和录屏的授权算壳的；壳里的小满被叫醒后调用
  `mcp_deskop_wechat_status`，没有去碰已下线的 `computer_*`。

## 回退方式
「从目录安装」和监督器接线都是新增路径，回退 = `git revert` 对应提交。
登记记录里多了 `source_dir`、`tools`、`cli` 字段，旧代码忽略它们，不用迁。
`computer_*` 恢复 = 从 `_PRUNED_TOOLS` 删掉 7 个名字。

## 关联
`specs/ecosystem-module-mechanism.md` §0.3–0.7、§7；`specs/mac-app-module-map.md` §4 的 C7；
`modules/desktop-operator/README.md`。
