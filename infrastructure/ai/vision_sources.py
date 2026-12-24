"""视觉跟随取帧源（2026-12-24 自 interfaces/tools/vision_follow_sources.py 迁入）。

为什么搬家（小满 2026-12-24 实测破的案）：源函数原先住在工具面、靠 TOOL_MODULES
导入时注册——**只有 agent worker 装载工具模块，网关进程从没装载**，网关侧的
PUT 端点/任何 infrastructure 消费者看到的注册表永远是空的，带 source 写必报
「没有 desktop 这个视觉源（可用：（无已注册源）」。取帧源是感知能力不是工具
面壳，住 infrastructure 才对：vision_inline 首次消费时惰性自举本模块，任何
进程（网关/worker/探针）都自动满表。

  - desktop 源：desktopctl 模块 CLI 截屏（subprocess，引擎不 import 模块代码；
    模块路径以 local.yaml mcp.servers.desktopctl.command 为准，仓库路径兜底）。
    它另带一个滚动本事（2026-12-24）：多帧模式下由 desktopctl 的 ring 小进程
    一直拍，这里只取现成的最近 N 帧——见下方「desktop 源的滚动本事」。
  - deskop 源：desktop-operator 打标场景包（帧必须当场重拍，2026-12-10 实弹
    教训；服务不在就退回上一张，过期不供帧）。

跟随帧压缩（2026-11-18 token 暴量实案）：跟随是"看一眼屏幕"不是取证，
1024 宽 JPEG 55 ≈ 45KB，屏幕语义仍可辨。
"""
from __future__ import annotations

import json
import logging
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from infrastructure.ai.vision_inline import register_follow_source
from infrastructure.config import get_app_instance_id

logger = logging.getLogger(__name__)

_FOLLOW_FRAME_MAX_WIDTH = 1024
_FOLLOW_FRAME_JPEG_QUALITY = 55
_FOLLOW_FRAME_KEEP = 8   # follow_*.{png,jpg} 只留最近 N 张——每轮 LLM call 落一张，不清就吃满盘


def _screenshot_dir() -> Path:
    """跟随帧落盘目录：apps/<iid>/data/computer/；无实例上下文退 /tmp。"""
    iid = get_app_instance_id() or ""
    if not iid:
        return Path("/tmp/digital-life-computer")
    from infrastructure.config import get_project_root

    return Path(get_project_root()) / "apps" / iid / "data" / "computer"


def _desktopctl_ctl() -> Path | None:
    """desktopctl 启动器路径：local.yaml mcp.servers 条目为准，仓库路径兜底。"""
    try:
        import yaml

        from infrastructure.config import get_system_config_path

        p = get_system_config_path()
        cmd = str((((yaml.safe_load(p.read_text(encoding="utf-8")) or {})
                    .get("mcp") or {}).get("servers") or {}).get("desktopctl", {}).get("command") or "")
        if cmd and Path(cmd).is_file():
            return Path(cmd)
    except Exception:
        pass
    try:
        from infrastructure.config import get_project_root

        cand = Path(get_project_root()) / "modules" / "desktopctl" / "ctl"
        if cand.is_file():
            return cand
    except Exception:
        pass
    return None


def _compress_follow_frame(png: Path) -> Path:
    """跟随帧降采样+JPEG 压缩；任何失败回原 PNG（压缩是增强不是门槛）。"""
    try:
        from PIL import Image

        jpg = png.with_suffix(".jpg")
        with Image.open(png) as im:
            img = im.convert("RGB")
            if img.width > _FOLLOW_FRAME_MAX_WIDTH:
                h = max(1, round(img.height * _FOLLOW_FRAME_MAX_WIDTH / img.width))
                img = img.resize((_FOLLOW_FRAME_MAX_WIDTH, h))
            img.save(str(jpg), format="JPEG", quality=_FOLLOW_FRAME_JPEG_QUALITY)
        png.unlink(missing_ok=True)
        _prune_follow_frames(png.parent)
        return jpg
    except Exception:
        logger.debug("follow frame compress failed", exc_info=True)
        return png


