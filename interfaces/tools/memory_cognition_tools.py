"""Feature 002 — 认知演化工具集(给模型与 memory_hygiene skill 用)。

包装 domain/memory/memory/recall/unified/cognition_store.py 的 5 个 API:
  - promote_memory          经历→认知晋升
  - supersede_memory        认知被新认知取代(带 derived_from 反链)
  - revise_memory           模型原地修订认知 body
  - cluster_born_memory     多认知聚成更高阶元认知
  - signal_memory           给切片打 access/reference/verified/falsified 信号

设计原则:
  - 严格不重复 5 个底层函数的错误处理;每个工具把 args clean + 调底层 + JSON 输出,
    失败时返 ok=False + reason(让模型能看懂失败原因、可重试或放弃)
  - 与 set_entity_profile 同 schema 风格(给模型一致的"内存编辑工具"观感)
  - toolset 暂挂 "actions",模型根据场景调用(skill prompt 内嵌推荐调用顺序)
"""
from __future__ import annotations

import logging
from typing import Any, Dict

from interfaces.tools.registry import registry

logger = logging.getLogger("interfaces.tools.memory_cognition")


def _j(obj: Any) -> str:
    import json
    return json.dumps(obj, ensure_ascii=False)


# ────────────── promote_memory ──────────────


# ────────────── supersede_memory ──────────────


# ────────────── revise_memory ─────────────


# ───────────── cluster_born_memory ─────────────


# ───────────── signal_memory ─────────────


# V6: signal_memory 废弃 (强化质疑在 session digest 自动跑). handler 保留.


__all__ = ["_j"]  # 内部 helper


# ────────────── add_cognition (新统一入口) ──────────────

def _handle_add_cognition(args: Dict[str, Any], **_) -> str:
    """直接写入一条新认知(不需要从经历 chunk promote)。

    统一入口: 之前的 add_lesson / update_rules / set_entity_profile 的认知写入
    全部走这个。内部:
      1. 写 chunk(phase=cognition, source=source_category or "knowledge")
      2. 自动搜索相似认知 → cos>0.92 返回重复警告, 0.55-0.92 填 derived_from
      3. entity_links 存入 chunk → 后续召回桥接
      4. **V2**: 如果提供 payload(含 key), 走精确查重/查冲突(优先级高于 cos 路径)
    """
    text = str(args.get("text") or "").strip()
    if not text:
        return _j({"ok": False, "reason": "text 必填; 写下要沉淀的判断/事实/规则"})
    entity_links = args.get("entity_links") or []
    if isinstance(entity_links, str):
        entity_links = [s.strip() for s in entity_links.split(",") if s.strip()]
    if not isinstance(entity_links, list):
        entity_links = []
    entity_links = [str(s).strip() for s in entity_links if str(s).strip()]
    source_category = str(args.get("source_category") or "").strip().lower()
    if source_category not in ("", "lesson", "rule", "insight", "fact"):
        source_category = ""
    source = source_category or "knowledge"
    # horizon 存续层 (2026-11-15 短/长两层): 显式 short/long 优先, 空值/非法值
    # 交由 add_cognition_direct 按 source 派生(lesson/rule/insight→long, fact→short)
    horizon = str(args.get("horizon") or "").strip().lower()
    if horizon not in ("short", "long"):
        horizon = None

    # V2: 可选 payload
    payload = args.get("payload")
    if payload is not None and not isinstance(payload, dict):
        # 容忍 string 形式(模型偶尔会回 JSON 字符串)
        try:
            import json as _json
            payload = _json.loads(payload)
        except Exception:
            payload = None
    # V3 (2026-07-23 #3): payload 含 premise/rationale 但无 key → 仍保留 (作为背景信息)
    # 但 cog_key 精确路径只在有 key 时跑(逻辑上 key 必须有)
    if isinstance(payload, dict) and not payload.get("key"):
        # 没有 key, 看是否含 premise/rationale; 否则丢弃
        if not (payload.get("premise") or payload.get("rationale")):
            payload = None

    # V6 #2: trigger_scenarios 作为召回锚点 — 追加到 attention_tokens
    # (不污染 entity_links 的语义, 但参与 _boost_attention 匹配)
    trigger_scenarios = []
    if isinstance(payload, dict):
        trigger_scenarios = payload.get("trigger_scenarios") or []
    if not trigger_scenarios:
        trigger_scenarios = args.get("trigger_scenarios") or []
    if isinstance(trigger_scenarios, str):
        trigger_scenarios = [trigger_scenarios]

    try:
        from domain.memory.memory.recall.unified.cognition_store import add_cognition_direct
        # V6 #2: trigger_scenarios 合并进 entity_links 作为召回锚点
        # (语义上 trigger_scenarios 就是"什么上下文中该想起这条认知"= 扩展 entity_links)
        # 单独存 payload 里保留语义, 但参与召回时和 entity_links 一样做 boost
        merged_links = list(entity_links)
        for ts in trigger_scenarios:
            ts = str(ts).strip()
            if ts and ts not in merged_links and len(ts) >= 2:
                merged_links.append(ts)
        result = add_cognition_direct(
            text=text,
            entity_links=merged_links,
            source=source,
            payload=payload,
            horizon=horizon,
        )
        # 热词库收录（2026-11-05 zhp 定稿：实体标注就从产出的字段来——
        # entity_links 即实体；模型自维护，前端只读，ASR 装配时消费。
        # 收录失败不影响认知写入。）
        try:
            from infrastructure.config import get_app_instance_id
            from infrastructure.perception.hotwords import add_hotwords

            iid = get_app_instance_id() or ""
            if iid and merged_links:
                add_hotwords(iid, merged_links)
        except Exception:
            logger.debug("hotwords collect failed", exc_info=True)
        return _j(result)
    except Exception as e:
        logger.exception("add_cognition failed")
        return _j({"ok": False, "reason": f"{type(e).__name__}: {e}"})


