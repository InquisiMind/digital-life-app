"""轨迹：内存里的环、写文件的逐行 JSON。"""

from __future__ import annotations

import json

from wechat_perception.trace import JsonlTrace, MemoryTrace, trace_event


def test_memory_trace_keeps_only_the_last_events() -> None:
    trace = MemoryTrace(limit=3)
    for i in range(5):
        trace.record({"op": f"call-{i}"})
    assert [event["op"] for event in trace.events] == ["call-2", "call-3", "call-4"]


def test_trace_event_has_a_timestamp_and_the_fields(tmp_path) -> None:
    first = trace_event("layout", ok=True, source="ax")
    second = trace_event("layout", ok=False)
    assert 0 < first["ts"] <= second["ts"]
    assert first["op"] == "layout" and first["ok"] is True and first["source"] == "ax"

    path = tmp_path / "logs" / "trace.jsonl"
    sink = JsonlTrace(path)
    sink.record(first)
    sink.record({"op": "box", "box": (1.0, 2.0)})
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [event["op"] for event in lines] == ["layout", "box"]
    assert lines[1]["box"] == [1.0, 2.0]
