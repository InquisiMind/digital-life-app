"""渠道适配器（toolcall_adapters）回归——用咨询5 生产实测的畸形样本锁定恢复行为。

样本全部来自 2026-11-02 真实故障（NewAPI glm-5.3 渠道把 GLM 原生
<arg_key>/<arg_value> 文本协议漏进 function.name）。
"""

from __future__ import annotations

import json

from infrastructure.ai.toolcall_adapters import normalize_inbound_tool_calls


def _tc(name: str, arguments: str = "{}") -> dict:
    return {"id": "call_x", "type": "function",
            "function": {"name": name, "arguments": arguments}}


def test_recovers_tool_name_and_kv_params():
    out = normalize_inbound_tool_calls(
        [_tc("deck_gallery</arg_value>limit=10</arg_value>property1744076393239</arg_value>")])
    assert out[0]["function"]["name"] == "deck_gallery"
    args = json.loads(out[0]["function"]["arguments"])
    assert args["limit"] == 10  # 值按 JSON 解析，保持类型


def test_recovers_json_valued_param():
    out = normalize_inbound_tool_calls(
        [_tc("project_order</arg_value>details={}</arg_value>")])
    assert out[0]["function"]["name"] == "project_order"
    assert json.loads(out[0]["function"]["arguments"]) == {"details": {}}


def test_recovers_multiline_json_param():
    out = normalize_inbound_tool_calls(
        [_tc("api_request</arg_value>spec={}\n</arg_value>")])
    assert out[0]["function"]["name"] == "api_request"
    assert json.loads(out[0]["function"]["arguments"]) == {"spec": {}}


def test_recovers_plain_name_without_params():
    out = normalize_inbound_tool_calls([_tc("task_list</arg_value>")])
    assert out[0]["function"]["name"] == "task_list"
    assert json.loads(out[0]["function"]["arguments"]) == {}


def test_clean_toolcall_untouched():
    good = _tc("task_list", '{"limit": 5}')
    out = normalize_inbound_tool_calls([good])
    assert out == [good]


def test_non_dict_entry_untouched():
    out = normalize_inbound_tool_calls(["not-a-dict", _tc("x</arg_value>")])
    assert out[0] == "not-a-dict"
    assert out[1]["function"]["name"] == "x"


def test_none_like_empty_arguments_still_valid():
    out = normalize_inbound_tool_calls([_tc("project_info</arg_value>")])
    # 工具名恢复即可执行——缺参由工具执行报错回灌，模型自愈重试
    assert out[0]["function"]["name"] == "project_info"
    assert json.loads(out[0]["function"]["arguments"]) == {}
