"""经历金字塔巩固 — 压缩金字塔的生产侧（读侧在 experience/renderer）。

层次（2026-11-30 v6，zhp 拍板）：
  L0  段原文        → messages 表（不归本模块管）
  L1  段折叠        → layer='segment'，每次收权生成（LLM 叙事；模型没写出就不落这一段）
  L2  时段摘要      → layer='slot'，period=f"{date}#{时段桶}"，滚动吸收→终版原地覆盖
  L3  日摘要        → layer='day'，当天 slot 行合并
  L4  周/认知       → layer='week' + chunks cognition（不变）

session 级 LLM 摘要已删：session 是调度容器不是信息边界，与时段摘要双份；
注入消费统一走 experience.renderer.render_experience_stream。

所有层存 SQLite (memory_layers 表)，向量索引存 memory_vectors.db，
联想链接存 associations 表。支持 recall_memory 工具按需检索。
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from domain.lifecycle.clock import now_dt as _default_now_dt
from infrastructure.config import get_runtime_memories_dir, get_runtime_state_db_path
from infrastructure.persistence import sqlite
# P1 信封剥离（2026-12-09）：signal 模块级只依赖 stdlib，顶层 import 无环
from domain.memory.memory.recall.unified.signal import strip_envelope
from domain.memory.memory.summaries import (  # noqa: E402
    IGNORE_TOOLS,
    dedup_tool_summaries,
    extract_topics,
    format_session_digest,
    summarize_tool_call,
)

logger = logging.getLogger("domain.memory.summaries.consolidation")

# 固化管线里两处大模型调用的超时（秒）。
#   · 段叙事：后台守护线程，不挡任何路径 → 给足（长段要写上千字）。
#   · 会话末认知裁判：同步跑在唤醒收尾里 → 封顶，模型迟迟不答就放弃本轮评估。
_SEGMENT_NARRATIVE_LLM_TIMEOUT_S = 120.0
_ASSESS_LLM_TIMEOUT_S = 30.0
# 会话收尾补嵌向量的批数上限（每批 32 条、一次请求）：欠费 / 离线攒下的账一次还清。
_EMBED_BACKFILL_MAX_BATCHES = 8


# B 治源 (用户 2026-07-17 指引): 前置过滤 conversation 索引阶段的垃圾内容。
# 与 scripts/memory_audit.py 的规则同源, 在源头拦截, 比事后清效率高得多。
# 命中 → return True → 调用者跳过该条消息, 不进 chunks 表。
_WAKE_TEMPLATE_FEATURES = [
    re.compile(p) for p in [
        r"── ↓ 当下事件 ↓ ──",
        r"### 唤醒原因",
        r"## 记忆体检",
        r"⏰ 当前时间：\d",
        r"按优先级排列（仅标题",
        r"⏰ 你设的闹钟响了",
        r"上一轮留下的备注：",
        r"^\[user\] ## ── ↓ 当下事件 ↓ ──",
    ]
]


def _is_noise_content(text: str) -> bool:
    """检 conversation content 是否是已知垃圾模式。
    返回 True 表示该条不应进检索池。
   保守起见: 只过滤有把握的 wake_template (≥2 特征同时命中) 和 tool_result。
    过渡句等 client-side 已经够用, 不在这里跳过(避免误伤真实对话)。
    """
    if not text:
        return False
    # wake_prompt 系统注入: ≥2 个特征同命中才算
    if sum(1 for p in _WAKE_TEMPLATE_FEATURES if p.search(text)) >= 2:
        return True
    # 纯 JSON / 工具返回值 (开头是 { 或 [)
    s = text.strip()
    if s.startswith("{") or s.startswith("["):
        try:
            json.loads(s[:200])
            return True
        except Exception:
            pass
    return False

def _get_mem_dir() -> Path:
    """当前实例的 memories 目录——每次调用按**当前实例上下文**解析，不做进程级缓存。

    与 recall.vector._get_mem_dir 同一约定、同一教训（2026-11-26）：进程级
    缓存会把首个实例的目录钉死给整个进程，一个进程先后承载多个实例时摘要库串库。
    """
    return get_runtime_memories_dir()


def _get_db_path() -> Path:
    return _get_mem_dir() / "memory_layers.db"


# Backward-compatible: use _get_mem_dir() / _get_db_path() internally.
_MEM_DIR: Path = property(lambda: _get_mem_dir())  # type: ignore[assignment, has-type]
_DB_PATH: Path = property(lambda: _get_db_path())  # type: ignore[assignment, has-type]
_now_dt_hook: Callable[[], datetime] = _default_now_dt
_on_session_end_hook: Callable[[str, str], Any] = lambda session_id, digest: None
_session_db_factory_hook: Callable[[], Any] | None = None
_llm_call_hook: Callable[..., Any] | None = None
# 巩固内部串行闸（2026-12-11 zhp：记忆巩固内部串行，但不与对话串行）。编码套餐
# 的 429/1302 限的是「同一时刻在处理的请求数」（账号+模型维度）；巩固的分块小结
# 曾 3 路并行，叠加对话主调用后一个实例峰值 4~5 路——当天下午 19 次被拒里 15 次
# 出自巩固。闸只属于巩固：对话（agent._chat）不经它，所以峰值 = 对话 1 路 + 巩固 1 路。
_LLM_CALL_GATE = threading.Lock()

# ── 定时回顾（2026-12-11 zhp：回顾可以滞后，不必每醒一次重跑）──
# 实锤：一轮 9 次唤醒 = 9 个巩固 worker 同时跑同一个 session（唤醒尾每醒一次
# 都派发一个，彼此不知道对方在跑）；每段被 4~7 个 worker 重复生成，写库
# INSERT OR REPLACE 只留一份 → 白跑约 31 次生成，尾巴 46 分钟、17.5 万 token、
# 末尾 11 次 429。定调：session 结束且安静下来之后，由定时扫描做一次回顾
# （段叙事 + 复述笔记合并成一次调用），同一 session 只回顾一次。
# 节拍（2026-12-11 晚 zhp）：安静 5 分钟、每 5 分钟扫一次。每轮扫描只是一次查询，
# 空转零 token；回顾本身仍是每个 session 一次。
MEMORY_REVIEW_INTERVAL_S = 300.0   # 扫描间隔（默认 5 分钟）
MEMORY_REVIEW_QUIET_S = 300.0       # 安静窗口：session 结束后至少 5 分钟没再醒才算「确定下来」
MEMORY_REVIEW_LOOKBACK_H = 48.0     # 只回顾最近 48h 的 session（更老的走历史管线）
MEMORY_REVIEW_MAX_PER_SWEEP = 6     # 每轮扫描最多回顾几个 session（防一次扫爆）
MEMORY_REVIEW_FIRST_DELAY_S = 300.0  # 首扫延迟（=安静窗口，避开进程启动高峰）
_REVIEW_RUNNING = threading.Lock()   # 单飞：同一时刻只允许一轮扫描在跑


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name) or default)
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name) or default)
    except (TypeError, ValueError):
        return default


def _resolve_llm_call() -> Callable[..., Any] | None:
    """巩固专用的模型调用入口：拿到底层调用后包一层串行闸再交出去。

    巩固里的每一次模型调用（认知裁判、分段纪要、全文压缩、经历巩固）都从这里
    拿调用，所以不论上层怎么并行，出口同一时刻只放一个请求。底层调用抛异常
    时闸照常释放（with）。底层调用拿不到时返回 None，由调用方各自走兜底。"""
    global _llm_call_hook
    if _llm_call_hook is None:
        try:
            from infrastructure.ai.llm import call_llm
            _llm_call_hook = call_llm
        except Exception:
            pass
    hook = _llm_call_hook
    if hook is None:
        return None

    def _serial_llm_call(prompt: str, **kwargs: Any) -> Any:
        with _LLM_CALL_GATE:
            return hook(prompt, **kwargs)

    return _serial_llm_call


def _resolve_session_db_factory():
    global _session_db_factory_hook
    if _session_db_factory_hook is None:
        try:
            from infrastructure.ai import SessionDB
            _session_db_factory_hook = SessionDB
        except Exception:
            pass
    return _session_db_factory_hook


def _resolve_on_session_end():
    global _on_session_end_hook
    if _on_session_end_hook.__name__ == "<lambda>":
        try:
            from domain.todos import on_session_end
            _on_session_end_hook = on_session_end
        except Exception:
            pass
    return _on_session_end_hook


def configure_runtime_hooks(
    *,
    now_dt: Callable[[], datetime] | None = None,
    on_session_end: Callable[[str, str], Any] | None = None,
    session_db_factory: Callable[[], Any] | None = None,
    llm_call: Callable[..., Any] | None = None,
) -> None:
    """Inject runtime services supplied by adapters."""
    global _now_dt_hook, _on_session_end_hook, _session_db_factory_hook, _llm_call_hook
    if now_dt is not None:
        _now_dt_hook = now_dt
    if on_session_end is not None:
        _on_session_end_hook = on_session_end
    if session_db_factory is not None:
        _session_db_factory_hook = session_db_factory
    if llm_call is not None:
        _llm_call_hook = llm_call

# 不记录的工具——sense 类只是读取状态，不代表"做了什么"
_IGNORE_TOOLS = IGNORE_TOOLS

# 工具摘要映射
_TOOL_SUMMARIZERS = {}


def _summarize_tool_call(name: str, args: Dict[str, Any]) -> str:
    """将 tool call 压缩为一行摘要。"""
    return summarize_tool_call(name, args)


# ──────────────────── SQLite ────────────────────

def _get_db() -> sqlite.Connection:
    db = sqlite.connect(str(_get_db_path()))
    db.row_factory = sqlite.Row
    # durability: WAL + FULL synchronous 防 WAL 半写损坏。
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=FULL")
    db.execute("PRAGMA busy_timeout=5000")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS memory_layers (
            id INTEGER PRIMARY KEY,
            layer TEXT NOT NULL,
            period TEXT NOT NULL,
            digest TEXT NOT NULL,
            llm_summary TEXT,
            tool_summary TEXT,
            start_time REAL,
            end_time REAL,
            parent_ids TEXT,
            created_at REAL NOT NULL,
            fallback INTEGER DEFAULT 0,
            UNIQUE(layer, period)
        );
        CREATE INDEX IF NOT EXISTS idx_ml_layer ON memory_layers(layer);
        CREATE INDEX IF NOT EXISTS idx_ml_period ON memory_layers(period);
        CREATE INDEX IF NOT EXISTS idx_ml_start ON memory_layers(start_time);
        -- 定时回顾水位（2026-12-11）：一个 session 回顾结束后记下当时它已
        -- 结束到的时点；session 续接再收尾（ended_at 前进）会重新进入候选。
        CREATE TABLE IF NOT EXISTS consolidation_review (
            session_id TEXT PRIMARY KEY,
            ended_at REAL NOT NULL,
            reviewed_at REAL NOT NULL
        );
        -- 回顾起始线（2026-12-11）：本机制第一次启动的时刻，重启不重置。冷启动
        -- 不回补历史——旧管线已经管过的 session 不再花模型调用重做一遍。
        CREATE TABLE IF NOT EXISTS consolidation_review_meta (
            key TEXT PRIMARY KEY,
            value REAL NOT NULL
        );
    """)
    # 兼容旧库：llm_summary 列可能不存在
    try:
        db.execute("ALTER TABLE memory_layers ADD COLUMN llm_summary TEXT")
    except Exception:
        pass
    # 兼容旧库：fallback 列可能不存在
    try:
        db.execute("ALTER TABLE memory_layers ADD COLUMN fallback INTEGER DEFAULT 0")
    except Exception:
        pass
    return db


# ──────────────────── Session Digest ────────────────────

def _generate_session_digest(
    session_db: Any,
    session_id: str,
    *,
    assess_cognition: bool = True,
) -> Optional[Dict[str, Any]]:
    """从 messages 表提取 session digest。纯文本分析，不调 LLM——
    唯一例外是末尾的认知评估裁判（assess_cognition=False 时跳过）。

    2026-12-11 定时回顾起：收尾记账（record_session_digest）传 False，
    裁判归回顾阶段（review_session）——唤醒尾不再有模型调用。
    """
    try:
        rows = session_db._conn.execute(
            "SELECT role, content, tool_calls, timestamp "
            "FROM messages WHERE session_id=? ORDER BY timestamp",
            (session_id,),
        ).fetchall()
    except Exception as e:
        logger.warning("Failed to query messages for %s: %s", session_id, e)
        return None

    if not rows:
        return None

    # 提取唤醒原因（从 session_id 中提取，更可靠）
    wake_reason = "unknown"
    tx_match = re.search(r"^tx_([a-z0-9_]+)_\d{4}_\d{4}_[0-9a-f]{6}$", session_id)
    legacy_match = re.search(r"^l4_wake_(\w+)", session_id)
    if tx_match:
        wake_reason = tx_match.group(1)
    elif legacy_match:
        wake_reason = legacy_match.group(1)

    # 提取 tool calls
    tool_summaries: List[str] = []
    tool_counts: Dict[str, int] = {}
    for m in rows:
        if m["tool_calls"]:
            try:
                calls = json.loads(m["tool_calls"])
                for call in calls:
                    func = call.get("function", {})
                    name = func.get("name", "")
                    args_str = func.get("arguments", "{}")
                    try:
                        args = json.loads(args_str) if isinstance(args_str, str) else args_str
                    except Exception:
                        args = {}
                    summary = _summarize_tool_call(name, args)
                    if summary:
                        tool_summaries.append(summary)
                        tool_counts[name] = tool_counts.get(name, 0) + 1
            except Exception:
                pass

    # 提取 assistant 关键文本（决策性语句）
    assistant_texts: List[str] = []
    for m in rows:
        if m["role"] == "assistant" and m["content"] and m["content"].strip():
            assistant_texts.append(m["content"].strip()[:100])

    # 时间范围
    start_time = rows[0]["timestamp"] if rows else 0
    end_time = rows[-1]["timestamp"] if rows else 0
    duration = end_time - start_time if start_time and end_time else 0

    # 结束方式
    end_reason = "unknown"
    last_tools = []
    for m in rows:
        if m["tool_calls"]:
            try:
                calls = json.loads(m["tool_calls"])
                for call in calls:
                    fname = call.get("function", {}).get("name", "")
                    last_tools.append(fname)
            except Exception:
                pass
    if "rest" in last_tools:
        end_reason = "主动休息"
    else:
        end_reason = "session结束"

    # 去重 tool summaries（连续相同的合并计数）
    deduped = _dedup_tool_summaries(tool_summaries)

    # 构建叙事摘要
    tool_counts_str = ", ".join(
        f"{k}×{v}" for k, v in sorted(tool_counts.items(), key=lambda x: -x[1])
        if k not in _IGNORE_TOOLS
    )
    narrative_parts = []
    if wake_reason != "unknown":
        narrative_parts.append(f"唤醒:{wake_reason}")
    if tool_counts_str:
        narrative_parts.append(f"动作:{tool_counts_str}")
    narrative_parts.append(f"结束:{end_reason}")

    # 时间戳格式化
    start_dt = datetime.fromtimestamp(start_time, tz=timezone.utc).astimezone()
    time_str = start_dt.strftime("%m/%d %H:%M")

    digest = {
        "session_id": session_id,
        "time": time_str,
        "wake_reason": wake_reason,
        "duration_sec": round(duration),
        "tool_summary": deduped,
        "tool_counts": tool_counts,
        "end_reason": end_reason,
        "narrative": " | ".join(narrative_parts),
        "message_count": len(rows),
    }

    # Meta-review: 评估本轮被联想命中的认知是否起到了价值
    # 检查 add_cognition 工具调用 → 新写入的认知 计入"沉淀"
    # 检查 supersede_memory → 认知被覆盖 计入"更新"
    # 检查 end_reason 含 error → 可能认知有问题 计入"质疑"
    cognition_assessment = None
    if assess_cognition:
        try:
            cognition_assessment = _assess_session_cognition(rows, session_id)
        except Exception:
            pass
    if cognition_assessment:
        digest["cognition_assessment"] = cognition_assessment

    return digest


