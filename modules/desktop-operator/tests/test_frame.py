"""几何工具与帧的坐标换算。"""

from __future__ import annotations

import os
import random

import numpy as np
import pytest

from perception_helpers import make_frame, make_target
from wechat_perception import geometry
from wechat_perception.errors import FrameError
from wechat_perception.frame import Frame, diff_ratio
from wechat_perception.types import WindowTarget


def test_intersect_and_clamp() -> None:
    assert geometry.intersect((0, 0, 10, 10), (5, 5, 15, 15)) == (5, 5, 10, 10)
    assert geometry.intersect((0, 0, 10, 10), (10, 0, 20, 10)) is None
    assert geometry.clamp_box((0, 0, 10, 10), (5, 5, 15, 15)) == (5, 5, 10, 10)
    assert geometry.clamp_box((20, 20, 30, 30), (5, 5, 15, 15)) is None


def test_relative_is_a_ratio_of_the_reference() -> None:
    assert geometry.relative((10, 20, 30, 60), (0, 0, 100, 100)) == (0.1, 0.2, 0.3, 0.6)
    assert geometry.relative((10, 20, 30, 60), (10, 20, 110, 120)) == (0.0, 0.0, 0.2, 0.4)


def test_safe_point_stays_inside_the_margins() -> None:
    box = (100.0, 200.0, 500.0, 600.0)
    rng = random.Random(7)
    for _ in range(200):
        x, y = geometry.safe_point(box, geometry.SAFE_MESSAGE_INPUT, rng)
        assert box[0] + 400 * 0.30 <= x <= box[2] - 400 * 0.30
        assert box[1] + 400 * 0.40 <= y <= box[3] - 400 * 0.40


def test_safe_point_falls_back_to_the_center_when_margins_leave_no_room() -> None:
    assert geometry.safe_point((0, 0, 100, 100), (0.6, 0.6, 0.6, 0.6)) == (50.0, 50.0)


def test_box_helpers() -> None:
    assert geometry.box_size((1, 2, 4, 8)) == (3, 6)
    assert geometry.box_center((0, 0, 10, 10)) == (5.0, 5.0)
    assert geometry.box_area((0, 0, 10, 10)) == 100.0
    assert geometry.box_contains((0, 0, 10, 10), (1, 1, 9, 9))
    assert not geometry.box_contains((0, 0, 10, 10), (1, 1, 11, 9))
    assert geometry.box_contains_point((0, 0, 10, 10), (5, 5))
    assert not geometry.box_contains_point((0, 0, 10, 10), (10, 5))


# ---- Frame ----------------------------------------------------------------------------


def frame_of(width_pt: float, height_pt: float, *, scale: float, origin=(0.0, 160.0)) -> Frame:
    target = WindowTarget(
        pid=1, bundle_id="x", app_name="x", window_id=1, title="x",
        bounds=(origin[0], origin[1], origin[0] + width_pt, origin[1] + height_pt), scale=scale, on_screen=True,
    )
    rgba = np.zeros((int(height_pt * scale), int(width_pt * scale), 4), dtype=np.uint8)
    return make_frame(rgba, target)


def test_points_to_pixels_and_back_at_two_times() -> None:
    frame = frame_of(1634, 825, scale=2.0)
    assert frame.scale_x == 2.0 and frame.scale_y == 2.0
    assert frame.to_pixels((60, 201, 397, 266)) == (120, 82, 794, 212)
    assert frame.to_global(120, 82) == (60.0, 201.0)
    assert frame.to_global(794, 212) == (397.0, 266.0)


def test_points_to_pixels_at_one_and_a_half() -> None:
    frame = frame_of(100, 100, scale=1.5)
    assert frame.to_pixels((10, 160, 20, 170)) == (15, 0, 30, 15)


def test_crop_returns_the_matching_slice() -> None:
    frame = frame_of(100, 100, scale=2.0)
    frame.rgba[..., :3] = 255
    frame.rgba[0:10, 0:10, :3] = 0
    crop = frame.crop((0, 160, 10, 170))
    assert crop.shape == (20, 20, 4)
    assert crop[0:10, 0:10, 0].max() == 0 and crop[10:, :, 0].min() == 255


