"""占位符降质（FR-021/FR-022/SC-005）：确定、可复现，不依赖模型。

以话语序号为种子：模糊档每个非标点字符以 0.4 概率保留，数字换成「几」，
被挖掉的连续字符合并为「……」，加「隐约听到{来处}有人好像在说：」前缀。
同一句话同一距离的降质结果 100% 一致（SC-005）。
"""

from __future__ import annotations

import random
import re

import town.world.distance as distance

KEEP_P = 0.35
_PUNCT = re.compile(r"[\s，。！？、；：…·,.!?;:\"'“”‘’（）()\[\]【】《》<>-]")


def degrade(text: str, seq: int, origin_name: str) -> str:
    """清晰度 fuzzy 档的降质。seq=话语序号（种子）；origin_name=来处地名。"""
    rng = random.Random(int(seq))
    out: list[str] = []
    for ch in text:
        if _PUNCT.fullmatch(ch):
            out.append("…")
        elif ch.isdigit():
            out.append("几" if rng.random() < KEEP_P else "…")
        elif rng.random() < KEEP_P:
            out.append(ch)
        else:
            out.append("…")
    body = re.sub(r"…{2,}", "……", "".join(out)).strip("…")
    return f"隐约听到{origin_name}有人好像在说：{body}（走近能听清）"


def sound_only(origin_name: str) -> str:
    """sound 档：只有声音，没有内容（SC-005 远处内容为 0）。"""
    return f"{origin_name}方向传来模糊的声音，听不出说了什么"


def whisper_notice(speaker_name: str) -> str:
    """压低声音时，同地点旁人只知「在低声说话」（FR-024）。"""
    return f"{speaker_name}在低声说话，你听不清内容"
