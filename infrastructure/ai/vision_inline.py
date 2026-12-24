"""图片直传判定与装载（2026-11-06 · ⑤图片直传）。

zhp 定稿：图片直传得看模型类型——有的模型支持识图（图文一起给），
有的不支持（走 sense_image 工具兜底）。本模块是"哪些图、哪些模型"
的唯一判定归属，agent._chat 咽喉调用；不散落到事件/调度器侧。

三态配置 model.vision_inline（app.yaml）：
  auto（默认）——按型号名单自动判定（下表）
  on          ——强制直传（用户确知模型支持）
  off         ——永不直传（纯 sense_image 兜底）

直传形态：OpenAI 兼容 image_url content-parts（data:image/...;base64），
GLM 实测接受（vision_tool.py 同款形态已在视觉端点验证）。
"""

from __future__ import annotations

import base64
import logging
import mimetypes
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# 每条消息直传图片的硬顶（条数/单文件字节）——base64 膨胀 ~1.33x，
# 超限的图不直传（prompt 提示行仍在，agent 可 sense_image 兜底）。
MAX_INLINE_IMAGES = 3
MAX_IMAGE_BYTES = 2 * 1024 * 1024

# 已知支持识图的型号（小写子串匹配）。fail-safe 方向：拿不准=不支持
# （sense_image 兜底永远可用，误判漏直传只是多一次工具调用）。
_VISION_NAME_MARKERS = (
    "glm-4v", "glm-4.5v", "glm-4.6v", "glm-5v",
    "glm-5.3-flash",     # zhp 实测：coding 端点带视觉
    "vision", "-vl",
    "gpt-4o", "gpt-5",
    "claude-3", "claude-4",
    "gemini",
    "doubao-vision", "doubao-seed-1",
    # DeepSeek vision（2026-11-14 调研：官方 vision guide——input_image 仅限
    # user/system/developer role，tool role 收不了图；"-vl" 已覆盖 deepseek-vl
    # 系列。V4.1-Flash=多模态 MoE，原生视觉理解、官方支持 text+image 输入
    # （zhp 实配后被漏：型号名不含下方任何旧子串，补 "v4.1-flash"）
    "deepseek-vl", "deepseek-flash", "v4.1-flash",
)

_ALLOWED_EXTS = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                 ".webp": "image/webp", ".gif": "image/gif"}


def _inline_mode(instance_id: str) -> str:
    try:
        import yaml

        from infrastructure.config import get_instance_config_path
        p = get_instance_config_path(instance_id)
        if not p or not Path(p).exists():
            return "auto"
        cfg = yaml.safe_load(Path(p).read_text(encoding="utf-8")) or {}
        raw = str(((cfg.get("model") or {}).get("vision_inline")) or "auto").strip().lower()
        return raw if raw in {"auto", "on", "off"} else "auto"
    except Exception:
        return "auto"


def supports_inline_vision(model: str) -> bool:
    m = (model or "").lower()
    return any(marker in m for marker in _VISION_NAME_MARKERS)


def should_inline(model: str, instance_id: str) -> bool:
    mode = _inline_mode(instance_id)
    if mode == "on":
        return True
    if mode == "off":
        return False
    return supports_inline_vision(model) or _declared_vision_capable(instance_id)


def _declared_vision_capable(instance_id: str) -> bool:
    """实例配置 model.vision_capable 显式声明（2026-11-14 zhp：判定第一层
    是前端配置，后端名单只是 auto 兜底）——配置清单勾「视觉」的型号随实例
    选型落此键；键存在且真值即 True，未配置走名单。"""
    try:
        import yaml

        from infrastructure.config import get_instance_config_path
        p = get_instance_config_path(instance_id)
        if not p or not Path(p).exists():
            return False
        cfg = yaml.safe_load(Path(p).read_text(encoding="utf-8")) or {}
        return bool((cfg.get("model") or {}).get("vision_capable"))
    except Exception:
        return False


def build_event_images_user_message(
    payload: dict[str, Any] | None, model: str, instance_id: str,
    label: str = "（本条消息附带的屏幕画面）",
) -> dict[str, Any] | None:
    """事件带本地图时构造临时 user 消息（wire 层注入，不落库）——视觉直达。

    图不走 tool 消息：DS/OpenAI 的 tool content 仅收 string，GLM 兼容层
    tool 带图有报错实案；user content parts 四家全支持（2026-11-14 调研）。
    模型不具备视觉 / 无本地图 / 图全部超限不可读 → None（调用方零注入，
    模型靠事件文本里的 hint 走 sense_image 老路）。"""
    atts = (payload or {}).get("attachments") or []
    images = [a for a in atts
              if isinstance(a, dict) and a.get("kind") == "image" and a.get("path")]
    if not images or not should_inline(model, instance_id):
        return None
    parts, hints = load_image_parts(images)
    if not parts:
        return None
    hint_text = ("\n" + "\n".join(hints)) if hints else ""
    return {"role": "user", "content": [
        {"type": "text", "text": label + hint_text}, *parts]}


