"""语音投递分级（lane）—— 话语投递前的快速道/普通道判定。

2026-12-03 zhp 立项：语音事件不再一律抢占（preempt_kinds 命中），投递前
先分级——唤醒词命中才走快速道（perception_signal，在抢占清单内），否则走
普通道（voice_note，不在清单 → 与其他事件一致的软注入消费语义）。

实体语义（与现实同构，zhp 12-03 定调「实现逻辑的实体关系抽象要和现实一致」）：
  现实里一句话要么在呼唤 agent（指令，要求立刻转头）、要么只是环境语音
  （信息，agent 手上活没完就听完稍后回应）。事件双类型是这个现实关系的
  投影，判定器实体职责=「话语对象判定」，唤醒词匹配只是它的第一判据
  实现——所以接口收 (transcript, dialog_active) 这些**事实**，不收判据；
  判据（keyword → 未来 LLM 意图判别 → KWS 声学前置）按模式插拔，新判据
  = 模式注册表加一项，既有代码零改动（开闭）。

判定规则（策略与机制分离：本模块只管策略，事件总线的抢占/软注入两态
机制原样复用，agent 侧与调度层零改动）：
  1. 对话惯性优先：dialog_active=True（调用方=会话状态拥有方提供的
     事实：agent 刚在对话中出过声）→ FAST。对话延续句往往不再点名，
     纯关键词判定会把它误降级。
  2. mode=off（含配置缺失/非法值）→ FAST。缺省=现状行为等价
     （「缺省零改动」惯例，也是回退开关）。
  3. mode=keyword：唤醒词命中 → FAST；未命中/空转写/词表空 → NORMAL
     （宁可不抢：误抢=腰斩长任务+烧 token，漏抢只慢几秒）。
  4. 主人声纹（2026-12-19 zhp 拍板）：说话人标注（speaker_tag）判本句
     who=me → FAST。「我」是谁=speaker_tag 的 owner_name（系统设置配置
     的名字），本模块不写死；判据以调用方传入的标注事实为前提（标注
     关着/判不了/混播=不触发）；perception.voice_lane.owner_fast: off
     可整体关掉（回退=现状）。

配置（实例 app.yaml，词表单一来源=perception.wake_words 同一提取规则）：
  perception:
    voice_lane:
      mode: keyword      # keyword | off（缺省 off）
      owner_fast: on     # 主人声纹句恒走快速道（缺省 on；off=关）
"""
from __future__ import annotations

import enum
import logging

logger = logging.getLogger(__name__)


class Lane(str, enum.Enum):
    """投递分级：fast=抢占快速道，normal=普通道（软注入）。"""

    FAST = "fast"
    NORMAL = "normal"


# 事件 kind（在 voice_router 判定后选用；集合与谓词是「语音会话句」
# 的单一来源判定——消费面按谓词判定，不散落 kind 字面量）
KIND_FAST = "perception_signal"
KIND_NORMAL = "voice_note"
VOICE_SESSION_KINDS = frozenset({KIND_FAST, KIND_NORMAL})


def is_voice_session_kind(kind: str) -> bool:
    """这个 kind 是否语音会话句（未读闸/回复路由按语音句语义处理的判定）。"""
    return str(kind or "") in VOICE_SESSION_KINDS


def kind_for_lane(lane: Lane) -> str:
    return KIND_FAST if lane is Lane.FAST else KIND_NORMAL


# ── 判据模式注册表（扩展点：新判据=加一项，如 llm/KWS 声学前置）──────────


def _mode_off(instance_id: str, transcript: str) -> Lane:
    """回退档：全部走快速道=2026-12-03 之前的行为等价。"""
    return Lane.FAST


