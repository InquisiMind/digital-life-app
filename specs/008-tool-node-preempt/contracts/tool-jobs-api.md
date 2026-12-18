# Contract: 后台任务接口（agent 循环 ↔ 任务管理器 ↔ 会话库）

**Feature**: 008 工具节点抢占 · **Date**: 2026-12-17 · 数据形状见 [../data-model.md](../data-model.md)

这是进程内接口，三段：会话循环怎么调、任务管理器提供什么、会话库怎么存。

## 1. 会话循环侧（`infrastructure/ai/agent.py`）

```python
# 新增 dataclass 字段
tool_yield_policy: ToolYieldPolicy | None = None      # 缺省 None = 不让路（裸实例、未配置都走原路径）

# 新增模块常量
TOOL_YIELD_POLL_S = 0.2                               # 等结果时的巡视间隔（秒）

# 新增方法
def _run_tool(self, name: str, arguments: dict, session_id: str, tool_call_id: str | None) -> tuple[str, bool]
    """返回 (给模型的结果文本, 是否已让路)。永不抛异常、永不重复派发：
    后台线程没起来 = 工具还没执行 → 原地直接派发。"""

def _yield_signalled_since(self, started: float, kinds: frozenset[str]) -> float | None
    """「有人叫」信号时刻：信号池里有清单内未注入的事件（按工具起点算），或跨进程标记晚于 started；否则 None。"""

def _reconcile_tool_jobs(self, messages: list[dict]) -> int
    """唤醒装好历史后对账，返回补送了几条结局。任何异常只记 debug，不影响唤醒。"""
```

调用点替换（工具循环内三处 `registry.dispatch`）：

| 位置 | 原调用 | 改为 |
| --- | --- | --- |
| 语音预读路径（`send_message` 专用） | `result = registry.dispatch(...)` | `result, yielded = self._run_tool(...)`（仍在 `set/reset_voice_prespeak_offset` 之间） |
| 上者的异常兜底分支 | `result = registry.dispatch(...)` | **不变**（保证只派发一次） |
| 普通路径 | `result = registry.dispatch(...)` | `result, yielded = self._run_tool(...)` |

派发后钩子：`reveals_tools_on` 授予/收回那段在 `yielded` 为真时跳过（回执不带 `preview`，不能当「预览消失」处理）。其余钩子（用量记账、哨兵子串、落库、写日志）不变。

`_run_tool` 的行为表：

| 条件 | 行为 |
| --- | --- |
| 策略为空 / 未启用 / 清单为空 / 无实例号 | 直接 `registry.dispatch`，返回 `(结果, False)` |
| 本轮让路次数已满（`_tool_yield_streak >= max_yields`） | 同上（防模型来回重发的刹车：不报错、不算超时，只是有人叫也不让路） |
| 后台线程没起来 | 同上（工具还没执行，不会重复） |
| 其余（后台名额满了也一样） | 起后台线程跑 `registry.dispatch`——名额满了线程自己排队等空位、先来的先上；主循环每 `TOOL_YIELD_POLL_S` 巡一次 |
| 巡到清单内新事件 | 记下时刻 `t`（早于工具起点的按工具起点算），继续等 |
| 距 `t` 满宽限、工具仍未返回 | `claim_yield`：起看门狗 + 落 `running` 行 + 标记已让路；本轮让路计数 +1；返回 `(回执, True)`；还在排队的回执多带 `queued: true` |
| 宽限内返回 | 返回 `(结果, False)`，不留任何痕迹 |
| 落账失败 / 看门狗没起来 / 巡视异常 | 放弃本次让路（不留任何痕迹），照常等到工具返回；记 warning |

## 2. 任务管理器（`infrastructure/ai/tool_jobs.py`，新模块）

