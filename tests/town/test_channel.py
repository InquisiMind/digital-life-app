"""T010：对话通道路由（FR-020/021/023/024/025）。"""

import town.world.speech as speech


def _loc(name, x, y):
    return {"id": name, "name": name, "x": x, "y": y}


def test_route_by_distance():
    utt = {"seq": 1, "speaker_rid": "lin", "speaker_name": "林语",
           "mode": speech.VOICE_NORMAL, "text": "今晚八点在酒馆见"}
    square, tavern, forest, far = _loc("广场", 0, 0), _loc("酒馆", 0.9, 0.2), _loc("黑森林", 2.0, 1.0), _loc("远方", 9, 9)
    out = speech.route(utt, square, {"kai": tavern, "roan": forest, "pip": far})
    assert out["kai"]["clarity"] == "clear" and out["kai"]["text"] == "今晚八点在酒馆见"   # 近=原话
    assert out["roan"]["clarity"] == "fuzzy" and "隐约听到黑森林" in out["roan"]["text"]  # 中=残话+来处
    assert out["roan"]["hint"] == "听不清，走近才能听清"                                   # FR-022/FR-030
    assert "pip" not in out                                                               # 远=听不到（FR-025）


def test_whisper_only_target_hears():
    utt = {"seq": 2, "speaker_rid": "val", "speaker_name": "瓦尔",
           "mode": speech.VOICE_WHISPER, "text": "今晚子时墓园见"}
    same = _loc("杂货铺", 0, 0)
    other = _loc("酒馆", 1.0, 0.2)   # 距离 >1.0 的同他人
    out = speech.route(utt, same, {"pip": same, "kai": same, "lin": other}, target_rid="pip")
    assert out["pip"]["clarity"] == "clear" and "墓园" in out["pip"]["text"]     # 指定对象听得清
    assert out["kai"] == {"clarity": "notice", "origin": "杂货铺",
                          "text": "瓦尔在低声说话，你听不清内容", "hint": ""}   # 同地旁人只见「低声说话」
    assert "lin" not in out                                                      # 更远的人什么都不知道


def test_shout_reaches_far():
    utt = {"seq": 3, "speaker_rid": "lin", "speaker_name": "林语",
           "mode": speech.VOICE_SHOUT, "text": "大家快到广场集合！"}
    square, far = _loc("广场", 0, 0), _loc("远方", 4.5, 0.5)   # 平常听不到的距离
    out = speech.route(utt, square, {"mira": far})
    assert out["mira"]["clarity"] in ("clear", "fuzzy", "sound")   # 喊传得更远（FR-024）


def test_speaker_self_excluded():
    utt = {"seq": 4, "speaker_rid": "lin", "speaker_name": "林语",
           "mode": speech.VOICE_NORMAL, "text": "自言自语"}
    loc = _loc("广场", 0, 0)
    out = speech.route(utt, loc, {"lin": loc})
    assert out == {}