registry.register(
    name="add_cognition",
    toolset="actions",
    schema={
        "name": "add_cognition",
        "description": (
            "沉淀一条**长期认知**(规则/方法论/偏好/结构性判断)。这是知识沉淀的统一入口。\n\n"
            "**沉淀纪律 (写之前先自问三条):**\n"
            "  1. 这条三个月后还成立吗? 不成立就别写——股价/当前配置值/某个接口今天"
            "的状态这类**时效事实原则上不进认知库**; 真要留, 必须 source_category=fact "
            "且 payload 带 ttl_h(自动过期, 且不会飘进日常联想)。\n"
            "  2. 已经有类似认知了吗? 系统会自动查重——返回 duplicate/conflict 提示时,"
            "用 update_cognition(修订/取代)覆盖旧条, **禁止无视提示继续堆新条目**。\n"
            "  3. 证据够吗? **孤证不下结论**——攒够多条同类证据再提炼成一条认知,"
            "别在碎片期拍脑袋写。\n\n"
            "写入后系统会自动:\n"
            "  · 搜索相似已有认知 → 高度重复的提示用 supersede_memory 覆盖\n"
            "  · 关联已有的相似认知 → 形成关联网络(后续联想能从一条跳到相关的)\n"
            "  · (V2) 如果提供 payload 含 key, 走精确主键查重/查冲突(高于 cos 路径)\n\n"
            "entity_links 是关键词索引: 将来提到这些词时该认知更容易被联想命中。\n"
            "比如 ['金开新能', '止损线'] → 下次问止损线时这条优先浮出。\n"
            "来自某条待办的经验/教训, 把待办标题里的关键词也放进 links\n"
            "(如 'TTS 改造' 相关 → ['TTS', '打断'])——认知与待办账本互相可寻址(2026-12-01 zhp)。\n\n"
            "**payload (可选, V2)**: 适合\"实体+具体判断\"的认知(规则/事实/参数)。\n"
            "  · 例: 金开新能的止损线 → {\"key\": \"金开新能:stop_loss_line\", \"value\": -0.07}\n"
            "  · key 格式: `subject:predicate` (我自己拼, 简明即可)\n"
            "  · value: 任意结构(数字/字符串/对象), 用于精确去重\n"
            "  · **polarity** (强烈推荐用于偏好/判断类): positive/negative/中性\n"
            "     这样系统才能区分\"Alpha 喜欢 review\"和\"Alpha 不喜欢 review\" (cos 视角两者 0.93 几乎一样).\n"
            "  · 时效事实必须带 ttl_h(小时), 到点自动过期退场\n"
            "  · **valid_from** (时效事实专用): 这条从什么时候起成立, 如 \"2026-11-15\" /"
            " \"2026-11-15 09:30\"——可早于写入时刻(上午的价下午才写)。之后可回溯\"当时是什么状态\"。\n"
            "  纯主观抽象认知(如\"做事要专注\")不需要 payload, 直接给 text 即可。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": "认知内容。一句话判断/事实/规则。清晰可被联想命中。",
                },
                "entity_links": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "关键词索引, 如 ['金开新能', '止损线', '风控']。将来提到这些词时该认知优先召回。",
                },
                "source_category": {
                    "type": "string",
                    "enum": ["", "lesson", "rule", "insight", "fact"],
                    "description": "语义分类(不影响逻辑,纯标注), 默认 knowledge",
                },
                "horizon": {
                    "type": "string",
                    "enum": ["short", "long"],
                    "description": (
                        "存续层 (2026-11-15 两层记忆, 可省略):\n"
                        "· long=长期记忆(知识/规则/教训)——时间冲不淡, 只会被反复验证加固"
                        "或被取代/证伪消亡。规则/教训/见解缺省即长期。\n"
                        "· short=短期记忆(现场事实/临时状态/约定)——'今天金价X元'"
                        "'这周先专注A项目' 这类有时效的, 靠新鲜度活着, 过期自动退场。\n"
                        "缺省按分类派生: lesson/rule/insight→长期, fact→短期。\n"
                        "短期记忆被反复验证(evidence≥2)会自动升格长期——不用手动晋升。"
                    ),
                },
                "payload": {
                    "type": "object",
                    "description": (
                        "(V2 可选) 结构化主键, 用于精确去重/查询/冲突检测。"
                        "适合规则/参数/事实类认知。格式: "
                        "{\"key\": \"主体:谓词\", \"value\": ..., \"polarity\": \"...\", \"ttl_h\": 24?}。"
                        "同 key 同 value 自动跳过, 同 key 不同 value 标记为冲突候选。"
                    ),
                    "properties": {
                        "key": {"type": "string", "description": "subject:predicate 形式, 自己拼"},
                        "value": {"description": "任意 JSON (数字/字符串/对象)"},
                        "value_type": {
                            "type": "string",
                            "enum": ["number", "percentage", "text", "boolean", "enum", "any"],
                            "description": "value 的类型标注, 默认 any",
                        },
                        "ttl_h": {
                            "type": ["number", "null"],
                            "description": "时效事实必带: TTL(小时), 到点自动 archived。fact 类 24h 起步, 其它默认永久",
                        },
                        "valid_from": {
                            "type": ["string", "number", "null"],
                            "description": "时效事实专用: 这条从什么时候起成立(\"2026-11-15\" / \"2026-11-15 09:30\" / 时间戳)。可早于写入时刻; 之后可回溯\"当时是什么状态\"。",
                        },
                        "scope": {
                            "type": "string",
                            "description": "适用范围 (一般规律 vs 特定账户/场景), 可省略",
                        },
                        "condition": {
                            "type": "object",
                            "description": "触发条件对象 (可选), e.g. {\"market_open\": true}",
                        },
                        "polarity": {
                            "type": "string",
                            "enum": ["positive", "negative", "neutral"],
                            "description": (
                                "V3 #1: 判断的极性. **强烈推荐用于偏好/判断类认知**。"
                                "embedding 对 '喜欢' vs '不喜欢' 区分度极低(cos≈0.93), "
                                "靠 polarity 显式标注才能区分. "
                                "例: 'Alpha 喜欢 review' → polarity=positive; "
                                "'Alpha 讨厌 review' → polarity=negative (同 predicate 不同 polarity 系统标冲突)."
                            ),
                        },
                        "trigger_scenarios": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": (
                                "V6 #2: 触发情景。**推荐 2-3 条**。\n"
                                "写下'下次我处于什么**具体情境**时,这条认知对我有用'。\n"
                                "**注意: 必须和源认知是同一场景, 不是关联主题。**\n"
                                "✅ 正确例 (认知'小明讨厌雨天'):\n"
                                "  trigger_scenarios=['小明出门没带伞','看到下雨想到小明']\n"
                                "❌ 错误例:\n"
                                "  trigger_scenarios=['下雨天计划户外'] ← 这是关联主题, 和小明无关\n"
                                "本质: 我在给未来的自己留条线索 —— '遇到这种场景, 翻出这条结论'."
                            ),
                        },
                    },
                    "required": ["key"],
                },
            },
            "required": ["text"],
        },
    },
    handler=_handle_add_cognition,
    check_fn=lambda: True,
    emoji="🧠",
)


