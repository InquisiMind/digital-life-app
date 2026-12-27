"""L4 事件总线桥接层 — 面向业务的事件发布/查询/消费 API。

底层存储：SqliteEventBus（SQLite events 表），实现在 domain.lifecycle.event_bus 中。

对外 API：
  emit_event(kind, payload)     — 发布事件（含防抖合并 + 实例隔离）
  pop_due_events(limit)         — 获取到期未消费事件（只读，不消费）
  consume_event(event_id, session_id) — 标记事件已消费
  list_recent_events(hours)     — 列出近期事件（含已消费）
  consume_events_by_kind(kind)  — 按类型批量消费
  pop_events_by_kind(kind)      — 按类型取出并消费

多实例隔离机制：
  通过 contextvars.ContextVar(_instance_channel_var) 实现线程级实例隔离。
  cron 守护线程在每个 tick 开始时调用 set_instance_context(instance_id)，
  后续所有事件操作自动使用正确的 channel 前缀（instance:{uuid}）。
  channel 在 emit 时写入 events 表的 channel 列，查询时通过 LIKE 'instance:{uuid}%' 过滤。

防抖机制 (_apply_debounce)：
  根据 event_registry 配置的 debounce_window_s + merge_policy：
  - latest: 窗口内同类型 → 用新 payload 覆盖最新一条
  - accumulate: 累加 _merged_texts（最多 5 条）+ _merged_count
  - count: 只增计数不合并文本
  定时事件（有 fire_at）不防抖。
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import random
import sys
from datetime import timedelta
from pathlib import Path
from typing import Dict, List, Optional, Set


from .clock import now_dt, now_iso

_repo_root = Path(__file__).resolve().parents[2]
if str(_repo_root) not in sys.path:
    sys.path.insert(0, str(_repo_root))

# 每线程/协程的实例上下文 — cron 守护线程在每个 tick 开始时设置
# channel 格式：instance:{uuid}，所有事件操作自动限域到当前实例
_instance_channel_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    "instance_channel", default="instance:zero"
)


def set_instance_context(instance_id: str | None = None) -> contextvars.Token:
    """设置当前实例上下文（每个 cron tick 开始时调用）。

    返回的 Token 用于在 tick 结束时 reset_instance_context() 恢复。
    """
    if instance_id is None:
        instance_id = os.environ.get("DIGITAL_LIFE_INSTANCE_ID", "zero")
    return _instance_channel_var.set(f"instance:{instance_id}")


def reset_instance_context(token: contextvars.Token) -> None:
    """恢复到上一个实例上下文。"""
    _instance_channel_var.reset(token)


def _get_instance_channel() -> str:
    """返回当前实例的 channel 前缀，用于事件隔离。"""
    return _instance_channel_var.get()


# 2026-09-29 服务型改造：emit_to_service 写服务队列时抑制 _wake_or_inject——
# 服务没有常驻进程承载 wake 线程，叫醒由服务调度循环负责（扫队列→抢 lease→
# spawn worker）。默认 False，普通 emit 路径行为零变化。
_wake_suppressed_var: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "wake_suppressed", default=False
)


def set_wake_suppressed(suppressed: bool = True) -> contextvars.Token:
    """抑制 emit 后的进程内叫醒（服务事件投递专用）。"""
    return _wake_suppressed_var.set(suppressed)


def reset_wake_suppressed(token: contextvars.Token) -> None:
    _wake_suppressed_var.reset(token)


# ==== 实例级事件订阅闸 (2026-09-28, zhp 指令: 非消息事件按实例订阅) ====
# 配置文件: apps/{instance_id}/config/event_subscriptions.yaml
#   subscribed: all          → 全量订阅(18 种)
#   subscribed: [kind, ...]  → 只订阅列出的 kind
#   subscribed: []           → 非消息事件全停(消息类仍硬编码放行)
# 缺文件 → 默认全收(向后兼容未配置实例,避免静默失聪)。
# 消息类 message/group_message/birth 永远放行——订阅闸只管非消息事件,
# 语义上"订阅"是给自己加唤醒负担的事件,消息是人发的必须能叫醒。
# screen_frame 同理放行（2026-11-14 实案：截图工具契约承诺"画面已送达"，
# 若被订阅闸拦下，工具返回变成谎言且无任何日志线索；工具自面孔事件
# 是工具行为的一部分，不是外部馈源，不该过订阅审查）。
_ALWAYS_PASSTHROUGH_KINDS = {"message", "group_message", "birth", "screen_frame",
                             "voice_note", "tool_result", "voice_unanswered"}
# voice_note（2026-12-03 语音 lane 普通道）：同为"人发的语音必须能叫醒"——
# 与 message 同语义；显式枚举订阅的实例没配它也不许静默失聪
# （perception_signal 走实例既有订阅面，不动）。
# tool_result（2026-12-17 spec 008 慢工具让路）：后台任务的结局——与
# screen_frame 同理，是 TA 自己工具行为的收尾，不是外部馈源；被订阅闸拦下
# = 结果永远回不来（FR-006 结果不丢）。
# voice_unanswered（2026-12-26 连续未回复提醒）：语音会话自己的收音状态提醒
# ——前提是语音事件已经进了这个实例的队列，拦下它=提醒机制对显式订阅的实例
# 静默失效。


# 出厂禁用清单缓存(mtime 变化即重读,写完即生效——与订阅闸同款约定)
_hidden_kinds_cache: frozenset = frozenset()
_hidden_kinds_mtime: float = -1.0


def _hidden_kinds() -> frozenset:
    """读取 config/event_types_hidden.yaml 的 {hidden:[...]}（缺文件=空集）。"""
    global _hidden_kinds_cache, _hidden_kinds_mtime
    from infrastructure.config import get_project_root  # 局部导入,对齐订阅闸(避免顶层循环依赖)
    path = get_project_root() / "config" / "event_types_hidden.yaml"
    if not path.is_file():
        return frozenset()
    try:
        mtime = path.stat().st_mtime
        if mtime != _hidden_kinds_mtime:
            import yaml as _yaml
            raw = _yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            _hidden_kinds_cache = frozenset(str(x) for x in (raw.get("hidden") or []))
            _hidden_kinds_mtime = mtime
        return _hidden_kinds_cache
    except Exception:
        logger.warning("event_types_hidden.yaml read failed", exc_info=True)
        return frozenset()
_subs_cache: Dict[str, tuple] = {}  # config_path -> (mtime, subscribed_set or "all")


def _load_event_subscriptions(instance_id: str):
    """读取该实例的事件订阅配置,带 mtime 缓存。返回 None(缺文件=全收)或集合。"""
    # apps/ 实例配置属数据落点，走 get_project_root()（DIGITAL_LIFE_ROOT
    # 重定向）；函数内 import 以便测试 monkeypatch infrastructure.config 生效。
    from infrastructure.config import get_project_root

    cfg = get_project_root() / "apps" / instance_id / "config" / "event_subscriptions.yaml"
    try:
        mtime = cfg.stat().st_mtime
    except OSError:
        return None
    cached = _subs_cache.get(str(cfg))
    if cached and cached[0] == mtime:
        return cached[1]
    try:
        import yaml
        data = yaml.safe_load(cfg.read_text()) or {}
        raw = data.get("subscribed", [])
        if raw == "all":
            parsed = "all"
        else:
            parsed = {str(k) for k in raw}
    except Exception as exc:
        logger.warning("EVENT_SUBSCRIPTIONS_LOAD_FAILED path=%s exc=%r → 按全收处理", cfg, exc)
        return None
    _subs_cache[str(cfg)] = (mtime, parsed)
    return parsed


def _visual_follow_on(instance_id: str) -> bool:
    """视觉跟随开关（2026-12-23 zhp：跟随要有专门的工具启动/停止，不是截图
    的默认副作用）。旗标文件 apps/{iid}/config/visual_follow：
    内容 off → 截图帧不再主动叫醒（图仍落盘在账，下次醒来可见）；缺省/其他
    → 开（=2026-11-14 以来的现状）。mtime 缓存同款约定。"""
    global _follow_cache
    from pathlib import Path as _Path

    cfg = (_Path.cwd() / "apps" / instance_id / "config" / "visual_follow")
    try:
        mtime = cfg.stat().st_mtime
    except OSError:
        _follow_cache = None
        return True
    cached = _follow_cache
    if cached is not None and cached[0] == cfg and cached[1] == mtime:
        return cached[2]
    on = cfg.read_text(encoding="utf-8").strip().lower() != "off"
    _follow_cache = (cfg, mtime, on)
    return on


_follow_cache: tuple | None = None


def _subscription_allows(kind: str, instance_channel: str,
                         source: str | None = None) -> bool:
    """非消息事件是否允许入队。channel 形如 instance:{uuid}(/子通道)。

    source：screen_frame 的 payload.source——desktopctl 自报的收据
    （cli:desktopctl:click 落点回证 / cli:desktopctl:screenshot 模型自己
    要的截图）按「自己要的眼睛」直通，不受视觉跟随门管（2026-12-23 zhp：
    定位单不许裸像素定稿，回证是点击结果的一部分；2026-12-24 操作员实测
    补 screenshot：跟随 off 只该管跟随馈源——CLI 化后截图进上下文只剩
    自报一条路，mcp 结果回流桥不盖 terminal 工具，拦掉=拍了看不见）。"""
    if kind in _ALWAYS_PASSTHROUGH_KINDS:
        if kind == "screen_frame":
            if str(source or "").startswith("cli:desktopctl:"):
                return True
            # 跟随馈源（deskop 等非 CLI 来源）：视觉跟随 off 时不叫醒不入队。
            inst = instance_channel.split("/", 1)[0]
            if inst.startswith("instance:") and not _visual_follow_on(
                    inst[len("instance:"):]):
                return False
        return True
    inst = instance_channel.split("/", 1)[0]
    if not inst.startswith("instance:"):
        return True  # 非 instance channel(如 default)不拦
    subscribed = _load_event_subscriptions(inst[len("instance:"):])
    if subscribed is None:
        return True  # 未配置 = 默认全收
    if subscribed == "all":
        return True
    return kind in subscribed


def instance_subscribes(kind: str, instance_id: str) -> bool:
    """某实例是否订阅了某事件类型——与入队闸同一判定。

    模块网关按 instance="*" 分发时用它筛收件人（application/api/module_routes）。
    """
    return _subscription_allows(kind, f"instance:{instance_id}")

from domain.lifecycle.event_bus import SqliteEventBus  # noqa: E402
from domain.lifecycle.affairs.runtime import _conn, init_db  # noqa: E402

logger = logging.getLogger(__name__)


_event_bus = SqliteEventBus(
    connection_factory=_conn,
    init_database=init_db,
    now_iso=now_iso,
    now_dt=now_dt,
)


def _caller_summary() -> list[str]:
    """返回 3 帧调用栈摘要（模块.函数:行），用于消费日志反向追踪是谁消费了事件。

    纯诊断辅助，零行为变更；任何异常都吞掉（不能因为日志坏业务）。
    """
    import traceback
    try:
        frames = traceback.extract_stack()[-4:-1]  # 跳过本函数 + consume_event
        return [f"{f.name}@{f.lineno}" for f in frames]
    except Exception:
        return ["?"]


# accumulate 合并的正文提取字段链：群/私聊= text，语音= transcript/summary。
# 顺序即优先级，第一个非空者作为该事件的"正文本体"。
_CONTENT_FIELDS = ("text", "last_sent_text", "transcript", "summary")


def _content_of(payload: Dict) -> str:
    """从事件 payload 提取正文本体（str，无内容返回空串）。"""
    for fld in _CONTENT_FIELDS:
        v = payload.get(fld)
        if v:
            return str(v)
    return ""


def _apply_debounce(kind: str, payload: Dict, fire_at: Optional[str]) -> Optional[int]:
    """防抖合并 — 窗口期内同类型事件合并为一条，避免事件风暴。

    返回值：
      None → 未命中防抖，正常 insert 新事件
      event_id → 命中防抖，已更新已有事件的 payload，无需再 insert

    合并策略（从 event_registry 读取）：
      - latest: 用新 payload 覆盖旧 payload，只增 _merged_count（如 human_message）
      - accumulate: 累加 _merged_texts 列表（最多 5 条），保留最新 sender_name/text
      - count: 只增 _merged_count，不合并文本内容

    定时事件（有 fire_at）不防抖——每次闹钟到期都是独立事件，必须逐一触发。
    channel 过滤确保多实例之间防抖互不干扰。
    """
    if fire_at:
        return None  # 定时事件不防抖
    try:
        from .event_registry import resolve_event_config
        cfg = resolve_event_config(kind)
    except Exception:
        return None

    window_range = cfg.get("debounce_window_s", (0, 0))
    # 兼容老调用（int 直接当作 (n, n)）
    if isinstance(window_range, int):
        lo = hi = window_range
    elif isinstance(window_range, (list, tuple)) and len(window_range) >= 2:
        lo, hi = int(window_range[0]), int(window_range[1])
        if lo > hi:
            lo, hi = hi, lo
    else:
        lo = hi = 0
    if lo <= 0 and hi <= 0:
        return None
    # 单点窗口（lo == hi）直接用，范围窗口随机取一个值
    window = lo if lo == hi else random.randint(lo, hi)
    policy = cfg.get("merge_policy", "latest")

    cutoff = (now_dt() - timedelta(seconds=window)).isoformat(timespec="seconds")
    instance_channel = _get_instance_channel()
    try:
        with _conn() as conn:
            # channel 用 LIKE 前缀匹配——handler 写入的 channel 实际是
            # "instance:{uuid}/gateway:lark:group"(因为 emit_event 第 213 行拼接了
            # 显式 channel),而 _get_instance_channel 返回的是 "instance:{uuid}"(不含
            # 子通道)。严格 = 匹配永远不命中,debounce 失效。
            # LIKE 让 instance 前缀的所有子通道都能被防抖合并。
            row = conn.execute(
                "SELECT event_id, payload FROM events "
                "WHERE kind = ? AND consumed_at IS NULL AND created_at >= ? "
                "AND (channel LIKE ? OR channel IS NULL) "
                "ORDER BY event_id DESC LIMIT 1",
                (kind, cutoff, instance_channel + "%"),
            ).fetchone()
            if not row:
                return None

            existing_id = row["event_id"]
            try:
                existing_payload = json.loads(row["payload"]) if row["payload"] else {}
            except Exception:
                existing_payload = {}

            if policy == "latest":
                merged = dict(payload)
                merged["_merged_count"] = existing_payload.get("_merged_count", 1) + 1
            elif policy == "count":
                merged = dict(existing_payload)
                merged["_merged_count"] = merged.get("_merged_count", 1) + 1
            else:  # accumulate (default for groups)
                merged = dict(existing_payload)
                merged["_merged_count"] = merged.get("_merged_count", 1) + 1
                # 存 sender+text 对的 list,让 batch 触发时模型能看到"谁说了哪条"
                # (不只文本页 senders,历史 BUG:只存 text 模型不知道发话者语境)
                texts = merged.get("_merged_texts", [])
                if not isinstance(texts, list):
                    texts = []
                # 内容字段按事件类型各不相同（2026-10-30 语音合批通用化）：
                # 群/私聊是 text，语音是 transcript/summary。按序取第一个非空，
                # 让 accumulate 对任何"带正文本体"的事件类型都成立。
                new_text = _content_of(payload)
                new_sender = payload.get("sender_name") or payload.get("sender_id") or ""
                # 归档现有主文本(风暴延后后多级合并成为常态:延后事件的主字段
                # 会被后续合并覆盖,不归档该条就从 batch 视图里消失了)
                old_text = _content_of(existing_payload)
                old_sender = str(
                    existing_payload.get("sender_name")
                    or existing_payload.get("sender_id")
                    or ""
                )
                if old_text and old_text != new_text and not any(t.get("text") == old_text for t in texts):
                    texts.append({"sender": old_sender, "text": old_text[:200],
                                  "at": str(existing_payload.get("at") or "")})
                if new_text:
                    texts.append({"sender": new_sender, "text": new_text[:200],
                                  "at": str(payload.get("at") or "")})
                # 不设条数上限——按你的设计"按时间区间累积,不看消息数量"
                merged["_merged_texts"] = texts
                # 保留最新发送者信息(main 字段仍指最新的一条,
                # wake_prompt 主行用最新那条,真正 batch 历史走 _merged_texts)
                # 语音（2026-12-23）：speaker/speaker_label 跟着最新那句走——
                # 主行 transcript 是最新一句，标着谁说的不能还是第一句的。
                for fld in ("sender_name", "text", "transcript", "summary", "at",
                            "speaker_label", "speaker"):
                    if fld in payload:
                        merged[fld] = payload[fld]

            cur = conn.execute(
                "UPDATE events SET payload = ?, created_at = ? "
                "WHERE event_id = ? AND consumed_at IS NULL "
                "AND (channel LIKE ? OR channel IS NULL)",
                (json.dumps(merged, ensure_ascii=False), now_iso(),
                 existing_id, instance_channel + "%"),
            )
            if cur.rowcount == 0:
                # 消费竞态守卫：SELECT 与 UPDATE 之间目标事件恰好被消费
                # （唤醒即触发 / mid-session 模型接走）——合并进一条已消费的
                # 事件等于把新内容扔进黑洞（返回 merged_id 但永远没人再读它）。
                # 让位给正常 INSERT 路径，新内容自成一条新事件。
                logger.info(
                    "EMIT_DEBOUNCE_RACE kind=%s event_id=%d consumed mid-merge "
                    "→ insert fresh",
                    kind, existing_id,
                )
                return None
            logger.info(
                "EMIT_DEBOUNCE_MERGED kind=%s event_id=%d policy=%s merged_count=%d "
                "window_s=%d channel_prefix=%r",
                kind, existing_id, policy, merged.get("_merged_count", 1), window,
                instance_channel,
            )
            return existing_id
    except Exception as exc:
        logger.warning("debounce check failed for %s: %s", kind, exc)
        return None


def has_kind_been_emitted(kind: str) -> bool:
    """本实例通道是否已出现过某 kind 的事件（一次性事件防重的唯一账本）。

    用途：birth 出生词——affair 可能由创建 API 侧预建（那时 master 进程没有
    实例上下文，emit 出去的是 instance:zero 废事件，实例 cron 永远 pop 不到）；
    实例进程首启补发出生前查这里，保证一生只出生一次。查询失败按"已发过"
    处理——宁可漏一次出生词，不可重复出生。
    """
    try:
        with _conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM events WHERE kind = ? AND channel LIKE ? LIMIT 1",
                (kind, _get_instance_channel() + "%"),
            ).fetchone()
            return row is not None
    except Exception:
        return True


def mark_kind_emitted(kind: str, note: str = "") -> bool:
    """静默补账：把某 kind 记为「本实例已发过」，但不入队不叫醒（2026-12-01）。

    出生防重账本的补写出口——存量实例出生远早于账本建账（events 表无 birth
    行，has_kind_been_emitted 恒 False，闸形同虚设），凭「意识流已有出生
    思绪」等真凭证判明一生只发生过一次后，用这里补一行**已消费**账本
    （consumed_at 非空 → cron 永不 pop、_wake_or_inject 永不触）。
    与 emit_event 相对：emit=真出生（唤醒管线），mark=只认账。
    """
    try:
        init_db()
        with _conn() as conn:
            conn.execute(
                """INSERT INTO events
                   (channel, payload, created_at, fire_at, kind, consumed_at)
                   VALUES (?, ?, ?, NULL, ?, ?)""",
                (
                    _get_instance_channel(),
                    json.dumps({"note": note}, ensure_ascii=False),
                    now_iso(),
                    kind,
                    now_iso(),
                ),
            )
            return True
    except Exception:
        logger.warning("mark_kind_emitted failed kind=%s", kind, exc_info=True)
        return False


def emit_event(
    kind: str,
    payload: Optional[Dict] = None,
    fire_at: Optional[str] = None,
    channel: Optional[str] = None,
) -> int:
    """发布或调度一个事件——事件生命周期的起点。

    流程(refactor/emit-driven-wake 之后):
      1. **严格校验** kind ∈ event_registry — 未注册直接 raise ValueError,不写库
      2. 解析当前实例 channel 前缀,实现多实例隔离
      3. 走防抖合并(``_apply_debounce``),命中则返回已有 event_id(**不重复叫醒**)
      4. 未命中 → INSERT 到 events 表
      5. 新建事件 + ``fire_at is None`` → 立刻调 ``_wake_or_inject()``
         即时唤醒决策统一归此入口(handler / cron / broadcast 都不再各自叫醒)

    设计依据:**事件平权(语义无特权),但 emit 成功后立刻尝试 wake,叫醒决策
    统一归事件队列。延迟由防抖/消息系统(group_buffer)控制,不再由 cron 60s
    节拍决定**。详见 docs/design 第 5.1/14.2 节修订版。

    防抖命中不叫醒:首次 emit 已经叫过,合并是"这条事件已在队列里"的状态。

    channel 参数:外部显式传入(如 gateway:lark:user)会被拼接为
    instance:{uuid}/gateway:lark:user,多实例隔离 + 保留子通道信息。

    fire_at: NULL=立即可触发;非 NULL=定时事件(到点才 due),由 cron 接管叫醒。
    """
    # Resolve instance-scoped channel for isolation
    instance_channel = _get_instance_channel()

    # 1. 严格校验:kind 必须在 event_registry 注册。未注册 raise ValueError——
    #    防止悄悄写一堆不认识的事件进队列(历史 emit_event 默默 warning 不拦,
    #    导致 typo kind 的事件永远 cron-pop 不到它们对应的 prompt_template)。
    from .event_registry import validate_event_type

    validate_event_type(kind, raise_on_unknown=True)

    # 出厂禁用闸(2026-11-05 zhp:单机版基本用不到的事件整类去掉):
    # kind 在 config/event_types_hidden.yaml → 不落账不叫醒。
    # 注册仍保留(emit 侧 validate 不崩);UI 侧同一文件过滤管理清单。
    if kind in _hidden_kinds():
        logger.info("EMIT_HIDDEN kind=%s → 出厂禁用,不入队", kind)
        return 0

    # 实例级订阅闸:未订阅的非消息事件不入队不叫醒(2026-09-28 zhp 指令)。
    if not _subscription_allows(kind, instance_channel,
                                source=str((payload or {}).get("source") or "")):
        logger.info(
            "EMIT_BLOCKED kind=%s instance_channel=%r → 未订阅,不入队",
            kind, instance_channel,
        )
        return 0

    payload = payload or {}

    # ⚠ 诊断日志[嵌入]:群消息穿透排查用。零行为变更,仅 INFO 级。
    # 关键字段:chat_id / sender_name / chat_name / text 头部——足以回溯入站轨迹
    # 而不爆量。text 截到 60 字以免长消息刷屏。
    _diag_payload = {
        k: (v[:60] if isinstance(v, str) and len(v) > 60 else v)
        for k, v in payload.items()
        if k in ("chat_id", "sender_name", "sender_id", "chat_name",
                 "text", "mentions_bot", "_merged_count", "reason",
                 "name", "schedule_id")
    }
    logger.info(
        "EMIT_BEGIN kind=%s instance_channel=%r explicit_channel=%r payload_head=%r",
        kind, instance_channel, channel, _diag_payload,
    )

    merged_id = _apply_debounce(kind, payload, fire_at)
    if merged_id is not None:
        logger.info(
            "EMIT_END kind=%s result=debounced-merged return_event_id=%d",
            kind, merged_id,
        )
        # 合并不叫醒:首次 emit 已经触发过 wake,合并是"事件已在队列"的状态。
        return merged_id

    # Resolve final channel: explicit channel is prefixed with instance to isolate it
    if channel is not None:
        effective_channel = f"{instance_channel}/{channel}"
    else:
        effective_channel = instance_channel

    try:
        new_id = _event_bus.emit_event(
            kind=kind, payload=payload, fire_at=fire_at, channel=effective_channel,
        )
        logger.info(
            "EMIT_END kind=%s result=inserted return_event_id=%d effective_channel=%r",
            kind, new_id, effective_channel,
        )
    except Exception as exc:
        logger.error(
            "EMIT_END kind=%s result=FAILED effective_channel=%r exc=%r",
            kind, effective_channel, exc,
        )
        raise

    # 12-22 目录簿兜口：服务型运行体直调 emit_event 的延迟事件也登记
    # （emit_to_service/set_alarm 之外的第三写口；实例事件走实例 cron 不进簿）
    if fire_at:
        try:
            from infrastructure.config import get_app_instance_id
            from infrastructure.persistence.services_registry import resolve_service_def
            from infrastructure.scheduler import due_index

            owner = get_app_instance_id()
            if owner and resolve_service_def(owner):
                due_index.register(owner, fire_at)
        except Exception:
            logger.debug("due_index register skipped", exc_info=True)

    # ⭐ 唯一叫醒入口:新建事件(fire_at is None)→ 立刻决定 wake / inject。
    #    定时事件(fire_at ≠ None)走 alarm 通道,到期时由 cron 取走叫醒。
    #    服务事件(set_wake_suppressed)例外:服务无常驻进程,由服务调度循环叫醒。
    if fire_at is None and not _wake_suppressed_var.get():
        try:
            _wake_or_inject(new_id)
        except Exception as exc:
            # 叫醒失败不能影响 emit 返回值(INSERT 已成功)——靠 60s cron 兜底。
            logger.warning(
                "WAKE_OR_INJECT failed for event_id=%d (will rely on cron): %s",
                new_id, exc,
            )

    return new_id


def _wake_or_inject(triggering_event_id: int) -> None:
    """emit 新建事件后的**唯一叫醒入口**。

    决策表(所有外部系统 emit 事件后都走这里,handler/cron/broadcast 不需各自叫醒):

    | 状态                   | wake_in_progress | 行为                                       |
    |------------------------|------------------|--------------------------------------------|
    | affair == RUNNING      | 任意              | signal_new_events(mid-session 注入内存池) |
    | affair == BLOCKED/PEND | True             | return(防重复叫醒)                       |
    | affair == BLOCKED/PEND | False            | 起后台线程 wake(pop 全 due 一起带走)     |
    | affair 不存在/其它      | 任意              | warn + return(等 cron 兜底)             |

    实例隔离:用当前 set_instance_context 的 ContextVar。所有 emit 调用方
    (handler / broadcast / cron / monitor)都已设置好此 ContextVar。

    失败:任何异常都被吞(调用方已 catch),由 60s cron tick 兜底。
    """
    import threading

    # 解析 instance_id (instance:{uuid} → uuid)
    instance_channel = _get_instance_channel()
    instance_id = instance_channel.split(":", 1)[1] if ":" in instance_channel else ""

    if not instance_id or instance_id == "zero":
        # default 值 "instance:zero" 意味着 ContextVar 没设——本函数被错误地从不带
        # 实例上下文的线程调用。直接 return 让 cron 兜底,避免事件被叫醒后 channel
        # prefix 不匹配的事件队列 pop 不到(BUG C 历史)。
        logger.warning(
            "WAKE_OR_INJECT skip: no instance context for event %d "
            "(channel=%r) — relying on cron",
            triggering_event_id, instance_channel,
        )
        return

    # 账号级熔断闸口（堵真人消息的关键点）：
    # _wake_or_inject 是真人消息即时唤醒的唯一入口，**不经 budget_gate**
    # （budget_gate 只在 cron 路径）。账号级 429 时若放它过去，每次真人消息都会
    # 重新起 wake、_chat 撞 429 三次——把账号级限流从暂停变成反复触发。
    # 熔断生效则直接 return，事件留在 due 队列；熔断到期后 cron 自然 pop 接管。
    # 闸口自身故障必须 fail-through（多打一次 API 比漏唤醒可接受少很多，但这里
    # 事件有 cron 兜底，与熔断本身的 fail-open 语义一致）。
    try:
        from infrastructure.budget.circuit_breaker import is_tripped
        from infrastructure.ai.config import resolve_runtime_provider
        from infrastructure.ai import load_runtime_config
        _key = resolve_runtime_provider(config=load_runtime_config()).get("api_key") or ""
        _tripped, _cb_info = is_tripped(_key)
        if _tripped:
            logger.info(
                "WAKE_OR_INJECT blocked by circuit breaker: event %d will retry on cron "
                "after expires_at=%s (reason started by instance=%s)",
                triggering_event_id,
                _cb_info.get("expires_at"),
                _cb_info.get("tripped_by"),
            )
            return
    except Exception as exc:
        logger.debug("WAKE_OR_INJECT circuit breaker check failed (let through): %s", exc)

    # ── 执行权闸（004-lifecycle-single-executor 刀 1；归属参数化 2026-11-09）──
    # 非归属执行者进程（master / 触发模块 / 服务·子代理 worker 替 owner 落账
    # 的场景）emit 事件后到此为止：唤醒由**事件归属实例**的执行进程负责。
    # 本进程看不到执行者内部的唤醒线程/接续锚点，就地起 wake 只会制造双跑
    # 者（2026-11-02 session 错序事故根因）；跨进程的 RUNNING 僵尸判定同样
    # 失明，不做回滚——实例进程自己的巡队列 tick（evaluate_wake_alive，基
    # 于落盘 turn 心跳）与启动清理才是处置归属。事件本体始终在共享队列；
    # 敲门只是"尽快来看"的加速通知，丢了对账兜底（cron tick）。
    # 执行权按事件归属判定（2026-11-09 zhp 拍板"回归一般事件"）：服务/
    # 子代理 worker 只声明自己的归属，替 owner 落账的 report 天然走敲门，
    # set_wake_suppressed 特判随之退役。
    from domain.lifecycle.executor import is_wake_executor_for, knock_executor

    if not is_wake_executor_for(instance_id):
        knocked = knock_executor(instance_id)
        logger.info(
            "WAKE_OR_INJECT knock-only (non-executor): instance=%s event=%d "
            "knocked=%s — wake owned by instance process",
            instance_id, triggering_event_id, knocked,
        )
        # 抢占跨进程半边（2026-12-07）：执行权在实例进程，进程内注册表不可见
        # ——kind 在清单内也要落跨进程标记，实例进程的 _preempt_watch 0.2s
        # 轮询拾取即断流重拼。此前此分支提前 return，标记永不落（14:06 实证
        # 人叫在例行 wake 里排队等满在飞调用+标准档思考的根因）。
        try:
            _ev = _peek_single_event(triggering_event_id)
            if _ev:
                _preempt_fire_if_listed(
                    instance_id, str(_ev.get("kind") or ""),
                    int(_ev.get("event_id") or triggering_event_id),
                )
        except Exception:
            logger.debug("knock-branch preempt fire failed", exc_info=True)
        return

    try:
        # 1. 查 affair 状态
        from domain.lifecycle.affairs.runtime import get_affair
        from domain.orchestration.lifecycle_orchestration.bootstrap.runtime import _find_life_affair

        life_aid = _find_life_affair()
        if not life_aid:
            logger.debug("WAKE_OR_INJECT: no life affair — skip")
            return
        aff = get_affair(life_aid)
        if not aff:
            logger.debug("WAKE_OR_INJECT: no affair row — skip")
            return

        # 2. RUNNING → mid-session 注入内存池,不叫醒
        #    (check_before_send 会在模型下次工具调用时感知这些注入事件)
        if aff.status == "RUNNING":
            from domain.lifecycle.scheduler import _is_wake_in_progress

            if _is_wake_in_progress(instance_id):
                logger.info(
                    "WAKE_OR_INJECT midsession: instance=%s affair=%s event=%d "
                    "affair_status=RUNNING → injecting, NOT dispatching new wake",
                    instance_id, life_aid[:8], triggering_event_id,
                )
                _inject_to_running_session(triggering_event_id, instance_id)
                return

            # ── 僵尸 affair 自愈（2026-10-30/31 两次卡服的共同根因）──
            # 活的 agent 循环必然跑在唤醒线程里：_is_wake_in_progress 在整个
            # 唤醒期间为 True，且 finally 在 affair 状态落定**之后**才清锁——
            # 所以「RUNNING 却无活跃唤醒线程」= 唤醒线程已死而状态没回滚。
            # 此前这种 affair 会把后续所有事件吸进注入黑洞（实测吞了三天），
            # 600s 僵尸检测只在唤醒路径上、注入路径永远绕开它。处置：回滚
            # BLOCKED，让本轮事件继续走下面的正常唤醒分支。
            logger.warning(
                "WAKE_OR_INJECT zombie affair self-heal: instance=%s affair=%s "
                "event=%d RUNNING 但无活跃唤醒线程 → 回滚 BLOCKED，改走正常唤醒",
                instance_id, life_aid[:8], triggering_event_id,
            )
            try:
                from domain.lifecycle.scheduler import _rollback_to_blocked

                _rollback_to_blocked(life_aid, reason="zombie_affair_inject_guard")
            except Exception:
                logger.debug("zombie rollback failed", exc_info=True)
            # 不 return：落到分支 3/4 正常批量唤醒

        # 3. BLOCKED/PENDING 但已有 wake 在跑 → 不重复叫
        #    防止 wake→fast-path→emit→新 wake→...的死循环。
        from domain.lifecycle.scheduler import _is_wake_in_progress
        if _is_wake_in_progress(instance_id):
            logger.info(
                "WAKE_OR_INJECT skip: wake in progress for %s (event %d queued)",
                instance_id, triggering_event_id,
            )
            return

        # 4. BLOCKED → pop 所有 due 批量 wake(不只触发的那一条)
        events = pop_due_events(limit=20)
        if not events:
            # race: app INSERT 后这里 pop 不到(read 视图延迟)。靠 cron 兜底。
            logger.debug(
                "WAKE_OR_INJECT: pop returned 0 right after insert event %d — race?",
                triggering_event_id,
            )
            return
        # 风暴合批(2026-10-08 吴总项目群聊实测:26 事件 16 次唤醒,还把全队拖进
        # GLM 429):队列里只有触发这一条、且同 kind 在防抖窗口内刚消费过一醒
        # → 推后 window 秒让它攒同伴,窗口期内后续消息经 _apply_debounce 合并
        # 进来,下次一醒带走。首条消息(窗口内无已消费同类)仍即时唤醒;多条 due
        # 一起到则直接走多事件清单,无需延后。
        if len(events) == 1 and _storm_should_defer(events[0], instance_channel):
            _defer_storm_event(events[0], instance_id, life_aid)
            return
        reason = _choose_reason(events)
        logger.info(
            "WAKE_OR_INJECT dispatch: instance=%s reason=%s pending=%d event_ids=%s",
            instance_id, reason, len(events),
            [e.get("event_id") for e in events],
        )

        # 后台显式重设 ContextVar(对照 cron_lifecycle._bg_wake 的姿势):
        # threading.Thread 不会继承父线程的 ContextVar,必须显式 set。
        _captured_iid = instance_id
        _captured_aid = life_aid
        _captured_reason = reason
        _captured_events = events
        # force_new_session（/new）已整体退役（2026-12-10：实体 user_reset
        # 机制也删了，接续只看时间窗）——旧捕获/重放块已删（链路伪状态，跨事件即丢）。

        def _bg_wake() -> None:
            import os as _os
            _os.environ["DIGITAL_LIFE_INSTANCE_ID"] = _captured_iid
            try:
                from infrastructure.config import set_current_instance_id
                set_current_instance_id(_captured_iid)
            except Exception:
                pass
            try:
                set_instance_context(_captured_iid)
            except Exception:
                pass
            try:
                from domain.lifecycle.scheduler import wake_digital_life
                wake_digital_life(
                    _captured_aid, _captured_reason, "",
                    list(_captured_events),
                )
            except Exception as exc:
                logger.warning("WAKE_OR_INJECT background wake error: %s", exc)

        threading.Thread(target=_bg_wake, daemon=True).start()
    except Exception as exc:
        logger.warning("WAKE_OR_INJECT failed: %s", exc)


def _debounce_window_s(kind: str) -> int:
    """事件类型的防抖窗口秒数（解析与 _apply_debounce 一致），未注册/0 → 0。"""
    try:
        from .event_registry import resolve_event_config

        cfg = resolve_event_config(kind)
        window_range = cfg.get("debounce_window_s", (0, 0))
        if isinstance(window_range, int):
            return max(0, int(window_range))
        if isinstance(window_range, (list, tuple)) and len(window_range) >= 2:
            return max(0, int(window_range[0]), int(window_range[1]))
    except Exception:
        pass
    return 0


def _storm_should_defer(event: Dict, instance_channel: str) -> bool:
    """空闲派发前的风暴判断：同 kind 在防抖窗口内刚消费过一醒 → 该延后攒批。

    只读查询；任何异常一律按"不延后"处理（fail-open 退回即时唤醒）。
    """
    kind = event.get("kind", "")
    window = _debounce_window_s(kind)
    if window <= 0:
        return False
    try:
        from .event_registry import resolve_event_config

        if resolve_event_config(kind).get("storm_defer") is False:
            return False   # 只并队列里已有的，不延后（配置 storm_defer: false）
    except Exception:
        pass
    try:
        cutoff = (now_dt() - timedelta(seconds=window)).isoformat(timespec="seconds")
        with _conn() as conn:
            row = conn.execute(
                "SELECT MAX(consumed_at) AS last_consumed FROM events "
                "WHERE kind = ? AND consumed_at IS NOT NULL "
                "AND (channel LIKE ? OR channel IS NULL)",
                (kind, instance_channel + "%"),
            ).fetchone()
        last = row["last_consumed"] if row else None
        return bool(last) and str(last) >= cutoff
    except Exception as exc:
        logger.debug("storm defer check failed (dispatch immediately): %s", exc)
        return False


def _defer_storm_event(event: Dict, instance_id: str, life_aid: str) -> None:
    """风暴延后：fire_at 推到 now+window，并起 kick 定时器剪掉 cron 60s 的尾巴。

    后续同 kind 消息在窗口内 emit 时命中 _apply_debounce 合并进这条
    （unconsumed、fire_at 不滚动 → 延迟有上界），不再各自叫醒；
    kick 到点只读预检有 due 才真正起 wake（防 0 事件空转唤醒）。
    """
    import threading

    kind = event.get("kind", "")
    window = max(_debounce_window_s(kind), 5)
    fire_at = (now_dt() + timedelta(seconds=window)).isoformat(timespec="seconds")
    try:
        with _conn() as conn:
            conn.execute(
                "UPDATE events SET fire_at = ? WHERE event_id = ? AND consumed_at IS NULL",
                (fire_at, event.get("event_id")),
            )
    except Exception as exc:
        # 改 fire_at 失败就放弃延后：事件保持 due，cron 60s 内照常单醒兜底
        logger.warning("storm defer UPDATE failed for event %s: %s", event.get("event_id"), exc)
        return
    logger.info(
        "EMIT_STORM_DEFERRED kind=%s event_id=%s fire_at=%s window_s=%d "
        "—— 窗口期内同 kind 消息将合并，一次唤醒带走",
        kind, event.get("event_id"), fire_at, window,
    )

    def _kick() -> None:
        try:
            from infrastructure.config import set_current_instance_id

            set_current_instance_id(instance_id)
        except Exception:
            pass
        try:
            set_instance_context(instance_id)
        except Exception:
            pass
        try:
            if not pop_due_events(limit=1):
                return  # 已被其他路径消费/派发，无事可做
            from domain.lifecycle.scheduler import wake_digital_life

            wake_digital_life(life_aid, kind, "", pop_due_events(limit=20))
        except Exception as exc:
            logger.warning("storm kick wake error: %s", exc)

    timer = threading.Timer(window + 8, _kick)
    timer.daemon = True
    timer.start()


def _preempt_fire_if_listed(instance_id: str, kind: str, eid: int) -> None:
    """kind 在抢占清单内 → fire 取消事件（LLM 节点抢占，zhp 2026-11-16 定模型）。

    两处调用、单一来源（2026-12-07 抽公共）：①执行权进程的 RUNNING 注入路
    （进程内注册表收得到就 fire_cancel）；②master 的 knock-only 路（注册表
    不可见 → 落跨进程标记文件，执行进程的门铃/轮询拾取断流）。此前 fire 只
    活在①——master knock 分支提前 return，标记永不落，14:06 实证人叫在例行
    wake 里等满在飞调用+标准档思考。清单空（缺省）→ fire 无注册者，纯软注
    入行为不变。

    2026-12-21 zhp「门铃化」：跨进程落完标记补一记敲门（knock_executor），
    执行进程即时醒着去 stat 标记，不再干等 0.2s 轮询（发不通时轮询兜底照
    旧）；进程内等待方（工具让路的等待等）也经 fire_arrival 即时醒——与
    是否有在飞 LLM 调用无关（有人叫 + 工具在跑就该让路）。
    """
    try:
        from domain.lifecycle.response_policy import load_preempt_kinds
        from domain.lifecycle.session_events import (
            fire_arrival,
            fire_cancel,
            fire_cancel_cross_process,
        )

        if kind in load_preempt_kinds(instance_id):
            if fire_cancel(instance_id):
                logger.info(
                    "PREEMPT_FIRED kind=%s event=%d instance=%s",
                    kind, eid, instance_id,
                )
            else:
                # 本进程无注册者=执行权在实例进程（004 执行权闸）：注册表
                # 跨进程不可见，fire 在 master 永远 False（PREEMPT_FIRED
                # 全历史 0 次的断点）——落标记文件，再按一记门铃让执行进程
                # 即时醒（knock_executor 自身容错，失败退回轮询兜底）。
                if fire_cancel_cross_process(instance_id):
                    logger.info(
                        "PREEMPT_MARKED kind=%s event=%d instance=%s — 跨进程标记已落",
                        kind, eid, instance_id,
                    )
                try:
                    from domain.lifecycle.executor import knock_executor

                    knock_executor(instance_id)
                except Exception:
                    logger.debug("preempt knock failed", exc_info=True)
            # 进程内等待方（工具让路的等待等）即时醒——有人叫 + 工具在跑就该
            # 让路，哪怕此刻没有在飞 LLM 调用（无注册者分支同样要响铃）。
            fire_arrival(instance_id)
    except Exception:
        logger.debug("preempt fire failed", exc_info=True)


def _inject_to_running_session(event_id: int, instance_id: str) -> None:
    """RUNNING 中 emit 新事件 → mid-session 通知运行中的会话。

    设计原则（不区分 kind、完全统一）：

    RUNNING 中新事件到达时**不打断正在跑的 wake**，只把"有何新东西到了"
    这件事写到内存 ``signalled_events`` 池。所有事件类型走同一条路——

    - **不写 sessions.db**（不渲染 wake-prompt 模板，那是叫醒用的；也不是
      "user 消息"——它没有 user 角色）。
    - **不立即 consume**：DB events 队列里事件原样保留。
    - **不镜像到 runtime_log.turn**（前端 Transcript 的纳管由 agent 层
      ``wake_signal`` 写 audit_ctx 时一起做）。
    - **不做任何按 kind 分流的处理**。

    后处理交给模型自己——它在自己下一轮 LLM call 启动时主动扫内存池
    （``agent._inject_signalled_events``）。模型那一层**才**按事件类型决定渲染
    与消费策略：message/group_message 展示全文 + 同步消费；其它 kind 只展示
    ID+类型、由模型主动 ``sense_event_detail`` 决定查看。

    **rest 边界（所有 kind 一致）**：本函数不提前消费 DB 事件。即使模型在扫到
    内存池之前就 ``rest()`` 结束当前 wake，事件依然完整保留在 events 队列，cron
    下一轮 ``pop_due_events`` 自然取它、走正常 wake 流程——没有"消息丢失"风险。
    """
    try:
        from domain.lifecycle.event_registry import get_event_type

        ev = _peek_single_event(event_id)
        if not ev:
            logger.debug("mid-session inject: event %d not found, skip", event_id)
            return

        kind = ev.get("kind", "")
        eid = ev.get("event_id", event_id)
        ev_type = get_event_type(kind)
        payload = ev.get("payload", {}) if isinstance(ev.get("payload"), dict) else {}

        # 统一对所有 kind 走同一条路：仅 signal 到内存 signalled_events 池。
        # 不渲染、不写 DB、不消费 events 队列、不镜像 audit。
        summary = {
            "event_id": eid,
            "kind": kind,
            "display_name": ev_type.display_name if ev_type else kind,
            "description": ev_type.description if ev_type else "",
            "payload": payload,
        }
        try:
            from domain.lifecycle.session_events import signal_new_events
            signal_new_events([summary], instance_id=instance_id)
            logger.info(
                "WAKE_OR_INJECT mid-session signaled %s event %d to RUNNING %s "
                "(no early consume; awaits model next-turn pickup or cron fallback)",
                kind, eid, instance_id,
            )
        except Exception as exc:
            logger.debug("signal_new_events failed: %s", exc)

        # LLM 节点抢占（response_policy.preempt_kinds，zhp 2026-11-16 定模型）：
        # 注入是单事件 peek（天然单事件链路）；kind 在该 agent 配置清单内 →
        # fire 取消事件，在飞 LLM 调用被抛弃、下一轮 _chat 软注入拾取本事件
        # 重拼重请求。清单空（缺省）→ fire 无注册者，纯软注入行为不变。
        _preempt_fire_if_listed(instance_id, kind, eid)

        # 语音呼唤注入 RUNNING session 时，也要把 event_platform 切到 voice，
        # 否则 send_message 默认走飞书（用户的语音会被飞书文字回复）。
        # wake 启动路径在 scheduler._wake_digital_life_inner 里检测 reply_channel，
        # 但 inject 不走那条路——这里补上。
        #
        # 注意：必须同时写 ContextVar + 全局 _REPLY_CONTEXT mirror。
        # ContextVar 跨线程不可见（inject 在 emit 线程，LLM tool call 在 agent 线程），
        # 只有全局 dict 能跨线程传递。
        if payload.get("reply_channel") == "voice":
            try:
                from domain.lifecycle.runtime_context import set_current_event_platform
                set_current_event_platform("voice")
            except Exception:
                pass
            try:
                # 全局 mirror（跨线程可见，action_tools._get_runtime_channel_prefix 的 fallback）
                from interfaces.tools.action_tools import _REPLY_CONTEXT
                from infrastructure.config import get_app_instance_id
                _iid = get_app_instance_id() or instance_id
                _REPLY_CONTEXT.setdefault(_iid, {})["platform"] = "voice"
                logger.info("mid-session inject: event_platform=voice (reply_channel=voice, event %d)", eid)
            except Exception as exc:
                logger.debug("set event_platform=voice on inject failed: %s", exc)
    except Exception as exc:
        logger.warning("mid-session inject failed for event %d: %s", event_id, exc)


def _peek_single_event(event_id: int) -> dict | None:
    """只读取出一条事件（不 consume），供 mid-session 注入用。"""
    try:
        import sqlite3
        from infrastructure.config import get_runtime_state_db_path
        sdb_path = get_runtime_state_db_path()
        if not sdb_path.exists():
            return None
        conn = sqlite3.connect(str(sdb_path))
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT event_id, channel, payload, created_at, fire_at, kind, "
                "consumed_at, resurrect_count FROM events "
                "WHERE event_id = ? AND consumed_at IS NULL",
                (event_id,),
            ).fetchone()
            if not row:
                return None
            import json
            payload = {}
            try:
                payload = json.loads(row["payload"]) if row["payload"] else {}
            except Exception:
                payload = {}
            return {
                "event_id": row["event_id"],
                "channel": row["channel"],
                "payload": payload,
                "created_at": row["created_at"],
                "fire_at": row["fire_at"],
                "kind": row["kind"],
                "consumed_at": row["consumed_at"],
                "resurrect_count": row["resurrect_count"],
            }
        finally:
            conn.close()
    except Exception as exc:
        logger.debug("_peek_single_event failed for %d: %s", event_id, exc)
        return None


# lazy import for choose_reason — 避免模块加载时循环依赖
def _choose_reason(events: list[dict]) -> str:
    from domain.lifecycle.wakeup_policy import choose_reason
    return choose_reason(events)


def pop_due_events(limit: int = 50, fresh_only: bool = False, *,
                   quiet: bool = False) -> List[Dict]:
    """取出当前实例到期未消费的事件（只读不消费，用于 cron tick 和 sense 工具）。

    查询条件：consumed_at IS NULL AND (fire_at IS NULL OR fire_at <= now)
             AND channel LIKE 'instance:{uuid}%'
    按 event_id ASC 排序，确保先入先出。
    fresh_only=True：只取从未被 wake 展示过的事件（2026-11-06 注入改制——
    展示过仍未消费的进库存，由 list_unconsumed_backlog 注入，不再重复驱动唤醒）。
    quiet=True：不记 POP_DUE 那行日志——给高频的只读预判用（发送裁决在语音
    回复每一句出声前问一次，2026-12-12）。
    """
    channel_prefix = _get_instance_channel()
    events = _event_bus.pop_due_events(limit=limit, channel_prefix=channel_prefix,
                                       fresh_only=fresh_only)
    if not quiet:
        logger.info(
            "POP_DUE channel_prefix=%r limit=%d returned=%d kinds=%s",
            channel_prefix, limit, len(events),
            [e.get("kind") for e in events][:10],  # 只丢 kind 列表，前 10
        )
    return events


def mark_events_woken(event_ids: list) -> int:
    """批量标记「已被唤醒展示过」（2026-11-06 zhp 注入改制）。

    展示即触发：事件被渲染进 wake prompt 一次后 resurrect_count+1，从触发
    队列退出。未消费则转库存（每轮唤醒注入清单），不再重复驱动唤醒——
    根治「每分钟重复触发同一批历史事件」。
    """
    ids = [int(e.get("event_id")) for e in event_ids if isinstance(e, dict) and e.get("event_id")] \
        if event_ids and isinstance(event_ids[0], dict) else [int(i) for i in (event_ids or []) if i]
    if not ids:
        return 0
    n = _event_bus.mark_woken(ids, channel_prefix=_get_instance_channel())
    if n:
        logger.info("MARK_WOKEN %d event(s) → 库存（不再重复触发）", n)
    return n


def list_unconsumed_backlog(limit: int = 20) -> List[Dict]:
    """未消费库存清单：wake 过一次仍未消费的事件（注入块数据源）。"""
    channel_prefix = _get_instance_channel()
    return _event_bus.list_unconsumed_backlog(limit=limit, channel_prefix=channel_prefix)


def peek_unconsumed_event(event_id: int) -> Optional[Dict]:
    """只读取出一条未消费事件；None = 已消费 / 不存在。

    mid-session 信号池幽灵过滤用：内存池是"瞬时通知"不是账本，条目可能
    陈旧（前一会话已投递消费）。走 _event_bus 连接（与 emit/consume 同源），
    与 _peek_single_event 语义相同但路径解析不分叉。
    """
    return _event_bus.peek_unconsumed_event(event_id)


def list_recent_events(
    hours: float = 6.0,
    kinds: Optional[Set[str]] = None,
    include_consumed: bool = True,
    limit: int = 100,
) -> List[Dict]:
    """列出近期事件（含已消费），用于生命周期上下文和 sense 工具查询。

    按 created_at 时间窗口 + channel 前缀过滤，结果按 event_id DESC 排序。
    支持按 kinds 集合二次过滤（在 Python 侧进行）。
    """
    channel_prefix = _get_instance_channel()
    return _event_bus.list_recent_events(
        hours=hours,
        kinds=kinds,
        include_consumed=include_consumed,
        limit=limit,
        channel_prefix=channel_prefix,
    )


def consume_event(event_id: int, target_affair_id: Optional[str] = None, session_id: Optional[str] = None) -> None:
    """标记事件已消费——事件生命周期的终点。

    写入 consumed_at（当前时间）和 consumed_by_session_id（消费会话）。
    consumed_by_session_id 被 calendar() 用于按会话聚合展示过往活动记录。

    唯一的生产消费入口是 sense_event_detail 工具。session_id 优先使用显式传入值，
    否则从 ContextVar 读取（scheduler 在 session 创建时设置）。
    """
    from infrastructure.config import get_current_session_id

    sid = session_id or get_current_session_id() or None
    logger.info(
        "CONSUME event_id=%d target_affair=%r session_id=%r caller_stack_head=%s",
        event_id, target_affair_id, sid,
        # 拿一行 caller 上下文，方便辨认是 sense_event_detail / scheduler auto / eof cleanup
        # 哪条路径消费的。栈太深只取 3 帧。
        "; ".join(_caller_summary())[:160],
    )
    consumed_now = _event_bus.consume_event(
        event_id=event_id, target_affair_id=target_affair_id, session_id=sid
    )
    if not consumed_now:
        logger.info(
            "CONSUME_NOOP event_id=%d — already consumed, first-consume record kept "
            "(caller_stack_head=%s)",
            event_id, "; ".join(_caller_summary())[:160],
        )


def unconsume_events(event_ids: list[int]) -> int:
    """回退事件消费——将已消费事件恢复为未消费状态。

    用于 LLM 调用失败等异常场景：auto-consume 后 agent 报错，需要让事件
    在下一轮 tick 重新被 pop 出来。返回实际回退的数量。
    """
    channel_prefix = _get_instance_channel()
    n = _event_bus.unconsume_events(event_ids=event_ids, channel_prefix=channel_prefix)
    logger.info(
        "UNCONSUME channel_prefix=%r requested=%d actual=%d ids=%s",
        channel_prefix, len(event_ids), n, event_ids[:10],
    )
    return n


def backoff_minutes_for(event: dict, *, base: float = 2.0, cap: float = 60.0) -> float:
    """根据单个事件已有的失败次数算下次退避分钟数。

    事件自己记得被「复活」过几次（resurrect_count）。退避 = base * 2^n，
    n = resurrect_count（当前已有失败次数）。封顶 cap。

      首次失败（n=0）→ 2 min
      第二次（n=1）→ 4 min
      第三次（n=2）→ 8 min
      ...
      第八次及以后 → 60 min（封顶）

    纯函数，不碰数据库；调用方拿到值后再传给 delay_pending_events。
    """
    try:
        n = int(event.get("resurrect_count", 0) or 0)
    except Exception:
        n = 0
    return min(cap, base * (2 ** n))


def delay_pending_events(events: list[dict], *, base: float = 2.0, cap: float = 60.0) -> int:
    """事件消费失败后的「自我指数退避」——把这次 wake 抓出来的整批事件
    推迟到同一个未来时间点，再集体重试。

    设计依据（设计文档 5.5 / 22.1）：闹钟只管「到没到时间」，事件只管
    「有没有待处理」。failure recovery 不归属闹钟——闹钟只为真实的未来
    时间点服务（作息、回复等待、deadline、agent 主动 rest）。事件被消费
    失败时，自己学会推迟下次露面时间：
      - consumed_at 重置为 NULL（再次未消费）
      - fire_at 设为 now + backoff（推到未来）
      - resurrect_count 自增

    pop_due_events 的 SQL 守卫 `fire_at <= now` 会自动让这些事件在退避
    窗口内对 cron 不可见，从结构上杜绝「每分钟重复触发」。

    三层解耦（与用户对齐的最终语义）：
      - **触发层**：每个事件记自己的 resurrect_count（事件个体属性）
      - **呈现层**：数字生命睁眼时只关心「看到一件还是多件」，走
        单事件或多事件清单路径（设计文档 5.3），不感知退避状态
      - **失败处置层（本函数）**：同一批被这次 wake 抓出来的事件，
        如果失败 → 一起退避到本批里**最大的**那个下次唤醒时间
        （取这批里 resurrect_count 最大的事件应得的退避分钟数）

    同频而不是各自独立退避的原因：一次 wake 是一个"挤压队列"的处理尝试。
    失败了，整个队列一起退避到同一下次尝试点，下次它们仍然形成队列
    一起被单次会话消费；而不是被拆散、各自飘到不同的未来点。后者会
    退化成"一次只能做一件事"——违背"挤压队列一次性消费"的设计意图。

    Args:
        events: pending_events 列表（带 event_id 字段的 dict）
        base: 退避基数（分钟）。默认 2 → 2/4/8/16/32/60。
        cap: 单次退避上限（分钟）。默认 60。

    Returns:
        实际被推迟的事件数。
    """
    if not events:
        return 0
    # 同频到本批最大值：避免「同一次 wake 的事件下一次被拆到不同时间点」
    max_minutes = 0.0
    eids: list[int] = []
    for ev in events:
        eid = ev.get("event_id")
        if not eid:
            continue
        eids.append(int(eid))
        # 每个事件按自己的 resurrect_count 算应得分钟（保留独立计数语义），
        # 但实际施加的是这批的最大值，确保下次同步回来。
        minutes = backoff_minutes_for(ev, base=base, cap=cap)
        if minutes > max_minutes:
            max_minutes = minutes
    if not eids:
        return 0
    channel_prefix = _get_instance_channel()
    total = _event_bus.delay_pending_events(
        event_ids=eids, minutes=max_minutes, channel_prefix=channel_prefix,
    )
    if total:
        logger.info(
            "delay_pending_events: %d event(s) backed off together to +%d min "
            "(同步退避 = 整批下次一起回来形成队列)",
            total, int(max_minutes),
        )
    return total


def consume_events_by_kind(kind: str, session_id: Optional[str] = None) -> int:
    """按类型批量消费到期事件——一次性把同类型未消费事件全部标记已消费。

    常用于 session 结束时由 system 批量消费 system 类事件
    （routine/timer/initiative 等）。
    返回实际消费的事件数量。
    """
    from infrastructure.config import get_current_session_id

    sid = session_id or get_current_session_id() or None
    channel_prefix = _get_instance_channel()
    return _event_bus.consume_events_by_kind(kind=kind, channel_prefix=channel_prefix, session_id=sid)


def pop_events_by_kind(kind: str, limit: int = 10, session_id: Optional[str] = None) -> List[Dict]:
    """按类型取出并消费到期事件——先 SELECT 再 UPDATE consumed_at。

    与 consume_events_by_kind 的区别：pop 会返回事件内容（payload），
    consume 只批量标记不返回内容。用于需要拿到事件数据后再消费的场景。
    """
    from infrastructure.config import get_current_session_id

    sid = session_id or get_current_session_id() or None
    channel_prefix = _get_instance_channel()
    return _event_bus.pop_events_by_kind(kind=kind, limit=limit, channel_prefix=channel_prefix, session_id=sid)


def cancel_pending_events(
    kind: Optional[str] = None,
    payload_filter: Optional[Dict] = None,
) -> int:
    """Deprecated shim — SqliteEventBus.cancel_pending_events 的 facade 入口。

    向后兼容：历史调用方 / 测试从 ``domain.lifecycle.events`` 导入此名。
    生产已改走 alarms.cancel_alarm* 系列；保留这个 wrapper 维持公开 import 契约
    （见 events.py 模块顶部的 facade 设计：本模块包 ``_event_bus`` 实例并暴露方法）。
    """
    channel_prefix = _get_instance_channel()
    return _event_bus.cancel_pending_events(
        kind=kind, payload_filter=payload_filter, channel_prefix=channel_prefix,
    )


def _row_to_dict(row):
    """向后兼容的 SQLite Row → dict 转换，委托 SqliteEventBus.row_to_dict。"""
    return _event_bus.row_to_dict(row)


__all__ = [
    "set_instance_context",
    "reset_instance_context",
    "emit_event",
    "pop_due_events",
    "list_recent_events",
    "consume_event",
    "consume_events_by_kind",
    "pop_events_by_kind",
]