def test_crop_is_clamped_to_the_image_but_needs_some_overlap() -> None:
    frame = frame_of(100, 100, scale=2.0)
    assert frame.crop((-10, 190, 100, 230)).shape == (80, 200, 4)
    with pytest.raises(FrameError):
        frame.crop((-10, 100, 100, 150))
    with pytest.raises(FrameError):
        frame.crop((300, 160, 400, 260))


def test_normalized_coordinates_map_into_the_box() -> None:
    frame = frame_of(1634, 825, scale=2.0)
    box = (60, 201, 397, 266)
    assert frame.normalized_to_global(box, 0, 0) == (60.0, 201.0)
    assert frame.normalized_to_global(box, 1000, 1000) == (397.0, 266.0)
    assert frame.normalized_to_global(box, 500, 0) == (228.5, 201.0)


def test_geometry_change_is_detectable() -> None:
    target = make_target(1000, 825)
    same = WindowTarget(
        pid=1, bundle_id="x", app_name="x", window_id=1, title="x",
        bounds=(0, 160, 1000, 985), scale=2.0, on_screen=True,
    )
    assert target.geometry == same.geometry
    moved = WindowTarget(
        pid=1, bundle_id="x", app_name="x", window_id=1, title="x",
        bounds=(10, 160, 1010, 985), scale=2.0, on_screen=True,
    )
    assert target.geometry != moved.geometry
    assert target.width == 1000 and target.height == 825


def test_diff_ratio() -> None:
    a = np.zeros((10, 10, 4), dtype=np.uint8)
    assert diff_ratio(a, a) == 0.0
    b = a.copy()
    b[0:1, 0:10, 0] = 255
    assert diff_ratio(a, b) == pytest.approx(0.1)
    assert diff_ratio(a, b, tol=300) == 0.0
    assert diff_ratio(a, np.zeros((5, 5, 4), dtype=np.uint8)) == 1.0



@pytest.fixture()
def no_lease():
    """让每个测试都从"本进程还没拿租约"开始。"""
    from wechat_perception import frame

    saved, frame._lease_fh = frame._lease_fh, None
    yield
    if frame._lease_fh is not None:
        frame._lease_fh.close()
    frame._lease_fh = saved


def test_capture_lease_is_refused_while_another_process_holds_it(tmp_path, no_lease) -> None:
    """别的进程拿着截图租约时不进去，放掉之后才进去。"""
    fcntl = pytest.importorskip("fcntl")
    from wechat_perception.frame import _capture_lease

    path = str(tmp_path / "capture.lock")
    other = open(path, "a+")
    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        with pytest.raises(FrameError, match="截图"):
            with _capture_lease(lock_path=path, wait_s=0.05):
                raise AssertionError("不该进来")
    finally:
        fcntl.flock(other, fcntl.LOCK_UN)
        other.close()
    with _capture_lease(lock_path=path, wait_s=0.05):
        pass


def test_capture_lease_is_held_for_the_life_of_the_process(tmp_path, no_lease) -> None:
    """拿到一次之后一直持有：本进程再用畅通，别的进程进不来。"""
    fcntl = pytest.importorskip("fcntl")
    from wechat_perception import frame
    from wechat_perception.frame import _capture_lease

    path = str(tmp_path / "capture.lock")
    with _capture_lease(lock_path=path, wait_s=0.05):
        pass
    with _capture_lease(lock_path=path, wait_s=0.05):
        pass
    other = open(path, "a+")
    try:
        with pytest.raises(BlockingIOError):
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        other.close()
    assert frame._lease_fh is not None


# ---- 截图助手 --------------------------------------------------------------------------
#
# 助手是编译出来的小程序，测试里不真跑它：解码用手造的字节，编译和调用都用假的 runner。


def _helper_bytes(width: int = 3, height: int = 2, *, stride: int | None = None, magic: bytes = b"WXCG", version: int = 1) -> bytes:
    import struct

    stride = stride if stride is not None else width * 4
    header = struct.Struct(">4sB3xIII").pack(magic, version, width, height, stride)
    body = bytearray(stride * height)
    for y in range(height):
        for x in range(width):
            body[y * stride + x * 4 : y * stride + x * 4 + 3] = bytes(((x * 10) % 256, (y * 10) % 256, 7))
    return header + bytes(body)


