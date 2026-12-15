"""通用场景兜底：把前台应用拍成模型能读的画面，再按模型说的话动手。

定位（12-10 用户定调）：不是替代主路——微信收发走 wechat_* 专用工具；专用工具
做不了的界面操作、或它们报错时，才走这一套。这一层不认识任何应用：对前台窗口
抽元素、画 0–400 标尺的场景包；原子操作是 click / type / key / scroll，
点之前重验界面没变（元素指纹对不上就拒点）。

坐标语言只有一种：全局 0–400 整数（场景图边缘的标尺，模型主路是报编号角标，坐标只做兜底）。模型说 eN 或 x·y，
换算和执行永远在这层。
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

from wechat_perception import target as target_module
from wechat_perception.elements import Element, blob_elements, drop_photo_fragments, merge, ocr_elements
from wechat_perception.frame import FrameSource
from wechat_perception.ocr_provider import OCRProvider
from wechat_perception.scene_pack import N, inventory, render_pack

from desktop_operator.click import post_click, post_drag, post_scroll
from desktop_operator.errors import OperatorError, Unsupported
from desktop_operator.front import SystemFront
from desktop_operator.keys import SystemKeys

logger = logging.getLogger(__name__)


def resolve_frontmost_candidates() -> list[target_module.WindowTarget]:
    """前台应用层 0 的在屏窗口，面积大的排前。第一扇不一定是真窗：有的应用
    挂一扇从没画过内容、比真窗还大的假窗（网易云实测），拍出来全黑。
    前台判定复用 front 的窗口列表路（front.py）：在屏普通层窗按前后序取最前，
    读 kCGWindowOwnerPID。不走 NSWorkspace frontmostApplication——它给的是
    窗口服务器层面的前台，不是真拿键盘焦点的 app；Automation 授权进程和
    controller 不是同一个时高频误报 app_changed，screen_enter 永远进不去
    （实测 33 连拒）。Electron 系前后两个进程，也唯有真前台窗的属主 PID 才对。"""
    front_app = SystemFront().current()
    if front_app is None or front_app.pid == os.getpid():
        raise OperatorError("现在没有别的前台应用可操作", code="no_frontmost")
    pid = front_app.pid
    candidates = []
    for info in target_module._window_infos():
        if int(info.get("kCGWindowOwnerPID", -1)) != pid or int(info.get("kCGWindowLayer", -1)) != 0:
            continue
        bounds = target_module._bounds(info)
        if bounds is None:
            continue
        candidates.append(target_module.WindowTarget(
            pid=pid,
            bundle_id=target_module._bundle_id_of(pid),
            app_name=str(info.get("kCGWindowOwnerName", "")),
            window_id=int(info.get("kCGWindowNumber", -1)),
            title=str(info.get("kCGWindowName", "")),
            bounds=bounds,
            scale=target_module._screen_scale(bounds),
            on_screen=bool(info.get("kCGWindowIsOnscreen")),
        ))
    if not candidates:
        raise OperatorError("前台应用没有可见窗口", code="no_window")
    pool = [c for c in candidates if c.on_screen] or candidates
    pool.sort(key=lambda c: (c.bounds[2] - c.bounds[0]) * (c.bounds[3] - c.bounds[1]), reverse=True)
    return pool


def resolve_frontmost() -> target_module.WindowTarget:
    """找到前台应用的主窗口（面积最大的在屏窗口），跳过我们自己。"""
    return resolve_frontmost_candidates()[0]


def _frontmost_alternates(first: target_module.WindowTarget) -> list[target_module.WindowTarget]:
    """Scene 缺省的换窗候选：前台应用的其余窗口（first 只用来对 pid）。"""
    return resolve_frontmost_candidates()


def _blank(frame) -> bool:
    """整窗亮度几乎无波动 ≈ 一扇没画内容的幽灵窗。抽稀采样，成本可忽略。"""
    import numpy as np

    arr = np.asarray(frame.pixels())
    if arr.ndim != 3:
        return False
    sampled = arr[::16, ::16, :3]
    return sampled.size > 0 and float(sampled.std()) < 1.0


def parse_point(spec: str) -> tuple[int, int]:
    """"123·45" / "123,45" / "123，45" → (123, 45)；别的写法报错。"""
    m = re.fullmatch(r"\s*(\d{1,3})\s*[·.,，]\s*(\d{1,3})\s*", str(spec))
    if m is None:
        raise OperatorError(f"坐标写法不认识：{spec}（要 x·y，0–400 的整数，例如 120·176）", code="bad_params")
    x, y = int(m.group(1)), int(m.group(2))
    if x > N or y > N:
        raise OperatorError(f"坐标超出 0–{N}：{spec}", code="bad_params")
    return x, y


def parse_spec(spec: str) -> tuple[str, str]:
    """e12 → ("element", "e12")；62·88 → ("point", "62·88")。"""
    text = str(spec).strip()
    if re.fullmatch(r"e\d+", text):
        return "element", text
    x, y = parse_point(text)
    return "point", f"{x}·{y}"


def sig_similar(a: str, b: str, *, tolerance: float = 12.0) -> bool:
    """两枚 8x8 灰度指纹像不像：逐格差的平均值 ≤ tolerance 算像。空指纹不算像。"""
    if not a or not b:
        return False
    try:
        va, vb = json.loads(a), json.loads(b)
    except ValueError:
        return False
    if len(va) != len(vb) or not va:
        return False
    return sum(abs(x - y) for x, y in zip(va, vb)) / len(va) <= tolerance


def extract_elements(frame) -> list[Element]:
    """一帧 → 元素清单（OCR 行 + blob 块，头像碎块按周边波动滤掉，阅读序编号）。"""
    els: list[Element] = []
    try:
        els.extend(ocr_elements(frame, OCRProvider().recognize(frame, frame.target.bounds)))
    except Exception:
        pass  # OCR 挂了就只剩块，场景包照出（诚实比全或无好）
    blobs = blob_elements(frame)
    els = [e for e in els if e.source != "blob"] + drop_photo_fragments(frame, blobs)
    return merge(els)


def cursor_fraction(bounds) -> tuple[float, float] | None:
    """当前光标在窗口里的比例位置；在窗外返回 None。"""
    try:
        import Quartz

        loc = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
    except Exception:
        return None
    wl, wt, wr, wb = (float(v) for v in bounds)
    ww, wh = wr - wl, wb - wt
    fx = (float(loc.x) - wl) / ww
    fy = (float(loc.y) - wt) / wh
    return (fx, fy) if 0 <= fx <= 1 and 0 <= fy <= 1 else None


@dataclass
class _Last:
    """上一次 scene 的现场：点击/打字都以它为参照。"""

    pid: int
    window_id: int
    bounds: tuple[float, float, float, float]
    by_id: dict[str, Element]


class Scene:
    """对前台应用出场景包 + 原子操作。依赖全部可注入，测试不用碰真机。"""

    def __init__(
        self,
        out_dir: Path,
        *,
        resolver=resolve_frontmost,
        alternates=_frontmost_alternates,
        capture=None,
        extractor=extract_elements,
        poster=None,
        drag=None,
        activator=None,
        scroller=None,
        keys=None,
        cursor=cursor_fraction,
    ) -> None:
        self._out = Path(out_dir)
        self._resolver = resolver
        self._alternates = alternates  # first → 同应用其余候选窗（幽灵窗换窗用）；可注入
        self._capture = capture  # target → frame；缺省走截图常驻/助手那套
        self._extract = extractor
        self._poster = poster  # point → 真点击；缺省走编译小助手
        self._drag = drag if drag is not None else post_drag  # (start, end) → 按住拖动
        self._activator = activator  # app → 切前台后返回实际前台名；缺省走 osascript
        self._scroller = scroller  # (point, clicks) → 滚轮
        self._keys = keys if keys is not None else SystemKeys()
        self._cursor = cursor
        self._last: _Last | None = None
        self._seq = 0

    # ---- 看 -----------------------------------------------------------------

    def enter(self, app: str) -> dict:
        """进入「看图操作」模式：把目标应用切到前台，拍第一张打标场景包。

        之后的 screen_* 动作都钉在这扇窗上；模型每轮经引擎跟随源自动收到
        最新打标包（看图报坐标），不用逐次 scene。切不过去时报错不动手。"""
        front = self._activate(app)
        out = self.take()
        return {"ok": True, "entered": app, "front": front, "pack": out["pack"], "count": out["count"]}

    def _activate(self, app: str) -> str:
        """把 app 切到前台：bundle id（含点）走 id 激活，否则按进程名/本地化名试。

        激活方式可注入（self._activator），但「切完必须核实前台」永远执行——
        切完不是目标应用（被抢前台/没切成）就地报错，不带病进入看图模式。

        核实认两个名字：请求名，和激活时系统回的实际进程名（2026-12-10 实弹教训：
        微信进程在 System Events 里叫 "WeChat" 不叫 "微信"，只认请求名永远过不了；
        System Events 进程类也没有 localized name 这个属性，中文名挂在 displayed name
        上，写错属性名 osascript 直接语法错退出，激活根本没发生——所以返回码和
        stderr 不能吞）。"""
        proc_name = ""
        if self._activator is not None:
            self._activator(app)
        else:
            import subprocess

            if "." in app:
                script = f'tell application id "{app}" to activate'
            else:
                script = (f'tell application "System Events"\n'
                          f'set p to (first application process whose (name is "{app}" or displayed name is "{app}"))\n'
                          f'set frontmost of p to true\n'
                          f'return name of p\n'
                          f'end tell')
            run = subprocess.run(["osascript", "-e", script], capture_output=True, timeout=10)
            if run.returncode != 0:
                stderr = run.stderr.decode("utf-8", "replace").strip()
                logger.warning("activate %s osascript 失败 rc=%s stderr=%s", app, run.returncode, stderr)
            else:
                proc_name = run.stdout.decode("utf-8", "replace").strip()
        time.sleep(1.2)  # 切换落定
        front = self._resolver().app_name
        for name in filter(None, (app, proc_name)):
            if name.lower() in front.lower() or front.lower() in name.lower():
                return front
        raise OperatorError(f"没切到 {app}：现在前台是 {front}", code="app_changed")

    def take(self) -> dict:
        """拍一帧前台窗口 → 场景包 + 清单。

        图与清单严格一比一（2026-12-10 用户定案）：图上打编号角标的文字元素就是
        清单的全部内容，icon 无字不标、不进清单。清单文字一律明文——包图本身就是
        明文，再打码只是恶心模型；掩码纪律保留在 wechat_* 专用工具上。"""
        target = self._resolver()
        frame = self._grab(target)
        if _blank(frame):
            # 最大那扇可能是没画内容的幽灵窗（网易云实测：恒黑假窗 1337x1032 比真窗 1057x752 还大）
            for alt in self._alternates(target):
                if alt.pid != target.pid or alt.window_id == target.window_id:
                    continue
                alt_frame = self._grab(alt)
                if not _blank(alt_frame):
                    target, frame = alt, alt_frame
                    break
        elements = self._extract(frame)
        mouse = self._cursor(target.bounds)
        self._seq += 1
        pack = render_pack(frame, elements, mouse_frac=mouse, out_dir=self._out, stem=f"scene-{self._seq:03d}")
        self._last = _Last(pid=target.pid, window_id=target.window_id, bounds=tuple(float(v) for v in target.bounds),
                           by_id={el.id: el for el in elements})
        inv = inventory(frame, elements, mouse_frac=mouse)
        self._mark_latest_pack(pack, target.app_name, inv["elements"])
        self._prune_packs()
        return {"app": target.app_name, "window": inv["window"], "pack": str(pack), "mouse": inv.get("mouse"),
                "count": len(inv["elements"]), "elements": inv["elements"]}

    def _mark_latest_pack(self, pack: Path, app_name: str, elements: list[dict] | None = None) -> None:
        """落「最新打标场景包」指针（json）：引擎的 deskop 跟随源按它取图。

        每轮工具调用引擎贴一张当前画面给模型——普通跟随源贴裸屏幕帧，
        我们贴打过标的包（0–400 标尺）+ 对照清单（12-10 定案：跟随帧顺带拼
        清单，模型看一轮就齐，不用再单独 scene）。写失败不影响本拍。"""
        try:
            (self._out / "current-pack.json").write_text(json.dumps(
                {"pack": str(pack), "app": app_name, "elements": elements or [], "ts": time.time()},
                ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass

    PACK_KEEP = 3
    """场景包落盘只留最新几张。跟随路每轮都重拍一张（一张 ~0.7MB），不清理就是
    每分钟涨几十 MB 的磁盘（12-10 同事机 80GB 事故排查项之一）。指针指向的那张
    永远留；更早的没人读。"""

    def _prune_packs(self) -> None:
        try:
            packs = sorted(self._out.glob("scene-*-pack.png"), key=lambda p: p.stat().st_mtime)
            for old in packs[: -self.PACK_KEEP]:
                old.unlink(missing_ok=True)
        except OSError:
            pass

    # ---- 动 -----------------------------------------------------------------

    def click(self, spec: str) -> dict:
        kind, value = parse_spec(spec)
        target, last = self._require_same_app()
        if kind == "point":
            x, y = parse_point(value)
            point, coord = self._to_global(target, x, y)
            el_info = None
        else:
            el = last.by_id.get(value)
            if el is None:
                raise OperatorError(f"清单里没有 {value}，先重新 scene", code="bad_params")
            el = self._revalidate(target, el)
            point = ((el.box[0] + el.box[2]) / 2, (el.box[1] + el.box[3]) / 2)
            el_info = {"id": el.id, "text": el.text, "coord": None}
            coord = self._to_coord(point, target.bounds)
        self._guard(target, point)
        self._post(point)
        return {"ok": True, "app": target.app_name, "clicked": list(coord), "element": el_info}

    def type_text(self, text: str) -> dict:
        target, _ = self._require_same_app()
        self._keys.post_text(target.pid, text)
        return {"ok": True, "app": target.app_name, "typed": len(text)}

    def press(self, spec: str) -> dict:
        target, _ = self._require_same_app()
        # "cmd+a" 这类组合键拆开投：post 只吃单键名 + 修饰键名，标志位它自己算
        parts = [part for part in spec.lower().split("+") if part]
        if not parts:
            raise Unsupported("按键不能为空")
        self._keys.post(target.pid, parts[-1], tuple(parts[:-1]))
        return {"ok": True, "app": target.app_name, "key": spec}

    def scroll(self, clicks: int, at: str | None = None) -> dict:
        target, _ = self._require_same_app()
        if at:
            x, y = parse_point(at)
            point, _ = self._to_global(target, x, y)
        else:
            wl, wt, wr, wb = target.bounds
            point = ((wl + wr) / 2, (wt + wb) / 2)
        if self._scroller is not None:
            self._scroller(point, clicks)
        else:
            post_scroll(point, clicks)
        return {"ok": True, "app": target.app_name, "scrolled": clicks}

    def drag(self, fr: str, to: str) -> dict:
        """按住从 fr 拖到 to：两端都按 click 的规矩填（e编号 / x·y），先各自定位守卫再拖。"""
        target, last = self._require_same_app()
        p1 = self._resolve_point(target, last, fr)
        p2 = self._resolve_point(target, last, to)
        self._guard(target, p1)
        self._guard(target, p2)
        self._drag(p1, p2)
        return {"ok": True, "app": target.app_name,
                "dragged": [self._to_coord(p1, target.bounds), self._to_coord(p2, target.bounds)]}

    def _resolve_point(self, target, last, spec: str):
        kind, value = parse_spec(spec)
        if kind == "point":
            x, y = parse_point(value)
            return self._to_global(target, x, y)[0]
        el = last.by_id.get(value)
        if el is None:
            raise OperatorError(f"清单里没有 {value}，先重新 scene", code="bad_params")
        el = self._revalidate(target, el)
        return ((el.box[0] + el.box[2]) / 2, (el.box[1] + el.box[3]) / 2)

    # ---- 内部 ----------------------------------------------------------------

    def _grab(self, target):
        if self._capture is not None:
            return self._capture(target)
        frames = getattr(self, "_frames", None)
        if frames is None:
            frames = self._frames = FrameSource(capture="auto")
        return frames.capture(target, force=True, max_age_ms=0)

    def _require_same_app(self):
        target = self._resolver()
        if self._last is None:
            raise OperatorError("还没有场景：先 scene 看一眼再动手", code="no_scene")
        if target.pid != self._last.pid:
            raise OperatorError("前台应用不是刚才 scene 时的那个：重新 scene 再动手", code="app_changed")
        if target.window_id != self._last.window_id:
            # scene 当时的参照系是它实际选中的那扇窗（幽灵窗换窗后的真窗，网易云实测
            # 解析器永远先给更大的恒黑假窗）。操作和回读都得钉在那扇上，坐标才对得上。
            for cand in self._alternates(target):
                if cand.pid == target.pid and cand.window_id == self._last.window_id:
                    return cand, self._last
            raise OperatorError("scene 时那扇窗不在了：重新 scene 再动手", code="app_changed")
        return target, self._last

    def _to_global(self, target, x: int, y: int):
        wl, wt, wr, wb = (float(v) for v in target.bounds)
        ww, wh = wr - wl, wb - wt
        gx, gy = wl + x / N * ww, wt + y / N * wh
        if not (wl <= gx <= wr and wt <= gy <= wb):
            raise OperatorError(f"坐标 ({x},{y}) 落在窗口外", code="bad_params")
        return (gx, gy), [x, y]

    def _to_coord(self, point, bounds) -> list[int]:
        wl, wt, wr, wb = (float(v) for v in bounds)
        return [round((point[0] - wl) / (wr - wl) * N), round((point[1] - wt) / (wb - wt) * N)]

    def _revalidate(self, target, el: Element) -> Element:
        """点之前重验：新帧同位置还得是当初那一片（指纹像），元素还在原位。"""
        frame = self._grab(target)
        fresh = {e.id: e for e in self._extract(frame)}
        cand = fresh.get(el.id)
        if cand is not None and self._alike(el, cand):
            return cand
        # 编号会漂（OCR 分行变化），按位置+指纹兜一遍
        for e in fresh.values():
            if self._alike(el, e):
                return e
        raise OperatorError(f"界面变了：{el.id} 原来的样子不在那个位置了，重新 scene 再点", code="scene_changed")

    def _alike(self, el: Element, cand: Element) -> bool:
        """同位且像：中心相距 ≤10pt；两枚指纹都有就比指纹，有一边没指纹（框太小）靠同编号。"""
        cx, cy = (el.box[0] + el.box[2]) / 2, (el.box[1] + el.box[3]) / 2
        fcx, fcy = (cand.box[0] + cand.box[2]) / 2, (cand.box[1] + cand.box[3]) / 2
        if abs(fcx - cx) > 10 or abs(fcy - cy) > 10:
            return False
        if el.sig and cand.sig:
            return sig_similar(el.sig, cand.sig)
        return cand.id == el.id

    def _guard(self, target, point) -> None:
        wl, wt, wr, wb = (float(v) for v in target.bounds)
        if not (wl <= point[0] <= wr and wt <= point[1] <= wb):
            raise OperatorError("点击点在窗口外，不点", code="bad_params")

    def _post(self, point) -> None:
        if self._poster is not None:
            self._poster(point)
        else:
            post_click(point)
