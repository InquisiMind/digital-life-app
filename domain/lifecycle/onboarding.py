"""零凭据兜底回复（2026-11-11 zhp「新手引导=两页提示卡」定稿）。

历史沿革：本模块曾承载对话式出生引导（引擎序章直出出生语+brain_form 卡、
birth 事件唤醒模型读 birth_onboarding skill、表单卡五型三态），该链路已随
「新装打开有一个提示卡即可」裁决整体退役（壳提示卡=唯一新手引导；拆除见
scheduler.py 零凭据兜底、config/event_types.yaml birth.wake_prompt、
interfaces/tools/onboarding_tools、interfaces/skills/birth_onboarding，
回滚看 git）。

现仅存：无大脑期间的诚实兜底线——人类在无凭据时说话，引擎以 TA 口吻
诚实回一句（不假装智能、不发起注定失败的 LLM 调用）。
"""
from __future__ import annotations

import logging

logger = logging.getLogger("lifecycle.onboarding")


def _display_name(instance_id: str) -> str:
    try:
        from infrastructure.persistence.instance.registry import get_instance_meta

        meta = get_instance_meta(instance_id) or {}
        return str(meta.get("display_name") or "我")
    except Exception:
        return "我"


def _resolve_channel(instance_id: str) -> str:
    """兜底对话的窗口 = 本实例绑定的语音单聊通道（壳单聊窗口唯一投影源）。"""
    try:
        from domain.lifecycle.conversation_log import resolve_bound_voice_channel

        return resolve_bound_voice_channel(instance_id)
    except Exception:
        from domain.lifecycle.conversation_log import voice_channel_chat_id

        return voice_channel_chat_id("zhp")


def _say(instance_id: str, text: str) -> None:
    """引擎直出一条 TA 的话进通道账本——不经模型。

    账本库按实例 ContextVar 定位：这里显式挂上下文，不依赖调用方恰好在
    实例环境里（worker 正常在，但端点路径不一定）。
    """
    from infrastructure.config import reset_current_instance_id, set_current_instance_id
    from domain.lifecycle.conversation_log import log_conversation

    token = set_current_instance_id(instance_id)
    try:
        log_conversation(
            platform="voice",
            conversation_id=_resolve_channel(instance_id),
            chat_type="dm",
            direction="out",
            text=text,
            sender_name=_display_name(instance_id),
        )
    finally:
        try:
            reset_current_instance_id(token)
        except Exception:
            pass


def honest_no_brain(instance_id: str) -> None:
    """无大脑期间的诚实兜底线（不假装回答）。"""
    _say(instance_id, "这句我得接上大脑才能真正回答——现在我还是脚本状态。接上大脑咱就能聊这个了。")
