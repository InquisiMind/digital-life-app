"""模拟人打字：计划怎么打（plan）和照着打（Typist）。

跑法见 conftest.py。全部用注入的假件：不碰微信、不真睡。
"""

from __future__ import annotations

import random

import pytest
from desktop_operator.errors import OperatorError
from desktop_operator.human_typing import Typist, plan


def replay(text: str, seed: int) -> str:
    """按计划走一遍栈式回放，返回最终落进框里的内容。"""
    buffer = ""
    for kind, payload in plan(text, rng=random.Random(seed)):
        if kind == "type":
            buffer += str(payload)
        else:
            buffer = buffer[: len(buffer) - int(payload)]
    return buffer


def test_the_plan_retypes_what_it_backtracks_so_the_text_survives() -> None:
    text = "小满联调测试：这是我通过「Mac 电脑操作」发出的消息，请忽略。"
    for seed in range(30):
        assert replay(text, seed) == text, seed  # 退回重打不打折：打完还是原文


def test_the_plan_is_reproducible_and_backtracks_sometimes() -> None:
    text = "你好，这是一条会分段输入、偶尔退回几个字再补上的测试消息。"
    a = plan(text, rng=random.Random(7))
    assert a == plan(text, rng=random.Random(7))
    assert any(kind == "delete" for kind, _ in a)  # 种子 7 确实会退回
    assert all(0 < len(str(p)) <= 4 for k, p in a if k == "type")  # 一次只落两到四个字
    assert all(1 <= int(p) <= 3 for k, p in a if k == "delete")


def test_an_empty_text_plans_nothing_and_a_single_char_plans_one_step() -> None:
    assert plan("", rng=random.Random(1)) == []
    steps = plan("好", rng=random.Random(1))
    assert steps == [("type", "好")]


class _Field:
    """一个假的输入框：记下经过，能查当前内容。"""

    def __init__(self, *, keystrokes_work: bool = True) -> None:
        self.value = ""
        self.keystrokes_work = keystrokes_work
        self.typed_chunks: list[str] = []
        self.deletes = 0
        self.sets = 0

    def type_chunk(self, chunk: str) -> None:
        self.typed_chunks.append(chunk)
        if self.keystrokes_work:
            self.value += chunk

    def delete(self, n: int) -> None:
        self.deletes += n
        if self.keystrokes_work:
            self.value = self.value[:-n]

    def set_field(self, value: str) -> None:
        self.sets += 1
        self.value = value


def _typist(field: _Field, *, rng: random.Random, sleeps: list[float] | None = None,
            check: object = None) -> Typist:
    return Typist(
        set_field=field.set_field,
        read_value=lambda: field.value,
        type_chunk=field.type_chunk,
        delete_chars=field.delete,
        sleep=(lambda s: sleeps.append(s) if sleeps is not None else None),  # type: ignore[misc]
        rng=rng,
        check=check,  # type: ignore[arg-type]
    )


def test_typing_lands_by_keystrokes_and_the_field_ends_up_with_the_text() -> None:
    field = _Field()
    result = _typist(field, rng=random.Random(3)).type_text("分段输入的一句话")
    assert result == "分段输入的一句话" and field.value == result
    assert field.typed_chunks and field.sets == 0  # 全程走的是真按键


def test_when_keystrokes_are_ignored_it_falls_back_to_setting_the_value() -> None:
    field = _Field(keystrokes_work=False)
    result = _typist(field, rng=random.Random(3)).type_text("微信不认字符键也要打得进去")
    assert result == "微信不认字符键也要打得进去" and field.value == result
    assert field.sets > 0  # 第一段读回对不上后换了写值


def test_typing_sleeps_between_steps_and_never_really_waits_here() -> None:
    field = _Field()
    sleeps: list[float] = []
    _typist(field, rng=random.Random(3), sleeps=sleeps).type_text("有节奏的一段话")
    assert len(sleeps) >= 4 and all(0 < s < 0.2 for s in sleeps)


def test_the_stop_check_fires_between_steps_and_the_error_carries_the_prefix() -> None:
    field = _Field()
    calls = {"n": 0}

    def check() -> None:
        calls["n"] += 1
        if calls["n"] > 1:  # 第一段打完就喊停
            raise OperatorError("急停", code="stopped")

    with pytest.raises(OperatorError):
        _typist(field, rng=random.Random(9), check=check).type_text("打了一半就被喊停的一段话")
    assert 0 < len(field.value) < len("打了一半就被喊停的一段话")  # 框里留下的是已打的前缀，由调用方清


def test_without_a_keystroke_path_it_writes_the_value_directly() -> None:
    field = _Field()
    typist = Typist(set_field=field.set_field, read_value=lambda: field.value,
                    sleep=lambda _s: None, rng=random.Random(3))
    result = typist.type_text("只有写值这一条路")
    assert result == "只有写值这一条路" and field.value == result and field.typed_chunks == []
