<!-- 状态（2026-12-18 深夜）：本篇是第一轮「规则版」的设计，已被第六轮的大清理取代——
规则版删除（备份 experiments/memory-lab/opstruct/attic/），现行设计 = 复盘产出每条经验带一行
「什么时候提醒我」当召回钥匙；演进全程和当前结构见 [tasks.md](tasks.md)。 -->

# Implementation Plan: 操作的结构性维度 · 第一步（看图失败样板）

**Branch**: `009-op-shape-recall`（待建——工作树共用，不切） | **Date**: 2026-12-18 | **Spec**: [spec.md](spec.md)
**Spec Kit Mode**: `lightweight` · 对账与推演：`docs/design/operational-structure-recall.md`
**输入**: zhp 2026-12-18「按照你说的来吧……千万不要给它更多的模型调用并发」

## Summary

操作型经验不在操作现场出现（看图失败 12 天 46 次，经验在库，0 次在场）。做法是给召回加第二把钥匙——**行动的形状**：

1. **规则算形状**（`domain/memory/memory/recall/unified/opshape.py`，纯函数）：去掉框架杂务、合并紧挨重复、
   按返回结构判成败，把一醒里的工具调用压成节点序列 `[(工具名, 成败)]`。节点 = 工具名 + 成败，第一步不带参数。
2. **统计挑关键**（`opshape_store.py`）：相邻两步为一组，记「几个醒、几天、末步失败几次」。≥3 醒、≥2 天、
   末步失败率 ≥30% 才是关键结构。平顺的结构不进表。
3. **写入带现场**：`add_cognition` 成功后，把本醒形状记进侧文件；新增可选参数 `situation`（「这是在什么情况下」一句话）。
   写入现场里出现过某关键结构的全部节点（先后顺序一致即可，中间可隔别的步骤）→ 挂链；带 `situation` 的写入把最近一对
   相邻操作也标成关键并挂链。
4. **读取按形状开门**：每次模型思考前，本醒形状末尾对上关键结构（前缀或全等）→ 直接把挂链的在场记忆注入一条
   `entity_recall` 系统工具对；每醒每结构一次；不走文字闸。
5. **默认关**：`DL_RECALL_OPSHAPE=1` 才启用。关 = 不写文件、不注入、`add_cognition` 逐字不变。

价值：同一个坑再踩时，经验在她下一次思考前就在场。代价：零新增模型调用；匹配是本地字典查找。

## Technical Context

**Language/Version**: Python 3（运行 3.12，`requires-python >= 3.11`）

**Primary Dependencies**（全部复用，无新增）:
- `infrastructure/config.get_instance_dir / get_app_instance_id`（侧文件落实例目录，同 refiner.py 的 `_pending_path` 写法）
- `cognition_store.load_slice_by_id`、`facade.render_breadcrumbs`（按 id 取记忆、渲染成和现有面包屑同款的行）
- `AIAgent._sys_tool_call("entity_recall", …)` + `_append_message` + `audit_ctx.recall`（注入对、落库、审计，与文字道同款）
- `AIAgent._injected_memory_ids`（与文字道共用的记忆级去重账本）

**Storage**: 新增侧文件 `apps/<id>/data/memories/op_shapes.json`（原子替换；键：`stats` 结构统计 / `shapes` 每条记忆的写入现场 /
`links` 结构→记忆 id 列表）。无数据迁移；回退 = 关开关 + 删文件。记忆库不动。

**接线（agent.py 三处各一行 + 两个小方法）**:
- 工具派发后（`tool_calls_seen.append` 之后）：`self._note_op_shape(name, arguments, result)`
- `_chat` 的 recall 段（`_inject_entity_recall` 之后）：`self._inject_op_shape_recall(messages)`
- 接口层：`interfaces/tools/memory_cognition_tools.py` 的 `add_cognition` 加可选 `situation`，成功后 `record_write`

**Testing**: pytest。新 `tests/test_opshape.py`（规则/统计/挂链/查找/开关）；离线回放
`experiments/memory-lab/opstruct/replay_opshape.py`（喂真机日志副本，零模型调用）。邻域回归：`tests/test_recall_signal.py`、
`tests/test_memory_lexical_route.py`、`tests/test_tool_signal.py`、`tests/test_tool_face_consistency.py`、`tests/test_preempt_knock_lane.py`。

**Affected Layers**: `domain/`（记忆召回包下两个新模块）· `infrastructure/ai/agent.py`（三处一行 + 两方法）·
`interfaces/tools/memory_cognition_tools.py`（一个可选参数 + 一行记录）· `docs/design`、`specs/009-*`

## 宪法与边界核对

| 条目 | 结论 |
|---|---|
| I 分层与依赖方向 | 规则与统计在 `domain/memory`；读写实例目录沿用同包 refiner.py 既有做法（现有显式先例）；agent 只做接线 |
| II 编排不执行 | 不涉及 |
| III 契约一起改 | `add_cognition` 加一个可选参数：schema、处理器、侧文件记录同改；提示词里的工具名不变；注入复用 `entity_recall` 名，收割/裁剪/落库/审计全部沿用，无新消费者 |
| IV 运行时数据受保护 | 只新增本功能自己的侧文件，不编辑既有实例数据；回退路径明确；开关关时零写入 |
| V 验证与风险匹配 | 单测 + agent 级集成测试 + 真机日志离线回放；跨层接线跑邻域回归 |
| VI 文档随改 | `docs/design/operational-structure-recall.md` 增「实现状态」；本 spec 三件套 |
| VII 兼容是有意的 | 不加兼容垫片；侧文件是最小自洽改动（不往记忆库 payload 里加字段） |
| VIII 保全既有工作 | 不切分支、不提交、不动别的会话在改的文件段落；agent.py 每次编辑前重读，只做局部插入 |
| IX Python 质量按风险增量 | 新代码带类型注解、外部数据（侧文件 JSON、工具返回）在归属边界校验；不批量改旧代码 |

**多实例**: 侧文件按 `get_instance_dir()` 解析；进程内当前醒的形状按实例 id 分开存（模块级字典，键 = 实例 id），
与 `infrastructure.config.current_instance_id()` 同源。单实例单执行者，一个实例同一时刻只有一个醒在跑。

**并发**: 工具处理器在 agent 的工具循环线程里同步执行（让路的后台线程只跑慢工具本身，不写认知），形状记录在派发返回后由
agent 线程做——第一步不加锁；侧文件原子替换。

**模型调用**: 零新增。匹配不走向量、不调 LLM；注入是本地拼字符串。

**风险与缓解**:
- 前缀匹配在 A 之后没走 B（传了附件但没看图）→ 一次多余提示；每醒每结构一次封顶。离线回放量这个比例。
- 工作树被别的会话整树同步进真机 → 默认关，同步过去也零行为；Python 改动要等引擎重启才生效。
- 让路到后台的工具只看到回执 → 记成「执行中」，不计失败；结局走事件不在第一步范围。

## 不做

不切分支、不提交；不动 `DL_RECALL_REFINER` / `DL_RECALL_FEATURES` 两既有开关；不改文字道的闸、阈值、冷却；
不做杂音连发签名、部分匹配、主动 `recall_memory` 接入；不写真机侧文件、不开真机开关（要 zhp 单独点头）。