def _mode_keyword(instance_id: str, transcript: str) -> Lane:
    """唤醒词匹配档：命中才快速道，宁缺勿滥。"""
    text = (transcript or "").strip()
    if not text:
        return Lane.NORMAL
    from infrastructure.perception.voice_router import (
        instance_keywords_from_config, read_instance_perception_config,
        wake_hit_in_text,
    )

    try:
        cfg = read_instance_perception_config(instance_id)
    except Exception:
        logger.debug("voice_lane read config failed: %s", instance_id[:8],
                     exc_info=True)
        return Lane.NORMAL
    keywords = instance_keywords_from_config(cfg)
    if not keywords:
        return Lane.NORMAL
    hit = wake_hit_in_text(text, keywords)
    if hit:
        logger.info("voice_lane: FAST（唤醒词命中 %s）instance=%s text=%s",
                    hit, instance_id[:8], text[:40])
        return Lane.FAST
    logger.info("voice_lane: NORMAL（未命中唤醒词）instance=%s text=%s",
                instance_id[:8], text[:40])
    return Lane.NORMAL


_MODES = {
    "keyword": _mode_keyword,
    "off": _mode_off,
}


def _read_lane_mode(instance_id: str) -> str:
    """读实例 ``perception.voice_lane.mode``，缺失/非法 → off（回退档）。"""
    from infrastructure.perception.voice_router import read_instance_perception_config

    try:
        cfg = read_instance_perception_config(instance_id)
    except Exception:
        return "off"
    lane_cfg = (cfg.get("perception") or {}).get("voice_lane") if isinstance(
        cfg.get("perception"), dict) else None
    mode = str((lane_cfg or {}).get("mode") or "off").strip().lower()
    return mode if mode in _MODES else "off"


def judge_lane(instance_id: str, transcript: str, *,
               dialog_active: bool = False,
               speaker_tag: dict | None = None) -> Lane:
    """判定一段语音转写走快速道还是普通道。

    ``dialog_active`` 是调用方（会话状态拥有方）提供的事实：agent 刚在
    对话中出过声（对话惯性窗内）。策略=惯性优先于判据——对话延续句
    不再点名，误降级会伤对话连续性（12-03 情景分析补漏）。
    ``speaker_tag`` 是说话人标注（speaker_tag.judge）的事实结论：
    本句声纹判成谁（who=me/other/mixed/空）。策略=主人声纹句恒走快速道
    （2026-12-19 zhp 拍板「只要是我的声纹都走快车道」）：主人对 agent
    说话多数不点名，惯性余温窗一过就掉普通道慢几秒；声纹已把「是不是
    主人」判准（打断资格「只有我的话能打断」已是同一结论的消费者）。
    判不了/不是主人 → 照旧走判据模式；「我」是谁由 speaker_tag 的
    配置决定，本模块不写死。
    """
    if dialog_active:
        logger.info("voice_lane: FAST（对话惯性）instance=%s text=%s",
                    instance_id[:8], (transcript or "")[:40])
        return Lane.FAST
    if _owner_fast_enabled(instance_id) and (speaker_tag or {}).get("who") == "me":
        logger.info("voice_lane: FAST（主人声纹）instance=%s text=%s",
                    instance_id[:8], (transcript or "")[:40])
        return Lane.FAST
    mode = _read_lane_mode(instance_id)
    judge = _MODES.get(mode, _mode_off)
    return judge(instance_id, transcript)


def _owner_fast_enabled(instance_id: str) -> bool:
    """读实例 ``perception.voice_lane.owner_fast``，缺省 on（2026-12-19
    zhp 拍板=新缺省行为）；off/0/false=关掉主人声纹判据。配置读不到照旧
    on——判据本身以传入事实为前提，标注没开/没判出主人时天然不触发。"""
    from infrastructure.perception.voice_router import read_instance_perception_config

    try:
        cfg = read_instance_perception_config(instance_id)
    except Exception:
        return True
    lane_cfg = (cfg.get("perception") or {}).get("voice_lane") if isinstance(
        cfg.get("perception"), dict) else None
    return str((lane_cfg or {}).get("owner_fast") or "on").strip().lower() \
        not in ("off", "0", "false")