def _dedup_tool_summaries(summaries: List[str]) -> List[str]:
    """去重连续相同的摘要，合并计数。"""
    return dedup_tool_summaries(summaries)


_COGNITION_ASSESSMENT_PROMPT = """你刚刚结束了一段工作。现在请审视本轮被注入到你思维中的联想认知，判断它们是否起到了作用。

## 本轮对话摘要

{conversation}

## 本轮被注入的联想认知

{recalled_cognitions}

## 评估要求

对每条认知，判断本轮中它的实际作用：
- **positive**: 你据此认知做了决策/行动，且结果正确（没有被打脸、没有被纠正）
- **negative**: 你据此认知行动了，但结果错误/被用户纠正/导致了问题
- **neutral**: 只是看到了，没有据此行动；或无法判断

严格判断 — 只标真正起到作用的。拿不准的标 neutral。

## 输出格式 (JSON)

```json
[
  {{"id": 12345, "verdict": "positive", "reason": "据此判断了SL阈值"}},
  {{"id": 12346, "verdict": "negative", "reason": "用了但被Alpha指出数据过期"}},
  {{"id": 12347, "verdict": "neutral", "reason": "只是看到了，没据此行动"}}
]
```

只输出 JSON 数组，不要其它文字。"""


def _assess_session_cognition(rows: Any, session_id: str) -> Optional[Dict[str, Any]]:
    """Meta-review: wake 结束自动跑, 用 LLM 判断本轮召回的认知是否起到了价值。

    设计原则:
      - 输入: 本轮对话 + 被注入的联想认知 (面包屑里的 #id + text)
      - LLM 判断: 每条认知 → positive/negative/neutral
      - 输出: positive → apply_signal verified, negative → apply_signal falsified
        （"据此行动且结果正确"才算 verified；"只是看到"=neutral 不动，铁律一不被破坏）
      - neutral → 不动

    纯规则的部分只保留 supersede 的自动质疑 (这个不需要 LLM 判断):
      - supersede_memory 老认知 → 自动 falsified (被覆盖 = 被质疑)

    2026-11-26 修复：rows 是 sqlite3.Row（SessionDB 连接的 row_factory），此前对它调
    .get 必抛 AttributeError 被外层吞掉——评估从未执行（日志 LLM assessed 0 次）。
    另加范围闸：裁判返回的 id 必须在本轮召回清单里，臆造的 id 一律忽略。
    """
    # === 1. 纯规则: supersede → 老认知自动 falsified ===
    try:
        from domain.memory.memory.recall.unified.cognition_store import apply_signal
    except Exception as e:
        logger.warning("_assess_session_cognition: cannot import apply_signal: %s", e)
        return None

    positive_signals: list[int] = []
    negative_signals: list[int] = []

    for m in rows:
        keys = m.keys()
        tool_calls = m["tool_calls"] if "tool_calls" in keys else None
        if not tool_calls:
            continue
        try:
            calls = json.loads(tool_calls)
        except Exception:
            continue
        for call in calls:
            fname = call.get("function", {}).get("name", "")
            if fname not in ("update_cognition", "supersede_memory"):
                continue
            args_str = call.get("function", {}).get("arguments", "{}")
            try:
                args = json.loads(args_str) if isinstance(args_str, str) else args_str
            except Exception:
                args = {}
            action = args.get("action", "")
            old_id = args.get("old_chunk_id") or args.get("chunk_id")
            if action == "supersede" and isinstance(old_id, int):
                try:
                    r = apply_signal(
                        old_id, "falsified", reason=f"session {session_id[:30]}: 被新认知覆盖"
                    )
                    if r.get("ok"):
                        negative_signals.append(old_id)
                except Exception as e:
                    logger.debug("supersede auto-falsify failed for #%s: %s", old_id, e)

    # === 2. 收集本轮被注入的联想认知 ===
    recalled: list[dict] = []
    seen_ids: set[int] = set()
    for m in rows:
        keys = m.keys()
        content = m["content"] if "content" in keys else None
        role = m["role"] if "role" in keys else None
        # 召回行识别：新头「自动联想」（2026-12-01）或旧头「联想命中」（DB 回灌历史库存）
        if role != "tool" or not content or (
            "联想命中" not in content and "自动联想" not in content
        ):
            continue
        # 面包屑行形如: "- 🔍[LESSON·长期] #1234 (1d前) 认知正文…"
        for match in re.finditer(r"#(\d+)(?:\s*\([^)\n]*\))?[ \t]*(.*)", content):
            cid = int(match.group(1))
            if cid > 0 and cid not in seen_ids:
                seen_ids.add(cid)
                recalled.append({"id": cid, "text": match.group(2).strip()[:100]})

    if not recalled:
        # 没有召回认知 → 只返回 supersede 质疑结果
        if positive_signals or negative_signals:
            return {
                "auto_verified": 0,
                "auto_falsified": len(negative_signals),
                "llm_assessed": 0,
                "recalled_count": 0,
                "summary": f"LLM评估0条(无召回), 自动质疑{len(negative_signals)}条",
            }
        return None

    # === 3. LLM 判断 ===
    llm_call = _resolve_llm_call()
    if llm_call is None:
        logger.warning("_assess_session_cognition: LLM 不可用, 跳过认知评估")
        return None

    # 构建对话摘要 (压缩, 避免太长)
    conversation_parts = []
    for m in rows:
        keys = m.keys()
        role = m["role"] if "role" in keys else ""
        content = ((m["content"] if "content" in keys else None) or "").strip()
        if role in ("user", "assistant") and content and len(content) > 5:
            conversation_parts.append(f"[{role}] {content[:300]}")
    conversation = "\n".join(conversation_parts[-20:])[:4000]  # 最近 20 条, 最多 4000 字符

    recalled_text = "\n".join(f"- #{r['id']}: {r['text']}" for r in recalled[:15])
    prompt = _COGNITION_ASSESSMENT_PROMPT.format(
        conversation=conversation, recalled_cognitions=recalled_text
    )

    try:
        # call_llm 的入参是 prompt（辅助调用不是聊天接口）。2026-11-26 修复：此前按
        # 聊天接口的写法传 messages=/temperature=/max_tokens=——多余的键被吞掉，必需的
        # prompt 缺失，必抛 TypeError；单测用的假 LLM 收 **kw 所以没拦住。
        # 同步跑在唤醒收尾里：超时封顶，模型迟迟不答就放弃本轮评估（下次会话再评）。
        resp = llm_call(prompt=prompt, timeout=_ASSESS_LLM_TIMEOUT_S)
        json_match = re.search(r"\[.*\]", resp, re.DOTALL)
        if not json_match:
            logger.debug("_assess_session_cognition: LLM 没返回 JSON, resp=%r", resp[:200])
            return None
        assessments = json.loads(json_match.group(0))
        if not isinstance(assessments, list):
            return None

        allowed_ids = {r["id"] for r in recalled}
        assessed_count = 0
        for a in assessments:
            if not isinstance(a, dict):
                continue
            cid = a.get("id")
            if isinstance(cid, float) and cid.is_integer():
                cid = int(cid)
            verdict = str(a.get("verdict", "")).lower()
            reason = str(a.get("reason") or "")
            if not isinstance(cid, int) or cid not in allowed_ids:
                continue  # 不在本轮召回清单里的 id：裁判臆造，忽略

            if verdict == "positive":
                try:
                    r = apply_signal(cid, "verified", reason=f"LLM评估: {reason[:50]}")
                    if r.get("ok"):
                        positive_signals.append(cid)
                        assessed_count += 1
                except Exception as e:
                    logger.debug("apply verified failed for #%s: %s", cid, e)
            elif verdict == "negative":
                try:
                    r = apply_signal(cid, "falsified", reason=f"LLM评估: {reason[:50]}")
                    if r.get("ok"):
                        negative_signals.append(cid)
                        assessed_count += 1
                except Exception as e:
                    logger.debug("apply falsified failed for #%s: %s", cid, e)

        logger.info("[cognition_audit] LLM assessed %d cognitions: %d positive, %d negative, %d neutral",
                    len(assessments), len(positive_signals), len(negative_signals),
                    len(assessments) - assessed_count)

        return {
            "auto_verified": len(positive_signals),
            "auto_falsified": len(negative_signals),
            "llm_assessed": assessed_count,
            "recalled_count": len(recalled),
            "summary": f"LLM评估{len(recalled)}条召回: 强化{len(positive_signals)} 质疑{len(negative_signals)} 中性{len(assessments) - assessed_count}",
        }

    except Exception as e:
        logger.warning("_assess_session_cognition: LLM 调用失败: %s", e)
        return None


def _format_session_digest(d: Dict[str, Any]) -> str:
    """格式化 digest 为可读文本。"""
    return format_session_digest(d)


# ──────────────────── Segment Narrative ────────────────────

# 极短 session 跳过阈值
_SHORT_SESSION_DURATION_S = 30
_SHORT_SESSION_TOOL_CALLS = 3


def _should_generate_segment(session_db: Any, session_id: str) -> bool:
    """判断是否应该生成段叙事（避免极短 session）。"""
    try:
        rows = session_db._conn.execute(
            "SELECT MIN(timestamp) as start, MAX(timestamp) as end FROM messages WHERE session_id=?",
            (session_id,),
        ).fetchone()
        if not rows or not rows["start"] or not rows["end"]:
            return False

        duration = rows["end"] - rows["start"]
        if duration < _SHORT_SESSION_DURATION_S:
            logger.debug("Skipping segment narrative: session %s too short (%ds)", session_id[:20], duration)
            return False

        tool_call_count = session_db.get_tool_call_count(session_id)
        if tool_call_count < _SHORT_SESSION_TOOL_CALLS:
            logger.debug("Skipping segment narrative: session %s too few tool calls (%d)", session_id[:20], tool_call_count)
            return False
    except Exception as e:
        logger.debug("Failed to check session length for %s: %s", session_id[:20], e)
        return False
    return True


_SEGMENT_REVIEW_TASK = """回顾你这一段经历，写给下一段的自己（"我"恒指我自己）。读者只要行动素材——每写一句自问："下一段的我会因为这句话而做得更好吗？"不会就不写。

人称纪律：写他人必须用具体称呼（名字/备注，如"小明""林语"；声纹未识别写"说话人"并带时间），不写裸"他/她"——下一段的我认不出裸指代。

**先写五节叙事**（markdown 标题+条目，第一人称）：

## 别人说了什么
对话里值得记的原话要点，逐条——他人的请求/承诺/点名/有信息量的观点（每条带具体称呼）。这是最高保真层，宁多勿漏。

## 干了什么
主线与关键结论。数字、版本、路径、文件名、ID 原样保留，别概括到失真。

## 踩坑与修复
错了什么、怎么发现、怎么修的——留着防止重犯。没有就写"无"。

## 重要新事实
学到的方法、口径、配置、规律——"三个月后还成立吗"通过的那种。没有就写"无"。

## 没做完
未完成/欠着的事，每条写清触发条件——谁点名（具体称呼）、几号做、等什么。没有就写"无"。

静默醒（没做任何动作）允许极短：其他节写"无"，但「别人说了什么」照记。
例行动作（查状态、看时间）与思维过程（怎么权衡、放弃了什么、怎么应对意外）不写。

**再写笔记**：叙事之后，单独一行 `===笔记===`，下面按下面的分类与输出协议，把这一段里值得留下的东西用你自己的话写成笔记（没有就写"不需要记"）。{note_instructions}
"""


def _segment_review_prompt() -> str:
    """段回顾合并 prompt（叙事 + 笔记一次产出）。

    笔记规范引用 restater.NOTE_INSTRUCTIONS（单一份口径，2026-12-11 合并起）：
    以前复述小进程每轮单独调一次模型写笔记，现在并进段回顾——一次调用同时
    产出段叙事与笔记（zhp：跑的时候那几个 prompt 可以合并，包括抽象、整理）。
    """
    from domain.memory.memory.recall.unified.restater import NOTE_INSTRUCTIONS

    return _SEGMENT_REVIEW_TASK.format(note_instructions=NOTE_INSTRUCTIONS.strip())


# 兼容名（旧测试/实验脚本引用过 _SEGMENT_NARRATIVE_PROMPT）：内容已是合并版。
_SEGMENT_NARRATIVE_PROMPT = _SEGMENT_REVIEW_TASK

_NOTE_SEPARATOR_RE = re.compile(r"^\s*===\s*笔记\s*===\s*$", re.M)


def _split_review_output(raw: str) -> Optional[Tuple[str, str]]:
    """合并输出 → (叙事, 笔记段原文)。缺分隔行 → None（整段判失败）。

    解析纪律（zhp 2026-12-11「不要写垃圾进去」）：分隔行是协议的一部分，
    缺失说明模型没按格式产出——此时不能把笔记说明/特征 JSON 当叙事落库，
    整段判失败、下轮重试，宁可晚一段。
    """
    text = _strip_code_fence((raw or "").strip())
    m = _NOTE_SEPARATOR_RE.search(text)
    if not m:
        return None
    narrative = text[: m.start()].strip()
    note_part = text[m.end():].strip()
    if not narrative:
        return None
    return narrative, note_part


