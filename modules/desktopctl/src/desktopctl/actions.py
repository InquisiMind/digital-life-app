"""动作编排：定位（眼）→ 复验（闸）→ 执行（手）三段串联。

解耦规矩：
  - 本层只见 Executor 协议与 GroundingClient，不知道 Quartz / HTTP 细节；
  - 每次动作**当场重拍定位帧**（2026-12-10 deskop 实弹教训的反面教材：拿旧图
    定位必死循环）——帧、坐标、点击三者同一时刻，陈旧图问题从结构上消失；
  - 复验是本地纯图像对比（第二帧同区域 8×8 灰度指纹），零模型调用；
  - 失败三态：locate_failed / scene_changed / 正常，供主脑决策换说法或等待。
"""
from __future__ import annotations

import json
import logging
import sys
import time
from pathlib import Path
from typing import Any

from .ax import Ax, AxError
from . import frontwin
from .config import Config, state_home
from .domain_map import DOMAIN_LABEL, box_to_screen, domain_for, to_screen

logger = logging.getLogger(__name__)

_SIG_GRID = 8          # 复验指纹网格
_SIG_PASS_HAMMING = 8  # 8×8=64 位中差异 ≤8 视为画面稳定（动画/光标噪声容限）
_FRAME_EXPAND = 12     # 复验区域外扩像素


