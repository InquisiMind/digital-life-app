"""后台工具任务（spec 008 工具节点抢占，慢工具让路）。

工具让路后在一个守护线程里继续跑；本模块管它的生命周期与账：

- ``start_job``：派发那一刻拷一份上下文，起线程跑 ``registry.dispatch``。
  后台名额（同时在跑的任务数）满了就先排队，等有空位再派发——不报错、不丢。
- ``claim_yield``：主循环决定让路时调用。与「工具返回」在同一把锁下互斥
  ——结果没到才落一行 ``running``、标记已让路、起最长运行看门狗。
- 收口（后台线程）：先写结局行，再发 ``tool_result`` 事件，最后回填事件号。
  进程若在前两步之间退出，行是「已结束未送达」，下次唤醒对账直接补送。
- ``reconcile_tool_jobs``：唤醒装好历史后对账。
- 停机：实例进程收到停止信号（gateway 信号处理器调 ``note_instance_stopping``）后，
  收口时拿到「失败」的任务一律按「被重启打断」记账、不发事件——整机停机会把工具
  子进程一并掐掉，那不是工具自己失败（2026-12-18 真机实测：照实回流会让模型瞎猜
  原因）。结局留给下次唤醒对账补送，与进程被硬杀走同一条路。
- 界面（spec 008 第二步）：任务线程里工具的步骤事件由这里发、带任务号（派发自己的
  观测让位），让路和收口各发一条 ``tool_job``——页面按任务号把「已转后台」「已结束」
  落到对应那一步上。事件走工具步骤事件同一条通道，发不出去就丢，不影响让路和收口。

线程安全约定：``Job`` 上的标志位只在 ``job.lock`` 内读写；持锁期间只碰
``SessionDB`` 与模块登记表（锁序恒为 任务锁 → 模块锁 / 库锁），不在持锁时
发事件。结局杀不掉
线程——到最长运行时间只做「收口结局、释放名额、丢弃迟到结果」，真实资源
回收依赖工具自身的超时。
"""

from __future__ import annotations

import contextvars
import json
import logging
import threading
import time
import uuid
from typing import TYPE_CHECKING, Any, Callable

from interfaces.tools.registry import registry
from domain.wake_envelope import FALLBACK_WAKE_HEAD

if TYPE_CHECKING:
    from domain.lifecycle.response_policy import ToolYieldPolicy
    from infrastructure.ai.session_db import SessionDB

logger = logging.getLogger(__name__)

# 结局正文进消息的上限（= 注册表对工具结果的缺省截断上限）；超过落文件。
RESULT_INLINE_MAX = 8000

# 回执说明只说事实（zhp 2026-12-18 定的措辞）。不写「不要重复发起」「先回应谁」
# 这类行为指导——这个功能不动系统提示，结局消息（render_result_text）同样只报事实。
RECEIPT_NOTE = "本次调用耗时超过阈值，已转为后台继续执行，执行完成后系统会告知你。"

QUEUED_RECEIPT_NOTE = (
    "后台名额已满，这次调用已排队，等有空位会自动开始执行；执行完成后系统会告知你。"
)

# 结局消息里的「调用入参」：每个参数只留开头这么多个字符，整条入参再设一个总上限。
# 模型看不到调用编号（服务商渲染时滤掉了，2026-12-18 实测），入参是它认出「这是哪次
# 调用」的依据，所以要留够能认出来的一段；但入参是它自己刚写过的，不原样重复全文
# （zhp 2026-12-18）。
ARGS_VALUE_HEAD = 300
ARGS_INLINE_MAX = 600

# 排队等后台名额时的巡视间隔（秒）。
SLOT_POLL_S = 0.2

# 给页面的入参 / 结果摘要长度（与派发自己的步骤观测同一口径）。
PAGE_BRIEF = 140

_STATUS_LABELS = {
    "ok": "成功",
    "error": "失败",
    "timeout": "超时未结束",
    "interrupted": "被重启打断，没有结果",
}

