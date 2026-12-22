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
        self.domain = domain_for(self.cfg.grounding.model, self.cfg.grounding.domain)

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
        return {
            "ok": True,
            "image_path": str(final),
            "width": w, "height": h,
            "window_id": info.get("window_id"),
            "monitor": monitor,
            "note": f"截图已归一到逻辑分辨率（{w}x{h}）。画面已随本结果送达；"
                    "看完用 mcp_desktopctl_click(target=「…的一句话描述」) 动手。",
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

        # 复验：第二帧同区域指纹比对（本地零模型调用）。变了→对第二帧重新定位
        # 一次；再拍第三帧还不稳→scene_changed，让主脑等画面稳了再来。
        if self.cfg.revalidate:
            frame2 = self._ground_frame("reval", window_id=args.get("window_id"),
                                        monitor=int(args.get("monitor") or 1))
            if not _region_stable(Path(loc["frame_path"]), loc["frame_box"],
                                  Path(frame2["path"]),
                                  (frame2["width"], frame2["height"])):
                loc2 = self._locate_on(target, frame2)
                if not loc2["ok"]:
                    return {**loc2, "elapsed_ms": int((time.monotonic() - t0) * 1000)}
                pt, box_scr = loc2["point"], loc2["box"]
                frame3 = self._ground_frame("reval2", window_id=args.get("window_id"),
                                            monitor=int(args.get("monitor") or 1))
                if not _region_stable(Path(frame2["path"]), loc2["frame_box"],
                                      Path(frame3["path"]),
                                      (frame3["width"], frame3["height"])):
                    return {"ok": False, "error": "scene_changed",
                            "message": "画面在持续变动（动画/切窗中）。等一两秒重试，"
                                       "或先 screenshot 看清现状。",
                            "elapsed_ms": int((time.monotonic() - t0) * 1000)}

        try:
            occl = self._ensure_unoccluded(args.get("window_id"), pt)
            result = self.executor.click(pt[0], pt[1], button=button,
                                         click_count=click_count,
                                         hold_ms=int(args.get("hold_ms") or 0))
        except Exception as exc:   # ActionError 带授权指引，原样回传
            return _err("action_failed", str(exc),
                        elapsed_ms=int((time.monotonic() - t0) * 1000))
        return {
            "ok": True,
            "target": target,
            "x": pt[0], "y": pt[1],
            "box": list(box_scr),
            "button": button, "click_count": click_count,
            "hold_ms": int(args.get("hold_ms") or 0),
            **({"note": occl} if occl else {}),
            "grounding": {"model": self.cfg.grounding.model,
                          "domain": self.domain,
                          "domain_label": DOMAIN_LABEL.get(self.domain, self.domain),
                          "latency_ms": loc.get("latency_ms")},
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
            **result,
        }

    def drag(self, args: dict[str, Any]) -> dict[str, Any]:
        """拖拽：source 起点、destination 终点，两端各自定位后交给执行器。

        场景：把桌面/访达的文件拖进聊天窗口发文件、拖滑块、整理文件。
        window_id 两端共用；跨窗口拖拽用 source_window/destination_window
        分别指定（优先级高于 window_id）。"""
        t0 = time.monotonic()
        src_desc = str(args.get("source") or "").strip()
        dst_desc = str(args.get("destination") or "").strip()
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
            occl = self._ensure_unoccluded(
                int(src_win) if src_win else None, sp, activate=True)
            occl2 = self._ensure_unoccluded(
                int(dst_win) if dst_win else None, dp, activate=False)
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

    def _locate_fresh(self, target: str, window_id: int | None = None,
                      monitor: int = 1) -> dict[str, Any]:
        frame = self._ground_frame("loc", window_id=window_id, monitor=monitor)
        return self._locate_on(target, frame)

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
                                depth=int(args.get("depth") or 4))
        except AxError as exc:
            return _err(exc.code, str(exc),
                        elapsed_ms=int((time.monotonic() - t0) * 1000))
        except Exception as exc:
            return _err("ax_error", str(exc)[:200],
                        elapsed_ms=int((time.monotonic() - t0) * 1000))
        return {"ok": True, "window_id": int(wid), "owner": w["owner"],
                "window_title": w["title"], "ax_title": data.get("title"),
                "truncated": bool(data.get("trunc")), "tree": data.get("tree"),
                "note": "节点字段：p=路径（ax_click/ax_read 按它定位）、r=角色、"
                        "t=名字、c=子节点数。truncated=true 说明预算截断——要么提高 "
                        "depth 逐层看，要么转视觉路。",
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