def _prune_follow_frames(d: Path) -> None:
    """只留最近 _FOLLOW_FRAME_KEEP 张。

    排序按文件名末段毫秒时间戳解析，解析不出退 mtime——名字序≠时间序：
    follow_<ts>.jpg 与 follow_deskop_<ts>.jpg 混在一个目录时，'1'<'d' 把
    刚写出的 desktop 帧排到最前，按名字排序它会永远被当「最老」删掉
    （2026-12-24 真机实锤：desktop 帧一落盘就被误删，跟随预取永远空手）。"""
    def _rank(p: Path) -> float:
        tail = p.stem.rpartition("_")[2]
        try:
            return float(tail)
        except ValueError:
            try:
                return p.stat().st_mtime
            except OSError:
                return 0.0

    try:
        frames = list(d.glob("follow_*.png")) + list(d.glob("follow_*.jpg"))
        frames.sort(key=_rank)
        for old in frames[:-_FOLLOW_FRAME_KEEP]:
            old.unlink(missing_ok=True)
    except Exception:
        logger.debug("follow frame prune failed", exc_info=True)


def _desktop_follow_frame(instance_id: str) -> dict[str, Any] | None:
    """desktop 源：desktopctl CLI 抓主屏一帧落盘（只服务跟随注入，不进附件账）。

    subprocess 失败/超时 → None（跟随链自然降级，不破请求）。"""
    ctl = _desktopctl_ctl()
    if ctl is None:
        logger.debug("desktopctl ctl not found; desktop follow frame skipped")
        return None
    out = _screenshot_dir() / f"follow_{int(time.time() * 1000)}.png"
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        from infrastructure.platform_compat import hidden_console_kwargs

        r = subprocess.run([str(ctl), "screenshot"], capture_output=True,
                           text=True, timeout=15.0, **hidden_console_kwargs())
        info = json.loads((r.stdout or "").strip() or "{}")
        src = str(info.get("image_path") or "")
        if r.returncode != 0 or not src or not Path(src).is_file():
            logger.debug("desktopctl screenshot failed rc=%s out=%s",
                         r.returncode, (r.stderr or "")[:120])
            return None
        shutil.copyfile(src, out)
    except Exception:
        logger.debug("desktop follow frame failed", exc_info=True)
        return None
    final = _compress_follow_frame(out)
    return {"path": str(final), "name": final.name, "kind": "image"}


# ── desktop 源的滚动本事（2026-12-24 zhp「视频帧…当它启动的时候就滚动」）──────
# 多帧等不起现拍（一次 0.8~1.7 秒）：desktopctl 的 ring 小进程一直在拍——那是
# 模块自己的事，本仓库不 import 模块代码，只经命令行问它三句话：取最近 N 帧
# （latest）、叫它开始拍（ensure）、叫它收工（stop）。
_RING_FRESH_S = 2.5             # 最新一帧比这还旧=没在滚，这一枪退回现拍
_RING_MAX_AGE_S = 120.0         # 再旧的帧不算「最近」，不进帧组
_RING_FIRST_FRAME_WAIT_S = 0.8  # 刚叫起来的采集进程出第一帧要几百毫秒；等不到就现拍
_RING_KEEP = 8                  # 采集进程盘上留几张（不小于最大的帧组）
_RING_BACKOFF_S = 300.0         # 起不来（没权限/平台不支持）之后这么久内不再白等
_ring_backoff_until = 0.0


def _ring_cli(ctl: Path, *args: str, timeout_s: float = 6.0) -> dict[str, Any] | None:
    """问 desktopctl ring 一句；答不出（超时/输出不是 JSON）= None。"""
    try:
        from infrastructure.platform_compat import hidden_console_kwargs

        r = subprocess.run([str(ctl), "ring", *args], capture_output=True, text=True,
                           timeout=timeout_s, **hidden_console_kwargs())
        return json.loads((r.stdout or "").strip() or "{}") or None
    except Exception:
        logger.debug("desktopctl ring %s failed", args[0] if args else "?", exc_info=True)
        return None


def _ring_args(fps: float) -> list[str]:
    return ["--fps", str(fps), "--width", str(_FOLLOW_FRAME_MAX_WIDTH),
            "--quality", str(_FOLLOW_FRAME_JPEG_QUALITY), "--keep", str(_RING_KEEP)]


def _ring_frames(count: int, info: dict[str, Any] | None) -> list[dict[str, Any]] | None:
    """把采集进程的答复整理成帧清单（旧→新）；没新帧 = None。"""
    if not isinstance(info, dict):
        return None
    out: list[dict[str, Any]] = []
    for f in info.get("frames") or []:
        if not isinstance(f, dict):
            continue
        try:
            age = float(f.get("age_s"))
        except (TypeError, ValueError):
            continue
        p = Path(str(f.get("path") or ""))
        if age > _RING_MAX_AGE_S or not p.is_file():
            continue
        out.append({"path": str(p), "name": p.name, "kind": "image", "age_s": age})
    if not out or out[-1]["age_s"] > _RING_FRESH_S:
        return None              # 最新一张都不新：采集没在滚
    return out[-max(1, count):]


