"""视觉跟随取帧源（2026-12-24 自 interfaces/tools/vision_follow_sources.py 迁入）。

为什么搬家（小满 2026-12-24 实测破的案）：源函数原先住在工具面、靠 TOOL_MODULES
导入时注册——**只有 agent worker 装载工具模块，网关进程从没装载**，网关侧的
PUT 端点/任何 infrastructure 消费者看到的注册表永远是空的，带 source 写必报
「没有 desktop 这个视觉源（可用：（无已注册源）」。取帧源是感知能力不是工具
面壳，住 infrastructure 才对：vision_inline 首次消费时惰性自举本模块，任何
进程（网关/worker/探针）都自动满表。

  - desktop 源：desktopctl 模块 CLI 截屏（subprocess，引擎不 import 模块代码；
    模块路径以 local.yaml mcp.servers.desktopctl.command 为准，仓库路径兜底）。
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


register_follow_source("desktop", _desktop_follow_frame)
register_follow_source("deskop", _deskop_follow_frame)