# instance_id → job_id → Job。只放已让路、尚未收口的任务（对账靠它判「还活着」）。
_jobs: dict[str, dict[str, "Job"]] = {}
# instance_id → job_id → Job。线程还活着的全部任务（含没让路的）；后台名额按它数：
# 拿着名额的在跑，没拿到的在排队。
_live: dict[str, dict[str, "Job"]] = {}
# 已开始停机的实例。停机后收口拿到「失败」的任务不算工具失败（整机停机把子进程掐了）。
_stopping: set[str] = set()
_lock = threading.Lock()


class Job:
    """一次在后台线程里执行的工具调用。

    ``result`` 由后台线程写；``yielded`` / ``no_yield`` 由主循环写；``closed``
    由收口方写（正常完成或超时，二者互斥）。全部在 ``lock`` 内变更。
    """

    def __init__(self, *, job_id: str, instance_id: str, session_id: str,
                 tool_name: str, tool_call_id: str, arguments: dict[str, Any],
                 started_at: float, deadline_at: float, db: "SessionDB | None",
                 ctx_timer: contextvars.Context, max_background: int) -> None:
        self.job_id = job_id
        self.instance_id = instance_id
        self.session_id = session_id
        self.tool_name = tool_name
        self.tool_call_id = tool_call_id
        self.arguments = arguments
        self.started_at = started_at
        self.deadline_at = deadline_at
        self.db = db
        # 看门狗线程自己的上下文副本：发事件要落在让路发生的那条实例通道上。
        self.ctx_timer = ctx_timer
        self.lock = threading.Lock()
        self.done = threading.Event()
        self.result: str | None = None
        self.yielded = False
        self.closed = False
        self.no_yield = False
        self.timer: threading.Timer | None = None
        # 后台名额：slot_held = 正占着名额在跑；waiting = 名额满了在排队。
        # 这三个只在持模块锁时变更（取名额那一刻同时持有本任务锁）。
        self.max_background = max_background
        self.slot_held = False
        self.waiting = False
        self.dispatch_started_at: float | None = None


def background_count(instance_id: str) -> int:
    """本进程里该实例正占着后台名额在跑的任务数（排队的不算）。"""
    with _lock:
        return sum(1 for job in _live.get(instance_id, {}).values() if job.slot_held)


def note_instance_stopping(instance_id: str) -> None:
    """实例进程收到停止信号（SIGTERM / SIGINT）：登记「要停机了」。

    之后收口的后台任务若拿到「失败」，按「被重启打断」记账而不是工具失败。
    """
    with _lock:
        if instance_id:
            _stopping.add(instance_id)


def is_instance_stopping(instance_id: str) -> bool:
    with _lock:
        return instance_id in _stopping


def start_job(*, instance_id: str, session_id: str, tool_name: str,
              tool_call_id: str, arguments: dict[str, Any], started_at: float,
              db: "SessionDB | None", policy: "ToolYieldPolicy") -> Job:
    """起守护线程跑这次工具调用，立刻返回任务对象（此时还没让路）。

    后台名额满了也不挡：线程先排队，等有空位再派发（先来的先上）。最长运行
    时间从这时起算——排队到点仍没轮到，按超时收口、不再派发。

    上下文在派发那一刻拷：工具读的实例身份、会话号、事件窗口等 ContextVar
    全在此前设好，拷一份带过去即可（同 scheduler 唤醒线程、记忆预取的先例）。
    拷两份——后台线程与看门狗各用一份（同一个 Context 对象不能被两个线程
    同时 run）。线程起不来时在派发前抛出，调用方照常兜底直接派发。
    """
    ctx_job = contextvars.copy_context()
    ctx_timer = contextvars.copy_context()
    job = Job(
        job_id=f"tj_{uuid.uuid4().hex[:12]}", instance_id=instance_id,
        session_id=session_id or "", tool_name=tool_name,
        tool_call_id=tool_call_id or "", arguments=arguments,
        started_at=started_at, deadline_at=started_at + policy.max_runtime_s,
        db=db, ctx_timer=ctx_timer, max_background=policy.max_background,
    )
    with _lock:
        _live.setdefault(instance_id, {})[job.job_id] = job
    thread = threading.Thread(
        target=ctx_job.run, args=(_run_job, job), daemon=True,
        name=f"tool-job-{tool_name}",
    )
    try:
        thread.start()
    except BaseException:
        _forget(job)       # 线程没起来：名额账上不能留一个永远不会跑的任务
        raise
    return job