def _build_segment_conversation_text(messages: list) -> str:
    """把段 messages 构建成 LLM 可读的对话文本。"""
    parts = []
    for m in messages:
        role = "用户" if m["role"] == "user" else "我"
        content = (m["content"] or "").strip()
        if not content and m.get("tool_calls"):
            try:
                calls = m["tool_calls"] if isinstance(m["tool_calls"], list) else json.loads(m["tool_calls"] or "[]")
                lines = []
                for call in calls:
                    fn = call.get("function", {})
                    name = fn.get("name", "")
                    args_str = fn.get("arguments", "{}")
                    try:
                        args = json.loads(args_str) if isinstance(args_str, str) else args_str
                    except Exception:
                        args = {}
                    if name == "send_message":
                        lines.append(f"[发消息]: {args.get('text', '')[:80]}")
                    elif name == "write_diary":
                        lines.append(f"[写日记]: {args.get('text', '')[:80]}")
                    elif name == "record_thought":
                        lines.append(f"[思绪]: {args.get('text', '')[:80]}")
                    elif name == "update_scratchpad":
                        lines.append(f"[更新笔记]")
                    elif name == "terminal":
                        lines.append(f"[命令]: {args.get('command', '')[:80]}")
                    elif name == "execute_code":
                        code = args.get('code', '')[:80]
                        lines.append(f"[执行代码]: {code}")
                    else:
                        # 同 _build_conversation_text：白名单外工具带关键参数
                        brief = _brief_tool_args(name, args)
                        lines.append(f"[{name}]: {brief}" if brief else f"[{name}]")
                if lines:
                    content = " | ".join(lines)
            except Exception:
                pass
        if content:
            ts = datetime.fromtimestamp(m["timestamp"], tz=timezone.utc).astimezone().strftime("%H:%M")
            if m["role"] == "user":
                # P1 信封剥离（2026-12-09）：唤醒样板不进段叙事原料；剥完为空
                # （纯元数据信封如 initiative/birth）整行跳过
                net, _etype = strip_envelope(content)
                if not net:
                    continue
                # 2026-12-11 zhp：「它的上下文是 400 字吗？倒不必吧……全量的也无所谓，
                # session 太大的话分成几段去做也行」——不再按 120 字截用户原话
                # （「别人说了什么」是最高保真层，截断=丢原话）；体积由下面
                # _summarize_full_conversation 的分块压缩兜住，不截断。
                content = net
            parts.append(f"[{ts}] {role}: {content}")
    return "\n".join(parts)


def _generate_segment_digest(session_db: Any, session_id: str, segment_index: int) -> Optional[Dict[str, Any]]:
    """从 messages 表提取 segment digest。纯文本分析，不调 LLM。"""
    try:
        rows = session_db._conn.execute(
            # id / 起止时间都要取：下方 digest 读 rows[i]["id"]，_save_segment_narrative
            # 按 digest 的 start_time/end_time 落库（2026-11-26 修复：此前 SELECT 没取 id
            # 却读 ["id"] → IndexError，段叙事从未生成）。
            "SELECT id, role, content, tool_calls, tool_name, timestamp "
            "FROM messages WHERE session_id=? AND segment_index=? ORDER BY timestamp",
            (session_id, segment_index),
        ).fetchall()
    except Exception as e:
        logger.warning("Failed to query messages for segment %s[%d]: %s", session_id[:20], segment_index, e)
        return None

    if not rows:
        return None

    # 提取唤醒原因
    wake_reason = "unknown"
    tx_match = re.search(r"^tx_([a-z0-9_]+)_\d{4}_\d{4}_[0-9a-f]{6}$", session_id)
    if tx_match:
        wake_reason = tx_match.group(1)

    # 提取 tool calls
    tool_summaries: List[str] = []
    tool_counts: Dict[str, int] = {}
    for m in rows:
        if m["tool_calls"]:
            try:
                calls = json.loads(m["tool_calls"])
                for call in calls:
                    func = call.get("function", {})
                    name = func.get("name", "")
                    args_str = func.get("arguments", "{}")
                    try:
                        args = json.loads(args_str) if isinstance(args_str, str) else args_str
                    except Exception:
                        args = {}
                    summary = _summarize_tool_call(name, args)
                    if summary:
                        tool_summaries.append(summary)
                        tool_counts[name] = tool_counts.get(name, 0) + 1
            except Exception:
                pass

    # 时间范围
    start_time = rows[0]["timestamp"] if rows else 0
    end_time = rows[-1]["timestamp"] if rows else 0
    duration = end_time - start_time if start_time and end_time else 0

    # 结束方式
    end_reason = "unknown"
    last_tools = []
    for m in rows:
        if m["tool_calls"]:
            try:
                calls = json.loads(m["tool_calls"])
                for call in calls:
                    fname = call.get("function", {}).get("name", "")
                    last_tools.append(fname)
            except Exception:
                pass
    if "rest" in last_tools:
        end_reason = "主动休息"
    else:
        end_reason = "session结束"

    # 去重 tool summaries
    deduped = _dedup_tool_summaries(tool_summaries)

    start_dt = datetime.fromtimestamp(start_time, tz=timezone.utc).astimezone()
    time_str = start_dt.strftime("%Y-%m-%d %H:%M")

    digest = {
        "session_id": session_id,
        "segment_index": segment_index,
        "time": time_str,
        # 起止时间取消息时间戳（秒）：_save_segment_narrative 据此落 start_time/end_time，
        # 缺了会写成 0——按时间排序、日摘要归并都会错位。
        "start_time": start_time,
        "end_time": end_time,
        "wake_reason": wake_reason,
        "duration_sec": round(duration),
        "tool_summary": deduped,
        "tool_counts": tool_counts,
        "end_reason": end_reason,
        "message_count": len(rows),
        # 有无助手发言（内容非空）：和 tool_counts 一起构成"零信息段"判据——
        # 纯框架注入段（视觉跟随帧等）两者皆无，叙事只会是空壳（1201 实证）。
        "assistant_speech": any(
            m["role"] == "assistant" and (m["content"] or "").strip() for m in rows
        ),
        "start_msg_id": rows[0]["id"] if rows else None,
        "end_msg_id": rows[-1]["id"] if rows else None,
    }

    return digest


_CODE_FENCE_RE = re.compile(r"^```[a-zA-Z0-9_-]*[ \t]*\n(.*?)\n?```\s*$", re.DOTALL)


def _strip_code_fence(text: str) -> str:
    """去掉模型惯手包上的 Markdown 代码围栏（```yaml … ```）。

    段叙事之后会原样进提示词（折叠旧唤醒时的复述）和向量索引——围栏是纯噪音。
    只剥"整体被一层围栏包住"的形态，正文里的围栏不动。
    """
    t = (text or "").strip()
    m = _CODE_FENCE_RE.match(t)
    return m.group(1).strip() if m else t


def _review_segment_llm(
    session_db: Any,
    session_id: str,
    segment_index: int,
) -> Optional[Dict[str, Any]]:
    """段回顾：一次模型调用同时产出「五节叙事」+「复述笔记」。

    合并口径（zhp 2026-12-11：跑的时候那几个 prompt 可以合并，包括抽象、
    整理）：输入是该段**全量**对话（超 8000 字走 map-reduce，分段天然成立），
    输出按 `===笔记===` 分隔——叙事落段折叠，笔记按 restater 同一口径分道
    入库（认知→长期层 / 经历→短期层，六维特征随笔记落 payload）。

    返回 {"narrative": str, "note": {kind,note,features}|None}；
    模型失败/没按格式产出 → None（调用方整段判失败，下轮重试）。
    """
    try:
        llm_call = _resolve_llm_call()
        if llm_call is None:
            return None

        rows = session_db._conn.execute(
            "SELECT role, content, tool_calls, timestamp "
            "FROM messages WHERE session_id=? AND segment_index=? ORDER BY timestamp",
            (session_id, segment_index),
        ).fetchall()

        messages = [dict(row) for row in rows]
        for m in messages:
            if m.get("tool_calls"):
                try:
                    m["tool_calls"] = json.loads(m["tool_calls"])
                except Exception:
                    m["tool_calls"] = []

        conversation = _build_segment_conversation_text(messages)
        if not conversation:
            return None

        # 全文压缩：长段分块 map-reduce（每块小结经串行闸），不截断。
        # 后台回顾线程里跑，不挡任何路径：段叙事要写上千字，30s 对长段必超时
        # （2026-11-26 实测：一段 151 条消息的叙事要 77s 才回）。
        single_prompt = _segment_review_prompt()
        reduce_prompt = _segment_review_reduce_prompt()
        raw = _summarize_full_conversation(
            conversation,
            llm_call,
            single_prompt_builder=lambda m: single_prompt + "\n\n对话记录：\n" + m,
            reduce_prompt_builder=lambda m: reduce_prompt + "\n\n各块小结：\n" + m,
            timeout=_SEGMENT_NARRATIVE_LLM_TIMEOUT_S,
        )
        if not raw:
            return None

        split = _split_review_output(raw)
        if split is None:
            # 缺 ===笔记=== 分隔行：模型没按协议产出。不猜、不把笔记说明当叙事
            # 落库（"不要写垃圾进去"）——整段判失败，下一轮重试。
            logger.warning(
                "Segment review rejected (missing ===笔记=== separator): %s[%d]",
                session_id[:20], segment_index,
            )
            return None
        narrative, note_part = split

        note: Optional[Dict[str, Any]] = None
        if note_part:
            from domain.memory.memory.recall.unified.restater import _parse_reply

            kind, note_text, feats = _parse_reply(note_part)
            if note_text:
                note = {"kind": kind, "note": note_text, "features": feats}
        return {"narrative": narrative, "note": note}

    except Exception as e:
        logger.warning("LLM segment review failed for %s[%d]: %s", session_id[:20], segment_index, e)
        return None


def _save_segment_narrative(
    db: sqlite.Connection,
    session_id: str,
    segment_index: int,
    narrative: str,
    digest_data: Dict[str, Any],
    fallback: bool = False,
) -> None:
    """保存段叙事到 memory_layers 表。"""
    period = f"{session_id}#{segment_index}"
    start_time = digest_data.get("start_time", 0) or 0
    end_time = digest_data.get("end_time", 0) or 0
    tool_summary_json = json.dumps(digest_data.get("tool_counts", {}))

    db.execute(
        "INSERT OR REPLACE INTO memory_layers "
        "(layer, period, digest, llm_summary, tool_summary, start_time, end_time, parent_ids, created_at, fallback) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "segment",
            period,
            narrative,
            narrative,
            tool_summary_json,
            start_time,
            end_time,
            json.dumps([session_id]),
            time.time(),
            1 if fallback else 0,
        ),
    )
    db.commit()


def _generate_all_segment_narratives(
    session_db: Any,
    session_id: str,
    db: sqlite.Connection,
    *,
    stats: Optional[Dict[str, Any]] = None,
) -> int:
    """为 session 的所有未写段做回顾（叙事 + 笔记一次产出）。返回生成数。

    失败口径（2026-12-11）：模型没写出叙事 / 没按 ===笔记=== 协议产出 → 这一段
    不落任何东西（zhp：失败可以不写入，不要写垃圾进去），计入失败数（写进
    调用方给的 stats["failed"]）——上层 review_session 据此不记水位、下轮重试；
    已成功的段下轮自动跳过。返回值保持「生成数」，旧调用方无需改。
    """
    if not _should_generate_segment(session_db, session_id):
        return 0

    try:
        segment_count = session_db.get_segment_count(session_id)
    except Exception:
        return 0

    generated = 0
    failed = 0
    for seg_idx in range(segment_count):
        period = f"{session_id}#{seg_idx}"
        existing = db.execute(
            "SELECT 1 FROM memory_layers WHERE layer='segment' AND period=?",
            (period,),
        ).fetchone()
        if existing:
            continue

        digest_data = _generate_segment_digest(session_db, session_id, seg_idx)
        if not digest_data:
            continue

        # 零信息段不产叙事：无工具动作且助手没说过话（纯框架注入段，如视觉跟随帧）——
        # 这种段存进去的只有空骨架，注入回上下文是纯噪音（1201 感知信号会话 25 条空壳实证）。
        if not digest_data.get("tool_counts") and not digest_data.get("assistant_speech"):
            continue

        review = _review_segment_llm(session_db, session_id, seg_idx)
        narrative = (review or {}).get("narrative") or ""
        if not narrative:
            logger.warning("Segment narrative skipped (LLM failed): %s[%d]",
                           session_id[:20], seg_idx)
            failed += 1
            continue

        _save_segment_narrative(db, session_id, seg_idx, narrative, digest_data)
        generated += 1
        logger.info("Segment narrative generated: %s[%d]", session_id[:20], seg_idx)

        note = review.get("note")
        if note:
            try:
                from domain.memory.memory.recall.unified.restater import save_restatement

                saved = save_restatement(note.get("kind") or "experience",
                                         note.get("note") or "",
                                         note.get("features"))
                if saved:
                    logger.info("Segment note saved: %s[%d] kind=%s chunk=%s",
                                session_id[:20], seg_idx, saved.get("kind"), saved.get("chunk_id"))
            except Exception as e:
                # 笔记只是加料：写不进去不挡叙事（段叙事已落），但要说出来。
                logger.warning("Segment note save failed: %s[%d]: %s",
                               session_id[:20], seg_idx, e)

    if stats is not None:
        stats["generated"] = int(stats.get("generated") or 0) + generated
        stats["failed"] = int(stats.get("failed") or 0) + failed
    return generated


def load_segment_narrative(session_id: str, segment_index: int) -> Optional[str]:
    """从 DB 加载段叙事。只读——读路径永不调 LLM（折叠原料降级链见 experience/renderer）。"""
    db = _get_db()
    try:
        period = f"{session_id}#{segment_index}"
        row = db.execute(
            "SELECT llm_summary FROM memory_layers WHERE layer='segment' AND period=?",
            (period,),
        ).fetchone()
        return row["llm_summary"] if row and row["llm_summary"] else None
    finally:
        db.close()


def update_entity_index_from_narrative(narrative: str) -> None:
    """从叙事中提取实体并同步进 entity_index。

    P1 T017 修复(recon 确认的两个 bug):
      1. 旧代码 import `add_entity`(entity_index 不存在该函数) → ImportError
         被外层 try/except 吞 → 整个函数静默 no-op。
      2. 旧代码把 entity 当 dict 调 .get("name"), 但 extract_entities_from_context
         返回 list[str] → AttributeError(双重 bug)。

    本重写按 spec Clarifications Q1 + design doc §1 "4 源自动实体":
    extract 后返回字符串列表,每个 name 经 sync_entity_from_source 写入。
    失败容忍(单个实体出错不影响其它),但仍会在控制台暴露。
    """
    try:
        from domain.memory.memory.consciousness.entity_index import (
            extract_entities_from_context,
            sync_entity_from_source,
        )
    except ImportError as ie:
        logger.warning("entity_index import failed (cannot sync narrative entities): %s", ie)
        return

    entities: list[str] = extract_entities_from_context(narrative)
    if not entities:
        return

    summary_preview = narrative.strip().replace("\n", " ")[:200]
    for entity_name in entities:
        if not entity_name or not entity_name.strip():
            continue
        try:
            # 与 contacts/store.create_contact 的调用方式一致:position name, kw 其他。
            # 来源 narrative 不会强加 entity_type(模型可在后续 memory_hygiene
            # 周期里给它准确类型);sync 是 create-or-update 幂等。
            sync_entity_from_source(
                entity_name.strip(),
                entity_type="concept",
                summary=summary_preview,
            )
        except Exception as per_entity_err:
            # 窄 try/except:一个实体的失败不应阻塞其它实体,
            # 但要可见(避免回归"完全静默")。
            logger.debug(
                "sync_entity_from_source failed for %r: %s",
                entity_name, per_entity_err,
            )


