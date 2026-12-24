"""token 估算：图片不数字符（2026-12-24 根修）。

旧口径对 content parts 直接 str() 数长度——base64 的 `data:image/jpeg;base64,…`
被当正文数字符：真机一张 1024x663 截图 base64 ≈19 万字符 → 折算 8.6 万 token，
而模型实际只按 ≈1000 token 计（拿真机 usage 反推：9 张图 真实 prompt_tokens
29211、纯文字估 22766 → 每张 716；另一批 8 张反推 1208~1302）。

后果（2026-12-24 09:19 实案）：一挂截图就每轮判「超预算」→ 兜底阀把历史砍到
50 条（payload 恒为 51 条），流水块、经历流、待办面板全被剃掉。本文件锁：
  1. 图片按张计固定值，不随 base64 长度变；
  2. 正文仍按字数（不能被改坏）；
  3. 老口径会误触发压缩的场景，新口径不触发。
"""
from __future__ import annotations

import json

from infrastructure.ai.agent import AIAgent


def _agent(threshold: int = 180_000):
    agent = AIAgent.__new__(AIAgent)
    agent._get_compression_threshold = lambda: threshold
    agent.session_id = "sess-img-est"
    return agent


def _img_msg(n_images: int, b64_chars: int = 190_000) -> dict:
    parts: list = [{"type": "text", "text": "看这张图"}]
    for _ in range(n_images):
        parts.append({"type": "image_url",
                      "image_url": {"url": "data:image/jpeg;base64," + "A" * b64_chars}})
    return {"role": "user", "content": parts}


def test_image_counted_per_image_not_by_base64_length():
    """9 张 × 19 万字符 base64：按旧口径 77 万 token，新口径只 ≈9 千。"""
    agent = _agent()
    est = agent._est_tokens([_img_msg(9)])
    assert est <= 12_000, f"9 张图估算 {est}，应当是一张一千量级（真机实测 ≈716~1302）"
    # 再拉长 base64 一倍，估算不许跟着涨
    est2 = agent._est_tokens([_img_msg(9, b64_chars=380_000)])
    assert est2 == est, "图片 token 不该随 base64 字符数变化"


def test_text_still_counted_by_chars():
    """正文仍按字数算（图片修法不能把文字口径带坏）。"""
    agent = _agent()
    one = [{"role": "user", "content": "中" * 1800}]
    two = [{"role": "user", "content": "中" * 3600}]
    assert agent._est_tokens(two) == agent._est_tokens(one) * 2


def test_mixed_content_sums_text_and_images():
    """parts 里的文字与图片各算各的、相加。"""
    agent = _agent()
    text_only = {"role": "user", "content": [{"type": "text", "text": "字" * 1800}]}
    with_img = {"role": "user", "content": [
        {"type": "text", "text": "字" * 1800},
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + "A" * 100_000}},
    ]}
    diff = agent._est_tokens([with_img]) - agent._est_tokens([text_only])
    assert diff == AIAgent._IMAGE_TOKEN_EST, f"图应恰好贡献 {AIAgent._IMAGE_TOKEN_EST} token，实际 {diff}"


def test_screenshot_wake_no_longer_blows_the_budget():
    """真机 09:19 那一份的形态：9 张图 + 4 万字符正文 → 不再超 15 万余量。"""
    agent = _agent()
    msgs = [_img_msg(1, 190_000) for _ in range(9)]
    msgs.append({"role": "user", "content": "字" * 40_000})
    est = agent._est_tokens(msgs)
    assert est < 60_000, f"实际 {est}，应当远低于预算"


def test_tool_call_args_still_counted():
    """args 口径保持（2026-12-08 加的那条不能被带坏）。"""
    agent = _agent()
    plain = [{"role": "user", "content": "x" * 1800}]
    with_args = [{"role": "assistant", "content": None,
                  "tool_calls": [{"id": "call_-1", "type": "function",
                                  "function": {"name": "execute_code",
                                               "arguments": "c" * 1800}}]}]
    assert agent._est_tokens(with_args) >= agent._est_tokens(plain)


# ── 图片不常驻（2026-12-24 zhp「画面只有实时有用」）────────────────────

def _img_parts(n: int, tag: str) -> list:
    return [{"type": "text", "text": f"事件 {tag}"}] + [
        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{tag}{i}"}}
        for i in range(n)
    ]


def test_retire_keeps_only_recent_images():
    """留最近 2 张真图，更早的换文字占位。"""
    agent = _agent()
    msgs = [
        {"role": "user", "content": _img_parts(1, "a"), "_img_ids": ["local:a"]},
        {"role": "assistant", "content": "", "tool_calls": []},
        {"role": "user", "content": _img_parts(1, "b"), "_img_ids": ["local:b"]},
        {"role": "assistant", "content": "", "tool_calls": []},
        {"role": "user", "content": _img_parts(1, "c"), "_img_ids": ["local:c"]},
    ]
    payload = {"messages": msgs}
    agent._retire_old_images(payload)
    def has_img(m):
        c = m.get("content")
        return isinstance(c, list) and any(
            isinstance(p, dict) and p.get("type") == "image_url" for p in c)
    assert not has_img(msgs[0]), "最老的那张必须收起"
    assert has_img(msgs[2]) and has_img(msgs[4]), "最近两张保留真图"
    # 占位里带可召回的 id 与「怎么重看」
    text = str(msgs[0]["content"])
    assert "画面已收起" in text and "local:a" in text and "sense_image" in text


def test_retire_noop_when_within_limit():
    """只有 1~2 张时一个字都不许改（前缀缓存友好）。"""
    agent = _agent()
    msgs = [{"role": "user", "content": _img_parts(1, "a")},
            {"role": "user", "content": _img_parts(1, "b")}]
    before = json.dumps(msgs, ensure_ascii=False)
    agent._retire_old_images({"messages": msgs})
    assert json.dumps(msgs, ensure_ascii=False) == before


def test_retire_keeps_text_of_retired_message():
    """收起图但保留那条消息的正文（事件文本不能丢）。"""
    agent = _agent()
    msgs = [{"role": "user", "content": _img_parts(1, "a"), "_img_ids": ["local:a"]},
            {"role": "user", "content": _img_parts(1, "b")},
            {"role": "user", "content": _img_parts(1, "c")}]
    agent._retire_old_images({"messages": msgs})
    assert "事件 a" in str(msgs[0]["content"]), "正文必须留着"
