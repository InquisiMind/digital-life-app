"""LLM 协议适配层（2026-11-07 zhp：供应商是一类不是一家）。

两层模型：
  协议族 ChatProtocol —— wire 格式（URL/头/请求/响应/SSE/工具调用形状），
    按配置 api_mode 选：chat_completions（OpenAI 兼容）| anthropic_messages。
  家族 LLMProvider —— 同协议内的行为差异（reasoning 出入站/思考档位/流式坑），
    见 providers.py；协议层不感知家族。

归一化边界（本层存在的意义）：响应侧统一回 OpenAI 形状 dict
（choices/message/tool_calls/usage / 流式统一事件），agent loop 与下游
（消息历史/压缩/审计/DB/前端）零改动；出站 wire 翻译在 build_payload 完成。
内部历史格式恒为 OpenAI 形状（role:tool / content-parts / tool_calls）
——这是 messages DB 存的事实标准，不在 DB 里做协议翻译。

流式统一事件（iter_stream_events 产出，agent._post_chat_stream 消费）：
  {"type": "text_delta", "text": str}
  {"type": "reasoning_delta", "text": str}
  {"type": "tool_delta", "index": int, "id": str, "name": str, "args_frag": str}
  {"type": "usage", "usage": dict}
语音回调（思考流下发/按句提前 TTS）留在 agent 侧按事件分发——协议差异
全部收在本层，回调链路协议无关。
"""
from __future__ import annotations

import json
import re
from typing import Any, Iterable, Iterator, Mapping

__all__ = ["get_protocol", "ChatProtocol", "OpenAIChatProtocol", "AnthropicChatProtocol"]


def get_protocol(api_mode: str) -> "ChatProtocol":
    """按配置 api_mode 选协议实现（未知值回落 openai——宁兼容不拒配）。"""
    mode = (api_mode or "").strip() or "chat_completions"
    if mode in ("anthropic", "anthropic_messages", "claude"):
        return AnthropicChatProtocol()
    return OpenAIChatProtocol()


class ChatProtocol:
    """协议族接口。无状态对象（每次 get_protocol 新建），可安全并发。"""

    name: str = "base"

    def chat_url(self, base_url: str) -> str:
        raise NotImplementedError

    def headers(self, api_key: str) -> dict[str, str]:
        raise NotImplementedError

    def build_payload(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        extra: Mapping[str, Any],
    ) -> dict[str, Any]:
        """内部 OpenAI 形状历史 → 协议 wire payload。

        extra = 家族层 customize_payload 的产出（reasoning/thinking 等
        模型特定字段）+ agent 层公共项（max_tokens 等）。协议层只做
        wire 翻译，不理解字段语义。
        """
        raise NotImplementedError

    def parse_response(self, data: Mapping[str, Any]) -> dict[str, Any]:
        """协议响应 → OpenAI 形状（choices/message/usage）。"""
        raise NotImplementedError

    def stream_request_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """非流式 payload → 流式 payload（协议各自的流式开关/选项）。"""
        raise NotImplementedError

    def iter_stream_events(self, lines: Iterable[str]) -> Iterator[dict[str, Any]]:
        """SSE 行迭代器 → 统一流事件（见模块 docstring 形状表）。"""
        raise NotImplementedError


# ── OpenAI chat/completions（现有 agent 内联逻辑原样收拢，行为零变化）──────