def load_image_parts(att_images: list[dict[str, Any]]) -> tuple[list[dict[str, str]], list[str]]:
    """把事件携带的图片附件读成 image_url content-parts。

    att_images：[{path, name, kind}]（runtime_context 事件图片，path 为
    本地绝对路径；feishu:img_xxx 类远端 key 无本地文件 → 跳过留兜底）。

    Returns:
        (parts, skipped_hints)——parts 为 [{"type": "image_url", ...}]；
        skipped_hints 为追加进文本段的中文提示（过大/读不到/非图片）。
    """
    parts: list[dict[str, str]] = []
    hints: list[str] = []
    for a in (att_images or [])[:MAX_INLINE_IMAGES + 2]:
        if not isinstance(a, dict):
            continue
        p = Path(str(a.get("path") or "").strip())
        # 图片性判定：path 后缀优先，name 后缀兜底（feishu:img_xxx 这类远端
        # key 无后缀，但 name 是 xxx.png——要让它落到"无本地文件"提示，
        # agent 才知道走 feishu_download/sense_image 去拉）
        mime = ""
        for cand in (p.suffix.lower(),
                     Path(str(a.get("name") or "")).suffix.lower()):
            mime = _ALLOWED_EXTS.get(cand) or (mimetypes.types_map.get(cand) or "")
            if mime.startswith("image/"):
                break
        if not mime.startswith("image/"):
            continue
        if not p.is_absolute() or not p.is_file():
            # 远端 key（feishu:img_xxx）或文件已清理——不直传，sense_image 兜底
            hints.append(f"（图片 {a.get('name') or p.name} 无本地文件，未直传）")
            continue
        try:
            data = p.read_bytes()
        except Exception as exc:
            hints.append(f"（图片 {p.name} 读取失败：{exc}）")
            continue
        if len(data) > MAX_IMAGE_BYTES:
            hints.append(f"（图片 {p.name} 过大 {len(data) // 1024 // 1024}MB 未直传，"
                         "可调 sense_image 查看）")
            continue
        if len(parts) >= MAX_INLINE_IMAGES:
            hints.append(f"（图片 {p.name} 超出单条直传上限 {MAX_INLINE_IMAGES} 张，"
                         "可调 sense_image 逐张查看）")
            continue
        b64 = base64.b64encode(data).decode("ascii")
        parts.append({"type": "image_url",
                      "image_url": {"url": f"data:{mime};base64,{b64}"}})
    return parts, hints


# ══ 视觉跟随模式（2026-11-14 zhp：源与模式解耦）══════════════════════════
# 开=每次 LLM 请求把「某个源」的实时帧塞到消息末尾（wire 层临时 user 消息，
# 不落库）——每轮都是注入时刻抓的当下帧（即时性），历史零积累（成本恒定
# 每轮一图）。源经注册表取（desktop=录屏截帧是第一实现，摄像头等新源只需
# register_follow_source 注册一个取帧函数，模式/判定/注入链零改动）。
# 依赖方向：注册表在 infrastructure 消费侧；源函数也住 infrastructure
# （infrastructure/ai/vision_sources.py，2026-12-24 自 interfaces/tools 迁入——
# 原先靠 TOOL_MODULES 导入时注册，只有 worker 装载，网关进程表永远空，
# PUT 端点带 source 写必报「无已注册源」，小满实测破的案）。惰性自举：任何
# 消费口第一次用到时把 vision_sources 拉进来（届时本模块已定义完整，无环）。

_FOLLOW_SOURCES: dict[str, Any] = {}
_FOLLOW_SOURCES_BOOTED = False


def _ensure_follow_sources() -> None:
    """惰性装载内置取帧源（desktop/deskop）；失败降级为空表（外层各自兜底）。"""
    global _FOLLOW_SOURCES_BOOTED
    if _FOLLOW_SOURCES_BOOTED:
        return
    _FOLLOW_SOURCES_BOOTED = True
    try:
        # 必须走 import_module：`from pkg import mod` 会撞父包属性缓存，
        # sys.modules 摘掉也返回旧对象（注册落不进本模块的表）
        import importlib

        importlib.import_module("infrastructure.ai.vision_sources")
    except Exception:
        logger.debug("follow sources bootstrap failed", exc_info=True)