```python
RESULT_INLINE_MAX = 8000        # 结局正文进消息的上限；超过落文件
RECEIPT_NOTE = "…"              # 回执里给模型的一句说明（只说事实，zhp 2026-12-18 定的措辞；全文见 data-model.md §回执）
QUEUED_RECEIPT_NOTE = "…"       # 还在排队时的那句（「后台名额已满，这次调用已排队，等有空位会自动开始执行……」）
SLOT_POLL_S = 0.2               # 排队等后台名额时的巡视间隔（秒）

class Job:
    job_id: str; instance_id: str; session_id: str
    tool_name: str; tool_call_id: str; arguments: dict
    started_at: float; deadline_at: float
    db: SessionDB | None; ctx_timer: contextvars.Context   # 看门狗用的上下文副本
    lock: threading.Lock; done: threading.Event
    result: str | None = None        # 工具返回的原文（后台线程写）
    yielded: bool = False            # 已让路（主循环写；与 result 互斥）
    closed: bool = False             # 已出结局（正常收口或超时）
    no_yield: bool = False           # 放弃让路意图（落账失败 / 巡视异常）
    timer: threading.Timer | None    # 最长运行看门狗
    max_background: int              # 名额上限（取自策略；线程自己排队时用）
    slot_held: bool = False          # 正占着后台名额在跑
    waiting: bool = False            # 名额满了在排队
    dispatch_started_at: float | None = None   # 真正开始派发的时刻（没派发过为 None）

def background_count(instance_id: str) -> int
    """本进程里该实例正占着后台名额在跑的任务数（含没让路的；排队的不算；模块锁保护）。"""

def start_job(*, instance_id: str, session_id: str, tool_name: str, tool_call_id: str,
              arguments: dict, started_at: float, db: SessionDB | None,
              policy: ToolYieldPolicy) -> Job
    """起守护线程 `tool-job-<tool_name>`；线程里跑派发时刻拷的上下文副本。
    线程体：拿名额（满了排队、先来的先上）→ 派发 → 锁内记结果并读 yielded → 置 done、还名额
    → 若已让路且未收口则收口。排队到截止仍没轮到：看门狗已按超时收口，线程不再派发。
    最长运行时间从 started_at 起算（排队时间计入）。线程没起来时在派发前抛出，调用方兜底直接派发。
    收口时若实例已登记停机（见 note_instance_stopping）且工具以失败返回 → 按 interrupted
    记账、不发事件（日志 TOOL_JOB_INTERRUPTED_BY_SHUTDOWN），下次唤醒对账补送。"""

def note_instance_stopping(instance_id: str) -> None
    """实例进程收到停止信号（gateway 信号处理器在 stop_event.set() 之前调）。
    整机停机会把工具子进程一并掐掉：之后收口的「失败」不算工具失败。"""

def is_instance_stopping(instance_id: str) -> bool

def is_waiting(job: Job) -> bool
    """这次调用是否还在排队（回执与日志用）。"""

def claim_yield(job: Job, *, policy: ToolYieldPolicy) -> bool
    """锁内三步：起看门狗 → 落 running 行（含 deadline_at 与入参原文 arguments_json）→ 标记已让路，返回 True。
    结果已到返回 False；看门狗或落账失败也返回 False 且不留任何痕迹（置 no_yield、
    撤看门狗、不落行 / 不留注册）。与「工具返回」互斥。"""

def receipt_text(job: Job) -> str
    # 还在排队时多带 queued: true，说明换成 QUEUED_RECEIPT_NOTE

def abandon(job: Job) -> None
    """主循环巡视异常时调用：置 no_yield，后台照常跑完、结果照常取回。"""

def reconcile_tool_jobs(db, *, deliver: Callable[[str], None]) -> int
    """对账：running 且不活在内存 → interrupted + deliver(文案)；
    已出终态但 event_id 为空 → deliver(文案) + event_id=-1。
    单条失败不影响其余（失败的那条下次再对）；返回补送条数。"""

def classify_result(result: str) -> str            # "ok" | "error"

def dump_arguments(arguments: dict | None) -> str     # 入参原文（一行 JSON），落库用
def load_arguments(text: str | None) -> dict | None   # 读回落库的原文；读不出来返回 None
def arguments_text(arguments: dict | None) -> str
    # 给模型看的：每个参数「键: 开头 ARGS_VALUE_HEAD（300）字符」、压成一行、「；」隔开；
    # 整条超过 ARGS_INLINE_MAX（600）截断；有省略在末尾注明。没有入参是「（无）」

def build_payload(*, …, never_started: bool = False, queue_wait_s: int = 0,
                  arguments: str = "") -> dict
    # payload 多一个 queue_wait_s；排过队 when_block 附「（其中排队 N 秒）」；
    # timeout 且 never_started（排队到截止没排上）→ 「…这次调用没有执行」；
    # arguments = 调用入参的展示文本（arguments_text 的产物）。给模型看的只有 started_at / arguments / result_block

def build_result_payload(job: Job, status: str, result: str | None) -> dict   # 上面几个值从任务对象取

def render_result_text(payload: dict) -> str
    # 走 yaml wake_prompt（调用时间 / 调用入参 / 返回）；渲染不出、或注册表只会给
    # 通用的「我醒了」时，用模块自己的兜底——同一个格式
```

线程安全约定：

- `Job` 上的标志位只在 `job.lock` 内读写；持锁期间只碰 `SessionDB` 与模块登记表（锁序：任务锁 → 模块锁 / 库锁，反向不存在），不在持锁时发事件。
- `emit_event`、写结局行、`deliver` 回调都在锁外执行。
- 模块级 `_jobs`（已让路、未收口；对账判「还活着」用）与 `_live`（线程还活着的全部任务；名额按它数）由模块锁保护；`_stopping`（已登记停机的实例）同样只在模块锁内读写，按 `instance_id` 隔离。
- 取名额在「任务锁 + 模块锁」内一次判定：先看任务有没有被看门狗关掉（关了就不再派发），再看在跑数是否小于 `max_background`、有没有更早的在排队——两个排队的不会抢到同一个名额。

