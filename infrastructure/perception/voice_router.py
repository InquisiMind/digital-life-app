"""语音会话段路由 —— 转写文本 → 实例 → emit_event。

配置入口唯一化：每个实例的 app.yaml ``perception.wake_words`` 是唯一真相来源。
不再维护全局 voice_keywords.txt 的关键词→实例映射。

  1. ``build_instance_keyword_map()`` —— 读各实例 ``perception.wake_words``
     （fallback 到 ``group_chat.attention_keywords``），构建
     ``{instance_id: [wake_words]}`` 映射。
  2. ``build_keyword_to_instance_map()`` —— 反向映射 ``{keyword: instance_id}``，
     KWS 命中时直接查（不需要 ASR + match_instance 再绕一圈）。
  3. ``match_instance(transcript, keyword_map)`` —— ASR 转写后用子串匹配。
  4. ``emit_segment_to_instance(...)`` —— 投递点分流（2026-12-03 zhp 语音
     lane 立项）：唤醒词命中/对话惯性 → perception_signal（抢占快速道，
     链路原样）；未命中 → voice_note（普通道，不在 preempt_kinds 清单 →
     软注入，与其他事件消费语义一致）。判据策略归 voice_lane 模块，本模块
     只提供词表提取规则（单一来源）与投递点接线。

配置示例（实例 app.yaml）：
  perception:
    wake_words:
      - zero        # 英文原名
      - 塞罗         # ASR 中文变体
      - 吉洛         # ASR 变体
"""
from __future__ import annotations

import logging

from infrastructure.perception.config import PerceptionConfig

logger = logging.getLogger(__name__)

# 语音会话句的 kind 判定单一来源（未读闸/回复路由等消费面用谓词，
# 不散落字面量）；类型本体在 voice_lane 定义，此处 re-export。
from infrastructure.perception.voice_lane import (  # noqa: E402
    VOICE_SESSION_KINDS,
    Lane,
    is_voice_session_kind,
)


def read_instance_perception_config(instance_id: str) -> dict:
    """读单实例 app.yaml 全量配置（读失败抛异常，调用方决定兜底）。

    lane 判定按单实例读取（每句一次，yaml 毫秒级）——不走
    discover_active_instances 全量遍历。
    """
    from infrastructure.config import get_instance_app_config_path

    import yaml

    path = get_instance_app_config_path(instance_id)
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def instance_keywords_from_config(cfg: dict) -> list[str]:
    """单实例唤醒词提取规则（唯一来源：``build_instance_keyword_map`` 与
    voice_lane 判定器共用，两处各写一遍=清单双源漂移）。

    来源（优先级）：
      1. app.yaml ``perception.wake_words``（语音专用，推荐）
      2. app.yaml ``group_chat.attention_keywords``（fallback，和群聊共用）
      3. display_name（名字天然是唤醒词，zhp 名字解耦定案 2026-11-06）
    """
    name = str(cfg.get("display_name") or "").strip()
    perc = cfg.get("perception") or {}
    kws = perc.get("wake_words") or []
    if not kws:
        kws = (cfg.get("group_chat") or {}).get("attention_keywords") or []
    if not isinstance(kws, (list, tuple)):
        kws = []
    merged = ([name] if name else []) + [str(k) for k in kws if k]
    seen: set[str] = set()
    return [k for k in merged if k and not (k in seen or seen.add(k))]


def _norm_syl(syl: str) -> str:
    """音节归一：容忍尾鼻音 -n 丢失（man→ma）。

    「小满」被 ASR 误写成「小马」的形态=alveolar 尾鼻音被吃掉
    （mǎn→mǎ），是转写后唤醒漏检的最高频来源。只剥 -n 不剥 -ng：
    mang（忙）与 ma/man 不归并——「有点小忙」是真实常用语，纳入
    容差会高频误醒。两侧对称归一，声调已由 lazy_pinyin 去除。"""
    if syl.endswith("n") and not syl.endswith("ng"):
        return syl[:-1]
    return syl


def _keep_syl(syl: str) -> str:
    """严格档的音节归一：只去调（lazy_pinyin 已去），鼻音尾不动。"""
    return syl


def _has_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