def register_follow_source(name: str, fn: Any) -> None:
    """注册一个跟随源取帧函数 fn(instance_id) -> {path,name,kind}|None。"""
    _FOLLOW_SOURCES[str(name or "").strip().lower()] = fn


def follow_source_names() -> list[str]:
    _ensure_follow_sources()
    return sorted(_FOLLOW_SOURCES)


def get_follow_frame(source: str, instance_id: str) -> dict[str, Any] | None:
    _ensure_follow_sources()
    fn = _FOLLOW_SOURCES.get((source or "").strip().lower())
    if fn is None:
        return None
    try:
        frame = fn(instance_id)
    except Exception:
        logger.debug("follow source %s frame failed", source, exc_info=True)
        return None
    if isinstance(frame, dict) and frame.get("path"):
        return frame
    return None


def _load_follow_cfg(instance_id: str):
    """读实例配置 → (路径, 整 cfg, vision 段)。读不到 → (None, {}, {})。"""
    try:
        import yaml

        from infrastructure.config import get_instance_config_path
        p = get_instance_config_path(instance_id)
        if not p or not Path(p).exists():
            return None, {}, {}
        cfg = yaml.safe_load(Path(p).read_text(encoding="utf-8")) or {}
        return Path(p), cfg, cfg.setdefault("vision", {})
    except Exception:
        return None, {}, {}


def _save_follow_cfg(path, cfg) -> bool:
    try:
        import yaml

        path.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False),
                        encoding="utf-8")
        return True
    except Exception:
        logger.debug("follow cfg write failed", exc_info=True)
        return False


# 跟随自动收起的缺省 TTL（2026-12-06 zhp「没有自动关闭的设计，agent 一直开着」）
_FOLLOW_TTL_MIN_DEFAULT = 30.0


def _follow_ttl_s(v: dict[str, Any]) -> float:
    """跟随自动收起 TTL（秒）。follow_ttl_min 显式 0 = 永不过期（opt-out）。"""
    raw = v.get("follow_ttl_min")
    if raw is None:
        return _FOLLOW_TTL_MIN_DEFAULT * 60.0
    try:
        return max(float(raw), 0.0) * 60.0
    except (TypeError, ValueError):
        return _FOLLOW_TTL_MIN_DEFAULT * 60.0


def follow_mode(instance_id: str) -> tuple[bool, str]:
    """读实例视觉跟随状态 → (enabled, source)。缺省关/desktop。

    TTL 自动收起（2026-12-06）：follow 开着但距最近一次真正取帧超过
    follow_ttl_min（缺省 30 分钟）→ 就地写回关闭。对话停止=跟随使命结束，
    不依赖生命周期钩子；每次成功取帧会刷新计时（滚动会话窗）。
    存量 flag 无时间戳 → 补记当下（从现在起给一个完整 TTL 窗口）。
    """
    path, cfg, v = _load_follow_cfg(instance_id)
    if path is None:
        return False, "desktop"
    source = str(v.get("follow_source") or "desktop").strip() or "desktop"
    if not v.get("follow"):
        return False, source
    now = time.time()
    try:
        last = float(v.get("follow_last_used") or 0.0)
    except (TypeError, ValueError):
        last = 0.0
    ttl_s = _follow_ttl_s(v)
    if ttl_s > 0 and now - last > ttl_s:
        if last <= 0:
            # 存量开关（升级前开的）无时间戳：补记当下，给一个完整窗口
            v["follow_last_used"] = now
            _save_follow_cfg(path, cfg)
        else:
            v["follow"] = False
            _save_follow_cfg(path, cfg)
            logger.info(
                "vision follow auto-closed (idle %.0fmin > ttl %.0fmin) iid=%s",
                (now - last) / 60.0, ttl_s / 60.0, instance_id,
            )
            return False, source
    return True, source