def is_waiting(job: Job) -> bool:
    """这次调用是否还在排队等后台名额（回执与日志用）。"""
    with job.lock:
        return job.waiting


def claim_yield(job: Job, *, policy: "ToolYieldPolicy") -> bool:
    """让路：起看门狗 → 落 ``running`` 行 → 标记已让路（三步在同一把锁内）。

    返回 False = 不让路（工具恰在此刻返回，或看门狗 / 落账失败）。失败时
    置 ``no_yield`` 且不留任何痕迹——没有半截的行、没有空转的看门狗，调用方
    照常等结果。与「工具返回」互斥：两件事都在 ``job.lock`` 内判定。
    """
    with job.lock:
        if job.result is not None or job.yielded:
            return False
        _register(job)
        timer = threading.Timer(
            max(job.deadline_at - time.time(), 1.0), job.ctx_timer.run,
            args=(_on_deadline, job),
        )
        timer.daemon = True
        try:
            timer.start()
        except Exception:
            logger.warning(
                "TOOL_YIELD_WATCHDOG_FAILED job=%s tool=%s — 看门狗起不来，本次不让路",
                job.job_id, job.tool_name, exc_info=True,
            )
            _unregister(job)
            job.no_yield = True
            return False
        if job.db is not None and not _persist(job, lambda db: db.insert_tool_job(
                job_id=job.job_id, instance_id=job.instance_id,
                session_id=job.session_id, tool_name=job.tool_name,
                tool_call_id=job.tool_call_id, started_at=job.started_at,
                deadline_at=job.deadline_at,
                arguments_json=dump_arguments(job.arguments))):
            timer.cancel()
            _unregister(job)
            job.no_yield = True
            return False
        job.timer = timer
        job.yielded = True
    _announce_yield(job)      # 锁外发：不让界面的转送拖住「先回应人」
    return True


def abandon(job: Job) -> None:
    """主循环巡视异常时调用：放弃让路意图，后台照常跑完、结果照常取回。"""
    job.no_yield = True


def receipt_text(job: Job) -> str:
    """「执行中」回执——这次调用在对话记录里的那条答复。

    还在排队等后台名额的，多带一个 ``queued`` 标记，说明文字换成「已排队」。
    """
    receipt = {
        "status": "running",
        "job_id": job.job_id,
        "tool": job.tool_name,
        "started_at": _fmt(job.started_at),
        "note": RECEIPT_NOTE,
    }
    if is_waiting(job):
        receipt["queued"] = True
        receipt["note"] = QUEUED_RECEIPT_NOTE
    return json.dumps(receipt, ensure_ascii=False)


def classify_result(result: str) -> str:
    """结局分类：JSON 字典带非空 ``error``、或 ``status`` 为 error/timeout → error，否则 ok。"""
    try:
        data = json.loads(result) if isinstance(result, str) else result
    except Exception:
        return "ok"
    if not isinstance(data, dict):
        return "ok"
    if data.get("error") or str(data.get("status") or "").lower() in ("error", "timeout"):
        return "error"
    return "ok"


def dump_arguments(arguments: dict[str, Any] | None) -> str:
    """调用入参原样落库：一行 JSON。对账补送时再按 ``arguments_text`` 简化。"""
    return _value_text(arguments or {})


