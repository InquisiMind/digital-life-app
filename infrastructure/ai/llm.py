"""Auxiliary LLM helper for memory consolidation and lightweight workflows."""

from __future__ import annotations

import logging
from typing import Any

import httpx

from infrastructure.ai.config import load_runtime_config, resolve_runtime_provider

logger = logging.getLogger(__name__)


def call_llm(
    prompt: str,
    *,
    system_prompt: str | None = None,
    model: str | None = None,
    provider: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    timeout: float = 120,
    **_: Any,
) -> str:
    config = load_runtime_config()
    runtime = resolve_runtime_provider(provider, config=config)
    model_name = model or runtime.get("model") or ""
    # 摘要类调用（无显式 model 的场景）可用 model.summary 指定更便宜的模型
    # ——只换名字，同 provider / endpoint / key
    if not model:
        model_cfg = config.get("model") if isinstance(config.get("model"), dict) else {}
        summary_name = str(model_cfg.get("summary") or "").strip()
        if summary_name:
            model_name = summary_name
    resolved_base_url = (base_url or runtime.get("base_url") or "").strip()
    resolved_api_key = api_key or runtime.get("api_key") or ""
    if not model_name:
        return ""

    messages: list[dict[str, str]] = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": prompt})

    # 协议层收拢（2026-11-07）：摘要路径此前裸写 chat/completions——非 OpenAI
    # 协议端点（anthropic BYOK）下摘要即坏。URL/头/payload/解析全部走协议实现，
    # 与 agent._chat 同一层；base_url 空串时默认域由协议实现各自决定。
    from infrastructure.ai.protocols import get_protocol
    from infrastructure.ai.providers import resolve_provider

    proto = get_protocol(str(runtime.get("api_mode") or "chat_completions"))
    url = proto.chat_url(resolved_base_url)
    headers = proto.headers(resolved_api_key)
    # 与 agent._chat 同一个家族定制入口（2026-11-26）：此前这里 extra={}，辅助调用
    # 绕过了 provider.customize_payload。DeepSeek V4 家族主对话固定关思考，辅助
    # 调用却带着默认思考模式跑——实测段叙事 77s 才回、会话末认知裁判 150s 仍
    # 超时，固化管线里两条大模型路径等于从未工作。
    # reasoning_config=None：不带任何档位字段，带 depth_map 的家族行为不变；只有
    # "无条件定制"的家族（DeepSeek：关思考）在这里生效。anthropic wire 下家族由
    # 协议定（ClaudeProvider 对 None 会按 standard 开思考），维持原样不定制。
    payload: dict[str, Any] = {"model": model_name, "messages": messages, "tools": []}
    if proto.name != "anthropic":
        payload = resolve_provider(model_name).customize_payload(payload, reasoning_config=None)
    wire = proto.build_payload(
        model=payload.get("model") or model_name,
        messages=payload.get("messages") or messages,
        tools=[],
        extra={k: v for k, v in payload.items() if k not in ("model", "messages", "tools")},
    )
    with httpx.Client(timeout=timeout) as client:
        response = client.post(url, headers=headers, json=wire)
        response.raise_for_status()
        data = proto.parse_response(response.json())
    _record_summary_token_usage(data)
    return str(((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "")


def _record_summary_token_usage(raw_response: dict[str, Any]) -> None:
    """把摘要调用的 token 用量记进 budget_log，kind=session_summary。

    历史盲区：call_llm 走独立路径（不经 agent._chat），token 从未记录，
    导致"今日总消耗"长期漏算摘要成本。这里补回——与 _record_token_usage
    同口径，仅 kind 不同（前端图表可拆"摘要花了多少"）。失败吞掉不阻断摘要。
    """
    if not raw_response:
        return
    usage = raw_response.get("usage") or {}
    if not isinstance(usage, dict):
        return
    try:
        in_t = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
        out_t = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
    except (ValueError, TypeError):
        return
    if in_t <= 0 and out_t <= 0:
        return
    try:
        from infrastructure.config import get_app_instance_id
        from infrastructure.budget import get_token_tracker
        try:
            details = usage.get("prompt_tokens_details") or {}
            cached_t = int(details.get("cached_tokens") or 0) if isinstance(details, dict) else 0
        except (ValueError, TypeError):
            cached_t = 0
        get_token_tracker().record(
            instance_id=get_app_instance_id() or "",
            input_tokens=in_t,
            output_tokens=out_t,
            kind="session_summary",
            model=str(raw_response.get("model") or ""),
            cached=cached_t,
        )
    except Exception:
        logger.debug("record summary token usage failed", exc_info=True)

