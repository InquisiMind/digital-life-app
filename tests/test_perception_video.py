"""视频理解口径（2026-12-24 zhp：抽帧率怎么算合理 + 单独 sense 去做）。

契约：
  C1 plan_fps 按**帧预算**反推：短片段封顶 2fps，长片段 budget/duration 均摊，
     不设下限——预算优先，40 帧必须铺满全片（不是只覆盖开头）
  C2 plan_frame_timestamps 帧数不超预算、时间戳递增、最后一张落在片尾一帧内
  C3 build_timeline_markdown 把画面分段与音轨转写拼成一份 sidecar；
     视觉失败的分段显式写失败原因，无音轨写「无音轨」，转写失败写失败原因
  C4 fmt_ts 秒 → mm:ss
"""
from __future__ import annotations

from infrastructure.perception import video as v


def test_plan_fps_short_clip_caps_at_two():
    assert v.plan_fps(2.0) == 2.0
    assert v.plan_fps(10.0) == 2.0
    assert v.plan_fps(20.0) == 2.0          # 40/20 = 2.0 正好封顶


def test_plan_fps_long_clip_budget_over_duration_without_floor():
    assert v.plan_fps(120.0) == 0.333
    assert v.plan_fps(600.0) == 0.067
    # 30 分钟片：仍是 0.022fps（≈45 秒一帧），不是被下限钳到 0.1 只覆盖开头
    assert v.plan_fps(1800.0) == 0.022


def test_plan_fps_degenerate_inputs():
    assert v.plan_fps(0) == v.FPS_MAX       # 无时长 → 按最密（调用方另有兜底）
    assert v.plan_fps(-5) == v.FPS_MAX


def test_frame_plan_fills_whole_duration():
    for dur in (2.0, 10.0, 45.0, 120.0, 600.0, 1800.0, 3600.0):
        fps, stamps = v.plan_frame_timestamps(dur)
        assert 0 < len(stamps) <= v.DEFAULT_FRAME_BUDGET
        assert stamps == sorted(stamps)
        # 最后一张落在片尾一个间隔内 → 全片被覆盖
        assert stamps[-1] >= dur - 1.0 / fps, (dur, fps, stamps[-1])


def test_frame_plan_budget_bound():
    fps, stamps = v.plan_frame_timestamps(600.0, budget=10)
    assert len(stamps) == 10
    assert stamps[-1] >= 600.0 - 1.0 / fps


def test_timeline_markdown_shape():
    md = v.build_timeline_markdown(
        source="/tmp/a.mp4",
        probe={"duration": 20.0, "width": 640, "height": 360, "has_audio": True},
        fps=2.0,
        frames=[{"ts": 0.25}, {"ts": 0.75}],
        batches=[
            {"start": 0.25, "end": 0.75, "timestamps": [0.25], "narrative": "画面：门口有人进门。", "error": ""},
            {"start": 0.75, "end": 1.25, "timestamps": [0.75], "narrative": "", "error": "超时"},
        ],
        transcript="你好，我到了。",
    )
    assert "# 视频理解：a.mp4" in md
    assert "00:20" in md and "640×360" in md and "2 帧 @ 2.0 fps" in md
    assert "画面：门口有人进门。" in md
    assert "视觉调用失败：超时" in md
    assert "你好，我到了。" in md


def test_timeline_markdown_silent_and_asr_error():
    md = v.build_timeline_markdown(
        source="b.mov", probe={"duration": 5.0, "width": 0, "height": 0, "has_audio": False},
        fps=2.0, frames=[], batches=[], transcript="", transcript_error="",
    )
    assert "音轨：无" in md
    assert "（无音轨或无语音内容）" in md
    md2 = v.build_timeline_markdown(
        source="c.mov", probe={"duration": 5.0, "width": 1, "height": 1, "has_audio": True},
        fps=2.0, frames=[], batches=[], transcript="", transcript_error="RuntimeError: boom",
    )
    assert "转写失败：RuntimeError: boom" in md2


def test_fmt_ts():
    assert v.fmt_ts(0) == "00:00"
    assert v.fmt_ts(95.4) == "01:35"
    assert v.fmt_ts(3599.6) == "60:00"