def set_follow_mode(instance_id: str, enabled: bool,
                    source: str | None = None) -> tuple[bool, str]:
    """写实例 vision.follow / follow_source（前端开关与 agent 工具共用唯一写口）。

    Returns:
        (ok, 提示文案)。"""
    _ensure_follow_sources()   # 网关进程也满表（2026-12-24 小满破案：原来只有 worker 装载）
    path, cfg, v = _load_follow_cfg(instance_id)
    if path is None:
        return False, "找不到实例配置"
    if source is not None:
        src = source.strip().lower()
        if src not in _FOLLOW_SOURCES:
            names = "/".join(follow_source_names()) or "（无已注册源）"
            return False, f"没有 {source} 这个视觉源（可用：{names}）"
    v["follow"] = bool(enabled)
    if source is not None:
        v["follow_source"] = source.strip().lower()
    elif not v.get("follow_source"):
        v["follow_source"] = "desktop"
    ttl_s = _follow_ttl_s(v)
    if enabled:
        v["follow_last_used"] = time.time()
    if not _save_follow_cfg(path, cfg):
        return False, "写入失败"
    src = str(v.get("follow_source"))
    ttl_note = (
        f"对话停止约 {ttl_s / 60.0:.0f} 分钟后自动收起" if ttl_s > 0 else "不会自动收起（follow_ttl_min=0）"
    )
    msg = (f"视觉跟随已开启（源：{src}）——此后每轮思考都自动带上{src}的实时画面，"
           f"{ttl_note}。"
           if enabled else "视觉跟随已关闭。")
    return True, msg


def build_follow_frame_message(instance_id: str, model: str,
                               label: str = "") -> dict[str, Any] | None:
    """跟随模式开 + 脑子具备视觉 + 源取帧成功 → 临时 user 消息；否则 None。"""
    _on, msg = follow_frame_and_mode(instance_id, model, label=label)
    return msg


def follow_frame_and_mode(instance_id: str, model: str,
                          label: str = "") -> tuple[bool, dict[str, Any] | None]:
    """一次取齐：跟随是否开着（给深度档用）+ 帧消息（取不到= None）。

    拆成这个函数是为了让 **后台预取线程** 一次读完 app.yaml：调方在唤醒/每轮
    开始时把整件事丢线程（读配置→截图→压图→base64→刷 TTL），等的那一头只取
    现成结果——关键路径上不再付截图/读盘的时间（2026-12-23 zhp「截图、返回、
    拼装也是一个过程，能不能同时做」「最多等 1 秒，没到就不带」）。
    """
    on, source = follow_mode(instance_id)
    if not on or not should_inline(model, instance_id):
        return on, None
    frame = get_follow_frame(source, instance_id)
    if not frame:
        return on, None
    parts, hints = load_image_parts([frame])
    if not parts:
        return on, None
    # 帧入账（2026-12-24 zhp「这一步模型看到的是谁家的帧」）：建好即记，
    # source=取帧源。
    from infrastructure.ai.frame_ledger import record as _fl

    _fl("follow", source, [frame], instance_id=instance_id)
    # 真取到帧=跟随在被真实使用：刷新 TTL 计时（滚动会话窗，2026-12-06）。
    # 只在有对话语境的交互轮被调用（agent 咽喉已挡后台唤醒）→ 计时随
    # 对话滚动、随停止自然过期。
    path, cfg, v = _load_follow_cfg(instance_id)
    if path is not None and v.get("follow"):
        v["follow_last_used"] = time.time()
        _save_follow_cfg(path, cfg)
    text = label or f"（视觉跟随 · {source} 实时画面）"
    note = str((frame or {}).get("note") or "").strip()
    if note:
        text += "\n" + note  # 源自带的对照内容（deskop：编号清单随帧拼接，12-10 zhp）
    if hints:
        text += "\n" + "\n".join(hints)
    return on, {"role": "user",
                "content": [{"type": "text", "text": text}, *parts]}


# ══ 唤醒级后台预取（2026-12-23 zhp）══════════════════════════════════════
# 取一帧的活=读 app.yaml 三四次 + subprocess 截屏 + PIL 压图 + base64；
# 以前每一轮 LLM 请求都在关键路径上现做（真机见过卡 9 秒）。zhp 定：
#   「打开视觉跟随的时候，你的组装、截图、返回、拼装是有一个过程，但是我希望
#    它也是个同步的过程」→「最多等 1 秒，没到就不带」。
# 形状：唤醒开始就后台发起，`_apply_follow_frame` 只取现成、等 1 秒上限；
# 取到之后立刻再起一枪给下一轮（画面要新鲜，操作电脑时每步都得看当下）。
# 后台线程用 copy_context 提交——实例身份跟着走，否则截的是别人家的屏。
FOLLOW_WAIT_S = 1.0