# ────────────── delete_cognition ──────────────


# ────────────── V6 (2026-07-24): mark_obsolete 软标过时 ──────────────


# ────────────── V2 (2026-07-23): 结构化精确查询 ──────────────


# V6: list_cognition_keys 废弃. handler 保留供 console API.


# ────────────── V3 (2026-07-23) #4: dream 阶段冲突桶查询 ──────────────


# ────────────── V3 (2026-07-24) #6: 认知状态自检 ──────────────


# V6: cognition_health 废弃 (运维工具). handler 保留.


# ════════════════════════════════════════════════════════════════
# V6: update_cognition — 合并 supersede/obsolete/delete 三合一
# ════════════════════════════════════════════════════════════════


def _handle_update_cognition(args: Dict[str, Any], **_) -> str:
    """认知生命周期操作四合一: preview / supersede / obsolete / delete.

    preview 模式 (交互式):
      返回该认知的全文 + 状态 + 被谁引用 + 同 entity_links 邻居.
      模型看完后决定要不要真删/覆盖, 再带 action=obsolete/delete/supersede 调一次.
      类似 rest 工具的提示卡模式 — 不可逆操作前先看影响范围.
    """
    action = str(args.get("action") or "").strip().lower()
    chunk_id = args.get("chunk_id")
    if not isinstance(chunk_id, int):
        try:
            chunk_id = int(chunk_id)
        except Exception:
            return _j({"ok": False, "reason": "chunk_id 必填且必须是 int"})

    # ── preview: 交互式预览 ──
    if action == "preview":
        try:
            from domain.memory.memory.recall.unified.cognition_store import (
                load_slice_by_id, check_supersede_neighbors_for_stale_links,
            )
            sl = load_slice_by_id(chunk_id)
            if sl is None or sl.phase != "cognition":
                return _j({"ok": False, "reason": f"#{chunk_id} 不存在或不是认知"})
            info = {
                "ok": True,
                "preview": True,
                "chunk_id": chunk_id,
                "text": sl.body[:300],
                "source": sl.source,
                "cognition_state": sl.cognition_state,
                "evidence_count": sl.evidence_count,
                "challenge_count": sl.challenge_count,
                "authority": round(sl.authority, 2),
                "entity_links": sl.entity_links,
                "cog_key": sl.cog_key,
                "derived_from": sl.derived_from,
            }
            # 邻居: 同 entity_links 的认知 (影响范围)
            try:
                nbrs = check_supersede_neighbors_for_stale_links(chunk_id, chunk_id)
                if nbrs:
                    info["neighbors"] = [
                        {"chunk_id": n["chunk_id"], "text": (n.get("text") or "")[:60]}
                        for n in nbrs[:5]
                    ]
                    info["hint"] = (
                        f"⚠️ 这条认知有 {len(nbrs)} 条同 entity_links 的邻居. "
                        f"覆盖/删除它可能影响这些认知的语义完整性. "
                        f"确认后用 action=obsolete/delete/supersede 再调一次."
                    )
                else:
                    info["hint"] = "无邻居影响. 确认后用 action=obsolete/delete/supersede 执行."
            except Exception:
                pass
            return _j(info)
        except Exception as e:
            return _j({"ok": False, "reason": f"{type(e).__name__}: {e}"})

    # ── supersede ──
    elif action == "supersede":
        new_body = str(args.get("new_body") or "").strip()
        if not new_body:
            return _j({"ok": False, "reason": "supersede 需要 new_body"})
        new_payload = args.get("new_payload")
        entity_name = args.get("entity_name")
        if entity_name:
            entity_name = str(entity_name).strip() or None
        from domain.memory.memory.recall.unified.cognition_store import supersede_one
        return _j(supersede_one(chunk_id, new_body,
                                 new_authority=float(args.get("new_authority") or 0.8),
                                 entity_name=entity_name,
                                 new_payload=new_payload))

    # ── obsolete ──
    elif action == "obsolete":
        reason = str(args.get("reason") or "").strip()
        from domain.memory.memory.recall.unified.cognition_store import mark_obsolete
        return _j(mark_obsolete(chunk_id, reason=reason))

    # ── delete ──
    elif action == "delete":
        from domain.memory.memory.recall.unified.cognition_store import delete_cognition
        return _j(delete_cognition(chunk_id))

    else:
        return _j({"ok": False, "reason": f"action 必须是 preview/supersede/obsolete/delete, 收到: {action}"})