# ---- 全文压缩基建（2026-11-30 zhp 拍板「理论上应该整个 session 全文压缩」）----
# 旧 [:4000] 截头、后改 9000 保尾，都仍是截断：12:01 会话 21 处「发文件」在中段，
# 保尾版照样看不见 → 下一场不知道发过就重发。正解是分块全文压缩（map-reduce）：
# 素材按行切块、各写小结、最后合并成最终摘要——任何位置的动作都会被某块看到。
# 小结的出口是串行的（_resolve_llm_call 的闸，2026-12-11 zhp：巩固内部串行，
# 不与对话串行）：这里只留 1 个投递线程，省得其余线程空等在闸上。

_SUMMARY_CHUNK_CHARS = 8000
_SUMMARY_CHUNK_TIMEOUT_S = 60.0
_SUMMARY_MAP_WORKERS = 1
_SUMMARY_MAX_CHUNKS = 24  # 熔断上限 ≈19 万字素材，正常会话远达不到；防失控会话烧穿端点

_SUMMARY_MAP_PROMPT = """以下是同一场对话按时间顺序的一个切片。用 2-4 句中文概括这一段发生了什么。

要求：
- 对外交付必须点名：给谁发了什么消息/文件
- 完成的待办、关键决定、写下的认知各半句带过
- 忽略例行动作（读手册、查状态、获取时间）
- 只输出概括，不要前缀

对话切片：
{chunk}
""".strip()

_FOLD_REDUCE_PROMPT = """你是数字生命的记忆总结助手。下面是同一段经历切成若干块后，每块的小结（按时间顺序）。
请把它们合并成一段最终记忆摘要。

要求：
- 2-6句话，覆盖全程：发生了什么、做了什么决定、有什么成果或遗留
- 对外交付必须逐条写清：给谁发了什么消息/文件
- 重复的活动合并成一句，不要逐块复述
- 忽略例行性的感知类动作（如查看状态、获取时间等）
- 使用中文
- 只输出摘要，不要前缀

各块小结：
{chunks}
""".strip()

_SEGMENT_REVIEW_REDUCE_TASK = """你在为一段经历写总结，写给下一段的自己（"我"恒指我自己）。下面是这段经历切成若干块后，每块的小结（按时间顺序），请合并成最终版。

人称纪律：写他人必须用具体称呼（名字/备注；声纹未识别写"说话人"并带时间），不写裸"他/她"。

**先写五节叙事**（markdown 标题+条目，第一人称）：

## 别人说了什么
各块里他人请求/承诺/点名/有信息量观点的原话要点，逐条（每条带具体称呼）。

## 干了什么
主线与关键结论。数字、版本、路径、文件名、ID 原样保留。

## 踩坑与修复
错了什么、怎么修的。没有就写"无"。

## 重要新事实
值得沉淀的方法/口径/规律。没有就写"无"。

## 没做完
全部未完成项，每条写清触发条件——谁点名、几号做、等什么。

写每一句前自问："下一段的我会因为这句话而做得更好吗？"会就写，不会就不写。

**再写笔记**：叙事之后，单独一行 `===笔记===`，下面按下面的分类与输出协议，从各块小结里提炼值得留下的笔记（没有就写"不需要记"）。{note_instructions}
"""


def _segment_review_reduce_prompt() -> str:
    from domain.memory.memory.recall.unified.restater import NOTE_INSTRUCTIONS

    return _SEGMENT_REVIEW_REDUCE_TASK.format(note_instructions=NOTE_INSTRUCTIONS.strip())


# 兼容名（旧实验脚本引用过 _SEGMENT_REDUCE_PROMPT）：内容已是合并版。
_SEGMENT_REDUCE_PROMPT = _SEGMENT_REVIEW_REDUCE_TASK


def _split_conversation_chunks(text: str, size: int = _SUMMARY_CHUNK_CHARS) -> List[str]:
    """把对话文本按行边界切块——全文压缩第一步，任何一行都不丢、不破单条记录。"""
    if len(text) <= size:
        return [text]
    chunks: List[str] = []
    buf: List[str] = []
    buf_len = 0
    for line in text.split("\n"):
        if buf and buf_len + len(line) + 1 > size:
            chunks.append("\n".join(buf))
            buf, buf_len = [], 0
        buf.append(line)
        buf_len += len(line) + 1
    if buf:
        chunks.append("\n".join(buf))
    return chunks


def _summarize_full_conversation(
    conversation: str,
    llm_call: Callable[..., Any],
    *,
    single_prompt_builder: Callable[[str], str],
    reduce_prompt_builder: Callable[[str], str],
    timeout: float = _SUMMARY_CHUNK_TIMEOUT_S,
) -> Optional[str]:
    """全文压缩：素材不超一块 → 单趟直出（与旧行为等价）；超了 → 按块小结、
    再合并成最终摘要。截断不再发生。

    模型没写出来就是没有（zhp 2026-12-11：失败可以不写入，不要拿别的东西顶上）：
    单趟失败、或任一块小结失败 → 返回 None，由调用方决定不落库（此前会拿该块
    首尾原文顶上，摘要里混进「（小结失败，原文首尾：…）」）。只有合并那一步
    失败时返回各块小结按序拼接——那全是模型写的内容，只是没再压一遍。
    """
    chunks = _split_conversation_chunks(conversation)

    map_chunks = chunks
    head_n = len(chunks)
    fuse_note: Optional[str] = None
    if len(chunks) > _SUMMARY_MAX_CHUNKS:
        # 成本熔断：极端长场只对首尾块小结，中段占位说明
        head_n = _SUMMARY_MAX_CHUNKS // 2
        tail_n = _SUMMARY_MAX_CHUNKS - head_n
        skipped = len(chunks) - head_n - tail_n
        map_chunks = chunks[:head_n] + chunks[-tail_n:]
        fuse_note = f"[段中]（中段 {skipped} 块因熔断省略）"

    if len(map_chunks) == 1:
        try:
            out = (llm_call(prompt=single_prompt_builder(map_chunks[0]), timeout=timeout) or "").strip()
            return out or None
        except Exception as e:
            logger.warning("single-pass summary failed: %s", e)
            return None

    def _map_one(chunk: str) -> Optional[str]:
        try:
            out = (llm_call(prompt=_SUMMARY_MAP_PROMPT.format(chunk=chunk), timeout=timeout) or "").strip()
            return out or None
        except Exception as e:
            logger.warning("summary chunk map failed: %s", e)
            return None

    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=_SUMMARY_MAP_WORKERS) as pool:
        briefs = list(pool.map(_map_one, map_chunks))

    if any(not brief for brief in briefs):
        # 有一块没写出小结，这份摘要就不成立：拿原文首尾顶上会混进半截原话，
        # 只丢那一块又会让摘要悄悄少一段。返回 None，调用方不落库。
        return None
    entries = [f"[段{idx}] {brief}" for idx, brief in enumerate(briefs, 1)]
    if fuse_note:
        entries.insert(head_n, fuse_note)
    merged = "\n".join(entries)

    try:
        out = (llm_call(prompt=reduce_prompt_builder(merged), timeout=timeout) or "").strip()
        if out:
            return out
    except Exception as e:
        logger.warning("summary reduce failed: %s", e)

    return merged  # 合并也失败 → 段小结拼接照样是可用摘要，不返回 None


_SLOT_SUMMARY_PROMPT = """你是一个数字生命的记忆总结助手。下面是「{date} {slot_label}」这个时段内若干段活动的小结（按时间顺序）。
请把它们合并成一段时段记忆。

要求：
- 3-6句话：这个时段做了什么、推进了什么、对外交付了什么
- 对外交付逐条写清：给谁发了什么消息/文件（出现 [发消息]/[发文件] 行就一定要写）
- 重复的活动合并成一句，不要逐段复述
- 忽略例行性的感知类动作（如查看状态、获取时间等）
- 使用中文
- 只输出摘要，不要前缀

各段小结：
{conversation}
""".strip()

_DAY_SUMMARY_PROMPT = """你是一个数字生命的记忆总结助手。下面是 {date} 这一天各时段的记忆小结（按时间顺序）。
请把它们合并成一段当天总结。

要求：
- 4-8句话：这一天的主线、完成的事、对外交付、留下的线头
- 按时段顺序自然衔接，不要逐段复述
- 使用中文
- 只输出摘要，不要前缀

各时段小结：
{conversation}
""".strip()


def _brief_tool_args(name: str, args: dict) -> str:
    """把一个工具调用的参数压成一行可读摘要（白名单外的通用渲染）。

    摘要管线是给 LLM 看的「他干了什么」素材：白名单只认旧熟人工具，
    新工具/自注册工具（发文件、todo、register_tool……）此前只渲染光杆
    [工具名]，发送了什么、完成了什么都看不见——12:01 会话 6 连发进不了
    摘要的帮凶之一。通用规则：挑短而信息量大的键值对拼一行。
    """
    if not isinstance(args, dict) or not args:
        return ""
    skip = {"code", "command", "content", "text"}  # 大字段/已有专属行，不进通用摘要
    pieces: List[str] = []
    for k, v in args.items():
        if k in skip or v is None:
            continue
        s = str(v).replace("\n", " ").strip()
        if not s or len(s) > 120:  # 长值多半是载荷正文，跳过
            continue
        pieces.append(f"{k}={s}")
        if len(pieces) >= 3:
            break
    out = " ".join(pieces)
    return out[:100]


def _build_conversation_text(rows: list, session_id: str) -> str:
    """把 session messages 构建成 LLM 可读的对话文本。"""
    parts = []
    for m in rows:
        if m["role"] == "system":
            continue  # skip persona/lifecycle prompt — not conversation content
        role = "用户" if m["role"] == "user" else "数字生命"
        content = (m["content"] or "").strip()
        if not content:
            # tool_calls 摘要
            try:
                calls = json.loads(m["tool_calls"] or "[]")
                lines = []
                for call in calls:
                    fn = call.get("function", {})
                    name = fn.get("name", "")
                    args_str = fn.get("arguments", "{}")
                    try:
                        args = json.loads(args_str)
                    except Exception:
                        args = {}
                    if name == "send_message":
                        lines.append(f"[发消息]: {args.get('text', '')[:80]}")
                    elif name == "write_diary":
                        lines.append(f"[写日记]: {args.get('text', '')[:80]}")
                    elif name == "record_thought":
                        lines.append(f"[思绪]: {args.get('text', '')[:80]}")
                    elif name == "update_scratchpad":
                        lines.append(f"[更新笔记]")
                    elif name == "terminal":
                        lines.append(f"[命令]: {args.get('command', '')[:80]}")
                    elif name == "execute_code":
                        lines.append(f"[执行代码]: {args.get('code', '')[:80]}")
                    else:
                        # 白名单外的工具（todo/自注册工具/register_tool……）也要带关键参数：
                        # 光杆 [工具名] 让摘要看不见「发了什么文件、完成了哪个待办」
                        brief = _brief_tool_args(name, args)
                        lines.append(f"[{name}]: {brief}" if brief else f"[{name}]")
                if lines:
                    content = " | ".join(lines)
            except Exception:
                pass
        if content:
            ts = datetime.fromtimestamp(m["timestamp"], tz=timezone.utc).astimezone().strftime("%H:%M")
            # Cap user messages at 120 chars — long ref_context blobs are noise for summaries
            if m["role"] == "user":
                content = content[:120]
            elif m["role"] == "assistant":
                content = content[:200]  # 长篇自述压到 200，保住动作密度
            parts.append(f"[{ts}] {role}: {content}")
    return "\n".join(parts)


_SEGMENT_NARRATIVE_RETENTION_HOURS = 168  # 7天


def _spawn_instance_thread(target: Callable[..., Any], args: tuple) -> threading.Thread:
    """起后台线程，并把**派发时刻的实例身份**带进线程。

    threading.Thread 不继承 ContextVar：线程内的路径解析会回落到进程级 env
    （= 最后被唤醒的那个实例），与派发者未必是同一个实例。显式捕获、线程内
    显式复位两套实例上下文（infrastructure 实例 id + lifecycle 事件通道）。
    """
    from infrastructure.config import (
        get_app_instance_id,
        reset_current_instance_id,
        set_current_instance_id,
    )

    instance_id = get_app_instance_id()

    def _run() -> None:
        cfg_token = set_current_instance_id(instance_id)
        evt_token = None
        try:
            from domain.lifecycle.events import set_instance_context

            evt_token = set_instance_context(instance_id)
        except Exception:
            evt_token = None
        try:
            target(*args)
        finally:
            if evt_token is not None:
                try:
                    from domain.lifecycle.events import reset_instance_context

                    reset_instance_context(evt_token)
                except Exception:
                    pass
            reset_current_instance_id(cfg_token)

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    return t


# ──────────────────── Slot 时段层（L2）────────────────────
# 设计（2026-11-30 zhp 拍板 v6）：L1 个体折叠攒多了，静默吸收进 L2 时段行。
# 时段=深夜/上午/中午/下午/晚上五桶（与人类认知对齐，桶定义单一来源在 renderer）；
# 同一时段永远只有一行：滚动合并→终版原地覆盖；空档不产行。
# 合并原料=折叠小结（不是原文），每次全量重合并（不增量拼接，避免误差复利）。

from domain.memory.memory.experience.renderer import (  # noqa: E402
    T1_MAX_ITEMS,
    slot_of_hour,
    slot_period,
)

_SLOT_MERGE_MIN_INTERVAL_S = 180   # 去抖：同一时段两次合并至少隔 3 分钟
_SLOT_LOOKBACK_HOURS = 48          # 扫描窗口：覆盖跨天未终版的时段


def _load_slot_folds(db: sqlite.Connection, now_dt: datetime) -> List[Any]:
    """取最近 48h 的段折叠行（layer='segment'），按归属时段的锚点时间升序。"""
    cutoff = now_dt.timestamp() - _SLOT_LOOKBACK_HOURS * 3600
    try:
        return db.execute(
            "SELECT period, digest, llm_summary, start_time, end_time, created_at "
            "FROM memory_layers WHERE layer='segment' "
            "AND COALESCE(NULLIF(end_time,0), created_at) >= ? "
            "ORDER BY COALESCE(NULLIF(end_time,0), created_at)",
            (cutoff,),
        ).fetchall()
    except Exception as e:
        logger.warning("slot fold scan failed: %s", e)
        return []