_pinyin_warned = False


def _warn_pinyin_once(exc: Exception) -> None:
    """同音网降级必须可见（zhp「拦了要告出来」）：一次性 warning + 告警中心。"""
    global _pinyin_warned
    if _pinyin_warned:
        return
    _pinyin_warned = True
    logger.warning("wake homophone net off: pypinyin unavailable (%s) "
                   "— 唤醒判定退化为字面匹配", exc)
    try:
        from infrastructure.observability.alerts import report_alert
        report_alert("wake_homophone_off",
                     f"pypinyin 不可用，唤醒同音网已退化（{exc}）")
    except Exception:
        pass


def wake_hit_in_text(text: str, keywords, *, strict: bool = False) -> str | None:
    """唤醒判定（转写后，zhp 2026-12-09 两层模型定调）：热词表管转写偏置
    （让 ASR 尽量写出「小满」），本函数管转写之后——哪怕写成同音词
    「小马/小妈」也要认出是在叫它。

    字面子串优先（快路径），未中再走拼音网：音节去调 + 鼻音尾容差，
    滑窗对齐。单字关键词（伪触发面太大）与非中文词不走拼音网。
    返回命中的关键词（规范形式），无则 None。误触发面（小蚂蚁这类
    含唤醒词音的更长词）按宁误醒不漏醒原则接受（2026-12-03 定调）。

    strict=True：不放宽鼻音尾——「小马」不算「小满」（2026-12-12 zhp「你最好
    确实是能够转写出小满之后，你再进行切换」）。待机本地检测器命中后的云端
    核对用它：检测器自己就是那个「听错」的来源（上线以来 13 次命中 5 次听错，
    听错的正是近音），这里再放宽，核对就形同虚设。"""
    if not text or not keywords:
        return None
    lowered = text.lower()
    for kw in keywords or []:
        kw = str(kw or "").strip()
        if kw and kw.lower() in lowered:
            return kw
    try:
        from pypinyin import lazy_pinyin
    except Exception as exc:
        _warn_pinyin_once(exc)
        return None
    if not _has_cjk(text):
        return None
    norm = _keep_syl if strict else _norm_syl
    text_syls = [s for s in lazy_pinyin(text) if s]
    text_norm = [norm(s) for s in text_syls]
    for kw in keywords or []:
        kw = str(kw or "").strip()
        if not kw or len(kw) < 2 or not _has_cjk(kw):
            continue
        kw_syls = [norm(s) for s in lazy_pinyin(kw) if s]
        n = len(kw_syls)
        if n < 2:
            continue
        for i in range(len(text_norm) - n + 1):
            if text_norm[i:i + n] == kw_syls:
                return kw
    return None


def build_instance_keyword_map() -> dict[str, list[str]]:
    """遍历活跃实例，构建 ``{instance_id: [wake_words]}``。"""
    try:
        from infrastructure.config import discover_active_instances
    except Exception:
        return {}

    out: dict[str, list[str]] = {}
    for iid in discover_active_instances():
        try:
            picked = instance_keywords_from_config(read_instance_perception_config(iid))
            if picked:
                out[iid] = picked
        except Exception as exc:
            logger.debug("read wake_words for %s failed: %s", iid[:8], exc)
    logger.info("voice keyword map: %d instances → %s",
                len(out), {k[:8]: v for k, v in out.items()})
    return out


def build_keyword_to_instance_map(keyword_map: dict[str, list[str]]) -> dict[str, str]:
    """反向映射 ``{keyword: instance_id}``。

    KWS 命中时直接用 keyword 查实例，不需要 ASR + match_instance。
    大小写不敏感（key 统一存小写）。
    """
    out: dict[str, str] = {}
    for iid, keywords in keyword_map.items():
        for kw in keywords:
            if kw:
                out[str(kw).lower()] = iid
    return out