def _instance_follow_source(instance_id: str) -> str:
    """实例当前跟随源（front/desktop/…）——ring 兜底叫起时按它选模式。"""
    try:
        from infrastructure.ai.vision_inline import _load_follow_cfg

        _, _, v = _load_follow_cfg(instance_id)
        return str((v or {}).get("follow_source") or "desktop")
    except Exception:
        return "desktop"


def _desktop_follow_frames(instance_id: str, count: int, *, fps: float) -> list[dict[str, Any]] | None:
    """取最近 count 帧（旧→新）。采集没在滚就叫一次、等它出第一帧；还拿不到= None
    （调用方退回现拍一张——多帧模式永远不比单图差）。"""
    global _ring_backoff_until
    ctl = _desktopctl_ctl()
    if ctl is None:
        return None
    ask = ("latest", "--n", str(count))
    info = _ring_cli(ctl, *ask)
    frames = _ring_frames(count, info)
    if frames:
        return frames
    if isinstance(info, dict) and info.get("alive"):
        return None              # 进程在拍却没出新帧（拍不出/屏没变过太久）：不瞎叫，交上层现拍
    if _ring_backoff_until > time.monotonic():
        return None              # 刚才已经确认起不来：别每轮都白等一遍
    ensure_args = (_front_ring_args if _instance_follow_source(instance_id) == "front"
                   else _ring_args)(fps)   # 兜底叫起也要按跟随源的模式（front=连拍窗口）
    started = _ring_cli(ctl, "ensure", *ensure_args)
    if not started or not started.get("ok"):
        _ring_backoff_until = time.monotonic() + _RING_BACKOFF_S
        return None
    deadline = time.monotonic() + _RING_FIRST_FRAME_WAIT_S
    while True:
        time.sleep(0.2)
        info = _ring_cli(ctl, *ask)
        frames = _ring_frames(count, info)
        if frames:
            return frames
        # 起来了却拍不出（没有屏幕录制权限/平台不支持）：答复里带原因，别再等
        if isinstance(info, dict) and info.get("error"):
            _ring_backoff_until = time.monotonic() + _RING_BACKOFF_S
            return None
        if time.monotonic() >= deadline:
            return None


def _desktop_ring_on(instance_id: str, fps: float) -> None:
    """跟随时叫采集进程开始一直拍（在拍就什么都不做）。"""
    global _ring_backoff_until
    ctl = _desktopctl_ctl()
    if ctl is None:
        return
    out = _ring_cli(ctl, "ensure", *_ring_args(fps))
    # 人刚亲手开了：把之前「起不来」的记号清掉，给它一次重新起的机会；这次还起
    # 不来就再记上一阵，免得每一轮都白等
    _ring_backoff_until = (0.0 if out and out.get("ok")
                           else time.monotonic() + _RING_BACKOFF_S)


def _desktop_ring_off(instance_id: str) -> None:
    """跟随关了：叫采集进程收工（盘上的帧它自己清）。"""
    ctl = _desktopctl_ctl()
    if ctl is not None:
        _ring_cli(ctl, "stop")


# ── deskop 源（2026-12-10 zhp「看图操作模式」）────────────────────────────
# Mac 电脑操作模块（deskop）打过标的场景包：0–200 坐标标尺画在图边缘，
# 模型按图报坐标 → screen_click 等原子工具执行。模块每次 scene 落包并更新
# current-pack.json 指针；这里只读指针取最新一张，压缩规格与 desktop 同。
# 指针过期/读不到返回 None（跟随链自然降级，不破请求）。
_DESKOP_PACK_MARKER = Path.home() / "Library" / "Application Support" / "desktop-operator" / "scene" / "current-pack.json"
_DESKOP_PACK_FRESH_S = 1800.0