registry.register(
    name="update_cognition",
    toolset="actions",
    schema={
        "name": "update_cognition",
        "description": (
            "调整已有认知。四种操作:\n"
            "  · preview: 查看该认知全文+状态+邻居 (交互式, 删/覆盖前先看)\n"
            "  · supersede: 用新内容覆盖 (老的标 replaced, 新的接管, 溯源链保留)\n"
            "  · obsolete: 软标过时 (召回不再命中, 但记录保留)\n"
            "  · delete: 硬删 (有引用时拒绝)\n"
            "建议: 先 preview 看影响范围 → 再 supersede/obsolete/delete.\n"
            "选择: 有新认知接班 → supersede; 确认过时没接班 → obsolete; 完全垃圾 → delete."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "chunk_id": {"type": "integer", "description": "目标认知 id"},
                "action": {
                    "type": "string",
                    "enum": ["preview", "supersede", "obsolete", "delete"],
                    "description": "操作类型",
                },
                "new_body": {"type": "string", "description": "(supersede 必填) 新认知内容"},
                "new_payload": {"type": "object", "description": "(supersede 可选) 新结构化值"},
                "reason": {"type": "string", "description": "(obsolete 可选) 为什么标过时"},
            },
            "required": ["chunk_id", "action"],
        },
    },
    handler=_handle_update_cognition,
    check_fn=lambda: True,
    emoji="🔧",
)