def match_instance(transcript: str, keyword_map: dict[str, list[str]]) -> str | None:
    """转写文本里是否包含某实例的关键词？返回命中的 instance_id，无命中 None。

    子串匹配、大小写不敏感。

    >>> match_instance("zero 帮我查个东西", {"id1": ["zero", "Zero"]})
    'id1'
    >>> match_instance("塞罗 帮忙", {"id1": ["zero", "塞罗"]})
    'id1'
    >>> match_instance("今天天气不错", {"id1": ["zero"]}) is None
    True
    >>> match_instance("", {"id1": ["zero"]}) is None
    True
    """
    text = (transcript or "").strip()
    if not text:
        return None
    text_lower = text.lower()
    for iid, keywords in keyword_map.items():
        for kw in keywords:
            if kw and str(kw).lower() in text_lower:
                return iid
    return None


def lookup_instance_by_keyword(keyword: str, keyword_to_instance: dict[str, str]) -> str | None:
    """KWS 命中后直接用 keyword 查实例。大小写不敏感。

    >>> lookup_instance_by_keyword("塞罗", {"塞罗": "id1", "zero": "id1"})
    'id1'
    >>> lookup_instance_by_keyword("不存在", {"zero": "id1"})
    None
    """
    if not keyword:
        return None
    return keyword_to_instance.get(keyword.strip().lower())


def emit_segment_to_instance(
    instance_id: str,
    transcript: str,
    audio_path: str,
    config: PerceptionConfig,
    *,
    extra_payload: dict | None = None,
    lane: "Lane | None" = None,
) -> int | None:
    """把一段语音转写按 lane 分级发给目标实例（2026-12-03 zhp 语音 lane）。

    ``lane`` 由调用方（会话状态拥有方）判定后传入——web_voice 会话带
    对话惯性事实判定，audio_sense 的 KWS 对话态传 FAST（入对话=已被点名）；
    缺省 None → voice_lane 冷状态兜底判定。

    fast → ``perception_signal``（preempt_kinds 清单内=抢占快速道，链路原样）；
    normal → ``voice_note``（清单外=软注入普通道，与其他事件消费一致），
    且剥离 ``quick_first_reply``（点名速答标记只属于快速道）。

    必须先把两个 ContextVar 都设到目标实例（emit_event 的 wake 链路依赖它们）：
      - ``set_current_instance_id``（DB 路径解析）
      - ``set_instance_context``（事件 channel 隔离）

    payload 标记 ``reply_channel="voice"`` 让实例的回复走 TTS；
    ``lane`` 随 payload 落账（观测 fast/normal 比例与命中率）。
    """
    try:
        from domain.lifecycle.events import emit_event, set_instance_context
        from infrastructure.config import set_current_instance_id
        from infrastructure.perception.voice_lane import Lane, judge_lane, kind_for_lane

        if lane is None:
            lane = judge_lane(instance_id, transcript)
        kind = kind_for_lane(lane)

        set_current_instance_id(instance_id)
        set_instance_context(instance_id)

        try:
            from domain.lifecycle.clock import beijing_now_dt
            at = beijing_now_dt().isoformat(timespec="seconds")
        except Exception:
            at = ""
        payload = {
            "source": "voice_session",
            # 入口类型透传（2026-11-05 zhp：ASR 切分带类型，通道/模版侧按
            # 类型选模版透传参数，模块间低耦合——入口只声明，不做语义决策）
            "media": "voice",
            "summary": transcript or "（语音转写为空）",
            "transcript": transcript,
            "media_path": audio_path,
            "ok": bool(transcript),
            "reply_channel": "voice",
            # 到达时刻（与 message 事件同字段同名）：合批后逐条时间标注、
            # 注入侧 spoken_delay 延迟提醒都靠它
            "at": at,
            # 投递分级（2026-12-03）：fast=抢占快速道 / normal=软注入普通道
            "lane": lane.value,
        }
        if extra_payload:
            payload.update(extra_payload)
        if lane is Lane.NORMAL:
            # 点名速答标记只属于快速道（普通道没点名，不该抢第一声）
            payload.pop("quick_first_reply", None)
        event_id = emit_event(kind, payload)
        logger.info("voice segment routed to %s: event_id=%d lane=%s kind=%s transcript=%s",
                    instance_id[:8], event_id, lane.value, kind,
                    (transcript or "")[:40])
        return event_id
    except Exception as exc:
        logger.error("emit_segment_to_instance failed (target=%s): %s",
                     instance_id[:8], exc)
        return None
