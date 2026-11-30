"""一句话生成世界规格（FR-003/FR-004）：提示词 → 模型出 YAML → 校验 → 带错重试 ≤3。

凭据在模块配置（config.py）；与引擎同款 OpenAI 兼容 chat completions。
模型只输出 YAML——它提议，schema 裁决。
"""

from __future__ import annotations

import json
import urllib.request
from typing import Any

import town.config as config
from town.spec import loader, schema

_MAX_RETRIES = 3

_SYSTEM_PROMPT = """你是世界设定生成器。根据用户的一句话设定与居民数，输出一份完整的世界规格 YAML。

硬性要求：
1. 只输出 YAML，不要输出任何解释、代码围栏或多余文字。
2. 顶层键：id, name, logline, backstory, rules, locations, stats, stages, endings, residents, world_events。
3. id 一律小写字母数字下划线（如 xiwang、lin）。
4. locations 每项含 id/name/description/x/y；坐标是平面坐标（距离决定谁能听清谁）。
5. stats 是全小镇共享的世界值（如 threat/stability/seal），含 id/name/init(0-100)。
6. stages 依序给出条件 when（引用世界值 id、day、phase）；endings 按优先级排列（先满足先生效）。
7. 每个居民必须有：id/name/role/home(地点id)/public_story/secret_story/combat{atk,def}/relations/schedule（dawn,morning,afternoon,dusk,night 五个时段，每段含 at(地点id)+doing）/tools（专项动作，含 at/when/cost/effects）/triggers（when+headline+body）。
8. 主线角色（如魔王、勇者）额外有 path：有序步骤，每步 {when, intent}，intent 是只有该角色自己知道的行动意图。
9. effects 写法：驱动力/情绪直接用键名（satiety/energy/health/social/joy/anger/fear/sorrow），世界值用 world.<id>，个人数值直接用键（如 atk、def、自定义进度值）。数值带符号，如 {"energy": -15, "world.threat": 4}。
10. 条件可用的名字：世界值 id、day、phase、stage、loc、satiety、energy、health、social、joy、anger、fear、sorrow、该居民自己的 stats/combat 键、coin；函数 at('地点id')、flag('旗名')。
11. 内容要有戏剧性：背景故事完整、居民各有性格与秘密、魔王有完整的行动路径。"""


def generate(sentence: str, resident_count: int) -> tuple[dict | None, list[str]]:
    """一句话 → 校验通过的规格（或失败原因列表，FR-004）。"""
    if not config.llm_api_key():
        return None, ["未配置模型凭据（TOWN_LLM_API_KEY 或 modules/town/config.yaml llm_api_key）"]
    user_text = (
        f"设定：{sentence}\n居民数：{resident_count}\n"
        "请输出完整的世界规格 YAML。"
    )
    feedback = ""
    last_errors: list[str] = []
    for attempt in range(1, _MAX_RETRIES + 1):
        prompt = user_text if not feedback else (
            f"{user_text}\n\n你上一次的输出未通过校验，错误如下，请修正后重新输出完整 YAML：\n"
            + "\n".join(f"- {e}" for e in last_errors[:12]))
        text = _chat(prompt)
        if text is None:
            return None, ["模型请求失败（检查 TOWN_LLM_API_KEY / 网络）"]
        spec, errors = loader.validate_text(_strip_fence(text))
        if spec is not None:
            return spec, []
        last_errors = errors
        feedback = "retry"
    return None, last_errors


def _strip_fence(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else text
        if text.rstrip().endswith("```"):
            text = text.rstrip()[:-3]
    return text.strip()


def _chat(user_text: str) -> str | None:
    body = json.dumps({
        "model": config.llm_model(),
        "messages": [{"role": "system", "content": _SYSTEM_PROMPT},
                     {"role": "user", "content": user_text}],
        "temperature": 0.8,
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        config.llm_base_url().rstrip("/") + "/chat/completions", data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", f"Bearer {config.llm_api_key()}")
    try:
        with urllib.request.urlopen(req, timeout=120.0) as resp:
            data = json.loads(resp.read())
        return ((data.get("choices") or [{}])[0].get("message") or {}).get("content")
    except Exception:  # noqa: BLE001 — 网络/配额问题统一按生成失败
        return None