class _Done:
    def __init__(self, returncode: int = 0, stdout: bytes = b"", stderr: bytes = b"") -> None:
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


def test_helper_output_is_decoded_and_row_padding_is_dropped() -> None:
    from wechat_perception.frame import decode_helper_output

    rgba, width, height = decode_helper_output(_helper_bytes(3, 2, stride=20))
    assert (width, height) == (3, 2) and rgba.shape == (2, 3, 4) and rgba.flags.c_contiguous
    assert rgba[1, 2, :3].tolist() == [20, 10, 7]  # 行从上到下、行内从左到右


def test_helper_output_that_is_wrong_is_refused() -> None:
    from wechat_perception.frame import decode_helper_output

    for data in (b"", _helper_bytes(magic=b"XXXX"), _helper_bytes(version=2), _helper_bytes(stride=8), _helper_bytes()[:-4]):
        with pytest.raises(FrameError):
            decode_helper_output(data)


def test_helper_failures_are_named(tmp_path) -> None:
    from wechat_perception import frame

    helper = tmp_path / "capture-abc"
    helper.write_bytes(b"#!/bin/sh\nexit 0\n")
    calls: list = []

    def runner(command, **kwargs):
        calls.append(command)
        code = runner.code
        return _Done(code, _helper_bytes() if code == 0 else b"", b"window capture failed\n")

    runner.code = 0
    rgba, width, height = frame._capture_window_via_helper("42", helper=helper, runner=runner, lock_path=str(tmp_path / "lock"))
    assert (width, height) == (3, 2) and rgba.shape == (2, 3, 4)
    assert calls[-1] == [str(helper), "42"] and (tmp_path / "lock").exists()
    for code, words in ((2, "参数"), (3, "录屏权限"), (4, "最小化"), (5, "内存"), (9, "异常退出")):
        runner.code = code
        with pytest.raises(FrameError, match=words):
            frame._capture_window_via_helper("42", helper=helper, runner=runner, lock_path=str(tmp_path / "lock"))
    with pytest.raises(FrameError, match="跑不起来"):
        frame._capture_window_via_helper("42", helper=helper, runner=lambda *a, **k: (_ for _ in ()).throw(OSError("no")), lock_path=str(tmp_path / "lock"))

    def slow(*args, **kwargs):
        raise __import__("subprocess").TimeoutExpired(cmd="capture", timeout=12)

    with pytest.raises(FrameError, match=f"{frame.HELPER_TIMEOUT_S:.0f} 秒内没有返回"):
        frame._capture_window_via_helper("42", helper=helper, runner=slow, lock_path=str(tmp_path / "lock"))


def test_helper_is_built_only_when_the_command_line_tools_exist(tmp_path, monkeypatch) -> None:
    from wechat_perception import frame

    source = tmp_path / "native" / "capture.m"
    source.parent.mkdir()
    source.write_text("int main(void) { return 0; }", encoding="utf-8")
    monkeypatch.setenv(frame.HELPER_DIR_ENV, str(tmp_path / "cache"))
    monkeypatch.setattr(frame, "helper_source", lambda: source)

    def selector(command, **kwargs):
        selector.asked.append(command)
        return _Done(selector.code)

    selector.asked, selector.code = [], 1
    compiled: list = []

    def runner(command, **kwargs):
        compiled.append(command)
        open(command[command.index("-o") + 1], "wb").write(b"\xcf\xfa\xed\xfe")
        return _Done(0)

    assert frame.build_helper(runner=runner, selector=selector) is None and compiled == []  # 没有命令行工具：不碰编译器
    assert selector.asked == [["/usr/bin/xcode-select", "-p"]]
    selector.code = 0
    target = frame.build_helper(runner=runner, selector=selector)
    assert target is not None and target.parent == tmp_path / "cache" and target.name.startswith("capture-")
    assert frame.helper_available() and frame.ensure_helper() == target and len(compiled) == 1  # 编过一次就不再编
    command = compiled[0]
    assert command[:2] == ["/usr/bin/cc", "-O2"] and "-mmacosx-version-min=14.0" in command and "-fobjc-arc" in command
    at = command.index("-framework")
    assert command[at:] == [
        "-framework", "Foundation", "-framework", "AppKit", "-framework", "ScreenCaptureKit",
        "-framework", "CoreGraphics", "-framework", "CoreFoundation",
        "-framework", "CoreMedia", "-framework", "CoreVideo", "-o", command[at + 15], str(source)]
    staging_at = command.index("-o") + 1
    assert command[staging_at] != str(target) and command[staging_at].endswith(".tmp")  # 先编成半成品，成了才改名，别的进程不会读到半个
    assert not list((tmp_path / "cache").glob(".*.tmp"))
    (tmp_path / "cache" / "capture-old00000000").write_bytes(b"x")
    source.write_text("int main(void) { return 1; }", encoding="utf-8")
    newer = frame.build_helper(runner=runner, selector=selector)
    assert newer is not None and newer != target and not target.exists() and not (tmp_path / "cache" / "capture-old00000000").exists()


