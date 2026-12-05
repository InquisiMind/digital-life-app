"""send_message 多通道扇出测试。

验证 channel 参数（字符串/数组统一）的扇出语义（mock _express_one，不触网络）：
  - channel 缺省/字符串 → 单通道原路径透传
  - channel 数组 → 依次扇出，汇总结果
  - 任一通道被拦截（sent=False + 拦截上下文）→ 中止剩余 + 返回拦截原语
  - 普通发送失败 → 不影响其他通道继续
"""
from __future__ import annotations

import json
from unittest.mock import patch

from interfaces.tools import action_tools as at


def _run(args):
    out = at._handle_send_message(args, session_id="test-sess")
    return json.loads(out) if isinstance(out, str) else out


def test_no_channel_goes_single_path():
    """缺省 channel → 直接调 _express_one（单通道原路径）。"""
    with patch.object(at, "_express_one", return_value='{"sent": true, "channel": "x"}') as m:
        out = _run({"text": "hi", "channel": "feishu:dm:ou_1"})
        m.assert_called_once()
        assert out["sent"] is True


def test_channel_string_treated_as_single():
    with patch.object(at, "_express_one", return_value='{"sent": true}') as m:
        _run({"text": "hi", "channel": "voice:speaker"})
        m.assert_called_once()


def test_multi_channel_fanout_all_ok():
    """两个通道都成功 → 汇总 sent + 顺序扇出。"""
    calls = []

    def fake(args, channel, **ctx):
        calls.append(channel)
        return json.dumps({"sent": True, "channel": channel})

    with patch.object(at, "_express_one", side_effect=fake):
        out = _run({"text": "hi", "channel": ["voice:speaker", "feishu:dm:ou_1"]})
    assert calls == ["voice:speaker", "feishu:dm:ou_1"]
    assert out["sent"] is True and out["multi"] is True
    assert len(out["results"]) == 2


def test_interception_aborts_remaining_channels():
    """第一个通道被拦截 → 剩余通道不发（拦截有事件消费副作用）。"""
    calls = []

    def fake(args, channel, **ctx):
        calls.append(channel)
        if channel == "voice:speaker":
            return json.dumps({"sent": False, "recent_chat_log": "...", "result_summary": "有未读"})
        return json.dumps({"sent": True, "channel": channel})

    with patch.object(at, "_express_one", side_effect=fake):
        out = _run({"text": "hi", "channel": ["voice:speaker", "feishu:dm:ou_1", "feishu:group:oc_2"]})
    assert calls == ["voice:speaker"]  # 只发了第一个
    assert out["sent"] is False
    assert out.get("recent_chat_log")  # 拦截上下文保留（模型要重写）
    assert out["aborted_channels"] == ["feishu:dm:ou_1", "feishu:group:oc_2"]


def test_send_failure_does_not_block_others():
    """第一个通道普通失败（非拦截）→ 后续通道继续发。"""
    calls = []

    def fake(args, channel, **ctx):
        calls.append(channel)
        if channel == "voice:speaker":
            return json.dumps({"sent": False, "error": "TTS down"})
        return json.dumps({"sent": True, "channel": channel})

    with patch.object(at, "_express_one", side_effect=fake):
        out = _run({"text": "hi", "channel": ["voice:speaker", "feishu:dm:ou_1"]})
    assert calls == ["voice:speaker", "feishu:dm:ou_1"]
    assert out["sent"] is True  # 有一路成功
    assert "1/2" in out["result_summary"]


def test_channel_arg_passed_per_iteration():
    """扇出时每轮把对应的 channel 传给 _express_one。"""
    seen = []

    def fake(args, channel, **ctx):
        seen.append((args.get("channel"), channel))
        return json.dumps({"sent": True})

    with patch.object(at, "_express_one", side_effect=fake):
        _run({"text": "hi", "channel": ["voice:speaker", "feishu:group:oc_1"]})
    # 每轮 args.channel 与传入 channel 一致
    assert seen == [("voice:speaker", "voice:speaker"),
                    ("feishu:group:oc_1", "feishu:group:oc_1")]


def test_multi_fanout_carries_format_summary():
    """T023：channel 数组扇出时汇总带 format；非法取值归一并注记；
    每轮传给 _express_one 的 args.format 已归一（通道分支吃归一值）。"""
    with patch.object(at, "_express_one", return_value='{"sent": true}') as m:
        out = _run({"text": "hi", "format": "html",
                    "channel": ["voice:speaker", "feishu:dm:ou_1"]})
    assert out["sent"] is True and out["multi"] is True
    assert out["format"] == "text", "非法取值汇总必须归一为 text"
    assert "html" in out.get("format_note", "")
    assert m.call_args_list[0][0][0]["format"] == "text"
    assert m.call_args_list[1][0][0]["format"] == "text"


def test_retired_params_no_longer_in_schema():
    """chat_id/kind/channels/mention_user_ids 退役：schema 不再声明。
    007 切片B/T020：format 入列且排在 text 之前（流式嗅探靠「格式先于正文」）。"""
    schema = at.registry._tools["send_message"].schema
    props = list(schema["parameters"]["properties"].keys())
    assert set(props) == {"format", "text", "channel", "attachments", "wait_reply"}
    assert props.index("format") < props.index("text")
    fmt = schema["parameters"]["properties"]["format"]
    assert fmt.get("default") == "text"
    assert "只显示不朗读" in fmt["description"]
    # 主描述带通道矩阵（FR-004）：微信只收 text
    assert "微信只收 text" in schema["description"]


def test_at_name_in_text_teaching():
    """@名字 用法住在 text 参数说明里。"""
    schema = at.registry._tools["send_message"].schema
    assert "@名字" in schema["parameters"]["properties"]["text"]["description"]
