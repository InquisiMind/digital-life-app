"""电脑控制工具面（zhp 2026-11-10 立项"控制这台电脑"）。

定位：**系统能力的工具面**——基座注册（TOOL_MODULES），实例经场景工具集
（domain/lifecycle/wake.py 的 "computer"）启用；与 sense_image/voice 工具族
同构。7 个工具对齐业界 computer-use 标准动作集（Anthropic computer-use /
ZCode 动作集），驱动见 infrastructure/computer/driver.py。

安全（005 spec guard 体系，宁严勿松）：
  - 只读观察（screenshot / list_windows）→ L0（registry 咽喉放行）
  - 改变系统状态（click / type / key / scroll / activate_window）→ L2 执行级
    （ask/strict 档弹授权卡，loose 档自动）——能操作电脑=高危，与 terminal 同级。

截图回给视觉模型：沿用既有 sense 管线（sense_image 附件体系）——截屏落盘
实例数据目录 + 自动 register_attachment，模型拿 attachment_id 调 sense_image
查看（vision_inline 直传架构挂在 agent 咽喉的事件附件上，工具层返回路径
即已对齐该管线的数据形状：{path, mime}）。

坐标契约（写进每个动作工具的 schema）：坐标以最近一次 computer_screenshot
返回的 width/height 为界（0<=x<width, 0<=y<height）——截图已归一到逻辑
分辨率，截图像素坐标可直接投放。
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
from pathlib import Path
from typing import Any, Dict

from infrastructure.ai.vision_inline import register_follow_source
from infrastructure.computer.driver import ComputerActionError, get_driver
from infrastructure.config import get_app_instance_id
from interfaces.tools import registry

logger = logging.getLogger(__name__)

# 截图落盘目录（实例数据目录下 computer/ 子目录；与 perception 媒体平行）
_SCREENSHOT_DIRNAME = "computer"


def _computer_available() -> bool:
    """工具集可用性：mac 平台 + 驱动依赖（Quartz/mss）import 得动。"""
    import sys

    if sys.platform != "darwin":
        return False
    try:
        import mss  # type: ignore  # noqa: F401
        import Quartz  # type: ignore  # noqa: F401

        return True
    except Exception:
        return False


# ── 视觉跟随源（2026-11-14 zhp：源与模式解耦）────────────────────────────
# desktop 是第一实现；摄像头等新源照此 register_follow_source 一行接入，
# 模式/判定/注入链（vision_inline）零改动。infrastructure 不 import 本层——
# 依赖方向=这里向消费侧注册表供给取帧函数。


# 跟随帧压缩（2026-11-18 token 暴量实案）：跟随是"看一眼屏幕"不是取证，
# 1710×1107 PNG 863KB（base64 1.15MB）每轮注入把单 call 烧到 40 万+ token。
# 1280 宽 JPEG 70 ≈ 100KB（token 降 ~8 倍），"看见什么"语义无损。
# 2026-12-01 再收紧：感知会话 46 call 每轮贴帧（cap 被新事件重置，另修），
# 100KB×46 ≈ 650 万字符纯图。1024/55 ≈ 45KB，屏幕语义仍可辨。
_FOLLOW_FRAME_MAX_WIDTH = 1024
_FOLLOW_FRAME_JPEG_QUALITY = 55
_FOLLOW_FRAME_KEEP = 8   # follow_*.{png,jpg} 只留最近 N 张——每轮 LLM call 落一张，不清就吃满盘


def _desktop_follow_frame(instance_id: str) -> Dict[str, Any] | None:
    """desktop 源：抓主屏一帧落盘（只服务跟随注入，不登记附件不进账）。"""
    driver = get_driver()
    out = _screenshot_dir() / f"follow_{int(time.time() * 1000)}.png"
    info = driver.screenshot(out, window_id=None, monitor=1)
    final = _compress_follow_frame(Path(info["path"]))
    return {"path": str(final), "name": final.name, "kind": "image"}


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
    """时间戳命名 → 名字序即时间序，只留最近 _FOLLOW_FRAME_KEEP 张。"""
    try:
        frames = sorted(d.glob("follow_*.png")) + sorted(d.glob("follow_*.jpg"))
        for old in frames[:-_FOLLOW_FRAME_KEEP]:
            old.unlink(missing_ok=True)
    except Exception:
        logger.debug("follow frame prune failed", exc_info=True)


register_follow_source("desktop", _desktop_follow_frame)


# ── deskop 源（2026-12-10 zhp「看图操作模式」）────────────────────────────
# Mac 电脑操作模块（deskop）打过标的场景包：0–200 坐标标尺画在图边缘，
# 模型按图报坐标 → screen_click 等原子工具执行。模块每次 scene 落包并更新
# current-pack.json 指针；这里只读指针取最新一张，压缩规格与 desktop 同。
# 指针过期/读不到返回 None（跟随链自然降级，不破请求）。
_DESKOP_PACK_MARKER = Path.home() / "Library" / "Application Support" / "desktop-operator" / "scene" / "current-pack.json"
_DESKOP_PACK_FRESH_S = 1800.0


def _deskop_follow_frame(instance_id: str) -> Dict[str, Any] | None:
    import shutil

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


register_follow_source("deskop", _deskop_follow_frame)


def _handle_set_vision_follow(args: Dict[str, Any], **kwargs) -> str:
    """set_vision_follow —— 开关视觉跟随模式（agent 自决入口；前端开关同写一口）。"""
    iid = get_app_instance_id() or ""
    if not iid:
        return json.dumps({"ok": False, "error": "缺实例上下文"}, ensure_ascii=False)
    enabled = bool(args.get("enabled"))
    source = str(args.get("source") or "").strip() or None
    from infrastructure.ai.vision_inline import set_follow_mode

    ok, msg = set_follow_mode(iid, enabled, source)
    return json.dumps({"ok": ok, "enabled": enabled, "hint": msg},
                      ensure_ascii=False)


def _screenshot_dir() -> Path:
    """截图落盘目录：apps/<iid>/data/computer/；无实例上下文退 /tmp。"""
    iid = get_app_instance_id() or ""
    if not iid:
        base = Path("/tmp/digital-life-computer")
    else:
        from infrastructure.config import get_project_root

        base = Path(get_project_root()) / "apps" / iid / "data" / _SCREENSHOT_DIRNAME
    base.mkdir(parents=True, exist_ok=True)
    return base


def _register_screenshot_attachment(iid: str, path: Path, data: bytes) -> str | None:
    """截图登记为附件（sense_image 可看）。失败不阻塞返回（附路径兜底）。"""
    try:
        from infrastructure.persistence.instance.attachments import (
            attachments_dir, ext_from_mime, register_attachment,
        )

        sha = hashlib.sha256(data).hexdigest()
        dest = attachments_dir(iid) / f"{sha[:16]}.png"
        if not dest.exists():
            dest.write_bytes(data)
        att = register_attachment(
            instance_id=iid, source="local", source_key=f"computer:{sha[:12]}",
            mime="image/png", local_path=str(dest), size_bytes=len(data), sha256=sha,
        )
        return att.attachment_id
    except Exception:
        logger.debug("register screenshot attachment failed", exc_info=True)
        return None


# ── 观察类（L0）───────────────────────────────────────────────────────────────


def _model_supports_inline_vision(iid: str) -> bool:
    """当前实例脑子是否具备视觉（实例 config model.name → vision_inline 判定）。

    判定读法与 vision_inline._inline_mode 同款（get_instance_config_path+yaml）。
    失败视为不支持（fail-safe：老路 sense_image 永远可用，直传路破一次请求都不行）。
    """
    try:
        import yaml

        from infrastructure.ai.vision_inline import should_inline
        from infrastructure.config import get_instance_config_path

        model = ""
        p = get_instance_config_path(iid)
        if p and Path(p).exists():
            cfg = yaml.safe_load(Path(p).read_text(encoding="utf-8")) or {}
            model = str((cfg.get("model") or {}).get("name") or "")
        return bool(should_inline(model, iid))
    except Exception:
        logger.warning("inline vision probe failed", exc_info=True)
        return False


def _emit_screen_frame(iid: str, info: Dict[str, Any], att_id: str | None,
                       args: Dict[str, Any]) -> bool:
    """截图帧以 screen_frame 事件直达模型上下文（2026-11-14 zhp 视觉直达）。

    emit → _wake_or_inject：会话进行中走 signal pool（下一 _chat 顶部注入，
    图以临时 user 消息贴在事件对之后）；无会话则正常唤醒。失败降级返回
    False（调用方回退老路 hint，宁绕路不吞帧）。"""
    try:
        from domain.lifecycle.events import emit_event, set_instance_context

        set_instance_context(iid)
        payload: Dict[str, Any] = {
            "source": f"computer_screenshot:{int(args.get('monitor') or 1)}",
            "summary": "",
            "media_path": info.get("path"),
            "attachments": [],
        }
        if att_id:
            payload["attachment_id"] = att_id
            payload["attachments"] = [{
                "path": info.get("path"), "name": Path(info["path"]).name,
                "kind": "image", "attachment_id": att_id,
            }]
        emit_event("screen_frame", payload, channel=f"instance:{iid}")
        return True
    except Exception:
        # warning 非 debug：降级老路是可观测事件（2026-11-14 实案：import 路径
        # 错误被 debug 吞掉，视觉直达静默失效一整个下午才被 agent 自己说破）
        logger.warning("screen_frame emit failed", exc_info=True)
        return False


def _handle_computer_screenshot(args: Dict[str, Any], **kwargs) -> str:
    """computer_screenshot —— 截主屏（或指定窗口）落 PNG。"""
    driver = get_driver()
    ts = int(time.time() * 1000)
    out = _screenshot_dir() / f"screen_{ts}.png"
    window_id = args.get("window_id")
    monitor_raw = args.get("monitor")
    # monitor=0 是合法值（全部拼接屏），不能写 `or 1`——显式 None 判断
    monitor = int(monitor_raw) if monitor_raw is not None else 1
    info = driver.screenshot(
        out,
        window_id=int(window_id) if window_id else None,
        monitor=monitor,
    )
    result: Dict[str, Any] = {"ok": True, **info}
    iid = get_app_instance_id() or ""
    att_id: str | None = None
    if iid:
        try:
            att_id = _register_screenshot_attachment(
                iid, Path(info["path"]), Path(info["path"]).read_bytes())
            if att_id:
                result["attachment_id"] = att_id
        except Exception as exc:
            logger.debug("attachment read failed: %s", exc)
    norm = f"截图已归一到逻辑分辨率（{info['width']}x{info['height']}，像素坐标==屏幕坐标）"
    # 双分支（2026-11-14 zhp 视觉直达）：脑子具备视觉 → 帧以 screen_frame 事件
    # 直达上下文（图在下一 _chat 的临时 user 消息里，一轮看图，不经 sense_image
    # 转述）；不具备 → 老路（attachment_id + sense_image hint）。
    if iid and att_id and _model_supports_inline_vision(iid) and _emit_screen_frame(
            iid, info, att_id, args):
        result["hint"] = (
            f"{norm}。画面已作为屏幕画面事件送达你面前——直接看刚出现的图片内容，"
            "按像素坐标调用 computer_click 等动作。")
    else:
        result["hint"] = (
            f"{norm}。用 sense_image(attachment_id) 看内容后，"
            "即可按坐标调用 computer_click 等动作。")
    return json.dumps(result, ensure_ascii=False)


def _handle_computer_list_windows(args: Dict[str, Any], **kwargs) -> str:
    """computer_list_windows —— 枚举当前窗口（id/pid/owner/title/bounds）。"""
    driver = get_driver()
    on_screen = bool(args.get("on_screen_only", True))
    windows = driver.list_windows(on_screen_only=on_screen)
    return json.dumps({
        "ok": True,
        "count": len(windows),
        "windows": windows,
        "hint": "window_id 可用于 computer_screenshot(window_id=...) 截该窗口，"
                "或 computer_activate_window 激活到前台。",
    }, ensure_ascii=False)


# ── 动作类（L2，guard 档位闸管）───────────────────────────────────────────────


def _handle_computer_activate_window(args: Dict[str, Any], **kwargs) -> str:
    """computer_activate_window —— 把指定窗口带到前台。"""
    wid = args.get("window_id")
    if not wid:
        return registry.tool_error("必须传 window_id（来自 computer_list_windows）")
    driver = get_driver()
    result = driver.activate_window(int(wid))
    return json.dumps({"ok": True, **result}, ensure_ascii=False)


def _handle_computer_click(args: Dict[str, Any], **kwargs) -> str:
    """computer_click —— 在截图像素坐标处点击（先看图再点）。"""
    driver = get_driver()
    result = driver.click(
        args.get("x"), args.get("y"),
        button=str(args.get("button") or "left"),
        click_count=int(args.get("click_count") or 1),
    )
    return json.dumps({"ok": True, **result}, ensure_ascii=False)


def _handle_computer_type(args: Dict[str, Any], **kwargs) -> str:
    """computer_type —— 向当前焦点投放文本（\n 按 Return 处理）。"""
    driver = get_driver()
    result = driver.type_text(str(args.get("text") or ""))
    return json.dumps({"ok": True, **result}, ensure_ascii=False)


def _handle_computer_key(args: Dict[str, Any], **kwargs) -> str:
    """computer_key —— 按键/组合键（"Return"、"cmd+c"；mac 复制粘贴用 cmd）。"""
    driver = get_driver()
    modifiers = args.get("modifiers")
    result = driver.press_key(
        str(args.get("key") or ""),
        modifiers=[str(m) for m in modifiers] if isinstance(modifiers, list) else None,
    )
    return json.dumps({"ok": True, **result}, ensure_ascii=False)


def _handle_computer_scroll(args: Dict[str, Any], **kwargs) -> str:
    """computer_scroll —— 在坐标处滚动（direction=up/down/left/right）。"""
    driver = get_driver()
    result = driver.scroll(
        args.get("x"), args.get("y"),
        direction=str(args.get("direction") or "down"),
        amount=int(args.get("amount") or 3),
    )
    return json.dumps({"ok": True, **result}, ensure_ascii=False)


def _safe(handler):
    """驱动层错误（权限缺失/参数越界）包装为结构化错误文案。

    ComputerActionError 的 message 自带人类能懂的授权指引/参数说明——
    原样回给模型，避免 dispatch 兜底的 "Tool execution failed:" 前缀把
    指引埋进异常文本里。
    """
    def wrapped(args: Dict[str, Any], **kwargs: Any) -> str:
        try:
            return handler(args, **kwargs)
        except ComputerActionError as exc:
            return registry.tool_error(str(exc))
    wrapped.__name__ = getattr(handler, "__name__", "computer_tool")
    wrapped.__doc__ = getattr(handler, "__doc__", "")
    return wrapped


# ── 注册 ─────────────────────────────────────────────────────────────────────
# toolset="computer" 接进 domain/lifecycle/wake.py 的场景工具集（漏接线
# 工具在所有唤醒路径都不可见——2026-10-19 web_search 事故守卫会红）。

_COORD_DESC = (
    "坐标单位为截图像素（截图已归一到逻辑分辨率，像素==屏幕点）。"
    "先 computer_screenshot / sense_image 看图，再按图上元素位置报坐标。"
)

registry.register(
    name="computer_screenshot",
    toolset="computer",
    schema={
        "name": "computer_screenshot",
        "description": (
            "截取这台电脑的屏幕（默认主屏，可指定窗口），落 PNG 并登记附件。\n"
            "\n"
            "什么时候调：\n"
            "  - 我要操作电脑前先看一眼当前画面（observe→act→re-observe 循环的第一步）\n"
            "  - 执行动作（点击/输入）后确认结果是否生效\n"
            "\n"
            "返回 path/width/height 与 attachment_id。具备视觉时画面会以「屏幕画面」"
            "事件直接送达（下一条消息带图，直接看图定坐标）；否则用 "
            "sense_image(attachment_id) 查看内容。看图后按像素坐标调 computer_click 等动作。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "window_id": {
                    "type": "integer",
                    "description": "可选：只截这个窗口（来自 computer_list_windows）。缺省截主屏。",
                },
                "monitor": {
                    "type": "integer",
                    "description": "可选：显示器编号（0=全部拼接屏，1=主屏）。缺省 1。",
                    "default": 1,
                },
            },
            "required": [],
        },
    },
    handler=_safe(_handle_computer_screenshot),
    check_fn=_computer_available,
    emoji="🖥️",
)

registry.register(
    name="computer_list_windows",
    toolset="computer",
    schema={
        "name": "computer_list_windows",
        "description": (
            "列出这台电脑当前的窗口（窗口 id、所属进程 pid、app 名、标题、位置大小）。\n"
            "\n"
            "什么时候调：\n"
            "  - 操作前先摸清桌面上有什么窗口\n"
            "  - 拿 window_id 去截某个窗口 / 激活某个窗口\n"
            "\n"
            "只读观察，不改系统状态。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "on_screen_only": {
                    "type": "boolean",
                    "description": "只列屏幕上的窗口（缺省 true；false 时含最小化等）。",
                    "default": True,
                },
            },
            "required": [],
        },
    },
    handler=_safe(_handle_computer_list_windows),
    check_fn=_computer_available,
    emoji="🪟",
)

registry.register(
    name="computer_activate_window",
    toolset="computer",
    schema={
        "name": "computer_activate_window",
        "description": (
            "请求把指定窗口带到前台（激活其 app；AXRaise 视目标 app 支持情况尽力而为）。\n"
            "\n"
            "什么时候调：要操作的窗口不在前台时（键盘输入/滚动都作用于前台窗口）。\n"
            "window_id 来自 computer_list_windows。\n"
            "\n"
            "注意：macOS 14+ 限制后台进程的程序化激活——API 接受但不保证切换前台。"
            "要确保窗口在前台，最可靠的方式是 computer_click 点它的标题栏"
            "（点击即激活，与真人操作同语义）。此动作改变系统状态，"
            "在 ask/strict 安全档位下需要对方确认。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "window_id": {
                    "type": "integer",
                    "description": "窗口 id（computer_list_windows 返回）。",
                },
            },
            "required": ["window_id"],
        },
    },
    handler=_safe(_handle_computer_activate_window),
    check_fn=_computer_available,
    emoji="⬆️",
)

registry.register(
    name="computer_click",
    toolset="computer",
    schema={
        "name": "computer_click",
        "description": (
            "在这台电脑屏幕的指定坐标点击（左/右/中键，支持双击三连击）。\n"
            "\n"
            "什么时候调：sense_image 看清 computer_screenshot 的画面后，"
            "按要点的元素位置报坐标。\n"
            "\n"
            f"{_COORD_DESC}\n"
            "注意：此动作改变系统状态，在 ask/strict 安全档位下需要对方确认；"
            "点击后建议重新 computer_screenshot 确认生效。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "x": {"type": "integer", "description": "横坐标（截图像素）。"},
                "y": {"type": "integer", "description": "纵坐标（截图像素）。"},
                "button": {
                    "type": "string",
                    "description": "left/right/middle，缺省 left。",
                    "default": "left",
                },
                "click_count": {
                    "type": "integer",
                    "description": "连击次数 1~3（2=双击）。缺省 1。",
                    "default": 1,
                },
            },
            "required": ["x", "y"],
        },
    },
    handler=_safe(_handle_computer_click),
    check_fn=_computer_available,
    emoji="🖱️",
)

registry.register(
    name="computer_type",
    toolset="computer",
    schema={
        "name": "computer_type",
        "description": (
            "向当前焦点窗口/输入框投放一段文本（真实键盘事件，不经剪贴板）。\n"
            "\n"
            "什么时候调：目标输入框已聚焦（必要时先 computer_click 点进输入框）。\n"
            "\n"
            "注意：\\n 会按回车键处理——多行输入请分次调用或先用回车逐段投递；"
            "此动作改变系统状态，在 ask/strict 安全档位下需要对方确认。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "要输入的文本（\\n=回车）。"},
            },
            "required": ["text"],
        },
    },
    handler=_safe(_handle_computer_type),
    check_fn=_computer_available,
    emoji="⌨️",
)

registry.register(
    name="computer_key",
    toolset="computer",
    schema={
        "name": "computer_key",
        "description": (
            "向当前焦点窗口按键或组合键（如 \"Return\"、\"cmd+c\"、\"alt+Left\"）。\n"
            "\n"
            "什么时候调：确认弹窗（Escape/Return）、快捷键操作、删除（forwarddelete）等。\n"
            "\n"
            "修饰符用 + 连接：cmd / control / option / shift / fn——macOS 复制粘贴"
            "用 cmd（Windows 的 ctrl 在 mac 上对应 cmd）。"
            "此动作改变系统状态，在 ask/strict 安全档位下需要对方确认。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "key": {
                    "type": "string",
                    "description": "键名或组合键，如 \"Return\"、\"cmd+c\"、\"cmd+shift+a\"。",
                },
                "modifiers": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选：独立传修饰符列表（如 [\"cmd\"]），与 key 里 + 号形式二选一。",
                },
            },
            "required": ["key"],
        },
    },
    handler=_safe(_handle_computer_key),
    check_fn=_computer_available,
    emoji="⌘",
)

registry.register(
    name="computer_scroll",
    toolset="computer",
    schema={
        "name": "computer_scroll",
        "description": (
            "在屏幕指定坐标处滚动（up/down/left/right，按格数）。\n"
            "\n"
            "什么时候调：页面/文档要上下翻页，先看后滚。\n"
            f"\n{_COORD_DESC}\n"
            "此动作改变系统状态，在 ask/strict 安全档位下需要对方确认。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "x": {"type": "integer", "description": "横坐标（截图像素）。"},
                "y": {"type": "integer", "description": "纵坐标（截图像素）。"},
                "direction": {
                    "type": "string",
                    "description": "up/down/left/right，缺省 down。",
                    "default": "down",
                },
                "amount": {
                    "type": "integer",
                    "description": "滚动格数 1~10，缺省 3。",
                    "default": 3,
                },
            },
            "required": ["x", "y", "direction"],
        },
    },
    handler=_safe(_handle_computer_scroll),
    check_fn=_computer_available,
    emoji="🖲️",
)


registry.register(
    name="set_vision_follow",
    toolset="computer",
    schema={
        "name": "set_vision_follow",
        "description": (
            "开关「视觉跟随」模式：开启后，你每一轮思考请求都会自动附上一份实时"
            "屏幕画面（desktop 源），无需逐次截图——适合连续操作电脑、盯屏监控等"
            "场景；enabled=false 关闭即恢复正常（截图靠 computer_screenshot 按需来）。\n"
            "\n"
            "什么时候调：对方要你持续盯着屏幕干活/连续操作时开；对方停下来后约"
            " 30 分钟无新对话会自动收起（follow_ttl_min 可调，0=不自动收起），"
            "不用惦记手动关——但明确知道活干完了，主动关掉更省。\n"
            "\n"
            "仅当当前脑子具备视觉时才会真正注入（不具备时开了也只截帧不生效）。"
            "source 缺省 desktop；后续摄像头等新源经同一入口接入。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "enabled": {
                    "type": "boolean",
                    "description": "true=开启跟随，false=关闭跟随。",
                },
                "source": {
                    "type": "string",
                    "description": "可选：跟随源，缺省 desktop（电脑桌面）。",
                    "default": "desktop",
                },
            },
            "required": ["enabled"],
        },
    },
    handler=_safe(_handle_set_vision_follow),
    check_fn=_computer_available,
    emoji="👁️",
)