def _fold_slot_period(row: Any) -> Optional[str]:
    """折叠行归属的时段 period（f"{date}#{slot}"，本地时间）。"""
    ts = row["end_time"] or row["created_at"]
    if not ts:
        return None
    local = datetime.fromtimestamp(ts)
    slot = slot_of_hour(local.hour)
    if not slot:
        return None
    return slot_period(local.strftime("%Y-%m-%d"), slot[0])


def _slot_fold_text(row: Any) -> str:
    """单个折叠的合并原料：优先叙事小结，退骨架 digest。"""
    body = (row["llm_summary"] or row["digest"] or "").strip()
    ts = row["end_time"] or row["created_at"]
    label = datetime.fromtimestamp(ts).strftime("%H:%M") if ts else "??"
    return f"[{label}段] {body[:600]}"


def _merge_slot(
    db: sqlite.Connection,
    period: str,
    folds: List[Any],
    llm_call: Callable[..., Any],
) -> bool:
    """全量重合并一个时段行（滚动与终版共用）：原料=该时段**全部**折叠。

    INSERT OR REPLACE 原地覆盖同一行；parent_ids 记录本次已吸收的折叠键
    （供「未吸收>6」触发判定）；created_at 每次覆盖即刷新，兼作去抖时钟。
    """
    material = "\n".join(_slot_fold_text(f) for f in folds).strip()
    if not material:
        return False

    date_str, slot_label = period.split("#", 1)
    summary = _summarize_full_conversation(
        material,
        llm_call,
        single_prompt_builder=lambda m: _SLOT_SUMMARY_PROMPT.format(
            date=date_str, slot_label=slot_label, conversation=m
        ),
        reduce_prompt_builder=lambda m: _FOLD_REDUCE_PROMPT.format(chunks=m),
        timeout=60.0,
    )
    if not summary:
        # 模型没写出时段摘要 → 不产行（zhp 2026-12-11：失败可以不写入）。此前会写
        # 一行没有摘要的空壳，并把这些折叠标成「已吸收」——它们的细节从此不再进
        # 任何一层。现在折叠保持未吸收，下次收权自然重试。
        logger.warning("Slot digest %s skipped (LLM failed): %d folds stay unabsorbed",
                       period, len(folds))
        return False
    topics = _extract_topics(material)
    digest_text = f"{date_str} {slot_label}: " + (", ".join(topics[:3]) or f"{len(folds)}段活动")

    fold_keys = [f["period"] for f in folds]
    start_ts = min(f["start_time"] or f["created_at"] or 0 for f in folds)
    end_ts = max(f["end_time"] or f["created_at"] or 0 for f in folds)
    db.execute(
        "INSERT OR REPLACE INTO memory_layers "
        "(layer, period, digest, llm_summary, tool_summary, start_time, end_time, parent_ids, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("slot", period, digest_text, summary, "{}",
         start_ts, end_ts, json.dumps(fold_keys), time.time()),
    )
    db.commit()

    # 子层（segment）chunks 在段叙事生成时先建；父层（slot）上一行刚建——
    # 先索引后链接，顺序不能反（旧 day 摘要就是先链接后索引，从未建成过一条）。
    _index_digest_to_vectors(summary or digest_text, "slot", period)
    _build_cross_layer_links("slot", period, "segment", fold_keys)
    logger.info("Slot digest %s: %d folds absorbed", period, len(folds))
    return True


def _update_slot_summaries(
    db: sqlite.Connection,
    now_dt: datetime,
    llm_call: Callable[..., Any],
) -> int:
    """滚动吸收入口：每次收权检查最近 48h 各时段的折叠，按需合并。

    - 当前时段（未终版）：未吸收折叠 > T1 注入上限才合并（去抖 3 分钟内不重跑）
    - 已过界时段：有未吸收折叠就立即终版合并（最后一班车，不看去抖）
    稀疏场景永远到不了阈值 → 零触发零成本，注入恒定 2-3k 字。
    """
    folds = _load_slot_folds(db, now_dt)
    if not folds:
        return 0

    cur_slot = slot_of_hour(now_dt.hour)
    current_period = slot_period(now_dt.strftime("%Y-%m-%d"), cur_slot[0]) if cur_slot else ""
    groups: Dict[str, List[Any]] = {}
    for f in folds:
        p = _fold_slot_period(f)
        if p:
            groups.setdefault(p, []).append(f)

    merged = 0
    for period in sorted(groups):
        group = groups[period]
        row = db.execute(
            "SELECT parent_ids, created_at FROM memory_layers WHERE layer='slot' AND period=?",
            (period,),
        ).fetchone()
        absorbed = set(json.loads(row["parent_ids"] or "[]")) if row else set()
        unabsorbed = [f for f in group if f["period"] not in absorbed]
        if not unabsorbed:
            continue
        if period == current_period:
            if len(unabsorbed) <= T1_MAX_ITEMS:
                continue  # 未到吸收线：折叠留在 T1 注入层，不烧 LLM
            if row and (time.time() - row["created_at"]) < _SLOT_MERGE_MIN_INTERVAL_S:
                continue  # 去抖：刚合并过，攒一批下次再吸
        if _merge_slot(db, period, group, llm_call):
            merged += 1
    return merged


def _consolidate_experience_worker(
    session_db: Any,
    session_id: str,
    db_path: str,
) -> Dict[str, Any]:
    """经历金字塔巩固。顺序固定 L1→L2→L3/L4→索引→链接。

    每层只吃下一层的产物（折叠不是原文）；任何一层失败只影响该层，
    不向上传染。2026-12-11 起由定时回顾（review_session）在回顾线程里
    就地调用（不再每醒一次另起线程）；返回值给上层判「这一段是否都写成了」：
      {"segments": 生成数, "failed": 失败段数}
    """
    stats: Dict[str, Any] = {"segments": 0, "failed": 0}
    try:
        llm_call = _resolve_llm_call()

        db = sqlite.connect(db_path)
        db.row_factory = sqlite.Row

        # L1：段折叠叙事（生成+向量索引+实体抽取，沿用既有管线）
        seg_stats: Dict[str, Any] = {"generated": 0, "failed": 0}
        _generate_all_segment_narratives(session_db, session_id, db, stats=seg_stats)
        generated = int(seg_stats.get("generated") or 0)
        failed = int(seg_stats.get("failed") or 0)
        stats["segments"] = generated
        stats["failed"] = failed
        if generated > 0:
            rows = db.execute(
                "SELECT llm_summary, period FROM memory_layers WHERE layer='segment' AND period LIKE ?",
                (f"{session_id}#%",),
            ).fetchall()
            for row in rows:
                if row["llm_summary"]:
                    # 段叙事必须进向量索引（P1 T015），period 作 chunk_hash。
                    try:
                        _index_digest_to_vectors(
                            row["llm_summary"], "segment", row["period"]
                        )
                    except Exception as idx_err:
                        logger.warning(
                            "Failed to index segment vector (session=%s period=%s): %s",
                            session_id[:20], row["period"], idx_err,
                        )
                    update_entity_index_from_narrative(row["llm_summary"])

        # L2：时段吸收（依赖 L1 折叠已落库，必须在其后）
        if llm_call is not None:
            try:
                _update_slot_summaries(db, _now_dt_hook(), llm_call)
            except Exception as e:
                logger.warning("Slot merge failed: %s", e)

        # L3/L4：日/周摘要（依赖 L2 时段行；日摘要无 LLM 也有骨架拼接兜底）
        now = _now_dt_hook()
        date_str = now.strftime("%Y-%m-%d")
        try:
            _generate_day_digest(db, date_str, llm_call)
        except Exception as e:
            logger.debug("Day digest skipped: %s", e)
        try:
            _maybe_generate_week_digest(db)
        except Exception as e:
            logger.debug("Week digest skipped: %s", e)

        # 索引日/周 + 跨层链接：先索引后链接（链接查 chunks 表，父 chunk 得先存在）
        try:
            for row in db.execute(
                "SELECT layer, period, digest FROM memory_layers "
                "WHERE layer IN ('day','week') ORDER BY created_at DESC LIMIT 2"
            ):
                _index_digest_to_vectors(row["digest"], row["layer"], row["period"])
        except Exception:
            pass
        try:
            drow = db.execute(
                "SELECT period, parent_ids FROM memory_layers WHERE layer='day' AND period=?",
                (date_str,),
            ).fetchone()
            if drow:
                _build_cross_layer_links(
                    "day", drow["period"], "slot", json.loads(drow["parent_ids"] or "[]")
                )
            wrow = db.execute(
                "SELECT period, parent_ids FROM memory_layers WHERE layer='week' "
                "ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
            if wrow:
                _build_cross_layer_links(
                    "week", wrow["period"], "day", json.loads(wrow["parent_ids"] or "[]")
                )
        except Exception:
            pass

        db.close()
        logger.info("Experience consolidation done for %s (%d segments, %d failed)",
                    session_id[:20], generated, failed)
    except Exception as e:
        # 顶层失败：这一轮没跑成（不等于段都失败），统计标失败交上层重试。
        stats["failed"] = max(1, int(stats.get("failed") or 0))
        logger.warning("Experience consolidation failed for %s: %s", session_id[:20], e)
    return stats


# session 级 LLM 摘要线已删（2026-11-30 v6）：session 是调度容器不是信息边界，
# 与时段摘要双份；近期经历由 experience/renderer 统一渲染（T0/T1/T1.5/T2/T3），
# 检索中间粒度由 slot 行承接。_llm_summary_worker/_session_summary_fallback/
# _index_llm_summary/dispatch_llm_summary/_SESSION_SUMMARY_PROMPT 一并退役。


# ──────────────────── Day Digest ────────────────────

def _generate_day_digest(
    db: sqlite.Connection,
    date_str: str,
    llm_call: Callable[..., Any] | None = None,
) -> Optional[str]:
    """合并当天各时段（slot）摘要成日摘要；无时段行时退回 session 行拼接。

    L3 只吃 L2（slot 行，llm_call 给到时单趟 LLM 合并）；slot 线上线前的
    历史日/稀疏无 slot 的日子退回按 start_time 捞 session 行纯拼接——
    不调 LLM，保底不空。
    """
    rows = db.execute(
        "SELECT * FROM memory_layers WHERE layer='slot' "
        "AND period LIKE ? ORDER BY start_time",
        (f"{date_str}#%",),
    ).fetchall()

    llm_summary: Optional[str] = None
    parents: List[str] = []

    if rows:
        # L2→L3：时段行合并
        parents = [r["period"] for r in rows]
        all_text = "\n".join((r["llm_summary"] or r["digest"] or "") for r in rows)
        key_topics = _extract_topics(all_text)
        day_digest = f"{date_str}: " + (", ".join(key_topics[:5]) or f"{len(rows)}个时段")

        if llm_call is not None:
            material = "\n".join(
                f"[{(r['period'] or '').split('#', 1)[-1]}] {r['llm_summary'] or r['digest']}"
                for r in rows if (r["llm_summary"] or r["digest"])
            )
            if material:
                llm_summary = _summarize_full_conversation(
                    material,
                    llm_call,
                    single_prompt_builder=lambda m: _DAY_SUMMARY_PROMPT.format(
                        date=date_str, conversation=m
                    ),
                    reduce_prompt_builder=lambda m: _FOLD_REDUCE_PROMPT.format(chunks=m),
                    timeout=60.0,
                )
                if not llm_summary:
                    # 模型没写出日摘要 → 不写也不覆盖（zhp 2026-12-11：失败可以不写入）：
                    # 此前会用一行只有关键词的空壳顶掉已有的摘要。下次收权重试。
                    logger.warning("Day digest skipped (LLM failed): %s", date_str)
                    return None
        start_ts = rows[0]["start_time"] or 0
        end_ts = rows[-1]["end_time"] or 0
    else:
        # 兜底：历史日 / 稀疏日——session 行拼接（历史行还留着旧 LLM 摘要可用）
        day_start_ts = 0
        day_end_ts = 0
        try:
            day_dt = datetime.strptime(date_str, "%Y-%m-%d")
            day_start_ts = day_dt.timestamp()
            day_end_ts = day_start_ts + 86400
        except Exception:
            pass
        if day_start_ts > 0:
            rows = db.execute(
                "SELECT * FROM memory_layers WHERE layer='session' "
                "AND start_time >= ? AND start_time < ? ORDER BY start_time",
                (day_start_ts, day_end_ts),
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT * FROM memory_layers WHERE layer='session' "
                "AND period LIKE ? ORDER BY start_time",
                (f"%{date_str[5:]}%",),  # 取 MM-DD 部分
            ).fetchall()
        if not rows:
            return None

        parents = [r["period"] for r in rows]
        all_text = " ".join(
            s for s in ((r["llm_summary"] or r["digest"] or "") for r in rows) if s
        )
        key_topics = _extract_topics(all_text)
        day_digest = f"{date_str}: " + (", ".join(key_topics[:5]) or f"{len(rows)}场活动")
        llm_summary = "\n".join(
            f"[{r['period']}] {r['llm_summary']}" for r in rows if r["llm_summary"]
        ) or None
        start_ts = rows[0]["start_time"] or 0
        end_ts = rows[-1]["end_time"] or 0

    db.execute(
        "INSERT OR REPLACE INTO memory_layers "
        "(layer, period, digest, llm_summary, tool_summary, start_time, end_time, parent_ids, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("day", date_str, day_digest, llm_summary, "{}",
         start_ts, end_ts, json.dumps(parents), time.time()),
    )
    db.commit()

    # 跨层链接移到调用方（先索引后链接）——旧版在这里建链接时父 chunk 还不存在，
    # 一条都没建成过
    return day_digest


def _extract_topics(text: str) -> List[str]:
    """从 digest 文本中提取高频有意义的关键词。"""
    return extract_topics(text)


# ──────────────────── Week Digest ────────────────────

