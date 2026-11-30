"""对话通道路由（FR-019~FR-025）：通道存客观原话，路由按人发份。

每个听者只拿到自己听得到的那一份（FR-025）；路由本身是纯函数，
service.py 负责「客观原话入库 + 各人收件箱分发」的持久化部分。
"""

from __future__ import annotations

from typing import Any

import town.world.degrade as degrade
import town.world.distance as distance

VOICE_NORMAL = "normal"
VOICE_WHISPER = "whisper"
VOICE_SHOUT = "shout"


def route(utt: dict[str, Any], speaker_loc: dict, listeners: dict[str, dict],
          target_rid: str = "") -> dict[str, dict[str, Any]]:
    """一句话 → {听者 rid: 听到的内容}。

    utt: {seq, speaker_rid, speaker_name, mode, text}
    speaker_loc / listeners: {rid: 地点 dict（含 x,y,name）}；speaker 不在 listeners 里。
    target_rid: 压低声音的指定对象（只有他听得清，FR-024）。
    """
    mode = utt.get("mode") or VOICE_NORMAL
    out: dict[str, dict[str, Any]] = {}
    for rid, loc in listeners.items():
        if rid == utt.get("speaker_rid"):
            continue  # 自己的话不入自己的收件箱
        dist = distance.distance(speaker_loc, loc)
        if mode == VOICE_WHISPER:
            if rid == target_rid:
                out[rid] = _heard(utt, "clear", loc, "（压低声音）")
            elif dist <= distance.CLEAR:
                out[rid] = {"clarity": "notice", "origin": loc.get("name", ""),
                            "text": degrade.whisper_notice(utt.get("speaker_name", "")),
                            "hint": ""}
            continue
        level = distance.clarity(dist, mode)
        if level == distance.CLARITY_CLEAR:
            out[rid] = _heard(utt, "clear", loc, "（喊出来的）" if mode == VOICE_SHOUT else "")
        elif level == distance.CLARITY_FUZZY:
            out[rid] = _heard(utt, "fuzzy", loc, "")
        elif level == distance.CLARITY_SOUND:
            out[rid] = {"clarity": "sound", "origin": loc.get("name", ""),
                        "text": degrade.sound_only(loc.get("name", "")), "hint": ""}
        # none：听不到就什么都不给（FR-025）
    return out


def _heard(utt: dict[str, Any], clarity: str, loc: dict, suffix: str) -> dict[str, Any]:
    text = utt.get("text", "")
    if clarity == "fuzzy":
        text = degrade.degrade(text, int(utt.get("seq", 0)), loc.get("name", ""))
        hint = "听不清，走近才能听清"
    else:
        hint = ""
    return {"clarity": clarity, "origin": loc.get("name", ""),
            "text": f"{text}{suffix}".strip(), "hint": hint}