def test_helper_build_failure_is_reported_not_raised(tmp_path, monkeypatch) -> None:
    from wechat_perception import frame

    source = tmp_path / "native" / "capture.m"
    source.parent.mkdir()
    source.write_text("broken", encoding="utf-8")
    monkeypatch.setenv(frame.HELPER_DIR_ENV, str(tmp_path / "cache"))
    monkeypatch.setattr(frame, "helper_source", lambda: source)
    assert frame.build_helper(runner=lambda *a, **k: _Done(1, b"", b"error: expected expression"), selector=lambda *a, **k: _Done(0)) is None
    assert not any((tmp_path / "cache").iterdir())  # 半成品不留


def test_frame_source_picks_how_to_capture(tmp_path, monkeypatch) -> None:
    from wechat_perception import frame

    target = make_target(300, 200)
    helper = tmp_path / "capture-abc"
    asked: list = []

    def via_helper(window_id, helper=None):
        asked.append((window_id, helper))
        return frame.decode_helper_output(_helper_bytes(600, 400))

    def direct(window_id):
        asked.append(("direct", window_id))
        return "cg-image"

    def no_helper():
        asked.append("no helper")
        return None

    monkeypatch.setattr(frame, "ensure_helper", lambda: helper)
    monkeypatch.setattr(frame, "_capture_window_via_helper", via_helper)
    monkeypatch.setattr(frame, "_cg_image_size", lambda image: (700, 500))
    monkeypatch.setattr(frame, "_capture_window", lambda window_id: (_ for _ in ()).throw(AssertionError("常驻的进程不该在本进程里截图")))
    strict = frame.FrameSource(capture="helper")
    # resident_built 照实算：本机编没编出常驻进程不影响这条测试（conftest 已把它关掉）
    try:
        resident_built = os.access(frame.resident_path(), os.X_OK)
    except OSError:
        resident_built = False
    assert strict.mode == "helper" and strict.describe() == {
        "capture": "helper", "mode": "helper", "helper": str(frame.helper_path()), "helper_built": frame.helper_available(),
        "resident_built": resident_built}
    grabbed = strict.capture(target)
    assert asked == [(str(target.window_id), helper)]
    assert grabbed.how == "helper" and grabbed.rgba is not None and grabbed.cg_image is None
    assert (grabbed.width, grabbed.height, grabbed.scale_x) == (600, 400, 2.0)
    # 短缓存：同一窗口、同一个几何，时限内直接复用。时限给足——默认 100ms 在机器满负荷时
    # 两次调用之间真能过去，测「缓存生效」不该同时测「调度有多快」（12-11 并发压测抓到偶发）。
    assert strict.capture(target, max_age_ms=10_000) is grabbed
    monkeypatch.setattr(frame, "ensure_helper", no_helper)
    with pytest.raises(FrameError, match="截图助手不可用"):
        frame.FrameSource(capture="helper").capture(target)

    fallback = frame.FrameSource(capture="auto")
    assert fallback.mode == "helper"  # 还没截过：说的是打算怎么办
    monkeypatch.setattr(frame, "_capture_window", direct)
    grabbed = fallback.capture(target)
    assert asked[-2:] == ["no helper", ("direct", target.window_id)]
    assert grabbed.how == "in-process" and grabbed.rgba is None and grabbed.cg_image == "cg-image" and (grabbed.width, grabbed.height) == (700, 500)
    before = asked.count("no helper")
    fallback.capture(target, force=True)
    assert asked[-1] == ("direct", target.window_id) and asked.count("no helper") == before  # 退回之后不再去试助手
    direct_source = frame.FrameSource(capture="in-process")
    assert direct_source.mode == "in-process" and direct_source.capture(target).how == "in-process"
    with pytest.raises(ValueError):
        frame.FrameSource(capture="whatever")