## 3. 会话库（`infrastructure/ai/session_db.py`）

表 `tool_jobs` 进 `SCHEMA_SQL`（`CREATE TABLE IF NOT EXISTS`，老库打开即有）。`arguments_json` 列（调用入参原文，一行 JSON）是 2026-12-18 补的：打开时发现表里没有就 `ALTER TABLE … ADD COLUMN`（与 `messages` 补列同一个做法）。回退 = 代码回退，多出来的一列无人读取。四个方法，均在 `self._lock` 内执行并提交：

```python
def insert_tool_job(self, *, job_id: str, instance_id: str, session_id: str,
                    tool_name: str, tool_call_id: str | None,
                    started_at: float, deadline_at: float,
                    arguments_json: str | None = None) -> None
def finish_tool_job(self, job_id: str, *, status: str, payload_json: str | None) -> None
    # UPDATE … SET status=?, payload_json=?, WHERE job_id=?；不要求行必须存在（让路失败回退时允许 0 行）
def set_tool_job_event(self, job_id: str, event_id: int) -> None
def list_open_tool_jobs(self) -> list[sqlite3.Row]
    # WHERE status='running' OR event_id IS NULL，按 started_at ASC
```

全部参数化 SQL。`SessionDB` 的连接是 `check_same_thread=False` + 可重入锁，后台线程与主循环共用同一实例是安全的。

## 4. 调度器侧（`domain/lifecycle/scheduler.py`）

- 构造 `AIAgent(...)` 时加 `tool_yield_policy=load_tool_yield_policy(instance_id)`。
- 不动系统提示（zhp 2026-12-18「不要啥都往系统提示词塞」）：原计划的 `TOOL_YIELD_PROMPT` 常驻块整个撤掉，`domain/identity/system_prompts/__init__.py` 回到改造前的样子，调度器里没有任何拼接；策略只用来构造 agent。`tests/test_tool_yield.py::TestSystemPromptUntouched` 守着。
- `scheduler._load_preempt_kinds` 整体搬入 `domain.lifecycle.response_policy.load_preempt_kinds`；调度器（构造 agent）与 `events._preempt_fire_if_listed`（武装抢占）直接用它，原函数删除——不留兼容垫片（宪法 VII）。

## 5. 给界面的通知 + 查结局的接口（第二步，2026-12-18）

事件走页面已有的那条通道（实例进程 → 主进程 `/internal/voice/push_event` → 页面），壳原样转发：

| 事件 | 字段 | 何时 |
| --- | --- | --- |
| `agent_step`（原有，加一个字段） | `phase: start\|end`、`name`、`args` / `result`（开头 140 字符）、`job_id`（这次调用在后台任务线程里跑时才有） | 工具派发前后。任务线程里的步骤事件只由任务管理器发（派发观测让位，见下） |
| `tool_job`（新） | `phase: yield`、`job_id`、`tool`、`args`、`queued`、`started_at`、`ts` | 让路成立之后（回执落库之后、任务锁外；走守护线程，主循环不等界面） |
| `tool_job`（新） | `phase: end`、`job_id`、`tool`、`status`、`label`（结局的说法）、`summary`（返回开头 200 字符）、`duration_s`、`queue_wait_s`、`ts` | 任务收口 |

- 让位规则：`domain/lifecycle/runtime_context` 的 `set_current_tool_job_id` 标记「当前线程在跑后台任务」；`ToolRegistry.dispatch` 的执行过程观测看到标记就不发——否则同一步画两行、结局落不到对应的那一行。实例号照旧交给安全守卫：观测让位不等于守卫失明。
- 投递失败只记 debug（`TOOL_JOB_PAGE_EVENT_DROPPED`），不影响任务本身；界面拿不到通知时靠时间线重画兜底。
- 查结局：`GET /api/employee/sessions/{session_id}/tool-jobs` →
  `{"session_id", "jobs": [{job_id, tool, tool_call_id, status, status_label, started_at, duration_s, queue_wait_s, reason, result, truncated, result_file, delivered}]}`。
  新的在前、最多 200 条、只读（`PRAGMA query_only`）；`result` 只给开头 1500 字符，`truncated` 说明看到的不是全文；老的库没有 `tool_jobs` 表 = 空列表；库打不开 = 500。对话记录里那次调用的答复停在「执行中」回执上（给模型看的历史，不改），结局按回执里的 `job_id` 到这里对。