def _maybe_generate_week_digest(db: sqlite.Connection) -> Optional[str]:
    """如果距上次周摘要 >= 7 天且日摘要 >= 7，生成周摘要。"""
    # 检查上次周摘要
    last_week = db.execute(
        "SELECT * FROM memory_layers WHERE layer='week' ORDER BY start_time DESC LIMIT 1"
    ).fetchone()

    # 获取最近7天的日摘要
    recent_days = db.execute(
        "SELECT * FROM memory_layers WHERE layer='day' "
        "ORDER BY start_time DESC LIMIT 7"
    ).fetchall()

    if len(recent_days) < 3:
        return None  # 日摘要太少，不值得生成周摘要

    # 检查是否需要生成（上次周摘要覆盖的日摘要不在最近7天中）
    if last_week:
        parent_ids = json.loads(last_week["parent_ids"] or "[]")
        # 如果最近7天都已经被上次周摘要覆盖了，就不需要重新生成
        covered = set(parent_ids)
        recent_day_ids = [r["period"] for r in recent_days]
        if all(d in covered for d in recent_day_ids):
            return None

    # 优先用 llm_summary（日摘要合并稿），fallback 到 digest。
    # 行是 sqlite3.Row：按下标取（2026-11-26 修复：此前对 Row 调 .get → AttributeError
    # 被外层吞掉，周摘要从未生成）。
    def _summary(r: Any) -> str:
        return (r["llm_summary"] if "llm_summary" in r.keys() and r["llm_summary"] else "") or r["digest"] or ""

    all_summaries = [s for s in (_summary(r) for r in recent_days) if s]
    all_text = "\n".join(all_summaries)

    topics = _extract_topics(all_text)

    if not topics:
        return None

    # 提取日期范围
    dates = [r["period"] for r in recent_days]
    week_label = f"{dates[-1]}~{dates[0]}"  # 最早~最近

    week_digest = f"本周主线: {', '.join(topics[:5])}"

    # 周数：period 带上 ISO 年份，否则"W45"逐年互相覆盖（UNIQUE(layer, period)）
    earliest = recent_days[-1]
    iso = datetime.fromtimestamp(earliest["start_time"] or earliest["created_at"] or time.time()).isocalendar()
    period = f"{iso[0]}-W{iso[1]:02d}"

    # 周级 llm_summary = 所有日摘要的 llm_summary 拼接
    week_llm_summary = "\n".join(
        f"[{r['period']}] {_summary(r)}" for r in recent_days if _summary(r)
    )

    db.execute(
        "INSERT OR REPLACE INTO memory_layers "
        "(layer, period, digest, llm_summary, tool_summary, start_time, end_time, parent_ids, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "week",
            period,
            week_digest,
            week_llm_summary,
            "{}",
            recent_days[-1]["start_time"] if recent_days else 0,
            recent_days[0]["end_time"] if recent_days else 0,
            json.dumps(dates),
            time.time(),
        ),
    )
    db.commit()

    # 跨层链接移到调用方（先索引后链接——旧版在这里建时周 chunk 还不存在）
    logger.info("Generated week digest: %s", week_digest[:80])
    return week_digest


# ──────────────────── Cross-layer Links ────────────────────

def _build_cross_layer_links(
    parent_layer: str,
    parent_period: str,
    child_layer: str,
    child_periods: List[str],
) -> None:
    """建立父层 digest 与子层 digest 之间的联想链接（写 memory_vectors.db 的 associations）。

    chunks / associations 两张表只在 memory_vectors.db 里（2026-11-26 修复：此前拿
    memory_layers 的连接来查写，no such table → 从未写入过一条链接）。子层类型由
    调用方显式给出：日摘要的子层是 session、周摘要的子层是 day——不能再靠 period
    前缀猜（会话 id 形如 tx_message_… / l4_wake_…，猜法对不上）。
    """
    from domain.memory.memory.recall.vector import _get_db as _get_vec_db

    parent_hash = f"{parent_layer}:{parent_period}"
    now = time.time()
    db = _get_vec_db()
    try:
        parent_row = db.execute(
            "SELECT id FROM chunks WHERE chunk_hash=?", (parent_hash,)
        ).fetchone()
        if not parent_row:
            return

        parent_id = parent_row["id"]
        for child_period in child_periods:
            child_hash = f"{child_layer}:{child_period}"
            child_row = db.execute(
                "SELECT id FROM chunks WHERE chunk_hash=?", (child_hash,)
            ).fetchone()
            if not child_row:
                continue

            child_id = child_row["id"]
            a, b = min(parent_id, child_id), max(parent_id, child_id)
            db.execute(
                "INSERT OR REPLACE INTO associations (chunk_a, chunk_b, weight, last_activated) "
                "VALUES (?, ?, 3.0, ?)",
                (a, b, now),
            )
        db.commit()
    except Exception as e:
        logger.debug("cross-layer links skipped (%s:%s): %s", parent_layer, parent_period, e)
    finally:
        db.close()


# ──────────────────── Vector Index ────────────────────

def _index_digest_to_vectors(
    digest_text: str,
    layer: str,
    period: str,
) -> None:
    """将 digest 向量化并存入 memory_vectors.db。"""
    try:
        from domain.memory.memory.recall.vector import _embed_single, _get_db as _get_vec_db
        from domain.memory.memory.recall.vector import _embedding_to_blob
    except ImportError:
        return

    embedding = _embed_single(digest_text)

    import hashlib
    chunk_hash = f"{layer}:{period}"

    try:
        vec_db = _get_vec_db()
        # 文本先落库（词法路可召回），拿不到向量则留空待补嵌——写入不依赖嵌入接口。
        blob = _embedding_to_blob(embedding) if embedding else None
        # P1 T016:顺便写入 phase 字段(P1 不消费,但 schema 已就位 — 见 spec Clarifications Q1)。
        # 准入门槛: 骨架格式 digest (无 LLM 总结, 只是时间戳+工具列表) 不索引
        stripped_digest = digest_text.strip()
        is_skeleton = (
            (len(stripped_digest) < 150)
            and ("工具:" in stripped_digest or "结束:" in stripped_digest or stripped_digest.startswith("["))
        )
        if is_skeleton:
            return  # 骨架摘要无知识价值, 跳过索引

        # 所有 digest_* 都是 experience(经历摘要),按 data-model.md 相位映射表。
        # P3 T040: session_id + segment_index 填入(用于时序邻居连边 §4 三类连边②)。
        # segment 的 period 形如 "{session_id}#{seg_idx}";slot 的 period 形如
        # "{date}#{slot}";session/day 的 period 直接是 session_id/日期。
        seg_id = ""
        seg_idx = None
        if layer == "segment" and "#" in period:
            parts = period.split("#", 1)
            seg_id, rest = parts[0], parts[1]
            try:
                seg_idx = int(rest)
            except Exception:
                pass
        elif layer in ("session", "slot", "day", "week"):
            seg_id = period  # 完整 period 作为 session identifier
        vec_db.execute(
            "INSERT OR REPLACE INTO chunks "
            "(source, chunk_hash, text, embedding, file_mtime, created_at, phase, session_id, segment_index, provenance, cognition_state) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (f"digest_{layer}", chunk_hash, digest_text, blob, time.time(), time.time(),
             "experience", seg_id, seg_idx,
             f"digest_{layer}:{period}:{seg_idx or 0}", "active"),
        )
        vec_db.commit()
        vec_db.close()
    except Exception as e:
        # P1 SC-003: 不再静默 debug;向量索引失败也可能影响召回质量,用 warning 暴露。
        logger.warning("Failed to index digest vector (layer=%s period=%s): %s", layer, period, e)


# ──────────────────── Main Entry Point ────────────────────

def _drain_pending_embeddings() -> int:
    """会话收尾把欠账向量一次补清，返回本次补齐的条数。

    连续补到没有欠账为止（每批 32 条、一次请求，批数有上限）——欠费 / 离线攒下的
    账一次还清，不用等好几次会话收尾；接口仍不可用时首批即返回 0。
    """
    from domain.memory.memory.recall.vector import embed_pending_embeddings

    total = 0
    for _ in range(_EMBED_BACKFILL_MAX_BATCHES):
        done = embed_pending_embeddings(limit=32)
        total += done
        if done < 32:
            break
    return total


def record_session_digest(session_db: Any, session_id: str) -> Optional[Dict[str, Any]]:
    """收尾记账（无模型调用，毫秒级）：唤醒尾只调它。

    做四件事：session 骨架行 + 骨架向量索引 + 补欠账向量 + 旧摘要清理 +
    待办关联。认知裁判与经历金字塔（要调模型）不在这里——归定时回顾
    `review_session`（2026-12-11 zhp：回顾可以滞后，不必每醒一次重跑）。

    返回 digest_data（供调用方判断是否写成功；None=该 session 无可记内容）。
    """
    if not session_db:
        return None

    db = _get_db()
    digest_data = None
    digest_text = ""
    try:
        # 1. 生成 session digest（纯规则分析；认知裁判显式关掉）
        digest_data = _generate_session_digest(session_db, session_id, assess_cognition=False)
        if not digest_data:
            return None

        digest_text = _format_session_digest(digest_data)
        tool_summary_json = json.dumps(digest_data.get("tool_counts", {}))

        # 时间范围
        start_time = 0
        end_time = 0
        try:
            rows = session_db._conn.execute(
                "SELECT MIN(timestamp) as mn, MAX(timestamp) as mx FROM messages WHERE session_id=?",
                (session_id,),
            ).fetchone()
            start_time = rows["mn"] or 0
            end_time = rows["mx"] or 0
        except Exception:
            pass

        db.execute(
            "INSERT OR REPLACE INTO memory_layers "
            "(layer, period, digest, tool_summary, start_time, end_time, parent_ids, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("session", session_id, digest_text, tool_summary_json,
             start_time, end_time, "[]", time.time()),
        )
        db.commit()

        logger.info("Session digest recorded: %s → %s", session_id[:40], digest_data["narrative"][:60])

        # 2. 向量索引 session 骨架（skeleton 闸自会拦截纯统计行）
        _index_digest_to_vectors(digest_text, "session", session_id)

    except Exception as e:
        logger.error("Session digest record failed for %s: %s", session_id, e)
        return None
    finally:
        db.close()

    # （不调）索引当前 session 的对话消息（动态源）——产线调用点已关闭：
    #
    # 原话臂退役（zhp 2026-12-11「开始」，与 12-10 定下的时序一致）：
    # 产线调用点在此关闭。证据链：
    #   · L2 双臂 24h：复述臂 67.3% vs 原话臂 15.5%，逐题 13:0（复述碾压）
    #   · 老路 24h 实收 55 条，user 行 55 / assistant 行 0——它只搬浩普原话，
    #     小满自己的输出一条没进（assistant 中位 0 字：它靠 send_message 说话，
    #     不产生长 assistant 正文，<80 闸永远等不到它）
    #   · 停 user 行后（00:45 部署）漏斗账 written=4 但实插 0——四条候选全是
    #     12-10 15:40 前的老 assistant 行，hash 已存在；这条管道已零产出
    # 经历面由三路接管，不缺：digest_segment（段叙事）、
    # restate（小满自己的复述；12-11 晚起改由段回顾合并调用产出，见 _review_segment_llm）、
    # digest_slot/day/week（金字塔摘要）。
    # 函数本体保留：experiments/memory-lab/eval_l2_retention.py 的"现状臂"
    # 复现要用它（对照实验的可追溯性），但产线不再调用。
    # 若要恢复：把下面这行取消注释即可（漏斗账 drop_user_signal 会立刻可见）。
    # try:
    #     index_conversations(session_db, max_age_hours=24.0)
    # except Exception as e:
    #     logger.debug("Conversation indexing skipped: %s", e)

    # 3. 补欠账向量：嵌入接口此前不可用时落库的切片（写入耐久），接口恢复了就补上
    try:
        backfilled = _drain_pending_embeddings()
        if backfilled:
            logger.info("Embedding backfill at session end: %d chunks", backfilled)
    except Exception as e:
        logger.debug("pending embedding backfill skipped: %s", e)

    # 4. 定期清理旧数据（每10次session清理一次）。
    try:
        if hash(session_id) % 10 == 0:
            cleanup_db = _get_db()
            try:
                stats = _cleanup_old_digests(cleanup_db)
            finally:
                cleanup_db.close()
            if any(v > 0 for v in stats.values()):
                logger.info("Session-end digest cleanup: %s", stats)
    except Exception as e:
        logger.warning("Digest cleanup failed: %s", e)

    # 5. 关联到活跃任务
    try:
        _resolve_on_session_end()(session_id, digest_text)
    except Exception:
        pass

    return digest_data


def _load_review_watermark(db: sqlite.Connection, session_id: str) -> Optional[float]:
    row = db.execute(
        "SELECT ended_at FROM consolidation_review WHERE session_id=?",
        (session_id,),
    ).fetchone()
    return float(row["ended_at"]) if row else None


def _save_review_watermark(db: sqlite.Connection, session_id: str, ended_at: float) -> None:
    db.execute(
        "INSERT OR REPLACE INTO consolidation_review (session_id, ended_at, reviewed_at) "
        "VALUES (?, ?, ?)",
        (session_id, float(ended_at), time.time()),
    )
    db.commit()


def _ensure_review_floor() -> float:
    """回顾起始线：只回顾「起始线之后结束」的 session。单位=epoch 秒。

    取值顺序：环境变量 MEMORY_REVIEW_FLOOR_TS（显式指定，用来按需回补历史）
    → 库里记下的第一次启动时刻 → 没有 就记下现在。

    为什么要有这条线（2026-12-11 上线前算的账）：老管线每醒一次跑一遍，升级到
    这版的机器上两天里积着 76 个没写成叙事的旧段、合计 67 万字——没有这条线，
    第一次启动就会把它们全部当「待回顾」回放一遍（每轮 6 个 session、连跑 4
    小时、几十万 token），而这些都是旧管线管过的。旧账不默认补；要补，把
    MEMORY_REVIEW_FLOOR_TS 设成更早的时刻重启即可。
    """
    env_floor = os.getenv("MEMORY_REVIEW_FLOOR_TS")
    if env_floor:
        try:
            return float(env_floor)
        except (TypeError, ValueError):
            logger.warning("MEMORY_REVIEW_FLOOR_TS 不是数字，忽略：%r", env_floor)
    db = _get_db()
    try:
        row = db.execute(
            "SELECT value FROM consolidation_review_meta WHERE key='floor'"
        ).fetchone()
        if row:
            return float(row["value"])
        floor = time.time()
        db.execute(
            "INSERT OR REPLACE INTO consolidation_review_meta (key, value) VALUES ('floor', ?)",
            (floor,),
        )
        db.commit()
        logger.info("Review floor set at %.0f (sessions ended before it are not replayed)", floor)
        return floor
    finally:
        db.close()


def review_session(session_db: Any, session_id: str, *, ended_at: float) -> bool:
    """回顾一个已安静的 session：认知裁判 + 经历金字塔（段回顾含复述笔记）。

    返回 True=这一段全部写成并记下水位（后续扫描不再碰它）；
    False=有段失败/整轮失败 → 不记水位，下一轮扫描重试（已写成的段会跳过）。
    """
    if not session_db:
        return False

    # 先经 _get_db() 建表（memory_layers / consolidation_review）——worker 直接
    # sqlite.connect(db_path)，新实例首次回顾时表可能还不存在。
    try:
        _get_db().close()
    except Exception as e:
        logger.warning("Review schema probe failed: %s", e)

    # 认知裁判（模型调用，30s 封顶；失败不挡金字塔）
    try:
        rows = session_db._conn.execute(
            "SELECT role, content, tool_calls, timestamp "
            "FROM messages WHERE session_id=? ORDER BY timestamp",
            (session_id,),
        ).fetchall()
        if rows:
            _assess_session_cognition(rows, session_id)
    except Exception as e:
        logger.warning("Review cognition assess failed for %s: %s", session_id[:20], e)

    stats = _consolidate_experience_worker(session_db, session_id, str(_get_db_path()))
    failed = int(stats.get("failed") or 0)
    segments = int(stats.get("segments") or 0)

    if failed:
        logger.warning("Review incomplete for %s: %d segments failed — will retry next sweep",
                       session_id[:20], failed)
        return False

    db = _get_db()
    try:
        _save_review_watermark(db, session_id, ended_at)
    except Exception as e:
        logger.warning("Review watermark save failed for %s: %s", session_id[:20], e)
        return False
    finally:
        db.close()

    logger.info("Review done for %s (%d new segments, watermark ended_at=%.0f)",
                session_id[:20], segments, ended_at)
    return True