def sanitize_messages_for_wire(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """出站消息线格式不变式：assistant 消息只在确有 tool_calls 时携带该键。

    显式 ``tool_calls: null`` / ``[]`` 会被 DeepSeek 严格校验判为
    "tool_calls 未应答" 直接 400（2026-12-05 tx_routine 197 条长会话实案：
    持久化历史里的存量空壳在回放时打死了整条 wake）。出生端（agent 拼装）
    已改为不产空键；本函数在唯一出站咽喉点把存量与任何来源的脏行一次性
    洗净——清洗是非变异的（不动调用方的列表）。
    """
    out: list[dict[str, Any]] = []
    for m in messages:
        if isinstance(m, dict) and m.get("role") == "assistant" and not m.get("tool_calls"):
            out.append({k: v for k, v in m.items() if k != "tool_calls"})
        else:
            out.append(m)
    return out


class OpenAIChatProtocol(ChatProtocol):
    """OpenAI-compatible chat/completions —— GLM/DeepSeek/StepFun/月之暗面/
    vLLM/ollama/newapi 网关等一整类端点（当前唯一在生产验证的协议族）。"""

    name = "openai"

    def chat_url(self, base_url: str) -> str:
        base = (base_url or "https://api.openai.com/v1").rstrip("/")
        return base if base.endswith("/chat/completions") else f"{base}/chat/completions"

    def headers(self, api_key: str) -> dict[str, str]:
        h = {"Content-Type": "application/json"}
        if api_key:
            h["Authorization"] = f"Bearer {api_key}"
        return h

    def build_payload(self, *, model, messages, tools, extra):
        payload: dict[str, Any] = {
            "model": model,
            "messages": sanitize_messages_for_wire(list(messages or [])),
            "tools": tools,
        }
        payload.update(extra)   # 家族层 reasoning/thinking 等 + agent 公共项
        return payload

    def parse_response(self, data):
        return dict(data)   # OpenAI 响应即内部标准形状

    def stream_request_payload(self, payload):
        return {**payload, "stream": True, "stream_options": {"include_usage": True}}

    def iter_stream_events(self, lines):
        for line in lines:
            if not line or not line.startswith("data:"):
                continue
            raw = line[5:].strip()
            if not raw or raw == "[DONE]":
                continue
            try:
                chunk = json.loads(raw)
            except Exception:
                continue
            if isinstance(chunk.get("usage"), dict):
                yield {"type": "usage", "usage": chunk["usage"]}
            choices = chunk.get("choices") or []
            delta = (choices[0].get("delta") or {}) if choices else {}
            if delta.get("content"):
                yield {"type": "text_delta", "text": delta["content"]}
            rc = delta.get("reasoning_content")
            if isinstance(rc, str) and rc:
                yield {"type": "reasoning_delta", "text": rc}
            for tc in delta.get("tool_calls") or []:
                fn = tc.get("function") or {}
                yield {
                    "type": "tool_delta",
                    "index": int(tc.get("index") or 0),
                    "id": str(tc.get("id") or ""),
                    "name": str(fn.get("name") or ""),
                    "args_frag": fn.get("arguments") if isinstance(fn.get("arguments"), str) else "",
                }


# ── Anthropic messages（Claude 全系；2026-11-07 首版，真机验证后再调档）────


_ANTHROPIC_VERSION = "2023-06-01"
# max_tokens 是 Anthropic 必填项（OpenAI 侧可省）。4096 覆盖常规 L4 回复；
# 长文档生成场景靠 extra.max_tokens 覆盖（配置面后续接 model.max_tokens）。
_ANTHROPIC_MAX_TOKENS = 4096
_DATAURL_RE = re.compile(r"^data:(image/[a-zA-Z0-9.+-]+);base64,(.*)$", re.S)


def _content_parts_to_anthropic(content: Any) -> Any:
    """OpenAI content-parts（text + image_url dataURL）→ Anthropic 块数组。

    纯文本 / None 原样返回（messages 大多数轮次零翻译，prefix cache 不破）。
    """
    if not isinstance(content, list):
        return content
    out: list[dict[str, Any]] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text":
            out.append({"type": "text", "text": str(part.get("text") or "")})
        elif part.get("type") == "image_url":
            url = str((part.get("image_url") or {}).get("url") or "")
            m = _DATAURL_RE.match(url)
            if m:
                out.append({"type": "image", "source": {
                    "type": "base64", "media_type": m.group(1), "data": m.group(2),
                }})
            # 非 dataURL（远程 http 图）Anthropic 不直收——留空由上层提示兜底，
            # 不在协议层做下载（同步 IO + 失败面大，走 sense_image 既有兜底）。
    return out or ""


def _to_anthropic_messages(messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    """内部 OpenAI 形状历史 → (system, anthropic messages)。

    - role:system → 抽出合并为顶层 system（Anthropic 无 system role）
    - assistant.tool_calls → content 块 [{type:"tool_use"}]
    - role:tool 结果 → 并入 user 消息 content [{type:"tool_result"}]
      （连续多条 tool 归一条 user，Anthropic 要求 tool_use 与 tool_result
      相邻成对；本仓历史 shape 是 assistant(tool_calls)+tool* 交替）
    """
    system_parts: list[str] = []
    out: list[dict[str, Any]] = []

    def _last_user() -> dict[str, Any] | None:
        if out and out[-1].get("role") == "user" and isinstance(out[-1].get("content"), list):
            return out[-1]
        return None

    for m in messages:
        role = m.get("role")
        if role == "system":
            c = m.get("content")
            if isinstance(c, str) and c.strip():
                system_parts.append(c)
            continue
        if role == "tool":
            body = str(m.get("content") or "")
            block = {"type": "tool_result", "tool_use_id": str(m.get("tool_call_id") or ""),
                     "content": body}
            lu = _last_user()
            if lu is not None:
                lu["content"].append(block)
            else:
                out.append({"role": "user", "content": [block]})
            continue
        if role == "assistant":
            blocks: list[dict[str, Any]] = []
            txt = m.get("content")
            if isinstance(txt, str) and txt.strip():
                blocks.append({"type": "text", "text": txt})
            elif isinstance(txt, list):
                parts = _content_parts_to_anthropic(txt)
                if isinstance(parts, list):
                    blocks.extend(parts)
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") or {}
                args_raw = fn.get("arguments")
                try:
                    args = json.loads(args_raw) if isinstance(args_raw, str) else (args_raw or {})
                except Exception:
                    args = {"_raw": str(args_raw)}
                blocks.append({"type": "tool_use", "id": str(tc.get("id") or ""),
                               "name": str(fn.get("name") or ""), "input": args})
            if blocks:
                out.append({"role": "assistant", "content": blocks})
            continue
        # user：纯文本原样（prefix cache 不破）；content-parts 翻译图片
        out.append({"role": "user", "content": _content_parts_to_anthropic(m.get("content"))})
    # Anthropic 硬约束：首条消息必须 user。本仓伪工具注入（_sys_tool_call，
    # 2026-11-07 zhp 点名"sys 伪工具注入影响协议支持面"）以 assistant 开头
    # （content=None+tool_calls）——会话历史开头是注入对时 wire 首条即
    # assistant → 400。前置最小占位 user，语义无损。
    if out and out[0].get("role") != "user":
        out.insert(0, {"role": "user", "content": "(session start)"})
    return "\n\n".join(system_parts), out


def _tools_to_anthropic(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for t in tools or []:
        fn = t.get("function") or {}
        out.append({
            "name": str(fn.get("name") or ""),
            "description": str(fn.get("description") or ""),
            "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
        })
    return out


class AnthropicChatProtocol(ChatProtocol):
    """Anthropic messages API —— Claude 全系（BYOK 用户自带 Anthropic key）。

    扩展思考经 extra.thinking（家族层 ClaudeProvider 组装）透传；启用时
    temperature 等采样参数不可同传（API 约束），家族层负责剔除。
    """

    name = "anthropic"

    def chat_url(self, base_url: str) -> str:
        base = (base_url or "https://api.anthropic.com").rstrip("/")
        base = base[:-3] if base.endswith("/v1") else base
        return f"{base}/v1/messages"

    def headers(self, api_key: str) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "x-api-key": api_key or "",
            "anthropic-version": _ANTHROPIC_VERSION,
        }

    def build_payload(self, *, model, messages, tools, extra):
        system, msgs = _to_anthropic_messages(messages)
        payload: dict[str, Any] = {
            "model": model,
            "max_tokens": _ANTHROPIC_MAX_TOKENS,
            "messages": msgs,
        }
        if system:
            payload["system"] = system
        wire_tools = _tools_to_anthropic(tools)
        if wire_tools:
            payload["tools"] = wire_tools
        payload.update(extra)
        return payload

    def parse_response(self, data):
        blocks = data.get("content") or []
        text_parts: list[str] = []
        reasoning = ""
        tool_calls: list[dict[str, Any]] = []
        for b in blocks:
            if not isinstance(b, dict):
                continue
            bt = b.get("type")
            if bt == "text":
                text_parts.append(str(b.get("text") or ""))
            elif bt == "thinking":
                reasoning += str(b.get("thinking") or "")
            elif bt == "tool_use":
                tool_calls.append({
                    "id": str(b.get("id") or ""),
                    "type": "function",
                    "function": {
                        "name": str(b.get("name") or ""),
                        "arguments": json.dumps(b.get("input") or {}, ensure_ascii=False),
                    },
                })
        message: dict[str, Any] = {"role": "assistant", "content": "".join(text_parts)}
        if reasoning:
            message["reasoning_content"] = reasoning
        if tool_calls:
            message["tool_calls"] = tool_calls
        u = data.get("usage") or {}
        usage = {
            "prompt_tokens": u.get("input_tokens") or 0,
            "completion_tokens": u.get("output_tokens") or 0,
            "total_tokens": (u.get("input_tokens") or 0) + (u.get("output_tokens") or 0),
        }
        finish = "tool_calls" if tool_calls or data.get("stop_reason") == "tool_use" else "stop"
        return {"choices": [{"message": message, "finish_reason": finish}], "usage": usage}

    def stream_request_payload(self, payload):
        return {**payload, "stream": True}

    def iter_stream_events(self, lines):
        # Anthropic SSE：event: X + data: {...} 成对；解析只认 data 行（event
        # 名与 data.type 双保险）。块序：text/thinking 增量走 content_block_delta，
        # tool_use 的 id/name 在 content_block_start、参数碎片在 input_json_delta。
        slots: dict[int, dict[str, str]] = {}
        cur_tool_idx = -1
        for line in lines:
            if not line or not line.startswith("data:"):
                continue
            raw = line[5:].strip()
            if not raw:
                continue
            try:
                ev = json.loads(raw)
            except Exception:
                continue
            etype = ev.get("type")
            if etype == "message_start":
                u = (ev.get("message") or {}).get("usage") or {}
                if u:
                    yield {"type": "usage", "usage": {
                        "prompt_tokens": u.get("input_tokens") or 0,
                        "completion_tokens": u.get("output_tokens") or 0,
                    }}
            elif etype == "content_block_start":
                cb = ev.get("content_block") or {}
                if cb.get("type") == "tool_use":
                    cur_tool_idx = int(ev.get("index") or 0)
                    slots[cur_tool_idx] = {
                        "id": str(cb.get("id") or ""),
                        "name": str(cb.get("name") or ""),
                        "arguments": "",
                    }
                    yield {"type": "tool_delta", "index": cur_tool_idx,
                           "id": slots[cur_tool_idx]["id"],
                           "name": slots[cur_tool_idx]["name"], "args_frag": ""}
            elif etype == "content_block_delta":
                d = ev.get("delta") or {}
                dt = d.get("type")
                if dt == "text_delta":
                    yield {"type": "text_delta", "text": str(d.get("text") or "")}
                elif dt == "thinking_delta":
                    yield {"type": "reasoning_delta", "text": str(d.get("thinking") or "")}
                elif dt == "input_json_delta":
                    idx = int(ev.get("index") or cur_tool_idx)
                    frag = str(d.get("partial_json") or "")
                    slot = slots.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                    slot["arguments"] += frag
                    yield {"type": "tool_delta", "index": idx, "id": slot["id"],
                           "name": slot["name"], "args_frag": frag}
            elif etype == "message_delta":
                u = ev.get("usage") or {}
                if u:
                    yield {"type": "usage", "usage": {
                        "prompt_tokens": u.get("input_tokens") or 0,
                        "completion_tokens": u.get("output_tokens") or 0,
                    }}