def load_arguments(text: str | None) -> dict[str, Any] | None:
    """把 ``dump_arguments`` 落库的文本读回来；读不出来返回 None（当成没有入参）。"""
    try:
        data = json.loads(text or "")
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def arguments_text(arguments: dict[str, Any] | None) -> str:
    """调用入参给模型看的文本：每个参数「键: 开头一小段」，压成一行，「；」隔开。

    全文就在模型自己那条调用记录里，这里留个能认出来的开头，不重复贴。
    """
    if not isinstance(arguments, dict) or not arguments:
        return "（无）"
    items = [(str(key), " ".join(_value_text(value).split())) for key, value in arguments.items()]
    full = "；".join(f"{key}: {text}" for key, text in items)
    line = "；".join(f"{key}: {text[:ARGS_VALUE_HEAD]}" for key, text in items)[:ARGS_INLINE_MAX]
    if line != full:
        line += "…（后面的内容已省略）"
    return line


def _value_text(value: Any) -> str:
    """字符串原样；别的转成一行 JSON；转不出来就 str()。"""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False)
    except Exception:
        return str(value)


def build_payload(*, job_id: str, tool: str, tool_call_id: str, session_id: str,
                  started_at: float, status: str, result: str | None,
                  finished_at: float | None = None,
                  max_runtime_s: float | None = None,
                  never_started: bool = False,
                  queue_wait_s: int = 0,
                  arguments: str = "") -> dict[str, Any]:
    """结局消息的 payload（事件与直接送达共用一份）。展示字段在这里算好。

    给模型看的只有 ``started_at`` / ``arguments`` / ``result_block`` 三项（zhp 2026-12-18
    定的格式：调用时间、调用入参、返回），只说事实；其余字段给事件清单、日志和界面用。
    ``never_started``：排队到截止仍没轮到、一次都没执行过。``queue_wait_s``：
    排队等后台名额花了多久（没排过队是 0）。``arguments``：调用入参的展示文本。
    """
    label = _STATUS_LABELS.get(status, status)
    base = {
        "job_id": job_id, "tool": tool, "tool_call_id": tool_call_id or "",
        "session_id": session_id or "", "status": status, "status_label": label,
        "started_at": _fmt(started_at), "duration_s": -1, "queue_wait_s": 0,
        "arguments": arguments or "",
        "result": "", "truncated": False, "result_file": "",
    }
    if status == "interrupted":
        return {
            **base,
            "reason": f"{tool} 被重启打断",
            "when_block": f"开始于 {_fmt(started_at)}（引擎在它跑完前重启）",
            "result_block": "（引擎在它跑完前重启，没有结果）",
        }
    if status == "timeout":
        limit = int(max(max_runtime_s or 0, 0))
        if never_started:
            return {
                **base,
                "duration_s": limit, "queue_wait_s": limit,
                "reason": f"{tool} 排队超时，没有执行",
                "when_block": f"{_fmt(started_at)} 转到后台排队，等了 {limit} 秒仍没排上"
                              "（后台名额一直占满）",
                "result_block": f"（后台名额一直占满，排队 {limit} 秒仍没轮到，这次调用没有执行）",
            }
        return {
            **base,
            "duration_s": limit,
            "reason": f"{tool} 超时未结束",
            "when_block": f"开始于 {_fmt(started_at)}，超过最长运行时间 {limit} 秒仍未结束",
            "result_block": f"（超过最长运行时间 {limit} 秒仍未结束，没有结果）",
        }
    inline, truncated, result_file = _spill(job_id, result or "")
    duration = max(0, round((finished_at or time.time()) - started_at))
    returned = inline
    if result_file:
        returned += f"\n（返回过长已截断，完整内容在文件：{result_file}）"
    when_block = f"开始于 {_fmt(started_at)}，用时 {duration} 秒"
    if queue_wait_s > 0:
        when_block += f"（其中排队 {queue_wait_s} 秒）"
    return {
        **base,
        "duration_s": duration, "queue_wait_s": queue_wait_s,
        "reason": f"{tool} 执行完毕（{label}）",
        "when_block": when_block,
        "result": inline, "truncated": truncated, "result_file": result_file,
        "result_block": returned,
    }