def _settled_sessions(now_ts: float) -> List[Dict[str, Any]]:
    """候选 session：已结束、安静超过 QUIET、在 LOOKBACK 内、水位未覆盖。

    只读 sessions 表（每实例自己的 state.db）。ended_at 前进 = 会话续接后
    又收尾 → 自动重新进入候选（过去写成的段由 L1 的 existing 检查跳过）。
    窗口下界取「LOOKBACK」与「回顾起始线」里更晚的那个：冷启动不回补历史。
    """
    from infrastructure.ai.session_db import SessionDB

    quiet_before = now_ts - _env_float("MEMORY_REVIEW_QUIET_S", MEMORY_REVIEW_QUIET_S)
    lookback_after = now_ts - _env_float("MEMORY_REVIEW_LOOKBACK_H", MEMORY_REVIEW_LOOKBACK_H) * 3600
    floor = _ensure_review_floor()
    window_start = max(lookback_after, floor)
    limit = _env_int("MEMORY_REVIEW_MAX_PER_SWEEP", MEMORY_REVIEW_MAX_PER_SWEEP)

    db = _get_db()
    try:
        watermarks = {
            r["session_id"]: float(r["ended_at"] or 0)
            for r in db.execute("SELECT session_id, ended_at FROM consolidation_review")
        }
    finally:
        db.close()

    sdb = SessionDB()
    try:
        rows = sdb._conn.execute(
            "SELECT id, ended_at FROM sessions "
            "WHERE ended_at IS NOT NULL AND ended_at <= ? AND ended_at >= ? "
            "ORDER BY ended_at",
            (quiet_before, window_start),
        ).fetchall()
    finally:
        try:
            sdb._conn.close()
        except Exception:
            pass

    out: List[Dict[str, Any]] = []
    for r in rows:
        sid = str(r["id"])
        ended = float(r["ended_at"] or 0)
        if watermarks.get(sid, 0.0) >= ended:
            continue
        out.append({"session_id": sid, "ended_at": ended})
        if len(out) >= limit:
            break
    return out


def review_settled_sessions(*, now_ts: Optional[float] = None) -> int:
    """定时回顾一轮：扫「已安静」的 session，逐個 review（串行、单飞）。

    单飞（_REVIEW_RUNNING）：上一轮没跑完，这一拍直接返回 0。
    对话不经这里，模型出口仍走 _LLM_CALL_GATE（巩固内部串行、不与对话串行）。
    返回本轮处理（尝试回顾）的 session 数。
    """
    if not _REVIEW_RUNNING.acquire(blocking=False):
        logger.info("Review sweep skipped: previous sweep still running")
        return 0
    try:
        now = float(now_ts if now_ts is not None else time.time())
        candidates = _settled_sessions(now)
        # 每轮都留一行：0 候选也要看得出 daemon 活着、扫描在跑
        logger.info("Review sweep: %d settled session(s) to review", len(candidates))
        if not candidates:
            return 0

        from infrastructure.ai.session_db import SessionDB

        reviewed = 0
        for cand in candidates:
            sid = cand["session_id"]
            sdb = None
            try:
                sdb = SessionDB()
                _mark_review_in_progress(sid)
                review_session(sdb, sid, ended_at=cand["ended_at"])
                reviewed += 1
            except Exception as e:
                logger.warning("Review failed for %s: %s", sid[:20], e)
            finally:
                if sdb is not None:
                    try:
                        sdb._conn.close()
                    except Exception:
                        pass
        return reviewed
    finally:
        _REVIEW_RUNNING.release()


def _mark_review_in_progress(session_id: str) -> None:
    """日志标记（可观测）：让「正在回顾哪个 session」在日志里可见。"""
    logger.info("Review start: %s", session_id[:40])


def start_review_daemon(
    stop_event: threading.Event | None = None,
    *,
    interval_s: Optional[float] = None,
    first_delay_s: Optional[float] = None,
) -> threading.Thread:
    """定时回顾 daemon（照 event_gc 的写法）：首扫延迟 5 分钟，之后每 5 分钟一轮。

    线程自己带实例上下文（caller 在实例进程里起它；threading.Thread 不继承
    ContextVar，线程里路径解析靠这里显式设的两套上下文）。逐 session 串行，
    模型调用经 _LLM_CALL_GATE（巩固内部串行、不与对话串行）。
    """

    interval = float(interval_s if interval_s is not None
                     else _env_float("MEMORY_REVIEW_INTERVAL_S", MEMORY_REVIEW_INTERVAL_S))
    first_delay = float(first_delay_s if first_delay_s is not None
                        else _env_float("MEMORY_REVIEW_FIRST_DELAY_S", MEMORY_REVIEW_FIRST_DELAY_S))

    # 把派发时刻的实例身份带进线程（与 _spawn_instance_thread 同一教训——
    # 线程内路径解析否则回落进程级 env）。
    from infrastructure.config import get_app_instance_id

    instance_id = get_app_instance_id()

    def _loop() -> None:
        from infrastructure.config import (
            reset_current_instance_id,
            set_current_instance_id,
        )
        from domain.lifecycle.events import (
            reset_instance_context,
            set_instance_context,
        )

        cfg_token = set_current_instance_id(instance_id)
        evt_token = None
        try:
            try:
                evt_token = set_instance_context(instance_id)
            except Exception:
                logger.debug("review daemon: instance context unavailable", exc_info=True)

            # 起始线在「启动时」就记下，不能等首扫：否则启动到首扫之间
            # 结束的 session 会落在起始线之前，永远不进候选。
            try:
                _ensure_review_floor()
            except Exception:
                logger.warning("review daemon: floor init failed", exc_info=True)

            ev = stop_event or threading.Event()
            if ev.wait(timeout=first_delay):
                return
            while True:
                try:
                    review_settled_sessions()
                except Exception:
                    logger.warning("review sweep failed", exc_info=True)
                if ev.wait(timeout=interval):
                    return
        finally:
            if evt_token is not None:
                try:
                    reset_instance_context(evt_token)
                except Exception:
                    pass
            reset_current_instance_id(cfg_token)

    t = threading.Thread(target=_loop, name="memory-review", daemon=True)
    t.start()
    return t


def consolidate_after_session(session_db: Any, session_id: str) -> None:
    """兼容入口（旧调用方/实验脚本）：收尾记账 + 起经历金字塔后台线程。

    2026-12-11 起产线改走 record_session_digest（收尾）+ 定时回顾
    （review_settled_sessions）；本函数保留给测试与 memory-lab 复现，
    语义与旧版一致（立即尝一次金字塔，不做去重——产线不再调用它）。
    """
    if not session_db:
        return

    digest_data = record_session_digest(session_db, session_id)
    if not digest_data:
        return

    # 经历金字塔巩固（异步，不阻塞主流程）：旧语义，供兼容/实验。
    _spawn_instance_thread(
        _consolidate_experience_worker,
        (session_db, session_id, str(_get_db_path())),
    )


# backfill_existing_sessions 已退役（2026-11-30 v6）：回填对象是 session 级摘要，
# 该层已删；历史数据由 slot/day 兜底路径自然接管。

# ──────────────────── Recall (供工具使用) ────────────────────

def recall_memories(
    query: str,
    depth: str = "digest",
    limit: int = 5,
) -> str:
    """检索记忆，按 depth 返回不同粒度的结果。

    depth:
      'digest'    → session + day + week digest
      'original'  → 原始 messages 中的相关片段
    """
    from domain.memory.memory.recall.vector import _embed_single, _cosine_sim, ensure_indexed, _get_db as _get_vec_db
    from domain.memory.memory.recall.vector import _blob_to_embedding

    ensure_indexed(max_age_hours=6.0)

    query_emb = _embed_single(query)
    if not query_emb:
        return ""

    results: List[Tuple[float, str, str]] = []

    if depth in ("digest", "session"):
        # 检索 digest 向量
        vec_db = _get_vec_db()
        try:
            rows = vec_db.execute(
                "SELECT source, text, embedding FROM chunks WHERE source LIKE 'digest_%' AND embedding IS NOT NULL"
            ).fetchall()

            for row in rows:
                emb = _blob_to_embedding(row["embedding"])
                sim = _cosine_sim(query_emb, emb)
                if sim >= 0.2:
                    results.append((sim, row["source"], row["text"]))
        finally:
            vec_db.close()

    if depth == "original":
        # 检索原始 messages
        try:
            sdb_factory = _resolve_session_db_factory()
            if sdb_factory is None:
                return ""
            sdb = sdb_factory()
            rows = sdb._conn.execute(
                "SELECT session_id, role, content, timestamp FROM messages "
                "WHERE role IN ('user', 'assistant') AND content IS NOT NULL "
                "ORDER BY timestamp DESC LIMIT 500"
            ).fetchall()

            for row in rows:
                content = row["content"] or ""
                if len(content) < 10:
                    continue
                content_emb = _embed_single(content[:200])
                if content_emb:
                    sim = _cosine_sim(query_emb, content_emb)
                    if sim >= 0.4:
                        results.append((sim, f"msg:{row['session_id'][:30]}", content[:200]))
        except Exception:
            pass

    if not results:
        return ""

    results.sort(key=lambda x: x[0], reverse=True)
    lines = ["[记忆检索 — depth={depth}]"]
    for i, (score, source, text) in enumerate(results[:limit]):
        lines.append(f"\n[{source} score={score:.2f}] {text[:150]}")

    lines.append("\n[/记忆检索]")
    return "".join(lines)


# recall_session 已删（2026-11-30 v6）：session 层不再是检索面，时段/日摘要走
# recall_memories 的 digest 深度；context.py 的「绝不调 recall_session(当前 session)」
# 纪律随之失效为「无此接口」。


# ──────────────────── 飞书对话索引 ────────────────────

def _get_state_db() -> Optional[sqlite.Connection]:
    """获取 state.db 连接。"""
    try:
        state_path = get_runtime_state_db_path()
        if not state_path.exists():
            return None
        db = sqlite.connect(str(state_path))
        db.row_factory = sqlite.Row
        return db
    except Exception:
        return None


def _conversation_role_labels() -> dict[str, str]:
    return {
        "user": os.getenv("DIGITAL_LIFE_HUMAN_DISPLAY_NAME", "user"),
        "assistant": os.getenv("DIGITAL_LIFE_DISPLAY_NAME", "assistant"),
    }


