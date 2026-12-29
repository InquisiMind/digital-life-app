"""Minimal project-owned agent loop with OpenAI-compatible tool calling."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import os
import re
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Mapping

import httpx
import hashlib

from infrastructure.ai import llm_transport
from infrastructure.ai.llm_call_guard import PreemptGuard, shutdown_inflight_sockets


def _force_close_client(client: "httpx.Client") -> None:
    """墙钟看门狗回调：预算耗尽时从旁路线程强制断开在飞请求（最后一道出口）。

    httpcore 的 pool.close() 只回收空闲连接、跳过 active 连接——挂死中的
    请求恰恰是 active，光 close 打不断它。所以先掐连接（裸 socket shutdown，
    blocked recv 立即抛错；做法与「够不着」的含义见
    ``llm_call_guard.shutdown_inflight_sockets``），再 client.close() 连池
    一起收——预算都耗光了，这条调用不再需要找得回来。
    回调必须幂等吞异常——与请求完成存在竞窗（后到打在已退出 client 上是
    no-op），绝不能让回调异常逃进 Timer 线程。
    """
    shutdown_inflight_sockets(client)
    try:
        client.close()
    except Exception:
        pass

# ── 联想注入(统一召回)参数 V3 (2026-12-09 zhp 拍板"删名次分闸、上限 top3") ──
# 设计: 推荐≠检索, 噪音是唯一成本 → 准入 + 同文去重 + 醒段级冷却 + 归因标识
# 准入在哪: 每条路自己的绝对线——向量余弦 per-source 0.50~0.60(vector.py
# _ALL_SOURCES threshold)/词法被动 BM25≥3(facade _LEXICAL_PASSIVE_MIN_SCORE);
# facade 0.10 地板只截输出不判相关。agent 层不再设第三道线。
# 为什么删名次分闸(V2 的 0.15/更早的 0.18): final_score 主体是 RRF 名次分
# (排第几, 非多相关)——拿它设绝对线是尺子错配, 数值全靠试; 相对门槛(≥最高分
# ×0.7)又恒有准入, 均被 zhp 否。线上实锤: 网易云总账 0.163 被杀("该召回而
# 没召回")。信号路径基准(37题, 零401): route_only/abs0.18/abs0.15 hit@6 全
# 24.3%——谁也挤不掉谁; 0.18 唯一好处 hit@1 +1 题; route_only 零误抓零挤掉,
# 代价每轮注入 1.78→3.95 条 → 上限收到 top3(zhp 同日拍板"太多了"); 量的
# 长效控制靠跨会话去重+时效(zhp 决策项, 待做), 不用准入闸管。
_PASSIVE_TOP_N = 3                # 单次注入条数上限(6→3, 2026-12-09)
_RECALL_COOLDOWN_MSGS = 2         # 距上次注入至少间隔的消息条数(纯节流)

# 逐句提交（B5b，2026-12-07）：语音回复的 send_message text 边生成边按句
# 提交合成（经 master 合成路，豆包流式逐句点亮）。_EARLY_SPEAK_CHAR_CAP
# 与 _send_voice_local 尾部长文守卫的 800 字同源——这里封的是「已提交」
# 累计，长文守卫封的是「剩余尾巴」，两层各守一段，规则不搬家。
_EARLY_SPEAK_CHAR_CAP = 800

# 工作类工具（voice_cut 裸退判定用）：动过其中之一说明本唤醒在干活而非
# 纯对话，被连续语音打断收尾时值得留有界续跑（_schedule_interrupted_resume）。
# send_message/entity_recall/skill_view 等对话与检索动作不算。
_TASK_WORK_TOOLS = frozenset({
    "terminal", "execute_code", "write_file", "process",
    "todo", "todo_note", "todo_plan", "task_note",
})


def _refiner_enabled() -> bool:
    """后台联想小进程开关（DL_RECALL_REFINER=1）；默认关=零行为。"""
    try:
        from domain.memory.memory.recall.unified.refiner import refiner_enabled
        return refiner_enabled()
    except Exception:
        return False


def _early_speak_enabled() -> bool:
    """逐句提交开关：缺省开（B5a 已真机验过合成路），DL_TTS_EARLY_SPEAK=0
    回退到「dispatch 时整段发声」的 11-10 收口行为（开关带退役线，soak 后删）。"""
    return os.getenv("DL_TTS_EARLY_SPEAK", "1") != "0"


def _passive_recall_allowed(text: str, entities: list[str]) -> bool:
    """被动联想的放行判定：已知实体命中，或本地词法有证据，才值得花一次向量往返。

    旧闸是「抽不到已知实体 → 整体放弃」——回归集 128 题里 46 道有答案的题死在这道
    门上：话题性问题（"周报改成几点发"）天然不含任何已注册实体名。现在抽不到实体时
    做一次 FTS5 词法预检（本地、毫秒级、零成本）：消息与记忆库有任何词汇交集就放行
    全量检索（2026-11-30 实测：被挡的 46 题里 43 题可被放行，其中 31 题词法 top5 直接
    含金标）；纯闲聊等无词汇交集的轮次保持零成本跳过。
    """
    if entities:
        return True
    from domain.memory.memory.recall.unified.fts import fts_search
    return bool(fts_search(text, limit=5))

from domain.wake_envelope import INJECT_HEAD_PREFIX, INJECT_HEAD_TAG, NOW_LINE_PREFIX, SPOKEN_TIME_PREFIX
from infrastructure.ai import tool_jobs as _tool_jobs
from infrastructure.ai.toolcall_adapters import normalize_inbound_tool_calls
from infrastructure.ai.tool_compaction import (
    TOOL_CALLS_COMPACT_WHITELIST,
    is_real_tool_call,
    render_tool_call_args_pointer,
    render_tool_pointer,
    resolve_depths,
)
from infrastructure.config import get_runtime_home
from interfaces.tools.registry import registry

logger = logging.getLogger(__name__)

# 工具上下文压缩的三层常量/指针渲染已迁到 infrastructure.ai.tool_compaction
# （2026-12-10：经历流 T0 预算要和执行侧用同一把尺子量压缩后形态）。
# 本文件只保留实例方法薄壳，避免行为分叉。

# 等工具结果时的巡视间隔（秒，spec 008）：每轮看一次结果到没到、「有人叫」没。
# 工具一返回立刻醒（事件唤醒），这个间隔只决定「有人叫」被看到的粗细。
TOOL_YIELD_POLL_S = 0.2


class ChatCancelled(Exception):
    """LLM 节点抢占：preempt_kinds 内的新事件到达，在飞调用被放弃重拼。

    通用响应策略（response_policy.preempt_kinds，zhp 2026-11-16 定模型）：
    会话循环两阶段按新事件到达施策——tool 节点=有人叫时宽限内没完就让路，
    事件到时工具已跑过 no_grace_after_s 的不再宽限（spec 008 工具节点抢占，
    见 AIAgent._run_tool；此前是拼接等待）；LLM 节点=抛弃在飞调用、重拼事件、
    重新请求（业界 Realtime 的 cancel→re-request）。等待与看护都挂到达门铃
    （2026-12-21 zhp「门铃化」：到达即醒，轮询只作丢铃兜底）。半成品不落库：
    循环 catch 后 continue，下一轮 _chat 的软注入自动拾取新事件。不暴力
    kill HTTP——future 线程自然跑完、结果弃用。
    """


# ── dump 后台写（2026-12-23 zhp「都留，改后台写」）────────────────────────
# 每次调模型前要落两份完整 JSON（字面输入 + 真实 payload，各约 200KB）。
# 这两份是事后溯因用的，**请求本身一秒都不该等它**——以前同步写，20 万字符的
# json.dumps(indent=2) + 目录 glob 清理都压在关键路径上。现在只算路径、
# 立刻返回，序列化和写盘交给一个常驻后台线程（串行，保序，出错只记 debug）。
_DUMP_Q: "queue.Queue[tuple]" = __import__("queue").Queue(maxsize=256)
_DUMP_WRITER: list = [None]          # [Thread]，懒起
_DUMP_WRITER_LOCK = threading.Lock()


# dump 里的内联二进制只留引用（2026-12-24 zhp「图片不应该占空间」）。图在
# payload 里是 base64 正文，一张全分辨率截图的数据 URL 一百多万字符；真机实测
# llm_payload_dumps 200MB 里 55MB（27%）是这坨 base64。dump 是事后溯因用的，
# 没有谁从 dump 里取图看（查看器只展示树），真图在附件账本里——所以写盘前把
# 字节换成一行引用：原字节数 + 原字节 sha256（可直接对 attachments 账本的
# sha256 列）。发给模型的 payload 一个字节不动。
_DATA_URL_RE = re.compile(r"^data:([A-Za-z0-9.+-]+/[A-Za-z0-9.+-]+);base64,(.+)$", re.S)


def _inline_bytes_ref(b64: str) -> str:
    """base64 正文 → 一行引用（原字节数 + 原字节 sha256）；解不开就只报字符数。"""
    import base64 as _b64

    try:
        raw = _b64.b64decode(b64, validate=False)
        digest = hashlib.sha256(raw).hexdigest()
    except Exception:
        return f"[omitted {len(b64)} base64 chars]"
    return f"[omitted {len(raw)} bytes sha256={digest}]"


def _strip_inline_bytes(obj: Any) -> Any:
    """把内联 base64（OpenAI 式 data URL / anthropic 式 base64 source）换成引用。

    只复制「有改动的那条路径」上的容器，其余原样引用；一处都没有就返回原对象。
    遍历先取快照（list(...)）：这是在后台线程里走主线程还在用的对象，主线程
    这会儿可能正往某条消息里删键，直接迭代会炸。
    """
    if isinstance(obj, dict):
        items = list(obj.items())
        is_b64_source = obj.get("type") == "base64"
        media = str(obj.get("media_type") or "")
        changed = False
        out: dict[Any, Any] = {}
        for k, v in items:
            if isinstance(v, str) and v.startswith("data:"):
                m = _DATA_URL_RE.match(v)
                if m and not m.group(2).startswith("[omitted"):   # 已是引用→幂等
                    v = f"data:{m.group(1)};base64,{_inline_bytes_ref(m.group(2))}"
                    changed = True
            elif (is_b64_source and k == "data" and isinstance(v, str)
                  and media.startswith("image/") and not v.startswith("[omitted")):
                v = _inline_bytes_ref(v)
                changed = True
            else:
                nv = _strip_inline_bytes(v)
                changed = changed or nv is not v
                v = nv
            out[k] = v
        return out if changed else obj
    if isinstance(obj, list):
        out_l: list[Any] = []
        changed = False
        for v in list(obj):
            nv = _strip_inline_bytes(v)
            changed = changed or nv is not v
            out_l.append(nv)
        return out_l if changed else obj
    return obj


def _dump_writer_loop() -> None:
    while True:
        job = _DUMP_Q.get()
        try:
            if job is None:
                return
            path, obj, prune_dir, max_age_s, max_mb = job
            try:
                path.write_text(
                    json.dumps(_strip_inline_bytes(obj), ensure_ascii=False,
                               indent=2, default=str),
                    encoding="utf-8",
                )
            except Exception:
                logger.debug("dump write failed: %s", path.name, exc_info=True)
            if prune_dir is not None:
                # 清理也在后台做（glob + stat 全目录），绝不在关键路径上
                prune_dump_dir(prune_dir, max_age_s=max_age_s, max_mb=max_mb)
        except Exception:
            logger.debug("dump writer job failed", exc_info=True)
        finally:
            try:
                _DUMP_Q.task_done()
            except Exception:
                pass


def _submit_dump(path, obj, *, prune_dir=None, max_age_s=None, max_mb=200) -> bool:
    """把一份 dump 丢给后台线程写；队列满（异常暴量）就丢掉这一份并记一行。"""
    try:
        with _DUMP_WRITER_LOCK:
            th = _DUMP_WRITER[0]
            if th is None or not th.is_alive():
                th = threading.Thread(target=_dump_writer_loop,
                                      name="llm-dump-writer", daemon=True)
                _DUMP_WRITER[0] = th
                th.start()
        _DUMP_Q.put_nowait((path, obj, prune_dir, max_age_s, max_mb))
        return True
    except Exception:
        logger.debug("dump queue full/closed — this dump skipped", exc_info=True)
        return False


def _flush_dumps(timeout_s: float = 5.0) -> None:
    """等后台把已排的 dump 写完（测试与退出时用；请求路径永不调）。"""
    try:
        deadline = time.time() + timeout_s
        while not _DUMP_Q.empty() and time.time() < deadline:
            time.sleep(0.02)
    except Exception:
        pass


# ── slow_ctx 审计双写后台化（2026-12-23 zhp「组装 0.5 秒以内都不可接受」）──
# 唤醒装历史时，每个 sys 块要往审计库（runtime_log.db 的 injection 表，真机
# 4.4 万行）写一行 slow_ctx，**每行一次 DELETE（同 wake 同块先清旧）+ INSERT +
# commit**。审计是旁路账本：模型读不到、唤醒不等它。倒序排队写（保持原来的
# 旧→新行号顺序，只换执行线程），写失败只记 debug。
_AUDIT_Q: "queue.Queue[tuple]" = __import__("queue").Queue(maxsize=64)
_AUDIT_WRITER: list = [None]
_AUDIT_LOCK = threading.Lock()


def _audit_writer_loop() -> None:
    while True:
        job = _AUDIT_Q.get()
        try:
            if job is None:
                return
            audit_ctx, sys_tool, content, before_call = job
            try:
                # 与 WakeContext.slow_ctx 等价，但「写在前第几次调用」用提交时刻
                # 的快照：后台线程晚跑时 llm_call_seq 可能已经推进，不能现读。
                audit_ctx.audit.inject(
                    wake_id=audit_ctx.wake_id,
                    wake_seq=audit_ctx.wake_seq,
                    sys_tool=sys_tool,
                    content=content,
                    scope_id="*",
                    injected_before_call=before_call,
                    session_id=audit_ctx.session_id,
                )
            except Exception:
                logger.debug("audit slow_ctx write failed (%s)", sys_tool, exc_info=True)
        except Exception:
            logger.debug("audit writer job failed", exc_info=True)
        finally:
            try:
                _AUDIT_Q.task_done()
            except Exception:
                pass


def _spawn_audit_slow_ctx(audit_ctx, items: list[tuple[str, str]]) -> None:
    """把一批 slow_ctx 双写丢给后台（顺序与同步版一致；队列满就同步补写）。"""
    try:
        before_call = int(getattr(audit_ctx, "llm_call_seq", 0) or 0)
        with _AUDIT_LOCK:
            th = _AUDIT_WRITER[0]
            if th is None or not th.is_alive():
                th = threading.Thread(target=_audit_writer_loop,
                                      name="audit-injection-writer", daemon=True)
                _AUDIT_WRITER[0] = th
                th.start()
        for sys_tool, content in items:
            try:
                _AUDIT_Q.put_nowait((audit_ctx, sys_tool, content, before_call))
            except Exception:
                try:
                    audit_ctx.slow_ctx(sys_tool, content)
                except Exception:
                    logger.debug("audit slow_ctx fallback write failed", exc_info=True)
    except Exception:
        logger.debug("audit writer spawn failed", exc_info=True)


# ── session JSON 镜像后台写（2026-12-23 zhp「0.5 秒以内都不可接受」）──────
# 前端「原始会话」页读的是这份 JSON（/sessions/{id}/raw 直接 FileResponse，
# /full 读它再归一化）。以前**每轮**同步整份重写：从库拉全量消息（真机
# 5809 条的 session 实测 31ms）+ json.dumps(indent=2) 16ms + 写盘 4ms ≈ 50ms
# 压在唤醒关键路径上——而模型一个字都不读它。现在提交即返回（只记下这次
# 要写哪个 session、用哪个库、内存兜底稿），序列化和写盘交给常驻线程；
# 同一份文件合并排队只写最新一版，tmp + rename 原子落盘（读侧看不到半截）。
_SLOG_PENDING: "dict[str, dict]" = {}
_SLOG_LOCK = threading.Lock()
_SLOG_CV = threading.Condition(_SLOG_LOCK)
_SLOG_THREAD: list = [None]
_SLOG_ACTIVE = [""]      # 正在写的那个 key（空=闲）；flush 等它清空
_SLOG_MAX_PENDING = 64


def _write_session_log_sync(path, session_db, session_id: str,
                            fallback: list[dict[str, Any]]) -> None:
    """会话 JSON 的同步实现（后台线程调；单一真实源是 DB）。

    每次先从 DB 重新拉本 session 的所有 messages（按时间顺序）再写 JSON：
    DB 的 replace_sys_tool_messages DELETE 才能正确反映到 JSON（不会出现
    DELETE 后 JSON 还残留旧条目）。DB 读不到时退回提交时的内存稿。
    """
    payload: list[dict[str, Any]] = []
    if session_db is not None and session_id:
        try:
            rows = session_db.get_messages(session_id, restore_segment=False)
            for r in rows:
                role = r.get("role") or "user"
                m: dict[str, Any] = {"role": role}
                if r.get("content") is not None:
                    m["content"] = r["content"]
                if r.get("tool_name"):
                    m["name"] = r["tool_name"]
                if r.get("tool_calls"):
                    tc = r["tool_calls"]
                    if isinstance(tc, str):
                        try:
                            tc = json.loads(tc)
                        except Exception:
                            tc = []
                    m["tool_calls"] = tc
                if r.get("tool_call_id"):
                    m["tool_call_id"] = r["tool_call_id"]
                # 镜像 reasoning(GLM reasoning_content)到 session JSON,
                # 让前端会话视图能渲染模型"内心独白"、人审时看清思路连续性。
                if r.get("reasoning"):
                    m["reasoning"] = r["reasoning"]
                m["timestamp"] = r.get("timestamp")
                payload.append(m)
        except Exception:
            payload = []
    body = payload or fallback
    text = json.dumps({"messages": body}, ensure_ascii=False, indent=2, default=str)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    tmp = path.with_name(f"{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _slog_writer_loop() -> None:
    while True:
        with _SLOG_CV:
            while not _SLOG_PENDING:
                _SLOG_CV.wait()
            key, job = next(iter(_SLOG_PENDING.items()))
            del _SLOG_PENDING[key]
            _SLOG_ACTIVE[0] = key
            _SLOG_CV.notify_all()
        try:
            _write_session_log_sync(job["path"], job["session_db"],
                                    job["session_id"], job["fallback"])
        except Exception:
            logger.debug("session log write failed: %s", key, exc_info=True)
        finally:
            with _SLOG_CV:
                _SLOG_ACTIVE[0] = ""
                _SLOG_CV.notify_all()


def _submit_session_log(path, *, session_db, session_id: str,
                        fallback: list[dict[str, Any]]) -> bool:
    """排一份会话 JSON 重写（同一文件只留最新一版）；永不阻塞、永不抛。"""
    try:
        key = str(path)
        with _SLOG_CV:
            if key not in _SLOG_PENDING and len(_SLOG_PENDING) >= _SLOG_MAX_PENDING:
                _SLOG_PENDING.pop(next(iter(_SLOG_PENDING)), None)
            _SLOG_PENDING[key] = {"path": path, "session_db": session_db,
                                  "session_id": session_id, "fallback": fallback}
            th = _SLOG_THREAD[0]
            if th is None or not th.is_alive():
                th = threading.Thread(target=_slog_writer_loop,
                                      name="session-log-writer", daemon=True)
                _SLOG_THREAD[0] = th
                th.start()
            _SLOG_CV.notify_all()
        return True
    except Exception:
        logger.debug("session log submit failed", exc_info=True)
        return False


def _flush_session_logs(timeout_s: float = 5.0) -> None:
    """等后台把已排的会话 JSON 写完（测试与退出时用；请求路径永不调）。"""
    try:
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            with _SLOG_CV:
                if not _SLOG_PENDING and not _SLOG_ACTIVE[0]:
                    return
            time.sleep(0.02)
    except Exception:
        pass


def prune_dump_dir(
    dump_dir: "Path", *, max_age_s: float | None, max_mb: int = 200
) -> int:
    """LLM dump 目录双维度清理（时间 + 体量），返回删除文件数。

    时间维度（max_age_s）覆盖「出问题后再回看」的常态窗口；体量维度
    （max_mb，2026-11-16 实案补）挡「短时间暴量写入」——生产语音会话
    2671 次循环唤醒当天写 1.5GB+，时间窗未到磁盘先满（30G 盘 100% →
    SQLite disk I/O error → 生产 500）。体量超限按 mtime 从最旧删起，
    保住最近的诊断窗口。单一实现两处共用：写入时懒治理（AIAgent 薄壳）
    + 每日清扫守护（scheduler.dump_gc——懒治理对停活动实例永不触发，
    需兜底）。GC 失败绝不影响 LLM call（诊断工具，非核心路径）。
    """
    import time as _t
    from pathlib import Path as _P

    removed = 0
    try:
        threshold = (_t.time() - max_age_s) if max_age_s is not None else None
        files: list[tuple[float, int, Path]] = []
        total = 0
        for p in _P(dump_dir).glob("*.json"):
            try:
                st = p.stat()
            except OSError:
                continue
            if threshold is not None and st.st_mtime < threshold:
                try:
                    p.unlink()
                    removed += 1
                except OSError:
                    pass
                continue
            files.append((st.st_mtime, st.st_size, p))
            total += st.st_size
        limit = max_mb * 1024 * 1024
        for _mtime, size, p in sorted(files):
            if total <= limit:
                break
            try:
                p.unlink()
                total -= size
                removed += 1
            except OSError:
                continue
    except Exception:
        pass
    return removed


def _merge_turn_hits(
    turn_queries: list[tuple[str, float]], per_turn_hits: list[list[dict]],
) -> dict[int, dict]:
    """各轮的命中按权重合成一张表：chunk_id → 最好的一条（带 ``_weighted``）。

    近期轮权重更高（1.0 / 0.7 / 0.5，上一轮的思考 0.8）；同一条记忆被多轮命中时
    取加权分最高的一轮，分数相同保留先出现的（即更近的那一轮）。

    并发与串行逐条一致（2026-11-30 起检索不改任何状态：此前每次检索会给被召回的
    条目加激活度、再按激活度乘可见性系数，串行时后一轮受前一轮刚更新的状态影响；
    真实记忆库快照上实测 3 条、4 条两组查询，id / 分值 / 来源路全部相同）。
    """
    merged: dict[int, dict] = {}
    for (_turn_text, turn_weight), turn_hits in zip(turn_queries, per_turn_hits):
        for h in turn_hits:
            cid = h.get("chunk_id", -1)
            weighted_score = h.get("final_score", 0) * turn_weight
            if cid not in merged or weighted_score > merged[cid].get("_weighted", 0):
                h["_weighted"] = weighted_score
                merged[cid] = h
    return merged


@dataclass
class AIAgent:
    model: str = ""
    api_key: str | None = None
    base_url: str | None = None
    provider: str | None = None
    api_mode: str = "chat_completions"
    max_iterations: int = 90
    reasoning_config: Mapping[str, Any] | None = None
    # 首轮降档（2026-10-28 网页语音会话起；2026-11-29 扩到所有事件）：scheduler
    # 传 "quick"——本 wake 的**第一次**调用用该档（速答），之后的调用回到人的
    # 基本档（继续干活可以思考）。空串 = 无覆盖。
    first_call_depth: str = ""
    quiet_mode: bool = True
    platform: str = "l4"
    session_id: str = ""
    session_db: Any = None
    audit_ctx: Any = None  # WakeContext | None — dual-write sink for the new audit DB
    # 实例 ID（账号级熔断 trip 时记录是谁触发的；不参与推理）。
    instance_id: str = ""
    # 本 session 累计 token 用量（写回 sessions 表）。
    # 每次 _chat() 返回后由 _record_token_usage() 累加。
    session_input_tokens: int = 0
    session_output_tokens: int = 0
    enabled_toolsets: list[str] | tuple[str, ...] | None = None
    # 实例级工具白名单（apps/<iid>/config/app.yaml → tools.whitelist）。
    # AND 叠加在 enabled_toolsets 之上：只有白名单里的 toolset/工具名才暴露。
    # LLM 节点抢占清单（response_policy.preempt_kinds）：kind 在清单内的新
    # 事件到达且本 agent 在 LLM 调用中 → 取消在飞调用重拼重请求。仅单事件
    # 链路传入非空（scheduler 控制态）；缺省空 = 纯软注入，行为与旧版等价。
    # 条件暴露工具（rest preview 等躯体机制）不受此限——那是机制不是业务能力。
    tool_whitelist: list[str] | tuple[str, ...] | None = None
    preempt_kinds: list[str] | tuple[str, ...] | None = None
    skip_memory: bool = True
    logs_dir: Path = field(default_factory=lambda: get_runtime_home() / "sessions")
    # 工具让路策略（spec 008；response_policy.tool_yield + preempt_kinds）：
    # 等工具期间有人叫 → 宽限内没完就转后台先回应，结局走 tool_result 事件。
    # None = 不让路（裸实例、未配置都走原路径）；scheduler 构造时传入，
    # 清单为空 / 开关关闭时策略自身 active 为假，同样走原路径。
    tool_yield_policy: Any = None

    def __post_init__(self) -> None:
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        # first_call_depth 的待用标记（_chat 消费一次后清空）
        self._first_call_depth_pending = (self.first_call_depth or "").strip()
        # 视觉跟随预取器（2026-12-23）：一个 agent=一个 wake 一份，懒建；
        # 唤醒收尾 close() 掉，别让残枪起下一枪。
        self._follow_pf = None
        # LLM 节点抢占（response_policy.preempt_kinds）：配置了清单才注册
        # 取消事件——fire 方（软注入触发/worker 监听线程）据此通知在飞调用
        # 取消重拼。weakref.finalize 注销：校验"是本人注册的才移除"，晚于
        # 新 wake 注册时无害。
        self._cancel_event = None
        self._preempt_streak = 0
        # 语音打断收声计数（2026-12-23）：被掐后重拼，连续超限就这一轮让出
        self._voice_cut_streak = 0
        self._preempt_disabled = False
        # 工具让路计数（spec 008 FR-010）：一轮行动 = 一个 AIAgent，天然每轮归零；
        # 超过策略上限本轮剩余部分不再让路（防拉扯）。
        self._tool_yield_streak = 0
        _kinds = [k for k in (self.preempt_kinds or []) if str(k).strip()]
        if _kinds and self.instance_id:
            try:
                import threading as _threading
                import weakref as _weakref

                from domain.lifecycle.session_events import (
                    register_cancel_event,
                    unregister_cancel_event,
                )

                self._cancel_event = _threading.Event()
                register_cancel_event(self.instance_id, self._cancel_event)
                _weakref.finalize(
                    self, unregister_cancel_event, self.instance_id, self._cancel_event
                )
            except Exception:
                self._cancel_event = None
        self.session_log_file = self.logs_dir / f"{self.session_id or 'session'}.json"
        # 字面 LLM input dump 目录：每次调 _chat 之前的 _messages_for_call
        # 必须达 "字面相等"。前端展示 / sessions JSON 都可能跟实际不一致
        # （chat_id 展开成群名、reasoning 注入、compact 等），这套 dump
        # 是唯一 ground truth。
        # 文件名 <session_id>__call_<n>.json，每 wake 的每次 LLM call 一份。
        self._dumps_dir = self.logs_dir.parent / "sessions_dumps"
        self._dumps_dir.mkdir(parents=True, exist_ok=True)
        self._call_seq = 0
        # 本 wake prompt 字面文本（⑤图片直传定位用；run_conversation 写入，
        # 非唤醒路径的裸 _chat 调用保持空 = 永不转换）
        self._wake_prompt_text = ""
        self._ensure_tools_loaded()
        # LLM provider（模型知识唯一家园）：按 model 名 resolve，
        # 负责出站 reasoning 提取 + 入站 reasoning 拼接格式。agent.py 只调 provider。
        from infrastructure.ai.providers import resolve_provider
        self._provider = resolve_provider(self.model)
        # 协议族（2026-11-07 zhp：供应商是一类不是一家）：wire 格式
        # （URL/头/请求/响应/SSE）按 api_mode 选——chat_completions（OpenAI
        # 兼容一大类）| anthropic_messages。家族（provider）管协议内行为差异，
        # 协议层管 wire 翻译，两层正交。
        from infrastructure.ai.protocols import get_protocol
        self._protocol = get_protocol(self.api_mode)
        if self._protocol.name == "anthropic":
            # 协议定家族：anthropic wire 下固定 Claude 家族（thinking 档位映射
            # 与 wire 强耦合——OpenAI 形 reasoning_effort 对 Claude 无意义）
            from infrastructure.ai.providers import ClaudeProvider
            self._provider = ClaudeProvider()
        if self.session_db and self.session_id:
            self.session_db.create_session(
                self.session_id,
                source=self.platform,
                model=self.model,
                model_config={"provider": self.provider, "base_url": self.base_url, "api_mode": self.api_mode},
            )
        # Mid-session entity recall tracking
        self._last_scanned_msg_count: int = 0
        self._injected_entities: set[str] = set()
        # 预查的实体列表——由 tool dispatch 并行预查阶段产出，_inject_entity_recall 复用
        self._prefetched_entities: list[str] | None = None
        self._injected_memory_ids: set[str] = set()
        # 被动联想向量道的后台产物（2026-12-10 zhp 契约：同步召回零点几秒、
        # 带 LLM/网络的异步）。后台线程算好挂这里，下一轮 _inject_entity_recall
        # 头部消费并入主注入。崩溃丢失可接受（联想宁缺毋滥）。
        self._pending_semantic_recall: list[dict] | None = None
        self._semantic_recall_inflight: bool = False
        # Track recall injection message indices so we only keep the LAST round
        self._recall_injection_indices: list[int] = []
        # Mid-session event injection tracking
        self._injected_signal_event_ids: set[int] = set()
        self._injected_backlog_event_ids: set[int] = set()   # mid-session 库存提醒防重
        # 通行证池：wake 级授予每轮清零（AIAgent 每 wake/每请求新建；rest
        # preview 的授予随本轮结束自然作废，防跨轮残留）
        try:
            from domain import tool_visibility as _tv
            from infrastructure.config import get_app_instance_id as _gid

            _tv.clear_wake(_gid() or self.instance_id or "")
        except Exception:
            pass
        # 注意力分层状态（2026-12-01 任务5）：usage 缓存首轮读一次；索引块
        # 同醒只注入一次（agent 每 wake 新建，旗标天然复位=每醒重算去重）。
        self._tool_usage_cache: dict[str, list[str]] | None = None
        self._tool_index_shown: bool = False
        self._payload_index: set[str] = set()
        # Counter for synthetic tool_call IDs (system context injection)
        self._sys_tool_counter: int = 0
        # 模型在本 session 没 pending 事件仍不调任何工具(空转) 的次数。
        # Audit dual-write bookkeeping (populated when audit_ctx attached)
        self._audit_pending_tool_count: int = 0
        self._audit_assistant_had_calls: bool = False
        # 最近若干轮 reasoning 历史（同 wake 多 LLM call 间跨轮延续思路）。最多保留 12 条
        # （capacity 比注入的默认 10 轮大一点，给 segment narr 叙事等额外用途留余量）。
        # ← 已废弃：reasoning_content 现在直接在 assistant msg dict 里保留，
        #   _strip_old_reasoning 按轮次摘除超出 max_rounds 的。不再需要这个 list。
        # self._reasoning_history: list[str] = []

    def run_conversation(
        self,
        prompt: str,
        *,
        system_message: str | None = None,
        conversation_history: list[dict[str, Any]] | None = None,
        task_id: str | None = None,
        is_continuation: bool = False,
        wake_reason: str | None = None,
        note_block: str | None = None,
    ) -> dict[str, Any]:
        """Run one wake's conversation.

        ``is_continuation=True`` 改变 prompt 注入语义:
          - False(新 session): prompt 作为 role:user 消息进入 → 即"完整 wake prompt"，
            模型把它视为新一轮唤醒的事件叙述
          - note_block: 提示层（2026-12-03 zhp 双通道拍板；同日二次拍板改独立块）
            ——作为独立 round_note sys 块（_sys_tool_call 对）追加在事件消息
            之后，绝不拼进事件消息体；纯内存不落库，下一轮从库重载历史时
            自然消失。多事件合批的 note_block=合批引导；空串/None=无提示。
          - True(接续 session): prompt 走 mid-session 注入形式(sys_tool_call "wake_signal")，
            避免与上文 user message 重复形成"又是新事件"的语义——
            实测发现: continuation 用 user 形式让模型对同一消息/事件回复两次
            (一次 mid-session, 一次 wake 主入口)，改成 wake_signal 后模型只看不动口，
            完成手头工作就 rest。
        """
        import time as _t

        _t_entry = _t.monotonic()   # 唤醒前置段计时起点（段号推进/消息装配/落库）
        session_id = self.session_id or task_id or "adhoc"
        # 模型可见上下文的发布口令（2026-12-12）：_chat 每次把压缩、清洗后真正
        # 发给模型的 messages 按这个 id 发布（runtime_context.set_model_context），
        # 工具分派用的也是它——rest 据此判断睡前提示卡是否还在模型的上下文里。
        self._model_ctx_session_id = session_id
        # T-w 阶段纪要（批2）：wake 域状态随 wake 清零。生成线程若跨 wake
        # 才落账会在这里被丢弃——纪要只服务本 wake 的组装，原文永在 DB，
        # 段叙事照常接管（一个 fold 一生，不重复留形态）。
        self._wake_digest = None
        self._digest_gen_busy = False
        # 逐句提交的回复域账本（B5b）：每个 wake 清一次——同回复内跨 _chat
        # 调用/失败重试存活（dedup 靠它），回复边界清零防连续两条回复开头
        # 同句被误去重。打断抢占重拼在 run_conversation 循环内 continue，
        # 不清账（重试流重发同前缀 → dedup 跳过 → 只念新尾巴）。
        self._voice_spoken_text = ""
        self._voice_msg_spoke_any = False
        # 提示层（round_note）去重账本：**按整个唤醒**一份（2026-12-24 根修）。
        # 旧实现把 set 建在 _consume_human_events 里=每次调用一份，于是同一段
        # 提示会随每次中途投递再贴一遍（09:15 实况：同一段提示在同一份 payload
        # 第 31/40/62 条各一份）。
        self._wake_seen_notes: set[str] = set()
        # 每个 wake 推进一次段号。设计语义：segment_index = wake 序号，单调递增。
        # 同一 wake 内的所有消息（system/user/assistant/tool/sys_tool 注入）共享同一段号。
        # 这是新段启始的唯一入口；append_message 自身不自增。
        # 第一次 wake：create_session 设 0 → advance 到 1 → 写消息段号 1。
        # 续接 wake：get_messages/_restore_segment_index 恢复到 MAX(seg) → create_session
        # 看见 session 已存在不重置 → advance 到 MAX+1 → 写消息段号 MAX+1。
        if self.session_db and (self.session_id or task_id):
            try:
                self.session_db.advance_segment(session_id)
            except Exception:
                logger.debug("advance_segment failed", exc_info=True)
        messages: list[dict[str, Any]] = []
        if system_message:
            messages.append({"role": "system", "content": system_message})
            self._append_message(session_id, "system", system_message)
            # Persist the full system prompt to audit so render_input_for_call()
            # can replay the *exact* message the model saw (not just a ref).
            if self.audit_ctx is not None:
                try:
                    self.audit_ctx.record_system_prompt(system_message)
                except Exception:
                    logger.debug("Failed to record system prompt in audit", exc_info=True)
        if conversation_history:
            # 通用 dispatcher：含 _sys_tool tag 的 user msg 转 tool_call pair，
            # 无 tag 的 user（如 continuation 中拉回的旧 action_prompt 裸 user）保留原样。
            # 不再区分"新 session / 续用 session"路径，行为一致。
            #
            # 2026-12-23（zhp「组装 0.5 秒以内都不可接受」）：这一步带 audit 时
            # 要把 slow_ctx 注入逐块写审计库（injection 表 4.4 万行，最新一页
            # 多半不在页缓存里时单次 INSERT+commit 实测冷 420ms / 热 3~5ms）。
            # 审计是旁路账本——模型读不到、唤醒也不等它。先出内存里的消息
            # （快的那部分），审计写盘挪到后台线程；写失败只记 debug（和原来
            # 一样不影响唤醒）。
            try:
                _hist_conv = self._convert_user_to_tool(
                    conversation_history, audit_async=True)
            except TypeError:
                # 兼容旧签名（测试替身/子类覆写没接这个参数）
                _hist_conv = self._convert_user_to_tool(conversation_history)
            messages.extend(_hist_conv)
            # 悬空 tool_calls 修复（wake 首装一次性，纯增量；见函数 docstring
            # 的安全边界——绝不删改已有消息，GLM reasoning 载体行原样保留）。
            _repair_unanswered_tool_calls(messages)
            # 记忆去重状态跟可见性走（2026-09-21 小张案例：接续唤醒重置
            # _injected_memory_ids，同一条记忆在活跃会话里被反复注入 6 次）。
            self._harvest_injected_memory_ids(messages)
        if is_continuation:
            # 接续 session: 本 wake 的 prompt 以 user 消息注入（2026-11-14 zhp
            # 拍板注入形态收敛）。历史上是 wake_signal sys_tool 对——但 wire 层
            # 早就"其实是 user"：落库 tool 行 tool_call_id=NULL，发请求前被
            # _sanitize_payload_messages 0b 降级为 user（DS 400 修复）。源头归位，
            # 删掉这个特殊 case。
            # tool_name 仍写 "wake_signal"：事件投递去重（count_event_deliveries）、
            # 巨石段切分锚点（_split_monolith_segment_by_gap）、前端「注入」章节
            # 标注都按它判别——新旧两种行共用一把钥匙。
            messages.append({"role": "user",
                             "content": prompt,
                             "tool_name": "wake_signal"})
            # 持久化接续唤醒的事件 prompt（2026-09-21 zero #736 前端黑箱）：
            # 此前只进内存 + audit 双写——前端会话流看不到，且下次重载历史时
            # 模型自己也丢掉这条触发事件（与 mid-session 2026-06-23 修复的
            # "14 分钟黑箱"同类）。事件在调度器 dispatch 时已被 covered_event_ids
            # 消费，这里只补持久化、不再消费。
            if self.session_id:
                try:
                    from domain.lifecycle.runtime_context import get_current_event_chat_id
                    _cid = get_current_event_chat_id() or ""
                except Exception:
                    _cid = ""
                self._append_message(
                    session_id, "user", prompt,
                    tool_name="wake_signal", chat_id=_cid,
                )
            if self.audit_ctx is not None:
                try:
                    self.audit_ctx.recall("wake_signal", prompt)
                except Exception:
                    logger.debug("Failed to dual-write continuation wake_signal", exc_info=True)
            # （GLM ≥1 user message 的占位逻辑随 user 化消亡：本条即 user。）
        else:
            # 新 session: 走标准 wake 路径, action_prompt 直接作为 role:user。
            messages.append({"role": "user", "content": prompt})
            self._append_message(session_id, "user", prompt)
        # 提示层独立 sys 块（2026-12-03 zhp 二次拍板：不拼事件消息体）——
        # 与 chat_stream / sys_nudge 同构的块注入，纯内存不落库，落库恒为
        # 纯事件层 prompt。
        self._attach_round_note(messages, note_block)
        # 暂存本 wake prompt 的字面文本（⑤图片直传）：_chat 在 POST 前
        # 按型号支持度把图挂到 prompt 旁。两条路径都在用——新会话 prompt
        # 就是 user 消息；续接会话 prompt 在 wake_signal tool 消息里
        # （对话框同 chat 续接是主场景）。DB/日志侧仍持久化纯文本。
        self._wake_prompt_text = prompt
        # 后台任务对账（spec 008 故事 4 / FR-006、FR-007）：重启前让了路的调用在
        # 这里收尾——「执行中」没结局的补「被重启打断」，结局没送出的补送。
        # 放在唤醒提示之后：结局消息在历史里排在触发它的回执后面。失败不影响唤醒。
        try:
            self._reconcile_tool_jobs(messages)
        except Exception:
            logger.debug("tool job reconcile failed", exc_info=True)
        # 2026-12-23：这里原来每次唤醒都读一遍 session JSON 存进 _log_base_messages，
        # 但全仓没有任何读者（写日志的 _write_log 早就是整份重写，不 merge 旧底）——
        # 白付一次整份读盘，删掉。

        tool_calls_seen: list[dict[str, Any]] = []
        self._write_log(messages)
        # 前置段毫秒（wake assemble timing 的 pre= 值；首次 _chat 报告时消费）
        self._entry_ms = (_t.monotonic() - _t_entry) * 1000
        # 视觉跟随预取（2026-12-23 zhp「最多等 1 秒，没到就不带」）：唤醒一开始
        # 就后台发起一枪截图；等真正要拼 payload 时（首次 _chat）它多半已经好了。
        # 只有交互轮才发起（后台唤醒无对话语境——跟随画面没有意义，省一次截图）。
        try:
            from domain.lifecycle.runtime_context import get_current_event_chat_id
            if (get_current_event_chat_id() or "").strip():
                self._follow_prefetch()
        except Exception:
            pass
        if not self._can_call_llm():
            final = "本地 L4 运行时已启动，但当前未配置可用的 OpenAI-compatible 模型接口。"
            self._append_message(session_id, "assistant", final)
            self._write_log(messages + [{"role": "assistant", "content": final}])
            return {"final_response": final, "tool_calls": tool_calls_seen, "status": "blocked"}

        # 防瞎忙："仅调 instrument 类工具（sense_* / record_thought / sense_schedule 之类）
        # 连续 N 轮没有 action 类工具调用 → 注入提示要求 rest。
        # 防止 LLM 在没真正工作时反复 sense_status → record_thought → ...
        SENSE_ONLY_TOOLS = {
            "sense_status", "sense_event_queue", "sense_event_detail",
            "sense_schedule", "sense_todos", "sense_file",
            "sense_image", "sense_media", "sense_conversation",
            "sense_contacts", "sense_capabilities", "sense_audio",
            "sense_my_tools", "sense_my_projects", "sense_social_feed",
            "recall_memory", "search_history", "recall_tool_result",
            "record_thought",
        }
        MAX_SENSE_ONLY_ROUNDS = 10
        sense_only_streak = 0
        # 纯文本提醒每次醒重新起算（进程级计数会让额度被第一次空转耗尽，
        # 之后所有醒的独白静默放行——2026-10-15 事件重投事故的成因之一）
        self._noop_warn_count = 0
        max_iters = max(1, int(self.max_iterations or 90))
        HARD_LIMIT_AFTER_SOFT = 20  # 软提示后还能再跑 20 轮

        # ── 事件驱动动态预算 ──
        # 每消费一个正常事件（message/group_message/timer/...）→ 重置为 max_iters
        # budget_soft_warning 是系统事件，不重置预算
        _event_budget = max_iters
        _soft_warned = False
        _hard_budget = 0
        # 轮次天花板提醒锚（2026-12-14 zhp「提醒出来也行」）：事件预算会随消费
        # 重置，真正砍死循环的是绝对轮次 range()——提醒锚在它身上，双段
        # （剩 20 轮/剩 5 轮）各提醒一次，模型自己收尾（rest 带进度），硬截断
        # 只兜底。AGENT_LOOP_REMINDER=off 可整体关掉（回退=现状）。
        _loop_reminder_stage = 0

        for iteration_idx in range(max_iters + HARD_LIMIT_AFTER_SOFT + 10):
            # ── 轮次天花板提醒（12-14 晚 18:52 实案：230 轮触顶裸退出，模型
            #    干到一半被砍毫不知情）────────────────────────────────────
            _loop_left = (max_iters + HARD_LIMIT_AFTER_SOFT + 10) - iteration_idx
            _stage = 2 if _loop_left <= 5 else (1 if _loop_left <= 20 else 0)
            if _stage > _loop_reminder_stage and os.environ.get(
                    "AGENT_LOOP_REMINDER", "on").strip().lower() not in ("off", "0", "false"):
                _loop_reminder_stage = _stage
                if _stage == 1:
                    _rem = (f"⏳ 系统提醒：本轮唤醒已执行 {iteration_idx} 轮，约 20 轮后"
                            "到硬上限。请在接下来几轮内收尾——调 rest 休息并在 "
                            "mental_context 留下进度（未完成的部分醒来会自动续跑），"
                            "不要再开新的工作面。")
                else:
                    _rem = ("⏳ 系统提醒：本轮唤醒只剩最后几轮就到硬上限，现在必须"
                            "收尾——立即调 rest 休息并在 mental_context 留下进度，"
                            "不要再开任何新工作。")
                assistant_msg, tool_msg = self._sys_tool_call("sys_loop_ceiling", _rem)
                messages.append(assistant_msg)
                messages.append(tool_msg)
                if self.audit_ctx is not None:
                    try:
                        self.audit_ctx.recall("sys_loop_ceiling", _rem)
                    except Exception:
                        pass
                logger.info("LOOP_CEILING_REMINDER stage=%d iter=%d left=%d",
                            _stage, iteration_idx, _loop_left)
            # Layer 2（拼）：进新一轮 _chat 前，控制历史 assistant 消息的
            # reasoning_content 可见范围——只保留最近 N 轮的推理，更早的摘掉。
            # 这取代了旧的 _reasoning_history 平面 list + inject 拼接方案——
            # 后者用 zip 配对 assistant msg 会错位，已被实证导致重复发消息 bug。
            # 现在每条 assistant msg 自带 reasoning_content（append 时直接放进 dict），
            # 只需要"摘掉超出 max_rounds 的旧 msg 的 reasoning_content"即可。
            _messages_for_call = self._strip_old_reasoning(messages)

            # ── 字面 dump：每次 LLM 调用前保存 _messages_for_call 的字面副本 ──
            # 包括 system / history / 注入的 reasoning / compact 后的 segment。
            # 这一份是模型实际看到的，与前端渲染可能不一致——它是 ground truth。
            self._dump_llm_input(_messages_for_call)

            # 速答档标记在 _chat 组请求时就被消费；记下调用前的值，被抢占取消时
            # 重新武装（见 except ChatCancelled）。
            _depth_pending = getattr(self, "_first_call_depth_pending", "")
            try:
                response = self._chat(_messages_for_call)
            except ChatCancelled:
                # 抢占重拼（response_policy.preempt_kinds）：下一轮 _chat 的
                # 软注入自动拾取新事件（write-then-show）→ payload 含新消息
                # 重新请求。半成品不落库，无悬空。防风暴：连续取消超限则本轮
                # 禁用抢占改排队（等当轮跑完再消费）；新事件被成功消费时清零。
                self._preempt_streak += 1
                if self._preempt_streak > 3:
                    self._preempt_disabled = True
                    logger.warning(
                        "PREEMPT_STREAK_LIMIT streak=%d — 本轮停用抢占改排队",
                        self._preempt_streak,
                    )
                logger.info(
                    "CHAT_PREEMPTED streak=%d — 取消在飞调用，重拼新事件重新请求",
                    self._preempt_streak,
                )
                # 合并重投（2026-12-02 zhp 定案）：被取消 wake 的源事件与信号池
                # 里同类同窗的新事件合并为一条——旧问题不丢、模板只渲染一次、
                # 零新增等待（合并在取消点完成，不缓冲不计时）。合并件写回信号
                # 池，下一轮 _chat 软注入自然拾取。
                try:
                    self._merge_preempt_events()
                except Exception:
                    logger.debug("preempt merge failed", exc_info=True)
                # 在飞调用作废=这次唤醒还没有任何一次完成的调用：速答标记复位，
                # 重拼后的首答仍是速答（「事件首轮不思考」对抢占路径同样成立）。
                self._first_call_depth_pending = _depth_pending
                continue
            # 接通 LLM token usage（写 budget_log + 累加 session_*_tokens；预算闸门
            # 依赖它）。放在最小解析前，避免后续处理异常时丢这笔账。
            # raw or response（2026-12-01 修复）：流式路径装配的响应只有
            # {choices, usage} 没有 raw——此前流式调用（默认路径）usage 全被
            # 丢弃，session token 累加/预算闸/payload 回填全部漏记。
            self._record_token_usage(response.get("raw") or response)
            assistant = response.get("message") or {}
            content = assistant.get("content") or ""
            # ── 语音打断收声（finish_reason=voice_cut）：这不是「答完了」，
            # 是「我正说着，人开口了」。2026-12-23 zhp：插话的代价不该是整轮
            # 唤醒重来。走和抢占同一条路——不返回空、不算失败，循环 continue：
            # 下一轮 _chat 的写后即显注入自然带上插话事件，只需重发一次请求。
            # （以前：空响应 → 调度判 empty_response → 重驱 → 整个唤醒含全部
            # 组装从零再来，真机见过 12 秒。）
            _finish_reason = ((response.get("raw") or {}).get("choices") or [{}])[0].get(
                "finish_reason") or ""
            if _finish_reason == "voice_cut":
                self._voice_cut_streak += 1
                logger.info(
                    "CHAT_VOICE_CUT streak=%d chars=%d — 不判失败，重拼请求"
                    "（新的话由写后即显注入带上）",
                    self._voice_cut_streak, len(content),
                )
                # 真说出口的半截照常入历史（前端气泡已由 _notify_voice_reply_cut
                # 标「被打断未播完」）；下一轮模型看到自己说到哪，好接着回应。
                if content:
                    _cut_msg: dict[str, Any] = {"role": "assistant", "content": content}
                    messages.append(_cut_msg)
                    self._append_message(session_id, "assistant", content,
                                         finish_reason="voice_cut")
                    self._write_log(messages)
                if self._voice_cut_streak <= 3:
                    # 速答档复位：下一轮是回应新那句话，仍要快。
                    self._first_call_depth_pending = _depth_pending
                    continue
                # 连续被掐超限（人一直在说）：这一轮让出，别和人的话抢跑道。
                # 事件该消费的已消费、该注入的已在注入路径上，下一轮唤醒自然接上。
                # 但「下一轮」只在还有事件时存在——用户说完就停，就再无事件。
                # 干过活的唤醒若就此裸退，进行中的任务被静默搁置（真机 wake#6054
                # 实案：107 次工具调用后被连续掐，session 终止无人再唤醒）。与
                # _force_wrap_up（同为非自愿 blocked 收尾，带 30 分钟续跑闹钟）
                # 对齐：动过工作类工具就留一个有界续跑；纯对话被掐是合法让话，
                # 不设，不造噪音闹钟。final 口径不变，不往人嘴里塞话。
                if self._wake_did_task_work(tool_calls_seen):
                    self._schedule_interrupted_resume(
                        session_id, cut_streak=self._voice_cut_streak)
                self._close_follow_prefetch()
                return {"final_response": content or "（被打断）",
                        "tool_calls": tool_calls_seen, "status": "blocked"}
            self._voice_cut_streak = 0
            # 入站 tool_calls 过渠道适配器：中转网关漏传 GLM 原生文本协议时恢复
            #（2026-11-02 生产热修回流——曾在生产漂移一个月未进 git）
            tool_calls = normalize_inbound_tool_calls(assistant.get("tool_calls") or [])
            reasoning = assistant.get("reasoning") or ""
            # assistant message 自带 reasoning_content（GLM 原生返回），直接放进去——
            # 下一轮 LLM 从 messages 列表读就能看到自己上轮的推理，天然有序、无需拼接。
            # 这取代了原来 _reasoning_history + inject_into_messages 的拷回逻辑——
            # 后者用扁平 list zip 配对 assistant msg 会错位、误把别的 reasoning 挂到不相干
            # 的 message 上，已被实证导致重复发消息 bug（wake-1973）。
            # assistant 消息只在确有 tool_calls 时携带该键——显式 null/[] 会被
            # DeepSeek 判为"tool_calls 未应答"直接 400（2026-12-05 实案）；出站
            # 咽喉另有 sanitize_messages_for_wire 兜存量脏行，两层是同一不变式
            msg_dict: dict[str, Any] = {"role": "assistant", "content": content}
            if tool_calls:
                msg_dict["tool_calls"] = tool_calls
            if reasoning:
                msg_dict["reasoning_content"] = reasoning
            messages.append(msg_dict)
            # Layer 1 落库：reasoning 透传到 messages 表的 reasoning 列（schema 已经有，之前没填）
            # token_count=本次响应 completion tokens（_record_token_usage 已从 usage 提取），
            # 随 turn 落审计库——成员负载视图的"输出 token"指标从这里来。
            self._append_message(
                session_id, "assistant", content,
                tool_calls=tool_calls or None,
                reasoning=reasoning or None,
                token_count=getattr(self, "_last_completion_tokens", 0) or None,
            )
            # 维护最近 N 轮 reasoning 历史给下一轮注入用
            # ← 已废弃：reasoning_content 现在直接写进 messages 列表的 assistant msg 里，
            #   _strip_old_reasoning 按轮次截断。不再需要 _reasoning_history 平面 list。
            self._write_log(messages)

            # ── 事件驱动预算：检测正常事件消费 → 重置预算 ──
            consumed_normal = response.get("_consumed_normal", False)
            if consumed_normal:
                _event_budget = max_iters
                _soft_warned = False
                _hard_budget = 0

            # ── 软提示：预算耗尽时 emit budget_soft_warning ──
            if not _soft_warned:
                _event_budget -= 1
                if _event_budget <= 0:
                    try:
                        from domain.lifecycle.events import emit_event
                        emit_event(
                            "budget_soft_warning",
                            {},
                            channel="internal:budget",
                        )
                    except Exception:
                        logger.debug("budget_soft_warning emit failed", exc_info=True)
                    _soft_warned = True
                    _hard_budget = HARD_LIMIT_AFTER_SOFT

            # ── 硬截断：软提示后硬预算耗尽 ──
            if _soft_warned:
                _hard_budget -= 1
                if _hard_budget <= 0:
                    # 截断即休息（无条件）——出口统一在 _force_wrap_up（2026-12-14
                    # 收口：硬截断与 range() 天花板 fallthrough 一本出口）。
                    return self._force_wrap_up(
                        session_id, messages, tool_calls_seen,
                        final="本轮因达到最大执行轮次被系统自动截断。未完成的工作会在下次醒来时继续。",
                        log_line=(f"Hard cutoff: budget exhausted after soft warning "
                                  f"(max_iters={max_iters}, hard={HARD_LIMIT_AFTER_SOFT})"))

            if not tool_calls:
                # 中途信号触发"延续 turn"——模型自然结束本轮但事件队列里有新到的
                # fan_out 消息（跨实例来源），强制再开一轮让模型处理。
                #
                # 注意：原 session_events.peek 是同进程内存，**多实例 subprocess 部署下
                # 不共享**。改成扫 events 表（DB 持久化），所有进程都能看到。
                pending_new: list[dict] = []
                try:
                    from domain.lifecycle.events import pop_due_events
                    due = pop_due_events(limit=10)
                    pending_new = [
                        e for e in due
                        if e.get("event_id") not in self._injected_signal_event_ids
                        and e.get("kind") in ("message", "group_message")
                    ]
                except Exception:
                    pass

                if pending_new:
                    # 把 due 队列里的新消息事件转成 signal 入内存（让 _inject_signalled_events
                    # 在下一轮 _chat 调用时把它们组装成 wake_signal 注入对话）。
                    try:
                        from domain.lifecycle.session_events import signal_new_events
                        from domain.lifecycle.event_registry import get_event_type
                        summaries = []
                        for ev in pending_new:
                            kind = ev.get("kind", "")
                            td = get_event_type(kind)
                            summaries.append({
                                "event_id": ev.get("event_id"),
                                "kind": kind,
                                "display_name": td.display_name if td else kind,
                                "description": td.description if td else "",
                                "payload": ev.get("payload", {}),
                            })
                        signal_new_events(summaries)
                    except Exception:
                        pass
                    continue

                # ── 未消费库存 mid-session 提醒（2026-11-06 注入改制）──
                # wake prompt 每轮注入库存块；长会话 mid-session 时新出现的
                # 库存事件（wake 过未消费）也转 signal 提醒一次。只提醒新增
                # （_injected_backlog_event_ids 防重），不刷屏。
                try:
                    from domain.lifecycle.events import list_unconsumed_backlog
                    _bl = list_unconsumed_backlog(limit=20)
                    _fresh_bl = [
                        e for e in _bl
                        if e.get("event_id") not in self._injected_backlog_event_ids
                    ]
                    if _fresh_bl:
                        from domain.lifecycle.session_events import signal_new_events
                        from domain.lifecycle.event_registry import get_event_type
                        _bl_sums = []
                        for ev in _fresh_bl:
                            kind = ev.get("kind", "")
                            td = get_event_type(kind)
                            _bl_sums.append({
                                "event_id": ev.get("event_id"),
                                "kind": kind,
                                "display_name": ((td.display_name if td else kind) + "（未消费库存）"),
                                "description": td.description if td else "",
                                "payload": dict(ev.get("payload") or {}),
                            })
                        signal_new_events(_bl_sums)
                        for ev in _fresh_bl:
                            self._injected_backlog_event_ids.add(ev.get("event_id"))
                except Exception:
                    pass

                # ── rest 兜底注入（每次醒一次；醒内重置见循环开头）──
                # 模型这一轮没调任何工具就打算结束——独白谁都看不到，提醒它
                # 必须调用工具或 rest。醒内只提醒一次：rest 成功后的空响应
                # 不再回灌（否则 rest→空响应→提醒→rest 死循环，2026-10-15 事故）。
                if self._noop_warn_count < 1:
                    self._noop_warn_count += 1
                    nudge = (
                        "⚠️ 我是打算休息了么？这一轮我没有调用任何工具——纯文本独白在"
                        " Digital Life 里谁都看不到，等于什么都没做。必须二选一，现在就调用：\n"
                        "- 要调用工具：对客户/团队说话用 send_chat_message（或 send_message），"
                        "记录用 record_thought，有事就调对应的工具去做；\n"
                        "- 或者调用 `rest` 工具休息（带 mental_context 给未来的自己留话）。"
                    )
                    # 走 _sys_tool_call 模式: 不占 user message 槽, 与 entity_recall /
                    # wake_signal 等系统提示同构(双写 audit 便于前端排查)。
                    assistant_msg, tool_msg = self._sys_tool_call("sys_nudge", nudge)
                    messages.append(assistant_msg)
                    messages.append(tool_msg)
                    if self.audit_ctx is not None:
                        try:
                            self.audit_ctx.recall("sys_nudge", nudge)
                        except Exception:
                            pass
                    continue

                # ── 后台联想小进程触发（2026-12-10 zhp 定形「快的先行、慢的后行」）：
                # 本轮应答完成后异步跑，不阻塞当前轮；产出供下一轮消费。失败=基线。
                self._spawn_refiner_if_needed(messages, content)
                # ── 复述写入小进程（2026-12-10 zhp 原则「记忆=Agent 自己的思绪」）：
                # 2026-12-11 起产线不再 per-turn 触发——复述笔记并入记忆巩固的
                # 「段回顾」合并调用（consolidation_runtime.review_session：一次
                # 调用同时写段叙事+笔记，随定时回顾跑）。实验/回滚可把下面两行加回。
                # from domain.memory.memory.recall.unified.restater import spawn_restater_if_enabled
                # spawn_restater_if_enabled(self, messages, content)
                # ── 查询特征抽取（2026-12-11 zhp「把问题抽象成特征再匹配」的
                # 查询半边）：异步抽完落盘，下一轮召回对撞用；DL_RECALL_FEATURES=1。
                from domain.memory.memory.recall.unified.features_lane import (
                    spawn_query_features_if_enabled,
                )
                spawn_query_features_if_enabled(self, messages)
                self._close_follow_prefetch()   # 收工：在飞的截图结果没人要了
                return {"final_response": content, "tool_calls": tool_calls_seen, "status": "completed"}

            # 防瞎忙：检查本轮所有 tool_call 是否都是 sense-only 类
            call_names = []
            for call in tool_calls:
                function = call.get("function") or {}
                name = function.get("name") or ""
                call_names.append(name)
            has_action = any(n not in SENSE_ONLY_TOOLS for n in call_names)
            if has_action:
                sense_only_streak = 0
            else:
                sense_only_streak += 1
                if sense_only_streak >= MAX_SENSE_ONLY_ROUNDS:
                    # 连续 N 轮 instrument-only，强制注入"必须 rest"提示
                    warning = (
                        f"⚠️ 我已连续 {MAX_SENSE_ONLY_ROUNDS} 轮只调用了观测/记录类工具，没有任何实质动作。"
                        "我正在原地打转。**现在必须**：(1) 调 rest() 休息；"
                        "或 (2) 调一个真正有副作用的工具（execute_code / terminal / "
                        "send_message / task / todo 等）。"
                        "**不要再调 sense_*/record_thought**。"
                    )
                    messages.append({"role": "user", "content": warning})
                    self._append_message(session_id, "user", warning, chat_id=getattr(self, "_current_event_chat_id", "") or "")
                    self._write_log(messages)
                    sense_only_streak = 0  # 重置计数；下一轮如果还是 sense-only → 直接停

            session_blocked = False

            # ── 预检查：tool_calls 里有没有 rest？如果有则跳过 memory 预召回 ──
            _has_rest = any(
                (call.get("function") or {}).get("name") == "rest"
                for call in tool_calls
            )

            # ── 并行：memory 召回预查（与 tool dispatch 同时跑）──
            # tool 执行（terminal/send_message 等）可能耗时数秒。
            # 在这段时间里并行做 entity_recall 扫描，下轮 _chat 时就有现成结果。
            # 只有非 rest 场景才做——rest 后没必要召回。
            _recall_prefetch = None
            if not _has_rest and len(tool_calls) > 0:
                import concurrent.futures
                def _do_recall_prefetch():
                    try:
                        self._last_scanned_msg_count = len(messages)  # 标记已扫描位置
                        new_messages = []  # 空列表——recall 需要 messages 但工具还没 append
                        # 不执行真实召回——只做 entity 提取 + query（最轻的部分）
                        # 真实召回留给 _chat 里的 _inject_entity_recall
                        # 这里只预查"模型 reasoning 里提到哪些实体"
                        thinking_texts = []
                        for m in messages[-5:]:
                            if m.get("role") == "assistant":
                                rc = m.get("reasoning_content") or m.get("content") or ""
                                if len(rc.strip()) >= 30:
                                    thinking_texts.append(rc)
                        if not thinking_texts:
                            return None
                        combined = " ".join(thinking_texts[-2:])[-500:]
                        try:
                            from domain.memory.memory.consciousness.entity_index import extract_entities_from_context
                            entities = extract_entities_from_context(combined)
                            return entities
                        except Exception:
                            return None
                    except Exception:
                        return None
                _recall_prefetch = concurrent.futures.ThreadPoolExecutor(max_workers=1)
                _prefetch_future = _recall_prefetch.submit(_do_recall_prefetch)

            for call in tool_calls:
                function = call.get("function") or {}
                name = function.get("name") or ""
                arguments = self._parse_arguments(function.get("arguments"))
                # 本次调用是否已让路（spec 008）：让路时 result 是「执行中」
                # 回执而非真实结果——派发后按结果内容判断的钩子要据此跳过。
                yielded = False
                # 工具面即闸：面外工具不分派。只从清单里藏不够——模型仍可点名
                # 调用且 dispatch 照样执行（2026-10-13 svc-657a5b078201：服务 PM
                # 面外调 send_message 无 chat_id 被拦截→"未送达"）。面外调用
                # 返回引导性错误，让模型下一轮改走工具面内的正道。
                _face = getattr(self, "_payload_face", None)
                if _face is not None and name and name not in _face:
                    if name in getattr(self, "_payload_index", set()):
                        # 授权面内但本醒未装载定义（低频索引层）——引导先拉定义
                        logger.info("tool-face gate: index-layer call %r → tool_more", name)
                        result = json.dumps(
                            {
                                "error": f"工具 {name} 是低频工具，本醒未装载完整定义，未执行。",
                                "hint": f"先调用 tool_more(names=[\"{name}\"]) 获取完整定义（含参数表），拿到后下一轮即可调用。",
                            },
                            ensure_ascii=False,
                        )
                    else:
                        logger.warning("tool-face gate: refused out-of-face call %r", name)
                        result = json.dumps(
                            {"error": f"工具 {name} 当前不可用（不在工具面内），未执行。请从工具清单里选择可用工具完成任务。"},
                            ensure_ascii=False,
                        )
                else:
                    # 语音逐句提交对账（B5b）：流式阶段已按句提交合成的消息，
                    # dispatch 只补播剩余尾巴（日志/会话记录仍全文）
                    _prespeak = getattr(self, "_voice_prespeak_chars", 0)
                    _stream = getattr(self, "_voice_sentence_stream", None)
                    if _prespeak > 0 and name == "send_message":
                        if _stream is not None:
                            # 收账闭口：最后一句的未成句尾巴此刻 args 已完整，
                            # 并入 emitted；若账本（含上一次 dispatch 回写的
                            # 全文）已覆盖到尾，偏移推到全文边界——重试场景
                            # dispatch 不再重复念尾巴。
                            try:
                                _tail, _tend = _stream.flush_tail()
                                if _tail:
                                    self._voice_emitted_text = (getattr(self, "_voice_emitted_text", "") or "") + _tail
                                    if (getattr(self, "_voice_spoken_text", "") or "").startswith(self._voice_emitted_text):
                                        _prespeak = _tend
                                        self._voice_prespeak_chars = _tend
                            except Exception:
                                pass
                        try:
                            from domain.lifecycle.runtime_context import (
                                reset_voice_prespeak_offset, set_voice_prespeak_offset,
                            )

                            set_voice_prespeak_offset(_prespeak)
                            try:
                                # 让路判定同样适用发消息（zhp 2026-12-17：不设豁免，
                                # 发消息真卡满宽限也该让路）；上下文在派发那一刻拷，
                                # 这里刚设的预读偏移带得过去。
                                result, yielded = self._run_tool(
                                    name, arguments, session_id, call.get("id"))
                            finally:
                                reset_voice_prespeak_offset()
                        except Exception:
                            # 预读路径自身的异常兜底：直接派发，保证只执行一次
                            result = registry.dispatch(name, arguments, session_id=session_id)
                            yielded = False
                        # dispatch 已发声的回写（11-10 双重播报第二半的根修）：
                        # sent=true=TTS 路确认把 text[prespeak:] 念了出去 →
                        # 账本推进到完整 emitted。此后模型失败重试重发同文，
                        # 前缀 dedup 全跳过——重试只补投递不再出声。sent=false
                        # 时账本停在逐句提交处，重试接着念未念的尾巴。
                        try:
                            _rj = json.loads(result) if isinstance(result, str) else result
                            if isinstance(_rj, dict) and _rj.get("sent"):
                                self._voice_spoken_text = (getattr(self, "_voice_emitted_text", "") or "")
                                self._voice_msg_spoke_any = True
                        except Exception:
                            pass
                        # 偏移只服务本条消息的 dispatch，用完即清（防同 _chat
                        # 内第二个 send_message 复用旧偏移切错新文本）
                        self._voice_prespeak_chars = 0
                    else:
                        result, yielded = self._run_tool(
                            name, arguments, session_id, call.get("id"))
                # V6 通用条件暴露 → 引擎本轮通行证: dispatch 后检测 preview=True
                # + 工具声明了 reveals_tools_on → 发 wake 级授予, 下一轮模型能看到;
                # 结果不含 preview (confirm/执行完毕) → 按来源收回本轮授予
                # 让路回执（spec 008）不带 preview，不能当「预览消失」收回——yielded 跳过。
                try:
                    result_json = json.loads(result) if isinstance(result, str) else result
                    entry = registry._tools.get(name)
                    if not yielded and entry and getattr(entry, "reveals_tools_on", ()):
                        from domain import tool_visibility as _tv
                        from infrastructure.config import get_app_instance_id as _gid

                        _rid = _gid() or self.instance_id or ""
                        if isinstance(result_json, dict) and result_json.get("preview"):
                            _tv.grant_wake(_rid, entry.reveals_tools_on, source=f"preview:{name}")
                        elif isinstance(result_json, dict) and not result_json.get("preview"):
                            # confirm/执行完毕, 收回本轮授予（按来源精确清）
                            _tv.revoke(_rid, source=f"preview:{name}")
                except Exception:
                    pass
                # 用量记账（2026-12-01 任务5）：面内分派记一笔；索引引导也记
                # ——模型点名要低频工具=最直接的"近期需要"信号；真面外拒绝不记。
                if name in getattr(self, "_payload_face", set()) or name in getattr(self, "_payload_index", set()):
                    self._note_tool_usage(name)
                tool_calls_seen.append({"name": name, "arguments": arguments, "result": result})
                # 操作现场记账（DL_OP_RECALL=1 才启用，关=立即返回）
                self._note_op_step(name, result, arguments)
                messages.append({"role": "tool", "tool_call_id": call.get("id"), "name": name, "content": result})
                self._append_message(session_id, "tool", result, tool_name=name, tool_call_id=call.get("id"))
                self._write_log(messages)
                # rest() returns __l4_block__ — stop the loop immediately
                # 静眠路径（项目挂起等）结果不带 __l4_block__：resting=true 同样终止，
                # 否则 rest→空响应→提醒→rest 死循环（2026-10-15 事故）
                if '"__l4_block__": true' in result or '"__l4_block__":true' in result \
                        or '"resting": true' in result or '"resting":true' in result:
                    session_blocked = True

            # 关闭 recall 预查线程池
            if _recall_prefetch:
                try:
                    _prefetched_entities = _prefetch_future.result(timeout=2.0)
                    # 预查到的实体存在——_inject_entity_recall 下一轮可以直接用
                    if _prefetched_entities:
                        self._prefetched_entities = _prefetched_entities
                except Exception:
                    pass
                _recall_prefetch.shutdown(wait=False)
                # 重置 _last_scanned_msg_count——_chat 里的 _inject_entity_recall
                # 需要看到完整的 messages（含 tool result），不能从预查时跳过的位置开始
                self._last_scanned_msg_count = max(0, len(messages) - 10)
            if session_blocked:
                # rest-boundary 消息保留：rest() 完成后检查内存池里是否有未在本 wake
                # 注入过的新事件。若有 → 撤销 rest 副作用（回滚 affair → RUNNING、清
                # WaitIntent、cancel 本次新建的闹钟），让 for 循环进入下一次 _chat；
                # 下一次 _chat 开头的 _inject_signalled_events 会把事件注入给模型，
                # 模型重新决定是否真的休息。
                #
                # 历史 bug（wake-469 案例 #256）：消息恰好在 rest()→l4_block→return
                # 这个窗口内到达，注入内存池但当前 wake 直接 return 不再 _chat，事件
                # 只能等下一个 wake 才被捡到（延迟数分钟到数小时）；若进程崩溃则永久
                # 丢失（DB 已 consumed、内存池蒸发）。详见 events.py:_inject_to_running_session
                # + 本函数 _inject_signalled_events。
                if self._has_uninjected_signalled_events():
                    rest_result = next(
                        (r for r in tool_calls_seen if '"__l4_block__"' in (r.get("result") or "")),
                        None,
                    )
                    if rest_result and self._revoke_rest_and_resume(rest_result):
                        uninjected = [
                            e for e in self._peek_signalled()
                            if e.get("event_id") not in self._injected_signal_event_ids
                        ]
                        logger.info(
                            "agent: rest revoked — %d uninjected event(s) pending; "
                            "resuming loop instead of blocking",
                            len(uninjected),
                        )
                        # 不 return —— for 循环自然进入下一次 _chat，
                        # _inject_signalled_events 会把事件注入给模型
                        continue
                final = content or "已进入休息。"
                # ── 后台联想小进程触发（rest 出口，2026-12-10 补）：小满正常收工
                # 都走 rest 工具，此出口原先绕过钩子 → 线上零触发。语义与 completed
                # 出口一致：应答完成后异步跑，不阻塞本轮。
                self._spawn_refiner_if_needed(messages, content)
                # ── 复述写入小进程（2026-12-11 起并入段回顾，产线不再 per-turn 触发；
                # 回滚时把下面两行注释去掉即可）。
                # from domain.memory.memory.recall.unified.restater import spawn_restater_if_enabled
                # spawn_restater_if_enabled(self, messages, content)
                # ── 查询特征抽取（同款时序位；DL_RECALL_FEATURES=1 才启用）。
                from domain.memory.memory.recall.unified.features_lane import (
                    spawn_query_features_if_enabled,
                )
                spawn_query_features_if_enabled(self, messages)
                self._close_follow_prefetch()   # 收工：在飞的截图结果没人要了
                return {"final_response": final, "tool_calls": tool_calls_seen, "status": "blocked"}
        # for 循环结束——2026-12-14 前这里裸退出（无结语、无续跑闹钟，日志还
        # 假装「执行结束」）：12-14 晚 18:52 实案 write_file 干到一半被砍、任务
        # 停在半截直到人戳一下。天花板也必须有优雅出口，与硬截断同款收口。
        return self._force_wrap_up(
            session_id, messages, tool_calls_seen,
            final="本轮执行轮次达到上限，我先休息，稍后自动醒来接着干。",
            log_line=f"Loop ceiling reached: forced wrap-up with auto-resume (max_iters={max_iters})")

    def _force_wrap_up(self, session_id: str, messages: list, tool_calls_seen: list,
                       *, final: str, log_line: str) -> dict:
        """轮数到顶的统一出口（2026-12-14 收口：天花板裸退出退役）。

        截断即休息（无条件）：强制结语落库 + 30 分钟自动续跑闹钟（带进度
        快照——附件/截图已登记的直接带进备注，醒来免重建）+ 事务推回
        BLOCKED（PM 侧立刻看到「他没在干活」）。硬截断（软提示后硬预算
        耗尽）与 range() 天花板 fallthrough 都走这里——两套记账一本出口，
        杜绝「loop exhausted unexpectedly」式的无收尾裸退出（12-14 晚
        18:52 实案：模型 write_file 干到一半被砍、无结语无闹钟、任务停在
        半截直到人戳一下）。状态推导认「未到期 timer → resting」；到点
        闹钟自动续跑，看门狗与群消息是两条既有的恢复路径（2026-10-19
        车车事故复盘）。
        """
        self._append_message(session_id, "assistant", final)
        messages.append({"role": "assistant", "content": final})
        self._write_log(messages)
        logger.info("%s", log_line)
        try:
            from datetime import timedelta
            from domain.lifecycle.alarms import set_alarm
            from domain.lifecycle import clock as _clock

            wake_dt = _clock.beijing_now_dt() + timedelta(minutes=30)
            snapshot = self._progress_snapshot(session_id)
            set_alarm("timer", _clock.to_storage_iso(wake_dt), payload={
                "reason": "轮数上限自动休息",
                "mental_context": "达到最大执行轮次自动休息；任务未完成，醒来先读已保存进度续跑"
                                  + (f"。{snapshot}" if snapshot else ""),
            })
        except Exception:
            logger.debug("force wrap-up rest setup failed", exc_info=True)
        try:
            from domain.lifecycle.runtime_context import get_current_affair
            from domain.lifecycle.affairs.runtime import update_affair, clear_wait_intent
            from domain.lifecycle.state_machine import AffairStatus

            aid = get_current_affair()
            if aid:
                update_affair(aid, status=AffairStatus.BLOCKED)
                clear_wait_intent(aid)
        except Exception:
            logger.debug("force wrap-up affair update failed", exc_info=True)
        self._close_follow_prefetch()   # 收工：还在飞的那一枪结果没人要了
        return {"final_response": final, "tool_calls": tool_calls_seen, "status": "blocked"}

    def _wake_did_task_work(self, tool_calls_seen: list) -> bool:
        """本唤醒动过工作类工具吗（voice_cut 裸退是否值得留续跑）。

        只认「产出/执行类」动作；send_message/entity_recall 等对话与检索动作
        不算——纯对话被掐让出跑道是合法让话，不该造续跑闹钟。"""
        return any(t.get("name") in _TASK_WORK_TOOLS for t in tool_calls_seen)

    def _schedule_interrupted_resume(self, session_id: str, *, cut_streak: int) -> None:
        """被连续语音打断且干过活 → 30 分钟后自动回来核对续做。

        与 _force_wrap_up 同一载体（timer 闹钟 + mental_context + 附件快照）：
        到点 emit timer 事件唤醒；若那时人还在说、唤醒在跑，事件走中途注入，
        模型读到「刚才被打断」的事实自行决定续做还是按需休息——一次闹钟，
        无自动循环，不与 _force_wrap_up 争路（那条路径走自己的出口）。"""
        try:
            from datetime import timedelta
            from domain.lifecycle.alarms import set_alarm
            from domain.lifecycle import clock as _clock

            wake_dt = _clock.beijing_now_dt() + timedelta(minutes=30)
            snapshot = self._progress_snapshot(session_id)
            set_alarm("timer", _clock.to_storage_iso(wake_dt), payload={
                "reason": "被语音打断自动续跑",
                "mental_context": f"刚才的执行被连续 {cut_streak} 次语音插话打断，"
                                  "收尾时未续跑。任务未完成的话，醒来先对照待办面板"
                                  "与上次中断处续做"
                                  + (f"。{snapshot}" if snapshot else ""),
            })
        except Exception:
            logger.debug("interrupted resume alarm setup failed", exc_info=True)

    def _strip_old_reasoning(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """摘掉超出 max_rounds 的旧 assistant 消息的 reasoning_content。

        设计：每条 assistant msg 自带 reasoning_content（append 时由 GLM 原生返回直接写入），
        顺序天然有序。这里只做一件事——保留最后 N 条（N = provider.reuse_max_rounds）的
        reasoning_content，更早的 strip 掉 key——相当于"模型已经忘了 N 轮前的具体推理，
        只记得自己做过什么（tool_calls / content 留着）"。

        这取代了旧的 _reasoning_history + inject_into_messages 方案。
        后者用扁平 list zip 配对 assistant msg 会错位——把别的轮的推理挂到不相干的
        message 上，导致模型以为"上轮说了要做 X 但没做" → 补行动 → 重复发消息（wake-1973）。

        幂等：不修改入参 messages，返回新 list（与旧 inject 返回新 list 行为一致）。
        """
        max_rounds = getattr(self._provider, "reuse_max_rounds", 5)
        if max_rounds <= 0:
            # drop 模式或 reuse_max_rounds=0 → 全部摘掉（in-place，不返回新 list）
            for m in messages:
                if m.get("role") == "assistant":
                    m.pop("reasoning_content", None)
            return messages

        # 从后往前找含 reasoning_content 的 assistant msg，保留最后 max_rounds 条
        reasoning_indices: list[int] = []
        for i in range(len(messages) - 1, -1, -1):
            m = messages[i]
            if m.get("role") == "assistant" and m.get("reasoning_content"):
                reasoning_indices.append(i)
            if len(reasoning_indices) >= max_rounds:
                break
        keep_set = set(reasoning_indices)

        # 构建新 list：不在 keep_set 的 assistant msg 摘掉 reasoning_content。
        # **直接修改 messages in-place**——不返回新 list。
        # 原因：_chat 在 _messages_for_call 上做 _inject_signalled_events /
        # _inject_entity_recall（都是 messages.append），这些 append 必须影响到
        # 下一轮的主循环 messages。否则注入的内容（sense_insights / entity_recall
        # 结果）在下一轮 _strip_old_reasoning 时全丢了——模型"读取不见"上一轮注入，
        # 导致重复调、重复发消息。
        for i, m in enumerate(messages):
            if m.get("role") == "assistant" and "reasoning_content" in m and i not in keep_set:
                m.pop("reasoning_content", None)
        return messages

    def _effective_reasoning_config(self) -> Mapping[str, Any] | None:
        """本次调用的深度配置：默认人的基本档；首轮速答覆盖只消费一次。

        跟随开着 → quick 档（2026-12-10 zhp「视觉跟随下关 think」：看图操作
        是高频短回合，每步等不起推理；退出跟随自然回基本档）。"""
        override = getattr(self, "_first_call_depth_pending", "")
        if override:
            self._first_call_depth_pending = ""
            return {**(self.reasoning_config or {}), "depth": override}
        try:
            # 预取器已经把「跟随开没开」读出来了就直接用（省一次 app.yaml 解析）；
            # 没预取（后台唤醒/跟随没开始）才真去读。
            pf = getattr(self, "_follow_pf", None)
            on = pf.mode_on() if pf is not None else None
            if on is None:
                from infrastructure.ai.vision_inline import follow_mode
                on = follow_mode(self.instance_id)[0]
            if on:
                return {**(self.reasoning_config or {}), "depth": "quick"}
        except Exception:
            pass
        return self.reasoning_config

    # ── 流式消费 + 语音提前播报（2026-10-28）─────────────────────────────────

    def _post_chat_stream(
        self,
        client: "httpx.Client",
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        on_response: "Callable[[], None] | None" = None,
    ) -> dict[str, Any]:
        """SSE 流式调用，组装回与非流式同构的响应 dict。

        - 逐行解析 data: {...} chunk；content / reasoning_content / tool_calls
          （按 index 累积 id/name/arguments 片段）全部归位到 message。
        - usage 从末尾 usage chunk 取（请求带 stream_options.include_usage；
          端点不给则计 0，_record_token_usage 对缺失 usage 已有容忍）。
        - 语音唤醒时对第一个工具调用（send_message）做 text 参数的
          按句提前 TTS（_maybe_voice_early_speak）。
        - on_response：响应头到了（对端开始回了）时叫一声——调用方据此分辨
          「还没开始回就断」和「回了一半才断」（见 llm_transport.is_dead_keepalive）。
        """
        stream_payload = self._protocol.stream_request_payload(payload)
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_slots: dict[int, dict[str, str]] = {}
        usage: dict[str, Any] = {}
        # 语音打断收声（2026-11-08）：流诞生时刻——只命中诞生之后置的收声闸
        # （打断→置闸→旧流命中 break；flush 后新回答流 born 晚于旧闸，不受牵连）
        import time as _time

        _born_at = _time.time()
        try:
            from infrastructure.config import get_app_instance_id

            _iid = get_app_instance_id() or ""
        except Exception:
            _iid = ""
        _cut = False
        _ev_n = 0
        _cut_check = None
        if _iid:
            try:
                from infrastructure.perception.voice_output import cut_signal_armed

                _cut_check = cut_signal_armed
            except Exception:
                _cut_check = None
        # <think> 标签流式剥离（跨 chunk 状态机）：content 形态思考不漏进正文
        from infrastructure.ai.providers import ThinkTagStreamSplitter
        _think = ThinkTagStreamSplitter()
        # 流式路 chunk 间隔超时（2026-12-08 18:42 实锤）：read=360 是给非流式
        # 「生成完才回第一个字节」定的；流式路复用它=服务端排队/挂死要等满
        # 360s 才超时重试，单执行体被挂 385s（DeepSeek 首字节零返回 6 分半，
        # zhp 连喊 5 次全排队）。SSE 语义下真正要管的是块间隔——正常生成
        # （含 reasoner 的 thinking）逐 token 吐字节，间隔秒级；60s 看不到任何
        # 字节=服务端异常，快速暴露走既有退避重试。请求级 timeout 覆盖
        # client 级（httpx 语义），非流式路的 360s 不受影响。
        _stream_read = float(__import__("os").getenv(
            "DIGITAL_LIFE_API_STREAM_READ_TIMEOUT", "60"))
        with client.stream(
            "POST", url, headers=headers, json=stream_payload,
            timeout=httpx.Timeout(
                connect=float(__import__("os").getenv("DIGITAL_LIFE_API_CONNECT_TIMEOUT", "5")),
                read=_stream_read,
                write=float(__import__("os").getenv("DIGITAL_LIFE_API_WRITE_TIMEOUT", "10")),
                pool=float(__import__("os").getenv("DIGITAL_LIFE_API_POOL_TIMEOUT", "5")),
            ),
        ) as response:
            if on_response is not None:
                on_response()
            if response.status_code >= 400:
                # 4xx 响应体入日志（2026-12-01 排障 400 Bad Request：httpx 默认
                # 异常只带 URL 不带 body，DeepSeek 的具体拒绝原因——超限/字段
                # 非法/工具 schema——全在 body 里。读一次即止，流式上下文安全。
                try:
                    _err_body = response.read().decode("utf-8", "replace")[:600]
                except Exception:
                    _err_body = "(body read failed)"
                logger.error(
                    "LLM HTTP %s body: %s | model=%s msgs=%d tools=%d",
                    response.status_code, _err_body,
                    stream_payload.get("model"),
                    len(stream_payload.get("messages") or []),
                    len(stream_payload.get("tools") or []),
                )
            response.raise_for_status()
            # 协议层产出统一流事件（text/reasoning/tool/usage），wire 差异
            # （OpenAI data: chunk vs Anthropic content_block_delta）收在
            # protocols.py；语音回调（思考流/按句提前 TTS）协议无关。
            for ev in self._protocol.iter_stream_events(response.iter_lines()):
                et = ev.get("type")
                # 收声检查点：每 16 个流事件查一次闸（≈200ms 粒度）。命中即
                # break——旧回答立刻闭嘴，插话事件走下一轮 wake（事件在队列，
                # rest 边界无丢失风险）。usage chunk 也计数，恒等频率。
                if _cut_check is not None:
                    _ev_n += 1
                    if _ev_n % 16 == 0:
                        try:
                            _cut = _cut_check(_iid, since_ts=_born_at)
                        except Exception:
                            _cut = False
                        if _cut:
                            logger.info(
                                "LLM stream voice-cut: 用户打断收声（已生成 %d 字符/%d 工具槽）",
                                len("".join(content_parts)), len(tool_slots),
                            )
                            break
                if et == "text_delta":
                    tr, tx = _think.feed(ev["text"])
                    if tr:
                        reasoning_parts.append(tr)
                        self._notify_voice_thinking_delta(tr)
                    if tx:
                        content_parts.append(tx)
                    # [观测] 三类首增量（文本/推理），缺失不记 0 —— turn_metrics
                    _tmf = getattr(self, "_tm_first", None)
                    if _tmf is not None:
                        if tr and "reasoning" not in _tmf:
                            _tmf["reasoning"] = time.monotonic()
                        if tx and "text" not in _tmf:
                            _tmf["text"] = time.monotonic()
                elif et == "reasoning_delta":
                    reasoning_parts.append(ev["text"])
                    self._notify_voice_thinking_delta(ev["text"])
                    # [观测] 推理类首增量
                    _tmf = getattr(self, "_tm_first", None)
                    if _tmf is not None and ev["text"] and "reasoning" not in _tmf:
                        _tmf["reasoning"] = time.monotonic()
                elif et == "tool_delta":
                    idx = int(ev.get("index") or 0)
                    slot = tool_slots.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                    if ev.get("id"):
                        slot["id"] = ev["id"]
                    if ev.get("name"):
                        slot["name"] = ev["name"]
                    frag = ev.get("args_frag") or ""
                    if frag:
                        slot["arguments"] += frag
                        self._maybe_voice_early_speak(idx, slot["name"], frag)
                    # [观测] 工具调用类首增量
                    _tmf = getattr(self, "_tm_first", None)
                    if _tmf is not None and (ev.get("name") or frag) and "tool" not in _tmf:
                        _tmf["tool"] = time.monotonic()
                elif et == "usage":
                    if isinstance(ev.get("usage"), dict) and ev["usage"]:
                        usage = ev["usage"]
        _tr_end, _tx_end = _think.finalize()
        if _tr_end:
            reasoning_parts.append(_tr_end)
            self._notify_voice_thinking_delta(_tr_end)
        if _tx_end:
            content_parts.append(_tx_end)

        message: dict[str, Any] = {"role": "assistant", "content": "".join(content_parts)}
        if reasoning_parts:
            message["reasoning_content"] = "".join(reasoning_parts)
        if _cut:
            # ── 打断收声组装（2026-11-08）──────────────────────────────
            # 纯文本流：已生成文本未出声，照常入库 + voice_cut 标记（前端
            # 可样式化为"被打断未播出"）。
            # 工具流（express prespeak 场景）：arguments 是半截 JSON 不可
            # 执行 → 丢 tool_calls，只回填"已出声前缀"（prespeak 字符数内）
            # 入库防丢账；未出声部分不伪装成已说。express 不派发=旧回答
            # 不会跨通道补发 ✓。
            finish = "voice_cut"
            if tool_slots:
                n_spoken = int(getattr(self, "_voice_prespeak_chars", 0) or 0)
                spoken = ""
                for _idx, slot in sorted(tool_slots.items()):
                    m = re.search(
                        r'"text"\s*:\s*"((?:[^"\\]|\\.)*)',
                        slot.get("arguments") or "",
                    )
                    if not m:
                        continue
                    raw = m.group(1)
                    try:
                        raw = json.loads('"' + raw + '"')
                    except Exception:
                        pass
                    spoken = raw[:n_spoken] if n_spoken > 0 else ""
                    break
                message = {"role": "assistant", "content": spoken}
                if reasoning_parts:
                    message["reasoning_content"] = "".join(reasoning_parts)
                tool_slots = {}
            self._notify_voice_reply_cut()   # 前端气泡标"被打断未播完"
            return {
                "choices": [{"message": message, "finish_reason": finish}],
                "usage": usage,
            }
        if tool_slots:
            message["tool_calls"] = [
                {
                    "id": slot["id"] or f"call_{idx}",
                    "type": "function",
                    "function": {"name": slot["name"], "arguments": slot["arguments"]},
                }
                for idx, slot in sorted(tool_slots.items())
            ]
        return {"choices": [{"message": message, "finish_reason": "tool_calls" if tool_slots else "stop"}], "usage": usage}

    def _notify_voice_thinking_delta(self, text: str) -> None:
        """语音会话：reasoning 增量下发（前端执行过程"他在想什么"实时流）。

        零侵入观测：非语音平台/无会话/推送失败都不影响生成主链路。
        """
        try:
            from domain.lifecycle.runtime_context import get_current_event_platform

            if (get_current_event_platform() or "") != "voice":
                return
            from infrastructure.config import get_app_instance_id
            from infrastructure.perception.web_voice import get_web_voice_hub

            get_web_voice_hub().notify_thinking_delta(get_app_instance_id() or "", text)
        except Exception:
            pass

    def _notify_voice_reply_cut(self) -> None:
        """语音收声（voice_cut）下发：前端在被打断的回复气泡上标"未播完"。

        零侵入：非语音平台/推送失败不影响收声主链路。
        """
        try:
            from domain.lifecycle.runtime_context import get_current_event_platform

            if (get_current_event_platform() or "") != "voice":
                return
            from infrastructure.config import get_app_instance_id
            from infrastructure.perception.web_voice import get_web_voice_hub

            get_web_voice_hub().push_json_event(
                get_app_instance_id() or "", {"type": "reply_cut"}
            )
        except Exception:
            pass

    def _notify_voice_reply_delta(self, text: str, fmt: str = "") -> None:
        """显示节点单源（2026-11-09 zhp"前端输出仅从显示节点吐"）：模型输出
        内容的句子边界推显示信号——气泡文本唯一活源（另一源=express 派发的
        agent_reply 全文收拢）。TTS 段落只管音频，不再携带显示职责 → 双吐
        根除（此前 tts_segment+agent_reply 双源喂气泡，打断迟到段复活气泡）。
        零侵入：非语音平台/推送失败不影响 prespeak 主链路。
        007 US1/T022：事件可携带 format（markdown 增量前端按 md 渲染）；
        缺省不带键=旧前端按纯文本处理。
        """
        try:
            from domain.lifecycle.runtime_context import get_current_event_platform

            if (get_current_event_platform() or "") != "voice":
                return
            from infrastructure.config import get_app_instance_id
            from infrastructure.perception.web_voice import get_web_voice_hub

            ev: dict = {"type": "reply_delta", "text": text}
            if fmt and fmt != "text":
                ev["format"] = fmt
            get_web_voice_hub().push_json_event(
                get_app_instance_id() or "", ev
            )
        except Exception:
            pass

    def _maybe_voice_early_speak(self, tool_index: int, name: str, args_fragment: str) -> None:
        """语音唤醒时，send_message 的 text 参数按句提前提交合成（B5b）。

        只处理第一个工具调用（语音回复场景它就是 express）；句子边界由
        TextFieldSentenceStream 判定。历史：2026-11-10 拍板"发送成功才播放"
        收口（当时双重播报靠收口止血、根因未除）；B5a 真机验过 master 合成
        路后，B5b 重开逐句发声，双重播报改为失败重试对账根治（dedup 账本
        跨 _chat 调用存活 + dispatch sent 回写，见 run_conversation 与工具
        分派处的注释）。reply_delta 显示流与回复起点标记照旧。"""
        if tool_index != 0 or name != "send_message":
            return
        try:
            from domain.lifecycle.runtime_context import get_current_event_platform

            if (get_current_event_platform() or "") != "voice":
                return
            # 分段投递缴械（2026-11-01）：用户还在说话（本轮 utterance 进行
            # 中，可能只是分段送出的 in_progress 事件唤醒的）——此时提前
            # 显示会撞上正在说话的用户。等终断段（事件不再带 in_progress）
            # 再上屏。
            try:
                from infrastructure.config import get_app_instance_id as _gai
                from infrastructure.perception.web_voice import get_web_voice_hub as _gwh

                _sess = _gwh()._session
                if (
                    _sess is not None
                    and _sess.instance_id == (_gai() or "")
                    and _sess.utterance_in_progress()
                ):
                    return
            except Exception:
                pass
            from infrastructure.ai.tool_stream import TextFieldSentenceStream

            # 缴械后同一 send_message 调用的后续 args 分片仍会进来——只喂流
            # 不再重建：重建会把 _voice_prespeak_chars/_voice_emitted_text 清零
            # （2026-12-08 实锤双重播报：customer:zhp_voice 被误判缴械后新分片
            # 重建流，dispatch 拿偏移 0 把已念全文重播一遍）。
            if getattr(self, "_voice_early_renounced", False):
                stream = self._voice_sentence_stream
                if stream is not None:
                    stream.feed(args_fragment)
                return

            if self._voice_sentence_stream is None:
                self._voice_sentence_stream = TextFieldSentenceStream()
                self._voice_reply_fmt = ""   # 007 US1/T022：format 嗅探定格（找到即不再变）
                # 本条消息的逐句提交账（随流重建而清零；跨调用存活的已念前缀
                # 在 _voice_spoken_text——失败重试的去重靠它，见 _early_speak_*）
                self._voice_emitted_text = ""
                self._voice_msg_spoke_any = False
                self._voice_prespeak_chars = 0
                self._voice_early_dead = False   # 提交失败置位：本条消息余下交给 dispatch 补播
                self._voice_early_renounced = False   # 新流=新 send_message 调用，缴械标记随流重置
                # 回复起点标记（2026-11-09 zhp 需求2）：此后所有段携带此刻=
                # 同一回复归属——用户提交后 armed 的新回复放行，提交前的旧
                # 回复尾巴作废（收货点裁决）。
                from infrastructure.perception.voice_output import mark_agent_reply_start

                mark_agent_reply_start()
                logger.info("voice early-speak armed (send_message streaming)")
            stream = self._voice_sentence_stream
            stream.feed(args_fragment)
            # format 嗅探（007 US1/T022）：只在 "text": 之前的原始前缀里找
            # "format":"…"——schema 里 format 先于 text 流出（T020），正文里
            # 出现 "format" 字样不会误判（那在 "text": 之后）。找到即定格。
            import re as _re

            if not getattr(self, "_voice_reply_fmt", ""):
                _args = stream.raw_args
                _tpos = _args.find('"text"')
                _head = _args[:_tpos] if _tpos >= 0 else _args
                _fm = _re.search(r'"format"\s*:\s*"(\w+)"', _head)
                if _fm:
                    self._voice_reply_fmt = _fm.group(1).lower()
            _fmt = getattr(self, "_voice_reply_fmt", "") or ""
            # 目标甄别（2026-10-30 多消息重复播放事故）：args 里出现非语音
            # 目标（chat_id=oc_xxx / channel=feishu:* 等）→ 立即缴械不再提前播。
            # 语音会话只播语音回复；发飞书的消息走飞书（模型偶尔会"语音可能
            # 没出声"就顺手飞书再发一遍——两次 express 都被念出来 = 重复）。
            # text 在 schema 里先于 chat_id 流出，首句可能已播（罕见、无害），
            # 甄别到就止损。多通道单调用（channels 数组含 voice）不受影响。
            import re as _re

            from domain.messages import is_voice_channel

            m = _re.search(r'"(?:chat_id|channel)"\s*:\s*"([^"]{0,64})', stream.raw_args)
            # 判据走 is_voice_channel 单一来源（2026-12-08 实锤修正）：旧内联
            # startswith("voice") 是 11-05 通道抽象前的复制品，漏了 customer:*_voice
            # 族——小满对主人语音的回复被误判缴械（本次双重播报第一半）。
            if m and m.group(1) and not is_voice_channel(m.group(1)):
                if self._voice_prespeak_chars or stream.emitted_chars:
                    logger.info("voice early-speak DISARMED (non-voice target %r after %d chars)",
                                m.group(1)[:24], stream.emitted_chars)
                # 缴械不再毁流清账：流留着让 dispatch flush_tail 收口，偏移
                # 账本原样交给 dispatch 对账（text[偏移:] 只补未念尾巴）。
                self._voice_early_renounced = True
                return
            # 逐句提交（B5b，2026-12-07）：句子完整即提交合成（经 master 合
            # 成路），首句出声时刻≈模型写完首句而不是整响应结束。11-10「发
            # 送成功才播放」的收口在此重开——当时靠收口止血的双重播报改由
            # 失败重试对账根治（dedup 账本 + dispatch sent 回写）。乐观播报
            # 语义=发送失败时已念内容不撤（已批）。判定门零改动：每句走同一
            # 发声出口过同一套门（is_tts_enabled/音色），起播判定仍在 master
            # 收货门里。
            # markdown 增量保留空白（T021：剥了空行/缩进，表格与代码块就碎）；
            # 纯文本分支逐行不变（strip=True 旧行为）
            for sentence, raw_end in stream.pop_sentence_units(strip=(_fmt != "markdown")):
                self._notify_voice_reply_delta(sentence, _fmt)
                self._voice_emitted_text = (getattr(self, "_voice_emitted_text", "") or "") + sentence
                # 失败重试去重（11-10 比亚迪双重播报第一半的根修）：重试的
                # LLM 流会重发同一段 text——与本回复已念前缀对得上的句子直接
                # 跳过，只有真正的新内容才出声。已出声不撤（语音形态固有）。
                if (getattr(self, "_voice_spoken_text", "") or "").startswith(self._voice_emitted_text):
                    self._voice_msg_spoke_any = True
                    self._voice_prespeak_chars = raw_end   # raw 句界，与 text[offset:] 严格对齐
                    continue
                if getattr(self, "_voice_early_dead", False) or not _early_speak_enabled() \
                        or _fmt == "markdown" or len(self._voice_emitted_text) > _EARLY_SPEAK_CHAR_CAP:
                    continue
                if self._early_speak_submit(sentence):
                    self._voice_msg_spoke_any = True
                    self._voice_prespeak_chars = raw_end
                else:
                    # 提交失败：偏移停在最后一句已念句界（继续推进会把没念
                    # 的内容切进已念前缀）；后续句子不再逐句提交，整段留给
                    # dispatch 补播（express 路：尾巴或长文守卫接手）。
                    self._voice_early_dead = True
        except Exception:
            logger.debug("voice early-speak skipped", exc_info=True)

    def _early_speak_submit(self, sentence: str) -> bool:
        """逐句提交合成（B5b；B5a 后=经 master 合成路，豆包流式逐句点亮）。

        与 express 全量路同一套参数解析（voice/rate/iid）与同一发声出口——
        起播判定仍在 master 收货门里，本函数只是把「何时提交」从工具执行
        时刻提前到句子生成完成时刻。返回是否提交成功：失败不重试，账本不
        推进（该句留给 dispatch 补播），调用方置 _voice_early_dead 停手。"""
        try:
            from infrastructure.config import get_app_instance_id as _gai
            from infrastructure.perception.voice_output import (
                get_tts_voice as _gtv,
                is_tts_enabled as _ite,
                speak as _speak,
            )
            from infrastructure.perception.web_voice import web_tts_rate, web_tts_voice

            iid = _gai() or ""
            if not _ite(iid):
                return False
            voice = web_tts_voice(iid) or _gtv(iid)
            if not voice:
                return False
            if not _speak(sentence, voice=voice, rate=web_tts_rate()):
                logger.info("early-speak submit rejected (seq gate), falls to dispatch: %s", sentence[:24])
                return False
            self._voice_spoken_text = (getattr(self, "_voice_spoken_text", "") or "") + sentence
            return True
        except Exception:
            logger.debug("early speak submit failed", exc_info=True)
            return False

    @contextmanager
    def _stage(self, name: str):
        """组装分段计时（观测性，2026-12-08 zhp 拍板）：累计本调用内 name 段毫秒。

        账本在 _chat 入口清零（每次调用一份账），「LLM call」行旁落一行
        wake assemble timing 汇总（按耗时降序）。当日取证背景：唤醒组装
        2~7s 成串但 payload 仅 12k、零网络调用、纯本地，日志无法再拆归
        属——本埋点是拆它的眼睛。零行为变化，异常绝不外漏。"""
        import time as _t

        # 量「一小段过了多久」用 perf_counter：Python 3.12 在 Windows 上 monotonic 走的是
        # 约 15.6ms 一跳的时钟（GetTickCount64），十几毫秒的段量出来是 0（2026-12-12
        # 云端首跑实锤）；perf_counter 才是高精度的那个，macOS/Linux 上两者同一个时钟
        _t0 = _t.perf_counter()
        try:
            yield
        finally:
            try:
                book = getattr(self, "_stage_times", None)
                if book is not None:
                    book[name] = book.get(name, 0.0) + (_t.perf_counter() - _t0) * 1000
            except Exception:
                pass

    def _chat(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        self._stage_times = {}   # 每次调用一份账（_stage 累计；LLM call 行旁汇总）
        # 唤醒毫秒账（2026-12-23）：记「首次 _chat 入口」这个点——同一 wake 里
        # 后续工具轮再进来不重复记（ledger.mark 同名只留第一个）。
        try:
            from domain.lifecycle import wake_legs as _wl

            _wl.mark("chat")
        except Exception:
            pass
        with self._stage("signalled"):
            consumed_normal = self._inject_signalled_events(messages)
        with self._stage("due_db"):
            consumed_normal = self._inject_due_db_events(messages) or consumed_normal
        with self._stage("recall"):
            self._inject_entity_recall(messages)
        # 孤儿 recall 裁剪：每次调用前跑（不等 inject 触发）。
        # 接续回灌的孤儿在 inject 首次触发前会随每次调用重复计费
        # （实测 wake_3311 修复后 call 序列仍带 48 孤儿——旧位置在
        # inject 内，触发条件没到就一直烧）。
        with self._stage("prune"):
            self._prune_orphan_recalls(messages)
        # 操作现场的经验联想（DL_OP_RECALL=1 才启用，关=立即返回）。
        # 放在文字联想与孤儿裁剪之后：它注入的那一对不再被文字道当成新消息扫进去；
        # 文字道已经带过的经验这里不再带。
        # 2026-12-23：补进分段账（此前没包，慢在这里也看不出来）。
        with self._stage("op_recall"):
            self._inject_op_recall(messages)
        url = self._chat_url()
        headers = self._protocol.headers(self.api_key)
        # 两层压缩串联（计时包衰；2026-12-08 zhp 口径修正）：1. _compact_old_tool_messages
        # ——工具行就地压成指针；2. _maybe_compress_messages ——按 CMP 之后的真实
        # 体量判定叙事折叠/兜底阀（旧序先按 raw est 判定，巨石工具结果把 est 顶爆
        # → 每轮误触发折叠+砸阀）。tools schema 属永不压缩的硬成本，长度在此量好
        # 传入，触发判定只看「可压部分是否超预算余量」。两者都只改 payload、DB 不动。
        with self._stage("tools_def"):
            _tool_defs = registry.get_definitions(self._full_schema_tools(), quiet=True)
            _tools_chars = len(json.dumps(_tool_defs, ensure_ascii=False))
        # ── 低频工具索引块（2026-12-01 zhp 任务5）────────────────────────
        # 注入语义与近期经历一致：每次新唤醒重新计算注入，同醒去重
        # （agent 每 wake 新建，_tool_index_shown 旗标随实例天然复位）。
        # 不进 system prompt——面每醒会变（用量晋升/授予），动态内容进 system
        # 会破坏跨醒共享前缀（见 system_prompts 头注纪律）。贴进内存消息
        # （见 _attach_tool_index），所以排在压缩之前。
        with self._stage("tool_index"):
            self._attach_tool_index(messages)
        with self._stage("compress"):
            _compressed = self._maybe_compress_messages(
                self._compact_old_tool_messages(messages),
                system_prompt=None, ref_context=None,
                tools_chars=_tools_chars,
            )
        payload: dict[str, Any] = {
            "model": self.model,
            # 注意力分层（2026-12-01 zhp 任务5）：tools 只装 full schema 面
            # （常驻核心∪通行证∪近期高频），低频授权工具走索引块+tool_more。
            "messages": _compressed,
            "tools": _tool_defs,
        }
        # ── 最终 payload 清洗（必须在压缩之后）────────────────────────────
        # 2026-09-21 zero 案例：清洗曾放在压缩前——两层压缩会删父 assistant
        # 留 tool 结果，清理后重新制造孤儿头顶 → GLM 1214 → 400 退避死循环
        # （15:20 实测：清洗剪 18 条、压缩再造 2 条、发出仍脏）。段折叠偶然
        # 产出干净头才自愈。因此清洗必须作为最后一道工序，作用于最终 payload。
        with self._stage("sanitize"):
            _sanitize_payload_messages(payload["messages"])
        # ── 发布模型可见上下文（2026-12-12 zhp）────────────────────────────
        # 压缩+清洗之后的 payload 就是模型这次真正看到的。工具分派时读它来判断
        # "某条工具结果还在不在模型的可见上下文里"（rest 睡前提示卡：被压成 {CMP}
        # 指针 = 模型已看不到卡 → 重新弹卡）。只存行引用，不改 payload。
        with self._stage("publish_ctx"):
            _pub_sid = getattr(self, "_model_ctx_session_id", "")
            if _pub_sid:
                from domain.lifecycle.runtime_context import set_model_context

                set_model_context(_pub_sid, payload["messages"])
        # ── 图片直传（2026-11-06 ⑤，zhp"直传得看模型类型"）────────────────
        # 本 wake 事件带图片附件 + 型号支持识图（model.vision_inline=auto 按
        # 名单/on 强制/off 关闭）→ 把 wake prompt 那条 user 消息从纯文本
        # 升级为 OpenAI 兼容 content-parts（text + image_url data URL）。
        # 无图片或型号不支持时零改动（payload 字节不变，prefix cache 不破）；
        # 不支持的图走原 sense_image 提示兜底，两路互斥不重复。
        with self._stage("inline_img"):
            self._apply_inline_images(payload)
        # ── 图片不常驻（2026-12-24 zhp「画面只有实时有用，没有视觉残留」）──
        # 只留最近 N 张真图，更早的换文字占位（带 vision_id 可重看）。
        with self._stage("img_retire"):
            self._retire_old_images(payload)
        # ── 视觉跟随（2026-11-14 zhp：源与模式解耦）──────────────────────
        # 模式开 + 脑子具备视觉 → 源（desktop/摄像头…）的当前帧贴到消息末尾。
        # wire 层临时 user 消息不落库：每轮都是注入时刻抓的当下帧（即时性），
        # 历史零积累（成本恒定每轮一图）。源经注册表取（vision_inline）。
        with self._stage("follow"):
            self._apply_follow_frame(payload)
        # provider 是模型知识的唯一家园 —— reasoning_effort / tools 格式
        # / extra_body 这些"按家族差异"的字段全部由 provider.customize_payload 决定，
        # agent.py 不识别"现在是 GLM 还是 o1 还是 Claude"。
        # 之前硬编码 `payload["reasoning_effort"] = effort` 被 cargo 推进来——对
        # o1 会 400 Bad Request，对 Claude/DSt 不识别但被静默忽略。
        #
        # 思考深度 = 这个人的基本档（reasoning_config.depth，来自 agent.reasoning_depth），
        # 每次调用都一样；运行时不再有快答/升档/卡住兜底等场景规则，也不做端点
        # 400 自学映射（2026-10-20 zhp 定稿：一个人一个档位，动态性归模型内部）。
        # 例外（2026-11-29 zhp「事件首轮不思考，后续执行要思考」，由 10-28 的
        # 语音例外扩到所有事件）：first_call_depth 让本 wake 第一次调用降档速答
        # ——先应一声，首答延迟是硬伤；之后的调用回基本档（干活可以思考）。
        with self._stage("customize"):
            reasoning_config = self._effective_reasoning_config()
            payload = self._provider.customize_payload(
                payload,
                reasoning_config=reasoning_config,
            )
        logger.info(
            "LLM call depth=%s reasoning_effort=%s protocol=%s",
            (reasoning_config or {}).get("depth", "-"),
            payload.get("reasoning_effort", "-"),
            self._protocol.name,
        )
        # 组装分段账（观测性，2026-12-08）：按耗时降序落一行；pre=run_conversation
        # 进入到首次 _chat 的前置段（本 wake 首调才有意义，辅助调用沿用旧值）。
        _stages = getattr(self, "_stage_times", None) or {}
        if _stages:
            _top = sorted(_stages.items(), key=lambda kv: -kv[1])
            logger.info(
                "wake assemble timing: pre=%.0fms %s",
                getattr(self, "_entry_ms", 0.0) or 0.0,
                " ".join(f"{k}={v:.0f}ms" for k, v in _top),
            )
        # ── wire 化（2026-11-07 协议层）：内部 OpenAI 形状 → 协议 wire payload。
        # OpenAI 协议下字节序不变（model/messages/tools 先、家族字段随 update
        # 追加=原序）；anthropic 协议做 system 抽顶/tool_result 归并/工具 schema
        # 翻译。dump 的必须是 wire——那是"模型实际收到的"ground truth。
        payload = self._protocol.build_payload(
            model=self.model,
            messages=payload.get("messages") or [],
            tools=payload.get("tools") or [],
            extra={k: v for k, v in payload.items()
                   if k not in ("model", "messages", "tools")},
        )
        # 执行过程观测：语音会话前端显示"思考中（第 N 轮）"
        # voice_obs_iid 同时供流式 reasoning 增量（_post_chat_stream）与
        # 思考收尾（本次调用 return 前）使用——平台判定只做一次。
        voice_obs_iid = ""
        try:
            from domain.lifecycle.runtime_context import get_current_event_platform

            if (get_current_event_platform() or "") == "voice":
                from infrastructure.config import get_app_instance_id
                from infrastructure.perception.web_voice import get_web_voice_hub

                voice_obs_iid = get_app_instance_id() or ""
                if voice_obs_iid:
                    get_web_voice_hub().notify_tool_event(
                        voice_obs_iid, "__thinking__", "start",
                        {"round": (getattr(self, "_call_seq", 0) or 0) + 1}, None,
                    )
        except Exception:
            pass
        if not payload["tools"]:
            payload.pop("tools")
        # 工具面快照：分派闸用（见 wake 循环 dispatch 前的拦截）。
        # wire 后工具形状按协议分叉：OpenAI=function.name / anthropic=name
        self._payload_face = {
            (t.get("function") or {}).get("name") or t.get("name")
            for t in (payload.get("tools") or [])
            if isinstance(t, dict)
        }
        # ── 在 HTTP POST 之前 dump payload —— 这是"模型实际收到的"原始 input ──
        # 关键修正：旧 _dump_llm_input 在 agent.py L170 调用（_chat 之前），
        # 漏掉了 _chat 内部的两步——
        #   1) _inject_signalled_events（mid-session wake_signal 注入）
        #   2) _inject_entity_recall（实体记忆召回注入）
        # 也漏掉了 _maybe_compress_messages / _compact_old_tool_messages 压缩结果，
        # 以及 _provider.customize_payload 加的 reasoning_effort 等模型特定字段。
        # 这些都对模型决策有实质影响——dump 必须在 POST 之前、payload 完整成型后做。
        # 这一份是 ground truth：任何"模型为什么这样做"的问题都能从这里溯因。
        self._dump_llm_payload(payload)
        # 唤醒毫秒账：payload 成型（=可以发了）。从这一点到真发请求之间只剩
        # 本地几件小事（inflight 标记），量出来才知道是不是真为 0。
        try:
            from domain.lifecycle import wake_legs as _wl

            _wl.mark("payload")
        except Exception:
            pass

        # ── 流式（2026-10-28 落地）───────────────────────────────────────────
        # provider 声明 supports_stream 且未被 env 关闭 → SSE 流式消费：
        #   1) read 超时从"整次生成"退化为"chunk 间隔"（360s 长生成不再怕超时）
        #   2) 语音唤醒时 send_message 的 text 参数边生成边按句提前 TTS
        #      （_maybe_voice_early_speak / infrastructure/ai/tool_stream.py）
        # 消费端把 SSE 组装回与非流式完全同构的响应 dict，下游零改动。
        self._voice_prespeak_chars = 0
        self._voice_prespeak_spoken = 0   # 已提前念出的字数（长文封顶用）
        self._voice_sentence_stream = None
        self._voice_early_renounced = False   # 非语音目标缴械标记（见 _maybe_voice_early_speak）
        # 回复起点（2026-11-09 zhp"整段未播"根修）：每轮 LLM 生成开始即标记，
        # early-speak 流式与 express 全量两条 TTS 路径的段都带本轮起点——
        # 只在 armed 标记会漏全量路径（其段带上一轮旧起点→被旧尾巴作废整条拦光）
        try:
            from infrastructure.perception.voice_output import mark_agent_reply_start

            mark_agent_reply_start()
        except Exception:
            pass
        use_stream = (
            bool(getattr(self._provider, "supports_stream", False))
            and __import__("os").getenv("DIGITAL_LIFE_LLM_STREAM", "1") != "0"
        )

        # timeout 拆分 — 历史 BUG: scalar timeout=300 在所有生命周期(connect/read/pool)
        # 都给 5 分钟,导致一次 GLM 推理卡死会阻塞整个 wake 几十分钟。现拆细:
        # - connect/pool: 5s(GLM TLS 握手本身 50ms,5s 足够发现网络断裂)
        # - write: 10s(payload 上传不会超过几 MB,够用)
        # - read: 360s(非流式 POST——GLM 生成完才回第一个字节。S07/S08 类长文档
        #   阶段单次响应要写数千字产物,晚高峰实测 >180s 必超时,且重试=从头再
        #   生成→再超时→3 次耗尽 worker exit 1(2026-10-08 沈总 case 实测)。
        #   360s 覆盖 5K+ token 生成,仍远低于 stale(1800s)/zombie(600s) 状态机阈值。
        #   结构性修法是改流式(超时只管 chunk 间隔),待做。)
        os_env = __import__("os").getenv
        http_timeout = httpx.Timeout(
            connect=float(os_env("DIGITAL_LIFE_API_CONNECT_TIMEOUT", "5")),
            read=float(os_env("DIGITAL_LIFE_API_READ_TIMEOUT", "360")),
            write=float(os_env("DIGITAL_LIFE_API_WRITE_TIMEOUT", "10")),
            pool=float(os_env("DIGITAL_LIFE_API_POOL_TIMEOUT", "5")),
        )
        import time as _time
        last_error = None
        # 网络错误（timeout/conn reset）与 429 限流用两套独立的退避序列：
        # - 网络错误：10s/20s/40s（缩短；GLM 推理超时多半是单次抖动，不需要长退避）
        # - 429：5s/10s/20s，且优先尊重 Retry-After 头。GLM 账号级 QPM 限流是瞬时的，
        #   长退避会让一次正常唤醒变成 60s 起跳；而 429 退避几秒后重试基本就放行。
        # 历史 BUG：429 落到 `except Exception: raise` 立即抛出 → 整轮唤醒判失败 →
        # scheduler 标 BLOCKED "retry in 5 min" → 用户感觉消息发出去后"好久才响应"。
        # 历史 BUG2：网络错误 60s/120s/120s 退避 + read timeout 300s = 一次抖动让 wake
        # 卡 500 秒以上 → 僵尸 wake 占 instance lock，后续 wake 全部 skipped。
        # 历史 BUG3 (alpha #1181/#1182)：read=90s × 3 次重试 + 10/20/40s 退避 ≈ 340s，
        #   与 cron 硬编码的 300s stale 阈值同量级,长推理必然边对边相撞。修法是
        #   ① read 提到 180s(见上) ② 重试上限改 env ③ 本函数加单 call wall-clock 总
        #   预算,结构上保证单次 LLM 调用链在 240s 内自我终结,永远低于 stale 阈值。
        MAX_NET_RETRIES = int(os_env("DIGITAL_LIFE_LLM_MAX_NET_RETRIES", "3"))
        MAX_429_RETRIES = int(os_env("DIGITAL_LIFE_LLM_MAX_429_RETRIES", "3"))
        # 单次 _chat(含全部重试)的 wall-clock 总预算。
        # 默认 480s:容纳一次 read=360 的长文档生成 + 一轮退避重试,又远低于
        # cron stale(1800s)/zombie(600s),让重试链先于状态机兜底自我终结。
        # GLM 健康 9 成 < 60s 返回,这只拦截灾难性网络/限流场景,正常推理不受影响。
        LLM_CALL_MAX_DURATION_S = float(os_env("DIGITAL_LIFE_LLM_CALL_MAX_DURATION", "480"))
        net_attempts = 0
        retry_429_attempts = 0
        # 热连接被对端收走（零字节断线）的当场重发只用一次：见 llm_transport 规矩 3。
        stale_resent = False
        _call_start = _time.time()
        # [观测] turn_metrics 暂存（infrastructure/ai/turn_metrics.py 消费，
        # _record_token_usage 落账）：本轮调用起点 / 首增量桶 / 重试计数。
        # 只写旁路属性，不改任何行为；写失败由 emit 侧静默兜底。
        self._tm_t0 = _time.monotonic()
        self._tm_first = {}
        self._tm_retry_429 = 0
        self._tm_retry_net = 0
        # 生成中标记：LLM 调用起止跨进程可见（status.py 据此区分"长生成"与"真卡住"）。
        # 只写 start_ts、无需清理——start 晚于最后 turn 即在生成，早于即已完成。
        try:
            from infrastructure.config import get_app_instance_id, resolve_runtime_dir

            _iid = get_app_instance_id()
            _inflight_marker = (resolve_runtime_dir(_iid) / "data" / ".llm_inflight") if _iid else None
            if _inflight_marker:
                _inflight_marker.parent.mkdir(parents=True, exist_ok=True)
                _inflight_marker.write_text(str(_time.time()))
        except Exception:
            _inflight_marker = None
        while True:
            guard: PreemptGuard | None = None
            conn_reused = False
            _responding = [False]      # 对端已经开始回（流式路：响应头到了）
            try:
                # 连接保温（2026-12-25，见 llm_transport 模块说明）：借一个 client，
                # 用完健康才还。借出期间它是这次调用独占的——下面的看门狗和看护
                # 掐的都是它，池里别的连接不受牵连。
                with llm_transport.lease(
                    lambda: httpx.Client(timeout=http_timeout, limits=llm_transport.limits())
                ) as _lease:
                    client = _lease.client
                    conn_reused = _lease.reused
                    # 墙钟预算强制执行看门狗（2026-11-12 61s 卡顿案根修）：
                    # 下方 elapsed 预算只在重试间隙「检查」——请求不返回就永远
                    # 轮不到检查。stdout.log 实证 6 次黑洞挂死（14914s/15251s/
                    # 25610s…最长 ≈7h，11-09 凌晨三实例同时挂 4~7h）：ark 等网关
                    # 周期性下发心跳字节，httpx read timeout 的计时器被逐字节
                    # 重置，360s 读超时从未打响 → 挂死轮次握实例锁几十分钟，
                    # 后续 wake 全部 skipped，用户体感「卡死」。
                    # 修法：预算到点由 Timer 线程强制 client.close()，在飞读立即
                    # 抛错 → 走既有网络异常分支 → elapsed 预算检查 raise → 轮次
                    # 失败、锁释放。结构上兑现本函数注释承诺的「单次调用链 480s
                    # 内自我终结」。
                    _wd = threading.Timer(
                        max(LLM_CALL_MAX_DURATION_S - (_time.time() - _call_start), 5.0),
                        _force_close_client, (client,),
                    )
                    _wd.daemon = True
                    _wd.start()
                    # LLM 节点抢占（response_policy.preempt_kinds，zhp 2026-11-16
                    # 定模型）：清单内有模型没见过的新事件在等，这次在飞调用就
                    # 必须结束——外层工具循环 catch ChatCancelled 后重拼重请求。
                    # 看护的契约见 llm_call_guard.PreemptGuard：守到调用真结束
                    # （够不着连接就等它建好再掐，不关连接池），发包前主人再看
                    # 一眼队列。上面的墙钟 Timer 是另一条出口，互不相干。
                    if (self._cancel_event is not None
                            and not getattr(self, "_preempt_disabled", False)):
                        if self._cancel_event.is_set():
                            # fire 落在工具节点间隙：本轮 payload 已由 _chat 开头
                            # 的软注入携带新事件，消费这次重拼意图即可——不弃本
                            # 调用（否则已 set 的事件把后续每轮空烧到自禁）。
                            self._cancel_event.clear()
                        else:
                            _watch_kinds = frozenset(
                                str(k) for k in (self.preempt_kinds or []) if str(k).strip()
                            )
                            guard = PreemptGuard(
                                instance_id=self.instance_id,
                                cancelled=self._cancel_event.is_set,
                                has_new_event=lambda: self._oldest_unseen_preempt_event(
                                    _watch_kinds
                                ),
                            )
                            guard.start(client)
                    try:
                        if guard is not None and guard.stale_before_send():
                            logger.info("LLM preempt cut: dropped before send")
                            raise ChatCancelled(
                                "preempt: preempt_kinds 内新事件在等，发包前放弃本次调用重拼"
                            )
                        # 唤醒毫秒账：真发请求（同名只留第一个——重试不重复记）
                        try:
                            from domain.lifecycle import wake_legs as _wl

                            _wl.mark("post")
                        except Exception:
                            pass
                        if use_stream:
                            data = self._post_chat_stream(
                                client, url, headers, payload,
                                on_response=lambda: _responding.__setitem__(0, True),
                            )
                        else:
                            response = client.post(url, headers=headers, json=payload)
                            response.raise_for_status()
                            # 协议归一化（anthropic wire → OpenAI 形状；openai 原样）
                            data = self._protocol.parse_response(response.json())
                    finally:
                        _wd.cancel()
                        if guard is not None:
                            guard.finish()
                    choice = (data.get("choices") or [{}])[0]
                    _msg = choice.get("message") or {}
                    # Layer 1（存）：provider 提取 reasoning 文本，挂回 message dict。
                    # 下游 _append_message 透传它写入 messages.reasoning 列。
                    try:
                        _reasoning = self._provider.extract_reasoning(_msg)
                        if _reasoning:
                            _msg = dict(_msg)
                            _msg["reasoning"] = _reasoning
                    except Exception:
                        pass
                    # <think> 标签内嵌解析（2026-11-07 zhp"think 的解析方式"）：
                    # content 形态（DeepSeek R1 系/Qwen3/小厂端点）剥离——思考
                    # 归 reasoning，不漏进正文念给用户听。正式端点无此形态，幂等。
                    _c = _msg.get("content")
                    if isinstance(_c, str) and "<think>" in _c:
                        from infrastructure.ai.providers import split_think_content
                        _tr, _rest = split_think_content(_c)
                        if _tr:
                            _msg = dict(_msg)
                            _msg["content"] = _rest
                            _msg["reasoning"] = ((_msg.get("reasoning") or _msg.get("reasoning_content") or "")
                                                 + ("\n" if _msg.get("reasoning") or _msg.get("reasoning_content") else "")
                                                 + _tr).strip()
                # 执行过程观测：思考结束（语音前端思考卡收尾，带本轮 reasoning 全文）
                if voice_obs_iid:
                    try:
                        from infrastructure.perception.web_voice import get_web_voice_hub

                        get_web_voice_hub().notify_thinking_end(
                            voice_obs_iid,
                            _msg.get("reasoning_content") or _msg.get("reasoning") or "",
                        )
                    except Exception:
                        pass
                return {"message": _msg, "raw": data, "_consumed_normal": consumed_normal}
            except httpx.HTTPStatusError as e:
                if e.response.status_code == 429:
                    # 账号级熔断：收到 429 立即 trip（按 api_key 分区，跨实例共享）。
                    # 用本次响应的 Retry-After 解析熔断时长。trip 的 upsert 保护保证
                    # 只有更长的退避才覆盖，所以即使每次重试都 trip 也不会错误缩短恢复时间。
                    # 这让同 key 的其它实例子进程（cron & _wake_or_inject）下次能读到熔断
                    # 状态而停止打 API，把账号级限流从"每实例各自撞墙"变成"一起暂停"。
                    self._trip_circuit_breaker(e.response)
                    # 记一笔 429 时序点（token 不计，前端按 kind=llm_call_429 计次数）。
                    # 每次撞墙都记（连同重试），反映真实限流压力。失败吞掉不阻断重试链。
                    try:
                        from infrastructure.budget.token_tracker import get_token_tracker
                        from infrastructure.config import get_app_instance_id
                        get_token_tracker().record(
                            instance_id=get_app_instance_id() or "",
                            input_tokens=0, output_tokens=0, total_tokens=0,
                            session_id=self.session_id or "",
                            kind="llm_call_429",
                            model=str(self.model or ""),
                        )
                    except Exception:
                        pass
                    if retry_429_attempts < MAX_429_RETRIES:
                        retry_429_attempts += 1
                        self._tm_retry_429 = getattr(self, "_tm_retry_429", 0) + 1  # [观测]
                        # 优先尊重 Retry-After 头（秒）。GLM 实际不一定带，给默认值兜底。
                        delay = 5 * (2 ** (retry_429_attempts - 1))  # 5 / 10 / 20
                        ra = e.response.headers.get("Retry-After") or e.response.headers.get("retry-after")
                        if ra:
                            try:
                                delay = max(2, min(float(ra), 30.0))
                            except ValueError:
                                pass  # 也可能是 HTTP date 格式，忽略走默认退避
                        # Wall-clock 兜底:总预算耗尽就不再 sleep 重试,直接抛出,
                        # 让 scheduler 的事件级退避(delay_pending_events)接管 — 避免
                        # 单次 wake 卡在 LLM 重试链里逼近 cron stale 阈值。
                        elapsed = _time.time() - _call_start
                        if elapsed + delay > LLM_CALL_MAX_DURATION_S:
                            logger.warning(
                                "LLM API 429 wall-clock budget exhausted "
                                "(elapsed=%.1fs + delay=%.1fs > %.0fs, net=%d/429=%d) — raising",
                                elapsed, delay, LLM_CALL_MAX_DURATION_S,
                                net_attempts, retry_429_attempts,
                            )
                            raise
                        logger.warning(
                            "LLM API 429 Too Many Requests (try %d/%d), backing off %.1fs",
                            retry_429_attempts, MAX_429_RETRIES, delay,
                        )
                        _time.sleep(delay)
                        continue
                    logger.warning(
                        "LLM API 429 retry budget exhausted (%d/%d) — raising",
                        retry_429_attempts, MAX_429_RETRIES,
                    )
                # 400 点名 reasoning_effort = 端点值域与家族声明表不一致（如 newapi
                # 只认 low/high/max）。不自愈、不换档重试——响一次，配置里
                # model.reasoning_depth_map 覆盖该档后下次唤醒即对（自学映射会把
                # 配置错误藏起来，2026-10-20 退役）。
                if (
                    e.response.status_code == 400
                    and isinstance(payload.get("reasoning_effort"), str)
                    and "reasoning_effort" in e.response.text
                ):
                    logger.error(
                        "LLM API 400 rejects reasoning_effort=%s (depth=%s) at %s — "
                        "declare model.reasoning_depth_map.%s in config for this endpoint",
                        payload.get("reasoning_effort"),
                        (self.reasoning_config or {}).get("depth", "-"),
                        url,
                        (self.reasoning_config or {}).get("depth", "standard"),
                    )
                # 非 429 的 HTTPStatusError（5xx / 4xx）直接抛出，保持原行为。
                raise
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as e:
                if guard is not None and guard.abort:
                    # 抢占断流（见 llm_call_guard.PreemptGuard）：在飞调用被看护
                    # 掐断，外层工具循环 catch ChatCancelled 后重拼新事件重新请求。
                    logger.info("LLM preempt cut: in-flight call ended by %s", type(e).__name__)
                    raise ChatCancelled(
                        "preempt: preempt_kinds 内新事件到达，放弃在飞调用重拼"
                    ) from e
                # 热连接被对端收走：请求发出去了、对端还没开始回连接就断了 = 请求没被
                # 处理。换新连接当场重发一次（不退避、不计重试），预算不够才不重发。
                # 看护掐断的也是这句原文，所以必须排在上面 guard.abort 之后。
                if (conn_reused and not stale_resent
                        and llm_transport.is_dead_keepalive(e, responding=_responding[0])
                        and (_time.time() - _call_start) + 5.0 < LLM_CALL_MAX_DURATION_S):
                    stale_resent = True
                    logger.info(
                        "LLM conn: keep-alive stale (no response bytes), "
                        "resending on a fresh connection: %s", e,
                    )
                    continue
                last_error = e
                net_attempts += 1
                self._tm_retry_net = getattr(self, "_tm_retry_net", 0) + 1  # [观测]
                if net_attempts < MAX_NET_RETRIES:
                    delay = 10 * (2 ** (net_attempts - 1))  # 10 / 20 / 40
                    # Wall-clock 兜底,同 429 分支语义。
                    elapsed = _time.time() - _call_start
                    if elapsed + delay > LLM_CALL_MAX_DURATION_S:
                        logger.warning(
                            "LLM API network error wall-clock budget exhausted "
                            "(elapsed=%.1fs + delay=%.1fs > %.0fs, net=%d) — raising: %s",
                            elapsed, delay, LLM_CALL_MAX_DURATION_S,
                            net_attempts, e,
                        )
                        raise last_error  # type: ignore[misc]
                    logger.warning(
                        "LLM API network error (attempt %d/%d), retrying in %ds: %s",
                        net_attempts, MAX_NET_RETRIES, delay, e,
                    )
                    _time.sleep(delay)
                    continue
                raise last_error  # type: ignore[misc]
        # unreachable

    def _trip_circuit_breaker(self, response: "httpx.Response") -> None:
        """收到 429 时触发账号级熔断（按 api_key 分区，跨进程共享）。

        综合 Retry-After 头 + 响应体 ``error.code`` 决定熔断时长：
          - 余额不足/套餐失效（code 1113/1314/1311）→ 拉到 MAX（等也没用，
            充值前重试必败，长熔断避免反复刷 expires_at）。
          - 限流（code 1302/1305/...）→ 沿用 Retry-After 头。
          - 未知 code → 保守沿用 Retry-After / 默认窗口。
        写入共享 circuit_breaker.db（WAL，跨进程可见）。同 key 的其它实例
        下次在 cron / _wake_or_inject / _chat 入口读到熔断即停止打 API。

        自身故障必须 swallow——熔断是保护机制，不能让它的 DB 写失败把一次
        正常的 429 重试链改成抛异常（同 _record_token_usage 的 swallow 策略）。
        """
        try:
            from infrastructure.budget.circuit_breaker import (
                trip, resolve_retry_after_for_429,
            )
            ra = response.headers.get("Retry-After") or response.headers.get("retry-after")
            # 解析 body 的 error.code 做硬/软故障分类（429 状态码本身无法区分）
            body: Any = None
            try:
                body = response.json()
            except Exception:
                body = response.text or None
            retry_after_sec, reason = resolve_retry_after_for_429(
                retry_after_header=ra,
                response_body=body,
            )
            trip(
                self.api_key or "",
                retry_after_sec=retry_after_sec,
                instance_id=self.instance_id or "",
                reason=reason,
            )
        except Exception as exc:
            logger.debug("circuit breaker trip failed: %s", exc)

    def _record_token_usage(self, raw_response: dict[str, Any] | None) -> None:
        """从 LLM API 返回的 usage 字段累加 token 用量。

        - self.session_input_tokens / session_output_tokens：本 session 累计
          （结束后由 scheduler 读走写回 sessions.input_tokens/output_tokens）
        - 顺手 record 到 TokenUsageTracker —— 预算闸门和前端展示都依赖它

        历史背景：response.usage 一直被 `_chat` 调用方丢弃，导致
        sessions 表的 token 列长期为 NULL，预算闸门无从
        落地。这里接线回来，保留兼容性（usage 缺失只 debug 日志，不抛错）。
        """
        if not raw_response:
            return
        usage = raw_response.get("usage") or {}
        if not isinstance(usage, dict):
            return
        # [观测] 单次请求观测流水（append-only JSONL，口径见 turn_metrics.py
        # 模块头）。旁路账本：任何异常静默吞掉，不影响主流程；也覆盖
        # usage 为空（voice_cut 等截断响应）的调用——token 字段记 null。
        try:
            from infrastructure.ai.turn_metrics import emit_turn_metrics
            emit_turn_metrics(self, raw_response)
        except Exception:
            pass
        try:
            in_t = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
            out_t = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
        except (ValueError, TypeError):
            return
        if in_t <= 0 and out_t <= 0:
            self._last_completion_tokens = 0
            return
        self._last_completion_tokens = out_t
        self.session_input_tokens += in_t
        self.session_output_tokens += out_t
        # 写入持久化预算追踪器（不抛错——记录失败不能阻断 LLM 流程）
        try:
            from infrastructure.config import get_app_instance_id
            from infrastructure.budget import get_token_tracker
            iid = get_app_instance_id() or ""
            # model: 响应回带的实际服务模型名优先，缺省回填配置名。
            # cached: OpenAI 兼容 usage.prompt_tokens_details.cached_tokens。
            try:
                details = usage.get("prompt_tokens_details") or {}
                cached_t = int(details.get("cached_tokens") or 0) if isinstance(details, dict) else 0
            except (ValueError, TypeError):
                cached_t = 0
            get_token_tracker().record(
                instance_id=iid,
                input_tokens=in_t,
                output_tokens=out_t,
                session_id=self.session_id or "",
                kind="llm_call",
                model=str(raw_response.get("model") or self.model or ""),
                cached=cached_t,
            )
        except Exception as exc:
            logger.debug("record token usage failed: %s", exc)
        # 回填 usage 到 payload dump（2026-12-01 zhp：查看器每条调用显示真实
        # token 数）。dump 在 POST 前落盘、usage 只有响应才知道——事后写回
        # 同一文件。诊断路径，绝不影响 LLM 流程。
        try:
            _dp = getattr(self, "_last_payload_dump_path", None)
            _obj = getattr(self, "_last_payload_dump_obj", None)
            if _dp is not None and isinstance(_obj, dict):
                # 原稿可能还排在后台队列里没落盘——直接改内存里那一份再排一次，
                # 队列串行保证顺序（原稿先写、回填后写）。
                _obj["usage"] = {
                    "prompt_tokens": in_t,
                    "completion_tokens": out_t,
                    "cached_tokens": (
                        int((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
                        if isinstance(usage.get("prompt_tokens_details"), dict) else 0
                    ),
                }
                _submit_dump(_dp, _obj)
        except Exception:
            logger.debug("payload dump usage backfill failed", exc_info=True)


    def _chat_url(self) -> str:
        return self._protocol.chat_url(self.base_url)

    def _can_call_llm(self) -> bool:
        return bool(self.model and (self.base_url or self.provider == "openai"))

    def _convert_user_to_tool(self, messages: list[dict], *,
                              audit_async: bool = False) -> list[dict]:
        """Convert role:user messages in conversation_history to assistant tool_call → tool result pairs.

        The action_prompt is appended separately as role:user after this conversion,
        so all user messages here are system context that should become tool results.

        ``audit_async=True``：把 slow_ctx 的审计双写挪到后台线程（2026-12-23
        zhp「组装 0.5 秒以内都不可接受」——审计是旁路账本，模型读不到、唤醒
        不该等它写盘；injection 表最新一页不在页缓存里时单次插入实测冷 420ms）。
        默认 False 保持同步语义（其它调用点/测试不受影响）。
        """
        if not messages:
            return messages

        result: list[dict] = []
        # R1 重构：slow_ctx 不再持久化到 messages 表。
        # 原因：
        #   1) messages 表语义 = "模型真实对话历史"（user action / assistant output / tool call）
        #   2) slow_ctx 是"每次 wake 临时拼接的背景"，每次内容可能不同
        #   3) 持久化导致：续用 wake 时 history 里有上轮 slow_ctx 污染 thinking 记忆
        #      token 膨胀、debug 看不清真实 turn flow
        # slow_ctx: fake tool calls injected as user-role messages by the
        # scheduler. The result list goes into the in-memory prompt; we don't
        # persist these old-style — the audit ctx records them via slow_ctx().
        slow_ctx_kinds = {"system_context", "experience_stream", "task_board", "social_context", "task_skill", "my_context", "chat_stream", "schedule", "workspace", "social_feed"}
        audit_ctx = self.audit_ctx
        pending: list[tuple[str, str]] = []
        for m in messages:
            role = m.get("role")
            if role != "user":
                result.append(m)
                continue
            tool_name = m.get("_sys_tool")
            content = m.get("content") or ""
            if not tool_name:
                # 事件行保持 user 原样（2026-11-21 zhp：注入形态全面 user 语义
                # ——「## ── ↓ 当下事件 ↓ ──」头 / [#N · …] 本身就是事件框架
                # 说明，不会冒充对方发言。曾按 11-01 规则转成 prior_event 伪
                # 工具对——假 assistant tool_call 等于教模型"存在该工具"，
                # 27B/v4-flash 均实测模仿调用被拒后浪费轮次，随收敛一并废除。
                result.append(m)
                continue
            assistant_msg, tool_msg = self._sys_tool_call(tool_name, content)

            # 写新 audit DB（slow_ctx_Kinds 的注入）；老 session_injections 已废。
            if audit_ctx is not None and tool_name in slow_ctx_kinds:
                if audit_async:
                    pending.append((tool_name, content))
                else:
                    try:
                        audit_ctx.slow_ctx(tool_name, content)
                    except Exception:
                        logger.debug("Failed to dual-write slow_ctx to audit DB", exc_info=True)
            result.append(assistant_msg)
            result.append(tool_msg)

        if audit_async and pending:
            _spawn_audit_slow_ctx(audit_ctx, pending)
        return result

    def _sys_tool_call(self, name: str, content: str) -> tuple[dict, dict]:
        """Generate a fake assistant tool_call + tool result pair for system context."""
        self._sys_tool_counter += 1
        tid = f"sys_{self._sys_tool_counter:03d}"
        return (
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": tid,
                    "type": "function",
                    "function": {"name": name, "arguments": "{}"},
                }],
            },
            {
                "role": "tool",
                "tool_call_id": tid,
                "name": name,
                "content": content,
            },
        )

    def _attach_round_note(self, messages: list[dict[str, Any]],
                           note_block: str | None) -> None:
        """把提示层作为独立 round_note sys 块追加到内存消息（当轮限定，不落库）。

        双通道纪律（2026-12-03 zhp）：事件消息体恒为纯事件层；提示层整块
        独立注入——块形式与 chat_stream / sys_nudge 同构（_sys_tool_call 对，
        2026-12-03 二次拍板「要一个 sys 块」），纯内存不持久化，下一轮从库
        重载历史自然消失。多事件合批的 note_block=合批引导，同样整块注入。
        """
        content = _round_note_content(note_block)
        if not content:
            return
        assistant_msg, tool_msg = self._sys_tool_call("round_note", content)
        messages.append(assistant_msg)
        messages.append(tool_msg)
        if self.audit_ctx is not None:
            try:
                self.audit_ctx.slow_ctx("round_note", content)
            except Exception:
                logger.debug("Failed to dual-write round_note to audit", exc_info=True)

    def _enabled_tool_names(self) -> list[str]:
        # 可见 = 默认名单 ∪ 通行证池——装配唯一评估点收敛在引擎（2026-10-16）。
        # 场景工具集/白名单/capability 闸/主体旗标的推导与授予合流都在
        # domain.tool_visibility.assemble，这里只传入料。
        from domain import tool_visibility
        from infrastructure.config import get_app_instance_id

        return tool_visibility.assemble(
            base=registry.get_all_tool_names(),
            toolsets=self.enabled_toolsets,
            whitelist=self.tool_whitelist,
            runtime_id=get_app_instance_id() or self.instance_id or "",
        )

    # ── 注意力分层（2026-12-01 zhp 任务5）─────────────────────────────
    # 授权面(tool_visibility.assemble)之上切"看得见完整定义吗"：
    # full schema 面=常驻核心∪通行证池∪近期高频；低频授权工具只进索引块，
    # 要用先 tool_more 拉定义（授予即装载，本醒只增不减）。
    def _full_schema_tools(self) -> set[str]:
        """payload["tools"] 的装载面 + 索引面快照（_payload_index 供分派闸引导）。"""
        from domain import tool_face_policy as tfp, tool_visibility
        from infrastructure.config import get_app_instance_id, get_instance_data_dir

        face = set(self._enabled_tool_names())
        rid = get_app_instance_id() or self.instance_id or ""
        granted = tool_visibility.grants_for(rid)
        if self._tool_usage_cache is None:
            # 0 参调用（与全仓惯例一致）：解析归 config 层，测试 stub 才不炸
            self._tool_usage_cache = tfp.load_usage(get_instance_data_dir())
        full, index = tfp.split_attention(face, usage=self._tool_usage_cache, granted=granted)
        self._payload_index = index
        return full

    def _tool_index_block(self, index_names: set[str]) -> str:
        """索引块文本：一行一工具（名字+一句话），低频目录。"""
        if not index_names:
            return ""
        lines = []
        for n in sorted(index_names):
            schema = registry.get_schema(n) or {}
            desc = str(schema.get("description") or "").strip().splitlines()
            brief = (desc[0] if desc else "").strip()
            if len(brief) > 42:
                brief = brief[:40] + "…"
            lines.append(f"- {n} — {brief}" if brief else f"- {n}")
        return (
            "## 我的更多工具（低频，本醒未装载完整定义）\n"
            "要干这类活，先 `tool_more(names=[\"…\"])` 获取完整定义（含参数表），拿到当轮即可调用：\n"
            + "\n".join(lines)
        )

    def _attach_tool_index(self, messages: list[dict[str, Any]]) -> None:
        """索引块贴进内存消息：独立的系统工具对，同醒一次（agent 每 wake 新建）。

        2026-12-26 位置更正。旧实现把块拼进 payload 里「system 之后第一条
        user」——那条自 2026-12-02 起是位置恒定的开场白（前缀缓存的顶部），
        不是唤醒消息。后果有二：① payload 是副本，内存消息没带上，第二条调用起
        块就没了；② 开场白一有一无，下一条调用从第 2 条消息起就变了，整段
        上下文要重读（真机 12 小时里 53 次，合计多读约 80 万没命中缓存的
        token）。现在和 round_note 同构：_sys_tool_call 对追加在消息尾部，
        纯内存不落库，本醒一直在——后一条调用相对前一条是纯追加。
        """
        index = getattr(self, "_payload_index", None)
        if not index or getattr(self, "_tool_index_shown", False):
            return
        block = self._tool_index_block(index)
        if not block:
            return
        assistant_msg, tool_msg = self._sys_tool_call("tool_index", block)
        messages.append(assistant_msg)
        messages.append(tool_msg)
        self._tool_index_shown = True

    # ─────────────── 操作现场的经验联想（钥匙 = 复盘写的「什么时候提醒我」行；DL_OP_RECALL=1 才启用） ───────────────

    def _op_wake_id(self) -> str:
        """本醒的标识：一个 agent 对象管一醒；令牌保证先后两醒不会撞号。"""
        token = getattr(self, "_op_wake_token", None)
        if not token:
            token = os.urandom(6).hex()
            self._op_wake_token = token
        return f"{self.session_id or 'adhoc'}:{token}"

    def _note_op_step(self, name: str, result: str, arguments: Any = None) -> None:
        """工具派发后把这一步记进操作词频账本（少见程度从她自己的历史里数出来）。开关关=立即返回，零行为。"""
        try:
            from domain.memory.memory.recall.unified import op_recall_store

            store = op_recall_store.get_store(self.instance_id or "")
            if store is not None:
                store.begin_wake(self._op_wake_id())
                store.note(name, result, arguments)
        except Exception:
            logger.debug("op step note failed", exc_info=True)

    def _inject_op_recall(self, messages: list[dict[str, Any]]) -> None:
        """本醒最后一步失败了 → 按「和这次返回对得上多少」带一条经验（钥匙 = 经验的触发条件行）。

        不走文字道的预检闸；一步只带最对得上的那一条，一醒同一条经验只带一次；
        文字道已经带过的不再带；零模型调用。注入对沿用 entity_recall 的系统工具对写法
        （落库、审计、去重账本同款）。
        """
        try:
            from domain.memory.memory.recall.unified import op_recall, op_recall_store, step_fact

            store = op_recall_store.get_store(self.instance_id or "")
            if store is None:
                return
            store.begin_wake(self._op_wake_id())
            rows = store.lookup(self._injected_memory_ids_as_chunk_ids())
            if not rows or store.last_op is None:
                return
            tool, content = store.last_op
            text = op_recall.render_cue(tool, step_fact.error_head(content), rows)
            if not text:
                return
            assistant_msg, tool_msg = self._sys_tool_call("entity_recall", text)
            messages.append(assistant_msg)
            messages.append(tool_msg)
            # 这一对不再让文字道当新消息扫进去（经验原文不该反过来变成召回查询）
            self._last_scanned_msg_count = len(messages)
            self._append_message(self.session_id, "assistant", None,
                                 tool_calls=assistant_msg.get("tool_calls"))
            self._append_message(self.session_id, "tool", text,
                                 tool_name="entity_recall", tool_call_id=tool_msg.get("tool_call_id"))
            self._injected_memory_ids.update(str(r["chunk_id"]) for r in rows)
            if self.audit_ctx is not None:
                self.audit_ctx.recall("entity_recall", text)
            logger.info("op recall: %s after %s failed",
                        ", ".join(str(r["chunk_id"]) for r in rows), tool)
        except Exception:
            logger.warning("op recall failed", exc_info=True)

    def _note_tool_usage(self, name: str) -> None:
        """分派即记账（best-effort；usage 缓存同步刷新，同醒晋升立即可见）。"""
        from domain import tool_face_policy as tfp
        from infrastructure.config import get_app_instance_id, get_instance_data_dir

        try:
            tfp.note_usage(get_instance_data_dir(), name)
            if self._tool_usage_cache is not None:
                from datetime import datetime as _dt

                self._tool_usage_cache.setdefault(name, []).append(_dt.now().isoformat(timespec="seconds"))
        except Exception:
            pass

    def _ensure_tools_loaded(self) -> None:
        # 工具模块唯一清单在 interfaces/tools/__init__.py（TOOL_MODULES + ensure_loaded），
        # agent worker 与服务台工具目录共用同一来源——新增工具模块只改清单一处。
        from interfaces.tools import ensure_loaded

        ensure_loaded()

        # 加载 register_tool 注册的工具 (从 manifest 重建, 防重启丢失)
        try:
            from domain.capability.lifecycle import load_registered_tools
            from infrastructure.config import get_app_instance_id
            iid = get_app_instance_id() or ""
            load_registered_tools(iid)
        except Exception:
            logger.debug("load_registered_tools failed (non-critical)", exc_info=True)

    def _progress_snapshot(self, session_id: str) -> str:
        """截断续跑进度快照：本会话已登记成功的附件 ID（最新在前，最多 5 个）。

        续跑唤醒 prompt 会带闹钟 payload 的 mental_context——模型醒来即知道
        哪些截图可直接 sense_image，不用重新截图登记（042 制作师 3h40min
        被截断 4 次、每次重登记截图的最大浪费点）。"""
        try:
            msgs = self.session_db.get_messages(session_id) if self.session_db else []
        except Exception:
            return ""
        att_ids: list[str] = []
        for m in reversed(msgs):
            if len(att_ids) >= 5:
                break
            if m.get("role") != "tool":
                continue
            c = str(m.get("content") or "")
            if '"attachment_id"' not in c or c.lstrip().startswith('{"error"'):
                continue
            mm = re.search(r'"attachment_id"\s*:\s*"([^"]+)"', c)
            if mm and mm.group(1) not in att_ids:
                att_ids.append(mm.group(1))
        if not att_ids:
            return ""
        return ("本会话已登记可直接 sense_image 的附件（最新在前，勿重新登记）: "
                + ", ".join(att_ids))

    def _append_message(self, session_id: str, role: str, content: str | None, **kwargs: Any) -> None:
        if not self.session_db:
            return
        # 自动注入当前事件 chat_id（wake 时由 scheduler 设置 ContextVar）
        # messages 表用此列做按 chat 检索 + prompt metadata 标注
        if "chat_id" not in kwargs or not kwargs.get("chat_id"):
            try:
                from domain.lifecycle.runtime_context import get_current_event_chat_id
                kwargs["chat_id"] = get_current_event_chat_id() or ""
            except Exception:
                kwargs.setdefault("chat_id", "")
        try:
            self.session_db.append_message(session_id, role, content=content, **kwargs)
        except Exception:
            logger.debug("Failed to append session message", exc_info=True)

        # Dual-write to new audit DB if a WakeContext is attached.
        if self.audit_ctx is not None:
            try:
                self._audit_write_turn(role, content, **kwargs)
            except Exception:
                logger.debug("Failed to dual-write turn to audit DB", exc_info=True)

    def _audit_write_turn(self, role: str, content: str | None, **kwargs: Any) -> None:
        """Mirror a turn into WakeContext.

        ``llm_call_seq`` boundaries are derived locally: after an assistant
        message with tool_calls has had all its results written, the next
        assistant message marks the next call. We track that with
        ``_audit_pending_tool_count``: set when an assistant's tool_calls is
        seen, decremented on each tool result.
        """
        ctx = self.audit_ctx
        chat_id = kwargs.get("chat_id") or None
        if role == "system":
            # system prompt captured in wake meta, not as a turn.
            return
        if role == "user":
            ctx.action(content or "", chat_id=chat_id)
            return
        if role == "assistant":
            tool_calls = kwargs.get("tool_calls")
            # If a previous assistant's tool calls are still pending, that's a
            # bookkeeping error in the agent loop (shouldn't happen given the
            # strictly sequential dispatch). Defensive: clear state on new assistant.
            tc_list = list(tool_calls) if tool_calls else []
            ctx.assistant(
                content=content,
                tool_calls=tc_list or None,
                reasoning=kwargs.get("reasoning"),
                finish_reason=kwargs.get("finish_reason"),
                token_count=kwargs.get("token_count"),
            )
            # Track pending tool result count for this call.
            self._audit_pending_tool_count = len(tc_list)
            self._audit_assistant_had_calls = bool(tc_list)
            return
        if role == "tool":
            ctx.tool_result(
                tool_name=kwargs.get("tool_name") or "",
                tool_call_id=kwargs.get("tool_call_id") or "",
                content=content or "",
                error=kwargs.get("error"),
            )
            # When all tool results for this assistant are in, advance to next call.
            remaining = max(int(getattr(self, "_audit_pending_tool_count", 0)) - 1, 0)
            self._audit_pending_tool_count = remaining
            if remaining == 0 and getattr(self, "_audit_assistant_had_calls", False):
                ctx.next_call()
                self._audit_assistant_had_calls = False

    # ── 视觉 N 轮保留（2026-11-18 zhp 拍板）────────────────────────────
    # 随消息图片只在 wake 的前 N 个 tool 轮直传；更深的轮次改占位符+vision id
    # （sense_image 按 id 重看）。看得见与每轮重发字节解耦。
    # 这条闸只属于「历史里真堆图」的图片：随消息图片会随对话留在上下文里，
    # 不封顶就无限堆积。跟随帧是另一条路（_apply_follow_frame）：逐请求
    # 临时注入、不进历史——单图模式带最新一张，多帧模式一条消息里带最近 N 帧
    # （2026-12-24），都不会越积越多，轮次上限对它只会误伤长任务，故不适用
    # （2026-12-10 实弹证伪）。
    VISION_KEEP_TOOL_ROUNDS = 3

    def _vision_over_cap(self, payload: dict[str, Any]) -> bool:
        """当前 wake 已跑过 N 个 tool 轮。

        2026-12-01 修正：旧口径「最后一条 user 之后的 assistant 轮数」在感知
        会话被击穿——每几秒一个新事件 mid-session 注入，计数不断被新 user
        重置归零，帧永远贴（实案 call_46 每轮 141k 帧字符 ≈650 万/场）。改
        wake 级 LLM call 计数（_call_seq），跨 mid-session 注入不重置。"""
        return (getattr(self, "_call_seq", 0) or 0) >= self.VISION_KEEP_TOOL_ROUNDS

    def _apply_follow_frame(self, payload: dict[str, Any]) -> None:
        """视觉跟随注入（2026-11-14 zhp）：模式开+具备视觉 → 源当前帧入本轮。

        每轮 LLM 请求（含工具循环中间轮）注入一次注入时刻的最新帧——操作
        电脑时每步都"看见"，省逐次截图轮。任何失败静默零注入（跟随是增强，
        不能破请求）。
        后台唤醒不注入（2026-11-18 token 暴量实案）：initiative/timer 这类
        无对话语境的唤醒（事件无 chat_id）看屏幕没有意义，纯烧 token——
        单 wake 连发 8 call、单 call 40 万 token 的实案即此形态。跟随画面
        只有"与人交互"才需要看。
        不设轮次上限（2026-12-10 语义修正）：跟随帧是逐请求临时注入、
        不进历史，上下文里每一轮只有「这一枪的帧」（单图=此刻最新一张；
        vision.follow_frames>1 时=最近 N 帧排在同一条消息里，2026-12-24
        zhp「决定它是单图片还是放视频帧」——多帧由 desktopctl 的滚动采集
        一直在拍，这里照样只取现成、不等），堆积风险不存在——
        轮次封顶对它只会误伤长任务（前置对话把预算烧光，正事一张图
        都没见过）。轮次上限只属于历史里真堆图的那条路
        （_apply_inline_images 随消息图片）。"""
        try:
            from domain.lifecycle.runtime_context import get_current_event_chat_id
            if not (get_current_event_chat_id() or "").strip():
                return
        except Exception:
            pass
        try:
            prefetch = self._follow_prefetch()
            if prefetch is None:
                return
            # 最多等 1 秒（zhp 2026-12-23 定）：截图/压图在后台跑，跑到就带、
            # 没跑到就不带——请求不再为看一眼屏幕停住；取走一帧后后台自动
            # 补一枪给下一轮（每轮都是那一刻的画面）。
            msg = prefetch.take()
            if msg is not None:
                payload["messages"].append(msg)
        except Exception:
            logger.debug("follow frame inject failed", exc_info=True)

    def _follow_prefetch(self):
        """本 wake 的跟随预取器（懒建，一个 wake 一份）。

        退出时由 scheduler 在唤醒收尾处 close()：唤醒结束还在飞的那一枪结果
        没人要，别让它再起下一枪。
        """
        pf = getattr(self, "_follow_pf", None)
        if pf is not None:
            return pf
        try:
            from infrastructure.ai.vision_inline import FollowPrefetch

            pf = FollowPrefetch(self.instance_id or "", self.model or "")
            self._follow_pf = pf
            pf.start()      # 一进来就发起：等的人稍后到，时间重叠着花
            return pf
        except Exception:
            logger.debug("follow prefetch init failed", exc_info=True)
            return None

    def _close_follow_prefetch(self) -> None:
        pf = getattr(self, "_follow_pf", None)
        if pf is not None:
            try:
                pf.close()
            except Exception:
                pass
            self._follow_pf = None

    def _apply_inline_images(self, payload: dict[str, Any]) -> None:
        """⑤图片直传（2026-11-06）：wake prompt 的图升级为多模态 content。

        条件全部满足才动 payload（任一不满足 = 字节级零改动）：
          1. 本 wake 事件带图片附件（runtime_context._event_images）
          2. 型号判定支持识图（vision_inline.should_inline：auto 名单 / on / off）
          3. 能定位到本 wake prompt（_wake_prompt_text）
        注入形态收敛后（2026-11-14）prompt 恒为 user 消息（新会话与续接同构）
        → 原地升级为 content-parts（text+image_url）。
        直传后提示行不撤——不支持的图（过大/无本地文件）附短提示进文本段，
        agent 仍可 sense_image 兜底；多轮工具循环里每轮请求都带同一组图。
        """
        prompt_text = getattr(self, "_wake_prompt_text", "") or ""
        if not prompt_text:
            return
        try:
            from domain.lifecycle.runtime_context import get_current_event_images

            images = list(get_current_event_images())
        except Exception:
            return
        if not images:
            return
        from infrastructure.ai.vision_inline import load_image_parts, should_inline

        if not should_inline(self.model, self.instance_id):
            return
        parts, hints = load_image_parts(images)
        if not parts:
            return
        # 帧入账（2026-12-24 zhp「这一步模型看到的是谁家的帧」）：唤醒事件
        # 直传的图记一行；出身看文件名（screen_*=CLI 截图、evi_*=点击回证）。
        from infrastructure.ai.frame_ledger import record as _fl

        try:
            from domain.lifecycle.runtime_context import get_current_event_chat_id

            _chat = get_current_event_chat_id() or ""
        except Exception:
            _chat = ""
        _fl("wake_event", "", images, instance_id=self.instance_id,
            session_id=getattr(self, "session_id", "") or "", note=_chat)
        hint_text = ("\n" + "\n".join(hints)) if hints else ""
        msgs = payload["messages"]
        # 3 轮保留（2026-11-18 zhp）：超轮次不重发真图——prompt 原文自带
        # 附件提示行已够 agent 知道图存在，这里补 vision id 指路 sense_image。
        if self._vision_over_cap(payload):
            from infrastructure.ai.vision_inline import vision_id_for

            ids = ",".join(v for v in (vision_id_for(a) for a in images) if v)
            note = (f"（随消息图片已收起：wake 已跑 {self.VISION_KEEP_TOOL_ROUNDS} 个工具轮；"
                    + (f"vision_id={ids}，需要重看调 sense_image(attachment_id)"
                       if ids else "需要重看用 sense_image 按附件查看") + "）")
            for i in range(len(msgs) - 1, -1, -1):
                m = msgs[i]
                if m.get("role") == "user" and m.get("content") == prompt_text:
                    msgs[i]["content"] = [{"type": "text",
                                           "text": prompt_text + hint_text + "\n" + note}]
                    logger.info("inline images: 超 %d 轮改占位符（vision_id=%s）",
                                self.VISION_KEEP_TOOL_ROUNDS, ids or "-")
                    return
            return
        # 从后往前找 wake prompt 所在消息（字面相等；压缩只折叠更早的段，
        # 本 wake 当前段不折叠）。注入形态收敛后 prompt 恒为 user 消息——
        # 原地升级一条路（历史的 wake_signal tool 对分支已随收敛消亡）。
        for i in range(len(msgs) - 1, -1, -1):
            m = msgs[i]
            if m.get("role") == "user" and m.get("content") == prompt_text:
                text_part: dict[str, Any] = {"type": "text", "text": prompt_text + hint_text}
                msgs[i]["content"] = [text_part, *parts]
                logger.info("inline images: %d 张直传（user prompt 升级，model=%s）",
                            len(parts), self.model)
                return
        logger.debug("inline images: 未定位到 wake prompt 消息，跳过")

    # ── 图片不常驻（2026-12-24 zhp「画面只有实时有用，没有视觉残留」）──────
    # 图在 payload 里是 base64 正文，历史里留几张就每轮重发几张（09:15 实案：
    # 9 张截图同时在上下文里，每轮白烧带宽和 token）。人看图也只有实时意义，
    # 我们就不是多模态录音机：**只留最近 N 张真图**，更早的原地换成一行动
    # 文字占位（带 vision_id，需要重看就 sense_image 按 id 取回）。DB 不动，
    # 只改这一份 payload——历史原文里图还在，模型显式要看时调得回来。
    MAX_LIVE_IMAGES = 2

    def _retire_old_images(self, payload: dict[str, Any]) -> None:
        """把除最近 MAX_LIVE_IMAGES 张之外的图换成文字占位（就地改 payload）。

        占位文本保留两条信息：①这张图是什么（附件名/来源）；②怎么再看
        （vision_id → sense_image(attachment_id)）。图多时逐张列一行，不合并
        （合并后模型分不清是哪一张，重看时会抓错）。
        """
        msgs = payload.get("messages") or []
        # 先数出所有带图消息的位置（按出现顺序=时间顺序）
        holders: list[int] = []
        for i, m in enumerate(msgs):
            c = m.get("content")
            if isinstance(c, list) and any(
                isinstance(p, dict) and p.get("type") == "image_url" for p in c
            ):
                holders.append(i)
        if len(holders) <= self.MAX_LIVE_IMAGES:
            return
        retired = holders[: len(holders) - self.MAX_LIVE_IMAGES]
        total = 0
        for idx in retired:
            m = msgs[idx]
            parts = m.get("content") or []
            texts = []
            n_img = 0
            for p in parts:
                if isinstance(p, dict) and p.get("type") == "image_url":
                    n_img += 1
                else:
                    texts.append(str((p or {}).get("text") or "") if isinstance(p, dict) else str(p))
            base_text = "".join(texts).strip()
            ids = [str(x) for x in (m.get("_img_ids") or []) if str(x)]
            if ids:
                how = "、".join(f"vision_id={v}" for v in ids) + "（调 sense_image 重看）"
            else:
                how = "需要重看调 sense_image"
            note = (f"（画面已收起：这条消息里的 {n_img} 张图不在上下文里了，"
                    f"{how}）")
            m["content"] = (base_text + "\n" + note).strip() if base_text else note
            m.pop("_img_ids", None)
            total += n_img
        if total:
            logger.info("inline images: 收起 %d 张旧图（保留最近 %d 张真图）",
                        total, self.MAX_LIVE_IMAGES)

    def _dump_llm_payload(self, payload: dict[str, Any]) -> None:
        """真实发给 LLM 的字面 payload，在 HTTP POST 之前写一份完整 JSON。

        区别于 _dump_llm_input（调用在 _chat 之前、缺 signalled_events/entity_recall
        注入、缺 provider custom payload）—— 这一份是 **HTTP 字节流的 JSON 包装**。
        任何关于"模型为什么这样做"的问题都能从这份 dump 完整溯因——无需考古重建。
        例外是内联图片/二进制：只落一行引用（字节数 + sha256，见
        _strip_inline_bytes），真图在附件账本里——2026-12-24 zhp「图片不应该占空间」。

        保留策略：12 小时（半天），覆盖"出问题后再回看"的常态窗口。
        半天 = ~10-15 wake × 每个 wake 数十 LLM call = 数千 dump 文件，单文件 ~200KB，
        总量估算每实例 50-200MB（按 messages 长度浮动）。3 实例 ~ 600MB max，可接受。

        文件位置：apps/<id>/data/llm_payload_dumps/<session_id>__call_<n>__<unix_ms>.json
        """
        try:
            import datetime as _dt
            import time as _t
            call_seq = self._call_seq - 1  # 注意：_call_seq 在 _dump_llm_input 已自增过；这里复用同一序号
            wake_id = getattr(self, "wake_id", None)
            dump = {
                "session_id": self.session_id or "(adhoc)",
                "wake_id": wake_id,
                "call_seq": call_seq,
                "ts_unix_ms": int(_t.time() * 1000),
                "timestamp": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="milliseconds"),
                "url": self._chat_url(),
                "model": payload.get("model"),
                "payload": payload,  # 含 messages / tools / reasoning_config 等模型真实看的所有字段
            }
            # 多套一个子目录避免和老的 sessions_dumps/ 混在一起
            dump_dir = self._dumps_dir.parent / "llm_payload_dumps"
            dump_dir.mkdir(parents=True, exist_ok=True)
            file_path = dump_dir / (
                f"{self.session_id or 'adhoc'}__wake_{wake_id}__call_{call_seq}__{dump['ts_unix_ms']}.json"
            )
            # 后台写（2026-12-23 zhp「都留，改后台写」）：请求不等落盘。
            # 记住路径与内存里那份对象：usage 只有响应才知道，_record_token_usage
            # 事后改同一份对象再排一次队（原稿先写、回填后写，顺序由队列保证）。
            self._last_payload_dump_path = file_path
            self._last_payload_dump_obj = dump
            _submit_dump(file_path, dump, prune_dir=dump_dir,
                         max_age_s=12 * 3600, max_mb=200)
        except Exception:
            logger.debug("Failed to dump LLM payload", exc_info=True)

    def _purge_old_payload_dumps(
        self, dump_dir: "Path", max_hours: int = 12, max_mb: int = 200
    ) -> None:
        """清理 llm_payload_dumps/：时间 + 体量双维度（薄壳，逻辑在模块级
        prune_dump_dir——每日清扫守护与写入时懒治理共用同一实现）。"""
        try:
            prune_dump_dir(dump_dir, max_age_s=max_hours * 3600, max_mb=max_mb)
        except Exception:
            # GC 失败绝不影响 LLM call（这是诊断工具，不是核心路径）
            pass

    def _dump_llm_input(self, messages: list[dict[str, Any]]) -> None:
        """每次 LLM 调用前保存字面 messages + 调用元数据到 JSON。

        目标：让"模型看到了什么"跟"人类查的"完全一致——不再走前端渲染
        或 sessions.db mirror（两者都可能跟实际有 render-id 对名字等差异）。

        文件位置：apps/<id>/data/sessions_dumps/<session_id>__call_<n>.json
        文件内容（不可变格式）：
          {
            "session_id": "...",
            "wake_id": int,                # 由 scheduler 注入到 agent
            "model": "glm-5.2",
            "call_seq": 2,                # 本 session 第几次 LLM call
            "timestamp": "...",
            "messages": [...]             # 字面 LLM input（含 reasoning 注入；内联图片只留引用）
          }

        清理策略：含 2 天内的 dump（最近 ~48h），更老的自动删除。每次写新文件
        时顺手扫过期，不依赖外部 cron。
        """
        try:
            import datetime as _dt
            call_seq = self._call_seq
            self._call_seq += 1
            wake_id = getattr(self, "wake_id", None)
            dump = {
                "session_id": self.session_id or "(adhoc)",
                "wake_id": wake_id,
                "model": self.model,
                "call_seq": call_seq,
                "timestamp": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
                "messages": messages,
            }
            file_path = self._dumps_dir / f"{self.session_id or 'adhoc'}__wake_{wake_id}__call_{call_seq}.json"
            # 后台写（2026-12-23 zhp「都留，改后台写」）：请求不等落盘。
            _submit_dump(file_path, dump, prune_dir=self._dumps_dir,
                         max_age_s=1 * 86400, max_mb=200)
        except Exception:
            logger.debug("Failed to dump LLM input", exc_info=True)

    def _purge_old_dumps(self, max_days: int = 2, max_mb: int = 200) -> None:
        """清理 sessions_dumps/：时间（max_days）+ 体量（max_mb）双维度
        （薄壳，逻辑在模块级 prune_dump_dir）。
        trigger：每次 _dump_llm_input 写新文件时调用——频率足够，避免外部 cron 依赖。
        """
        try:
            removed = prune_dump_dir(
                self._dumps_dir, max_age_s=max_days * 86400, max_mb=max_mb)
            if removed > 0:
                logger.debug("Purged %d old dump files", removed)
        except Exception:
            pass

    def _write_log(self, messages: list[dict[str, Any]]) -> None:
        """写 session JSON 日志（提交即返回，序列化与 DB 重读在后台线程）。

        JSON 文件是 messages 表的镜像快照 — 单一真实源是 DB。
        每次写时由后台先从 DB 重新拉本 session 的所有 messages（按时间顺序）
        再整份写入 JSON（原因见 _write_session_log_sync 注释）。
        2026-12-23 zhp「组装 0.5 秒以内都不可接受」：以前这一整串（拉库 +
        json.dumps(indent=2) + 写盘，真机 5809 条 session 实测 ≈50ms）每轮
        同步压在唤醒关键路径上，而模型根本不读它——现在只排队；同一文件
        只写最新一版，tmp+rename 原子落盘，读侧永远读到完整 JSON。
        """
        try:
            _submit_session_log(
                self.session_log_file,
                session_db=self.session_db,
                session_id=self.session_id or "",
                fallback=list(messages),
            )
        except Exception:
            logger.debug("Failed to write session log", exc_info=True)

    @staticmethod
    def _parse_arguments(raw: Any) -> dict[str, Any]:
        if isinstance(raw, dict):
            return raw
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def _compact_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Legacy: just remove None values. Real compression is _maybe_compress_messages."""
        compacted: list[dict[str, Any]] = []
        for message in messages:
            item = {key: value for key, value in message.items() if value is not None}
            compacted.append(item)
        return compacted

    def _maybe_compress_messages(
        self,
        messages: list[dict[str, Any]],
        system_prompt: str | None = None,
        ref_context: str | None = None,
        tools_chars: int = 0,
    ) -> list[dict[str, Any]]:
        """超预算则折叠历史 wake 段（叙事替换），兜底阀只兜仍超的部分。

        2026-12-08 zhp 口径修正（三件）：
        1. **CMP 后判定**：调用方先跑 ``_compact_old_tool_messages``，这里量到的
           就是 payload 实际形态。旧口径按 raw est 判定，巨石工具结果把 est 顶爆
           → 折叠+兜底阀每轮误触发（routine 219 call 全程落 -50 窗的根因之一）。
        2. **硬成本不入预算**：system 消息 + tools schema（tools_chars）+
           ref_context 永不压缩，先从阈值里扣掉，触发只看可压部分是否超「余量」。
           旧口径漏算 schema ≈2.5万字符 + system 人设——普通会话近爆线也不触发
           的静默病灶（T0 400 同族）。
        3. **分段键 = segment_index**（wake 序号，session_db 单源盖章），与 user
           实体无关；单 wake 内全部消息 = 单段（当前段，不折叠）。

        当前段永远不折叠；兜底阀（最近 50 条）从「无条件最后一刀」降级为
        「折叠后仍超才切」的纯保险——旧实现把它当主路径，砸穿「当前段不压缩」
        不变式（长 wake 工作史从中间蒸发、无任何承接）。

        **system message 保护**：messages[0]（role=system）含人设 + 工具约定 +
        行为准则，任何压缩/截断都不能丢。函数入口拆出 system messages，全程保护。
        """
        # ── 保护 system message —— 永不压缩/截断 ──
        system_msgs = [m for m in messages if m.get("role") == "system"]
        non_system = [m for m in messages if m.get("role") != "system"]

        def _est(rows: list[dict[str, Any]]) -> int:
            return self._est_tokens(rows)

        # 硬成本（system 消息 + ref_context + tools schema）永不压缩，先扣预算；
        # 触发判定只看可压部分（CMP 后的非 system 消息）是否超「余量」。
        hard_tokens = _est(system_msgs)
        if ref_context:
            hard_tokens += int(len(ref_context) / 1.8)
        hard_tokens += int(tools_chars / 1.8)

        # 从配置读取阈值（默认 60% 的 128K context = 76K）
        threshold = self._get_compression_threshold()
        var_limit = max(threshold - hard_tokens, 0)
        if _est(non_system) < var_limit:
            return self._compact_messages(messages)

        segments = self._split_by_wake_boundary(non_system)

        if len(segments) <= 1:
            # 单段（当前 wake 的工作史）：历史折叠无对象——当前段永不折叠。
            # 仍超的部分由末尾兜底阀统一处理（批2 起 T-w 阶段纪要在阀之前吸收）。
            compressed = list(non_system)
        else:
            # 当前段不折叠，只折叠历史段（每段带 wake 段号键）
            historical_segments = segments[:-1]
            _cur_key, current_segment = segments[-1]

            compressed = []
            # 同文本叙事去重铁闸（2026-12-01 实案：反推段号曾把 19 个段引到同一叙事
            # ≈38k 纯重复；2026-12-02 反推已退役=根修，本闸保留为防御带）。
            seen_narratives: set[str] = set()

            # 从最旧的段开始逐个替换（所有历史段都给出处：叙事或收缩降级——
            # 旧实现中途「够用即返回」会把未处理的历史段整体丢弃，无承接）
            for seg_key, seg in historical_segments:
                # 保护 sys_tool 注入（wake 上下文）——叙事化只替换真实模型 turns
                seg_sys = [m for m in seg if self._is_sys_tool_msg(m)]
                seg_real = [m for m in seg if not self._is_sys_tool_msg(m)]
                if not seg_real:
                    # 整段都是 sys_tool → 不需要叙事化，直接保留
                    compressed.extend(seg)
                    continue

                # 尝试加载叙事（只跑在真实模型 turns 上；段号由分段键直接给）
                narrative = self._load_narrative_for_segment(seg_real, segment_index=seg_key)
                if narrative and narrative in seen_narratives:
                    # 同文本叙事已贴过 → 本段按「无叙事」走收缩降级，防重复贴雪崩
                    narrative = None
                if narrative:
                    seen_narratives.add(narrative)
                    self._append_narrative_to_messages(compressed, narrative, seg_real, segment_index=seg_key or 0)
                    compressed.extend(seg_sys)
                else:
                    # 无叙事，降级处理：只保留段首尾消息
                    compressed.extend(self._shrink_segment(seg))

            # 所有旧段都处理过了，追加当前段
            compressed.extend(current_segment)

        # 兜底阀（纯保险，2026-12-08 语义修正）：折叠后可压部分仍超余量，
        # 先过 T-w 阶段纪要吸收层（手动总结直用 / 后台纪要消费），阀只兜
        # 纪要未就绪/仍超的部分——旧实现无条件最后一刀当主路径，单 wake
        # 长任务史被从中间剁掉、无任何承接。
        if _est(compressed) > var_limit:
            return self._compact_messages(
                system_msgs + self._maybe_fold_wake_digest(compressed, var_limit)
            )
        return self._compact_messages(system_msgs + compressed)

    def _get_compression_threshold(self) -> int:
        """压缩阈值（输入 token 总量，含系统提示与工具说明这个硬成本）。

        2026-12-24 zhp：原值 76800（注释按「128K 窗口的 60%」估的）扣掉系统
        提示+工具说明≈1.4 万后只剩 6.3 万给历史，偏小。实测本机模型
        （deepseek-v4.1-flash-1214 @ 百炼 tokenplan）真实能收 26.7 万 token 的
        输入（HTTP 200，usage.prompt_tokens=266707），18 万留足安全边。"""
        try:
            import os
            threshold = int(os.environ.get("COMPRESSION_TOKEN_THRESHOLD", "180000"))
            return threshold
        except Exception:
            return 180000

    # ── tool 上下文压缩（与 _maybe_compress_messages 互补的另一层）──────────
    # _maybe_compress_messages 处理「整 segment 范围」的叙事化（用 narrative_xxx
    # 把历史段替换成摘要），但它对「同 wake 内 ReAct loop N 轮 tool 消息累积」
    # 的覆盖很弱——长单段 session（如 tx_initiative_0705_1143，80+ 轮把上下文从
    # 21K 推到 101K）仍然会膨胀。
    # 本层在 _maybe_compress_messages 之后跑，专门处理「真实 tool 消息」的就地
    # 压缩：把 >depth 轮以前、且 >min_chars 的 tool 行 content 替换为指针，DB
    # 不动（recall_tool_result 工具查 DB 拿回原文）。

    # 真实 LLM tool_call_id 白名单/判定已迁 infrastructure.ai.tool_compaction
    # （本文件保留薄壳给既有调用点/测试）。

    def _is_sys_tool_msg(self, m: dict[str, Any]) -> bool:
        """判断是否为 sys_tool 注入（assistant 占位 或 tool result）。

        用于段折叠叙事化时保护 wake 上下文注入（slow_ctx / entity_recall 等）——
        这些 sys_tool pair 含待办面板、闹钟、社交关系等环境信息，不能被叙事化替换掉。
        """
        tid = str(m.get("tool_call_id") or "")
        if tid.startswith("sys_"):
            return True
        if m.get("role") == "assistant" and isinstance(m.get("tool_calls"), list):
            return any(str(tc.get("id") or "").startswith("sys_") for tc in m["tool_calls"] if isinstance(tc, dict))
        return False

    def _is_real_tool_call(self, m: dict[str, Any]) -> bool:
        """判定一行 tool message 是否为真实 LLM 工具调用（薄壳，见 tool_compaction）。

        双门与逻辑（两者都满足才为真实，任一不满足即视为 fake 免疫）：
          1. tool_call_id 命中白名单正则（已知 LLM 厂商格式）
          2. 没有显式 _is_fake=True 标记（assembly 审计侧/段叙事会打标）

        为什么是与门：
          - 仅用白名单：老 fake 注入若沿用旧前缀仍能免疫，但不防"未来不小心造
            了新前缀"的情况；_is_fake 兜底加强。
          - 仅用 _is_fake：DB 读回的 messages（_load_prior_messages）不一定
            带这个 marker（schema 没存），白名单兜底识别为真实。
        """
        return is_real_tool_call(m)

    def _get_tool_history_depth(self) -> int:
        """近端全量窗：最近 N 轮真实 tool 消息一字不动。默认 10（2026-12-08 zhp
        梯度分层：10 轮左右保留全量，保证近期任务无损）。"""
        return resolve_depths()[0]

    def _get_tool_mid_depth(self) -> int:
        """中段边界：full<轮≤mid 走指针+摘要（现状）；轮>mid 远端激省
        （指针海卷行 + 历史 sys 注入过期标记）。默认 20。"""
        return resolve_depths()[1]

    def _get_tool_compact_min_chars(self) -> int:
        """content 字符数低于此值的 tool 行不压（短结果压成指针反而变大）。默认 100。"""
        return resolve_depths()[2]

    # 远端激省常量（梯度第三档）
    _ROLLUP_MIN_RUN = 4            # 连片不足此数不卷（避免微卷行）

    def _compact_old_tool_messages(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """就地压缩 payload 里的旧 tool 消息——只改 content，不动 DB。

        三层压缩（2026-12-08 zhp 梯度分层，不一刀切）：
        1. tool response content → CMP 指针（>full 轮；原有）
        2. assistant tool_calls 参数 → 摘要指针（>full 轮，白名单豁免；原有）
        3. 远端激省（>mid 轮）：指针海按连片卷成一个伪工具对

        条件（AND）：真实 tool 行 且 > full 轮之前。
        fake（sys_/narrative_/fake_ 前缀）一律跳过，永不压缩：sys 是本轮
        工作面板（slow_ctx，不落库、无原文可召回），narrative 是段叙事。
        """
        depth = self._get_tool_history_depth()
        mid_depth = max(depth, self._get_tool_mid_depth())
        min_chars = self._get_tool_compact_min_chars()

        # 从后往前数真实 tool 行，定位"最近 depth 个真实 tool 行"之前的那些行
        real_tool_indices: list[int] = []
        for idx, m in enumerate(messages):
            if m.get("role") != "tool":
                continue
            if not self._is_real_tool_call(m):
                # fake / 未识别格式 → 不计入 depth、不参与压缩
                continue
            real_tool_indices.append(idx)

        # depth=0 表示无活跃窗口，全部候选；depth>0 时最近 depth 条不压
        if depth > 0 and len(real_tool_indices) <= depth:
            return list(messages)
        candidates_to_compress = set(real_tool_indices[:-depth]) if depth > 0 else set(real_tool_indices)

        if not candidates_to_compress:
            return list(messages)

        # 梯度第三档边界：远端 = mid 轮以前的所有行。
        # 锚 = 第 mid_depth 新的真实行在输入里的下标。
        # 注意 sys 环境注入不参与远端判定（2026-12-11 zhp）：slow_ctx 自 R1
        # 起常驻内存不落库，每 wake 的注入块就是**本轮正在用的唯一一份**——
        # 按轮数把它们当"旧的"标过期，等于打掉自己的待办面板/近期经历/社交
        # 关系（实测 wake 3307：第 21 轮起 4 块全变墓碑，且 DB 里没有原文、
        # recall_tool_result 也取不回）。sys 注入永不压缩、永不省略；
        # 它们的"更新"是每 wake 重新注入一次，不是就地改写。
        far_call_ids: set[str] = set()
        if len(real_tool_indices) > mid_depth:
            for idx in real_tool_indices[:-mid_depth]:
                far_call_ids.add(str(messages[idx].get("tool_call_id") or ""))

        # ── 收集旧轮 tool_call_id → 工具名映射 (用于关联 assistant 的 tool_calls) ──
        # 一个 assistant 消息的 tool_calls 里有多个调用, 每个有 id;
        # 对应的 tool response 也有 tool_call_id。如果某个 tool_call_id
        # 对应的 response 在压缩候选里, 那这个 tool_call 的入参也该压。
        old_call_ids_compressible: set[str] = set()  # 可压缩的 tool_call_id
        for idx in candidates_to_compress:
            m = messages[idx]
            tid = str(m.get("tool_call_id") or "")
            name = str(m.get("name") or "")
            if tid and name and name not in TOOL_CALLS_COMPACT_WHITELIST:
                old_call_ids_compressible.add(tid)

        result: list[dict[str, Any]] = []
        for idx, m in enumerate(messages):
            role = m.get("role")
            # ── Layer 1: 压缩 tool response content (原有) ──
            if idx in candidates_to_compress and role == "tool":
                content = str(m.get("content") or "")
                if len(content) <= min_chars:
                    # 短结果保留——压成 ~150 字符指针反而扩大上下文
                    result.append(m)
                    continue
                tid = str(m.get("tool_call_id") or "")
                name = str(m.get("name") or "")
                # {**m} 透传段号盖章等元数据（2026-12-08 批5 实案：重建裸 dict
                # 丢 segment_index，多苏醒场景行失去段归属）
                result.append({
                    **m,
                    "role": "tool",
                    "tool_call_id": tid,
                    "name": name,
                    "content": self._render_tool_pointer(m, tid, name),
                })
                continue

            # ── Layer 2: 压缩旧轮 assistant 的 tool_calls 入参 (新增) ──
            if role == "assistant" and m.get("tool_calls"):
                tc_list = m["tool_calls"]
                # 检查这个 assistant 的 tool_calls 有没有在可压缩集合里
                has_compressible = any(
                    str(tc.get("id") or "") in old_call_ids_compressible
                    for tc in tc_list
                )
                if has_compressible:
                    new_tc = []
                    for tc in tc_list:
                        tid = str(tc.get("id") or "")
                        fn = tc.get("function") or {}
                        name = fn.get("name") or ""
                        if tid in old_call_ids_compressible:
                            # 压成指针: 保留工具名 + 入参摘要
                            new_tc.append({
                                "id": tid,
                                "type": "function",
                                "function": {
                                    "name": name,
                                    "arguments": self._render_tool_call_args_pointer(name, fn.get("arguments", "")),
                                },
                            })
                        else:
                            # 白名单工具 or depth 内的 → 保留原样
                            new_tc.append(dict(tc))
                    new_m = dict(m)
                    new_m["tool_calls"] = new_tc
                    result.append(new_m)
                    continue

            result.append(m)
        if far_call_ids:
            result = self._consolidate_far_pointer_runs(result, far_call_ids)
        return result

    def _consolidate_far_pointer_runs(
        self, rows: list[dict[str, Any]], far_call_ids: set[str]
    ) -> list[dict[str, Any]]:
        """远端指针海卷行（刀 B，2026-12-08 zhp）：连片的 (assistant 调用 +
        CMP 指针结果) 全部远端 → 卷成一个伪工具对（name 计数 + 最近三例 id）。

        连片被任何「非本模式行」打断：user/system 行、非指针/非远端结果、
        混有非远端调用的 assistant 行、带正文的 assistant 行。
        卷行只动 payload，DB 不动；伪对与 segment_narrative 同形（sanitize
        已验证兼容）；id 不入 real 白名单 → 天然免疫后续压缩。

        ⚠ 配对完整性（2026-12-10 晚线上 400 实案）：指针行只有在"它的调用者
        也在这个连片里"时才允许被卷——否则会出现「调用者留下（带正文不卷）
        而结果被卷走」→ 悬空 tool_calls → DS 400 "An assistant message with
        'tool_calls' must be followed by tool messages"（14:41 wake 3216
        call_24 实证：todo 调用者带正文留在 [21]，其指针结果被并进
        terminal×3、todo×1 的卷行）。故用 pending 集跟踪：连片内声明过的
        call id 必须也在连片内收到结果，收不齐就整片原样保留。
        """
        out: list[dict[str, Any]] = []
        run: list[dict[str, Any]] = []
        run_tools: list[tuple[str, str]] = []  # (工具名, tid)
        run_pending: set[str] = set()  # 连片内已声明未收结果的 tool_call_id

        def _is_far_pointer(m: dict[str, Any]) -> bool:
            return (m.get("role") == "tool"
                    and str(m.get("content") or "").startswith("{CMP}")
                    and str(m.get("tool_call_id") or "") in far_call_ids)

        def _is_far_caller(m: dict[str, Any]) -> bool:
            if m.get("role") != "assistant" or m.get("content"):
                return False
            tcs = m.get("tool_calls")
            if not isinstance(tcs, list) or not tcs or self._is_sys_tool_msg(m):
                return False
            return all(str(tc.get("id") or "") in far_call_ids for tc in tcs
                       if isinstance(tc, dict))

        def _flush() -> None:
            nonlocal run, run_tools, run_pending
            if not run:
                return
            # 配对不完整（有调用者没等到结果，或反之）→ 整片原样保留，
            # 宁可不省这些字符也不能发出非法 payload
            if len(run_tools) < self._ROLLUP_MIN_RUN or run_pending:
                out.extend(run)
            else:
                counts: dict[str, int] = {}
                for name, _ in run_tools:
                    counts[name] = counts.get(name, 0) + 1
                top = sorted(counts.items(), key=lambda kv: -kv[1])[:6]
                head = "、".join(f"{n}×{c}" for n, c in top)
                extra = len(run_tools) - len(top)
                more = f" 等{len(run_tools)}项" if extra > 0 else ""
                samples = " ".join(f"recall_tool_result({t})" for _, t in run_tools[-3:])
                tid = f"cmp_rollup_{len(out):04d}"
                out.append({
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{"id": tid, "type": "function",
                                    "function": {"name": "tool_history_rollup",
                                                 "arguments": "{}"}}],
                })
                out.append({
                    "role": "tool",
                    "tool_call_id": tid,
                    "name": "tool_history_rollup",
                    "content": f"[远端工具明细已卷收] {head}{more}。逐条原文在库；最近三例: {samples}",
                })
            run = []
            run_tools = []
            run_pending = set()

        for m in rows:
            if _is_far_caller(m):
                run.append(m)
                for tc in (m.get("tool_calls") or []):
                    tid = str(tc.get("id") or "") if isinstance(tc, dict) else ""
                    if tid:
                        run_pending.add(tid)
            elif (_is_far_pointer(m)
                    and str(m.get("tool_call_id") or "") in run_pending):
                # 只有本连片里声明过的调用，其结果才可并入——孤儿指针 / 调用者
                # 未被卷的指针都会打断连片（见上方 400 实案）
                run.append(m)
                tid = str(m.get("tool_call_id") or "")
                run_pending.discard(tid)
                run_tools.append((str(m.get("name") or "?"), tid))
            else:
                _flush()
                out.append(m)
        _flush()
        return out

    @staticmethod
    def _render_tool_pointer(m: dict[str, Any], tid: str, name: str) -> str:
        """生成"已压缩"指针文本——薄壳，实现见 infrastructure.ai.tool_compaction。

        估计与执行同源：经历流 T0 预算直接调模块级 render_tool_pointer，
        两边字符数必须逐字一致，薄壳只做参数适配（测试也按旧签名调）。
        """
        return render_tool_pointer(name, str(m.get("content") or ""), tid)

    @staticmethod
    def _render_tool_call_args_pointer(name: str, args_str: str) -> str:
        """旧轮 assistant tool_calls 入参摘要指针——薄壳，实现见 tool_compaction。"""
        return render_tool_call_args_pointer(name, args_str)

    def _split_by_wake_boundary(
        self, messages: list[dict[str, Any]]
    ) -> list[tuple[int | None, list[dict[str, Any]]]]:
        """按 wake 段号切分（2026-12-08 zhp：分段与 user 实体无关）。

        设计语义本来就是按 wake 切：``session_db.advance_segment`` 每个 wake
        推进一次，同 wake 全部消息（user/assistant/tool/sys_tool 注入）共享
        同一 ``segment_index``（单调递增，跨 wake 续跑时由 get_messages 从
        DB 行带回来）。旧实现按「真实 user 行」切段是与该语义脱钩的残留
        （docstring 自己承认），今收编到唯一键上。

        返回 ``[(段号, 消息行)]``：无段号字段（wake 内新增的内存行）跟随
        前一条的段号；全部无段号 = 单段（当前 wake），段号 None。
        """
        segments: list[tuple[int | None, list[dict[str, Any]]]] = []
        current: list[dict[str, Any]] = []
        cur_seg: int | None = None

        for m in messages:
            si = m.get("segment_index")
            si = si if isinstance(si, int) and si >= 0 else None
            if si is not None and si != cur_seg and current:
                segments.append((cur_seg, current))
                current = []
            if si is not None:
                cur_seg = si
            current.append(m)

        if current:
            segments.append((cur_seg, current))
        return segments

    def _load_narrative_for_segment(
        self, segment: list[dict[str, Any]], segment_index: int | None = None
    ) -> str | None:
        """加载段叙事（只读）。

        segment_index 优先用分段键直给的 wake 序号（2026-12-08 起
        ``_split_by_wake_boundary`` 单源供给）；未提供时回退从段内消息
        盖章字段提取（旧行为）。"""
        from domain.memory.memory.summaries.consolidation_runtime import (
            load_segment_narrative,
        )

        # 尝试从段中提取 session_id 和 segment_index
        session_id = None
        segment_index = None

        # 从 assistant 消息的 tool_calls 中找 session_id
        for m in segment:
            if m.get("tool_calls"):
                try:
                    calls = m["tool_calls"] if isinstance(m["tool_calls"], list) else json.loads(m["tool_calls"] or "[]")
                    for call in calls:
                        args_str = call.get("function", {}).get("arguments", "{}")
                        args = json.loads(args_str) if isinstance(args_str, str) else args_str
                        if "session_id" in args:
                            session_id = args["session_id"]
                            break
                except Exception:
                    pass

        # session_id 还没找到时，用 agent 当前 session（continuation 场景同 session 复用）
        if not session_id and getattr(self, "session_id", None):
            session_id = self.session_id

        if not session_id:
            return None

        # segment_index：分段键直给优先；否则回退 message 自带的持久化字段
        # （wake 序号，session_db.append_message 逐行盖章；2026-12-02 验证：
        # 库内 0 条 NULL/伪 0）。「count - user 数 - 1」反推已退役：它在
        # prev_history 被 slow_ctx 注入的 user 消息污染时算错，曾把 19 个段
        # 引到同一条叙事——错误的叙事比没有叙事更糟，字段缺失就老实走无叙事
        # （收缩降级）。
        if segment_index is None:
            for m in segment:
                si = m.get("segment_index")
                if isinstance(si, int) and si >= 0:
                    segment_index = si
                    break

        if not session_id or segment_index is None:
            return None

        # 只读加载（惰性补生成已退役：读路径永不调 LLM，应急压缩走 _shrink_segment 兜底）
        return load_segment_narrative(session_id, segment_index)

    def _append_narrative_to_messages(
        self,
        target: list[dict[str, Any]],
        narrative: str,
        original_segment: list[dict[str, Any]],
        *,
        segment_index: int = 0,
    ) -> None:
        """将叙事作为 fake tool call 追加到 messages。"""
        # 提取段的时间信息
        time_range = self._extract_time_range(original_segment)

        content = f"> [回顾 · 非新事件] {time_range}\n\n{narrative}"

        # tool_call id 用 segment_index 做种子（确定性约束见 docs/architecture/
        # llm-input-assembly.md）——避免运行期 _sys_tool_counter 计数随唤醒顺序漂移，
        # 让 run_conversation 跟 assemble_llm_input 回溯产出同一个 tool_call_id。
        tid = f"narrative_{segment_index:03d}"

        target.append({
            "role": "assistant",
            "content": None,
            "tool_calls": [{
                "id": tid,
                "type": "function",
                "function": {"name": "segment_narrative", "arguments": "{}"},
            }],
        })
        target.append({
            "role": "tool",
            "tool_call_id": tid,
            "name": "segment_narrative",
            "content": content,
        })

    def _extract_time_range(self, segment: list[dict[str, Any]]) -> str:
        """从段中提取时间范围。"""
        import time
        timestamps = []
        for m in segment:
            ts = m.get("timestamp")
            if ts:
                try:
                    timestamps.append(float(ts))
                except (ValueError, TypeError):
                    pass

        if len(timestamps) >= 2:
            start = time.localtime(timestamps[0])
            end = time.localtime(timestamps[-1])
            return f"{time.strftime('%m-%d %H:%M', start)}-{time.strftime('%H:%M', end)}"
        elif timestamps:
            start = time.localtime(timestamps[0])
            return time.strftime('%m-%d %H:%M', start)
        return ""

    def _is_rollup_row(self, m: dict[str, Any]) -> bool:
        """判定是否卷行对的成员（assistant 占位行或 tool 结果行）。"""
        if str(m.get("tool_call_id") or "").startswith("cmp_rollup_"):
            return True
        tcs = m.get("tool_calls")
        if isinstance(tcs, list):
            return any(
                str(tc.get("id") or "").startswith("cmp_rollup_")
                for tc in tcs if isinstance(tc, dict)
            )
        return False

    def _shrink_segment(self, segment: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """降级处理：保留段内卷行摘要 + 段首尾消息（保序）。

        2026-12-08 zhp 批5：活会话的历史段必然无叙事（consolidation 只在
        session end 生成），旧降级=首尾各 2 条——把 CMP 卷行摘要一并扔掉，
        长中段工作的可追溯性归零（多轮苏醒场景实案）。改为：卷行对全保留
        （已是紧凑计数摘要+可召回 id）+ 首尾各 2 条。
        """
        if len(segment) <= 4:
            return segment
        keep = set(range(2)) | set(range(len(segment) - 2, len(segment)))
        out: list[dict[str, Any]] = []
        for i, m in enumerate(segment):
            if i in keep or self._is_rollup_row(m):
                out.append(m)
        return out

    # ── T-w 当前轮阶段纪要（批2，2026-12-08 zhp）────────────────────────
    # 折叠链第一环：活 wake 自己的折叠形态（经历流「一个 fold 一生」的
    # 出生前移——wake 结束由 consolidation 段叙事接管，纪要随内存消亡）。
    # 优先级：手动总结（record_thought tag=stage_summary，区间内最近一条，
    # 零延迟直用）> 后台就绪纪要（call_llm 走 model.summary 摘要档）。
    # 触发非阻塞：超限即后台生成，组装侧不等待（读路径纪律不破）；
    # 未就绪期间由兜底阀先顶。纪要纯内存、不入正文历史、不入 DB。
    _WAKE_DIGEST_TAIL = 50               # verbatim 尾巴条数（与兜底阀同一数字）
    _WAKE_DIGEST_ROW_CLAMP = 400         # 生成原料逐行截断
    _WAKE_DIGEST_PROMPT_CLAMP = 100_000  # 生成原料总字符钳制（保生成调用可进上下文）

    # 一张图按多少 token 估（2026-12-24 用真机 usage 反推校准）。
    # 真机实测（1024x663 JPEG，140KB）：9 张图 真实 prompt_tokens 29211、
    # 纯文字估 22766 → 图占 6445，即每张 ≈716 token；另一批 8 张反推
    # 1208~1302。取 1000 作中位口径（略偏保守，宁可早触发压缩）。
    _IMAGE_TOKEN_EST = 1000

    def _est_tokens(self, rows: list[dict[str, Any]]) -> int:
        """token 估算：中文为主 ~1.5-1.6 chars/token，英文 ~4——/1.8 保守口径，
        确保该压缩时能真正触发。**含 args**：tool_calls 的 JSON（id/name/
        arguments 线格式）真实进 payload，旧口径漏计 ≈38%（2026-12-08
        实测 230 行调用 ≈4.3万字符）——预算数学必须算它。

        **图片不数字符**（2026-12-24 根修）。旧口径对 content parts 直接
        `str(...)` 再数长度——base64 的 `data:image/jpeg;base64,/9j/4AAQ…`
        被当正文数字符：一张 1024x663 截图 base64 ≈19 万字符 → 折 8.6 万
        token，而模型实际只按 ≈1000 token 计（虚高 80~90 倍）。后果：一挂
        截图就每轮判「超预算」→ 兜底阀把历史砍到 50 条，流水/经历流/待办
        面板全被剃掉（2026-12-24 09:19 实案：51 条 = 系统提示 + 50）。
        现在图片按张计固定值，正文仍按字数。
        """
        total = 0
        images = 0
        for m in rows:
            content = m.get("content")
            if isinstance(content, list):
                for part in content:
                    if not isinstance(part, dict):
                        total += len(str(part))
                        continue
                    if part.get("type") == "image_url":
                        images += 1
                    else:
                        total += len(str(part.get("text") or ""))
            else:
                total += len(str(content or ""))
            if m.get("tool_calls"):
                total += len(json.dumps(m["tool_calls"], ensure_ascii=False))
        return int(total / 1.8) + images * self._IMAGE_TOKEN_EST

    def _refold_watermark(self, var_limit: int) -> int:
        """替换水位（两水位之 B）：可压部分超过它且纪要覆盖点已落后 → 重生成。
        生成水位 A = var_limit 本身。防抖是天然的：折叠后尾部要重新长出
        ~TAIL 条新内容切点才会推进。"""
        try:
            ratio = float(os.environ.get("COMPRESSION_DIGEST_REFOLD_RATIO", "1.3"))
        except Exception:
            ratio = 1.3
        return int(var_limit * max(ratio, 1.0))

    def _maybe_fold_wake_digest(
        self, compressed: list[dict[str, Any]], var_limit: int
    ) -> list[dict[str, Any]]:
        """超限后的第一吸收层（在兜底阀之前）。返回非 system 行。"""
        fold_point = len(compressed) - self._WAKE_DIGEST_TAIL
        if fold_point <= 0:
            return compressed[-50:]

        manual = self._scan_manual_summary(compressed[:fold_point])
        dg = getattr(self, "_wake_digest", None)
        auto_usable = (
            dg and dg.get("text")
            and dg.get("session_id") == getattr(self, "session_id", None)
            and isinstance(dg.get("covered"), int) and 0 < dg["covered"] <= fold_point
        )
        if manual:
            text, covered, source = manual, fold_point, "manual"
        elif auto_usable:
            text, covered, source = dg["text"], dg["covered"], "auto"
        else:
            text, covered, source = "", 0, ""

        if text:
            payload = self._digest_row(text, covered, source) + compressed[covered:]
            if self._est_tokens(payload) <= var_limit:
                logger.info(
                    "wake digest fold: covered=%d tail=%d source=%s",
                    covered, len(compressed) - covered, source,
                )
                return payload
            # 纪要在手但仍超（纪要太老/尾巴太重）→ 掉到触发/阀判定

        # 触发后台生成（非阻塞，组装侧不等）：无【可用】纪要必触发（他
        # session 残留/覆盖点落后的不算数）；有可用旧纪要且超替换水位且
        # 覆盖点已落后才重触发。手动总结在场时不自动生成（尊重优先级：
        # 模型自己写的比机械摘要可信，尾巴过重由阀兜）。
        need_gen = (
            not manual
            and not getattr(self, "_digest_gen_busy", False)
            and (
                not text
                or (dg and isinstance(dg.get("covered"), int)
                    and dg["covered"] < fold_point
                    and self._est_tokens(compressed) > self._refold_watermark(var_limit))
            )
        )
        if need_gen:
            self._spawn_digest_generation(compressed[:fold_point], fold_point)
        return compressed[-50:]

    def _scan_manual_summary(self, rows: list[dict[str, Any]]) -> str:
        """扫描折叠区间内最近一条手动阶段总结（record_thought tag=stage_summary）。

        用 tag 精确判定、不做模糊猜测（2026-12-08 zhp：有手动总结就直接用，
        零生成延迟、质量更高）；没有返回空串。"""
        best = ""
        for m in rows:
            if m.get("role") != "assistant":
                continue
            calls = m.get("tool_calls") or []
            if isinstance(calls, str):
                try:
                    calls = json.loads(calls)
                except Exception:
                    continue
            for call in calls if isinstance(calls, list) else []:
                fn = call.get("function") if isinstance(call, dict) else None
                if not isinstance(fn, dict) or fn.get("name") != "record_thought":
                    continue
                args = fn.get("arguments")
                try:
                    args = json.loads(args) if isinstance(args, str) else (args or {})
                except Exception:
                    continue
                if str((args or {}).get("tag") or "").strip() != "stage_summary":
                    continue
                content = str((args or {}).get("text") or "").strip()
                if content:
                    best = content  # 区间内最后一条
        return best

    def _digest_row(self, text: str, covered: int, source: str) -> list[dict[str, Any]]:
        """纪要行：伪工具对（与 segment_narrative 同形，payload sanitize 兼容）；
        dump 可见（进 payload → llm_payload_dumps 全量源）。"""
        tid = "wake_digest_000"
        label = "手动总结" if source == "manual" else "后台纪要"
        content = f"> [当前轮阶段纪要 · 已折叠 {covered} 条 · {label}]\n\n{text}"
        return [
            {"role": "assistant", "content": None,
             "tool_calls": [{"id": tid, "type": "function",
                             "function": {"name": "wake_digest", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": tid, "name": "wake_digest", "content": content},
        ]

    def _build_digest_prompt(self, rows: list[dict[str, Any]]) -> str:
        """生成原料：逐行截断 + 总量钳制（钳掉最旧端，保住近端），
        按时间序输出。"""
        parts: list[str] = []
        total = 0
        for m in reversed(rows):
            content = str(m.get("content") or "").strip()
            if not content:
                continue
            if len(content) > self._WAKE_DIGEST_ROW_CLAMP:
                content = content[: self._WAKE_DIGEST_ROW_CLAMP] + "…（截断）"
            if total + len(content) > self._WAKE_DIGEST_PROMPT_CLAMP:
                parts.append("…（更早内容已省略）")
                break
            parts.append(f"[{m.get('role') or '?'}] {content}")
            total += len(content)
        parts.reverse()
        return "以下是我本阶段的工作过程记录，请压缩成阶段纪要：\n\n" + "\n".join(parts)

    def _spawn_digest_generation(self, rows: list[dict[str, Any]], covered: int) -> None:
        """后台线程生成当前轮阶段纪要（非阻塞；失败/为空静默降级为阀）。"""
        self._digest_gen_busy = True
        prompt = self._build_digest_prompt(rows)
        session_id = getattr(self, "session_id", None)

        def _work():
            import time as _t
            _t0 = _t.monotonic()
            try:
                from infrastructure.ai.llm import call_llm
                text = (call_llm(prompt, system_prompt=(
                    "你是执行阶段纪要助手。把一段工作过程压缩成简明纪要："
                    "正在做什么/已得到的关键结果与结论/还剩什么没做。"
                    "只输出纪要正文，500 字以内，不要客套。")) or "").strip()
                if text:
                    self._wake_digest = {
                        "session_id": session_id, "covered": covered,
                        "text": text, "source": "auto",
                    }
                    logger.info("wake digest gen: done covered=%d chars=%d in %.1fs",
                                covered, len(text), _t.monotonic() - _t0)
                else:
                    logger.info("wake digest gen: empty covered=%d", covered)
            except Exception:
                logger.info("wake digest gen: failed covered=%d", covered, exc_info=True)
            finally:
                self._digest_gen_busy = False

        logger.info("wake digest gen: start covered=%d rows=%d", covered, len(rows))
        threading.Thread(target=_work, daemon=True, name="wake-digest").start()

    # ──────────────────── Tool Output Archiving ────────────────────

    # 工具输出超过此长度则归档（5000 字符）
    _ARCHIVE_THRESHOLD_CHARS = 5000


    def _peek_signalled(self) -> list[dict]:
        """只读取内存信号池（不清空）。失败返回空 list。"""
        try:
            from domain.lifecycle.session_events import peek_signalled_events
            return peek_signalled_events()
        except Exception:
            return []

    def _has_uninjected_signalled_events(self) -> bool:
        """内存池里是否有「未在本 wake 注入过」的新事件。

        _injected_signal_event_ids 记录本 session 已经注入给模型的事件 id，
        用于去重——避免模型在同一 wake 里被同一事件反复打断。
        """
        events = self._peek_signalled()
        if not events:
            return False
        return any(
            e.get("event_id") not in self._injected_signal_event_ids
            for e in events
        )

    # ── 工具节点抢占（spec 008 慢工具让路）──────────────────────────────
    # 响应策略的另一半：LLM 节点早已「有人叫就掐断重想」，工具节点此前是
    # 等结果时盯同一份「有人叫」清单：有新事件 → 宽限内没完就让路（转后台 +
    # 回执），结局稍后走 tool_result 事件回来。没人叫则一切照旧。等待本身
    # 门铃化（2026-12-21 zhp）：工具完成与「有人叫」两个源都即醒，轮询超时
    # 只作丢铃兜底。

    def _run_tool(self, name: str, arguments: dict[str, Any], session_id: str,
                  tool_call_id: str | None = None) -> tuple[str, bool]:
        """派发一次工具调用，等结果期间盯「有人叫」；返回 (结果文本, 是否已让路)。

        没人叫 → 等到工具自己返回，行为与直接 registry.dispatch 逐字一致。
        看到清单内新事件 → 让路：工具转后台继续跑，这里回一张「执行中」回执。
        宽限（grace_s）只对事件到达时还没跑过 no_grace_after_s 的调用生效，
        缺省免宽限线是 0——一叫就让，时效优先（zhp 2026-12-21）；要给快调用
        留便车，按实例配 tool_yield.no_grace_after_s。

        永不重复派发：后台线程没起来 = 工具还没执行，这里直接派发（与改动前
        一致）；此后巡视出任何问题都退回「照常等结果」。
        """
        import time as _time
        from domain.lifecycle.session_events import (
            register_arrival_event as _reg_arrival,
            unregister_arrival_event as _unreg_arrival,
        )

        policy = getattr(self, "tool_yield_policy", None)
        instance_id = self.instance_id or ""
        # 后台名额满了不在这里挡：任务线程自己排队等空位（先来的先上）。
        if (policy is None or not policy.active or not instance_id
                or getattr(self, "_tool_yield_streak", 0) >= policy.max_yields):
            return registry.dispatch(name, arguments, session_id=session_id), False

        try:
            job = _tool_jobs.start_job(
                instance_id=instance_id, session_id=session_id, tool_name=name,
                tool_call_id=tool_call_id or "", arguments=arguments,
                started_at=_time.time(), db=self.session_db, policy=policy,
            )
        except Exception:
            logger.warning(
                "TOOL_YIELD_START_FAILED tool=%s — 后台线程没起来，直接派发", name, exc_info=True,
            )
            return registry.dispatch(name, arguments, session_id=session_id), False
        kinds = frozenset(policy.kinds)
        grace_from: float | None = None
        no_grace = False
        # 双源一颗铃：工具完成由微线程转投到 wake，与「有人叫」共用——两种到
        # 来都即醒。门铃只是延迟优化：事实判定（结果 / 信号池 / stamp）每拍
        # 重推，丢了铃最多退回一个轮询周期。
        wake = threading.Event()
        _reg_arrival(instance_id, wake)
        threading.Thread(
            target=lambda: (job.done.wait(), wake.set()),
            daemon=True, name=f"tool-yield-wake-{name}",
        ).start()
        try:
            while True:
                wake.wait(TOOL_YIELD_POLL_S)
                wake.clear()
                with job.lock:
                    if job.result is not None:
                        return job.result, False   # 无人叫或宽限内返回：不留任何痕迹
                if job.no_yield:
                    continue
                now = _time.time()
                try:
                    if grace_from is None:
                        signalled = self._yield_signalled_since(job.started_at, kinds)
                        if signalled is None:
                            continue
                        # 宽限从第一条新事件到达时算起（早于工具起点的按起点算）；
                        # 后续事件不延长宽限——grace_from 只赋一次。已跑过
                        # no_grace_after_s 的把宽限视作已耗尽；缺省线是 0 =
                        # 一叫就让、不等宽限（zhp 2026-12-21：时效性最重要）。
                        grace_from = max(signalled, job.started_at)
                        if grace_from - job.started_at >= policy.no_grace_after_s:
                            grace_from -= policy.grace_s
                            no_grace = True
                    if now - grace_from < policy.grace_s:
                        continue
                    if not _tool_jobs.claim_yield(job, policy=policy):
                        continue   # 工具恰在此刻返回，或落账失败（已置 no_yield）
                except Exception:
                    logger.warning(
                        "TOOL_YIELD_WAIT_FAILED job=%s tool=%s — 退回照常等结果",
                        job.job_id, name, exc_info=True,
                    )
                    _tool_jobs.abandon(job)
                    continue
                self._tool_yield_streak += 1
                queued = _tool_jobs.is_waiting(job)
                logger.info(
                    "TOOL_YIELD job=%s tool=%s waited=%.1fs grace=%.1fs%s streak=%d queued=%s "
                    "— 转后台%s，先回应新事件",
                    job.job_id, name, now - job.started_at, policy.grace_s,
                    " no-grace" if no_grace else "", self._tool_yield_streak,
                    queued, "排队" if queued else "",
                )
                return _tool_jobs.receipt_text(job), True
        finally:
            _unreg_arrival(instance_id, wake)

    def _oldest_unseen_preempt_event(self, kinds: frozenset[str]) -> float | None:
        """队列即事实（zhp 2026-12-21「没消费=算数，消费了=不算数」）：本实例
        未消费、从未展示过的清单内事件里最早一条的生成时刻；没有则 None。

        跨进程路径的「见过没有」以此为准——事件被消费（投进对话）才算见过，
        不再拿标记 mtime 对调用/工具起点猜：拼上下文的零点几秒缝会把事件夹漏
        （2026-12-21 11:54 实弹：事件插在扫描后、起点前，扫描没带上、打断判
        定又当旧账，两头不认在队列里躺了 9 秒）。pop_due_events 只读不消费、
        走 idx_events_unconsumed 索引，按铃叫醒时查一次代价可忽略。
        """
        if not self.instance_id or not kinds:
            return None
        try:
            from datetime import datetime as _dt

            from domain.lifecycle.events import _event_bus

            due = _event_bus.pop_due_events(
                limit=50, fresh_only=True,
                channel_prefix=f"instance:{self.instance_id}",
            )
        except Exception:
            logger.debug("unseen preempt scan failed", exc_info=True)
            return None
        oldest: float | None = None
        for ev in due:
            if ev.get("kind") not in kinds:
                continue
            try:
                ts = _dt.fromisoformat(str(ev.get("created_at") or "")).timestamp()
            except Exception:
                continue
            if oldest is None or ts < oldest:
                oldest = ts
        return oldest

    def _yield_signalled_since(self, started: float, kinds: frozenset[str]) -> float | None:
        """「有人叫」的信号时刻（epoch 秒）；没有则 None。

        两处并集：内存信号池里有清单内、本 wake 未注入的事件（进程内路径，
        入池时刻未知，按工具起点算）；队列里未消费、从未展示过的清单内事件
        （跨进程路径——事件被消费（投进对话）才算见过，见
        ``_oldest_unseen_preempt_event``）。
        """
        try:
            for ev in self._peek_signalled():
                if (ev.get("kind") in kinds
                        and ev.get("event_id") not in self._injected_signal_event_ids):
                    return started
        except Exception:
            pass
        return self._oldest_unseen_preempt_event(kinds)

    def _reconcile_tool_jobs(self, messages: list[dict[str, Any]]) -> int:
        """唤醒装好历史后对一次后台任务的账（spec 008 故事 4），返回补送的结局条数。

        重启前让了路的调用在这里收尾：没结局的补「被重启打断」，结局没送出
        的直接送进当前对话。文案与事件路径同源（yaml wake_prompt）。
        """
        if self.session_db is None or not self.instance_id or not self.session_id:
            return 0

        def _deliver(text: str) -> None:
            messages.append({"role": "user", "content": text, "tool_name": "wake_signal"})
            self._append_message(self.session_id, "user", text, tool_name="wake_signal")
            if self.audit_ctx is not None:
                try:
                    self.audit_ctx.recall("wake_signal", text)
                except Exception:
                    logger.debug("Failed to dual-write reconciled tool job", exc_info=True)

        return _tool_jobs.reconcile_tool_jobs(self.session_db, deliver=_deliver)

    def _revoke_rest_and_resume(self, rest_call: dict) -> bool:
        """撤销 rest() 的副作用，让 affair 回到 RUNNING 以便处理新事件。

        rest() 返回的 sentinel 字段决定回滚策略：
        - set_alarm=True / reused_alarm_id：本次 rest 新建了闹钟 → cancel 它
        - affair_id 非空：本次 rest 把 affair 改了 BLOCKED → 改回 RUNNING +
          clear_wait_intent
        - reused_alarm_id 仅在 reuse 路径出现：那个闹钟是别处管理的，**不 cancel**，
          只回滚 affair 副作用（模型会重新决定，可能再次 rest 复用它）

        任何一步失败都返回 False（保持原 rest 生效，让 cron 兜底处理新事件）。
        成功返回 True，调用方据此决定是否继续循环。
        """
        try:
            import json as _json
            raw = rest_call.get("result") or ""
            # 从 tool result 字符串里解析 rest 的 sentinel 字段
            try:
                data = _json.loads(raw)
            except Exception:
                return False

            aid = data.get("affair_id")
            reused_id = data.get("reused_alarm_id")
            set_alarm_field = data.get("set_alarm", None)
            wake_at = data.get("wake_at") or ""

            # 判断是否本次 rest 新建了闹钟：
            # - reuse 路径：set_alarm=False + reused_alarm_id=<id> → 复用，**不取消**
            # - until 路径：set_alarm 字段缺失（None）→ 隐含新建了，需取消
            # - 无 affair 兜底路径：affair_id=None 但也新建了闹钟
            is_new_alarm = (set_alarm_field is None) and bool(wake_at) and not reused_id

            # 1. cancel 本次 rest 新建的闹钟（reuse 的不动，那是别处管理的）
            if is_new_alarm:
                try:
                    from domain.lifecycle.alarms import list_pending_alarms, cancel_alarm
                    # dedup 保证 (timer, wake_at) 唯一；按 fire_at 精确匹配后取消
                    for a in list_pending_alarms("timer"):
                        if (a.get("fire_at") or "") == wake_at:
                            cancel_alarm(a.get("id"))
                            break
                except Exception as exc:
                    logger.warning("revoke_rest: cancel alarm failed: %s", exc)

            # 2. 回滚 affair：BLOCKED → RUNNING + clear WaitIntent
            if aid:
                from domain.lifecycle.affairs.runtime import (
                    update_affair, clear_wait_intent,
                )
                from domain.lifecycle.state_machine import AffairStatus
                update_affair(aid, status=AffairStatus.RUNNING)
                clear_wait_intent(aid)

            # 3. 给 rest result 打 revoked 标记。段折叠摘要（_segment_rest_digest）
            #    据此跳过这次 rest 的 mental_context——它是"打算休息时"的状态，
            #    被 revoke 后模型继续做的工作不在其中；直接用会漏工作 + 带过时
            #    的"等 XX 闹钟"状态。
            try:
                data["__revoked__"] = True
                rest_call["result"] = _json.dumps(data, ensure_ascii=False, default=str)
            except Exception:
                pass

            return True
        except Exception as exc:
            logger.warning("revoke_rest: failed (keeping rest as-is): %s", exc)
            return False

    def _inject_due_db_events(self, messages: list[dict[str, Any]]) -> bool:
        """跨进程兜底：每次 _chat 开头直扫 DB events 表，取本实例到期的人类消息。

        背景（2026-09-16 伽马案例）：mid-session 信号池
        （session_events._pending_inject）是进程内存。多进程部署下消息入站跑在
        实例子进程，而 agent 可能跑在 master——内存池跨进程不可见，
        _inject_signalled_events 永远捞不到；原有的 DB 扫描兜底只在"模型整轮
        不调工具收尾"时触发，长工具链 wake 里人类消息会滞留数十分钟。

        这里在每次 _chat 开头补一路 DB 读取（pop_due_events 只读不消费），
        命中到期 message/group_message 就直接走 _consume_human_events
        （write-then-show，同文件原子事务投递），不依赖内存池。

        自愈路径：已投递（在 _injected_signal_event_ids）但 DB 消费仍未落
        的事件（事务失败/进程崩溃残留）→ 只补消费不渲染，避免双投。
        """
        if not self.instance_id:
            return False
        try:
            from domain.lifecycle.events import _event_bus
            due = _event_bus.pop_due_events(
                limit=10, channel_prefix=f"instance:{self.instance_id}"
            )
        except Exception:
            logger.debug("_inject_due_db_events scan failed", exc_info=True)
            return False

        candidates = [
            e for e in due
            if e.get("kind") in _AUTO_CONSUME_SIGNAL_KINDS
        ]
        if not candidates:
            return False

        new_events = [
            e for e in candidates
            if e.get("event_id") not in self._injected_signal_event_ids
        ]
        # 已投递但 DB 未消费（投递事务失败的残留）→ 只补消费，不重复渲染
        consumed_only = [e for e in candidates if e not in new_events]
        if consumed_only:
            still_failed = self._do_consume_events(consumed_only)
            if still_failed:
                logger.warning(
                    "DB-scan consume-retry still failing for %d event(s): %s "
                    "(already delivered to model; bookkeeping only)",
                    len(still_failed), still_failed,
                )

        if not new_events:
            return False

        from domain.lifecycle.event_registry import get_event_type
        summaries = []
        for ev in new_events:
            kind = ev.get("kind", "")
            td = get_event_type(kind)
            summaries.append({
                "event_id": ev.get("event_id"),
                "kind": kind,
                "display_name": td.display_name if td else kind,
                "description": td.description if td else "",
                "payload": ev.get("payload", {}),
            })
        failed_delivery = self._consume_human_events(summaries, messages)
        self._injected_signal_event_ids.update(
            s.get("event_id") for s in summaries if s not in failed_delivery
        )
        # 人叫速答档（2026-12-07）：mid-session 拾取带 perception_signal（人叫
        # 语音快道）且投递成功 → 下一通调用回 quick。例行 wake 深处拾到的人叫
        # 不该按标准档 high effort 思考（14:06 实证 9.3s 生成的主成分）——与
        # 11-29「事件首轮不思考」同一意图：人叫的答复就是新一轮的第一轮。
        _delivered = [s for s in summaries if s not in failed_delivery]
        if any(str(s.get("kind")) == "perception_signal" for s in _delivered):
            self._first_call_depth_pending = "quick"  # 2026-12-29 zhp 改回首轮快思考
            logger.info("voice pickup arms %s depth for next call",
                        self._first_call_depth_pending)
            self._tm_voice_wake = getattr(self, "wake_id", None)  # [观测] voice 首轮标记
        # 与 _inject_signalled_events 一致：登记 viewed，避免回复被关卡二拦一轮
        for ev in summaries:
            if ev in failed_delivery:
                continue
            try:
                cid = str((ev.get("payload") or {}).get("chat_id") or "")
                if cid:
                    from domain.lifecycle.channel_views import mark_channel_viewed
                    mark_channel_viewed(cid)
            except Exception:
                pass
        logger.info(
            "DB-scan mid-session pickup: injected %d message event(s) to instance=%s session=%s"
            + (" (%d delivery failed, will retry)" % len(failed_delivery) if failed_delivery else ""),
            len(summaries) - len(failed_delivery), self.instance_id, self.session_id,
        )
        return True

    def _merge_preempt_events(self) -> bool:
        """抢占取消时合并同类事件（2026-12-02 zhp 定案）。

        LLM 思考阶段被抢占 = 取消在飞调用重拼。此时被取消 wake 的源事件尚未
        得到回答，若信号池里已有同类同窗的新事件，把「旧事件 + 新事件」合并
        为一条重新投递：复用防抖合批的 accumulate 形态（_merged_texts，渲染
        侧 wake_prompt 的 _merged_texts_block 天然支持），主字段取最新一条。
        合并件替换池中散件，经软注入进入重拼请求——零延迟（合并在取消点
        发生，不引入窗口等待）。非同类/不同窗/缺源事件一律不合并（照旧）。
        """
        from domain.lifecycle import session_events as _se

        old = getattr(self, "_wake_source_event", None)
        if not old:
            return False
        old_payload = old.get("payload") or {}
        old_chat = str(old_payload.get("chat_id") or "")
        old_kind = str(old.get("kind") or "")
        if not old_chat or not old_kind:
            return False
        iid = self.instance_id or ""
        pool = _se.peek_signalled_events(instance_id=iid)
        kin = [
            e for e in pool
            if str(e.get("kind") or "") == old_kind
            and str((e.get("payload") or {}).get("chat_id") or "") == old_chat
            and e.get("event_id") is not None
        ]
        if not kin:
            return False

        def _content_of(p: dict) -> str:
            for k in ("transcript", "text", "summary"):
                v = str(p.get(k) or "").strip()
                if v:
                    return v
            return ""

        # accumulate 形态：_merged_texts 收旧主行 + 新主行；主字段=最新一条
        texts = [t for t in (old_payload.get("_merged_texts") or []) if isinstance(t, dict)]
        main_old = _content_of(old_payload)
        old_sender = str(old_payload.get("sender_name") or old_payload.get("sender_id") or "")
        if main_old and not any(t.get("text") == main_old for t in texts):
            texts.append({"sender": old_sender, "text": main_old[:200],
                          "at": str(old_payload.get("at") or "")})
        newest = kin[-1]
        newest_payload = newest.get("payload") or {}
        for e in kin:
            p = e.get("payload") or {}
            t = _content_of(p)
            if t:
                texts.append({"sender": str(p.get("sender_name") or p.get("sender_id") or ""),
                              "text": t[:200], "at": str(p.get("at") or "")})
        merged_payload = dict(newest_payload)
        merged_payload["_merged_texts"] = texts
        # 计数口径与 events.py accumulate 对齐：原始条数累计（旧计数+新到条数）
        merged_payload["_merged_count"] = (
            int(old_payload.get("_merged_count") or 1) + len(kin)
        )
        merged = dict(newest)
        merged["payload"] = merged_payload

        _se.consume_signalled_events_by_ids(
            {e.get("event_id") for e in kin}, instance_id=iid)
        _se.signal_new_events([merged], instance_id=iid)
        logger.info(
            "PREEMPT_MERGED kind=%s chat=%s folded=%d texts=%d",
            old_kind, old_chat, len(kin), len(texts),
        )
        return True

    def _inject_signalled_events(self, messages: list[dict[str, Any]]) -> None:
        """Notify the model when new events arrive mid-session (RUNNING state).

        Design principle — show = consume:
        - message / group_message: show full content + auto-consume in DB + clear from queue.
          Model gets the message immediately, no need to call sense_event_detail separately.
        - Other event types (routine, timer, etc.): show only ID + type, no auto-consume.
          Model decides when/whether to call sense_event_detail.

        Uses peek_signalled_events so the queue is NOT cleared here by default.
        Only message events call consume_signalled_events (which clears the queue).

        Returns bool: True if a "normal" event (message/group_message/non-system) was
        consumed — used by run_conversation to reset the event-driven round budget.
        budget_soft_warning is excluded (system event, doesn't reset budget).
        """
        try:
            from domain.lifecycle.session_events import peek_signalled_events
            events = peek_signalled_events()
        except ImportError:
            return False

        if not events:
            return False

        new_events = [e for e in events if e.get("event_id") not in self._injected_signal_event_ids]
        if not new_events:
            return False

        # DB 消费状态过滤：内存池是"瞬时通知"，条目可能陈旧——前一会话已
        # 原子投递（消费已落库）但池未清的残留、会话结束兜底消费后的残留，
        # 都会让新会话的 agent（_injected_signal_event_ids 清零）把旧事件
        # 当新事件重投（2026-09-22 zero #1064 双投）。DB consumed_at 是唯一
        # 真值：已消费的幽灵清出池并跳过；校验异常时 fail-open 照旧投递
        # （DB 不可读不该让消息滞留，消费守卫与池清理另有兜底）。
        verified: list[dict] = []
        for ev in new_events:
            eid = ev.get("event_id")
            if eid is None:
                continue
            try:
                from domain.lifecycle.events import peek_unconsumed_event
                fresh = peek_unconsumed_event(int(eid))
            except Exception:
                fresh = None
                still_pending = True  # DB 不可读 → fail-open 照旧投递
            else:
                still_pending = fresh is not None
            if still_pending:
                # 池条目的 payload 是入池瞬间的快照；之后该事件行可能又被
                # 防抖合并更新（语音合批：后续语音句并进同一条事件的
                # _merged_texts）。渲染前用 DB 最新 payload 覆盖快照——
                # DB 是唯一真值，与下方消费判断同一次读，零额外查询。
                if fresh is not None:
                    fresh_payload = fresh.get("payload")
                    if isinstance(fresh_payload, dict) and fresh_payload != ev.get("payload"):
                        logger.info(
                            "pool payload refreshed from DB: event %s picked up "
                            "debounce-merged content before render", eid,
                        )
                        ev["payload"] = fresh_payload
                verified.append(ev)
                continue
            logger.info(
                "pool ghost skipped: event %s already consumed — dropped from signal pool",
                eid,
            )
            try:
                from domain.lifecycle.session_events import consume_signalled_events_by_ids
                consume_signalled_events_by_ids({int(eid)})
            except Exception:
                logger.debug("ghost pool clear for event %s failed", eid, exc_info=True)
        new_events = verified
        if not new_events:
            return False

        # Split by whether we auto-consume
        auto_consume_events: list[dict] = []
        manual_events: list[dict] = []
        consumed_normal = False  # 有正常事件（非 budget_soft_warning）被消费

        for ev in new_events:
            kind = ev.get("kind", "")
            if kind in _AUTO_CONSUME_SIGNAL_KINDS:
                auto_consume_events.append(ev)
                consumed_normal = True
            else:
                manual_events.append(ev)
                # 非 message 事件：budget_soft_warning 是系统事件不重置预算
                # 其它都算正常事件
                if kind != "budget_soft_warning":
                    consumed_normal = True

        # Mark all new events as injected (prevent re-injection this session)
        # ——但 message 类事件只在**投递成功**后标记（write-then-show）：
        # 事务失败的事件不标记，留在池里下一轮 _chat 重试（模型从未看到，
        # 重试是首次投递）。manual 类无 DB 消费语义，标记即可。
        failed_delivery: list[dict] = []
        if auto_consume_events:
            failed_delivery = self._consume_human_events(auto_consume_events, messages)

        delivered_ids = {
            e.get("event_id") for e in auto_consume_events
            if e not in failed_delivery
        }
        manual_ids = {e.get("event_id") for e in manual_events}
        self._injected_signal_event_ids.update(delivered_ids | manual_ids)
        # 新事件成功消费 = 抢占达成目的，防风暴计数归零（386ccab 同构）
        if delivered_ids:
            self._preempt_streak = 0

        # 事件内容已展示给模型 → 同步登记 viewed（关卡二账本）。
        # 不登记的话"白看"：模型回复该 chat 时仍被关卡二拦截一轮
        # （mid-session 插入私聊 → 回私聊被拦 → 加载流水 → 重发，
        # 事件里明明已经看到了内容）。
        for ev in auto_consume_events:
            if ev in failed_delivery:
                continue
            try:
                cid = str((ev.get("payload") or {}).get("chat_id") or "")
                if cid:
                    from domain.lifecycle.channel_views import mark_channel_viewed
                    mark_channel_viewed(cid)
            except Exception:
                pass

        if manual_events:
            self._notify_manual_events(manual_events, messages)

        return consumed_normal

    def _harvest_injected_memory_ids(self, messages: list[dict[str, Any]]) -> None:
        """从当前可见的 entity_recall 消息收割认知 id，初始化记忆抑制集合。

        记忆去重状态跟可见性走（2026-09-21 小张案例：接续唤醒重置
        _injected_memory_ids，同一条记忆在活跃会话里被反复注入 6 次）。
        KEEP_ROUNDS=3 裁掉的老召回不在列表里，自动解除抑制、允许按新
        上下文重新浮现（与 _inject_entity_recall 的设计注释一致）。
        只扫 tool_name=='entity_recall' 的行，避免把 wake_signal 里的
        事件 #id 误当记忆 id。收割点与格式生成同文件共置（格式为
        query_entities_ranked 渲染的 ``#<id>`` 认知标记）。
        """
        try:
            import re as _re_harvest
            for m in messages:
                if m.get("role") == "tool" and m.get("name") == "entity_recall":
                    c = str(m.get("content") or "")
                    self._injected_memory_ids.update(_re_harvest.findall(r"#(\d+)", c))
        except Exception:
            logger.debug("memory-id harvest from history failed", exc_info=True)

    def _consume_human_events(self, events: list[dict], messages: list[dict[str, Any]]) -> list[dict]:
        """Show message/group_message content as tool result and auto-consume.

        渲染策略：调用 ``_render_signal_message`` 走 event_types.yaml 的
        ``wake_prompt`` 模板，**和 wake 启动同源**。

        历史 bug:这里曾 hardcode 模板 ``[飞书消息 #{eid}] (sender) text``，丢了
        chat_id / "对话"/"群" 标识 / chat_name 等关键上下文——模型在 mid-session
        接到消息时既不知道是私聊还是群、更不知道回哪个 chat。结果：用户私聊机器人，
        机器人却把回复发到了最近活跃的群里（7/13 wake #1927 call 23 现象）。

        修复：复用 event_registry 的 wake_prompt，私聊模板含 ``对话：{chat_id}``、
        群模板含 ``群：{chat_name}（{chat_id}）``——模型既能判断回复路径、也能
        正确附带发送上下文。

        提示层去重（2026-12-24 根修）：``_wake_seen_notes`` 挂在实例上、唤醒开始
        时清空——同一段提示在**整个唤醒**内只贴一次。旧实现每次调用新建 set，
        连续几句语音各是独立事件、分次投递，同一提示就贴了三四遍。

        投递语义（2026-09-21 #124 双投事故重构，write-then-show）：
        "模型看到" 的入口（append 进 live 上下文）放在持久化成功之后——
        优先走 ``session_db.append_message_with_consume`` 同文件单事务
        （INSERT 消息行 + UPDATE events 消费，原子提交）。事务失败 →
        模型从未看到 → 不标记、不清池 → 下轮 _chat 重试是**首次投递**而非
        重复。无 session_db（adhoc）时退回 ``_do_consume_events`` 旧路径。
        返回投递失败的事件列表，调用方只标记成功者。
        """
        failed: list[dict] = []
        # 提示去重账本按整个唤醒一份（懒建：测试替身/旧实例没有这个字段）
        _notes_seen = getattr(self, "_wake_seen_notes", None)
        if _notes_seen is None:
            _notes_seen = self._wake_seen_notes = set()

        for ev in events:
            eid = ev.get("event_id")

            # 已投递去重：wake 失败/进程重启回滚会把已投递事件反消费重排队
            # （防丢设计），重试时模型在会话历史里已能看到该消息——再渲染
            # 就是重复（2026-09-21 #513 双投）。历史里有 → 只补消费，不渲染。
            if (
                self.session_db is not None
                and self.session_id
                and eid is not None
                and hasattr(self.session_db, "count_event_deliveries")
            ):
                try:
                    if self.session_db.count_event_deliveries(self.session_id, int(eid)) > 0:
                        logger.info(
                            "event %s already delivered in session %s — consume-only, skip render",
                            eid, self.session_id,
                        )
                        self._do_consume_events([ev])
                        continue
                except Exception:
                    logger.debug("count_event_deliveries failed for %s", eid, exc_info=True)

            content = _render_signal_message(ev, session_id=self.session_id)
            # 同窗口上下文不再在此追加：_resolve_event_prompt 的 {recent_context}
            # 模板块（heartbeat._window_context_block，2026-10-10 统一读口）已在
            # 渲染体内附带；旧的双重追加已移除（见 test_midsession_window_context）。

            payload = ev.get("payload", {}) if isinstance(ev.get("payload"), dict) else {}
            chat_id = payload.get("chat_id", "") if isinstance(payload, dict) else ""

            # ── 投递（write-then-show）─────────────────────────────────────────
            delivered = False
            if (
                self.session_db is not None
                and self.session_id
                and hasattr(self.session_db, "append_message_with_consume")
            ):
                # 同文件单事务：消息行 + 事件消费原子提交
                # 2026-11-14 注入形态收敛：落 role="user"（历史是 "tool"——wire
                # 层其实早被 sanitize 0b 降级成 user，源头归位）。tool_name 列
                # 仍写 wake_signal：去重/段锚/前端判别共用钥匙，新旧行兼容。
                try:
                    self.session_db.append_message_with_consume(
                        self.session_id, "user", content,
                        event_ids=[int(eid)] if eid is not None else [],
                        tool_name="wake_signal",
                        chat_id=chat_id,
                    )
                    delivered = True
                    # 原子投递成功 → 同步清内存信号池（与 _do_consume_events 对齐）。
                    # 池是"瞬时通知"不是账本，不清会让条目跨会话存活——新会话的
                    # agent（_injected_signal_event_ids 清零）把它当新事件重投
                    # （2026-09-22 zero #1064 双投：17:43 投递成功但留池，
                    # 18:25 新唤醒整批广播被再投一遍，check_before_send 还被
                    # 幽灵误拦一轮）。
                    if eid is not None:
                        try:
                            from domain.lifecycle.session_events import (
                                consume_signalled_events_by_ids,
                            )
                            consume_signalled_events_by_ids({int(eid)})
                        except ImportError:
                            pass
                        except Exception:
                            logger.debug("pool clear for event %s failed", eid, exc_info=True)
                except Exception as exc:
                    logger.warning(
                        "atomic deliver failed for event %s — model has NOT seen it, "
                        "will retry next _chat: %s", eid, exc,
                    )
            else:
                # adhoc / 旧版 mock session_db：退回先消费后展示（尽力而为）
                if not self._do_consume_events([ev]):
                    delivered = True

            if not delivered:
                failed.append(ev)
                continue

            # 中途投递先刷新对话流水（2026-12-24 zhp）。
            # 流水是「唤醒那一刻」画的快照；他后面又在会话中途说一句，旧实现
            # 只把这句话追加进去、**从不重画流水**——她上下文里还是几分钟前
            # 那一版（09:15 实况：会话中途注入三条，流水块一直是唤醒开头那份）。
            # 这里原地替换成最新一块：永远只有一块、永远最新、仍然贴在这条
            # 事件正上方（先刷流水、再 append 事件消息）。
            _refresh_chat_stream_block(
                messages, payload.get("chat_id") or "",
                getattr(self, "session_id", None))

            # 事务已提交 → 消息必然持久化且事件必然消费，append live 上下文。
            # 2026-11-14 注入形态收敛：单条 user 消息（历史上是 sys_tool 对）。
            # 带本地图的事件（screen_frame）图 parts 直接并进这条消息——图不能
            # 走 tool 消息（DS/OpenAI tool content 仅 string，GLM 兼容层报错
            # 实案；user parts 四家全支持）。wire 层注入不落库（审计/落库是
            # 上面的纯文本行）；留在 messages 里随本 wake 后续每轮请求重发。
            user_msg: dict[str, Any] = {
                "role": "user", "content": content, "tool_name": "wake_signal"}
            try:
                from infrastructure.ai.vision_inline import build_event_images_user_message

                img_msg = build_event_images_user_message(
                    payload, self.model, self.instance_id)
                if img_msg is not None:
                    # 帧入账（2026-12-24 zhp）：中途注入的图带事件 payload 的
                    # source（cli:desktopctl:screenshot / click）——谁家的帧
                    # 在账里直接可查。
                    from infrastructure.ai.frame_ledger import record as _fl

                    _fl("mid_inject", str(payload.get("source") or ""),
                        payload.get("attachments") or [],
                        instance_id=self.instance_id,
                        session_id=self.session_id, note=f"event #{eid}")
                    user_msg["content"] = [
                        {"type": "text", "text": content}, *img_msg["content"]]
                    # 记下这些图的可召回 id（出上下文后要能 sense_image 重看）
                    try:
                        from infrastructure.ai.vision_inline import vision_id_for
                        _ids = [v for v in (vision_id_for(a) for a in
                                            (payload.get("attachments") or [])) if v]
                        if _ids:
                            user_msg["_img_ids"] = _ids
                    except Exception:
                        pass
                    logger.info(
                        "inline images: %d part 直传（screen_frame 注入，model=%s）",
                        len(img_msg["content"]), self.model)
            except Exception:
                logger.debug("screen_frame image inline failed", exc_info=True)
            try:
                from domain.lifecycle.heartbeat import render_event_note
                _ev_kind = str(ev.get("kind") or "")
                _ev_note = render_event_note(_ev_kind, [ev], session_id=self.session_id)
            except Exception:
                _ev_note = ""
            messages.append(user_msg)
            # 提示层去重**按整个唤醒**（2026-12-24 根修）。
            # 旧实现这集合是「每次 _consume_human_events 一个新 set」——他连着
            # 说两三句时每句是独立事件、分几次投递，同一段提示就被贴三遍
            # （09:15 实案：同一段 220 字提示在同一份 payload 里出现在第
            # 31/40/62 条）。改成挂在实例上、唤醒开始时清空。
            if _ev_note and _ev_note not in _notes_seen:
                _notes_seen.add(_ev_note)
                # 提示层独立 sys 块（同 wake 路径）：跟在各自事件消息之后
                self._attach_round_note(messages, _ev_note)
            if self.audit_ctx is not None:
                try:
                    self.audit_ctx.recall("wake_signal", content)
                except Exception:
                    logger.debug("Failed to dual-write wake_signal", exc_info=True)

        return failed

    def _refresh_chat_stream(self, messages: list[dict[str, Any]],
                             chat_id: str) -> None:
        """会话中途投递时重画对话流水块（兼容入口，实现见模块级函数）。"""
        _refresh_chat_stream_block(messages, chat_id, self.session_id)

    def _notify_manual_events(self, events: list[dict], messages: list[dict[str, Any]]) -> None:
        """Notify about non-message events as tool result (no auto-consume)."""
        lines: list[str] = ["[新事件 — 会话中途到达]"]
        for ev in events:
            eid = ev.get("event_id", "?")
            kind = ev.get("kind", "")
            display = str(ev.get("display_name") or kind)
            lines.append(f"- [#{eid}] {display}")
        lines.append("> 用 `sense_event_detail(event_id)` 查看详情。")

        # 2026-11-14 注入形态收敛：与 auto-consume 路径同构（单条 user，纯内存
        # 不落库——manual 事件保持未消费，模型按需 sense_event_detail）。
        messages.append({"role": "user",
                         "content": "\n".join(lines),
                         "tool_name": "wake_signal"})
        if self.audit_ctx is not None:
            try:
                self.audit_ctx.recall("wake_signal", "\n".join(lines))
            except Exception:
                logger.debug("Failed to dual-write wake_signal", exc_info=True)
    def _do_consume_events(self, events: list[dict]) -> list[int]:
        """Mark events as consumed in DB and clear them from the in-memory queue.

        返回消费失败的 event_id 列表——调用方据此决定哪些事件不能标记为
        已投递（2026-09-21 #124 双投事故：旧版 ``except: pass`` 静默吞掉
        消费失败，渲染照常进行、内存池照常清空，DB 里事件却挂着未消费，
        下一个 wake 被重新捞出再渲染一次）。
        """
        failed: list[int] = []
        for ev in events:
            eid = ev.get("event_id")
            if eid is None:
                continue
            try:
                from domain.lifecycle.events import consume_event
                consume_event(eid)
            except Exception as exc:
                logger.warning(
                    "consume_event(%s) failed — event kept for retry: %s", eid, exc
                )
                failed.append(int(eid))
                continue
            # 消费成功才清内存池；失败的留在池里等下一轮 _chat 重试
            try:
                from domain.lifecycle.session_events import consume_signalled_events_by_ids
                consume_signalled_events_by_ids({eid})
            except ImportError:
                pass
            except Exception:
                logger.debug("pool clear for event %s failed", eid, exc_info=True)
        return failed

    def _inject_entity_recall(self, messages: list[dict[str, Any]]) -> None:
        """Scan new messages for recall signals and inject relevant memories.

        Query 构造在 signal.build_recall_signals（净事实/思考/工具意图/工具返回
        四路加权）；实体在此只做 attention 提权。2026-12-09 起 Route A
        entity_index 兜底面包屑退役（线上审计：占注入量 50%、直接有效率 0%）。

        Memory-level dedup: same memory_id only injected once per session.

        **旧 entity_recall 清理**：每次注入新的 entity_recall 前，先从 messages
        list 里删掉上一次的 entity_recall pair（旧 sys_tool 占位 + tool result）。
        设计上只保留最新一轮的召回——旧召回上下文已过时、且会无谓消耗 token。
        """
        new_messages = messages[self._last_scanned_msg_count:]
        self._last_scanned_msg_count = len(messages)

        if not new_messages:
            return

        # ── 联想门槛 V1.1: 时机闸门 ──
        # 本批新消息含"收尾类"工具调用时整体静默, 不做联想注入。
        # 依据 zero 10/20 十二批体感标定(批次3/4): 收尾/收工语境注入 9 条 0 命中,
        # 且睡前上下文应尽量干净; 纯规则零成本, 无误伤(干活语境不会触发这些工具)。
        _RECALL_QUIET_TOOLS = {"rest", "record_thought", "todo_trigger", "dream"}
        for _nm in new_messages:
            if _nm.get("role") == "tool" and _nm.get("name") in _RECALL_QUIET_TOOLS:
                return

        # 信号装配收敛到独立模块（2026-12-09 P1/P1.5 落地）：role 白名单
        # （system 不再落 else 分支混进 query）、唤醒信封反向剥离（8 字闸量的
        # 是人话不是信封）、面包屑剥离、工具净意图(0.7)/净返回(0.5) 新信号，
        # 全部集中在 domain.memory.memory.recall.unified.signal（含 INFO 观测日志）。
        from domain.memory.memory.recall.unified.signal import build_recall_signals
        turn_queries = build_recall_signals(new_messages, quiet_tools=_RECALL_QUIET_TOOLS)

        if not turn_queries:
            return

        # 合并 entities 用于 attention boost
        combined_all = " ".join(q for q, _ in turn_queries)
        if len(combined_all.strip()) < 8:
            return  # 纯噪音兜底；真正的"值不值得查"由下面的词法预检判定

        # ── 特征车道（zhp 12-11「把问题抽象成特征再匹配」）：上一轮应答后
        # 异步抽好的查询特征在此消费。**必须在预检闸之前**——口语短句常常
        # 既无实体也无词面交集（"帮我把 QQ 音乐暂停一下"：原句 FTS=0），
        # 特征词（qq音乐/暂停播放）混进去才有词面证据放行；放到闸后消费就
        # 等于永远是"上一轮的闸"在拦人。DL_RECALL_FEATURES=1 才有货。
        _query_feats = None
        try:
            from domain.memory.memory.recall.unified.features_lane import (
                consume_pending as _consume_query_feats,
                features_enabled as _features_enabled,
            )
            if _features_enabled():
                _pf = _consume_query_feats()
                if _pf:
                    _query_feats = _pf.get("features")
        except Exception:
            logger.debug("query features consume failed", exc_info=True)
        _gate_text = combined_all
        if _query_feats:
            try:
                from domain.memory.memory.recall.unified.features import (
                    render_feature_terms as _render_feature_terms,
                )
                _gt = _render_feature_terms(_query_feats, cap=8)
                if _gt:
                    _gate_text = f"{combined_all} {_gt}"
            except Exception:
                pass

        try:
            from domain.memory.memory.consciousness.entity_index import (
                extract_entities_from_context,
            )
        except ImportError:
            return

        entities = extract_entities_from_context(combined_all)

        # 合并预查结果——dispatch 并行阶段已提前从 reasoning 提取的实体
        if self._prefetched_entities:
            seen = set(entities)
            for e in self._prefetched_entities:
                if e not in seen:
                    entities.append(e)
                    seen.add(e)
            self._prefetched_entities = None  # 消费后清空

        # 闸：实体命中，或词法预检有证据（_passive_recall_allowed docstring 有改制依据）
        # 特征词在预检里算证据（_gate_text 与召回查询同口径扩过词）。
        if not _passive_recall_allowed(_gate_text, entities):
            return

        # 不做 entity 级去重——每轮都基于当前上下文重新召回。
        # 旧设计 new_entities = [e for e in entities if e not in self._injected_entities]
        # 导致前 3 轮注入后后续全部跳过（实体没变但上下文变了，该召回的新记忆被漏掉）。
        # memory 级去重仍然保留（exclude_chunk_ids），避免同一条记忆重复注入。
        # 实体在此的唯一职责 = attention 提权（Route A 面包屑已退役，见下方注释）。

        # 旧 entity_recall 只保留最近 3 轮（省 token 且保留近期联想脉络）。
        # 3 轮以外的旧召回基于过时上下文，对新决策价值低，删掉。
        # 实现：先找出所有 entity_recall 的 assistant 消息位置，保留最后 3 个 pair，
        # 更早的 pair（assistant 占位 + tool result）从 messages 里移除。
        # 注意：tc.get("function") 可能为 None（部分序列化路径产生 function: null），
        # 直接 .get("name") 会 NoneType 崩——曾导致语音 wake 整体失败回滚。
        def _is_recall_call(tc: Any) -> bool:
            if not isinstance(tc, dict):
                return False
            fn = tc.get("function") or {}
            return str(tc.get("id") or "").startswith("sys_") and fn.get("name") == "entity_recall"

        _RECALL_KEEP_ROUNDS = 3
        recall_assistant_indices = [
            i for i, m in enumerate(messages)
            if m.get("role") == "assistant"
            and any(_is_recall_call(tc) for tc in (m.get("tool_calls") or []))
        ]
        # 孤儿 recall tool result（历史 bug：assistant pair 未落库，接续回灌后
        # tool result 无配对锚点）——直接按位置识别，同样参与"保留最近 3 轮"。
        orphan_recall_indices = [
            i for i, m in enumerate(messages)
            if m.get("role") == "tool"
            and str(m.get("tool_call_id") or "").startswith("sys_")
            and m.get("name") == "entity_recall"
            and not any(_is_recall_call(tc) for tc in ((messages[i-1] if i > 0 else {}).get("tool_calls") or []))
        ]
        # 合并两类锚点位置（assistant pair / 孤儿 tool result），统一保留最近 3 个
        all_recall_positions = sorted(set(recall_assistant_indices) | set(orphan_recall_indices))
        if len(all_recall_positions) > _RECALL_KEEP_ROUNDS:
            cutoff_idx = all_recall_positions[-_RECALL_KEEP_ROUNDS]
            messages[:] = [
                m for i, m in enumerate(messages)
                if not (
                    i < cutoff_idx
                    and (
                        (str(m.get("tool_call_id") or "").startswith("sys_") and m.get("name") == "entity_recall")
                        or (
                            m.get("role") == "assistant"
                            and any(_is_recall_call(tc) for tc in (m.get("tool_calls") or []))
                        )
                    )
                )
            ]
        # P2 (feature 002 User Story 2): 用统一检索 facade 取代旧的
        # Route A (entity_index) + Route B (vector, 字符串拼接 30 字符去重) 合并方式。
        # facade 内部跑三路(vector 语义 / FTS5 词法 / attention 提权)+ RRF 融合 +
        # 5s 硬时间上限,降级兜底,见 domain.memory.memory.recall.unified.facade。
        # Route A 本身的 entity_index 片段(_matched_entity)继续作为 attention_tokens
        # 喂给 facade,提高语义/词法命中的可提权性。
        entity_breadcrumbs = ""
        searched_empty = False  # 词法预检放行但统一检索没货 → 尾部负证据出口
        try:
            from domain.memory.memory.recall.unified import (
                unified_recall_many, render_breadcrumbs,
            )
            import time as _time
            _now = _time.time()  # P4 时序感知: 启用 valid_at/invalid_at 过滤
            # 三轮分权重联想（2026-12-10 按契约拆两道：zhp「同步召回应该就零点几
            # 秒，带 LLM/网络认知服务的异步」）：
            # · 同步道=本地词法路（FTS5，零网络毫秒级）——当轮注入，assemble 不再
            #   等 embedding HTTP（此前同步等全量，12-10 实测单轮 3.5~12s，36s
            #   回合三轮 LLM 每轮 assemble 都中招）。
            # · 向量语义道=后台线程跑（_kick_semantic_recall），结果挂
            #   _pending_semantic_recall，下一轮此处并入。联想注入本来就是背景
            #   浮现，一轮陈旧无伤。
            # 特征车道：查询特征已在预检闸之前消费（_query_feats），此处直接透传。
            per_turn_hits = unified_recall_many(
                [turn_text for turn_text, _ in turn_queries],
                routes={"lexical"},
                attention_tokens=entities,
                exclude_chunk_ids=self._injected_memory_ids_as_chunk_ids(),
                budget_kind="passive",
                cognition_only=True,
                center_time=_now,
                query_features=_query_feats,
            )
            # 近期 turn 权重更高, 让真正相关的认知优先浮出
            all_results_map = _merge_turn_hits(turn_queries, per_turn_hits)
            # 上一轮后台语义道的产物就绪即并入（同键 chunk_id：当轮命中优先）。
            # 消费一次性；慢路被预检拦死的口语轮不影响后台道继续算。
            _pending = self._pending_semantic_recall
            self._pending_semantic_recall = None
            for r in _pending or []:
                _cid = r.get("chunk_id", -1)
                if _cid not in all_results_map:
                    # 上一轮的语义命中：给半档权重（同 _merge_turn_hits 的末轮档），
                    # 排序让位给当轮词法命中
                    r.setdefault("_weighted", r.get("final_score", 0.0) * 0.5)
                    all_results_map[_cid] = r
            self._kick_semantic_recall(turn_queries, entities, _now)
            # 排序取 top
            sorted_results = sorted(all_results_map.values(),
                                    key=lambda x: x.get("_weighted", 0), reverse=True)
            # ── 联想注入 V3 (2026-12-09): 无 agent 闸, sorted_results 即候选池 ──
            # 每条候选已过各自路线的相关度及格线（向量余弦 0.50~0.60 / 词法被动
            # BM25≥3, 见模块头注释); 名次分与信号权重只排序不拦人——zhp 原则
            # "权重是先验不是硬闸"。
            # 同文去重: 认知库里同文多条(不同 chunk_id)只注一条 — zero 10/20 实锤 #23765/#23767
            seen_hashes = getattr(self, "_injected_text_hashes", None)
            if seen_hashes is None:
                seen_hashes = set()
                self._injected_text_hashes = seen_hashes  # 尽早持久化引用(静默分支也不丢)
            deduped = []
            for r in sorted_results:
                th = hashlib.md5("".join((r.get("text") or "").split()).encode()).hexdigest()
                if th not in seen_hashes:
                    deduped.append(r)
                    seen_hashes.add(th)  # 本轮内同文也要去重(回归场景3实锤)
            if not deduped:
                # 两条静默路径分家（2026-12-08 负证据出口，设计稿《基于认知的外挂
                # 记忆体系》§2.3 第5步）：
                # · 候选池全空 = 词法预检放行了（库里明明有词面线索）但各路线
                #   及格线一个都没放行——这不是"没得查"，是"查了没找到"。静默会被模型
                #   读成"没这回事"（无答案误报 54% 的一半根源），落到函数尾部的
                #   [已查记忆库] 出口明说。
                # · 池里有货但本轮都已注入过（去重清空）→ 真静默，不打扰。
                if not sorted_results:
                    searched_empty = True
                else:
                    return
            else:
                # 醒段级冷却: 纯节流（2026-12-09 改）——距上次注入不满 N 条消息
                # 则本轮不注。旧"升级注入"判据挂在名次分阈值上, 闸删后无判据可挂;
                # 紧急取记忆走主动 recall_memory 路线(无冷却)。
                _now_len = len(messages)
                if _now_len < getattr(self, "_recall_cooldown_until", 0):
                    return
                self._recall_cooldown_until = _now_len + _RECALL_COOLDOWN_MSGS
                self._injected_text_hashes = seen_hashes  # 已在循环内逐条 add
                entity_breadcrumbs = render_breadcrumbs(
                    deduped[:_PASSIVE_TOP_N], new_entities=entities
                )
        except Exception as ue:
            logger.warning(
                "unified_recall failed, will fallback to entity_index-only breadcrumb; %s",
                ue,
                exc_info=True,
            )

        # ── Route A 兜底注入退役（2026-12-09，zhp"精简"原则 + 线上审计实锤）──
        # 旧设计：统一检索没货时，实体索引的"概念"块直接顶上注入（待办快照/
        # 段叙事元数据/API 笔记），无任何分闸。线上审计（12-07 起真实实例，
        # experiments/memory-lab/results/live_recall_audit_by_kind.json）：
        # 实体兜底占注入量 50%（599/1209），DS 裁判 25 条抽样直接有效率 0%、
        # 无关 24%；统一检索路（有分闸）直接有效率 24%。此路径的实体价值
        # 已由 extract_entities_from_context → attention_tokens 提权完整保留。
        # 统一检索没货就走下方负证据出口/静默——不再用无闸噪音填上下文。
        # ── 后台联想消费（2026-12-10 小进程集成）：上一轮应答后异步小进程的终审
        # 注入在此并入。放在静默 return 之前——快路被预检拦死的口语轮恰恰是慢路
        # 的价值所在；同文去重后为空即弃（消费一次性）。DL_RECALL_REFINER=1 才启用。
        pending_block = ""
        if _refiner_enabled():
            try:
                from domain.memory.memory.recall.unified.refiner import (
                    consume_pending, render_pending_block,
                )
                pending = consume_pending()
                if pending:
                    seen = getattr(self, "_injected_text_hashes", None)
                    if seen is None:
                        seen = set()
                        self._injected_text_hashes = seen
                    pending_block = render_pending_block(pending, seen)
            except Exception:
                logger.debug("refiner consume failed", exc_info=True)
        if pending_block:
            entity_breadcrumbs = (entity_breadcrumbs + "\n" + pending_block
                                  if entity_breadcrumbs else pending_block)
        elif not entity_breadcrumbs:
            if not searched_empty:
                return  # 统一检索与 Route A 都没货且没跑出负证据 → 静默
            # 负证据出口：预检有词面证据、检索真跑了但没找到——明说，模型才敢答
            # "应该没有"（措辞与 recall_memory 空结果对齐：已查，未找到）。
            # 注意降级分支（unified_recall 抛异常）searched_empty 恒为 False，
            # 检索没跑成的不冒充"已查"。
            entity_breadcrumbs = (
                "[自动联想 · 框架注入] 已查记忆库，本轮没有找到相关记忆。"
                "若确信记过相关的事，可调 recall_memory('关键词') 换词再查。"
            )

        # 归因已并入首行头「自动联想 · 框架注入」（2026-12-01 合并两行重复头；
        # 归因语义保留——明示框架注入非模型发起，zhp 2026-10-20）
        breadcrumb_text = entity_breadcrumbs
        assistant_msg, tool_msg = self._sys_tool_call("entity_recall", breadcrumb_text)
        messages.append(assistant_msg)
        messages.append(tool_msg)
        # V6: 持久化到 messages.db — 让 _assess_session_cognition 能读到面包屑做 LLM 评估
        # ⚠ assistant pair 必须一起落库：只落 tool result 的话，接续 wake 从 DB
        # 回灌后 recall 成为"孤儿"（无配对 assistant 消息），_prune 的
        # "保留最近 3 轮"裁剪按 assistant sys_ 锚点定位、永远匹配不上孤儿
        # → 历史召回永久滞留上下文（实测一个 session 积 49 条 ×1.5KB×247 次调用
        # = 单日多烧数百万 input token）。
        self._append_message(self.session_id, "assistant", None,
                             tool_calls=assistant_msg.get("tool_calls"))
        self._append_message(self.session_id, "tool", breadcrumb_text,
                             tool_name="entity_recall", tool_call_id=tool_msg.get("tool_call_id"))
        if self.audit_ctx is not None:
            try:
                self.audit_ctx.recall("entity_recall", breadcrumb_text)
            except Exception:
                logger.debug("Failed to dual-write entity_recall", exc_info=True)

        # memory 级去重由统一检索的 exclude_chunk_ids 承担（unified 命中才标记，
        # _merge_turn_hits 之后逐条加入 _injected_text_hashes / exclude——Route A
        # 退役后这里不再有"排序了但没注入"的实体记忆需要标记）

    def _kick_semantic_recall(self, turn_queries, entities, center_time) -> None:
        """被动联想向量道的后台化（2026-12-10 zhp 契约：带网络的召回异步）。

        每轮注入后 kick 一次 daemon 线程跑 routes={"vector"}，产物挂
        _pending_semantic_recall，下一轮 _inject_entity_recall 头部并入主注入
        （同键 chunk_id、当轮命中优先）。在飞不叠加——上一轮没算完就丢弃本轮
        的语义查询，联想宁缺毋滥，下一轮信号自然会再触发。异常只降级，
        与注入主链零牵连。"""
        if self._semantic_recall_inflight:
            return
        texts = [t for t, _ in turn_queries]
        if not texts:
            return
        exclude = set(self._injected_memory_ids_as_chunk_ids())
        attention = list(entities or [])
        self._semantic_recall_inflight = True

        def _run() -> None:
            try:
                from domain.memory.memory.recall.unified import unified_recall_many
                per_turn = unified_recall_many(
                    texts,
                    routes={"vector"},
                    attention_tokens=attention,
                    exclude_chunk_ids=exclude,
                    budget_kind="passive",
                    cognition_only=True,
                    center_time=center_time,
                )
                merged: list[dict] = []
                seen_cids: set[int] = set()
                for hits in per_turn:
                    for r in hits or []:
                        cid = r.get("chunk_id", -1)
                        if cid in seen_cids:
                            continue
                        seen_cids.add(cid)
                        merged.append(r)
                self._pending_semantic_recall = merged or None
            except Exception as exc:
                logger.warning("passive semantic recall (async lane) failed: %s", exc)
            finally:
                self._semantic_recall_inflight = False

        import threading as _threading
        _threading.Thread(target=_run, name="passive-semantic-recall",
                          daemon=True).start()

    def _spawn_refiner_if_needed(self, messages: list[dict[str, Any]], reply: str) -> None:
        """应答完成后触发后台联想小进程（DL_RECALL_REFINER=1 才启用；失败=基线）。

        上下文=本轮最近的真实用户发言（滤掉警告/注入块）+ 本轮应答。纯工具/
        系统唤醒轮（无用户发言）不联想；一次会话只触发一次。
        """
        try:
            from domain.memory.memory.recall.unified.refiner import spawn_refiner

            _enabled = _refiner_enabled()
            _already = getattr(self, "_refiner_spawned", False)
            if not _enabled or _already:
                # 静默跳过（诊断期曾用 info 探针定位零触发，机制修复后降回 debug）
                logger.debug("refiner hook: enabled=%s already_spawned=%s (skip)",
                             _enabled, _already)
                return
            # 用户净发言提取（2026-12-10 晚修）：原前缀黑名单抓到的是会话开场
            # 样板行（今日 69 次 spawned 里 30 次 context=62=样板行长度），语音
            # 唤醒行又被整条跳过——refiner/restater 拿到的从来不是用户原话。
            # 统一走 signal.extract_user_net_lines（剥壳+双层+锚点净化）。
            from domain.memory.memory.recall.unified.signal import extract_user_net_lines

            user_lines = extract_user_net_lines(messages, limit=2)
            if not user_lines:
                logger.debug("refiner hook: enabled=%s but 0 user lines after filter (skip)",
                             _enabled)
                return
            context = "\n".join(f"用户：{line}" for line in reversed(user_lines))
            context += f"\n小满：{(reply or '').strip()[:400]}"
            self._refiner_spawned = True
            spawn_refiner(context)
            logger.info("refiner: spawned (context %d chars)", len(context))
        except Exception:
            logger.warning("refiner spawn skipped", exc_info=True)

    def _prune_orphan_recalls(self, messages: list[dict[str, Any]]) -> None:
        """每次调用前裁剪 entity_recall 注入——滚动保留最近 3 轮（zhp 2026-12-10
        定案：联想不需要长活，快路慢路一视同仁；最近 3 个用户轮内注入的保留，
        更早的连 pair 整对弹出。DB 落库不受影响（认知评估读 DB）。此前只管
        孤儿（保留最近 3 组孤儿），正常配对块在注入稀疏的会话里可以滞留
        几十轮——26 连调用在场即实证）。

        孤儿 = 无配对 assistant pair 的 recall tool result（历史落库
        不对称遗留，接续回灌产生）。inject 内的裁剪只在新注入触发时跑，
        触发前的调用仍带着全量孤儿重复计费——这里兜底每次调用都清。
        """
        try:
            def _is_recall_call(tc: Any) -> bool:
                if not isinstance(tc, dict):
                    return False
                fn = tc.get("function") or {}
                return str(tc.get("id") or "").startswith("sys_") and fn.get("name") == "entity_recall"

            def _is_recall_row(m: dict[str, Any]) -> bool:
                if m.get("role") == "assistant" and any(
                        _is_recall_call(tc) for tc in (m.get("tool_calls") or [])):
                    return True
                return (m.get("role") == "tool"
                        and str(m.get("tool_call_id") or "").startswith("sys_")
                        and m.get("name") == "entity_recall")

            positions: list[int] = []
            for i, m in enumerate(messages):
                if m.get("role") == "assistant" and any(
                        _is_recall_call(tc) for tc in (m.get("tool_calls") or [])):
                    positions.append(i)
                elif (m.get("role") == "tool"
                      and str(m.get("tool_call_id") or "").startswith("sys_")
                      and m.get("name") == "entity_recall"):
                    prev = messages[i - 1] if i > 0 else {}
                    if not any(_is_recall_call(tc) for tc in (prev.get("tool_calls") or [])):
                        positions.append(i)
            if not positions:
                return
            # 组数窗：保留最近 3 组（沿用原规则）
            cutoff = sorted(positions)[-3] if len(positions) > 3 else 0
            # 轮次窗：滚动最近 3 个用户轮；更早注入的出局。用户轮不足 3 个时
            # 本窗不生效（不足"3 轮"谈不上过期）。
            user_positions = [i for i, m in enumerate(messages) if m.get("role") == "user"]
            if len(user_positions) >= 3:
                cutoff = max(cutoff, user_positions[-3])
            if cutoff <= 0:
                return
            messages[:] = [
                m for i, m in enumerate(messages)
                if not (i < cutoff and _is_recall_row(m))
            ]
        except Exception:
            logger.debug("orphan recall prune failed", exc_info=True)

    def mark_memories_presented(self, memory_ids: set[str]) -> None:
        """Mark memory IDs as already presented (e.g. from wake prompt).

        Prevents mid-session re-injection of memories already shown at wake time.
        """
        self._injected_memory_ids.update(memory_ids)

    def _injected_memory_ids_as_chunk_ids(self) -> set[int]:
        """把 memory_id(可能是 str,如 'memory_id_2026_...' 或 chunk int 字面)
        转成 int set 给 unified_recall exclude_chunk_ids 用。
        只取能转 int 的(spec §Clarifications: chunk_id 是 P3 才统一生效,
        P2 期 memory_id 还可能是 str,这种就不参与 exclude,严格安全)。
        """
        out: set[int] = set()
        for mid in self._injected_memory_ids:
            try:
                out.add(int(str(mid)))
            except (ValueError, TypeError):
                continue
        return out


# mid-session 注入时"展示全文 + 自动消费"的事件类型。
# 这些 kind 的事件已经是给模型看的成品内容（消息正文 / 感知系统预处理后的
# 结构化理解），应当直接渲染进 wake_signal 并标记已读——不需要模型再调
# sense_event_detail 二次查询。其它 kind（routine/timer/...）保持 manual，
# 只显示 ID+类型，由模型按需查详情。
_AUTO_CONSUME_SIGNAL_KINDS: frozenset[str] = frozenset({
    "message",
    "group_message",
    "perception_signal",  # feature 003：感知信号已是结构化理解，直接展示
    "voice_note",  # 环境语音（2026-12-03 语音 lane）：同为转写成品，直接展示
    "screen_frame",  # 视觉直达（2026-11-14）：截图帧事件，图在紧随的临时 user 消息
    "tool_result",  # 后台工具结局（2026-12-17 spec 008）：已是给模型看的成品，全文注入
    "voice_unanswered",  # 语音未回复提醒（2026-12-26）：随第 N 条语音同一通调用送达，全文注入
})


def _int_delay(seconds: float) -> str:
    """延迟秒数 → 人性化时长（用于发言/注入时间差的展示）。"""
    s = int(seconds)
    if s < 90:
        return f"{s}秒"
    if s < 5400:
        return f"{s // 60}分钟"
    if s < 129600:
        h, m = divmod(s, 3600)
        return f"{h}小时" + (f"{m // 60 * 10 // 10}分" if m >= 600 else "")
    return f"{s // 86400}天"


def _repair_unanswered_tool_calls(messages: list[dict[str, Any]]) -> int:
    """wake 首装修复：为悬空 tool_calls（有调用无结果）补合成结果行（就地、纯增量）。

    上次唤醒若在 assistant(tool_calls) 落库后、tool 结果落库前中断，重建的
    conversation_history 会留下无结果的 tool_calls —— OpenAI 兼容 API 直接
    400，wake 退避循环。这里在 run_conversation 装配历史后一次性补齐。

    安全边界（2026-10-13 系统性重复事故后重立）：
      - **只插入合成 tool 行，绝不删除/改写任何已有消息**——GLM 常态的
        assistant 行（reasoning_content 非空 + content 空）原样保留；上一版
        全局过滤删了这类行导致模型失忆、全系统重复发消息。
      - 只在 wake 首装跑一次，不进 _chat 的每调用路径。
      - 幂等：补过的列表重跑零插入。

    合成行内容如实告知"上次中断无结果"，模型自行决定是否重调。
    与 _sanitize_payload_messages 的分工：那边删孤儿 tool 行（有果无因），
    这边补悬空 tool_calls（有因无果）——两头凑齐配对不变式。
    """
    pending: dict[str, int] = {}   # tool_call_id -> 插入下标（assistant 后，随其真实结果行后移）
    names: dict[str, str] = {}     # tool_call_id -> 工具名
    for i, m in enumerate(messages):
        role = m.get("role")
        if role == "assistant":
            for tc in (m.get("tool_calls") or []):
                if isinstance(tc, dict) and tc.get("id"):
                    tid = str(tc["id"])
                    pending[tid] = i + 1
                    fn = tc.get("function")
                    names[tid] = str(fn.get("name") or "") if isinstance(fn, dict) else ""
        elif role == "tool":
            # 同 assistant 的连续结果行把补位插入点往后顶（保持时序：合成行在真实结果之后）
            j = i
            for tid, pos in list(pending.items()):
                if pos == j:
                    pending[tid] = j + 1
            pending.pop(str(m.get("tool_call_id") or ""), None)
    if not pending:
        return 0
    # 从后往前插（下标大的插入点先插），保证前面的插入点不漂移
    inserts = sorted(pending.items(), key=lambda kv: kv[1], reverse=True)
    for tid, pos in inserts:
        messages.insert(
            pos,
            {
                "role": "tool",
                "tool_call_id": tid,
                "name": names.get(tid) or "",
                "content": "（上次唤醒中断，该工具调用未产生结果——占位补记；如工作未完成请重新调用）",
            },
        )
    logger.warning(
        "wake repair: synthesized %d placeholder tool result(s) for unanswered tool_calls: %s",
        len(inserts), [t for t, _ in inserts],
    )
    return len(inserts)


def _sanitize_payload_messages(messages: list[dict[str, Any]]) -> None:
    """最终 payload 消息清洗：消息头不变式 + 孤儿 tool 剔除（就地修改）。

    必须在两层压缩（段叙事化/工具指针化）**之后**执行——压缩会删父
    assistant 留 tool 结果，任何提前跑的清洗都会被压缩重新污染
    （2026-09-21 zero 400 死循环：清洗剪 18 条 → 压缩再造 2 条孤儿头
    → GLM 1214 messages 参数非法 → wake 退避循环，段折叠偶然产出
    干净头才自愈）。

    两道工序：
    1. 头不变式：首条非 system 消息不是 user 时插入合成 user 头
       （GLM/OpenAI 系 API 要求，否则 400）。
    2. 孤儿 tool 剔除：tool 结果的 tool_call_id 在前文 assistant.tool_calls
       中无配对 → 删除（实测 alpha 50 条消息 16 条孤儿，剔除后同 payload
       重放即被接受）。

    DS 接入归一（2026-10-28，DeepSeek 端点严格校验、GLM 从不查——归一后
    对两家语义等价、payload 全程 spec 合法）：
    0a. assistant/tool 消息 ``content=null`` → ""（GLM 纯工具回复常见 null，
        DS 422 invalid type: null）。
    0b. 无父对的 tool 消息（DB 回放丢 assistant 半边的合成注入）降级为
        user 消息（内容原样）——DS 400 "must be followed by tool messages"。
    """
    # 0. DS 兼容归一（在头不变式与孤儿剔除之前）
    for i, m in enumerate(messages):
        if not isinstance(m, dict):
            continue
        if m.get("content") is None:
            m["content"] = ""
        if m.get("role") == "tool" and not m.get("tool_call_id"):
            # 无 id 的 tool（历史回放丢配对）→ 降级 user，内容原样保留
            messages[i] = {"role": "user", "content": m.get("content") or ""}
        if m.get("role") == "user" and "tool_name" in m:
            # 注入 user 行的内存侧通道标签（wake_signal）：落库/前端/审计判别用，
            # 非 OpenAI 协议字段——发 wire 前剥掉（2026-11-14 注入形态收敛）
            m.pop("tool_name", None)
    # 1. 头不变式
    for i, m in enumerate(messages):
        if m.get("role") == "system":
            continue
        if m.get("role") != "user":
            messages.insert(
                i,
                {"role": "user", "content": "（接续上一段工作，请从中断处继续）"},
            )
            logger.warning(
                "payload head invariant: inserted synthetic user head at %d "
                "(original head role=%s, messages=%d)", i, m.get("role"), len(messages),
            )
        break

    # 2. 孤儿 tool 剔除
    pending_ids: set[str] = set()
    orphan_idx: set[int] = set()
    for i, m in enumerate(messages):
        role = m.get("role")
        if role == "assistant":
            for tc in (m.get("tool_calls") or []):
                tid = tc.get("id") if isinstance(tc, dict) else None
                if tid:
                    pending_ids.add(tid)
        elif role == "tool":
            tid = m.get("tool_call_id")
            if tid in pending_ids:
                pending_ids.discard(tid)
            else:
                orphan_idx.add(i)
    if orphan_idx:
        messages[:] = [m for i, m in enumerate(messages) if i not in orphan_idx]
        logger.warning(
            "payload pairing: pruned %d orphan tool message(s)", len(orphan_idx)
        )

    # 3. 反向孤儿：assistant.tool_calls 声明了 id 但结果行不在
    # （2026-12-10 晚线上 400 实案：DS 严格校验 "An assistant message with
    # 'tool_calls' must be followed by tool messages"——GLM 从不查，DS 一查
    # 就整 wake 失败）。上面的孤儿剔除只清"无父的结果"，这里清"无结果的调用"：
    # 逐个 assistant 只看紧邻的 tool 连片（协议要求连续），缺结果的调用从
    # tool_calls 里摘掉；全缺则连 tool_calls 键一起删，正文原样保留
    # （content 为 null 时已在上方归一为 ""）。DB 不动，只改这一份 payload。
    dropped_calls = 0
    for i, m in enumerate(messages):
        if m.get("role") != "assistant" or not m.get("tool_calls"):
            continue
        tcs = [tc for tc in m["tool_calls"] if isinstance(tc, dict)]
        j = i + 1
        paired: set[str] = set()
        while j < len(messages) and messages[j].get("role") == "tool":
            tid = messages[j].get("tool_call_id")
            if tid:
                paired.add(tid)
            j += 1
        keep = [tc for tc in tcs if str(tc.get("id") or "") in paired]
        if len(keep) == len(tcs):
            continue
        dropped_calls += len(tcs) - len(keep)
        if keep:
            m["tool_calls"] = keep
        else:
            m.pop("tool_calls", None)
    if dropped_calls:
        logger.warning(
            "payload pairing: dropped %d unanswered tool_call(s) "
            "(assistant without tool result — DS would 400)",
            dropped_calls,
        )


def _refresh_chat_stream_block(messages: list[dict[str, Any]],
                              chat_id: str,
                              session_id: str | None = None) -> None:
    """会话中途投递时重画对话流水块（2026-12-24 zhp「中途也要更新」）。

    - 块在 messages 里**原地替换**（找 `_sys_tool == "chat_stream"` 那条 user
      行）→ 永远只有一块、位置不变；
    - 没有旧块就贴到当前尾部（紧跟其后 append 的就是这条新事件 = 贴在正上方）；
    - 本次事件那句这次还没 append，所以不排它——排重靠与历史行比对，
      下一轮刷新自然收敛；
    - 任何失败静默（流水是增强，不能破投递）。

    模块级函数（不是实例方法）：测试替身 `_FakeAgent` 直接借真实现调用，
    不需要补齐实例属性。
    """
    cid = (chat_id or "").strip()
    if not cid:
        return
    try:
        from domain.lifecycle.chat_stream import is_voice_chat, render_stream_text

        if not is_voice_chat(cid) and not cid.startswith(("oc_", "ou_")):
            return      # 只给真对话通道刷（系统通道/工具地址不刷）
        body = render_stream_text(cid, session_id)
    except Exception:
        logger.debug("mid-session chat_stream render failed", exc_info=True)
        return
    if not body:
        return
    for i, m in enumerate(messages):
        if m.get("role") == "user" and m.get("_sys_tool") == "chat_stream":
            messages[i] = {"role": "user", "content": body,
                           "_sys_tool": "chat_stream"}
            logger.info("mid-session chat_stream refreshed in place (chat=%s)",
                        cid[:16])
            return
    messages.append({"role": "user", "content": body, "_sys_tool": "chat_stream"})
    logger.info("mid-session chat_stream appended (chat=%s)", cid[:16])


def _round_note_content(note_block: str | None) -> str:
    """渲染提示层 sys 块正文（空提示返回空串）。"""
    note = str(note_block or "").strip()
    if not note:
        return ""
    return ("## ── 本轮提示 · 只在本轮唤醒内可见，不会留存 ──\n"
            f"{note}\n"
            "## ── /本轮提示 ──")


def _render_signal_message(ev: dict[str, Any],
                           session_id: str | None = None) -> str:
    """渲染 mid-session 注入的消息事件为 wake_signal 提示文本（模块级 helper，便于测试）。

    与 ``domain.lifecycle.heartbeat._resolve_event_prompt`` 同源——message /
    group_message 走 yaml 的 ``wake_prompt`` 模板，含 chat_id / chat_name /
    sender_position 等完整上下文。回复时模型能看出是私聊还是群、回哪个 chat。

    退化兜底（无 yaml / 非 message 类 / 异常）保留精简模板但显式含 chat_id。
    """
    eid = ev.get("event_id", "?")
    kind = ev.get("kind", "") or ""
    payload = ev.get("payload", {}) if isinstance(ev.get("payload"), dict) else {}
    display = str(ev.get("display_name") or kind or "")

    # 后台工具结局（spec 008）：不是「新消息」，头不写到达/已读那一套，正文第一行
    # 「后台工具调用结果返回了」就是标题。`[#<eid> · ` 前缀保留——事件投递去重按它
    # 计数（count_event_deliveries）。
    if kind == "tool_result":
        from infrastructure.ai.tool_jobs import render_result_text

        return f"[#{eid} · 会话中途送达]\n{render_result_text(payload)}"

    # 1. 走 yaml 模板（同源 wake_prompt）
    rendered_body = ""
    if kind in _AUTO_CONSUME_SIGNAL_KINDS:
        try:
            from domain.lifecycle.heartbeat import render_event_facts
            rendered_body = render_event_facts(
                kind, [ev], session_id=session_id).strip()
        except Exception:
            rendered_body = ""

    # 2. 退化兜底：无 yaml / 异常时保留精简模板，但加 chat_id
    if not rendered_body:
        text = payload.get("text", "")
        sender = payload.get("sender_name", "")
        chat_id = payload.get("chat_id", "")
        body_inner = (f"({sender}) {text}" if sender else text) if text else display
        rendered_body = (
            "💬 新消息。"
            + (f"\n对话/群：{chat_id}" if chat_id else "")
            + f"\n{body_inner}"
        )

    # 3. 信号头 + 当前时间 + 自动已读提示。chat_id 已经在 yaml 模板渲染的正文里
    # （私聊：「对话：{chat_id}」，群：「群：{chat_name}（{chat_id}）」），
    # 不再额外硬塞「必须 send_message(chat_id=xxx)」之类的具体调用方式——
    # 模型看到 chat_id 就知道回哪里，参数细节交给模型按工具 schema 自己决定。
    try:
        from domain.lifecycle import clock as _clk_mid
        _mid_now = _clk_mid.beijing_now_dt().strftime("%Y-%m-%d %H:%M %A")
    except Exception:
        _mid_now = ""
    _now_line = f"\n{NOW_LINE_PREFIX}{_mid_now}\n" if _mid_now else ""
    # 发言时刻 vs 注入时刻对齐（2026-09-10 zhp 反馈）：消息可能在事件队列里
    # 积压（实例忙/停摆恢复后），注入头只写"当前时间"会让模型把几小时前的
    # 发言当成刚发生的（回"刚才你说的"是错的）。payload["at"] 是入站时刻，
    # 延迟 >2min 时显式标注发言时间，让模型自行校准时序。
    _spoken_line = ""
    _at = str(payload.get("at") or "").strip()
    if _at and _mid_now:
        try:
            from domain.lifecycle.clock import parse_iso as _parse_mid
            from domain.lifecycle import clock as _clk_mid2
            _delay = (_clk_mid2.beijing_now_dt() - _parse_mid(_at)).total_seconds()
            if _delay > 120:
                _spoken_line = (
                    f"\n{SPOKEN_TIME_PREFIX}{_parse_mid(_at).strftime('%Y-%m-%d %H:%M')}"
                    f"（距现在 {_int_delay(_delay)}，非刚发生）\n"
                )
        except Exception:
            pass
    return (
        f"{INJECT_HEAD_PREFIX}{eid} · {INJECT_HEAD_TAG}]\n"
        f"{_now_line}"
        f"{_spoken_line}"
        f"{rendered_body}\n"
    )