def build_result_payload(job: Job, status: str, result: str | None) -> dict[str, Any]:
    with job.lock:
        never_started = job.waiting
        waited = (job.dispatch_started_at or job.started_at) - job.started_at
        arguments = arguments_text(job.arguments)
    return build_payload(
        job_id=job.job_id, tool=job.tool_name, tool_call_id=job.tool_call_id,
        session_id=job.session_id, started_at=job.started_at, status=status,
        result=result, max_runtime_s=job.deadline_at - job.started_at,
        never_started=never_started, queue_wait_s=max(0, round(waited)),
        arguments=arguments,
    )


def render_result_text(payload: dict[str, Any]) -> str:
    """结局消息的文本：走 yaml ``wake_prompt``（与唤醒渲染同一份模板）。

    渲染不出来、或事件种类没登记（注册表给的是通用的「我醒了」兜底）时，用本模块
    自己的兜底——同一个格式，结局绝不因为文案层的问题送不出去或走样。
    """
    started_at = str(payload.get("started_at") or "")
    arguments = str(payload.get("arguments") or "")
    result_block = str(payload.get("result_block") or "")
    try:
        from domain.lifecycle.heartbeat import render_event_facts

        text = render_event_facts("tool_result", [{
            "event_id": payload.get("event_id") or 0,
            "kind": "tool_result",
            "payload": payload,
        }]).strip()
    except Exception:
        logger.debug("tool_result template render failed", exc_info=True)
        text = ""
    if text and not text.startswith(FALLBACK_WAKE_HEAD):
        return text
    return "\n".join((
        "后台工具调用结果返回了",
        f"调用时间：{started_at}",
        "调用入参：",
        arguments,
        "返回：",
        result_block,
    ))


def reconcile_tool_jobs(db: "SessionDB", *, deliver: Callable[[str], None]) -> int:
    """唤醒装好历史后对账，返回补送的结局条数。单条失败不影响其余。

    - ``running`` 却不活在内存里（进程重启过）→ 补「被重启打断」并送达；
    - 已出结局但 ``event_id`` 为空（进程在「写行」与「发事件」之间退出，或
      投递失败）→ 直接把结局送进当前对话。
    两种都记 ``event_id = -1``（没走事件）。存活的任务不动。
    """
    try:
        rows = db.list_open_tool_jobs()
    except Exception:
        logger.warning("TOOL_JOB_RECONCILE_FAILED list_open_tool_jobs 异常", exc_info=True)
        return 0
    delivered = 0
    for row in rows:
        try:
            delivered += _reconcile_row(db, row, deliver)
        except Exception:
            logger.warning(
                "TOOL_JOB_RECONCILE_FAILED job=%s", _row_get(row, "job_id"), exc_info=True,
            )
    return delivered


# ── 内部实现 ──────────────────────────────────────────────────────────