def index_conversations(session_db: Any = None, max_age_hours: float = 1.0) -> int:
    """索引最近的飞书对话消息到向量库。

    从 state.db 读取飞书 session 的 user/assistant 消息，
    向量化后存入 memory_vectors.db 的 chunks 表（source='conversation'）。

    Args:
        session_db: SessionDB 实例（可选，用于兼容）
        max_age_hours: 只索引最近 N 小时内的消息

    Returns:
        新索引的消息数
    """
    state_db = _get_state_db()
    if not state_db:
        logger.warning("state.db not found, skipping conversation indexing")
        return 0

    try:
        from domain.memory.memory.recall.vector import _get_db as _get_vec_db
        from domain.memory.memory.recall.vector import _embed_texts, _embedding_to_blob

        vec_db = _get_vec_db()
        try:
            cutoff = time.time() - max_age_hours * 3600

            # 查询所有 session 中最近的消息（不限定 source='feishu'——session source 实际
            # 值是 'l4_wake' 不是 'feishu'，之前的过滤导致永远查不到行）
            rows = state_db.execute(
                "SELECT m.session_id, m.role, m.content, m.timestamp "
                "FROM messages m "
                "JOIN sessions s ON m.session_id = s.id "
                "WHERE m.role IN ('user', 'assistant') "
                "AND m.content IS NOT NULL "
                "AND m.timestamp > ? "
                "ORDER BY m.timestamp ASC",
                (cutoff,),
            ).fetchall()

            if not rows:
                return 0

            # 写入侧漏斗账（2026-12-10 评审定案：丢话必须可见——此前写入侧
            # 无声过滤无计数，<80 闸烂了一周没人察觉。每轮索引一条 INFO 可查）
            funnel = {"read": 0, "strip": 0, "drop_lt5": 0, "drop_env80": 0,
                      "drop_noise": 0, "drop_proc": 0, "drop_user_signal": 0}
            # 批量 embedding（减少 API 调用）
            texts_to_index = []
            for row in rows:
                funnel["read"] += 1
                content = row["content"]
                if not content or len(content.strip()) < 5:
                    funnel["drop_lt5"] += 1
                    continue
                # 写入分离（zhp 2026-12-11 拍板「开始」退役原话臂，第一步）：
                # 「写出这件事只跟它自己的输出有关，跟用户输入有什么关系？」
                # user 行=外部信号，不再入库——它的记忆价值已由复述小进程
                # （restater.py，DL_RESTATE=1）以 Agent 自己的话重写后落在
                # source='restate' 经历层。continue 前的各闸计数保留，唯独
                # 这一条是**主动不入库**，不是被质量闸拦掉——单列 drop_user_signal
                # 让漏斗账能直接读出分离是否生效（该数≈每小时 user 行数）。
                if row["role"] == "user":
                    funnel["drop_user_signal"] += 1
                    continue
                # P1 信封剥离（2026-12-09）：净文本进库，先剥再截 [:300]；
                # _is_noise_content 保留作双保险（未匹配模板的历史信封仍拦）
                net, _etype = strip_envelope(content)
                if net.strip() and net.strip() != content.strip():
                    funnel["strip"] += 1
                    logger.debug("conversation index: envelope stripped (type=%s)", _etype)
                text = net.strip()[:300]
                if text.startswith("{") or text.startswith("[") or len(text) < 80:
                    funnel["drop_env80"] += 1
                    continue  # <80 字不索引(自言自语/碎片拦截)——去留待拍板（漏斗账可见）
                # B 治源(2026-07-17): skip wake_template 等垃圾内容
                if _is_noise_content(text):
                    funnel["drop_noise"] += 1
                    continue
                # 准入门槛: assistant 自言自语(状态汇报/中间思维)不索引
                # （user 行已在循环头按写入分离退役，这里只剩 assistant 行的过程话闸）
                # 特征: 像"思路过程"不是"结论" → 跳过
                role = row["role"]
                if role == "assistant":
                    stripped = text.strip()
                    # 明确的结论类标记 保留
                    has_conclusion = any(stripped.startswith(p) for p in (
                        "✅", "结论", "总结", "验证", "确认", "修复", "部署", "上线",
                    ))
                    # 中间过程短语 → 跳过
                    is_process = any(p in stripped[:20] for p in (
                        "现在", "让我", "让我看", "让我尝试", "让我检查", "先看",
                        "接下来", "再看看", "再试试", "好了，我已经",
                        "修复方案清晰", "Alpha 回复确认",
                    ))
                    if is_process and not has_conclusion:
                        funnel["drop_proc"] += 1
                        continue
                texts_to_index.append((row["session_id"], row["role"], text, row["timestamp"]))

            # 第二道 _is_noise_content 为纯重复调用（同一 text 同一结果，
            # 2026-12-10 评审 :2105/:2128 项）——删除，行为不变。

            logger.info(
                "conversation index funnel: read=%(read)d stripped=%(strip)d "
                "drop_lt5=%(drop_lt5)d drop_env80=%(drop_env80)d drop_noise=%(drop_noise)d "
                "drop_assist_process=%(drop_proc)d drop_user_signal=%(drop_user_signal)d "
                "written=%(written)d",
                {**funnel, "written": len(texts_to_index)})

            if not texts_to_index:
                return 0

            # 批量 embedding
            role_labels = _conversation_role_labels()
            embed_texts = []
            chunk_hashes = []
            indexed_texts = []
            # P0-1 fix: 保留 session_id 跟随 INSERT (之前丢了, 导致 session_id 100% 空)
            conv_sids = []
            # 时间戳同理——且必须与 embed_texts 同步收集：此前取的是过滤前的
            # texts_to_index 的时间列，批内一旦有已入库的消息被跳过，后面全部错位，
            # 对话切片就带上别人的时间（衰减与排序跟着错）。
            conv_times = []
            for sid, role, text, ts in texts_to_index:
                chunk_hash_val = f"conversation:{sid}:{ts}"
                existing = vec_db.execute(
                    "SELECT 1 FROM chunks WHERE source='conversation' AND chunk_hash=?",
                    (chunk_hash_val,),
                ).fetchone()
                if existing:
                    continue
                role_label = role_labels.get(role, role)
                indexed_text = f"[{role_label}] {text}"
                embed_texts.append(indexed_text)
                chunk_hashes.append(chunk_hash_val)
                indexed_texts.append(indexed_text)
                conv_sids.append(sid or "")
                conv_times.append(ts)

            if not embed_texts:
                return 0

            # 分批 embedding（每批最多 20 条）
            count = 0
            batch_size = 20
            for i in range(0, len(embed_texts), batch_size):
                batch_texts = embed_texts[i:i + batch_size]
                batch_hashes = chunk_hashes[i:i + batch_size]
                batch_indexed = indexed_texts[i:i + batch_size]
                batch_times = conv_times[i:i + batch_size]
                batch_sids = conv_sids[i:i + batch_size]

                # 过滤已存在的 hash
                existing_hashes = set()
                for h in batch_hashes:
                    ex = vec_db.execute(
                        "SELECT 1 FROM chunks WHERE source='conversation' AND chunk_hash=?",
                        (h,),
                    ).fetchone()
                    if ex:
                        existing_hashes.add(h)

                filtered = [
                    (t, h, idx, ts, sid)
                    for t, h, idx, ts, sid in zip(batch_texts, batch_hashes, batch_indexed, batch_times, batch_sids)
                    if h not in existing_hashes
                ]
                if not filtered:
                    continue

                ft, fh, fi, ftimes, fsids = zip(*filtered)
                # 文本先落库（词法路可召回），拿不到向量则留空待补嵌——写入不依赖嵌入接口。
                embeddings = _embed_texts(list(ft)) or [None] * len(ft)

                for emb, h, text, ts, sid in zip(embeddings, fh, fi, ftimes, fsids):
                    blob = _embedding_to_blob(emb) if emb else None
                    # P1-3 fix: conversation INSERT 现在写 entity_links
                    ent_links = "[]"
                    try:
                        from domain.memory.memory.consciousness.entity_index import (
                            extract_entities_from_context,
                        )
                        ents = extract_entities_from_context(text)
                        if ents:
                            import json as _j
                            ent_links = _j.dumps(ents, ensure_ascii=False)
                    except Exception:
                        pass
                    vec_db.execute(
                        "INSERT OR REPLACE INTO chunks "
                        "(source, chunk_hash, text, embedding, file_mtime, created_at, "
                        " phase, source_kind, session_id, entity_links, provenance, cognition_state) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        ("conversation", h, text, blob, ts, ts,
                         "experience", "conversation", sid, ent_links,
                         f"conversation:{sid}:{ts}", "active"),
                    )
                    count += 1

            if count:
                vec_db.commit()
                logger.info("Indexed %d conversation messages to vector store", count)

            return count
        finally:
            vec_db.close()
    except Exception as e:
        logger.error("Conversation indexing failed: %s", e)
        return 0
    finally:
        state_db.close()


def backfill_conversations(limit: int = 500) -> int:
    """回填历史飞书对话到向量库（批量 embedding）。"""
    state_db = _get_state_db()
    if not state_db:
        return 0

    try:
        rows = state_db.execute(
            "SELECT m.session_id, m.role, m.content, m.timestamp "
            "FROM messages m "
            "JOIN sessions s ON m.session_id = s.id "
            "WHERE s.source = 'feishu' "
            "AND m.role IN ('user', 'assistant') "
            "AND m.content IS NOT NULL "
            "ORDER BY m.timestamp ASC "
            "LIMIT ?",
            (limit,),
        ).fetchall()

        if not rows:
            return 0

        role_labels = _conversation_role_labels()

        # 过滤有效消息
        valid = []
        seen = set()
        for row in rows:
            content = (row["content"] or "").strip()
            if len(content) < 10:
                continue
            if content.startswith("{") or content.startswith("["):
                continue
            key = f"{row['session_id']}:{row['timestamp']}"
            if key in seen:
                continue
            seen.add(key)
            role_label = role_labels.get(row["role"], row["role"])
            text = content[:300]
            valid.append((key, f"[{role_label}] {text}", row["timestamp"]))

        if not valid:
            return 0

        from domain.memory.memory.recall.vector import _get_db as _get_vec_db
        from domain.memory.memory.recall.vector import _embed_texts, _embedding_to_blob

        vec_db = _get_vec_db()
        try:
            count = 0
            batch_size = 20
            for i in range(0, len(valid), batch_size):
                batch = valid[i:i + batch_size]
                keys, texts, times = zip(*batch)

                to_embed = []
                to_embed_keys = []
                to_embed_times = []
                for k, t, ts in zip(keys, texts, times):
                    existing = vec_db.execute(
                        "SELECT 1 FROM chunks WHERE source='conversation' AND chunk_hash=?",
                        (f"conversation:{k}",),
                    ).fetchone()
                    if not existing:
                        to_embed.append(t)
                        to_embed_keys.append(f"conversation:{k}")
                        to_embed_times.append(ts)

                if not to_embed:
                    continue

                embeddings = _embed_texts(to_embed)
                if not embeddings:
                    logger.warning("Backfill embedding batch failed at offset %d", i)
                    continue

                for emb, chunk_hash, text, ts in zip(embeddings, to_embed_keys, to_embed, to_embed_times):
                    if emb is None:
                        continue
                    blob = _embedding_to_blob(emb)
                    # P0-1 + P1-3 fix: backfill_conversations 写 phase/source_kind/session_id + entity_links
                    hash_parts = chunk_hash.split(":", 2)
                    bf_sid = hash_parts[1] if len(hash_parts) >= 3 else ""
                    ent_links = "[]"
                    try:
                        from domain.memory.memory.consciousness.entity_index import (
                            extract_entities_from_context,
                        )
                        ents = extract_entities_from_context(text)
                        if ents:
                            import json as _j
                            ent_links = _j.dumps(ents, ensure_ascii=False)
                    except Exception:
                        pass
                    vec_db.execute(
                        "INSERT OR REPLACE INTO chunks "
                        "(source, chunk_hash, text, embedding, file_mtime, created_at, "
                        " phase, source_kind, session_id, entity_links, cognition_state) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        ("conversation", chunk_hash, text, blob, ts, ts,
                         "experience", "conversation", bf_sid, ent_links, "active"),
                    )
                    count += 1

                vec_db.commit()
                logger.info("Backfill progress: %d/%d messages indexed", count, len(valid))

            logger.info("Backfill complete: %d conversation messages indexed", count)
            return count
        finally:
            vec_db.close()
    except Exception as e:
        logger.error("Backfill failed: %s", e)
        return 0
    finally:
        state_db.close()


# ──────────────────── Retention / Cleanup ────────────────────

_DIGEST_SESSION_RETENTION_HOURS = 720  # 30天
_DIGEST_SLOT_RETENTION_HOURS = 720     # 30天（时段行承接原 session 摘要的中间检索粒度）
_DIGEST_DAY_RETENTION_HOURS = 2160    # 90天
_DIGEST_WEEK_RETENTION_HOURS = 4320   # 180天
_DIGEST_SEGMENT_RETENTION_HOURS = 168 # 7天
_CONVERSATION_RETENTION_HOURS = 168   # 7天


def _cleanup_old_digests(db) -> dict:
    """清理过期的 digest 记录。"""
    now = time.time()
    stats = {}

    cutoff = now - _DIGEST_SESSION_RETENTION_HOURS * 3600
    result = db.execute("DELETE FROM memory_layers WHERE layer=? AND created_at < ?", ("session", cutoff))
    stats["session"] = result.rowcount

    cutoff = now - _DIGEST_SLOT_RETENTION_HOURS * 3600
    result = db.execute("DELETE FROM memory_layers WHERE layer=? AND created_at < ?", ("slot", cutoff))
    stats["slot"] = result.rowcount

    cutoff = now - _DIGEST_DAY_RETENTION_HOURS * 3600
    result = db.execute("DELETE FROM memory_layers WHERE layer=? AND created_at < ?", ("day", cutoff))
    stats["day"] = result.rowcount

    cutoff = now - _DIGEST_WEEK_RETENTION_HOURS * 3600
    result = db.execute("DELETE FROM memory_layers WHERE layer=? AND created_at < ?", ("week", cutoff))
    stats["week"] = result.rowcount

    cutoff = now - _DIGEST_SEGMENT_RETENTION_HOURS * 3600
    result = db.execute("DELETE FROM memory_layers WHERE layer=? AND created_at < ?", ("segment", cutoff))
    stats["segment"] = result.rowcount

    if any(v > 0 for v in stats.values()):
        db.commit()
        logger.info("Cleaned up digests: %s", stats)

    _cleanup_vector_index()
    return stats


def _cleanup_vector_index() -> dict:
    """清理向量索引中的过期数据。"""
    try:
        from domain.memory.memory.recall.vector import _get_db as _get_vec_db
    except ImportError:
        return {}

    # 先获取memory_layers中所有有效的period（segment/slot 的孤儿 chunks 此前从不清理）
    layers_db = _get_db()
    valid_periods = {}
    for layer in ["session", "slot", "day", "week", "segment"]:
        rows = layers_db.execute("SELECT period FROM memory_layers WHERE layer=?", (layer,)).fetchall()
        valid_periods[layer] = set(r[0] for r in rows)
    layers_db.close()

    vec_db = _get_vec_db()
    stats = {}

    try:
        # 清理conversation按时间
        cutoff = time.time() - _CONVERSATION_RETENTION_HOURS * 3600
        result = vec_db.execute("DELETE FROM chunks WHERE source=? AND created_at < ?", ("conversation", cutoff))
        stats["conversation"] = result.rowcount

        # 清理digest的orphan记录（不在memory_layers中的）
        for layer in ["session", "slot", "day", "week", "segment"]:
            source = "digest_" + layer
            rows = vec_db.execute("SELECT chunk_hash FROM chunks WHERE source=?", (source,)).fetchall()
            deleted = 0
            for row in rows:
                parts = row[0].split(":", 1)
                if len(parts) == 2:
                    period = parts[1]
                    if period not in valid_periods[layer]:
                        vec_db.execute("DELETE FROM chunks WHERE chunk_hash=?", (row[0],))
                        deleted += 1
            if deleted > 0:
                stats[source] = deleted

        if any(v > 0 for v in stats.values()):
            vec_db.commit()
            logger.info("Cleaned up vector index: %s", stats)

        # ── FTS 外部内容索引自愈：夜间无条件 rebuild（2026-12-08）──
        # chunks 与 chunks_fts 必须逐行一一对应（触发器维护）。一旦漂移——索引里
        # 留有 chunks 已删的孤儿行、或 content 行没进索引——MATCH 取正文列时抛
        # "missing row N"，fts_search 吞错返回 []，词法路整路报废，被动闸的词法
        # 预检也被毒化成"无证据"。dev 库与生产小满库双双实锤（后者 1430 行里
        # 1007 孤儿 + 1416 未入索引，词法路名存实亡，报错全被吞成 debug）。
        # 为什么不"检测到漂移再修"：COUNT(*)、rowid 扫描、fts5vocab 在
        # external-content 上全部不可信——优化器会顺着 content 表走或漏列文档，
        # 三种探测法都在活库上被实证骗过（详见 tests/test_memory_consolidation_
        # repair.py::test_fts_drift_self_heals_on_cleanup 的注释）。所以夜间
        # 清理尾部直接无条件 rebuild：从 content 表重读全部行，双向漂移一次修平，
        # 幂等、不依赖触发器历史是否完整；夜间批量时段全量重写一次索引可接受。
        try:
            n_before = vec_db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            vec_db.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('rebuild')")
            vec_db.commit()
            stats["fts_rebuild"] = n_before
            logger.info("chunks_fts rebuilt from content table (%s rows)", n_before)
        except Exception:
            # 重建失败不阻断清理流程（非阻断点 FR-001），留痕下次夜间再试
            logger.warning("chunks_fts rebuild failed (left untouched)", exc_info=True)
    finally:
        vec_db.close()

    return stats


def cleanup_all() -> dict:
    """手动触发完整清理。"""
    db = _get_db()
    try:
        stats = _cleanup_old_digests(db)
        stats.update(_cleanup_vector_index())
        return stats
    finally:
        db.close()


__all__ = [
    "cleanup_all",
    "consolidate_after_session",
    "record_session_digest",
    "review_session",
    "review_settled_sessions",
    "start_review_daemon",
    "recall_memories",
    "_get_db",
    "index_conversations",
    "backfill_conversations",
    # Segment narrative APIs
    "load_segment_narrative",
    "update_entity_index_from_narrative",
]