def _deskop_follow_frame(instance_id: str) -> dict[str, Any] | None:
    # 帧必须当场重拍（2026-12-10 实弹教训：守卫按实时窗口重验，模型拿旧包点编号
    # → scene_changed 死循环；服务重启内存场景清零 → no_scene 死局）。调模块
    # scene 服务刷新包与清单，帧/清单/守卫三方从此同一时刻；失败才退回上一张。
    try:
        from desktop_operator.config import Config
        from desktop_operator.service import ipc, launch
        from desktop_operator.service.operator import AGENT

        cfg = Config().load()
        if launch.ensure_running(cfg):
            ipc.call(cfg.socket_path, "scene", {}, caller=AGENT, timeout_s=30.0)
    except Exception:
        logger.warning("deskop 跟随帧重拍失败，退回上一张场景包", exc_info=True)
    try:
        marker = json.loads(_DESKOP_PACK_MARKER.read_text(encoding="utf-8"))
    except Exception:
        return None
    if time.time() - float(marker.get("ts") or 0) > _DESKOP_PACK_FRESH_S:
        return None
    src = Path(str(marker.get("pack") or ""))
    if not src.is_file():
        return None
    work = _screenshot_dir() / f"follow_deskop_{int(time.time() * 1000)}.png"
    try:
        shutil.copyfile(src, work)
    except OSError:
        return None
    final = _compress_follow_frame(work)
    name = f"{marker.get('app') or '目标应用'}·打标场景包"
    # 对照清单随帧拼接（2026-12-10 zhp：不许为拿清单再单独调 scene）——
    # 清单与图上角标一比一，模块 scene 时写进指针；上限 2000 字防长清单撑帧。
    note = ""
    els = marker.get("elements") or []
    if els:
        lines = [f"{e.get('id')} {e.get('text') or ''}".strip() for e in els]
        note = "对照清单（与图上编号角标一比一，文字以图为准）：\n" + "\n".join(lines)
        if len(note) > 2000:
            note = note[:2000] + "\n…（清单过长已截断，看图为准）"
    return {"path": str(final), "name": name, "kind": "image", "note": note}


def _front_follow_frame(instance_id: str) -> dict[str, Any] | None:
    """front 源：跟前台应用的主窗口（2026-12-24 zhp「调整视觉跟随对应的一个窗口」）。

    先问 desktopctl front 解析前台窗号，再 --window 截——跟定位层画幅自动收窄
    同一逻辑：模型在操作哪个 app，跟随近景就是哪个 app 的窗口（整桌远景里
    窗口文字读不了，那是 desktop 源的职责）。解析不到前台（无在屏窗）→ None
    降级，跟随链自然退这轮不带帧。滚动多帧走同一 ring（--source front 连拍
    前台窗口），取帧与 desktop 源共用 _desktop_follow_frames（ring latest
    不分模式）。"""
    ctl = _desktopctl_ctl()
    if ctl is None:
        return None
    wid = 0
    try:
        from infrastructure.platform_compat import hidden_console_kwargs

        r = subprocess.run([str(ctl), "front"], capture_output=True, text=True,
                           timeout=8.0, **hidden_console_kwargs())
        info = json.loads((r.stdout or "").strip() or "{}")
        wid = int(info.get("window_id") or 0)
        if r.returncode != 0:
            wid = 0
    except Exception:
        logger.debug("front window resolve failed", exc_info=True)
        return None
    if not wid:
        return None
    out = _screenshot_dir() / f"follow_{int(time.time() * 1000)}.png"
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        from infrastructure.platform_compat import hidden_console_kwargs

        r = subprocess.run([str(ctl), "screenshot", "--window", str(wid)],
                           capture_output=True, text=True, timeout=15.0,
                           **hidden_console_kwargs())
        info = json.loads((r.stdout or "").strip() or "{}")
        src = str(info.get("image_path") or "")
        if r.returncode != 0 or not src or not Path(src).is_file():
            logger.debug("front follow frame failed rc=%s", r.returncode)
            return None
        shutil.copyfile(src, out)
    except Exception:
        logger.debug("front follow frame failed", exc_info=True)
        return None
    final = _compress_follow_frame(out)
    return {"path": str(final), "name": final.name, "kind": "image"}


register_follow_source("desktop", _desktop_follow_frame,
                       rolling=_desktop_follow_frames,
                       roll_on=_desktop_ring_on, roll_off=_desktop_ring_off)
def _front_ring_args(fps: float) -> list[str]:
    return [*_ring_args(fps), "--source", "front"]


def _front_ring_on(instance_id: str, fps: float) -> None:
    """front 源开滚动：叫 ring 以 front 模式一直拍（模式变了它自己收工重起）。"""
    global _ring_backoff_until
    ctl = _desktopctl_ctl()
    if ctl is None:
        return
    out = _ring_cli(ctl, "ensure", *_front_ring_args(fps))
    _ring_backoff_until = (0.0 if out and out.get("ok")
                           else time.monotonic() + _RING_BACKOFF_S)


register_follow_source("front", _front_follow_frame,
                       rolling=_desktop_follow_frames,
                       roll_on=_front_ring_on, roll_off=_desktop_ring_off)
register_follow_source("deskop", _deskop_follow_frame)