def _run_job(job: Job) -> None:
    """后台线程体：拿名额（满了先排队）→ 派发 → 锁内记结果并读「是否已让路」→ 收口。"""
    try:
        if not _take_slot(job):
            return               # 排到截止仍没轮到：看门狗已按超时收口，不再派发
        # 本线程自己的上下文副本里登记任务号：派发自己的步骤观测看到它就让位，
        # 步骤事件从这里发（带任务号）。
        from domain.lifecycle.runtime_context import set_current_tool_job_id

        set_current_tool_job_id(job.job_id)
        _step_event(job, "start", job.arguments, None)
        try:
            result = registry.dispatch(
                job.tool_name, job.arguments, session_id=job.session_id,
            )
        except BaseException as exc:  # dispatch 自身兜底一切；这里保证线程一定收口
            logger.warning("TOOL_JOB_CRASH job=%s tool=%s exc=%r", job.job_id, job.tool_name, exc)
            result = json.dumps(
                {"error": f"后台工具异常退出：{type(exc).__name__}: {exc}"}, ensure_ascii=False,
            )
        with job.lock:
            job.result = result
            finish = job.yielded and not job.closed
            closed = job.closed
        job.done.set()
        _release_slot(job)
        if not closed:
            _step_event(job, "end", None, result)   # 已按超时收口的：结果要丢弃，不再报结束
        if finish:
            status = classify_result(result)
            if status == "error" and is_instance_stopping(job.instance_id):
                # 实例在停机：失败多半是整机停机把子进程掐了，不是工具自己失败
                _close(job, "interrupted", None, emit=False)
            else:
                _close(job, status, result)
        elif job.yielded:
            logger.info(
                "TOOL_JOB_LATE_RESULT_DISCARDED job=%s tool=%s — 已按超时收口，迟到结果丢弃",
                job.job_id, job.tool_name,
            )
    finally:
        _forget(job)


def _on_deadline(job: Job) -> None:
    """最长运行看门狗（在自己的上下文副本里跑，发事件落对实例通道）。"""
    with job.lock:
        if job.result is not None or job.closed:
            return
        job.closed = True
    _close(job, "timeout", None)


# ── 给界面的事件（spec 008 第二步，界面三态）────────────────────────────


def _page_brief(value: Any, limit: int = PAGE_BRIEF) -> str:
    """给页面看的入参 / 结果摘要：字符串原样，别的转成一行 JSON，只留开头一段。"""
    try:
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    except Exception:
        text = str(value)
    return text[:limit] + ("…" if len(text) > limit else "")


def _push_page_event(instance_id: str, event: dict[str, Any]) -> None:
    """给界面的事件，走工具步骤事件同一条通道。

    实例进程里（语音会话在主进程）经 HTTP 转给主进程再下发；会话就在本进程
    （单进程模式）直接下发。没有语音会话、转送失败都静默丢弃——界面是附属品，
    不许它影响让路和收口。
    """
    try:
        from infrastructure.perception import web_voice

        if not web_voice.push_event_cross_process(instance_id, event):
            web_voice.get_web_voice_hub().push_json_event(instance_id, event)
    except Exception:
        logger.debug(
            "TOOL_JOB_PAGE_EVENT_DROPPED instance=%s type=%s", instance_id, event.get("type"),
            exc_info=True,
        )


def _step_event(job: Job, phase: str, args: Any, result: Any) -> None:
    """工具步骤事件：与派发自己的观测（``registry.dispatch`` → ``agent_step``）同一个
    形状，多带任务号——页面按它认出「这是哪一步」。"""
    _push_page_event(job.instance_id, {
        "type": "agent_step", "name": job.tool_name, "phase": phase,
        "args": _page_brief(args) if args is not None else "",
        "result": _page_brief(result) if result is not None else "",
        "ts": round(time.time(), 3), "job_id": job.job_id,
    })


def _announce_yield(job: Job) -> None:
    """告诉界面这次调用转到了后台（还在排队等后台名额的带上 ``queued``）。

    让路发生在主循环线程上，调用方正等着拿回执去回应人：转送放进一次性守护线程，
    不在这里等网络。
    """
    event = {
        "type": "tool_job", "phase": "yield", "job_id": job.job_id, "tool": job.tool_name,
        "args": _page_brief(job.arguments), "queued": is_waiting(job),
        "started_at": job.started_at, "ts": round(time.time(), 3),
    }
    try:
        threading.Thread(
            target=_push_page_event, args=(job.instance_id, event),
            daemon=True, name="tool-job-yield-note",
        ).start()
    except Exception:
        logger.debug("TOOL_JOB_PAGE_EVENT_DROPPED job=%s — 让路通知的线程起不来", job.job_id)