def test_a_frame_from_the_helper_still_yields_an_image_for_ocr() -> None:
    Quartz = pytest.importorskip("Quartz")
    from wechat_perception import frame

    rgba = np.zeros((4, 6, 4), dtype=np.uint8)
    rgba[..., 3] = 255
    rgba[0:2, 0:3, :3] = 200
    shot = Frame(frame_id="f", captured_at=0.0, target=make_target(300, 200), width=6, height=4, rgba=rgba, how="helper")
    image = shot.as_cg_image()
    assert (Quartz.CGImageGetWidth(image), Quartz.CGImageGetHeight(image)) == (6, 4) and shot.as_cg_image() is image
    back = frame.cg_image_to_rgba(image)
    assert np.array_equal(back[..., :3], rgba[..., :3]) and back[0, 0, :3].tolist() == [200, 200, 200]
    assert Quartz.CGImageGetWidth(shot.crop_cg((0, 160, 150, 250))) == 3  # 裁剪也走这张图


def test_the_helper_lock_is_per_capture_and_waits_for_the_other_process(tmp_path) -> None:
    fcntl = pytest.importorskip("fcntl")
    from wechat_perception.frame import _file_lock

    path = str(tmp_path / "helper.lock")
    other = open(path, "a+")
    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        with pytest.raises(FrameError, match="另一个进程正在用截图助手"):
            with _file_lock(path, wait_s=0.05, busy="另一个进程正在用截图助手"):
                raise AssertionError("不该进来")
    finally:
        fcntl.flock(other, fcntl.LOCK_UN)
        other.close()
    with _file_lock(path, wait_s=0.05, busy="x"):
        pass
    again = open(path, "a+")
    try:
        fcntl.flock(again, fcntl.LOCK_EX | fcntl.LOCK_NB)  # 出来就放掉了：按次的锁，不像本进程截图的租约那样持有到退出
    finally:
        again.close()


def test_capture_region_builds_rect_spec(tmp_path, monkeypatch):
    from wechat_perception import frame

    helper = tmp_path / "capture-abc-region"
    asked: list = []

    def via_helper(spec, helper=None, lock_path=None, **_):
        asked.append((spec, lock_path))
        return frame.decode_helper_output(_helper_bytes(368, 284))

    monkeypatch.setattr(frame, "ensure_helper", lambda **_: helper)
    monkeypatch.setattr(frame, "_capture_window_via_helper", via_helper)
    store = frame.FrameSource(capture="helper")
    got = store.capture_region((100.0, 130.0, 468.0, 414.0))
    assert asked == [("rect:100.0,130.0,368.0,284.0", str(frame.helper_lock_path("region")))]
    assert got.width == 368 and got.height == 284
    assert got.target.bounds == (100.0, 130.0, 468.0, 414.0)
    assert got.target.scale == 1.0
    assert got.how == "helper" and store.last is None  # 区域帧不进窗口短缓存

    store2 = frame.FrameSource(capture="in-process")
    monkeypatch.setattr(frame, "_capture_region_inprocess", lambda bounds: object())
    monkeypatch.setattr(frame, "_cg_image_size", lambda image: (368, 284))
    got2 = store2.capture_region((0.0, 0.0, 368.0, 284.0))
    assert got2.how == "in-process" and got2.width == 368 and got2.target.bounds == (0.0, 0.0, 368.0, 284.0)


def test_helper_role_paths_never_collide() -> None:
    """角色助手是另一个可执行路径和另一把锁：replayd 按可执行路径配对并发截图，
    高频轮询（主路径）和操作流的区域帧（region）各用各的，永不配上。"""
    from wechat_perception.frame import helper_lock_path, helper_path

    main, region = helper_path(), helper_path(role="region")
    assert main.name.endswith("-region") is False and region.name.startswith(main.name) and region != main
    assert helper_lock_path("region") != helper_lock_path()
