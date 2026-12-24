"""动作编排层回归——FakeExecutor + FakeGrounding 替身，不碰真屏/网络。"""
from __future__ import annotations

import os
import random
from pathlib import Path

import pytest

os.environ.setdefault("DESKTOPCTL_HOME", "/tmp/desktopctl-test-home")

from desktopctl.actions import Desktopctl          # noqa: E402
from desktopctl.config import Config               # noqa: E402
from desktopctl.executor import ActionError        # noqa: E402
from desktopctl.grounding import LocateResult      # noqa: E402

FRAME_W, FRAME_H, SCR_W, SCR_H = 1024, 640, 1024, 640


class FakeExecutor:
    """替身：按预置帧序列产 PNG；记录收到的点击/打字/按键。

    window_geo = {"origin": [x, y], "size": [w, h]} 时按窗口契约出图
    （帧=窗口尺寸、带 origin/bounds_size）；给了 window_id 却没给 geo
    = 窗口已关，照真 executor 抛 ActionError。"""

    def __init__(self, frames: list[bytes | None], screen=(SCR_W, SCR_H),
                 window_geo: dict | None = None, wins: list[dict] | None = None):
        self.frames = list(frames)
        self.screen = screen
        self.window_geo = window_geo
        self.wins = wins   # list_windows 的自定义清单（按 z 序，前→后）；None=缺省
        self.activations: list[int] = []
        self.shot_window_ids: list[int | None] = []
        self.clicks: list[tuple[int, int, str, int, int]] = []
        self.drags: list[tuple[tuple[int, int], tuple[int, int]]] = []
        self.typed: list[str] = []
        self.keys: list[str] = []

    def screen_size(self):
        return self.screen

    def screenshot(self, out_path, *, window_id=None, monitor=1):
        p = Path(out_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        self.shot_window_ids.append(window_id)
        from PIL import Image

        if window_id:
            if not self.window_geo:
                raise ActionError(f"窗口 {window_id} 已不在屏")
            w, h = self.window_geo["size"]
            rnd = random.Random(42)   # 每次同一种噪声帧 → 复验两帧必稳
            img = Image.new("RGB", (w, h), "#dddddd")
            pset = img.load()
            for _ in range(300):
                pset[rnd.randrange(w), rnd.randrange(h)] = (rnd.randrange(256),) * 3
        elif self.frames:
            img = Image.frombytes("RGB", (FRAME_W, FRAME_H), self.frames.pop(0))
        else:
            img = Image.new("RGB", (FRAME_W, FRAME_H), "#ffffff")
        img.save(str(p), format="PNG")
        info = {"path": str(p), "width": img.width, "height": img.height,
                "scale": 1.0, "normalized": True, "window_id": window_id}
        if window_id and self.window_geo:
            info["origin"] = list(self.window_geo["origin"])
            info["bounds_size"] = list(self.window_geo["size"])
        return info

    def click(self, x, y, *, button="left", click_count=1, hold_ms=0):
        self.clicks.append((int(x), int(y), button, click_count, int(hold_ms)))
        return {"ok": True}

    def drag(self, from_xy, to_xy):
        self.drags.append((tuple(from_xy), tuple(to_xy)))
        return {"ok": True, "from": list(from_xy), "to": list(to_xy)}

    def cursor_position(self):
        return {"x": 100.0, "y": 100.0}

    def type_text(self, text):
        self.typed.append(text)
        return {"ok": True, "chars": len(text)}

    def press_key(self, key, modifiers=None):
        self.keys.append(key)
        return {"ok": True, "key": key}

    def scroll(self, x, y, direction, amount=3):
        return {"ok": True, "x": x, "y": y}

    def list_windows(self, *, on_screen_only=True):
        if self.wins is not None:
            return self.wins
        return [{"window_id": 1, "pid": 2, "owner": "Fake", "title": "w",
                 "bounds": {"x": 0, "y": 0, "width": 100, "height": 100}}]

    def activate_window(self, window_id):
        self.activations.append(int(window_id))
        return {"ok": True, "window_id": window_id}


def _frame_bytes(seed: int, patch=None) -> bytes:
    """生成确定性的 1024×640 帧（bytes）；patch=(x0,y0,x1,y1,color) 时涂一块。"""
    from PIL import Image

    rnd = random.Random(seed)
    img = Image.new("RGB", (FRAME_W, FRAME_H), "#eeeeee")
    px = img.load()
    for _ in range(200):   # 铺底噪，保证不同 seed 整体不同
        x, y = rnd.randrange(FRAME_W), rnd.randrange(FRAME_H)
        px[x, y] = (rnd.randrange(256),) * 3
    if patch:
        x0, y0, x1, y1, color = patch
        for yy in range(max(0, y0), min(FRAME_H, y1)):
            for xx in range(max(0, x0), min(FRAME_W, x1)):
                px[xx, yy] = color
    return img.tobytes()


class FakeGrounding:
    """替身：按序返回定位结果（norm1000 域）。"""

    def __init__(self, results: list[LocateResult]):
        self.results = list(results)

    def locate(self, image_path, target, img_w, img_h):
        return self.results.pop(0) if self.results else LocateResult(ok=False, error="parse:no more")


def _ctl(executor, grounder, revalidate=True) -> Desktopctl:
    cfg = Config()
    cfg.revalidate = revalidate
    cfg.grounding.max_width = FRAME_W   # 帧正好 1024 宽，不触发缩放
    cfg.grounding.domain = "norm1000"
    cfg.grounding.api_key = "test-key"
    return Desktopctl(cfg=cfg, executor=executor, grounder=grounder)


def _loc(norm_x, norm_y, norm_w=24, norm_h=24, latency=17):
    return LocateResult(ok=True, x=norm_x, y=norm_y, w=norm_w, h=norm_h, latency_ms=latency)


def test_click_happy_path_converts_norm_to_screen():
    # 静态画面：三帧全同（seed 同）→ 复验稳 → 点击命中换算后的屏幕点
    frame = _frame_bytes(7)
    ex = FakeExecutor([frame, frame])
    gr = FakeGrounding([_loc(500, 500)])
    out = _ctl(ex, gr).click({"target": "蓝色按钮"})
    assert out["ok"] is True
    assert ex.clicks == [(round(500 * SCR_W / 1000), round(500 * SCR_H / 1000), "left", 1, 0)]
    assert out["grounding"]["domain"] == "norm1000"
    assert out["elapsed_ms"] >= 0


def test_click_revalidate_relocates_when_scene_changed():
    # 第一帧后目标区域变了：复验不稳 → 对第二帧重定位 → 第三帧与第二帧一致（稳）→ 按新点点击
    frame1 = _frame_bytes(7)
    frame2 = _frame_bytes(8, patch=(440, 440, 560, 560, (255, 0, 0)))   # 目标区涂红
    ex = FakeExecutor([frame1, frame2, frame2])
    gr = FakeGrounding([_loc(500, 500), _loc(505, 520)])
    out = _ctl(ex, gr).click({"target": "蓝色按钮"})
    assert out["ok"] is True
    assert ex.clicks[0] == (round(505 * SCR_W / 1000), round(520 * SCR_H / 1000), "left", 1, 0)


def test_click_scene_changed_after_second_relocate():
    # 画面持续变动：三帧三样 → scene_changed，不点击
    frames = [_frame_bytes(1), _frame_bytes(2, patch=(440, 440, 560, 560, (255, 0, 0))),
              _frame_bytes(3, patch=(440, 440, 560, 560, (0, 255, 0)))]
    ex = FakeExecutor(frames)
    gr = FakeGrounding([_loc(500, 500), _loc(500, 500), _loc(500, 500)])
    out = _ctl(ex, gr).click({"target": "蓝色按钮"})
    assert out["ok"] is False and out["error"] == "scene_changed"
    assert ex.clicks == []


def test_click_locate_failed_never_clicks():
    ex = FakeExecutor([_frame_bytes(7)])
    gr = FakeGrounding([LocateResult(ok=False, error="parse:found=false")])
    out = _ctl(ex, gr).click({"target": "不存在的按钮"})
    assert out["ok"] is False and out["error"] == "locate_failed"
    assert ex.clicks == []


def test_click_no_revalidate_when_disabled():
    frame = _frame_bytes(7)
    ex = FakeExecutor([frame])   # 只需一帧
    gr = FakeGrounding([_loc(500, 500)])
    out = _ctl(ex, gr, revalidate=False).click({"target": "蓝色按钮"})
    assert out["ok"] is True and len(ex.clicks) == 1


def test_type_with_target_clicks_first_then_types():
    frame = _frame_bytes(7)
    ex = FakeExecutor([frame])
    gr = FakeGrounding([_loc(800, 100)])
    out = _ctl(ex, gr, revalidate=False).type_text({"text": "你好", "target": "搜索框"})
    assert out["ok"] is True and out["focused_by_click"] is True
    assert ex.typed == ["你好"]
    assert len(ex.clicks) == 1


def test_empty_target_rejected():
    out = _ctl(FakeExecutor([]), FakeGrounding([])).click({"target": "  "})
    assert out["ok"] is False and out["error"] == "bad_args"


def test_windows_and_key_passthrough():
    ex = FakeExecutor([])
    ctl = _ctl(ex, FakeGrounding([]))
    assert ctl.list_windows({})["count"] == 1
    assert ctl.press_key({"key": "cmd+c"})["ok"] is True
    assert ex.keys == ["cmd+c"]


# ── 窗口帧定位（2026-12-21 空框实验的解药：窗口帧 3/3 vs 整桌面 0/12）────────

WIN_ORIGIN, WIN_SIZE = (200, 100), (800, 600)


def test_click_with_window_id_maps_through_window_origin():
    # norm1000 坐标 → 窗口逻辑点 → 平移窗口原点；定位帧与复验帧都按窗口截
    ex = FakeExecutor([], window_geo={"origin": list(WIN_ORIGIN),
                                      "size": list(WIN_SIZE)})
    gr = FakeGrounding([_loc(500, 500)])
    out = _ctl(ex, gr).click({"target": "输入框", "window_id": 42})
    assert out["ok"] is True
    assert ex.clicks == [(200 + 400, 100 + 300, "left", 1, 0)]
    assert set(ex.shot_window_ids) == {42}


def test_type_with_window_id_clicks_in_window():
    ex = FakeExecutor([], window_geo={"origin": [50, 60], "size": [800, 600]})
    gr = FakeGrounding([_loc(250, 500)])
    out = _ctl(ex, gr, revalidate=False).type_text({"text": "hi", "target": "输入框",
                                                    "window_id": 9})
    assert out["ok"] is True and out["focused_by_click"] is True
    assert ex.typed == ["hi"]
    assert ex.clicks == [(50 + 200, 60 + 300, "left", 1, 0)]


def test_click_hold_ms_passes_through():
    # 长按贯通：hold_ms 透传给执行器并回显（朋友圈发纯文字那类场景）
    frame = _frame_bytes(7)
    ex = FakeExecutor([frame])
    gr = FakeGrounding([_loc(500, 500)])
    out = _ctl(ex, gr, revalidate=False).click({"target": "相机图标", "hold_ms": 800})
    assert out["ok"] is True and out["hold_ms"] == 800
    assert ex.clicks == [(round(500 * SCR_W / 1000), round(500 * SCR_H / 1000),
                          "left", 1, 800)]


def test_click_with_closed_window_reports_action_failed():
    ex = FakeExecutor([], window_geo=None)
    out = _ctl(ex, FakeGrounding([])).click({"target": "x", "window_id": 77})
    assert out["ok"] is False and out["error"] == "action_failed"
    assert ex.clicks == []


# ── 拖拽（微信发文件那类场景：executor 早就有，编排层 2026-12-21 补上）────────

def test_drag_locates_both_ends_then_drags():
    # 两端各拍一帧定位，执行器收到两端屏幕坐标
    frame = _frame_bytes(7)
    ex = FakeExecutor([frame, frame])
    gr = FakeGrounding([_loc(200, 300), _loc(700, 500)])
    out = _ctl(ex, gr, revalidate=False).drag(
        {"source": "桌面上的天气记录.txt", "destination": "聊天窗口中间"})
    assert out["ok"] is True and out["source"].startswith("桌面")
    assert ex.drags == [((round(200 * SCR_W / 1000), round(300 * SCR_H / 1000)),
                         (round(700 * SCR_W / 1000), round(500 * SCR_H / 1000)))]
    assert set(ex.shot_window_ids) == {None}


def test_drag_missing_destination_is_bad_args():
    ex = FakeExecutor([])
    out = _ctl(ex, FakeGrounding([])).drag({"source": "文件"})
    assert out["ok"] is False and out["error"] == "bad_args"
    assert ex.drags == []


def test_drag_source_locate_failed_never_drags():
    ex = FakeExecutor([_frame_bytes(7)])
    gr = FakeGrounding([LocateResult(ok=False, error="parse:found=false")])
    out = _ctl(ex, gr, revalidate=False).drag({"source": "文件", "destination": "窗口"})
    assert out["ok"] is False and out["error"] == "locate_failed"
    assert ex.drags == []


def test_click_on_occluded_window_activates_first():
    # 窗口帧定位出的屏幕点被更高层窗口盖住 → 先激活目标窗口再动手
    # （2026-12-21 拖拽首战实锤：按下落在了前层 WeChat 的消息上）
    frame = _frame_bytes(7)
    ex = FakeExecutor([frame, frame], wins=[
        {"window_id": 999, "owner": "微信", "title": "微信",
         "bounds": {"x": 300, "y": 100, "width": 700, "height": 500}},  # 前层，盖住目标点
        {"window_id": 42, "owner": "Finder", "title": "Desktop",
         "bounds": {"x": 0, "y": 0, "width": 1024, "height": 640}},
    ], window_geo={"origin": [0, 0], "size": [1024, 640]})
    gr = FakeGrounding([_loc(700, 400)])   # norm1000→窗口(1024×640)→屏幕 (717,256)，在微信 bounds 内
    out = _ctl(ex, gr).click({"target": "文件行", "window_id": 42})
    assert out["ok"] is True
    assert "盖着" in out.get("note", "")
    assert ex.activations == [42]
    assert ex.clicks == [(717, 256, "left", 1, 0)]


def test_click_on_unoccluded_window_skips_activation():
    # 目标点不在任何更高层窗口内 → 不激活、无 note，直接动手
    frame = _frame_bytes(7)
    ex = FakeExecutor([frame, frame], wins=[
        {"window_id": 999, "owner": "微信", "title": "微信",
         "bounds": {"x": 0, "y": 0, "width": 100, "height": 100}},  # 远离目标点
        {"window_id": 42, "owner": "Finder", "title": "Desktop",
         "bounds": {"x": 0, "y": 0, "width": 1024, "height": 640}},
    ], window_geo={"origin": [0, 0], "size": [1024, 640]})
    gr = FakeGrounding([_loc(700, 400)])
    out = _ctl(ex, gr).click({"target": "文件行", "window_id": 42})
    assert out["ok"] is True and "note" not in out
    assert ex.activations == []


def test_drag_destination_occlusion_does_not_activate():
    # 跨窗拖拽：起点需要前置，终点被盖不激活（激活终点会把源又盖回去——
    # 2026-12-21 首战+重试两次实锤的乒乓坑；drop 落到背景窗口本来就行）
    frame = _frame_bytes(7)
    ex = FakeExecutor([frame, frame], wins=[
        {"window_id": 42, "owner": "Finder", "title": "Desktop",
         "bounds": {"x": 0, "y": 0, "width": 1024, "height": 640}},   # 前层（源已前置）
        {"window_id": 999, "owner": "微信", "title": "微信",
         "bounds": {"x": 600, "y": 100, "width": 424, "height": 540}},  # 背层，终点在它身上
    ], window_geo={"origin": [0, 0], "size": [1024, 640]})
    # 起点 (102,128) 不被盖；终点 (819,320) 被前层的 Finder 盖着
    gr = FakeGrounding([_loc(100, 200), _loc(800, 500)])
    out = _ctl(ex, gr, revalidate=False).drag({"source": "文件行", "destination": "微信区",
                                               "source_window": 42,
                                               "destination_window": 999})
    assert out["ok"] is True
    assert ex.activations == []   # 起点没被盖；终点被盖也不激活
    assert "盖着" in out.get("note", "")


# ── 画幅自动收窄（2026-12-24 原子定位对账：整桌 0/8 vs 窗口帧 8/8 中位 9px）────

def test_auto_window_picks_largest_window_of_front_app():
    ex = FakeExecutor([], wins=[
        {"window_id": 5, "pid": 2, "owner": "小", "title": "s",
         "bounds": {"x": 0, "y": 0, "width": 200, "height": 100}},
        {"window_id": 9, "pid": 2, "owner": "大", "title": "l",
         "bounds": {"x": 0, "y": 0, "width": 1129, "height": 788}},
        {"window_id": 3, "pid": 7, "owner": "别人", "title": "o",
         "bounds": {"x": 0, "y": 0, "width": 2000, "height": 1000}},   # 别家的，不算
    ])
    ctl = _ctl(ex, FakeGrounding([]))
    ctl._frontmost_pid = lambda: 2
    assert ctl._auto_window() == (9, "大")


def test_auto_window_falls_back_when_front_has_no_windows():
    ex = FakeExecutor([], wins=[{"window_id": 1, "pid": 99, "owner": "别家", "title": "w",
                                 "bounds": {"x": 0, "y": 0, "width": 100, "height": 100}}])
    ctl = _ctl(ex, FakeGrounding([]))
    ctl._frontmost_pid = lambda: 2
    assert ctl._auto_window() == (0, "")


def test_click_without_window_narrows_frame_to_front_window():
    # 未传 window_id：定位/复验/落点回证全部落前台主窗帧，结果带 frame 事实
    frame = _frame_bytes(7)
    ex = FakeExecutor([frame],
                      window_geo={"origin": [299, 147], "size": [800, 600]},
                      wins=[{"window_id": 244, "pid": 2, "owner": "微信", "title": "微信",
                             "bounds": {"x": 299, "y": 147, "width": 800, "height": 600}}])
    gr = FakeGrounding([_loc(500, 500)])
    ctl = _ctl(ex, gr)
    ctl._frontmost_pid = lambda: 2
    out = ctl.click({"target": "蓝色按钮"})
    assert out["ok"] is True
    assert ex.shot_window_ids and all(w == 244 for w in ex.shot_window_ids)
    assert out["frame"]["window_id"] == 244 and out["frame"]["owner"] == "微信"


def test_click_explicit_window_skips_auto():
    ex = FakeExecutor([], window_geo={"origin": [0, 0], "size": [800, 600]})
    gr = FakeGrounding([_loc(500, 500)])
    ctl = _ctl(ex, gr)
    called = []

    def _no_auto():
        called.append(1)
        return 0

    ctl._frontmost_pid = _no_auto
    out = ctl.click({"target": "蓝色按钮", "window_id": 7})
    assert out["ok"] is True and called == []   # 点名窗口时不问前台
    assert all(w == 7 for w in ex.shot_window_ids)


def test_click_auto_falls_back_to_desktop_when_frontless():
    frame = _frame_bytes(7)
    ex = FakeExecutor([frame, frame])   # 定位+复验两帧；缺省 wins pid=2，前台设 3 → 前台无窗
    gr = FakeGrounding([_loc(500, 500)])
    ctl = _ctl(ex, gr)
    ctl._frontmost_pid = lambda: 3
    out = ctl.click({"target": "蓝色按钮"})
    assert out["ok"] is True
    assert ex.shot_window_ids[0] is None   # 整桌画幅兜底（旧行为）
    assert "frame" not in out


def test_front_window_returns_front_app_main_window():
    ex = FakeExecutor([], wins=[
        {"window_id": 244, "pid": 2, "owner": "微信", "title": "微信",
         "bounds": {"x": 299, "y": 147, "width": 800, "height": 600}},
        {"window_id": 3, "pid": 9, "owner": "别家", "title": "o",
         "bounds": {"x": 0, "y": 0, "width": 2000, "height": 1000}},
    ])
    ctl = _ctl(ex, FakeGrounding([]))
    ctl._frontmost_pid = lambda: 2
    out = ctl.front_window({})
    assert out["ok"] is True and out["window_id"] == 244 and out["owner"] == "微信"


def test_front_window_errors_when_frontless():
    ex = FakeExecutor([], wins=[{"window_id": 1, "pid": 99, "owner": "别家", "title": "w",
                                 "bounds": {"x": 0, "y": 0, "width": 100, "height": 100}}])
    ctl = _ctl(ex, FakeGrounding([]))
    ctl._frontmost_pid = lambda: 2
    out = ctl.front_window({})
    assert out["ok"] is False and out["error"] == "no_front_window"
