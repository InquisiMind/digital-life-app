"""只读自检命令：用假的微信界面跑一遍，报告应当通过；文字必须经过掩码。"""

from __future__ import annotations

import json

import pytest

from perception_helpers import FakeAX, FakeFrameSource, FakeOCR, WINDOW, draw_wechat_window, make_frame, make_target, wechat_tree
from wechat_perception import cli
from wechat_perception.fusion import Perceiver
from wechat_perception.trace import MemoryTrace


def fake_perceiver(ocr_lines: list[str] | None = ("张三",)) -> Perceiver:
    root, named = wechat_tree()
    target = make_target(WINDOW[2] - WINDOW[0], WINDOW[3] - WINDOW[1])
    frame = make_frame(draw_wechat_window(), target)
    return Perceiver(
        target=target, frames=FakeFrameSource(frame), ax=FakeAX(root, focused=named["input_field"]),
        ocr=FakeOCR(list(ocr_lines or [])), trace=MemoryTrace(), refresher=lambda t: t, screen_locked=lambda: False,
    )


def test_mask_keeps_only_ui_labels_times_and_numbers() -> None:
    assert cli.mask("微信") == "[微信]"
    assert cli.mask("12:34") == "[time]"
    assert cli.mask("昨天") == "[day]"
    assert cli.mask("99+") == "[n=99+]"
    assert cli.mask("张三") == "S(2#ced07f)"
    assert cli.mask("") == "" and cli.mask(None) is None
    assert "张三" not in cli.mask("张三发来一条消息")


def test_shape_reveals_structure_only() -> None:
    assert cli.shape("[15条]") == "[99c]"
    assert cli.shape("消息免打扰") == "c*5"
    assert cli.shape("abc测试") == "a*3cc"
    assert cli.shape("[红包] 发") == "[cc] c"


def test_box_text_and_result_text() -> None:
    assert cli.box_text(None) == "无"
    assert cli.box_text((60, 201.0, 397, 266)) == "(60,201 337x65)"
    from wechat_perception.types import Result

    assert cli.result_text(Result(ok=True, source="ax", confidence=1.0)) == "成功，来源 ax，置信 1.00，0 毫秒"
    text = cli.result_text(Result.failure("没有读到", fallbacks=["ax"]))
    assert text == "失败，来源 -，置信 0.00，0 毫秒，经过 ax，原因：没有读到"


def test_run_passes_on_a_fake_window() -> None:
    report = cli.run(fake_perceiver(), limit=12)
    assert report.failed == []
    text = report.text()
    for section in ("== 目标", "== 截图", "== 布局", "== 坐标自检", "== 会话", "== 消息", "== 未读", "== 输入状态", "== 定位与判定"):
        assert section in text
    assert "识别结果包含无障碍树给的标题：是" in text
    assert "共 4 条" in text and "有条数却没找到圆点的行：[2]" in text
    assert "最后一条的左右：right" in text
    assert report.data["unread"]["total"] == 4
    assert "屏幕：未锁定" in text and report.data["screen_locked"] is False
    assert [row["unread"] for row in report.data["sessions"]] == [3, None, 1]
    assert report.data["layout"]["input_area"] == [417, 850, 960, 929]
    # JSON 也要能序列化，而且里面的文字是掩码
    dumped = json.dumps(report.data, ensure_ascii=False, default=str)
    assert "张三" not in dumped and "群甲" not in dumped


def test_names_and_message_text_never_appear_in_the_report() -> None:
    report = cli.run(fake_perceiver(), limit=12)
    text = report.text()
    assert "群甲" not in text and "张三" not in text and "在吗" not in text and "好的" not in text
    assert "定位「微信」按钮" in text  # 界面固定标签是命令自己写的，不经过掩码


def test_report_lists_what_failed() -> None:
    report = cli.run(fake_perceiver(ocr_lines=["别的名字"]), limit=12)
    assert report.failed == ["坐标自检"]
    assert "识别结果包含无障碍树给的标题：否" in report.text()


def test_main_returns_zero_when_everything_passes(monkeypatch, capsys) -> None:
    monkeypatch.setattr(Perceiver, "with_env_vlm", classmethod(lambda cls, **kwargs: fake_perceiver()))
    assert cli.main([]) == 0
    out = capsys.readouterr().out
    assert out.rstrip().endswith("结论：全部通过")


def test_main_returns_one_when_something_fails(monkeypatch, capsys) -> None:
    monkeypatch.setattr(Perceiver, "with_env_vlm", classmethod(lambda cls, **kwargs: fake_perceiver(ocr_lines=[])))
    assert cli.main(["--no-sketch", "--limit", "2"]) == 1
    out = capsys.readouterr().out
    assert "结论：未通过 坐标自检" in out
    assert "头像一角" not in out  # 关了字符画


def test_json_output(monkeypatch, capsys) -> None:
    monkeypatch.setattr(Perceiver, "with_env_vlm", classmethod(lambda cls, **kwargs: fake_perceiver()))
    assert cli.main(["--json", "--trace"]) == 0
    out = capsys.readouterr().out
    data = json.loads(out)
    assert data["failed"] == [] and data["elapsed_ms"] >= 0
    assert data["frame"] == {"width": 2000, "height": 1650, "scale_x": 2.0, "scale_y": 2.0}
    assert data["messages"][0]["kind"] == "message" and data["messages"][1]["kind"] == "time"


def test_trace_option_appends_the_call_log(monkeypatch, capsys) -> None:
    monkeypatch.setattr(Perceiver, "with_env_vlm", classmethod(lambda cls, **kwargs: fake_perceiver()))
    cli.main(["--trace"])
    out = capsys.readouterr().out
    assert "== 轨迹" in out and '"op": "layout"' in out and '"ts"' not in out


@pytest.mark.parametrize("argv", [["--limit", "x"], ["--bogus"]])
def test_bad_arguments(argv) -> None:
    with pytest.raises(SystemExit):
        cli.main(argv)