class FollowPrefetch:
    """一个唤醒一份：后台取帧，前台取现成（等不过上限就不带）。"""

    __slots__ = ("instance_id", "model", "_lock", "_event", "_msg", "_on",
                 "_started", "_closed")

    def __init__(self, instance_id: str, model: str) -> None:
        self.instance_id = instance_id or ""
        self.model = model or ""
        self._lock = threading.Lock()
        self._event = threading.Event()
        self._msg: dict[str, Any] | None = None
        # None=还不知道（第一枪没回来）；True/False=跟随开/关（给深度档用）
        self._on: bool | None = None
        self._started = False
        self._closed = False

    # ── 后台一枪 ─────────────────────────────────────────────────
    def _capture(self) -> None:
        import contextvars

        def _work() -> None:
            try:
                on, msg = follow_frame_and_mode(self.instance_id, self.model)
            except Exception:
                on, msg = False, None
            with self._lock:
                if self._closed:
                    return
                self._on = on
                self._msg = msg
                self._event.set()

        # 上下文要在**本线程**拷好、交给新线程跑：Thread 本身不继承 contextvars，
        # 不拷的话线程里 get_app_instance_id() 解析到默认实例，截的是别人家的屏。
        try:
            ctx = contextvars.copy_context()
            threading.Thread(target=ctx.run, args=(_work,), name="follow-prefetch",
                             daemon=True).start()
        except Exception:
            logger.debug("follow prefetch thread start failed", exc_info=True)
            with self._lock:
                self._msg = None
                self._event.set()   # 起不来也要放行，别让等的人白等满 1 秒

    def start(self) -> None:
        with self._lock:
            if self._started or self._closed:
                return
            self._started = True
        self._capture()

    # ── 前台取现成 ────────────────────────────────────────────────
    def take(self, timeout_s: float = FOLLOW_WAIT_S) -> dict[str, Any] | None:
        """等最多 timeout_s 拿这一枪的帧消息；没到就不带（后台继续跑）。"""
        self.start()
        with self._lock:
            # 跟随上一枪报关 ≠ 这一轮还关着：本轮里刚被打开（工具/HTTP/前端）
            # 的也要见帧（2026-12-24 zhp「我一说它就应该能打开」）。只在明确
            # 关着时复查一次配置；翻转了就补一枪再等，仍关着立刻放行。
            if self._on is False and not self._event.is_set():
                if self._closed or not follow_mode(self.instance_id)[0]:
                    return None
                self._capture()
        got = self._event.wait(timeout_s)
        with self._lock:
            if not got:
                return None          # 没到点：这一枪算放弃，等下一枪（关跟随也别空转）
            msg = self._msg
            self._msg = None
            self._event.clear()
            was_on = bool(self._on)
            closed = self._closed
        # 这一枪被取走了 → 立刻补一枪给下一轮（下一轮不等人也不缺图）。
        # 跟随关着就不补——没人看屏幕，别空烧截图。
        if not closed and was_on:
            self._capture()
        return msg

    def mode_on(self) -> bool | None:
        """跟随是否开着（已知时直接答，省一次 app.yaml 解析）；未知 None。"""
        with self._lock:
            return self._on if self._started else None

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._msg = None
            self._event.set()


# ══ 视觉 3 轮保留（2026-11-18 zhp 拍板）══════════════════════════════════
# 图片只在 wake 的前 N 个 tool 轮直传；更深的轮次不再重发真图，改占位符+
# vision id——模型按 id 调 sense_image(attachment_id) 随时重看。"看得见"
# 与"每轮都重发字节"解耦：开头 3 轮看够，干活后半程零图开销。
IMAGE_KEEP_TOOL_ROUNDS = 3

_vision_id_cache: dict[str, str] = {}


def vision_id_for(att: dict[str, Any] | str) -> str:
    """图片（附件 dict 或本地路径）→ 可召回的 attachment_id。

    sense_image(attachment_id) 直接 accepts——注册幂等（(source,key) 去重）
    + 进程内缓存，同一路径只登记一次。注册失败返回 ""（占位符退化为无 id）。"""
    if isinstance(att, dict):
        att_id = str(att.get("attachment_id") or att.get("id") or "").strip()
        if att_id:
            return att_id
        path = str(att.get("path") or "").strip()
        name = str(att.get("name") or "").strip()
    else:
        path, name = str(att or "").strip(), ""
    if not path:
        return ""
    hit = _vision_id_cache.get(path)
    if hit:
        return hit
    try:
        from pathlib import Path as _Path

        import hashlib

        from infrastructure.config import get_app_instance_id
        from infrastructure.persistence.instance.attachments import register_attachment

        suffix = _Path(path).suffix.lower()
        mime = _ALLOWED_EXTS.get(suffix) or "image/jpeg"
        key = hashlib.sha1(path.encode("utf-8")).hexdigest()[:16]
        inst = get_app_instance_id() or ""
        att_obj = register_attachment(
            instance_id=inst, source="local", source_key=key,
            mime=mime, local_path=path)
        att_id = att_obj.attachment_id
    except Exception:
        logger.debug("vision_id_for register failed: %s", path, exc_info=True)
        return ""
    _vision_id_cache[path] = att_id
    return att_id
