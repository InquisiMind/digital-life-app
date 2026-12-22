"""定位解析器——格式鲁棒性回归（2026-12-21 bench 实测的各家输出形态）。"""
from desktopctl.grounding import parse_element


def test_plain_json():
    assert parse_element('{"found":true,"x":985,"y":25,"w":22,"h":22}') == (985.0, 25.0, 22.0, 22.0)


def test_json_in_fences_and_prose():
    t = '好的。\n```json\n{"x": 500, "y": 300}\n```\n以上。'
    assert parse_element(t) == (500.0, 300.0, 24.0, 24.0)


def test_found_false():
    assert parse_element('{"found":false}') is None
    assert parse_element('我觉得 {"found": false}') is None


def test_think_strip():
    t = '<think>先看右上角…坐标 3.14 处</think>{"x":12,"y":34,"w":2,"h":2}'
    assert parse_element(t) == (12.0, 34.0, 2.0, 2.0)


def test_box_tokens():
    assert parse_element('<|begin_of_box|>[100,200,300,400]<|end_of_box|>') == (200.0, 300.0, 200.0, 200.0)


def test_bbox_fallback():
    assert parse_element('坐标范围 [10, 20, 110, 70]') == (60.0, 45.0, 100.0, 50.0)


def test_two_number_fallback():
    assert parse_element('中心点大约是 (512, 384)') == (512.0, 384.0, 24.0, 24.0)


def test_garbage_returns_none():
    assert parse_element('我找不到这个目标。') is None
    assert parse_element('') is None