def _announce_end(job: Job, status: str, result: str | None, payload: dict[str, Any]) -> None:
    """告诉界面这个后台任务结束了（成功 / 失败 / 超时）。停机收口不发：进程马上要退。"""
    _push_page_event(job.instance_id, {
        "type": "tool_job", "phase": "end", "job_id": job.job_id, "tool": job.tool_name,
        "status": status, "label": _STATUS_LABELS.get(status, status),
        "summary": _page_brief(result or payload.get("result_block") or "", 200),
        "duration_s": payload.get("duration_s"), "queue_wait_s": payload.get("queue_wait_s"),
        "ts": round(time.time(), 3),
    })


def _close(job: Job, status: str, result: str | None, *, emit: bool = True) -> None:
    """收口：先写结局行，再发事件，最后回填事件号。

    ``emit=False``（实例停机）：只写结局行、不发事件——进程马上要退，事件没人
    处理；行留在「已结束未送达」，下次唤醒对账直接补送。
    """
    payload = build_result_payload(job, status, result)
    _persist(job, lambda db: db.finish_tool_job(
        job.job_id, status=status, payload_json=json.dumps(payload, ensure_ascii=False),
    ))
    eid = 0
    if emit:
        try:
            from domain.lifecycle.events import emit_event

            eid = int(emit_event("tool_result", payload) or 0)
        except Exception:
            logger.warning(
                "TOOL_JOB_DELIVER_FAILED job=%s tool=%s — 结局已落盘，下次唤醒对账补送",
                job.job_id, job.tool_name, exc_info=True,
            )
        if eid:
            _persist(job, lambda db: db.set_tool_job_event(job.job_id, eid))
    if job.timer is not None:
        job.timer.cancel()
    _release_slot(job)      # 名额还回去：排着队的下一个可以上了
    _unregister(job)
    if emit:
        _announce_end(job, status, result, payload)
    if not emit:
        logger.info(
            "TOOL_JOB_INTERRUPTED_BY_SHUTDOWN job=%s tool=%s — 实例停机，"
            "按「被重启打断」收口，下次唤醒对账补送",
            job.job_id, job.tool_name,
        )
    elif status == "timeout":
        logger.warning(
            "TOOL_JOB_TIMEOUT job=%s tool=%s — 到最长运行时间仍未结束，按超时收口"
            "（迟到结果丢弃）event=%s",
            job.job_id, job.tool_name, eid or "none",
        )
    else:
        logger.info(
            "TOOL_JOB_DONE job=%s tool=%s status=%s duration=%ss event=%s",
            job.job_id, job.tool_name, status, payload.get("duration_s"), eid or "none",
        )


def _reconcile_row(db: "SessionDB", row: Any, deliver: Callable[[str], None]) -> int:
    job_id = str(_row_get(row, "job_id") or "")
    status = str(_row_get(row, "status") or "")
    if status == "running":
        with _lock:
            live = job_id in _jobs.get(str(_row_get(row, "instance_id") or ""), {})
        if live:
            return 0
        payload = build_payload(
            job_id=job_id, tool=str(_row_get(row, "tool_name") or ""),
            tool_call_id=str(_row_get(row, "tool_call_id") or ""),
            session_id=str(_row_get(row, "session_id") or ""),
            started_at=float(_row_get(row, "started_at") or 0.0),
            status="interrupted", result=None,
            arguments=arguments_text(load_arguments(_row_get(row, "arguments_json"))),
        )
        db.finish_tool_job(
            job_id, status="interrupted", payload_json=json.dumps(payload, ensure_ascii=False),
        )
        deliver(render_result_text(payload))
        db.set_tool_job_event(job_id, -1)
        logger.info("TOOL_JOB_RECONCILED job=%s tool=%s action=interrupted", job_id, payload["tool"])
        return 1
    # 已出结局但没送达：直接送进当前对话
    try:
        payload = json.loads(_row_get(row, "payload_json") or "{}")
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        payload = {}
    if not payload:
        payload = build_payload(
            job_id=job_id, tool=str(_row_get(row, "tool_name") or ""),
            tool_call_id=str(_row_get(row, "tool_call_id") or ""),
            session_id=str(_row_get(row, "session_id") or ""),
            started_at=float(_row_get(row, "started_at") or 0.0),
            status=status if status in _STATUS_LABELS else "error",
            result=None,
            max_runtime_s=(_row_get(row, "deadline_at") or 0) - (_row_get(row, "started_at") or 0),
            arguments=arguments_text(load_arguments(_row_get(row, "arguments_json"))),
        )
        if payload["status"] in ("ok", "error"):
            # 行上有结局、内容没留住：如实说，不给一个空的「返回」
            payload["result_block"] = "（结局内容没有留住）"
    deliver(render_result_text(payload))
    db.set_tool_job_event(job_id, -1)
    logger.info(
        "TOOL_JOB_RECONCILED job=%s tool=%s action=redelivered status=%s",
        job_id, payload.get("tool"), payload.get("status"),
    )
    return 1