class Desktopctl:
    def __init__(self, cfg: Config | None = None, executor: Any = None,
                 grounder: Any = None, ax: Any = None):
        self.cfg = cfg or Config.load()
        self._executor = executor
        self._grounder = grounder
        self._ax = ax
        self._title_reader = None   # 会话标题 OCR（惰性换 Vision；测试可注替身）
        self.domain = domain_for(self.cfg.grounding.model, self.cfg.grounding.domain)

    # ── 会话标题读眼（2026-12-23 发错群事故后的原子感知件）────────────────────
    # 事故根子=CLI 截图的图腿断了（payload 漏 attachments，帧全程只注文字），
    # 模型盲操作；按 zhp 分层裁决不在 send 面加限制——原子工具保持哑，修眼不修手。
    # read_title 是原子读取工具（OCR 会话标题条），给模型的智商自己拿去核对。
    _TITLE_REGION = (0.26, 0.01, 0.74, 0.14)  # 会话标题条（相对窗口截图的分数）

    def _title_ocr(self, image_path: str, box: tuple[int, int, int, int]) -> str:
        if self._title_reader is None:
            from .ocr import read_text

            self._title_reader = read_text
        return self._title_reader(image_path, box)

    def _verify_conversation_title(self, wid: int | None, expected: str,
                                   region: tuple[float, float, float, float] | None
                                   ) -> dict[str, Any]:
        """读当前会话标题，跟 expected 对账。返回 {"ok", "code", "title_ocr"}。"""
        shot = self.screenshot({"window_id": wid} if wid else {"monitor": 1})
        if not shot.get("ok"):
            return {"ok": False, "code": "verify_failed",
                    "title_ocr": "",
                    "message": f"核对会话标题要先截图，截图失败：{shot.get('error')}"}
        w, h = int(shot.get("width") or 1), int(shot.get("height") or 1)
        fx1, fy1, fx2, fy2 = region or self._TITLE_REGION
        box = (int(fx1 * w), int(fy1 * h), int(fx2 * w), int(fy2 * h))
        text = self._title_ocr(str(shot["image_path"]), box)
        squash = "".join(text.split())
        if "".join(expected.split()) in squash:
            return {"ok": True, "code": "", "title_ocr": text}
        code = "no_conversation" if not squash else "target_mismatch"
        hint = ("窗口里没有打开的会话——先导航到目标会话再发"
                if code == "no_conversation" else
                f"当前会话不是「{expected}」，先切对会话再发")
        return {"ok": False, "code": code, "title_ocr": text, "message": hint}

    def read_title(self, args: dict[str, Any]) -> dict[str, Any]:
        """独立子命令：只读当前会话标题不发送——模型发送前的廉价自查。"""
        t0 = time.monotonic()
        region = None
        raw = str(args.get("region") or "").strip()
        if raw:
            try:
                parts = [float(x) for x in raw.split(",")]
                if len(parts) != 4:
                    raise ValueError
                region = tuple(parts)  # type: ignore[assignment]
            except ValueError:
                return _err("bad_args", "region 要是 x1,y1,x2,y2 四个 0~1 小数")
        try:
            verdict = self._verify_conversation_title(
                args.get("window_id"), str(args.get("expect") or ""), region)
        except Exception as exc:
            return _err("verify_failed", f"标题读不出来，按对不上处理：{exc}",
                        elapsed_ms=int((time.monotonic() - t0) * 1000))
        out: dict[str, Any] = {"ok": True, "window_id": args.get("window_id"),
                               "title_ocr": verdict["title_ocr"],
                               "elapsed_ms": int((time.monotonic() - t0) * 1000)}
        if args.get("expect"):
            out["match"] = verdict["ok"]
            if not verdict["ok"]:
                out.update({"ok": False, "error": verdict["code"],
                            "message": verdict.get("message", "")})
        out["note"] = ("OCR 读出的标题条原文在 title_ocr——发消息前用它核对会话身份。"
                       "区域不对可用 --region x1,y1,x2,y2 调。")
        return out

    # ── 部件（惰性：CLI status 不碰 Quartz/网络）────────────────────────────
    @property
    def executor(self):
        if self._executor is None:
            from .executor import get_executor

            self._executor = get_executor()
        return self._executor

    @property
    def grounder(self):
        if self._grounder is None:
            from .grounding import GroundingClient

            g = self.cfg.grounding
            self._grounder = GroundingClient(g.base_url, g.api_key, g.model,
                                            timeout_s=g.timeout_s)
        return self._grounder

    # ── 落盘目录 ─────────────────────────────────────────────────────────────
    def _dir(self, name: str) -> Path:
        d = state_home() / name
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _prune(self, d: Path, pattern: str, keep: int) -> None:
        try:
            files = sorted(d.glob(pattern))
            for old in files[:-keep] if keep > 0 else []:
                old.unlink(missing_ok=True)
        except Exception:
            logger.debug("prune %s failed", d, exc_info=True)

    # ── 截帧（供定位/复验）：PNG、降采样到定位宽 ────────────────────────────
    def _ground_frame(self, tag: str, window_id: int | None = None,
                      monitor: int = 1) -> dict[str, Any]:
        """截一帧落盘（PNG，最长边按 grounding.max_width 缩）。

        返回 {path, width, height}——width/height 为**落盘图**的实际像素尺寸，
        坐标域换算必须用这份尺寸（模型看到的就是这张图）。"""
        out = self._dir("frames") / f"{tag}_{int(time.time() * 1000)}.png"
        info = self.executor.screenshot(out, window_id=window_id, monitor=monitor)
        path = Path(info["path"])
        w, h = int(info["width"]), int(info["height"])
        max_w = self.cfg.grounding.max_width
        if w > max_w:
            try:
                from PIL import Image

                with Image.open(path) as im:
                    img = im.convert("RGB")
                    nh = max(1, round(img.height * max_w / img.width))
                    img = img.resize((max_w, nh))
                    img.save(str(path), format="PNG")
                w, h = max_w, nh
            except Exception:
                logger.debug("ground frame downscale failed", exc_info=True)
        # 清理只收自己的前缀——frames/ 里混着 loc_/reval_/reval2_，全局按名排序
        # 会把字母序最前的 loc_ 帧当"最旧"误删（复验静默失效，2026-12-21 单测实锤）
        self._prune(self._dir("frames"), f"{tag}_*.png", 6)
        return {"path": str(path), "width": w, "height": h,
                "origin": info.get("origin"), "bounds_size": info.get("bounds_size")}

    # ── 落点回证（2026-12-23 zhp：定位单不许裸像素定稿）──────────────────────
    def _point_evidence(self, pt: tuple[float, float], window_id: int | None,
                        monitor: int, delay_s: float = 0.4) -> tuple[dict[str, Any] | None, str]:
        """动作后截「落点周围小图」随结果送达，让模型看到真实落点。

        动作后画面会变（开会话/弹菜单），等 delay_s 再拍——回证拍的是动作
        **生效后**的状态，不是按下瞬间。返回 (证据, 失败原因)——图仅是证据
        不是动作本身，拍不成不让 ok 的点击报错，但原因要带出来（回证 0 条
        这种哑故障不能再哑着，2026-12-23 验收夜实锤）。"""
        try:
            time.sleep(delay_s)
            out = self._dir("shots") / f"evi_{int(time.time() * 1000)}.jpg"
            info = self.executor.screenshot(
                out, window_id=int(window_id) if window_id else None, monitor=monitor)
            from PIL import Image

            origin = info.get("origin") or {"x": 0, "y": 0}
            fx = pt[0] - float(origin.get("x", 0))
            fy = pt[1] - float(origin.get("y", 0))
            with Image.open(info["path"]) as im:
                img = im.convert("RGB")
                cx, cy = round(fx), round(fy)
                half_w, half_h = 240, 150
                box = (max(0, cx - half_w), max(0, cy - half_h),
                       min(img.width, cx + half_w), min(img.height, cy + half_h))
                img.crop(box).save(out, format="JPEG", quality=75)
            self._prune(self._dir("shots"), "evi_*.jpg", 12)
            return {"path": str(out)}, ""
        except Exception as exc:
            logger.debug("point evidence failed", exc_info=True)
            return None, f"{type(exc).__name__}: {exc}"

    # ── 工具一：screenshot（给主脑看的图）───────────────────────────────────
    def screenshot(self, args: dict[str, Any]) -> dict[str, Any]:
        t0 = time.monotonic()
        window_id = args.get("window_id")
        monitor_raw = args.get("monitor")
        monitor = int(monitor_raw) if monitor_raw is not None else 1
        out = self._dir("shots") / f"screen_{int(time.time() * 1000)}.png"
        info = self.executor.screenshot(out, window_id=int(window_id) if window_id else None,
                                        monitor=monitor)
        final = _compress_jpeg(Path(info["path"]),
                               max_width=self.cfg.screenshot.max_width,
                               quality=self.cfg.screenshot.jpeg_quality)
        self._prune(self._dir("shots"), "screen_*.jpg", self.cfg.screenshot.keep)
        w, h = _image_size(final)
        # 「图上像素 → 屏幕逻辑点」的倍率（2026-12-29 浩普：换算是工具的事，
        # 主脑只管报图上的坐标）。图被 max_width 缩过 → 倍率 > 1。
        try:
            sw, sh = self.executor.screen_size()
        except Exception:
            sw = sh = 0
        px_scale = [round(sw / w, 4), round(sh / h, 4)] if (w and h and sw and sh) else None
        return {
            "ok": True,
            "image_path": str(final),
            "width": w, "height": h,
            "screen": [sw, sh],
            "px_to_screen": px_scale,
            "window_id": info.get("window_id"),
            "monitor": monitor,
            "note": f"截图 {w}x{h}（屏幕 {sw}x{sh}）。坐标直接报这张图上的位置"
                    f"——desktopctl click --x … --y … --shot 这张图，工具自己换算。",
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }

    # ── 工具二：click（描述定位 + 复验 + 点击）──────────────────────────────
    def click(self, args: dict[str, Any]) -> dict[str, Any]:
        t0 = time.monotonic()
        target = str(args.get("target") or "").strip()
        if not target:
            return _err("bad_args", "target 不能为空——给一句能让人在屏幕上找到它的完整描述")
        button = str(args.get("button") or "left").lower()
        click_count = int(args.get("click_count") or 1)

        try:
            loc = self._locate_fresh(target, window_id=args.get("window_id"),
                                     monitor=int(args.get("monitor") or 1))
        except Exception as exc:   # 窗口已关等——如实报错，不点
            return _err("action_failed", str(exc),
                        elapsed_ms=int((time.monotonic() - t0) * 1000))
        if not loc["ok"]:
            return {**loc, "elapsed_ms": int((time.monotonic() - t0) * 1000)}
        pt, box_scr = loc["point"], loc["box"]
        win_id = loc.get("frame_window")   # 定位帧用的窗号，复验/回证跟同一画幅

        # 复验：第二帧同区域指纹比对（本地零模型调用）。变了→对第二帧重新定位
        # 一次；再拍第三帧还不稳→scene_changed，让主脑等画面稳了再来。
        if self.cfg.revalidate:
            frame2 = self._ground_frame("reval", window_id=win_id,
                                        monitor=int(args.get("monitor") or 1))
            if not _region_stable(Path(loc["frame_path"]), loc["frame_box"],
                                  Path(frame2["path"]),
                                  (frame2["width"], frame2["height"])):
                loc2 = self._locate_on(target, frame2)
                if not loc2["ok"]:
                    return {**loc2, "elapsed_ms": int((time.monotonic() - t0) * 1000)}
                pt, box_scr = loc2["point"], loc2["box"]
                frame3 = self._ground_frame("reval2", window_id=win_id,
                                            monitor=int(args.get("monitor") or 1))
                if not _region_stable(Path(frame2["path"]), loc2["frame_box"],
                                      Path(frame3["path"]),
                                      (frame3["width"], frame3["height"])):
                    return {"ok": False, "error": "scene_changed",
                            "message": "画面在持续变动（动画/切窗中）。等一两秒重试，"
                                       "或先 screenshot 看清现状。",
                            "elapsed_ms": int((time.monotonic() - t0) * 1000)}

        try:
            occl = self._ensure_unoccluded(win_id, pt)
            result = self.executor.click(pt[0], pt[1], button=button,
                                         click_count=click_count,
                                         hold_ms=int(args.get("hold_ms") or 0))
        except Exception as exc:   # ActionError 带授权指引，原样回传
            return _err("action_failed", str(exc),
                        elapsed_ms=int((time.monotonic() - t0) * 1000))
        # 落点回证：点击后截落点周围小图随结果送达——定位是否命中原目标，
        # 模型看图就知道（裸像素定稿无凭据，2026-12-23 验收翻车根子）
        evi, evi_err = self._point_evidence(pt, window_id=win_id,
                                            monitor=int(args.get("monitor") or 1))
        note = occl or ""
        if evi:
            note = (note + "；" if note else "") + (
                "落点回证已随本结果送达（点击后 0.4s 拍摄）——看图核对点中的"
                "是不是目标；不是就 screenshot 看现状再换说法重定位。")
        return {
            "ok": True,
            "target": target,
            "x": pt[0], "y": pt[1],
            "box": list(box_scr),
            **({"frame": {"window_id": win_id,
                          **({"owner": loc.get("frame_owner")}
                             if loc.get("frame_owner") else {})}}
               if win_id else {}),
            "button": button, "click_count": click_count,
            "hold_ms": int(args.get("hold_ms") or 0),
            **({"image_path": evi["path"]} if evi else {}),
            **({"evidence_error": evi_err} if evi_err else {}),
            **({"note": note} if note else {}),
            "grounding": {"model": self.cfg.grounding.model,
                          "domain": self.domain,
                          "domain_label": DOMAIN_LABEL.get(self.domain, self.domain),
                          "latency_ms": loc.get("latency_ms")},
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
            **result,
        }

    def click_point(self, x: float, y: float, button: str = "left",
                    click_count: int = 1, shot: str | None = None,
                    monitor: int | None = None,
                    window_id: int | None = None,
                    hold_ms: int = 0) -> dict[str, Any]:
        """坐标点击：跳过 4V 定位，直接点（主脑已自己看图给点）。

        坐标语义：**逻辑点**（1710x1107 那套）。若给了 shot（这张坐标量自的
        截图绝对路径），自动把「该图上的像素」换算成逻辑点——看图的人不用
        知道 Retina 两倍的事：px * (screen_logical / img_size)。
        不给 shot 就按逻辑点直接点。2026-12-29 加。

        坐标是**窗口内坐标系**（2026-12-29 浩普：「把某个软件放到前台，整个
        坐标系都基于这个软件来定义」）：给了 window，则 (x,y) 先在该窗口内
        （由该窗截图归一化到逻辑点后量得），换算：逻辑点 = 窗口 bounds 原点 +
        (x,y)*scale；并先把该窗口激活到前台再点。窗口再小也不影响——坐标系
        跟着窗口走。「准的时候就不用 activate」也兼容：不传 window 就是原来的
        整屏逻辑点直点（零额外开销）。
        """
        t0 = time.monotonic()
        lx, ly = float(x), float(y)
        conv = None
        if window_id is not None:
            try:
                b = self.executor._window_bounds(int(window_id))
                if not b:
                    return _err("bad_args", f"窗口 {window_id} 不在屏（可能被关）",
                                elapsed_ms=int((time.monotonic() - t0) * 1000))
                # 窗口内坐标 → 屏幕逻辑点：窗口截图是「按 display_scale 归一后」
                # 的逻辑点尺寸，因此窗口内给的 x,y 直接就是逻辑点，加 bounds 原点即可。
                sc = 1.0
                try:
                    sc = float(self.executor.display_scale())
                except Exception:
                    sc = 1.0
                if sc and abs(sc - 1.0) > 0.01:
                    # 若调用方给的是「窗口截图的物理像素」，除 scale 归一到逻辑点
                    lx, ly = lx / sc, ly / sc
                lx, ly = lx + float(b.get("x") or 0), ly + float(b.get("y") or 0)
                conv = {"window_id": int(window_id), "bounds": b,
                        "scale": sc, "screen_point": [round(lx, 1), round(ly, 1)]}
                # 先把该窗口提到前台（浩普：坐标系基于这个软件）
                try:
                    self.executor.activate_window(int(window_id))
                    time.sleep(0.15)
                except Exception:
                    pass
            except Exception as exc:
                return _err("bad_args", f"window 换算失败：{type(exc).__name__}: {exc}",
                            elapsed_ms=int((time.monotonic() - t0) * 1000))
        # 坐标语义：**图上像素**（主脑看的就是这张图）→ 工具负责换算成屏幕逻辑点。
        # 浩普 2026-12-29：「应该是工具层自己来做这件事，它可以检测屏幕是什么、
        # 对应的分辨率是什么，给你换算好」「你说是什么坐标，它理上就应该点到」。
        # 没给 shot 就默认用最近一张截图（就是主脑刚看的那张）。
        src_shot = shot
        if not src_shot and window_id is None:
            try:
                shots = sorted(self._dir("shots").glob("screen_*.jpg"),
                               key=lambda q: q.stat().st_mtime, reverse=True)
                if shots:
                    src_shot = str(shots[0])
            except Exception:
                src_shot = None
        if src_shot:
            try:
                from PIL import Image

                with Image.open(src_shot) as im:
                    iw, ih = im.width, im.height
                sw, sh = self.executor.screen_size()
                if iw and ih and sw and sh:
                    sx, sy = sw / iw, sh / ih
                    lx, ly = lx * sx, ly * sy
                    conv = {"shot": src_shot, "img": [iw, ih], "screen": [sw, sh],
                            "scale": [round(sx, 4), round(sy, 4)]}
            except Exception as exc:
                return _err("bad_args", f"shot 读不了：{type(exc).__name__}: {exc}",
                            elapsed_ms=int((time.monotonic() - t0) * 1000))

        pt = (lx, ly)
        win_id = None
        try:
            win_id, _owner = self._auto_window()
        except Exception:
            win_id = None
        try:
            # 2026-12-29 浩普：人的操作是鼠标挪过去直接点，不要预判遮挡去激活窗口。
            # z 序前有「ego lite / 与您的 Agent 聊天」浮层时会把正常点击带偏。
            occl = None
            result = self.executor.click(lx, ly, button=button,
                                         click_count=int(click_count),
                                         hold_ms=int(hold_ms or 0))
        except Exception as exc:
            return _err("action_failed", str(exc),
                        elapsed_ms=int((time.monotonic() - t0) * 1000))
        # 坐标模式不拍「落点回证」：视觉跟随（vision_follow）开着时画面每轮
        # 自动随消息送达，点完下一轮我自己就看见了；再截一张小图纯属多余，
        # 而且前台窗口猜错时 CGWindowList 会阻塞 ~30s（2026-12-29 实测 30.7s）。
        # 浩普 2026-12-29：「你打开视觉的时候，为什么还需要落点回证的小图呢」。
        note = occl or ""
        evi, evi_err = None, ""
        return {
            "ok": True,
            "mode": "point",
            "x": lx, "y": ly,
            "button": button, "click_count": int(click_count),
            **({"hold_ms": int(hold_ms)} if hold_ms else {}),
            **(("conversion" + "") if False else {}),
            **({"conversion": conv} if conv else {}),
            **({"image_path": evi["path"]} if evi else {}),
            **({"evidence_error": evi_err} if evi_err else {}),
            **({"note": note} if note else {}),
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }

    def mouse_down(self, x=None, y=None, *, button: str = "left",
                   shot: str | None = None) -> dict[str, Any]:
        """按下鼠标不抬（拖拽/长按的第一步）。坐标同 click_point：图上像素先换逻辑点。"""
        t0 = time.monotonic()
        lx, ly = None, None
        if x is not None and y is not None:
            lx, ly = self._shot_to_screen(float(x), float(y), shot)
        try:
            out = self.executor.mouse_down(
                int(lx) if lx is not None else None,
                int(ly) if ly is not None else None, button=button)
        except Exception as exc:
            return _err("action_failed", str(exc),
                        elapsed_ms=int((time.monotonic() - t0) * 1000))
        out["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
        return out

    def mouse_up(self, x=None, y=None, *, button: str = "left",
                 shot: str | None = None) -> dict[str, Any]:
        """抬起鼠标（拖拽/长按收尾）。坐标同 click_point。"""
        t0 = time.monotonic()
        lx, ly = None, None
        if x is not None and y is not None:
            lx, ly = self._shot_to_screen(float(x), float(y), shot)
        try:
            out = self.executor.mouse_up(
                int(lx) if lx is not None else None,
                int(ly) if ly is not None else None, button=button)
        except Exception as exc:
            return _err("action_failed", str(exc),
                        elapsed_ms=int((time.monotonic() - t0) * 1000))
        out["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
        return out

    def _shot_to_screen(self, x: float, y: float, shot: str | None):
        """图上像素 → 屏幕逻辑点（同 click_point 的换算；没给 shot 用最近一张屏幕截图）。"""
        src_shot = shot
        if not src_shot:
            try:
                shots = sorted(self._dir("shots").glob("screen_*.jpg"),
                               key=lambda q: q.stat().st_mtime, reverse=True)
                if shots:
                    src_shot = str(shots[0])
            except Exception:
                src_shot = None
        if not src_shot:
            return x, y
        try:
            from PIL import Image
            with Image.open(src_shot) as im:
                iw, ih = im.width, im.height
            sw, sh = self.executor.screen_size()
            if iw and ih and sw and sh:
                return x * sw / iw, y * sh / ih
        except Exception:
            pass
        return x, y

    def drag(self, args: dict[str, Any]) -> dict[str, Any]:
        """拖拽：source 起点、destination 终点，两端各自定位后交给执行器。

        场景：把桌面/访达的文件拖进聊天窗口发文件、拖滑块、整理文件。
        window_id 两端共用；跨窗口拖拽用 source_window/destination_window
        分别指定（优先级高于 window_id）。"""
        t0 = time.monotonic()
        src_desc = str(args.get("source") or "").strip()
        dst_desc = str(args.get("destination") or "").strip()
        # 坐标拖拽（2026-12-29）：给了 src_x/src_y 与 dst_x/dst_y 就跳过 4V 定位，
        # 语义同 click --x/--y（图上像素 → 逻辑点，配 shot 换算）。
        if args.get("src_x") is not None and args.get("dst_x") is not None:
            shot = args.get("shot")
            try:
                sx_, sy_ = self._shot_to_screen(float(args["src_x"]), float(args["src_y"]), shot)
                dx_, dy_ = self._shot_to_screen(float(args["dst_x"]), float(args["dst_y"]), shot)
                res = self.executor.drag((int(sx_), int(sy_)), (int(dx_), int(dy_)))
            except Exception as exc:
                return _err("action_failed", str(exc),
                            elapsed_ms=int((time.monotonic() - t0) * 1000))
            return {"ok": True, "mode": "point",
                    "from": [int(sx_), int(sy_)], "to": [int(dx_), int(dy_)],
                    "elapsed_ms": int((time.monotonic() - t0) * 1000), **res}
        if not src_desc or not dst_desc:
            return _err("bad_args",
                        "source 和 destination 都不能为空——各给一句能让人在屏幕上"
                        "找到它的完整描述")
        src_win = args.get("source_window") or args.get("window_id")
        dst_win = args.get("destination_window") or args.get("window_id")

        try:
            src = self._locate_fresh(src_desc,
                                     window_id=int(src_win) if src_win else None,
                                     monitor=int(args.get("monitor") or 1))
        except Exception as exc:   # 窗口已关等——如实报错，不拖
            return _err("action_failed", f"起点定位失败：{exc}",
                        elapsed_ms=int((time.monotonic() - t0) * 1000))
        if not src["ok"]:
            return {**src, "elapsed_ms": int((time.monotonic() - t0) * 1000)}
        try:
            dst = self._locate_fresh(dst_desc,
                                     window_id=int(dst_win) if dst_win else None,
                                     monitor=int(args.get("monitor") or 1))
        except Exception as exc:
            return _err("action_failed", f"终点定位失败：{exc}",
                        elapsed_ms=int((time.monotonic() - t0) * 1000))
        if not dst["ok"]:
            return {**dst, "elapsed_ms": int((time.monotonic() - t0) * 1000)}

        sp, dp = src["point"], dst["point"]
        try:
            occl = self._ensure_unoccluded(src.get("frame_window"), sp, activate=True)
            occl2 = self._ensure_unoccluded(dst.get("frame_window"), dp, activate=False)
            result = self.executor.drag((int(sp[0]), int(sp[1])),
                                        (int(dp[0]), int(dp[1])))
        except Exception as exc:   # ActionError 带授权指引，原样回传
            return _err("action_failed", str(exc),
                        elapsed_ms=int((time.monotonic() - t0) * 1000))
        notes = [n for n in (occl, occl2) if n]
        return {
            "ok": True,
            "source": src_desc, "destination": dst_desc,
            "from": [int(sp[0]), int(sp[1])], "to": [int(dp[0]), int(dp[1])],
            "source_box": list(src["box"]), "destination_box": list(dst["box"]),
            **({"note": " ".join(notes)} if notes else {}),
            "grounding": {"model": self.cfg.grounding.model,
                          "domain": self.domain,
                          "domain_label": DOMAIN_LABEL.get(self.domain, self.domain)},
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
            **result,
        }

    # ── 定位（内部）：当场拍帧 + 换算到屏幕点 ────────────────────────────────
    def _ensure_unoccluded(self, window_id: int | None, pt,
                           activate: bool = True) -> str | None:
        """窗口帧定位出的屏幕点可能被更高层的窗口盖住——动手前查一遍 z 序。

        activate=True：点被别人占着就先把目标窗口带到前台（点击/滚动/拖拽起点）。
        activate=False：只提示不动窗口——拖拽终点不需要在前台（松手照样落到
        背景窗口），而激活终点会把刚前置的源窗口又盖回去（2026-12-21 拖拽
        首战+重试两次实锤的乒乓坑）。"""
        if not window_id or not pt:
            return None
        try:
            wins = self.executor.list_windows(on_screen_only=True)
        except Exception:
            return None
        idx = None
        for i, w in enumerate(wins):
            if int(w.get("window_id") or 0) == int(window_id):
                idx = i
                break
        if idx is None:   # 目标窗口不在屏（截图后才关的）——交给动作层报错
            return None
        for w in wins[:idx]:   # 比目标更靠前的窗口
            b = w.get("bounds") or {}
            x, y = float(b.get("x") or 0), float(b.get("y") or 0)
            wd, ht = float(b.get("width") or 0), float(b.get("height") or 0)
            if wd > 0 and ht > 0 and x <= pt[0] < x + wd and y <= pt[1] < y + ht:
                tail = "已先把目标窗口带到前台再动手。"
                if activate:
                    try:
                        self.executor.activate_window(int(window_id))
                        time.sleep(0.3)
                    except Exception:
                        pass
                else:
                    tail = "本次不激活（拖拽终点无需在前台，松手照样落到它身上）。"
                return (f"注意：目标点 ({int(pt[0])},{int(pt[1])}) 原本被更高层的窗口"
                        f"「{w.get('owner') or w.get('title') or '其他窗口'}」盖着，{tail}")
        return None

    # ── 画幅自动收窄（2026-12-24 原子定位对账：同 8 目标整桌画幅 0/8 命中、
    # 偏 147~393px，窗口帧 8/8 中位 9px——画幅选择是准头第一杠杆）────────────
    def _frontmost_pid(self) -> int:
        """前台 app 的 pid；拿不到（权限/无前台）回 0。测试可覆写。"""
        try:
            from AppKit import NSWorkspace

            app = NSWorkspace.sharedWorkspace().frontmostApplication()
            return int(app.processIdentifier()) if app is not None else 0
        except Exception:
            logger.debug("frontmost lookup failed", exc_info=True)
            return 0

    def _auto_window(self) -> tuple[int, str]:
        """无 window_id 时把画幅收窄到前台 app 的在屏主窗（面积最大一扇）。

        取不到（前台无窗口等）回 (0, "")，调用方回落整桌画幅——旧行为兜底。
        判定规则收口在 frontwin（ring front 连拍同源），这里注入 executor 的
        窗口清单与可覆写的前台 pid。"""
        try:
            w = frontwin.front_window(
                frontmost_pid_fn=self._frontmost_pid,
                list_windows_fn=self.executor.list_windows)
        except Exception:
            logger.debug("auto window resolve failed", exc_info=True)
            return 0, ""
        if not w:
            return 0, ""
        return int(w.get("window_id") or 0), str(w.get("owner") or "")

    def _locate_fresh(self, target: str, window_id: int | None = None,
                      monitor: int = 1) -> dict[str, Any]:
        owner = ""
        if not window_id:   # 未点名窗口：默认画幅收窄到前台主窗
            window_id, owner = self._auto_window()
            if not window_id:
                window_id = None
        frame = self._ground_frame("loc", window_id=window_id, monitor=monitor)
        loc = self._locate_on(target, frame)
        if loc.get("ok"):
            loc["frame_window"] = window_id
            if owner:
                loc["frame_owner"] = owner
        return loc

    def _locate_on(self, target: str, frame: dict[str, Any]) -> dict[str, Any]:
        img_w, img_h = int(frame["width"]), int(frame["height"])
        res = self.grounder.locate(Path(frame["path"]), target, img_w, img_h)
        if not res.ok:
            return {"ok": False, "error": _classify_locate_error(res.error),
                    "message": _locate_error_message(res.error, target),
                    "grounding": {"model": self.cfg.grounding.model,
                                  "domain": self.domain,
                                  "latency_ms": res.latency_ms}}
        scr_w, scr_h = self.executor.screen_size()
        origin = frame.get("origin")
        if origin:
            # 窗口帧：先换算到窗口逻辑点，再平移窗口原点到全局（origin 来自
            # executor 截图时的 kCGWindowBounds，与帧一一对应）。
            # 2026-12-21 空框实验定案：整桌面画幅下空白低锚点目标（聊天输入框）
            # 定位崩到 0/12，同一画面裁到窗口 3/3——窗口帧是这类目标的解药。
            bw, bh = (int(v) for v in (frame.get("bounds_size") or (img_w, img_h)))
            ox, oy = int(origin[0]), int(origin[1])
            rel = to_screen((res.x, res.y), img_w, img_h, self.domain, bw, bh)
            box_rel = box_to_screen(
                (res.x - res.w / 2, res.y - res.h / 2, res.w, res.h),
                img_w, img_h, self.domain, bw, bh)
            pt = (max(0, min(scr_w - 1, rel[0] + ox)),
                  max(0, min(scr_h - 1, rel[1] + oy)))
            box = (max(0, box_rel[0] + ox), max(0, box_rel[1] + oy),
                   box_rel[2], box_rel[3])
        else:
            pt = to_screen((res.x, res.y), img_w, img_h, self.domain, scr_w, scr_h)
            box = box_to_screen((res.x - res.w / 2, res.y - res.h / 2, res.w, res.h),
                                img_w, img_h, self.domain, scr_w, scr_h)
        return {"ok": True, "point": pt, "box": box,
                "frame_path": frame["path"],
                "frame_box": _frame_box(img_w, img_h, res.x, res.y, res.w, res.h),
                "latency_ms": res.latency_ms}

    # ── 其余动作 ─────────────────────────────────────────────────────────────
    def type_text(self, args: dict[str, Any]) -> dict[str, Any]:
        t0 = time.monotonic()
        text = str(args.get("text") or "")
        target = str(args.get("target") or "").strip()
        if not text:
            return _err("bad_args", "text 不能为空")
        if target:
            pre = self.click({"target": target, "window_id": args.get("window_id")})
            if not pre.get("ok"):
                return {**pre, "stage": "locate_focus"}
        try:
            result = self.executor.type_text(text)
        except Exception as exc:
            return _err("action_failed", str(exc),
                        elapsed_ms=int((time.monotonic() - t0) * 1000))
        return {"ok": True, "chars": result.get("chars", len(text)),
                "focused_by_click": bool(target),
                "elapsed_ms": int((time.monotonic() - t0) * 1000)}

    def press_key(self, args: dict[str, Any]) -> dict[str, Any]:
        t0 = time.monotonic()
        key = str(args.get("key") or "").strip()
        if not key:
            return _err("bad_args", "key 不能为空（如 \"Return\"、\"cmd+c\"）")
        try:
            result = self.executor.press_key(key)
        except Exception as exc:
            return _err("action_failed", str(exc),
                        elapsed_ms=int((time.monotonic() - t0) * 1000))
        return {"ok": True, **result, "elapsed_ms": int((time.monotonic() - t0) * 1000)}

    def scroll(self, args: dict[str, Any]) -> dict[str, Any]:
        t0 = time.monotonic()
        direction = str(args.get("direction") or "down").lower()
        amount = int(args.get("amount") or 3)
        target = str(args.get("target") or "").strip()
        if target:
            loc = self._locate_fresh(target, window_id=args.get("window_id"))
            if not loc["ok"]:
                return {**loc, "elapsed_ms": int((time.monotonic() - t0) * 1000)}
            x, y = loc["point"]
        else:
            pos = self.executor.cursor_position()
            x, y = int(pos["x"]), int(pos["y"])
        try:
            result = self.executor.scroll(x, y, direction, amount)
        except Exception as exc:
            return _err("action_failed", str(exc),
                        elapsed_ms=int((time.monotonic() - t0) * 1000))
        return {"ok": True, **result, "elapsed_ms": int((time.monotonic() - t0) * 1000)}

    def list_windows(self, args: dict[str, Any]) -> dict[str, Any]:
        t0 = time.monotonic()
        windows = self.executor.list_windows(
            on_screen_only=bool(args.get("on_screen_only", True)))
        return {"ok": True, "count": len(windows), "windows": windows,
                "elapsed_ms": int((time.monotonic() - t0) * 1000)}

    def activate_window(self, args: dict[str, Any]) -> dict[str, Any]:
        t0 = time.monotonic()
        wid = args.get("window_id")
        if not wid:
            return _err("bad_args", "必须传 window_id（来自 mcp_desktopctl_list_windows）")
        try:
            result = self.executor.activate_window(int(wid))
        except Exception as exc:
            return _err("action_failed", str(exc),
                        elapsed_ms=int((time.monotonic() - t0) * 1000))
        return {"ok": True, **result, "elapsed_ms": int((time.monotonic() - t0) * 1000)}

    def front_window(self, args: dict[str, Any]) -> dict[str, Any]:
        """前台应用主窗号（只读）。

        跟随 front 源（模型操作哪个 app，跟随近景就是哪个 app）与脚本取景
        共用一个事实源——判定与定位画幅自动收窄同款（前台 pid → 面积最大
        在屏窗），不另造第二套「前台」判定。"""
        t0 = time.monotonic()
        wid, owner = self._auto_window()
        if not wid:
            return _err("no_front_window", "前台应用没有在屏窗口（或读不到前台 pid）",
                        elapsed_ms=int((time.monotonic() - t0) * 1000))
        return {"ok": True, "window_id": int(wid), "owner": owner,
                "elapsed_ms": int((time.monotonic() - t0) * 1000)}

    # ── AX 层（辅助功能树：能点名的元素，不截图不定位）────────────────────────
    # 选路规矩（zhp 2026-12-22 统筹方案）：按钮/菜单/列表项/输入框先 ax_tree +
    # ax_click（快数倍、按元素寻址不会落错窗）；画布/自由图形这类 AX 树里没有
    # 的东西才走视觉 click。本层没有全量命令——关窗只能逐扇 close_window。

    @property
    def ax(self) -> Ax:
        if self._ax is None:
            if sys.platform != "darwin":
                raise AxError("no_platform", "AX 层只支持 macOS（Windows 走 UIA 另实现）")
            self._ax = Ax()
        return self._ax

    def _ax_window(self, window_id: int) -> dict[str, Any]:
        """window_id → pid/bounds/owner/title；窗口不在屏（刚被关等）报 no_window。"""
        wins = self.executor.list_windows(on_screen_only=True)
        for w in wins:
            if int(w.get("window_id") or 0) == int(window_id):
                b = w.get("bounds") or {}
                return {"pid": int(w.get("pid") or 0),
                        "bounds": (int(b.get("x") or 0), int(b.get("y") or 0),
                                   int(b.get("width") or 0), int(b.get("height") or 0)),
                        "owner": w.get("owner") or "",
                        "title": w.get("title") or ""}
        raise AxError("no_window",
                      f"window_id {window_id} 不在屏上（可能刚被关掉）——先 "
                      "list_windows 核对现存的窗口")

    def ax_tree(self, args: dict[str, Any]) -> dict[str, Any]:
        t0 = time.monotonic()
        wid = args.get("window_id")
        if not wid:
            return _err("bad_args", "必须传 window_id（来自 mcp_desktopctl_list_windows）")
        try:
            w = self._ax_window(int(wid))
            data = self.ax.tree(w["pid"], w["bounds"], title=w["title"],
                                depth=int(args.get("depth") or 32),
                                path=args.get("path"),
                                full=bool(args.get("full")))
        except AxError as exc:
            return _err(exc.code, str(exc),
                        elapsed_ms=int((time.monotonic() - t0) * 1000))
        except Exception as exc:
            return _err("ax_error", str(exc)[:200],
                        elapsed_ms=int((time.monotonic() - t0) * 1000))
        return {"ok": True, "window_id": int(wid), "owner": w["owner"],
                "window_title": w["title"], "ax_title": data.get("title"),
                "truncated": bool(data.get("trunc")), "tree": data.get("tree"),
                "folded": data.get("folded", 0), "full": bool(data.get("full")),
                "note": "节点字段：p=路径（ax_click/ax_read 按它定位）、r=角色、"
                        "t=名字、c=子节点数。默认骨架模式：无名空壳已折叠(folded 计数)、"
                        "文本截到 240 字；要看全文用 ax_read --target 或 --path；"
                        "要看某一支用 path=0.0.3 下钻；full=true 才给全量。",
                "elapsed_ms": int((time.monotonic() - t0) * 1000)}

    def ax_click(self, args: dict[str, Any]) -> dict[str, Any]:
        t0 = time.monotonic()
        target = str(args.get("target") or "").strip()
        wid = args.get("window_id")
        if not target:
            return _err("bad_args", "target 不能为空——给元素的名字（按钮文字/菜单项/标签）")
        if not wid:
            return _err("bad_args", "必须传 window_id（来自 mcp_desktopctl_list_windows）")
        try:
            w = self._ax_window(int(wid))
            data = self.ax.locate(w["pid"], w["bounds"], target,
                                  exact=bool(args.get("exact")),
                                  title=w["title"])
            hits = data.get("hits") or []
            if not hits:
                return _err("ax_not_found",
                            f"AX 树里没找到名字含「{target}」的元素——先 ax_tree 看看这扇窗"
                            "有什么，或改走视觉 click（画布/自由图形不在 AX 树里）",
                            elapsed_ms=int((time.monotonic() - t0) * 1000))
            m = hits[0]
            if m.get("press"):
                self.ax.press(w["pid"], w["bounds"], m["p"], title=w["title"])
                via = "axpress"
            else:
                pos, size = m.get("pos"), m.get("sz")
                if not pos or not size:
                    return _err("no_press", "元素既没有 AXPress 也拿不到位置——改走视觉 click",
                                elapsed_ms=int((time.monotonic() - t0) * 1000))
                pt = (int(pos[0] + size[0] / 2), int(pos[1] + size[1] / 2))
                occl = self._ensure_unoccluded(int(wid), pt)
                self.executor.click(pt[0], pt[1])
                via = "position_click"
        except AxError as exc:
            return _err(exc.code, str(exc),
                        elapsed_ms=int((time.monotonic() - t0) * 1000))
        except Exception as exc:
            return _err("ax_error", str(exc)[:200],
                        elapsed_ms=int((time.monotonic() - t0) * 1000))
        out: dict[str, Any] = {"ok": True, "target": target, "via": via,
                               "element": {"role": m.get("r"), "title": m.get("t"),
                                           "path": m.get("p")},
                               "window_id": int(wid),
                               "truncated_search": bool(data.get("trunc")),
                               "elapsed_ms": int((time.monotonic() - t0) * 1000)}
        if via == "position_click":
            out["x"], out["y"] = pt
            if occl:
                out["note"] = occl
        return out

    def ax_read(self, args: dict[str, Any]) -> dict[str, Any]:
        t0 = time.monotonic()
        target = str(args.get("target") or "").strip()
        wid = args.get("window_id")
        if not target:
            return _err("bad_args", "target 不能为空——给元素的名字")
        if not wid:
            return _err("bad_args", "必须传 window_id（来自 mcp_desktopctl_list_windows）")
        try:
            w = self._ax_window(int(wid))
            data = self.ax.locate(w["pid"], w["bounds"], target,
                                  exact=bool(args.get("exact")),
                                  title=w["title"])
            hits = data.get("hits") or []
            if not hits:
                return _err("ax_not_found",
                            f"AX 树里没找到名字含「{target}」的元素——先 ax_tree 看看",
                            elapsed_ms=int((time.monotonic() - t0) * 1000))
            m = hits[0]
            val = self.ax.read(w["pid"], w["bounds"], m["p"], title=w["title"])
        except AxError as exc:
            return _err(exc.code, str(exc),
                        elapsed_ms=int((time.monotonic() - t0) * 1000))
        except Exception as exc:
            return _err("ax_error", str(exc)[:200],
                        elapsed_ms=int((time.monotonic() - t0) * 1000))
        return {"ok": True, "target": target,
                "element": {"role": val.get("r"), "title": val.get("t"),
                            "path": m.get("p")},
                "value": val.get("v"),
                "window_id": int(wid),
                "elapsed_ms": int((time.monotonic() - t0) * 1000)}

    def close_window(self, args: dict[str, Any]) -> dict[str, Any]:
        t0 = time.monotonic()
        wid = args.get("window_id")
        if not wid:
            return _err("bad_args", "必须传 window_id——关窗只能逐扇来（来自 "
                        "mcp_desktopctl_list_windows），绝不要用终端全量关窗")
        try:
            w = self._ax_window(int(wid))
            self.ax.press_close_button(w["pid"], w["bounds"], title=w["title"])
        except AxError as exc:
            return _err(exc.code, str(exc),
                        elapsed_ms=int((time.monotonic() - t0) * 1000))
        except Exception as exc:
            return _err("ax_error", str(exc)[:200],
                        elapsed_ms=int((time.monotonic() - t0) * 1000))
        return {"ok": True, "window_id": int(wid), "owner": w["owner"],
                "note": "已按标准关闭按钮（一次一扇）。若弹出保存/确认框，看清内容再答。",
                "elapsed_ms": int((time.monotonic() - t0) * 1000)}

    # ── 发送面（高层意图：把文字/文件交给一个应用——zhp 2026-12-22 例举）──────
    def send(self, args: dict[str, Any]) -> dict[str, Any]:
        """文字=聚焦输入框打字；文件=剪贴板+粘贴。

        固化实战结论：跨应用拖拽不带载荷（2026-12-22 微信三战的平台结论），
        文件走剪贴板这条实例自救验证过的可靠路。"""
        t0 = time.monotonic()
        text = args.get("text")
        file = args.get("file")
        if not text and not file:
            return _err("bad_args", "text 和 file 至少给一个——要发什么？")
        if text and file:
            return _err("bad_args", "一次只发一样：文字或文件")
        wid = args.get("window_id")
        target = str(args.get("target") or "").strip()
        if not wid and not target:
            return _err("bad_args", "要给 window_id（来自 list_windows）或 "
                        "target（输入框的描述）至少一个——send 需要知道交给谁")
        try:
            if text:
                if target:
                    pre = self.click({"target": target, "window_id": wid})
                    if not pre.get("ok"):
                        return {**pre, "stage": "locate_focus"}
                result = self.executor.type_text(str(text))
                return {"ok": True, "mode": "text",
                        "chars": result.get("chars", len(str(text))),
                        "focused_by_click": bool(target),
                        "note": "字已打进焦点；要直接发送可再按 Return。",
                        "elapsed_ms": int((time.monotonic() - t0) * 1000)}
            fpath = Path(str(file)).expanduser()
            if not fpath.is_file():
                return _err("bad_args", f"文件不存在：{fpath}")
            self._clipboard_put_file(fpath)
            if target:
                pre = self.click({"target": target, "window_id": wid})
                if not pre.get("ok"):
                    return {**pre, "stage": "locate_focus"}
            time.sleep(0.2)   # 聚焦落稳再粘
            self.executor.press_key("cmd+v")
            out: dict[str, Any] = {"ok": True, "mode": "file", "file": str(fpath),
                                   "via": "clipboard+paste",
                                   "elapsed_ms": int((time.monotonic() - t0) * 1000)}
            if args.get("enter"):
                time.sleep(0.5)   # 粘贴上屏再回车（大文件要等上屏）
                self.executor.press_key("Return")
                out["sent"] = True
            else:
                out["note"] = ("文件已粘贴到焦点处；要发送加 enter=true 或自己按 "
                               "Return。粘贴后建议截图核对。")
            return out
        except Exception as exc:
            return _err("action_failed", str(exc)[:200],
                        elapsed_ms=int((time.monotonic() - t0) * 1000))

    def _clipboard_put_file(self, fpath: Path) -> None:
        """把文件引用放上剪贴板（osascript 读成 file URL 类）。"""
        import subprocess as _sp

        script = (f'set the clipboard to (read (POSIX file "{fpath}")'
                  ' as «class furl»)')
        proc = _sp.run(["osascript", "-e", script], capture_output=True,
                       text=True, timeout=5)
        if proc.returncode != 0:
            raise RuntimeError("文件放剪贴板失败："
                               f"{(proc.stderr or '').strip()[:120]}")


# ── 内部小件 ─────────────────────────────────────────────────────────────────


def _err(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "error": code, "message": message, **extra}


def _classify_locate_error(err: str) -> str:
    if err.startswith("no_api_key"):
        return "no_api_key"
    if err.startswith("http_"):
        return "grounding_http"
    if err.startswith("parse"):
        return "locate_failed"
    return "grounding_error"


def _locate_error_message(err: str, target: str) -> str:
    code = _classify_locate_error(err)
    if code == "no_api_key":
        return "定位模型密钥没配上：在模块状态目录 config.json 写 grounding.api_key，"
    if code == "grounding_http":
        return f"定位模型调用失败（{err[:120]}）——稍后重试，或换 screenshot+人工路径"
    return (f"在屏幕上没找到「{target}」。换个更具体的说法再试（带上位置/颜色/邻居元素），"
            "或先 mcp_desktopctl_screenshot 看一眼画面里到底有什么。")


def _frame_box(img_w: int, img_h: int, cx: float, cy: float,
               w: float, h: float) -> tuple[int, int, int, int]:
    """帧坐标系里的复验区域（元素框外扩，钳到图内）。"""
    x0 = max(0, int(cx - w / 2) - _FRAME_EXPAND)
    y0 = max(0, int(cy - h / 2) - _FRAME_EXPAND)
    x1 = min(img_w, int(cx + w / 2) + _FRAME_EXPAND)
    y1 = min(img_h, int(cy + h / 2) + _FRAME_EXPAND)
    if x1 - x0 < 4:
        x0, x1 = max(0, x0 - 4), min(img_w, x0 + 24)
    if y1 - y0 < 4:
        y0, y1 = max(0, y0 - 4), min(img_h, y0 + 24)
    return (x0, y0, x1, y1)


def _region_sig(path: Path, box: tuple[int, int, int, int],
                frame_size: tuple[int, int] | None = None) -> str | None:
    """区域 → 8×8 灰度指纹（hex）。读不到返回 None。"""
    try:
        from PIL import Image

        img = Image.open(str(path))
        if frame_size and (img.width, img.height) != frame_size:
            return None
        x0, y0, x1, y1 = box
        crop = img.convert("L").crop((max(0, x0), max(0, y0),
                                      min(img.width, x1), min(img.height, y1)))
        small = crop.resize((_SIG_GRID, _SIG_GRID))
        return bytes(small.tobytes()).hex()
    except Exception:
        return None


def _region_stable(path_a: Path, box_a: tuple[int, int, int, int],
                   path_b: Path, frame_b_size: tuple[int, int]) -> bool:
    """两帧同区域指纹比对（复验）。b 帧的框按比例映射（两帧同源缩放比例一致）。"""
    try:
        from PIL import Image
    except Exception:
        return True
    sig_a = _region_sig(path_a, box_a)
    if sig_a is None:
        return True   # 指纹拿不到（图读失败等）→ 放行，复验是增强不是门槛
    img_a = Image.open(str(path_a))
    img_b = Image.open(str(path_b))
    bx0 = box_a[0] * img_b.width / img_a.width
    by0 = box_a[1] * img_b.height / img_a.height
    bx1 = box_a[2] * img_b.width / img_a.width
    by1 = box_a[3] * img_b.height / img_a.height
    sig_b = _region_sig(path_b, (int(bx0), int(by0), int(bx1), int(by1)),
                        frame_size=frame_b_size)
    if sig_b is None:
        return True
    ham = sum(bin(int(sig_a[i:i + 2], 16) ^ int(sig_b[i:i + 2], 16)).count("1")
              for i in range(0, len(sig_a), 2))
    return ham <= _SIG_PASS_HAMMING


def _compress_jpeg(png: Path, *, max_width: int, quality: int) -> Path:
    """截图降采样 + JPEG（给主脑看的图）；失败回原 PNG。"""
    try:
        from PIL import Image

        jpg = png.with_suffix(".jpg")
        with Image.open(png) as im:
            img = im.convert("RGB")
            if img.width > max_width:
                h = max(1, round(img.height * max_width / img.width))
                img = img.resize((max_width, h))
            img.save(str(jpg), format="JPEG", quality=quality)
        png.unlink(missing_ok=True)
        return jpg
    except Exception:
        logger.debug("screenshot compress failed", exc_info=True)
        return png


def _image_size(path: Path) -> tuple[int, int]:
    try:
        from PIL import Image

        with Image.open(path) as im:
            return int(im.width), int(im.height)
    except Exception:
        return (0, 0)


def _to_json(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False)
