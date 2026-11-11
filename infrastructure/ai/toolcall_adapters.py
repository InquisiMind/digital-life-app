"""上游渠道 tool_calls 入站适配器注册表。

不同 LLM 接入来源（官方端点 / NewAPI 等中转网关 / 其它代理）对 tool_calls
的返回格式可能有差异。这里按**接入渠道**注册各自的入站规范化处理方法：
新增接入来源 = 注册一个新 ChannelAdapter，不改调用方（agent 主循环只调
normalize_inbound_tool_calls 一个入口）。

已注册：
- glm_native_text: GLM 原生工具调用文本协议（<arg_key>名</arg_key><arg_value>值</arg_value>
  序列）经中转网关未转 OpenAI tool_calls 格式，整块漏进 function.name——
  按协议恢复工具名与参数（2026-11-02 咨询5 实证：name='project_info</arg_value>'、
  arguments={}，原始响应复现于 NewAPI 上游侧，Demo 解析无罪）。

恢复是尽力而为：能确定工具名与可解析参数就恢复；解析不了的参数丢弃——
工具执行报缺参会回灌给模型，模型会用正确格式重试（自愈循环）。
每个恢复都记 TOOLCALL_CHANNEL_ADAPTED 日志（监控渠道健康度的观测点）。
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Callable, Mapping

logger = logging.getLogger("digital_life.ai.toolcall_adapters")

_GLM_TAG = re.compile(r"</?arg_(?:key|value)>")


@dataclass(frozen=True)
class ChannelAdapter:
    """一个接入渠道的 tool_calls 入站适配器。

    match:    传入单条 tool_call 的 function 字典，返回是否适用本适配器。
    recover:  返回规范化后的 function 字典（至少含 name 与 arguments）。
    """

    name: str
    match: Callable[[Mapping[str, Any]], bool]
    recover: Callable[[Mapping[str, Any]], dict]


def _glm_native_match(fn: Mapping[str, Any]) -> bool:
    name = str(fn.get("name") or "")
    return bool(name and _GLM_TAG.search(name))


def _glm_native_recover(fn: Mapping[str, Any]) -> dict:
    raw = str(fn.get("name") or "")
    segments = [seg.split("<")[0].strip() for seg in raw.split("</arg_value>")]
    tool = segments[0] if segments else ""
    args: dict[str, Any] = {}
    for seg in segments[1:]:
        if not seg:
            continue
        if "=" in seg:
            k, v = seg.split("=", 1)
            k = k.strip()
            if not k:
                continue
            try:
                args[k] = json.loads(v)
            except (ValueError, TypeError):
                args[k] = v.strip()
    return {"name": tool, "arguments": json.dumps(args, ensure_ascii=False)}


_CHANNEL_ADAPTERS: list[ChannelAdapter] = [
    ChannelAdapter(name="glm_native_text", match=_glm_native_match, recover=_glm_native_recover),
]


def register_channel_adapter(adapter: ChannelAdapter) -> None:
    """新接入来源注册新适配器（先注册先匹配）。"""
    _CHANNEL_ADAPTERS.append(adapter)


def normalize_inbound_tool_calls(
    tool_calls: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """LLM 响应入站的 tool_calls 逐条过渠道适配器；未命中原样返回。"""
    out: list[dict[str, Any]] = []
    for tc in tool_calls or []:
        if not isinstance(tc, dict):
            out.append(tc)
            continue
        fn = tc.get("function")
        if not isinstance(fn, dict):
            out.append(tc)
            continue
        recovered: dict[str, Any] | None = None
        used: str = ""
        for adapter in _CHANNEL_ADAPTERS:
            try:
                if not adapter.match(fn):
                    continue
                candidate = adapter.recover(fn)
            except Exception:  # noqa: BLE001 — 适配器故障不拦消息流
                logger.debug("channel adapter %s failed", adapter.name, exc_info=True)
                continue
            if candidate and candidate.get("name"):
                recovered, used = candidate, adapter.name
                break
        if recovered:
            logger.warning(
                "TOOLCALL_CHANNEL_ADAPTED adapter=%s raw_name=%.80r recovered=%.60r",
                used, fn.get("name"), recovered.get("name"),
            )
            out.append({**tc, "function": recovered})
        else:
            out.append(tc)
    return out