def _register(job: Job) -> None:
    with _lock:
        _jobs.setdefault(job.instance_id, {})[job.job_id] = job


def _unregister(job: Job) -> None:
    with _lock:
        bucket = _jobs.get(job.instance_id)
        if bucket is not None:
            bucket.pop(job.job_id, None)


def _take_slot(job: Job) -> bool:
    """拿一个后台名额；满了就排队等，先来的先上。返回 False = 已收口，不再派发。

    判定在「本任务锁 + 模块锁」内一次做完：看门狗先把任务关了，这里就不会再派发；
    两个排队的不会同时抢到最后一个名额。
    """
    while True:
        with job.lock:
            if job.closed:
                return False
            with _lock:
                peers = _live.get(job.instance_id, {}).values()
                running = sum(1 for other in peers if other.slot_held)
                older = any(
                    other.waiting and other.started_at < job.started_at for other in peers
                )
                if running < job.max_background and not older:
                    job.slot_held = True
                    job.waiting = False
                    job.dispatch_started_at = time.time()
                    return True
                job.waiting = True
        time.sleep(SLOT_POLL_S)


def _release_slot(job: Job) -> None:
    """还回后台名额（结果已出或已收口；重复调用无事）。"""
    with _lock:
        job.slot_held = False


def _forget(job: Job) -> None:
    """线程结束（或根本没起来）：从名额账上摘掉。"""
    with _lock:
        bucket = _live.get(job.instance_id)
        if bucket is not None:
            bucket.pop(job.job_id, None)


def _persist(job: Job, write: Callable[["SessionDB"], None]) -> bool:
    """写会话库；失败只记日志（没有库的临时会话、或库异常都不该挡住结局送达）。"""
    db = job.db
    if db is None:
        return False
    try:
        write(db)
        return True
    except Exception:
        logger.warning(
            "TOOL_JOB_STORE_FAILED job=%s tool=%s", job.job_id, job.tool_name, exc_info=True,
        )
        return False


def _spill(job_id: str, result: str) -> tuple[str, bool, str]:
    """结局正文 ≤ 上限原样带；超过落文件，只带前一段。返回 (正文, 是否截断, 文件路径)。"""
    if len(result) <= RESULT_INLINE_MAX:
        return result, False, ""
    head = f"{result[:RESULT_INLINE_MAX]}\n…（已截断，共 {len(result)} 字符）"
    try:
        from infrastructure.config import get_runtime_home

        folder = get_runtime_home() / "tool_results"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{job_id}.txt"
        path.write_text(result, encoding="utf-8")
    except Exception:
        logger.warning("TOOL_JOB_SPILL_FAILED job=%s — 完整结果未能落盘", job_id, exc_info=True)
        return head, True, ""
    return head, True, str(path)


def _fmt(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def _row_get(row: Any, key: str) -> Any:
    try:
        return row[key]
    except Exception:
        return None
