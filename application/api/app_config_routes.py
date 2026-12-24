"""Mac app shell · 实例配置写接口（additive，最小面）。

2026-11-03 刀2：设置写 API 第一批——
  GET  /api/app/instances/{id}/persona   读人设 Markdown
  PUT  /api/app/instances/{id}/persona   写人设 Markdown（LIFE_PERSONA.md）
  PUT  /api/app/instances/{id}/meta      改 display_name（app.yaml 单一字段，行级替换保注释）
  POST /api/app/instances/{id}/avatar    头像上传（binary png → persona/avatar.png）
  GET  /api/app/instances/{id}/avatar    头像读取（2026-11-04 补：页面 <img> 一直 404）

设计依据：specs/mac-app-functions.md F-30（display_name 单一来源=app.yaml，
registry 派生不落盘；_save_registry 自 2026-06-18 起 no-op）。
不做：跨字段事务/校验重试——配置问题归用户（Z 拍板）。
"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path

from aiohttp import web

logger = logging.getLogger(__name__)

def _project_root() -> Path:
    """数据根（apps/ 实例目录与 config/voice_sense.yaml 落点）。

    经 get_project_root() 解析，支持 DIGITAL_LIFE_ROOT 重定向（全本地架构
    M1）；函数内 import 以便测试 monkeypatch infrastructure.config 能生效。
    """
    from infrastructure.config import get_project_root

    return get_project_root()


def _inst_dir(instance_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-fA-F-]{8,64}", instance_id or ""):
        raise web.HTTPBadRequest(text="bad instance id")
    d = _project_root() / "apps" / instance_id
    if not d.is_dir():
        raise web.HTTPNotFound(text="instance not found")
    return d


def _persona_path(instance_id: str) -> Path:
    return _inst_dir(instance_id) / "persona" / "LIFE_PERSONA.md"


async def get_persona(request: web.Request) -> web.Response:
    p = _persona_path(request.match_info["instance_id"])
    if not p.exists():
        return web.json_response({"ok": True, "content": ""})
    content = p.read_text(encoding="utf-8")
    # 名字解耦（2026-11-06 zhp）：结构化身份头由引擎按 app.yaml 拼，编辑界面
    # 只该看到「人工可设置的部分」——旧式带头文件剥头返回（存量兼容）。
    if content.lstrip().startswith("# 意识内核"):
        idx = content.find("\n## ")
        if idx != -1:
            content = content[idx + 1:]
    return web.json_response({"ok": True, "content": content})


async def put_persona(request: web.Request) -> web.Response:
    data = await request.json()
    content = str(data.get("content") or "")
    if len(content) > 200_000:
        return web.json_response({"ok": False, "reason": "人设过长（>200k 字符）"}, status=400)
    p = _persona_path(request.match_info["instance_id"])
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return web.json_response({"ok": True, "hint": "下次唤醒生效"})


async def put_meta(request: web.Request) -> web.Response:
    data = await request.json()
    name = str(data.get("display_name") or "").strip()
    if not name or len(name) > 64:
        return web.json_response({"ok": False, "reason": "名字需 1-64 字符"}, status=400)
    yaml_path = _inst_dir(request.match_info["instance_id"]) / "config" / "app.yaml"
    text = yaml_path.read_text(encoding="utf-8") if yaml_path.exists() else ""
    line = f"display_name: {name}"
    if re.search(r"(?m)^display_name:.*$", text):
        text = re.sub(r"(?m)^display_name:.*$", line.replace("\\", "\\\\"), text, count=1)
    else:
        text = (line + "\n" + text) if text else line + "\n"
    yaml_path.write_text(text, encoding="utf-8")
    return web.json_response({"ok": True, "hint": "立即生效（列表读取即新值）"})


async def get_vision_follow(request: web.Request) -> web.Response:
    """GET /api/app/instances/{id}/vision-follow —— 视觉跟随现状。

    frames=1 是单图（每轮带最新一张）；>1 是带最近几帧（按时间先后，源得会滚动
    采集，不会就自动退回单图）。"""
    from infrastructure.ai.vision_inline import follow_frames_config, follow_mode

    iid = request.match_info["instance_id"]
    enabled, source = follow_mode(iid)
    frames, fps = follow_frames_config(iid)
    return web.json_response({"ok": True, "enabled": enabled, "source": source,
                              "frames": frames, "fps": fps})


async def put_vision_follow(request: web.Request) -> web.Response:
    """PUT /api/app/instances/{id}/vision-follow —— 前端开关（与 agent 工具同一写口）。

    body: {enabled, source?, frames?, fps?}——frames/fps 不传不动原值。"""
    from infrastructure.ai.vision_inline import set_follow_mode

    data = await request.json()
    iid = request.match_info["instance_id"]
    enabled = bool(data.get("enabled"))
    source = str(data.get("source") or "").strip() or None
    ok, msg = set_follow_mode(iid, enabled, source,
                              frames=data.get("frames"), fps=data.get("fps"))
    return web.json_response({"ok": ok, "enabled": enabled, "hint": msg},
                             status=200 if ok else 400)


def _event_subs_path(instance_id: str) -> Path:
    return _inst_dir(instance_id) / "config" / "event_subscriptions.yaml"


async def get_event_subscriptions(request: web.Request) -> web.Response:
    """GET /api/app/instances/{id}/event-subscriptions —— 实例事件订阅现状。

    读 apps/{id}/config/event_subscriptions.yaml（domain/lifecycle/events.py
    的实例级订阅闸唯一数据源，mtime 缓存——写完即时生效不用重启）。
    缺文件 = subscribed: "all"（闸的向后兼容语义，如实透传）。
    available 附全局事件类型清单供前端勾选；always_on = 闸硬编码放行的
    消息类（UI 显示常开不可关，语义见 events.py 注释）。
    """
    from domain.lifecycle.event_registry import list_event_types
    from domain.lifecycle.events import _ALWAYS_PASSTHROUGH_KINDS

    p = _event_subs_path(request.match_info["instance_id"])
    subscribed: str | list[str] = "all"
    if p.is_file():
        try:
            import yaml

            raw = (yaml.safe_load(p.read_text(encoding="utf-8")) or {}).get("subscribed", [])
            subscribed = "all" if raw == "all" else [str(k) for k in (raw or [])]
        except Exception as exc:  # noqa: BLE001 — 读坏按缺文件=全收，与闸同语义
            subscribed = "all"
            logger.warning("event_subscriptions read failed: %s", exc)
    return web.json_response({
        "ok": True,
        "subscribed": subscribed,
        "always_on": sorted(_ALWAYS_PASSTHROUGH_KINDS),
        "available": [
            {"type_id": t.type_id, "display_name": t.display_name,
             "trigger_type": str(getattr(t.trigger_type, "value", t.trigger_type))}
            for t in list_event_types()
        ],
    })


async def put_event_subscriptions(request: web.Request) -> web.Response:
    """PUT /api/app/instances/{id}/event-subscriptions —— 写实例事件订阅。

    Body {"subscribed": "all" | [kind, ...]}。kind 必须在事件注册表已注册
    （对齐闸 emit 侧的 validate_event_type 严格校验）；always_on 消息类
    剔除不写（闸硬编码放行，写进去只会误导人以为能关）。
    """
    import yaml

    from domain.lifecycle.event_registry import list_event_types
    from domain.lifecycle.events import _ALWAYS_PASSTHROUGH_KINDS

    data = await request.json()
    raw = data.get("subscribed", "all")
    known = {t.type_id for t in list_event_types()}
    if raw == "all":
        subscribed: str | list[str] = "all"
    elif isinstance(raw, list):
        bad = [str(k) for k in raw if str(k) not in known]
        if bad:
            return web.json_response(
                {"ok": False, "reason": f"未注册的事件类型: {', '.join(bad)}"}, status=400)
        subscribed = [k for k in dict.fromkeys(str(k) for k in raw)
                      if k not in _ALWAYS_PASSTHROUGH_KINDS]
    else:
        return web.json_response({"ok": False, "reason": "subscribed 需为 'all' 或数组"}, status=400)

    p = _event_subs_path(request.match_info["instance_id"])
    p.parent.mkdir(parents=True, exist_ok=True)
    # 原子写（对齐 hotwords 惯例：mkstemp + os.replace，避免半截文件被闸读到）
    import os
    import tempfile

    payload = yaml.safe_dump({"subscribed": subscribed}, allow_unicode=True,
                             default_flow_style=False, sort_keys=False)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), suffix=".yaml.tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return web.json_response({"ok": True, "subscribed": subscribed, "hint": "立即生效"})


async def post_avatar(request: web.Request) -> web.Response:
    inst = request.match_info["instance_id"]
    raw = await request.read()
    if not raw:
        return web.json_response({"ok": False, "reason": "empty body"}, status=400)
    if len(raw) > 5 * 1024 * 1024:
        return web.json_response({"ok": False, "reason": "头像请 < 5MB"}, status=400)
    dest = _inst_dir(inst) / "persona" / "avatar.png"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(raw)
    return web.json_response({"ok": True})


async def get_avatar(request: web.Request) -> web.Response:
    """GET /api/app/instances/{id}/avatar —— 读 persona/avatar.png。

    2026-11-04：此前只注册了 POST，app-shell 配置抽屉的
    ``<img src="/api/app/instances/{id}/avatar">`` 恒 404（上传成功但显示
    不出来）。文件缺失时 404（选实现简单者）；no-cache 头便于换头像后
    浏览器即时刷新。
    """
    p = _inst_dir(request.match_info["instance_id"]) / "persona" / "avatar.png"
    if not p.is_file():
        return web.Response(status=404, text="avatar not found")
    return web.Response(
        body=p.read_bytes(),
        content_type="image/png",
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )


def _secrets_path(instance_id: str) -> Path:
    return _inst_dir(instance_id) / "config" / "secrets.env"


def _read_env_value(path: Path, key: str) -> str:
    """从 KEY=VALUE 文件读单变量（不经 os.environ）。"""
    try:
        if not path.exists():
            return ""
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = line.strip()
            if stripped.startswith("#") or "=" not in stripped:
                continue
            k, _, v = stripped.partition("=")
            if k.strip() == key:
                return v.strip().strip('"').strip("'")
    except Exception:
        pass
    return ""


def _set_env_value(path: Path, key: str, value: str) -> None:
    """KEY=VALUE 文件单变量写入（保留其他行与注释）。"""
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines() if path.exists() else []
    out, replaced = [], False
    for line in lines:
        if line.strip().startswith(f"{key}=") or line.strip().startswith(f"{key} ="):
            out.append(f"{key}={value}")
            replaced = True
        else:
            out.append(line)
    if not replaced:
        out.append(f"{key}={value}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


async def get_secrets_status(request: web.Request) -> web.Response:
    iid = request.match_info["instance_id"]
    path = _secrets_path(iid)
    return web.json_response({
        "ok": True,
        "has_llm_key": bool(_read_env_value(path, "LLM_API_KEY")),
        "has_embedding_key": bool(_read_env_value(path, "EMBEDDING_API_KEY")),
    })


async def put_secrets(request: web.Request) -> web.Response:
    data = await request.json()
    llm_key = str(data.get("llm_api_key") or "").strip()
    emb_key = str(data.get("embedding_api_key") or "").strip()
    if not llm_key and not emb_key:
        return web.json_response({"ok": False, "reason": "key 不能为空"}, status=400)
    iid = request.match_info["instance_id"]
    path = _secrets_path(iid)
    if llm_key:
        _set_env_value(path, "LLM_API_KEY", llm_key)
    if emb_key:
        _set_env_value(path, "EMBEDDING_API_KEY", emb_key)   # 记忆向量路（独立计费，不沿用主 Key）
    return web.json_response({
        "ok": True,
        "hint": "立即生效（解析器每次调用现读密钥文件）",
        "had_previous": bool(_read_env_value(path, "LLM_API_KEY")),
    })


# ── 模型供应商档案（2026-11-09 zhp"保存不同供应商+配置是否启用"）─────────────
# 单一来源不变：现行生效配置=app.yaml `model:` 段 + secrets.env `LLM_API_KEY`
# （引擎解析器唯一读取处，零改动）。profiles 只是存档列表：
#   app.yaml  model.profiles: [{id,label,provider,base_url,name,api_mode}]
#   secrets   LLM_KEY__{ID大写}=该档案的 Key
# 「启用」= 把档案物化进现行 model 段 + LLM_API_KEY（切换即改事实源，即时生效）。

_PROFILE_KEY_FIELDS = ("provider", "base_url", "name", "api_mode")


def _model_yaml_path(instance_id: str) -> Path:
    return _inst_dir(instance_id) / "config" / "app.yaml"


def _read_model_cfg(instance_id: str) -> dict:
    import yaml

    p = _model_yaml_path(instance_id)
    if not p.exists():
        return {}
    try:
        return yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}


def _write_model_cfg(instance_id: str, cfg: dict) -> None:
    """整文件 safe_dump 写回。小满系 app.yaml 为无注释键值体（dump 安全）；
    若未来人工加注释会被抹——守卫：原文含 yaml 注释行时拒绝写，提示手工。"""
    import yaml

    p = _model_yaml_path(instance_id)
    old = p.read_text(encoding="utf-8") if p.exists() else ""
    if any(line.lstrip().startswith("#") for line in old.splitlines()):
        raise web.HTTPBadRequest(text="app.yaml 含注释行，自动写回会抹注释——请手工编辑该文件")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")


# ══ 供应商系统级档案（2026-11-09 zhp：key 全局一份，实例只选用）══════════
# 单一来源 = config/local.yaml 的 custom_providers 段（引擎 resolve_runtime_provider
# 的既有解析口径：model.provider: custom:<name>）。实例 app.yaml model 段只存
# 引用（provider=custom:<name> + 可覆盖的 name），key 不再随实例拷贝。

def _providers_file() -> Path:
    from infrastructure.config import get_project_root

    return get_project_root() / "config" / "local.yaml"


def _read_providers() -> list[dict]:
    import yaml

    p = _providers_file()
    if not p.exists():
        return []
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        out = data.get("custom_providers")
        return [x for x in (out or []) if isinstance(x, dict) and x.get("name")]
    except Exception:
        return []


def _read_system_defaults() -> dict:
    """系统默认供应商/模型（local.yaml 同层顶层键，2026-11-10 zhp 合体改造）。"""
    import yaml

    p = _providers_file()
    if not p.exists():
        return {"provider": "", "model": ""}
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        return {
            "provider": str(data.get("default_provider") or "").strip(),
            "model": str(data.get("default_model") or "").strip(),
        }
    except Exception:
        return {"provider": "", "model": ""}


def _write_providers(plist: list[dict], defaults: dict | None = None) -> None:
    """替换 local.yaml 的 custom_providers 段（可顺带写 default_provider/
    default_model 系统默认）——**文本级段替换**，文件其余部分含人工注释
    （web_search 段等），整文件 dump 会抹注释。

    段边界规则：`custom_providers:` 之后连续的注释/空行/缩进/`- ` 行都算
    旧段（段头文档注释原样保留），直到第一个顶层键行为止——旧实现遇连续
    两行段内注释会提前断链导致旧条目残留重复（2026-11-10 修复）。
    """
    import yaml

    p = _providers_file()
    text = p.read_text(encoding="utf-8") if p.exists() else "custom_providers: []\n"
    lines = text.splitlines()
    seg = yaml.safe_dump({"custom_providers": plist}, allow_unicode=True,
                         sort_keys=False, default_flow_style=False).splitlines()
    out: list[str] = []
    i = 0
    replaced = False
    while i < len(lines):
        line = lines[i]
        if line.startswith("custom_providers:"):
            i += 1
            keep_comments: list[str] = []
            while i < len(lines):
                s = lines[i].strip()
                if lines[i].startswith("#"):
                    keep_comments.append(lines[i])   # 段头文档注释，保留
                    i += 1
                    continue
                if not s or lines[i].startswith((" ", "-")):
                    i += 1                            # 旧段条目/空行，丢弃
                    continue
                break                                 # 顶层键 = 下一段，停
            out.extend(seg)
            out.extend(keep_comments)
            replaced = True
            continue
        out.append(line)
        i += 1
    if not replaced:
        out = ["custom_providers:"] + seg[1:] + out
    if defaults is not None:
        out = _upsert_top_scalars(out, {
            "default_provider": str(defaults.get("provider") or ""),
            "default_model": str(defaults.get("model") or ""),
        })
    p.write_text("\n".join(out) + "\n", encoding="utf-8")


def _upsert_top_scalars(lines: list[str], scalars: dict[str, str]) -> list[str]:
    """顶层标量键（default_provider=xxx）行级 upsert：有则原位替换，
    无则补在 custom_providers 段之后（值用 repr 带引号防特殊字符）。"""

    def _fmt(v: str) -> str:
        return repr(v) if v else '""'

    pending = dict(scalars)
    out: list[str] = []
    for line in lines:
        hit = next((k for k in pending if line.startswith(f"{k}:")), None)
        if hit:
            out.append(f"{hit}: {_fmt(pending.pop(hit))}")
        else:
            out.append(line)
    if pending:
        # 缺失键插到 custom_providers 段之后（无该段则补段头再插）
        block = [f"{k}: {_fmt(v)}" for k, v in pending.items()]
        idx = next((n for n, l in enumerate(out) if l.startswith("custom_providers:")), None)
        if idx is None:
            out = ["custom_providers: []"] + block + out
        else:
            j = idx + 1
            while j < len(out) and (not out[j].strip() or out[j].startswith((" ", "-", "#"))):
                j += 1
            out[j:j] = block
    return out


def _norm_model_entries(raw) -> list[dict]:
    """模型清单条目归一：str→{id,name:"",vision:False}；dict→取 id/name/vision。

    2026-11-10 供应商卡重构（zhp 层级稿）：清单从字符串数组升格为条目数组
    （每型号挂视觉标记+别名），旧字符串条目自动升格零迁移。
    """
    out: list[dict] = []
    if not isinstance(raw, list):
        return out
    for m in raw:
        if isinstance(m, str):
            t = m.strip()
            if t:
                out.append({"id": t[:128], "name": "", "vision": False})
        elif isinstance(m, dict):
            t = str(m.get("id") or m.get("model") or "").strip()
            if t:
                out.append({"id": t[:128],
                            "name": str(m.get("name") or "").strip()[:64],
                            "vision": bool(m.get("vision"))})
    seen: set = set()
    uniq: list[dict] = []
    for e in out:
        if e["id"] in seen:
            continue
        seen.add(e["id"])
        uniq.append(e)
    return uniq


def _read_model_section() -> dict:
    """local.yaml 顶层 model: 段（dict）——辅助模型（视觉/向量）键的存身处。"""
    import yaml

    p = _providers_file()
    if not p.exists():
        return {}
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        m = data.get("model")
        return m if isinstance(m, dict) else {}
    except Exception:
        return {}


def _write_model_section(mapping: dict) -> None:
    """替换 local.yaml 顶层 model: 段——文本级段替换，与 _write_providers
    同一手法（整文件 dump 会抹 web_search 等人工注释）。"""
    import yaml

    p = _providers_file()
    text = p.read_text(encoding="utf-8") if p.exists() else ""
    lines = text.splitlines()
    seg = yaml.safe_dump({"model": mapping}, allow_unicode=True,
                         sort_keys=False, default_flow_style=False).splitlines()
    out: list = []
    i = 0
    replaced = False
    while i < len(lines):
        line = lines[i]
        if line.startswith("model:"):
            i += 1
            keep_comments: list = []
            while i < len(lines):
                s = lines[i].strip()
                if lines[i].startswith("#"):
                    keep_comments.append(lines[i])
                    i += 1
                    continue
                if not s or lines[i].startswith((" ", "-")):
                    i += 1
                    continue
                break
            out.extend(seg)
            out.extend(keep_comments)
            replaced = True
            continue
        out.append(line)
        i += 1
    if not replaced:
        out = ["model:"] + seg[1:] + out
    p.write_text("\n".join(out) + "\n", encoding="utf-8")


def _provider_ref(cfg: dict) -> str:
    """实例 model 段引用的系统档案名（provider=custom:<name>），空=未引用。"""
    provider = str((cfg.get("model") or {}).get("provider") or "")
    return provider.split(":", 1)[1] if provider.startswith("custom:") else ""


async def _referrers_of(pid: str) -> list[str]:
    """哪些实例在引用该档案（删除防护用）。扫 apps/*/config/app.yaml。"""
    from infrastructure.config import get_project_root

    refs = []
    apps = get_project_root() / "apps"
    if not apps.exists():
        return refs
    for cfg_path in sorted(apps.glob("*/config/app.yaml")):
        try:
            import yaml
            data = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        except Exception:
            continue
        if _provider_ref(data) == pid:
            refs.append(data.get("display_name") or cfg_path.parent.parent.name)
    return refs


async def get_model_config(request: web.Request) -> web.Response:
    """GET /api/app/instances/{id}/model —— 现行生效段 + 系统级供应商档案。

    档案单一来源=local.yaml custom_providers（key 全局一份）；active=
    本实例 model.provider 引用着哪家。Key 只回布尔。
    2026-11-10 合体改造：档案带 models 型号清单；defaults=系统默认供应商/
    模型；follow_default=本实例是否跟随系统默认。
    """
    iid = request.match_info["instance_id"]
    cfg = _read_model_cfg(iid)
    model = dict(cfg.get("model") or {})
    model.pop("profiles", None)
    secrets_path = _secrets_path(iid)
    ref = _provider_ref(cfg)
    defaults = _read_system_defaults()
    profiles = []
    for pr in _read_providers():
        pname = str(pr.get("name") or "")
        entries = _norm_model_entries(pr.get("models"))
        default_name = str(pr.get("model") or "").strip()
        if default_name and not any(e["id"] == default_name for e in entries):
            entries = [{"id": default_name, "name": "", "vision": False}] + entries  # 默认型号始终在清单里
        kind = str(pr.get("kind") or "").strip()
        if kind not in ("preset", "custom"):
            kind = "custom" if str(pr.get("provider") or "") == "custom" else "preset"
        profiles.append({
            "id": pname, "label": str(pr.get("label") or pname),
            "provider": str(pr.get("provider") or ""),
            "base_url": str(pr.get("base_url") or ""),
            "name": default_name,
            "models": entries,
            "kind": kind,
            "api_mode": str(pr.get("api_mode") or "chat_completions"),
            "has_key": bool(str(pr.get("api_key") or "").strip()),
            "active": pname == ref,
            # 系统默认哪家（2026-11-10 zhp：独立默认卡退役，默认归属进供应商卡）
            "system_default": defaults.get("provider") == pname,
        })
    return web.json_response({
        "ok": True,
        "model": {
            "provider": ref or str(model.get("provider") or ""),
            "name": str(model.get("name") or ""),
            "base_url": str(model.get("base_url") or ""),
            "api_mode": str(model.get("api_mode") or "chat_completions"),
            "has_key": bool(_read_env_value(secrets_path, "LLM_API_KEY")),
            "follow_default": bool(model.get("follow_default")),
        },
        "profiles": profiles,
        "defaults": defaults,
    })


def _profile_model_ids(entry: dict) -> list:
    """档案型号清单 → id 字符串数组（dict 条目取 id，旧字符串条目原样）。

    2026-11-11 zhp"型号不在该档案清单里"实锤：11-10 合体改造把 models 升成
    dict 数组后，两处启用校验还在 str(整个 dict) 当型号名——刚配上就用不了。"""
    out = []
    for m in (entry.get("models") or []):
        mid = str((m.get("id") if isinstance(m, dict) else m) or "").strip()
        if mid:
            out.append(mid)
    return out


async def put_model_profile(request: web.Request) -> web.Response:
    """PUT /api/app/instances/{id}/model/profiles —— 新增/更新**系统级**供应商档案。

    body: {id,label,provider,base_url,name,api_mode,api_key?,models?}。写
    local.yaml custom_providers（key 全局一份）；api_key 空则保留该档案旧
    Key。id（=name）为档唯一键（幂等更新）。所有实例共享这份档案。
    2026-11-10 合体改造：models=型号清单（字符串数组，实例只能从中选用），
    name=该档案的默认型号（不在清单里会自动补进）。
    """
    data = await request.json()
    pid = str(data.get("id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{2,32}", pid):
        return web.json_response({"ok": False, "reason": "id 需 2-32 位字母数字-_"}, status=400)
    provider = str(data.get("provider") or "").strip()
    base_url = str(data.get("base_url") or "").strip().rstrip("/")
    name = str(data.get("name") or "").strip()
    if not provider or not base_url:
        return web.json_response({"ok": False, "reason": "provider / base_url 必填"}, status=400)
    # 型号清单：条目数组（id/别名 name/视觉标记 vision）；旧字符串数组自动升格。
    # 上限 64 个（防手滑塞大段文本）。默认型号不在清单会自动补进。
    # 模型名可空（2026-11-11 zhp"新增供应商失败，装不了脑子"：空=先建档，
    # 型号进卡内再加——原必填把引导话术"模型可以保存后加"直接打脸）。
    entries = _norm_model_entries(data.get("models"))[:64]
    if not name and entries:
        name = entries[0]["id"]   # 首个型号兜底为默认
    if name and not any(e["id"] == name for e in entries):
        entries = [{"id": name, "name": "", "vision": False}] + entries
    plist = _read_providers()
    old = next((p for p in plist if str(p.get("name")) == pid), None)
    kind = str(data.get("kind") or "").strip()
    if kind not in ("preset", "custom"):
        kind = str((old or {}).get("kind") or "").strip() \
            or ("custom" if provider == "custom" else "preset")
    entry = {
        "name": pid,
        "label": str(data.get("label") or "").strip() or (str(old.get("label")) if old else pid) or pid,
        "kind": kind,
        "provider": provider, "base_url": base_url, "model": name,
        "api_mode": str(data.get("api_mode") or "chat_completions"),
        "models": entries,
    }
    api_key = str(data.get("api_key") or "").strip()
    if not api_key and old:
        api_key = str(old.get("api_key") or "").strip()   # 空=保留旧 Key
    if api_key:
        entry["api_key"] = api_key
    plist = [p for p in plist if str(p.get("name")) != pid]
    plist.append(entry)
    if data.get("system_default"):
        # 设为系统默认（2026-11-10 zhp：独立默认卡退役）：默认型号永远=该卡的★，
        # 换★时前端带 system_default=true 重写，default_model 自动跟随。
        _write_providers(plist, {"provider": pid, "model": entry["model"]})
    else:
        _write_providers(plist)
    return web.json_response({"ok": True, "hint": "档案已保存（全局一份，未启用）"})


async def delete_model_profile(request: web.Request) -> web.Response:
    """DELETE .../model/profiles/{pid} —— 删**系统级**档案；被实例引用时拒绝。"""
    pid = request.match_info["pid"]
    refs = await _referrers_of(pid)
    if refs:
        return web.json_response({
            "ok": False,
            "reason": f"档案正在被使用（{'、'.join(refs)}），先让它们换一家再删",
        }, status=409)
    plist = _read_providers()
    left = [p for p in plist if str(p.get("name")) != pid]
    if len(left) == len(plist):
        return web.json_response({"ok": False, "reason": "档案不存在"}, status=404)
    # 系统默认若指着被删档案 → 一并清空（避免悬空引用让 follow_default 实例断粮）
    defaults = _read_system_defaults()
    cleared = False
    if defaults.get("provider") == pid:
        defaults = {"provider": "", "model": ""}
        cleared = True
        _write_providers(left, defaults)
    else:
        _write_providers(left)
    return web.json_response({
        "ok": True,
        "hint": "系统默认供应商已随之清空，请重新设置" if cleared else "",
    })


async def activate_model_profile(request: web.Request) -> web.Response:
    """POST .../profiles/{pid}/activate —— 实例**选用**系统档案（引用式）。

    body 可带 {"model": "<型号>"}——从该档案 models 清单里选型号（2026-11-10
    合体改造：实例不再自由填模型，只能选档案清单内的型号；缺省=档案默认）。
    写实例 model.provider=custom:<pid> + name；key 不落实例——解析器每次现读
    local.yaml，全局轮换即时跟随。
    """
    iid = request.match_info["instance_id"]
    pid = request.match_info["pid"]
    entry = next((p for p in _read_providers() if str(p.get("name")) == pid), None)
    if entry is None:
        return web.json_response({"ok": False, "reason": "档案不存在"}, status=404)
    if not str(entry.get("api_key") or "").strip():
        return web.json_response({"ok": False, "reason": "该档案还没存 Key，先填 Key 再启用"}, status=400)
    try:
        data = await request.json()
    except Exception:
        data = {}
    models = _profile_model_ids(entry)
    chosen = str((data or {}).get("model") or "").strip()
    if chosen and models and chosen not in models:
        return web.json_response({"ok": False, "reason": f"型号 {chosen} 不在该档案清单里"}, status=400)
    if not chosen:
        chosen = str(entry.get("model") or "")
    # 配置清单的视觉标记随选型落实例（2026-11-14 zhp：判定不该写死后端——
    # 清单勾「视觉」= 显式声明，auto 名单只是兜底）
    vision_capable = False
    for m in (entry.get("models") or []):
        if isinstance(m, dict) and str(m.get("id") or "") == chosen:
            vision_capable = bool(m.get("vision"))
            break
    cfg = _read_model_cfg(iid)
    model = cfg.setdefault("model", {})
    model.pop("profiles", None)          # 旧实例内嵌档案段退役
    model.pop("follow_default", None)    # 显式选用即退出跟随系统默认
    model["provider"] = f"custom:{pid}"
    model["name"] = chosen
    if vision_capable:
        model["vision_capable"] = True
    else:
        model.pop("vision_capable", None)
    model["api_mode"] = str(entry.get("api_mode") or "chat_completions")
    model.pop("base_url", None)          # 端点也归档案（实例显式 base_url 才覆盖）
    model["active_profile"] = pid        # 展示字段（前端现行标记）
    _write_model_cfg(iid, cfg)
    return web.json_response({"ok": True, "hint": "已启用——TA 下一次思考就用这家"})


async def put_model_follow_default(request: web.Request) -> web.Response:
    """PUT .../model/follow-default —— 实例改回「跟随系统默认」（2026-11-10）。

    body {"enabled": true}。置位后实例 model 段的显式 provider/name 等清空，
    引擎解析时落系统默认供应商+默认模型（infrastructure/ai/config.py）；
    系统默认没设好（缺档案或缺 Key）会被拒绝，防一开跟随就断粮。
    """
    iid = request.match_info["instance_id"]
    try:
        data = await request.json()
    except Exception:
        data = {}
    if not (data or {}).get("enabled", True):
        return web.json_response({"ok": False, "reason": "退出跟随请用 activate 显式选用"}, status=400)
    defaults = _read_system_defaults()
    dp = defaults.get("provider") or ""
    entry = next((p for p in _read_providers() if str(p.get("name")) == dp), None) if dp else None
    if entry is None:
        return web.json_response({"ok": False, "reason": "系统还没设默认供应商，先到设置→模型与凭据里设"}, status=400)
    if not str(entry.get("api_key") or "").strip():
        return web.json_response({"ok": False, "reason": f"默认供应商 {dp} 还没存 Key，先补 Key"}, status=400)
    cfg = _read_model_cfg(iid)
    model = cfg.setdefault("model", {})
    model.pop("profiles", None)
    for k in ("provider", "name", "api_mode", "base_url", "active_profile"):
        model.pop(k, None)               # 显式段全清——语义上不再有"实例自有模型"
    # 视觉声明跟随默认档案的默认型号重解析（"那边一改这边即时跟随"同理）
    dv = False
    for m in (entry.get("models") or []):
        if isinstance(m, dict) and str(m.get("id") or "") == str(defaults.get("model") or ""):
            dv = bool(m.get("vision"))
            break
    if dv:
        model["vision_capable"] = True
    else:
        model.pop("vision_capable", None)
    model["follow_default"] = True
    _write_model_cfg(iid, cfg)
    return web.json_response({"ok": True, "hint": "已跟随系统默认——TA 下一次思考就用系统默认那家"})


async def get_aux_models(request: web.Request) -> web.Response:
    """GET /api/app/system/aux-models —— 辅助模型两卡（视觉/向量）现行值。

    视觉：follow_main=图片直传主力模型（model.vision_inline != off，主力
    自带视觉时直传最省事）；关=图片以 URL 注入、模型调 image_view 看图，
    vision 三键即 image_view 的视觉后端。向量：记忆召回语义检索的
    embedding 端点（model.embeddings* 三键，消费端既有）。Key 只回布尔。
    """
    m = _read_model_section()
    return web.json_response({"ok": True, "vision": {
        "follow_main": str(m.get("vision_inline") or "auto").strip().lower() != "off",
        "model": str(m.get("vision") or ""),
        "base_url": str(m.get("vision_base_url") or ""),
        "has_key": bool(str(m.get("vision_api_key") or "").strip()),
    }, "embedding": {
        "model": str(m.get("embeddings") or ""),
        "base_url": str(m.get("embeddings_base_url") or ""),
        "has_key": bool(str(m.get("embeddings_api_key") or "").strip()),
    }})


async def put_aux_models(request: web.Request) -> web.Response:
    """PUT /api/app/system/aux-models —— 写视觉/向量辅助模型（local.yaml model 段）。

    body: {vision:{follow_main,model,base_url,api_key?}, embedding:{model,base_url,api_key?}}；
    api_key 空=保留已存。follow_main=true 时清 vision_inline 的 off 锁（回 auto）。
    注意：换 embedding 型号后向量空间会变，需删实例 memories/memory_vectors.db
    重建索引（前端解释文案带这条）。
    """
    data = await request.json()
    if not isinstance(data, dict):
        return web.json_response({"ok": False, "reason": "body 需 JSON 对象"}, status=400)
    m = _read_model_section()
    v = data.get("vision")
    if isinstance(v, dict):
        if "follow_main" in v:
            m["vision_inline"] = "auto" if v.get("follow_main") else "off"
        if "model" in v:
            m["vision"] = str(v.get("model") or "").strip()
        if "base_url" in v:
            m["vision_base_url"] = str(v.get("base_url") or "").strip().rstrip("/")
        key = str(v.get("api_key") or "").strip()
        if key:
            m["vision_api_key"] = key
    e = data.get("embedding")
    if isinstance(e, dict):
        if "model" in e:
            m["embeddings"] = str(e.get("model") or "").strip()
        if "base_url" in e:
            m["embeddings_base_url"] = str(e.get("base_url") or "").strip().rstrip("/")
        key = str(e.get("api_key") or "").strip()
        if key:
            m["embeddings_api_key"] = key
    _write_model_section(m)
    return web.json_response({"ok": True})


async def put_system_model_defaults(request: web.Request) -> web.Response:
    """PUT /api/app/system/model-defaults —— 系统级默认供应商+模型（2026-11-10）。

    body {"provider": <档案id>, "model": <型号>}。写 local.yaml 同层顶层键
    default_provider/default_model；follow_default 的实例解析时落到这里。
    """
    data = await request.json()
    pid = str(data.get("provider") or "").strip()
    model = str(data.get("model") or "").strip()
    entry = next((p for p in _read_providers() if str(p.get("name")) == pid), None)
    if entry is None:
        return web.json_response({"ok": False, "reason": "供应商档案不存在，先在上方保存档案"}, status=400)
    models = _profile_model_ids(entry)
    if not model:
        model = str(entry.get("model") or "")     # 缺省=该档案默认型号
    if model and models and model not in models:
        return web.json_response({"ok": False, "reason": f"型号 {model} 不在该档案的型号清单里"}, status=400)
    _write_providers(_read_providers(), {"provider": pid, "model": model})
    return web.json_response({"ok": True, "defaults": {"provider": pid, "model": model},
                              "hint": "系统默认已保存——「跟随系统默认」的实例即时生效"})


async def get_computer_status(request: web.Request) -> web.Response:
    """GET /api/app/computer/status —— 电脑控制能力状态（2026-11-10 系统设置配置面）。

    2026-12-21 老七件套下线后改为报 desktopctl 模块的状态：模块是否注册
    （mcp.servers 有无 desktopctl 条目）+ TCC 权限实测（纯预检不弹授权窗）
    + 工具清单与风险档位。设置页「电脑控制」卡消费。"""
    import yaml as _yaml

    from infrastructure.computer import permissions
    from infrastructure.computer import sc_picker
    from infrastructure.config import get_system_config_path

    # 模块开关 = 系统配置 mcp.servers 里有无 desktopctl 条目（总闸同语义：
    # 删条目 = 整组工具下线；模块机制"橙色停用"同模型）
    enabled = False
    try:
        p = get_system_config_path()
        servers = ((_yaml.safe_load(p.read_text(encoding="utf-8")) or {}).get("mcp") or {}).get("servers") or {}
        enabled = "desktopctl" in (servers or {})
    except Exception:
        enabled = False
    return web.json_response({
        "enabled": enabled,
        "explicit_enabled": enabled,
        "module": "desktopctl",
        "tcc": {
            "screen_recording": bool(permissions.screen_recording_trusted()),
            "accessibility": bool(permissions.accessibility_trusted()),
        },
        # macOS 15/26 新授权模型：系统设置开关不可用 → 选屏面板（面板即授权）
        "sc_picker": {
            "available": bool(sc_picker.available()),
            "stream_active": bool(sc_picker.stream_active()),
            "presenting": bool(sc_picker.presenting()),
        },
        "tools": {
            "mcp_desktopctl_screenshot": "readonly",
            "mcp_desktopctl_list_windows": "readonly",
            "mcp_desktopctl_click": "execute", "mcp_desktopctl_type": "execute",
            "mcp_desktopctl_key": "execute", "mcp_desktopctl_scroll": "execute",
            "mcp_desktopctl_activate_window": "execute",
        },
    })


async def post_computer_request_permissions(request: web.Request) -> web.Response:
    """POST /api/app/computer/request-permissions —— 弹官方 TCC 授权窗（2026-11-14）。

    屏幕录制（CGRequestScreenCaptureAccess）+ 辅助功能（AXIsProcessTrustedWithOptions
    prompt=True）未授权的各弹一次系统对话框，条目自动注册到位——免去让人类去
    系统设置列表里找（换签名后旧残骸条目极易勾错，2026-11-14 实案）。
    幂等：已授权的系统不弹、直接回 already=true。
    """
    from infrastructure.computer import permissions

    screen_already = permissions.screen_recording_trusted()
    ax_already = permissions.accessibility_trusted()
    if not screen_already:
        permissions.screen_recording_request()
    if not ax_already:
        permissions.accessibility_request()
    return web.json_response({
        "ok": True,
        "screen_recording": {"already": screen_already, "requested": not screen_already},
        "accessibility": {"already": ax_already, "requested": not ax_already},
        "hint": "弹窗点「打开系统设置」勾选 Digital Life；屏幕录制勾完需重启壳生效，辅助功能即时",
    })


async def post_computer_screen_consent(request: web.Request) -> web.Response:
    """POST /api/app/computer/screen-consent —— 弹系统选屏面板（2026-11-12）。

    macOS 15/26 屏幕录制新模型：面板本身就是授权，用户选「整个屏幕」后
    选屏流建立，desktopctl 的 screenshot 即可用。幂等：已有流不重复弹。"""
    from infrastructure.computer import sc_picker

    try:
        r = sc_picker.present_screen_picker()
        return web.json_response({"ok": True, **r})
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e)}, status=400)


async def get_attachment_raw(request: web.Request) -> web.Response:
    """GET /api/app/attachments/{aid}/raw —— 附件字节流（2026-11-10）。

    聊天窗口图片/视频/文档渲染的数据源：前端气泡按 attachments_json 的
    attachment_id 取本端点。aid 需 URL-encode（含 / 与 :）。跨实例自动扫
    （get_attachment 内建）。404=未登记或本地文件已清理。"""
    from urllib.parse import unquote

    from infrastructure.persistence.instance.attachments import get_attachment

    aid = unquote(request.match_info["attachment_id"])
    att = get_attachment(aid)
    if att is None:
        return web.json_response({"ok": False, "reason": f"附件未登记: {aid[:40]}"}, status=404)
    path = Path(att.local_path)
    if not path.is_file() and not _revive_attachment_copy(att):
        return web.json_response({"ok": False, "reason": "附件文件已不在本地（可能被清理）"}, status=404)
    web.FileResponse(path, headers={
        "Content-Type": att.mime or "application/octet-stream",
        "Cache-Control": "no-store",
    })
    return web.FileResponse(path, headers={
        "Content-Type": att.mime or "application/octet-stream",
        "Cache-Control": "no-store",
    })


_IMG_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg"}


def _revive_attachment_copy(att) -> bool:
    """附件副本被回收、原图还在 → 重新拷一份（副本只是缓存，原图才是正文）。

    附件回收（2026-12-24）会把本机产生的画面按保留期清掉；md 内联图登记时
    source_key 记的就是工作区原图的绝对路径（见 post_attachment_resolve），
    原图还在就能把副本拷回来——老对话里的图不至于因为副本到期而裂开。
    只认这一类：路径仍走 _resolve_workspace_image 三关白名单；内容按 sha256
    对账——原图已经换过的（同名不同图）不复活，宁可 404 也不给错图。
    用 copyfile 不用 copy2：新副本的修改时间就是「又一次活跃」，回收按它算。
    """
    from infrastructure.persistence.instance.attachments import RECLAIMABLE_SOURCES

    if att.source not in RECLAIMABLE_SOURCES:
        return False
    key = str(att.source_key or "")
    if not key.startswith("/"):
        return False
    try:
        target = _resolve_workspace_image(key)
        if not att.sha256 or _att_sha256(target) != att.sha256:
            return False
        dest = Path(att.local_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        import shutil as _sh

        _sh.copyfile(target, dest)
        return True
    except Exception:
        logger.info("attachment revive skipped: id=%s", att.attachment_id[:40])
        return False


def _resolve_workspace_image(path: str) -> Path:
    """md 内联图片路径白名单三关校验（2026-12-22 md 内联图片改制）。

    返回消解后的绝对路径；不满足任一关抛 HTTPBadRequest(403)/HTTPNotFound(404)，
    不做任何兜底放宽（FR-032：页面绝不按 path 自行请求，授权只在服务端）。
    三关：①resolve() 后必须落在 workspaces/ 根内（消解软链/.. 穿越）；②图片
    扩展名；③文件真实存在。
    """
    if not path or "\x00" in path:
        raise web.HTTPBadRequest(text="bad path")
    raw = Path(path)
    if not raw.is_absolute():
        raw = _project_root() / raw
    try:
        resolved = raw.resolve()
        root = (_project_root() / "workspaces").resolve()
        resolved.relative_to(root)
    except (ValueError, OSError):
        raise web.HTTPForbidden(text="path outside workspaces")
    if resolved.suffix.lower() not in _IMG_EXTS:
        raise web.HTTPForbidden(text="not an image file")
    if not resolved.is_file():
        raise web.HTTPNotFound(text="file not found")
    return resolved


async def post_attachment_resolve(request: web.Request) -> web.Response:
    """POST /api/app/attachments/resolve —— md 内联本地图片路径 → 附件 url。

    body: {path, instance_id?}。路径过 _resolve_workspace_image 三关白名单后，
    按 sha 去重登记进附件表（source="local"），回标准 raw 端点 url——页面只
    消费 url，不按 path 拼地址。instance_id 缺省落当前默认实例（与 app 路由
    同一鉴权面，无新增免鉴权口子）。
    """
    import os as _os

    from infrastructure.persistence.instance.attachments import (
        attachments_dir,
        mime_from_ext,
        register_attachment,
    )

    try:
        data = await request.json()
    except Exception:
        raise web.HTTPBadRequest(text="bad json")
    path = (data or {}).get("path") or ""
    try:
        target = _resolve_workspace_image(path)
    except web.HTTPException as e:
        logger.info("md 内联图片 resolve 拒绝：%s（%s）", path, e.reason)
        raise
    ext = target.suffix.lower().lstrip(".")
    mime = mime_from_ext(ext)
    sha = _att_sha256(target)
    iid = (data or {}).get("instance_id") or _default_attachment_instance()
    dest = attachments_dir(iid) / f"{sha[:16]}.{ext}"
    if not dest.exists():
        import shutil as _sh

        _sh.copy2(target, dest)
    att = register_attachment(
        instance_id=iid, source="local", source_key=str(target),
        mime=mime, local_path=str(dest), size_bytes=target.stat().st_size,
        sha256=sha,
    )
    return web.json_response({
        "ok": True,
        "attachment_id": att.attachment_id,
        "url": "/api/app/attachments/" + _quote_id(att.attachment_id) + "/raw",
        "name": target.name,
        "kind": "image",
    })


def _quote_id(s: str) -> str:
    from urllib.parse import quote
    return quote(s, safe="")


def _att_sha256(path: Path) -> str:
    import hashlib

    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _default_attachment_instance() -> str:
    from infrastructure.config import get_app_instance_id

    return get_app_instance_id()


async def test_model_config(request: web.Request) -> web.Response:
    """POST /api/app/instances/{id}/model/test —— 连通测试（发 1 条最小请求）。

    body: {base_url, name, api_key?, provider?}。api_key 空则用现行 LLM_API_KEY
    （测当前生效配置）；指定 profile_id 则用该档案存档 Key。
    """
    import json as _json
    import time as _t

    import httpx

    data = await request.json()
    iid = request.match_info["instance_id"]
    base_url = str(data.get("base_url") or "").strip().rstrip("/")
    name = str(data.get("name") or "").strip()
    pid = str(data.get("profile_id") or "").strip()
    if pid:
        entry = next((p for p in _read_providers() if str(p.get("name")) == pid), None)
        if entry is None:
            return web.json_response({"ok": False, "reason": "档案不存在"}, status=404)
        base_url = str(entry.get("base_url") or "").rstrip("/")
        # 模型级测试（2026-11-10 供应商卡）：body.model 指定型号；缺省=档案默认
        name = str(data.get("model") or "").strip() or str(entry.get("model") or "")
    if not base_url or not name:
        return web.json_response({"ok": False, "reason": "base_url / 模型名 必填"}, status=400)
    api_key = str(data.get("api_key") or "").strip()
    if not api_key and pid:
        api_key = next((str(p.get("api_key") or "").strip()
                        for p in _read_providers() if str(p.get("name")) == pid), "")
    if not api_key:
        api_key = _read_env_value(_secrets_path(iid), "LLM_API_KEY") or ""
    if not api_key:
        return web.json_response({"ok": False, "reason": "没有 Key（既没传，本机也没存）"}, status=400)
    url = base_url + "/chat/completions"
    t0 = _t.monotonic()
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(url, headers={"Authorization": f"Bearer {api_key}"},
                                  json={"model": name, "max_tokens": 4,
                                        "messages": [{"role": "user", "content": "回复：pong"}]})
        latency = int((_t.monotonic() - t0) * 1000)
        if r.status_code == 200:
            body = {}
            try:
                body = r.json()
            except Exception:
                pass
            sample = ""
            try:
                sample = str(((body.get("choices") or [{}])[0].get("message") or {}).get("content") or "")[:60]
            except Exception:
                pass
            return web.json_response({"ok": True, "latency_ms": latency, "sample": sample})
        detail = ""
        try:
            err = r.json()
            detail = str(err.get("error", {}).get("message") or err)[:200]
        except Exception:
            detail = r.text[:200]
        return web.json_response({"ok": False, "status": r.status_code, "latency_ms": latency,
                                  "reason": f"HTTP {r.status_code}: {detail}"})
    except Exception as exc:  # noqa: BLE001 — 连不上/超时原样带回
        return web.json_response({"ok": False, "reason": str(exc)[:200],
                                  "latency_ms": int((_t.monotonic() - t0) * 1000)})


_DOC_EXTS = {".md", ".txt"}


def _doc_path(iid: str, name: str) -> Path | None:
    """实例工作区内文档的安全解析：只允许单层文件名，白名单后缀。"""
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        return None
    p = _docs_root(iid) / name
    if p.suffix.lower() not in _DOC_EXTS:
        return None
    return p


def _docs_root(iid: str) -> Path:
    from infrastructure.config import get_workspace_dir

    return get_workspace_dir(iid, only_probe=True)


async def get_docs(request: web.Request) -> web.Response:
    """GET /api/app/instances/{id}/docs —— 工作区文档列表（md/txt，只读）。

    文档 tab 数据源（2026-11-04）：名字/大小/修改时间，按修改时间倒序。
    """
    iid = request.match_info["instance_id"]
    root = _docs_root(iid)
    items = []
    try:
        if root.is_dir():
            for p in sorted(root.iterdir()):
                if not p.is_file() or p.suffix.lower() not in _DOC_EXTS:
                    continue
                st = p.stat()
                import time as _t

                items.append({
                    "name": p.name,
                    "size": st.st_size,
                    "mtime": int(st.st_mtime * 1000),
                    "mtime_hm": _t.strftime("%m-%d %H:%M", _t.localtime(st.st_mtime)),
                })
        items.sort(key=lambda x: -x["mtime"])
    except Exception as exc:
        return web.json_response({"ok": False, "reason": str(exc), "docs": []}, status=500)
    return web.json_response({"ok": True, "root": str(root), "docs": items})


def _int_q(request: web.Request, key: str, default: int) -> int:
    """query int 解析（非法回默认）。"""
    try:
        return int(request.query.get(key, str(default)))
    except (TypeError, ValueError):
        return default


async def get_calendar(request: web.Request) -> web.Response:
    """GET /api/app/instances/{id}/calendar?days=7&offset=0 —— 日程视图数据。

    时间网格视图数据源（specs/mac-app-schedule-feishu-view.md F01-F04）：
    区间 = 从 (今天+offset) 起days天；薄壳只做参数解析与实例上下文，
    块投影在 domain.lifecycle.calendar_view。sessions 起止为北京 ISO。
    """
    iid = request.match_info["instance_id"]
    days = _int_q(request, "days", 7)
    offset = _int_q(request, "offset", 0)
    token, reset = _ctx_instance_scope(iid)
    try:
        from datetime import datetime, timedelta

        from domain.lifecycle.clock import BEIJING
        from domain.lifecycle.calendar_view import read_calendar

        base = datetime.now(BEIJING).replace(hour=0, minute=0, second=0, microsecond=0)
        start = base + timedelta(days=offset)
        data = read_calendar(start, start + timedelta(days=days))
        data["ok"] = True
    except Exception as exc:
        return web.json_response({"ok": False, "reason": str(exc)}, status=500)
    finally:
        reset(token)
    return web.json_response(data)


async def post_calendar_event(request: web.Request) -> web.Response:
    """POST /api/app/instances/{id}/calendar/events —— 新建日程（飞书式入口+拖选共用）。

    Body {fire_at, title, note?, repeat?}：
    - repeat 缺省/"once" → timers（kind="timer"），到点走既有唤醒管道；
    - repeat="daily" → routines.yaml 每日作息（zhp 2026-11-07："闹钟事件或者作息，
      取决于做了啥怎么填写的"），今天已生成行同步刷新。
    """
    iid = request.match_info["instance_id"]
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "reason": "invalid JSON"}, status=400)
    token, reset = _ctx_instance_scope(iid)
    try:
        from domain.lifecycle.calendar_view import create_human_event, create_routine

        rep = str(data.get("repeat") or "once")
        hhmm = str(data.get("time") or "")
        if not hhmm:
            fire = str(data.get("fire_at") or "")
            hhmm = fire[11:16] if len(fire) >= 16 else fire
        if rep == "daily":
            result = create_routine(
                title=str(data.get("title") or ""),
                time_hhmm=hhmm,
                note=str(data.get("note") or ""),
                recurrence="daily",
            )
        elif rep == "weekly":
            # days="mon,fri"（周几逗号串，与 routine_scheduler._matches_today 同语义）
            result = create_routine(
                title=str(data.get("title") or ""),
                time_hhmm=hhmm,
                note=str(data.get("note") or ""),
                recurrence=str(data.get("days") or ""),
            )
        elif rep == "monthly":
            result = create_routine(
                title=str(data.get("title") or ""),
                time_hhmm=hhmm,
                note=str(data.get("note") or ""),
                recurrence="monthly",
                monthday=data.get("monthday"),
            )
        else:
            result = create_human_event(
                fire_at=str(data.get("fire_at") or ""),
                title=str(data.get("title") or ""),
                note=str(data.get("note") or ""),
            )
    except Exception as exc:
        return web.json_response({"ok": False, "reason": str(exc)}, status=500)
    finally:
        reset(token)
    return web.json_response(result, status=200 if result.get("ok") else 400)


async def post_calendar_routine(request: web.Request) -> web.Response:
    """POST /api/app/instances/{id}/calendar/routines —— 作息本体维护。

    Body {action:"update"|"delete", schedule_id, fire_at?, title?, note?}；
    fire_at 在 update 里取 HH:MM（每日时间）。薄壳只转发，规则在域层。
    """
    iid = request.match_info["instance_id"]
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "reason": "invalid JSON"}, status=400)
    action = str(data.get("action") or "")
    sid = str(data.get("schedule_id") or "").strip()
    if not sid:
        return web.json_response({"ok": False, "reason": "schedule_id 必填"}, status=400)
    token, reset = _ctx_instance_scope(iid)
    try:
        from domain.lifecycle.calendar_view import delete_routine, update_routine

        if action == "update":
            hhmm = str(data.get("time") or "")
            if not hhmm:
                fire = str(data.get("fire_at") or "")
                hhmm = fire[11:16] if len(fire) >= 16 else ""
            result = update_routine(
                sid,
                time_hhmm=hhmm or None,
                title=data.get("title"),
                note=data.get("note"),
                recurrence=data.get("recurrence"),
                monthday=data.get("monthday"),
            )
        elif action == "delete":
            result = delete_routine(sid)
        else:
            return web.json_response({"ok": False, "reason": f"未知动作 {action}"}, status=400)
    except Exception as exc:
        return web.json_response({"ok": False, "reason": str(exc)}, status=500)
    finally:
        reset(token)
    return web.json_response(result, status=200 if result.get("ok") else 400)


async def patch_calendar_event(request: web.Request) -> web.Response:
    """PATCH /api/app/instances/{id}/calendar/events/{tid} —— 改事件（挪时间/改文）。

    zhp 拍板②：解耦的，本质是写入内容，都可以改（含 agent 自排的 timer）。
    """
    iid = request.match_info["instance_id"]
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "reason": "invalid JSON"}, status=400)
    try:
        tid = int(request.match_info["tid"])
    except ValueError:
        return web.json_response({"ok": False, "reason": "tid 非法"}, status=400)
    token, reset = _ctx_instance_scope(iid)
    try:
        from domain.lifecycle.calendar_view import update_event

        result = update_event(
            tid,
            fire_at=data.get("fire_at"),
            title=data.get("title"),
            note=data.get("note"),
        )
    except Exception as exc:
        return web.json_response({"ok": False, "reason": str(exc)}, status=500)
    finally:
        reset(token)
    return web.json_response(result, status=200 if result.get("ok") else 400)


async def delete_calendar_event(request: web.Request) -> web.Response:
    """DELETE /api/app/instances/{id}/calendar/events/{tid} —— 删事件。"""
    iid = request.match_info["instance_id"]
    try:
        tid = int(request.match_info["tid"])
    except ValueError:
        return web.json_response({"ok": False, "reason": "tid 非法"}, status=400)
    token, reset = _ctx_instance_scope(iid)
    try:
        from domain.lifecycle.calendar_view import delete_event

        result = delete_event(tid)
    except Exception as exc:
        return web.json_response({"ok": False, "reason": str(exc)}, status=500)
    finally:
        reset(token)
    return web.json_response(result, status=200 if result.get("ok") else 404)


async def get_doc_content(request: web.Request) -> web.Response:
    """GET /api/app/instances/{id}/docs/content?name=SCRATCHPAD.md —— 读单篇正文。"""
    iid = request.match_info["instance_id"]
    name = str(request.query.get("name") or "")
    p = _doc_path(iid, name)
    if p is None:
        return web.json_response({"ok": False, "reason": "非法文件名"}, status=400)
    if not p.is_file():
        return web.json_response({"ok": False, "reason": "文件不存在"}, status=404)
    try:
        text = p.read_text(encoding="utf-8", errors="replace")[:200_000]
    except Exception as exc:
        return web.json_response({"ok": False, "reason": str(exc)}, status=500)
    return web.json_response({"ok": True, "name": p.name, "content": text})


async def post_client_log(request: "web.Request") -> "web.Response":
    """壳 webview 前端异常上报（window.onerror/unhandledrejection）。

    2026-11-05 抽屉双开排查：同一页面在浏览器互斥正常、壳里双开——
    嫌疑=壳 TAURI 分支的 JS 异常中断了后续 handler 绑定。前端把 error
    事件 POST 到这里落引擎日志，复现一次即可拿到真凶。无状态仅落盘。
    """
    try:
        d = await request.json()
    except Exception:
        d = {}
    import logging as _lg

    _lg.getLogger("web.client").warning(
        "client-js: %s %s",
        str(d.get("kind") or "error")[:20],
        str(d.get("msg") or "")[:300],
    )
    return web.json_response({"ok": True})


async def get_alerts(request: "web.Request") -> "web.Response":
    """引擎故障告警（2026-12-08 zhp：预算/LLM/TTS/ASR 异常要有地方看见）。

    按 kind 聚合的最近窗口告警；壳告警条轮询消费。读失败返回空表不 500
    （告警面自身故障不该在页面上炸出第二层故障）。"""
    try:
        max_age_s = int(request.query.get("max_age_s", "3600"))
    except (ValueError, TypeError):
        max_age_s = 3600
    from infrastructure.observability.alerts import recent_alerts

    return web.json_response({"ok": True, "alerts": recent_alerts(max_age_s=max_age_s)})


def add_app_config_routes(app) -> None:
    app.router.add_post("/internal/client-log", post_client_log)
    app.router.add_get("/api/app/instances/{instance_id}/persona", get_persona)
    app.router.add_put("/api/app/instances/{instance_id}/persona", put_persona)
    app.router.add_put("/api/app/instances/{instance_id}/meta", put_meta)
    app.router.add_get("/api/app/instances/{instance_id}/vision-follow", get_vision_follow)
    app.router.add_put("/api/app/instances/{instance_id}/vision-follow", put_vision_follow)
    app.router.add_post("/api/app/instances/{instance_id}/avatar", post_avatar)
    app.router.add_get("/api/app/instances/{instance_id}/avatar", get_avatar)
    app.router.add_get("/api/app/instances/{instance_id}/secrets", get_secrets_status)
    app.router.add_get("/api/app/instances/{instance_id}/docs", get_docs)
    app.router.add_get("/api/app/instances/{instance_id}/docs/content", get_doc_content)
    app.router.add_get("/api/app/instances/{instance_id}/calendar", get_calendar)
    app.router.add_post("/api/app/instances/{instance_id}/calendar/events", post_calendar_event)
    app.router.add_post("/api/app/instances/{instance_id}/calendar/routines", post_calendar_routine)
    app.router.add_patch(
        "/api/app/instances/{instance_id}/calendar/events/{tid}", patch_calendar_event
    )
    app.router.add_delete(
        "/api/app/instances/{instance_id}/calendar/events/{tid}", delete_calendar_event
    )
    app.router.add_put("/api/app/instances/{instance_id}/secrets", put_secrets)
    app.router.add_get("/api/app/instances/{instance_id}/model", get_model_config)
    app.router.add_put("/api/app/instances/{instance_id}/model/profiles", put_model_profile)
    app.router.add_delete("/api/app/instances/{instance_id}/model/profiles/{pid}", delete_model_profile)
    app.router.add_post("/api/app/instances/{instance_id}/model/profiles/{pid}/activate", activate_model_profile)
    app.router.add_put("/api/app/instances/{instance_id}/model/follow-default", put_model_follow_default)
    app.router.add_post("/api/app/instances/{instance_id}/model/test", test_model_config)
    app.router.add_put("/api/app/system/model-defaults", put_system_model_defaults)
    app.router.add_get("/api/app/system/aux-models", get_aux_models)
    app.router.add_put("/api/app/system/aux-models", put_aux_models)
    app.router.add_get("/api/app/computer/status", get_computer_status)
    app.router.add_post("/api/app/computer/request-permissions", post_computer_request_permissions)
    app.router.add_post("/api/app/computer/screen-consent", post_computer_screen_consent)
    app.router.add_get("/api/app/attachments/{attachment_id}/raw", get_attachment_raw)
    # md 内联本地图片 resolve（2026-12-22：md 写本地路径即可出图，服务端白名单校验）
    app.router.add_post("/api/app/attachments/resolve", post_attachment_resolve)
    app.router.add_get("/api/app/instances/{instance_id}/event-subscriptions", get_event_subscriptions)
    app.router.add_put("/api/app/instances/{instance_id}/event-subscriptions", put_event_subscriptions)
    app.router.add_get("/api/app/conversations", get_conversations)
    # 引擎告警中心（2026-12-08 zhp：故障必须告出来，壳告警条轮询此口）
    app.router.add_get("/api/alerts", get_alerts)
    # 群聊通道（静态段 /groups 无变量竞争；messages 必须先于 /{gid} 类变量路由成组注册）
    app.router.add_post("/api/app/groups", post_app_groups)
    app.router.add_delete("/api/app/groups/{gid}", delete_app_group)
    app.router.add_get("/api/app/groups/{gid}/messages", get_group_messages)
    app.router.add_post("/api/app/groups/{gid}/messages", post_group_messages)
    app.router.add_post("/api/app/groups/{gid}/policy", post_group_policy)
    # 群设置（2026-11-09 群房配置面板：名/成员/成员响应策略三维）
    app.router.add_put(f"/api/app/groups/{{gid}}", put_group_settings)
    app.router.add_post(f"/api/app/groups/{{gid}}/members", post_group_member)
    app.router.add_delete(f"/api/app/groups/{{gid}}/members/{{iid}}", delete_group_member)
    app.router.add_get("/api/app/instances/{instance_id}/tools", get_instance_tools)
    app.router.add_get("/api/app/instances/{instance_id}/llm-dumps", get_instance_llm_dumps)
    app.router.add_get("/api/app/instances/{instance_id}/llm-dump", get_instance_llm_dump)
    app.router.add_put("/api/app/instances/{instance_id}/tools", put_instance_tools)
    app.router.add_put("/api/app/instances/{instance_id}/skills/{name}", put_instance_skill)
    app.router.add_get("/api/app/instances/{instance_id}/skills/{name}", get_instance_skill_content)
    app.router.add_delete("/api/app/instances/{instance_id}/skills/{name}", delete_instance_skill)
    app.router.add_post("/api/app/instances/{instance_id}/skills/upload", upload_instance_skill)
    app.router.add_get("/api/app/instances/{instance_id}/wake-words", get_wake_words)
    app.router.add_put("/api/app/instances/{instance_id}/wake-words", put_wake_words)
    app.router.add_get("/api/app/instances/{instance_id}/identity", get_identity)
    app.router.add_put("/api/app/instances/{instance_id}/identity", put_identity)
    app.router.add_get("/api/app/instances/{instance_id}/security-policy", get_security_policy)
    app.router.add_get("/api/app/instances/{instance_id}/auth-requests", get_auth_requests)
    app.router.add_post("/api/app/instances/{instance_id}/auth-requests/{req_id}/decide", post_auth_decision)
    app.router.add_put("/api/app/instances/{instance_id}/security-policy", put_security_policy)
    app.router.add_get("/api/app/instances/{instance_id}/tts-reply", get_tts_reply)
    app.router.add_put("/api/app/instances/{instance_id}/tts-reply", put_tts_reply)
    app.router.add_get("/api/app/instances/{instance_id}/custom-tools", get_custom_tools)
    app.router.add_put("/api/app/instances/{instance_id}/custom-tools/{name}", put_custom_tool)
    app.router.add_delete("/api/app/instances/{instance_id}/custom-tools/{name}", delete_custom_tool)
    # 实例级事件模板覆写（2026-11-11 zhp：实例生效则全局不生效）
    app.router.add_get("/api/app/instances/{instance_id}/event-templates", get_instance_event_templates)
    app.router.add_put("/api/app/instances/{instance_id}/event-templates/{type_id}", put_instance_event_template)
    # 出生引导（2026-11-11 zhp 对话式引导）
    # 出生引导端点（/api/app/onboarding/card_done|birth）已随对话式引导退役
    # （2026-11-11 zhp「新手引导=两页提示卡」；表单卡消费方=壳 obCard 渲染
    # 同日拆除）。回滚看 git。
    app.router.add_get("/api/app/voiceprint", get_voiceprint)
    app.router.add_put("/api/app/voiceprint", put_voiceprint)
    app.router.add_post("/api/app/voiceprint/manage", post_voiceprint_manage)
    # 实例上下文（联系人/最近经历/记忆认知 · 产品面 tab）
    app.router.add_get("/api/app/instances/{instance_id}/context/contacts", get_context_contacts)
    app.router.add_post(
        "/api/app/instances/{instance_id}/context/contacts/manage", post_context_contacts_manage)
    app.router.add_get("/api/app/instances/{instance_id}/context/experience", get_context_experience)
    app.router.add_get("/api/app/instances/{instance_id}/context/cognition", get_context_cognition)
    app.router.add_post(
        "/api/app/instances/{instance_id}/context/cognition/manage", post_context_cognition_manage)

    # context API 响应禁缓存（2026-11-06 zhp 实测：无 no-store 时浏览器启发式
    # 缓存会让改名/删除后仍显示旧列表）——on_response_prepare 一处管全部 context 端点
    async def _ctx_no_store(request: web.Request, response: web.StreamResponse) -> None:
        if "/context/" in request.path:
            response.headers["Cache-Control"] = "no-store"

    app.on_response_prepare.append(_ctx_no_store)
    app.router.add_get("/api/app/hotwords", get_hotwords)
    app.router.add_get("/api/app/metrics", get_metrics)
    app.router.add_get("/api/app/token_stats", get_token_stats)


# ── 系统设置（刀2 第二批：声纹库 / 纠错对只读 / 引擎健康）──────────────

def _voice_sense_yaml() -> Path:
    return _project_root() / "config" / "voice_sense.yaml"


def _default_instance() -> str:
    try:
        from application.api.voice_ws_routes import _default_web_voice_instance
        return _default_web_voice_instance()
    except Exception:
        return ""


async def get_conversations(request: web.Request) -> web.Response:
    """GET /api/app/conversations —— 侧栏会话混排（2026-11-06 ⑪）。

    单一来源：单聊=实例注册表 + 各实例 state.db conversation_log 末条；
    群聊=app 群通道注册表（domain/app_groups，data/groups.json）+ 任一
    成员库 conversation_id=app:group:<gid> 末条。壳侧一次 fetch 渲染整列，
    排序键 last_at 降序（specs/mac-app-sidebar-conversations）。
    """
    import sqlite3

    from infrastructure.config import (
        _load_registry,  # type: ignore[attr-defined]
        get_instance_state_db_path,
        is_instance_active,
    )

    convs: list[dict] = []
    registry = _load_registry() or {}
    for iid, meta in registry.items():
        meta = meta if isinstance(meta, dict) else {}
        last_text, last_at = "", ""
        try:
            db = get_instance_state_db_path(iid)
            if db.exists():
                # 2026-12-08 账本归一：对话账本=messages.db（messages 表）
                from domain.messages import messages_db_path

                mdb = messages_db_path(iid)
                if mdb.exists():
                    conn = sqlite3.connect(f"file:{mdb}?mode=ro", uri=True)
                    try:
                        # 单聊行预览=内部 IM（voice 通道；2026-11-07 zhp 定案：壳
                        # 是内部 IM，飞书私聊在飞书看）——与对话框渲染严格一致；
                        # 群消息逐成员落全量账本，也必须排除
                        row = conn.execute(
                            "SELECT text, ts FROM messages "
                            "WHERE platform='voice' "
                            "ORDER BY ts DESC, id DESC LIMIT 1"
                        ).fetchone()
                    finally:
                        conn.close()
                    if row:
                        last_text, last_at = str(row[0] or ""), str(row[1] or "")
        except Exception:  # noqa: BLE001 — 单实例读取失败只少一条摘要
            pass
        convs.append({
            "type": "direct",
            "id": iid,
            "name": meta.get("display_name") or iid[:8],
            "active": is_instance_active(iid),
            "last_text": last_text[:60],
            "last_at": last_at,
        })
    try:
        from domain.app_groups import list_groups
        from domain.messages import group_channel_id, messages_db_path

        for g in list_groups():
            members = [str(m) for m in (g.get("members") or [])]
            lm = _group_last_message(
                group_channel_id(g.get("gid") or ""), members,
                messages_db_path,
            ) or {}
            who = lm.get("sender_name") or ""
            convs.append({
                "type": "group",
                "id": g.get("gid") or "",
                "name": g.get("name") or "",
                "members_n": len(members),
                "members": _group_members_view(g),   # 成员名单（id + 名字）：侧栏拼群头像用（2026-12-18）
                "last_text": (f"{who}：{lm.get('text') or ''}" if who
                              else lm.get("text") or "")[:60],
                "last_at": lm.get("created_at") or g.get("created_at") or "",
            })
    except Exception:  # noqa: BLE001 — 群目录缺失=无群聊项
        pass
    convs.sort(key=lambda c: c["last_at"] or "", reverse=True)
    return web.json_response({"ok": True, "conversations": convs})


def _group_last_message(chan: str, members: list[str], db_path_fn) -> dict | None:
    """群通道末条消息：读第一个有该通道账本的成员库（消息逐成员落全量，
    任一成员库都是完整流）。2026-12-08 账本归一：账本=messages.db。"""
    import sqlite3

    for iid in members:
        try:
            db = db_path_fn(iid)
            if not db or not db.exists():
                continue
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                row = conn.execute(
                    "SELECT text, ts, sender_name FROM messages "
                    "WHERE chat_id=? ORDER BY ts DESC, id DESC LIMIT 1",
                    (chan,),
                ).fetchone()
            finally:
                conn.close()
            if row:
                return {"text": str(row[0] or ""), "created_at": str(row[1] or ""),
                        "sender_name": str(row[2] or "")}
        except Exception:  # noqa: BLE001 — 单成员库失败换下一个
            continue
    return None


# ── 群聊通道 API（2026-11-06 zhp：群=通道，复刻单聊通道逻辑）──────────
# 群目录账本=domain/app_groups（data/groups.json）；消息账本=各成员实例
# messages.db（chat_id=app:group:<gid>, chat_type=group；2026-12-08 归一）。
# 人类群消息=逐成员走通道统一入口 submit_voice_channel_message（落账+唤醒
# 一件管完，与单聊同构）；agent 回群走 express channel=app:group:<gid>。


def _group_members_view(group: dict) -> list[dict]:
    from infrastructure.config import get_instance_display_name

    return [{"id": m, "name": get_instance_display_name(m)}
            for m in (group.get("members") or [])]


async def post_app_groups(request: web.Request) -> web.Response:
    """POST /api/app/groups —— 建群（成员=已注册实例 id）。"""
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "reason": "invalid JSON"}, status=400)
    try:
        from domain.app_groups import create_group

        group = create_group(
            name=str(data.get("name") or ""),
            members=list(data.get("members") or []),
            creator=str(data.get("creator") or ""),
        )
    except ValueError as exc:
        return web.json_response({"ok": False, "reason": str(exc)}, status=400)
    except Exception as exc:
        return web.json_response({"ok": False, "reason": str(exc)}, status=500)
    return web.json_response({"ok": True, "group": {
        "id": group["gid"], "name": group["name"],
        "members": _group_members_view(group),
    }})


async def delete_app_group(request: web.Request) -> web.Response:
    """DELETE /api/app/groups/{gid} —— 删群目录（各成员消息账本保留）。"""
    from domain.app_groups import delete_group

    gid = request.match_info["gid"]
    if not delete_group(gid):
        return web.json_response({"ok": False, "reason": "群不存在"}, status=404)
    return web.json_response({"ok": True})


async def get_group_messages(request: web.Request) -> web.Response:
    """GET /api/app/groups/{gid}/messages —— 群房消息流（读成员库全量）。"""
    import sqlite3

    from domain.app_groups import get_group
    from domain.messages import group_channel_id, messages_db_path

    gid = request.match_info["gid"]
    group = get_group(gid)
    if not group:
        return web.json_response({"ok": False, "reason": "群不存在"}, status=404)
    try:
        limit = max(1, min(int(request.query.get("limit", "200")), 500))
    except ValueError:
        limit = 200
    chan = group_channel_id(gid)
    rows: list[dict] = []
    rows_member = ""
    for iid in [str(m) for m in (group.get("members") or [])]:
        db = messages_db_path(iid)
        if not db or not db.exists():
            continue
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                # 2026-12-08 账本归一：消息账本=messages.db messages 表；
                # attachments_json/format 列随归一必在（PRAGMA 回退保留防旧库）
                cols = {r[1] for r in conn.execute("PRAGMA table_info(messages)").fetchall()}
                sel = ["direction", "text", "sender_name", "ts AS created_at"]
                if "attachments_json" in cols:
                    sel.append("attachments_json")
                if "format" in cols:
                    sel.append("format")
                cur = conn.execute(
                    f"SELECT {', '.join(sel)} FROM messages "
                    "WHERE chat_id=? ORDER BY ts DESC, id DESC LIMIT ?",
                    (chan, limit),
                )
                keys = ["direction", "text", "sender_name", "created_at"] + sel[4:]
                rows = [dict(zip(keys, r)) for r in cur.fetchall()]
            finally:
                conn.close()
            if rows:
                rows_member = iid
                break
        except Exception:  # noqa: BLE001 — 单成员库失败换下一个
            continue
    rows.reverse()  # 前端要时间正序
    # 007 切片A（US5-7）：群房与单聊同一显示规则——投影成 MessageView
    # （format/attachments 键省略规则、提示行确定性求逆与 channel_history
    # 严格同构）。附件视图按「有完整流的那个成员」的 uploads 解析 url。
    if rows:
        import json as _json

        from domain.messages.rich_content import attachment_views, strip_attachment_hint

        _views: list[dict] = []
        for r in rows:
            try:
                _atts = _json.loads(r.get("attachments_json") or "[]")
                if not isinstance(_atts, list):
                    _atts = []
            except Exception:
                _atts = []
            _fmt = str(r.get("format") or "").strip()
            _text = r.get("text") or ""
            item = {
                "direction": r.get("direction"),
                "text": _text,
                "sender_name": r.get("sender_name") or "",
                "created_at": r.get("created_at") or "",
            }
            if _atts:
                item["text"] = strip_attachment_hint(_text, _atts)
                item["attachments"] = attachment_views(_atts, rows_member)
            if _fmt:
                item["format"] = _fmt
                if "attachments" not in item:
                    item["attachments"] = []   # format 非空的行 attachments 必有
            _views.append(item)
        rows = _views
    policies = {}
    try:
        from domain.app_groups import policy_for_member

        for iid in [str(m) for m in (group.get("members") or [])]:
            policies[iid] = policy_for_member(iid, gid)
    except Exception:
        pass
    return web.json_response({"ok": True, "group": {
        "id": gid, "name": group.get("name") or "",
        "members": _group_members_view(group),
        "policies": policies,
    }, "messages": rows})


async def put_group_settings(request: web.Request) -> web.Response:
    """PUT /api/app/groups/{gid} —— 群设置：改名。Body: {name}。"""
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "reason": "invalid JSON"}, status=400)
    name = str(data.get("name") or "").strip()
    gid = request.match_info["gid"]
    try:
        from domain.app_groups import rename_group
        g = rename_group(gid, name)
    except ValueError as exc:
        return web.json_response({"ok": False, "reason": str(exc)}, status=400)
    if not g:
        return web.json_response({"ok": False, "reason": "群不存在"}, status=404)
    return web.json_response({"ok": True, "name": g.get("name")})


async def post_group_member(request: web.Request) -> web.Response:
    """POST /api/app/groups/{gid}/members —— 拉实例进群。Body: {instance_id}。"""
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "reason": "invalid JSON"}, status=400)
    gid = request.match_info["gid"]
    iid = str(data.get("instance_id") or "").strip()
    try:
        from domain.app_groups import add_group_member
        g = add_group_member(gid, iid)
    except ValueError as exc:
        return web.json_response({"ok": False, "reason": str(exc)}, status=400)
    if not g:
        return web.json_response({"ok": False, "reason": "群不存在"}, status=404)
    return web.json_response({"ok": True, "members": g.get("members")})


async def delete_group_member(request: web.Request) -> web.Response:
    """DELETE /api/app/groups/{gid}/members/{iid} —— 移出成员（至少留一个）。"""
    gid = request.match_info["gid"]
    iid = request.match_info["iid"]
    try:
        from domain.app_groups import remove_group_member
        g = remove_group_member(gid, iid)
    except ValueError as exc:
        return web.json_response({"ok": False, "reason": str(exc)}, status=400)
    if not g:
        return web.json_response({"ok": False, "reason": "群不存在"}, status=404)
    return web.json_response({"ok": True, "members": g.get("members")})


async def post_group_policy(request: web.Request) -> web.Response:
    """POST /api/app/groups/{gid}/policy —— 设置成员对群的响应策略。

    Body {"instance_id": iid, "policy": "all"|"mentioned"|"none"}。
    策略维护在该成员自己库的联系人窗口档案（chats.group_policy）；
    即刻生效于**之后**进来的消息（zhp：调整为被唤醒后，后进来的才唤醒他）。
    """
    from domain.app_groups import get_group, set_member_policy

    gid = request.match_info["gid"]
    group = get_group(gid)
    if not group:
        return web.json_response({"ok": False, "reason": "群不存在"}, status=404)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "reason": "invalid JSON"}, status=400)
    iid = str(data.get("instance_id") or "").strip()
    policy = str(data.get("policy") or "").strip().lower()
    if iid not in [str(m) for m in (group.get("members") or [])]:
        return web.json_response({"ok": False, "reason": "该实例不在群内"}, status=400)
    try:
        set_member_policy(iid, gid, policy)
    except ValueError as exc:
        return web.json_response({"ok": False, "reason": str(exc)}, status=400)
    except Exception as exc:
        return web.json_response({"ok": False, "reason": str(exc)}, status=500)
    return web.json_response({"ok": True, "instance_id": iid, "policy": policy})


async def post_group_messages(request: web.Request) -> web.Response:
    """POST /api/app/groups/{gid}/messages —— 人类在群房发言。

    复刻单聊通道逻辑：逐成员走通道统一入口 submit_voice_channel_message
    （channel_id=app:group:<gid>），落账（chat_type=group 由通道派生）与
    唤醒一件管完；是否唤醒按各成员响应策略（联系人 chats.group_policy）：
    全部查看=每条触发（窗口=emit 防抖合批）、被艾特查看=默认、不查看=只进账本。
    """
    from domain.app_groups import get_group, member_context, policy_for_member
    from domain.messages import group_channel_id
    from domain.lifecycle.voice_channel import submit_voice_channel_message

    gid = request.match_info["gid"]
    group = get_group(gid)
    if not group:
        return web.json_response({"ok": False, "reason": "群不存在"}, status=404)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "reason": "invalid JSON"}, status=400)
    text = str(data.get("text") or "").strip()
    if not text:
        return web.json_response({"ok": False, "reason": "text is required"}, status=400)
    sender_name = str(data.get("sender_name") or "zhp").strip() or "zhp"
    # 附件与私聊完全同构（2026-11-10 zhp 拍板）：[{path,name,kind}] 原样透传
    # submit（落账 attachments_json→群房气泡附件卡渲染）
    atts = data.get("attachments") if isinstance(data.get("attachments"), list) else None
    chan = group_channel_id(gid)
    results = []
    for iid in [str(m) for m in (group.get("members") or [])]:
        try:
            ctx = member_context(
                group=group, channel=chan, sender_name=sender_name,
                member_id=iid, text=text,
                reply_how=(f"要在群里回应请用 send_message，channel={chan}"
                           "（群里所有成员都能看到）"),
            )
            pol = policy_for_member(iid, gid)
            do_emit = pol == "all" or (pol == "mentioned" and ctx.get("mentioned"))
            r = submit_voice_channel_message(
                instance_id=iid, text=text, media="text", channel_id=chan,
                sender_id="zhp", sender_name=sender_name,
                extra_payload=ctx,
                attachments=atts,
                emit=do_emit,
            )
        except Exception as exc:
            r = {"inserted": False, "event_id": 0, "error": str(exc)}
        results.append({"instance_id": iid, **r})
    return web.json_response({"ok": True, "results": results})


async def get_voiceprint(request: web.Request) -> web.Response:
    import os
    enabled = True
    if os.getenv("DL_VOICEPRINT_OFF"):
        enabled = False
    else:
        try:
            import yaml
            cfg = yaml.safe_load(_voice_sense_yaml().read_text(encoding="utf-8")) or {}
            v = (cfg.get("web_voice") or {}).get("voiceprint_enabled")
            if v is False:
                enabled = False
        except Exception:
            pass
    speakers = []
    try:
        from infrastructure.perception.speaker_registry import SpeakerRegistry
        reg = SpeakerRegistry(_default_instance() or "default")
        for sid, prof in getattr(reg, "_profiles", {}).items():
            speakers.append({
                "speaker_id": sid,
                "label": getattr(prof, "label", "") or sid,
                "anchors": len(getattr(prof, "anchors", []) or []),
                "anchor_max": getattr(type(prof), "ANCHOR_MAX", 8),
                "role": getattr(prof, "role", "unknown"),
                "count": getattr(prof, "count", 0),
                "last_seen": getattr(prof, "last_seen", 0.0),
                "is_agent": sid == "agent_tts",
            })
        speakers.sort(key=lambda x: (0 if x["is_agent"] else (1 if x["role"] == "user" else 2),
                                     -x.get("last_seen", 0)))
    except Exception:
        pass
    return web.json_response({"ok": True, "enabled": enabled, "speakers": speakers})


# ════════════════════════════════════════════════════════════════════════════
# 实例上下文（2026-11-06 · zhp：联系人/最近经历/记忆认知进产品面 tab）
# 只读为主，需要编辑的能编辑（联系人改名/删除）；账本全部复用既有：
# contacts=domain.contacts、经历=conversation_log、认知=chunks(phase=cognition)。
# 手编认知明确不做（模型自维护领域）。跨库铁律：端点内 set/reset instance var。
# ════════════════════════════════════════════════════════════════════════════

def _ctx_instance_scope(instance_id: str):
    """ContextVar 包装（跨库教训：只设生命周期 var 不够，端点入口必须成对）。"""
    from infrastructure.config import reset_current_instance_id, set_current_instance_id

    token = set_current_instance_id(instance_id)
    return token, reset_current_instance_id


async def get_context_contacts(request: web.Request) -> web.Response:
    """GET /api/app/instances/{id}/context/contacts —— TA 认识的人 + 通道窗口。

    两层结构（2026-11-07 zhp 对齐控制台 Social Relations）：①人（contacts
    +contact_ids 通道标识）；②窗口（chats 档案：OC=chat_id，自动建档只读，
    回复消息按 chat_id 归属）。
    """
    iid = request.match_info["instance_id"]
    token, reset = _ctx_instance_scope(iid)
    try:
        from domain.contacts import (
            ensure_schema, enrich_last_inbound, list_chats, list_contacts,
        )

        ensure_schema()
        contacts = enrich_last_inbound(list_contacts() or [])
        chats = list_chats(limit=40)
    except Exception as exc:
        return web.json_response({"ok": False, "reason": str(exc)}, status=500)
    finally:
        reset(token)
    return web.json_response({"ok": True, "contacts": contacts, "chats": chats})


async def post_context_contacts_manage(request: web.Request) -> web.Response:
    """POST /api/app/instances/{id}/context/contacts/manage —— 轻量维护。

    联系人两轴（2026-11-06 zhp）：contacts=人，contact_ids=通道标识。
    Body {"action": "rename"|"delete"|"notes"|"merge"|"chat_notes", "id": "...", ...}：
    - rename {name}；notes {notes}；delete；
    - merge {source_id} —— 把 source（另一条记录）并入 id 这个人
      （飞书的我和微信的我合并为一个人，通道标识全部迁移）；
    - chat_notes {notes} —— id=chat_id，写通道备注（2026-11-07 zhp：通道也要能写备注）。
    """
    iid = request.match_info["instance_id"]
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "reason": "invalid JSON"}, status=400)
    action = str(data.get("action") or "")
    cid = str(data.get("id") or "").strip()
    if not cid:
        return web.json_response({"ok": False, "reason": "id 必填"}, status=400)
    token, reset = _ctx_instance_scope(iid)
    try:
        from domain.contacts import (
            del_contact, ensure_schema, merge_contacts, update_chat_notes, update_contact,
        )

        ensure_schema()
        if action == "chat_notes":
            ok = bool(update_chat_notes(cid, str(data.get("notes") or "")))
        elif action == "rename":
            name = str(data.get("name") or "").strip()
            if not name:
                return web.json_response({"ok": False, "reason": "name 必填"}, status=400)
            ok = bool(update_contact(cid, name=name))
        elif action == "notes":
            ok = bool(update_contact(cid, notes=str(data.get("notes") or "")))
        elif action == "merge":
            source_id = str(data.get("source_id") or "").strip()
            if not source_id:
                return web.json_response({"ok": False, "reason": "source_id 必填"}, status=400)
            if source_id == cid:
                return web.json_response({"ok": False, "reason": "不能合并到自己"}, status=400)
            ok = bool(merge_contacts(source_id, cid))
        elif action == "delete":
            ok = bool(del_contact(cid))
        else:
            return web.json_response({"ok": False, "reason": f"未知动作 {action}"}, status=400)
    except Exception as exc:
        return web.json_response({"ok": False, "reason": str(exc)}, status=500)
    finally:
        reset(token)
    if not ok:
        return web.json_response({"ok": False, "reason": "联系人不存在"}, status=404)
    return web.json_response({"ok": True, "action": action, "id": cid})


async def get_context_experience(request: web.Response) -> web.Response:
    """GET /api/app/instances/{id}/context/experience —— 经历=分层唤醒时间线。

    2026-11-07 zhp 定案方向：经历的历史组织靠引擎已在做的分层聚合（consolidate
    每次唤醒写 memory_layers），面板只做投影，不发明新存储：
    - day 层做日期分组头（当日摘要）；session 层做组内唤醒条目（时间段+做了什么）；
    - 思绪记录（CONSCIOUSNESS.md/DIARY.md）按时间穿插进对应日期；
    - 分页按 day period 游标（?before=YYYY-MM-DD），一页 14 天。
    """
    import re
    import sqlite3

    iid = request.match_info["instance_id"]
    token, reset = _ctx_instance_scope(iid)
    head_re = re.compile(
        r"^##\s*(\d{4}-\d{2}-\d{2})[T\s](\d{1,2}:\d{2})(?::\d{2})?"
        r"(?:\s*[+-]\d{2}:\d{2})?\s*(.*)$")
    # 摘要开头的 [tx_*] 追踪标签是引擎内部记号，人看不需要
    tag_re = re.compile(r"^\[[^\]]+\]\s*")
    before = request.query.get("before", "").strip()
    day_page = 14
    try:
        from datetime import datetime
        from infrastructure.config import get_instance_memories_dir

        mem_dir = get_instance_memories_dir()
        days: dict[str, dict] = {}
        stats = {"total_days": 0, "total_sessions": 0, "thoughts": 0}
        oldest = ""

        # ① day 层分组头（当日摘要）
        lp = mem_dir / "memory_layers.db"
        if lp.exists():
            conn = sqlite3.connect(str(lp))
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
            try:
                stats["total_days"] = conn.execute(
                    "SELECT COUNT(*) FROM memory_layers WHERE layer='day'").fetchone()[0]
                stats["total_sessions"] = conn.execute(
                    "SELECT COUNT(*) FROM memory_layers WHERE layer='session'").fetchone()[0]
                dsql = ("SELECT period, IFNULL(llm_summary,'') s, IFNULL(digest,'') d "
                        "FROM memory_layers WHERE layer='day'")
                dargs: list = []
                if before:
                    dsql += " AND period < ?"
                    dargs.append(before)
                dsql += " ORDER BY period DESC LIMIT ?"
                dargs.append(day_page)
                for r in conn.execute(dsql, dargs):
                    days[r["period"]] = {
                        "period": r["period"],
                        "day_summary": tag_re.sub("", (r["s"] or r["d"])).strip(),
                        "entries": [],
                    }
                # ② session 层唤醒条目，落在页面日期范围内的归组（无 day 头的日期补组）
                if days:
                    oldest = min(days)
                    ssql = ("SELECT IFNULL(llm_summary,'') s, IFNULL(digest,'') d, "
                            "start_time, end_time FROM memory_layers "
                            "WHERE layer='session' "
                            "AND date(start_time,'unixepoch','localtime') >= ?")
                    sargs: list = [oldest]
                    if before:
                        ssql += " AND date(start_time,'unixepoch','localtime') < ?"
                        sargs.append(before)
                    ssql += " ORDER BY start_time"
                    for r in conn.execute(ssql, sargs):
                        dstr = datetime.fromtimestamp(r["start_time"] or 0).strftime("%Y-%m-%d")
                        if dstr not in days:
                            days[dstr] = {"period": dstr, "day_summary": "", "entries": []}
                        days[dstr]["entries"].append({
                            "kind": "wake", "ts": r["start_time"] or 0,
                            "end": r["end_time"] or 0,
                            "summary": tag_re.sub("", (r["s"] or r["d"])).strip(),
                        })
            finally:
                conn.close()

        # ③ 思绪记录解析（沿用 head_re），落在页面日期内的穿插归组
        thoughts: list[dict] = []
        for source, fname in (("consciousness", "CONSCIOUSNESS.md"),
                              ("diary", "DIARY.md")):
            path = mem_dir / fname
            if not path.exists():
                continue
            cur: dict | None = None
            for line in path.read_text(encoding="utf-8").splitlines():
                m = head_re.match(line)
                if m:
                    if cur:
                        thoughts.append(cur)
                    try:
                        ts = datetime.strptime(
                            f"{m.group(1)} {m.group(2)}", "%Y-%m-%d %H:%M"
                        ).timestamp()
                    except ValueError:
                        ts = 0.0
                    cur = {"kind": "thought", "src": source, "ts": ts,
                           "title": m.group(3).strip(), "text": ""}
                elif cur is not None:
                    cur["text"] += line + "\n"
            if cur:
                thoughts.append(cur)
        stats["thoughts"] = len(thoughts)
        for t in thoughts:
            body = "\n".join(
                ln for ln in t["text"].splitlines()
                if ln.strip() and ln.strip() != "---").strip()[:1200]
            t["text"] = body
            dstr = datetime.fromtimestamp(t["ts"]).strftime("%Y-%m-%d") if t["ts"] else ""
            if dstr in days:
                days[dstr]["entries"].append(t)

        # ④ 组内按时间升序（一天从早读到晚），日期倒序分页
        out = []
        for k in sorted(days, reverse=True):
            g = days[k]
            g["entries"].sort(key=lambda e: e.get("ts") or 0)
            out.append(g)
        if oldest:
            oldest = min(out[-1]["period"], oldest) if out else oldest
        next_cursor = out[-1]["period"] if len(out) >= day_page else ""
        return web.json_response({
            "ok": True, "days": out, "next_cursor": next_cursor, "stats": stats,
        })
    except Exception as exc:
        return web.json_response({"ok": False, "reason": str(exc)}, status=500)
    finally:
        reset(token)


async def get_context_cognition(request: web.Request) -> web.Response:
    """GET /api/app/instances/{id}/context/cognition —— 记忆认知条目。

    数据源 memory_vectors.db chunks(phase='cognition')（模型自维护，
    只读展示；cognition_state=active/superseded 等引擎侧状态原样透出）。
    """
    import sqlite3

    iid = request.match_info["instance_id"]
    token, reset = _ctx_instance_scope(iid)
    try:
        from infrastructure.config import get_instance_memories_dir

        db_path = get_instance_memories_dir() / "memory_vectors.db"
        if not db_path.exists():
            return web.json_response({"ok": True, "items": [], "total": 0})
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        # source='project' 的项目卡不算认知（2026-11-06 zhp 定案：项目信息是
        # 系统灌入，不是 TA 沉淀；索引逻辑已下线，此处读侧挡 dev/生产同步回来的存量）。
        # 分页：?before=<created_at> 游标倒序翻页（2026-11-07 补齐后 zero 1067 条）。
        # 组织（2026-11-07 zhp：太多比较乱）：group=状态分箱（valid 生效中/nascent
        # 萌芽/retired 已淘汰，默认 valid）+ source 类型过滤 + q 搜索（正文/实体）。
        try:
            before = float(request.query.get("before", "0") or 0)
            group = request.query.get("group", "valid").strip()
            src_f = request.query.get("source", "").strip()
            q = request.query.get("q", "").strip()
            state_groups = {
                "valid": ("active", "reinforced", "higher"),
                "nascent": ("nascent",),
                "retired": ("archived", "replaced"),
            }
            base = "phase='cognition' AND IFNULL(source,'')!='project'"
            conds = [base]
            cargs: list = []
            if group in state_groups:
                conds.append(
                    "cognition_state IN (%s)" % ",".join("?" * len(state_groups[group]))
                )
                cargs.extend(state_groups[group])
            if src_f:
                conds.append("source = ?")
                cargs.append(src_f)
            if q:
                conds.append("(text LIKE ? OR entity_links LIKE ?)")
                cargs.extend([f"%{q}%", f"%{q}%"])
            where = " AND ".join(conds)
            total = conn.execute(
                f"SELECT COUNT(*) AS c FROM chunks WHERE {where}", cargs
            ).fetchone()["c"]
            state_counts = {}
            for r in conn.execute(
                "SELECT cognition_state, COUNT(*) FROM chunks WHERE "
                "phase='cognition' AND IFNULL(source,'')!='project' "
                "GROUP BY cognition_state"
            ).fetchall():
                state_counts[(r[0] or "")] = r[1]
            csql = f"""SELECT id, source, substr(text,1,400) AS text, created_at,
                          cognition_state, supersede_by, entity_links
                    FROM chunks WHERE {where}"""
            if before:
                csql += " AND created_at < ?"
                cargs.append(before)
            csql += " ORDER BY created_at DESC LIMIT 101"
            rows = conn.execute(csql, cargs).fetchall()
        finally:
            conn.close()
    except Exception as exc:
        return web.json_response({"ok": False, "reason": str(exc)}, status=500)
    finally:
        reset(token)
    import time as _time

    items = []
    for r in rows:
        items.append({
            "id": r["id"],
            "source": r["source"] or "",
            "text": r["text"] or "",
            "created_at": r["created_at"],
            "cognition_state": r["cognition_state"] or "",
            "superseded": bool(r["supersede_by"]),
            "entities": r["entity_links"] or "",
        })
    next_cursor = ""
    if len(rows) > 100:
        rows = rows[:100]
        next_cursor = rows[-1]["created_at"]
    sc = {
        "valid": sum(v for k, v in state_counts.items() if k in state_groups["valid"]),
        "nascent": state_counts.get("nascent", 0),
        "retired": sum(v for k, v in state_counts.items() if k in state_groups["retired"]),
    }
    return web.json_response({
        "ok": True, "items": items, "total": total, "next_cursor": next_cursor,
        "state_counts": sc,
        "server_now": _time.time(),
    })


async def post_context_cognition_manage(request: web.Request) -> web.Response:
    """POST /api/app/instances/{id}/context/cognition/manage —— 认知维护。

    action=delete：删一条认知。引擎语义不动（delete_cognition：被其它认知
    derived_from 引用时拒删并提示走 supersede，保留历史链），管理面只是入口。
    """
    iid = request.match_info["instance_id"]
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "reason": "bad json"}, status=400)
    action = str(body.get("action") or "").strip()
    cid = body.get("id")
    if action != "delete" or not isinstance(cid, int):
        return web.json_response(
            {"ok": False, "reason": "仅支持 action=delete 与整数 id"}, status=400)
    token, reset = _ctx_instance_scope(iid)
    try:
        from domain.memory.memory.recall.unified.cognition_store import delete_cognition

        result = delete_cognition(cid)
    except Exception as exc:
        return web.json_response({"ok": False, "reason": str(exc)}, status=500)
    finally:
        reset(token)
    if not result.get("ok"):
        return web.json_response(
            {"ok": False, "reason": result.get("reason", "删除失败")}, status=409)
    return web.json_response({"ok": True, "id": cid})


async def post_voiceprint_manage(request: web.Request) -> web.Response:
    """POST /api/app/voiceprint/manage —— 多声纹管理动作（2026-11-06）。

    Body {"action": "set_primary"|"set_background"|"rename"|"delete",
          "speaker_id": "...", "label": "..."}。
    set_primary：设为主要用户声纹（同 set_role("user")，其余 user 自动
    降 background——同一时刻只有一个"我"）。
    """
    from infrastructure.perception.speaker_registry import get_speaker_registry

    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "reason": "invalid JSON"}, status=400)
    action = str(data.get("action") or "")
    sid = str(data.get("speaker_id") or "")
    label = str(data.get("label") or "").strip()
    if action in ("annotate", "annotate_new", "reject", "reject_matched"):
        # 日常标注（2026-11-09 zhp 闭环）：薄壳转调语音能力入口——查找/
        # 质量门/嵌入/入档语义全在会话层（annotate_utterance），路由不碰。
        # reject=负样本（2026-11-11 zhp 立项："这段不是 TA 说的"，抬动态阈值）；
        # reject_matched=「不是 TA」不指定是谁（2026-11-11 zhp：不该强制选
        # 档案）——对原误配档案记负样
        aid = int(data.get("aid") or 0)
        if not aid:
            return web.json_response({"ok": False, "reason": "aid 必填"}, status=400)
        if action == "annotate_new" and not label:
            return web.json_response({"ok": False, "reason": "label 必填"}, status=400)
        if action == "reject" and not sid:
            return web.json_response({"ok": False, "reason": "speaker_id 必填"}, status=400)
        from infrastructure.perception.web_voice import get_web_voice_hub

        res = get_web_voice_hub().annotate_utterance(
            _default_instance() or "default", aid,
            speaker_id=sid, label=label,
            reject=(sid if action == "reject" else ""),
            reject_matched=(action == "reject_matched"))
        return web.json_response(res, status=200 if res.get("ok") else 400)
    if not sid:
        return web.json_response({"ok": False, "reason": "speaker_id 必填"}, status=400)
    reg = get_speaker_registry(_default_instance() or "default")
    if action == "set_primary":
        if sid == "agent_tts":
            return web.json_response({"ok": False, "reason": "回声防护档不能设为用户"}, status=400)
        ok = reg.set_role(sid, "user")
        hint = "已设为主要用户声纹"
    elif action == "set_background":
        ok = reg.set_role(sid, "background")
        hint = "已设为背景声纹（不唤醒）"
    elif action == "rename":
        if not label:
            return web.json_response({"ok": False, "reason": "label 必填"}, status=400)
        ok = reg.set_label(sid, label)
        hint = f"已重命名为 {label}"
    elif action == "delete":
        reg.remove(sid)
        ok = True
        hint = "已删除该声纹档案"
    else:
        return web.json_response({"ok": False, "reason": f"未知动作 {action}"}, status=400)
    if not ok:
        return web.json_response({"ok": False, "reason": "档案不存在"}, status=404)
    return web.json_response({"ok": True, "action": action, "speaker_id": sid, "hint": hint})


async def put_voiceprint(request: web.Request) -> web.Response:
    data = await request.json()
    enabled = bool(data.get("enabled", True))
    p = _voice_sense_yaml()
    text = p.read_text(encoding="utf-8") if p.exists() else ""
    line = f"  voiceprint_enabled: {str(enabled).lower()}"
    if re.search(r"(?m)^\s*voiceprint_enabled:", text):
        text = re.sub(r"(?m)^(\s*)voiceprint_enabled:.*$", r"\1" + line.strip().replace("\\", "\\\\"), text, count=1)
    elif re.search(r"(?m)^web_voice:", text):
        text = re.sub(r"(?m)^(web_voice:.*)$", r"\1\n" + line, text, count=1)
    else:
        text = (text.rstrip() + "\nweb_voice:\n" + line + "\n") if text else "web_voice:\n" + line + "\n"
    p.write_text(text, encoding="utf-8")
    try:
        from infrastructure.perception import web_voice as _wv
        _wv._VP_DISABLED_CACHE = None
    except Exception:
        pass
    return web.json_response({"ok": True, "hint": "立即生效（新会话）"})


async def get_hotwords(request: web.Request) -> web.Response:
    """ASR 热词库只读查看（2026-11-05 zhp 定稿：模型自维护、前端只读）。

    实例维度词表（apps/{iid}/data/hotwords.json），页面传 selId。
    """
    iid = (request.query.get("instance") or "").strip()
    words: list = []
    if iid:
        try:
            from infrastructure.perception.hotwords import get_hotwords as _gh

            words = _gh(iid)
        except Exception:
            pass
    return web.json_response({"ok": True, "instance": iid, "words": words})


async def get_token_stats(request: web.Request) -> web.Response:
    """GET /api/app/token_stats —— 跨实例 token 总用量聚合（2026-11-07 通用页用量卡）。

    budget_log 每实例一份（apps/{id}/data/state.db），遍历只读聚合；北京时间
    "今日"口径与 TokenUsageTracker 一致（budget 模块同款 0 点切分）。
    """
    import glob
    import os
    import sqlite3
    from datetime import datetime, timedelta, timezone

    from infrastructure.config import get_project_root

    def _day_start_ts() -> float:
        now = datetime.now(timezone(timedelta(hours=8)))
        return now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

    total = {"in": 0, "out": 0, "cached": 0, "calls": 0}
    today = {"in": 0, "out": 0, "calls": 0}
    by_instance: dict[str, dict] = {}
    by_model: dict[str, dict] = {}
    day0 = _day_start_ts()
    root = Path(str(get_project_root()))
    for db in sorted(glob.glob(str(root / "apps" / "*" / "data" / "state.db"))):
        iid = db.split("/apps/")[1].split("/data/")[0]
        if not os.path.exists(db):
            continue
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3.0)
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT instance_id, input_tokens, output_tokens, cached, model, occurred_at "
                "FROM budget_log WHERE kind='llm_call'").fetchall()
            conn.close()
        except Exception:
            continue
        for r in rows:
            i, o = int(r["input_tokens"] or 0), int(r["output_tokens"] or 0)
            c = int(r["cached"] or 0)
            total["in"] += i; total["out"] += o; total["cached"] += c; total["calls"] += 1
            if float(r["occurred_at"] or 0) >= day0:
                today["in"] += i; today["out"] += o; today["calls"] += 1
            key = r["instance_id"] or iid
            bi = by_instance.setdefault(key, {"instance_id": key, "in": 0, "out": 0})
            bi["in"] += i; bi["out"] += o
            mdl = (r["model"] or "").strip() or "unknown"
            bm = by_model.setdefault(mdl, {"model": mdl, "in": 0, "out": 0})
            bm["in"] += i; bm["out"] += o
    # 名字唯一事实源=实例 app.yaml display_name（2026-11-06 名字解耦定案）
    import yaml as _yaml
    from infrastructure.config import get_instance_config_path
    for bi in by_instance.values():
        name = ""
        try:
            cp = get_instance_config_path(bi["instance_id"])
            if cp.exists():
                name = str((_yaml.safe_load(cp.read_text(encoding="utf-8")) or {})
                           .get("display_name") or "").strip()
        except Exception:
            pass
        bi["name"] = name or bi["instance_id"][:8]
    by_instance = sorted(by_instance.values(), key=lambda x: -(x["in"] + x["out"]))[:6]
    by_model = sorted(by_model.values(), key=lambda x: -(x["in"] + x["out"]))[:5]
    return web.json_response({"ok": True, "total": total, "today": today,
                              "by_instance": by_instance, "by_model": by_model})


async def get_metrics(request: web.Request) -> web.Response:
    from infrastructure.platform_compat import max_rss_mb

    n = 0
    try:
        from infrastructure.config import discover_instances
        n = len(discover_instances())
    except Exception:
        pass
    # 内存占用走兼容层：Windows 没有 resource 模块（此前这里 import 即 500）
    return web.json_response({"ok": True, "instances": n, "rss_mb": max_rss_mb()})


# ════════════════════════════════════════════════════════════════════════════
# 工具白名单（2026-11-05）
# 语义与 get_tool_whitelist 对齐：非空列表=只放行清单内（条目可为 toolset 名
# 或工具名）；null/空=全量。白名单只收紧不越过 reason 层。
# ════════════════════════════════════════════════════════════════════════════

_TOOL_FIXED = {"rest"}   # 系统必需（休息机制），UI 固定启用不可关


# ════════════════════════════════════════════════════════════════════════════
# 唤醒词（2026-11-05 · perception.wake_words 精细合并）
# ════════════════════════════════════════════════════════════════════════════

async def get_wake_words(request: web.Request) -> web.Response:
    """GET /api/app/instances/{id}/wake-words —— 读唤醒词列表。"""
    import yaml

    from infrastructure.config import get_instance_config_path

    path = get_instance_config_path(request.match_info["instance_id"])
    words: list[str] = []
    if path.exists():
        try:
            cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            words = [str(w) for w in ((cfg.get("perception") or {}).get("wake_words") or []) if str(w).strip()]
        except Exception:
            pass
    return web.json_response({"ok": True, "words": words})


async def get_tts_reply(request: web.Request) -> web.Response:
    """GET /api/app/instances/{id}/tts-reply —— 语音回复开关（perception.tts_enabled）。"""
    import yaml

    from infrastructure.config import get_instance_config_path

    path = get_instance_config_path(request.match_info["instance_id"])
    enabled = True   # 缺省=开
    if path.exists():
        try:
            cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            v = (cfg.get("perception") or {}).get("tts_enabled")
            enabled = not (v is False or v == "false")
        except Exception:
            pass
    return web.json_response({"ok": True, "enabled": enabled})


async def put_tts_reply(request: web.Request) -> web.Response:
    """PUT /api/app/instances/{id}/tts-reply —— 设语音回复开关（扬声器总闸）。

    Body {"enabled": bool}；perception 段精细合并（不动 stream_asr/wake_words 等兄弟键）。

    绑定实例优先（2026-11-09，与打断同构）：右上角喇叭=让"正在说话的 TA"
    闭嘴。切实例不动语音的设计下页面选中实例≠语音绑定实例是常态，按请求
    id 写会切错人（页面在播的是绑定实例推的声）。活跃会话存在 → 写绑定
    实例的配置；无会话 → 按请求 id。

    关=闭嘴：正在说的当场清空（停页面+设水位，在飞旧段收货点丢弃），关着
    期间合成/推送出口全部短路（判定点已布：agent 层/speak 入口/master 收货
    点）。清空在此做（写路径归一），前端不再二次发打断。
    """
    import yaml

    from infrastructure.config import get_instance_config_path

    data = await request.json()
    enabled = bool(data.get("enabled"))
    iid_req = request.match_info["instance_id"]
    try:
        from infrastructure.perception.web_voice import get_web_voice_hub

        session = get_web_voice_hub()._session
        iid = getattr(session, "instance_id", "") if session is not None else ""
    except Exception:
        iid = ""
    iid = iid or iid_req
    path = get_instance_config_path(iid)
    cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {} if path.exists() else {}
    if not isinstance(cfg, dict):
        cfg = {}
    perception = cfg.get("perception") if isinstance(cfg.get("perception"), dict) else {}
    perception["tts_enabled"] = enabled
    cfg["perception"] = perception
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True), encoding="utf-8")
    web_stopped = False
    if not enabled:
        try:
            from infrastructure.perception.voice_output import stop_playback

            web_stopped = bool(stop_playback(instance_id=iid))
        except Exception:
            logger.debug("tts-off clear failed", exc_info=True)
    return web.json_response({"ok": True, "enabled": enabled, "bound_instance": iid,
                              "requested_instance": iid_req, "web_stopped": web_stopped})


async def get_identity(request: web.Request) -> web.Response:
    """GET /api/app/instances/{id}/identity —— 结构化身份字段（名字解耦 2026-11-06）。"""
    import yaml

    from infrastructure.config import get_instance_config_path

    path = get_instance_config_path(request.match_info["instance_id"])
    cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {} if path.exists() else {}
    return web.json_response({
        "ok": True,
        "display_name": str(cfg.get("display_name") or ""),
        "role": str(cfg.get("role") or ""),
    })


async def put_identity(request: web.Request) -> web.Response:
    """PUT /api/app/instances/{id}/identity —— 改名字/角色。

    Body {"display_name": "...", "role": "..."}（均可选，只更新提供的键）。
    名字解耦（2026-11-06 zhp）：这两个字段是结构化身份头的事实源，引擎拼
    「# 意识内核」头即时联动——人设正文不再需要手动同步名字。
    """
    import yaml

    from infrastructure.config import get_instance_config_path

    data = await request.json()
    name = str(data.get("display_name") or "").strip()
    role = str(data.get("role") or "").strip()
    if not name:
        return web.json_response({"ok": False, "reason": "display_name 不能为空"}, status=400)
    if len(name) > 24 or len(role) > 64:
        return web.json_response({"ok": False, "reason": "名字 ≤24 字、角色 ≤64 字"}, status=400)
    path = get_instance_config_path(request.match_info["instance_id"])
    cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {} if path.exists() else {}
    if not isinstance(cfg, dict):
        cfg = {}
    cfg["display_name"] = name
    cfg["role"] = role
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return web.json_response({"ok": True, "display_name": name, "role": role,
                              "hint": "名字/角色即时生效（人设头自动联动）"})


async def get_security_policy(request: web.Request) -> web.Response:
    """GET /api/app/instances/{id}/security-policy —— 读安全档位。

    事实源=app.yaml security.policy（infrastructure.security.guard.policy_of
    同一份）；loose=自主 / ask=询问 / strict=锁紧，缺省 loose。
    """
    import yaml

    from infrastructure.config import get_instance_config_path

    path = get_instance_config_path(request.match_info["instance_id"])
    cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {} if path.exists() else {}
    pol = str((cfg.get("security") or {}).get("policy") or "loose").strip().lower()
    if pol not in ("loose", "ask", "strict"):
        pol = "loose"
    return web.json_response({"ok": True, "policy": pol})


async def put_security_policy(request: web.Request) -> web.Response:
    """PUT /api/app/instances/{id}/security-policy —— 切安全档位。

    Body {"policy": "loose"|"ask"|"strict"}；精细合并 security 段（不动兄弟键）。
    执行侧 guard.policy_of 每次执行实时读，切换即时生效（下轮执行即按新档）。
    """
    import yaml

    from infrastructure.config import get_instance_config_path

    data = await request.json()
    pol = str(data.get("policy") or "").strip().lower()
    if pol not in ("loose", "ask", "strict"):
        return web.json_response(
            {"ok": False, "reason": "policy 需为 loose/ask/strict"}, status=400)
    path = get_instance_config_path(request.match_info["instance_id"])
    cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {} if path.exists() else {}
    if not isinstance(cfg, dict):
        cfg = {}
    sec = cfg.get("security")
    sec = dict(sec) if isinstance(sec, dict) else {}
    sec["policy"] = pol
    cfg["security"] = sec
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return web.json_response({"ok": True, "policy": pol})


async def get_auth_requests(request: web.Request) -> web.Response:
    """GET /api/app/instances/{id}/auth-requests —— 待决授权卡清单（005 M2）。"""
    from infrastructure.security import auth_requests

    return web.json_response({"ok": True, "requests": auth_requests.list_pending(
        request.match_info["instance_id"])})


async def post_auth_decision(request: web.Request) -> web.Response:
    """POST .../auth-requests/{req_id}/decide —— 决定授权卡。Body {"decision": "allow"|"always_dir"|"deny"}。"""
    from infrastructure.security import auth_requests

    data = await request.json()
    decision = str(data.get("decision") or "").strip()
    if decision not in ("allow", "always_dir", "deny"):
        return web.json_response({"ok": False, "reason": "decision 需为 allow/always_dir/deny"}, status=400)
    hit = auth_requests.decide(request.match_info["req_id"], decision)
    if not hit:
        return web.json_response({"ok": False, "reason": "请求不存在或已决定"}, status=404)
    return web.json_response({"ok": True, "decision": decision, "tool": hit.get("tool")})


async def put_wake_words(request: web.Request) -> web.Response:
    """PUT /api/app/instances/{id}/wake-words —— 写唤醒词。

    Body {"words": ["小满", ...]}（1-12 字，至多 8 个）。
    perception 段精细合并（不动 stream_asr/tts 等兄弟键）；下次语音会话生效。
    """
    import yaml

    from infrastructure.config import get_instance_config_path

    data = await request.json()
    raw = data.get("words", [])
    if not isinstance(raw, list):
        return web.json_response({"ok": False, "reason": "words 需为数组"}, status=400)
    words = []
    for w in raw:
        w = str(w).strip()
        if w and w not in words:
            words.append(w)
    if not words or len(words) > 8 or any(len(w) > 12 for w in words):
        return web.json_response(
            {"ok": False, "reason": "唤醒词需 1-8 个、每个 ≤12 字"}, status=400)
    path = get_instance_config_path(request.match_info["instance_id"])
    cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {} if path.exists() else {}
    if not isinstance(cfg, dict):
        cfg = {}
    perception = cfg.get("perception") if isinstance(cfg.get("perception"), dict) else {}
    perception["wake_words"] = words
    cfg["perception"] = perception
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return web.json_response({"ok": True, "words": words, "hint": "下次语音会话生效"})


# ════════════════════════════════════════════════════════════════════════════
# 自定义工具（2026-11-05 · 复用 domain.capability.lifecycle.register_tool 单一来源）
# 存储=apps/{id}/tools/{name}.py + tools manifest；agent 启动经
# load_registered_tools 自动重建，工具名前缀 app_。UI 提供 webhook 模板。
# ════════════════════════════════════════════════════════════════════════════

# ── 实例级事件模板覆写（2026-11-11 zhp：实例生效则全局不生效）──────────────
# 存储=apps/{id}/config/app.yaml prompts_override 段；渲染时优先于全局
# （heartbeat._resolve_event_prompt 读当前实例），空 = 跟随全局。

async def get_instance_event_templates(request: web.Request) -> web.Response:
    """GET /api/app/instances/{id}/event-templates —— 实例模板视图。"""
    from domain.lifecycle.event_registry import (
        list_event_types, get_user_template_overrides, get_factory_prompt,
        get_instance_template_override,
    )

    iid = request.match_info["instance_id"]
    g_over = get_user_template_overrides()
    items = []
    for d in list_event_types():
        factory = get_factory_prompt(d.type_id)
        inst_ov = get_instance_template_override(iid, d.type_id)
        g_ov = (g_over.get(d.type_id) or {}).get("wake_prompt", "")
        # 提示层同构（2026-12-03 双通道；实例层 note 覆写暂无存储位，随全局）
        factory_note = get_factory_prompt(d.type_id, layer="note")
        g_note = (g_over.get(d.type_id) or {}).get("note", "")
        items.append({
            "type_id": d.type_id,
            "display_name": d.display_name,
            "description": d.description,
            "global_prompt": g_ov or factory,      # 全局层生效值
            "global_overridden": bool(g_ov),
            "instance_prompt": inst_ov,            # 空串 = 跟随全局
            "note": g_note or factory_note,
            "default_note": factory_note,
            "note_overridden": bool(g_note),
        })
    return web.json_response({"ok": True, "templates": items})


async def put_instance_event_template(request: web.Request) -> web.Response:
    """PUT /api/app/instances/{id}/event-templates/{type_id} —— 写/清实例覆写。"""
    from domain.lifecycle.event_registry import set_instance_template_override

    iid = request.match_info["instance_id"]
    type_id = request.match_info["type_id"]
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "reason": "invalid JSON"}, status=400)
    prompt = data.get("prompt")
    ok = set_instance_template_override(iid, type_id, str(prompt or ""))
    if not ok:
        return web.json_response(
            {"ok": False, "reason": "未知事件类型或 app.yaml 含注释行拒绝自动写"},
            status=404)
    return web.json_response({"ok": True, "hint": "已保存 · 下次唤醒生效"})


# 出生引导端点（post_onboarding_card_done / post_onboarding_birth /
# _onboarding_iid）已随对话式出生引导整体退役（2026-11-11 zhp「新手引导=
# 两页提示卡」：brain_form 卡不再由序章直出，壳 obCard 渲染同日拆除，
# 消费方为零）。回滚看 git。


async def get_custom_tools(request: web.Request) -> web.Response:
    """GET /api/app/instances/{id}/custom-tools —— 本实例自定义工具清单（含源码）。"""
    from domain.capability.store import list_all_tools

    iid = request.match_info["instance_id"]
    items = []
    for t in list_all_tools(iid):
        if t.get("scope") != "personal":
            continue
        name = t.get("name") or ""
        code = ""
        rel = t.get("file") or ""
        if rel:
            p = _project_root() / rel
            if p.exists():
                code = p.read_text(encoding="utf-8")
        items.append({
            "name": name,
            "description": t.get("description") or "",
            "parameters": t.get("parameters") or {"type": "object", "properties": {}},
            "code": code,
        })
    return web.json_response({"ok": True, "tools": items})


async def put_custom_tool(request: web.Request) -> web.Response:
    """PUT /api/app/instances/{id}/custom-tools/{name} —— 新建/保存自定义工具。

    Body {"description", "parameters", "code"}——code 为 handler 函数体
    （args dict → return str），与 agent 侧 register_tool 工具同一落点。
    立即热加载，下次唤醒进入工具面。
    """
    import json as _json

    from domain.capability.lifecycle import register_tool

    iid = request.match_info["instance_id"]
    name = request.match_info["name"]
    if not re.fullmatch(r"[a-z][a-z0-9_]{1,31}", name):
        return web.json_response(
            {"ok": False, "reason": "工具名需 2-32 位小写字母/数字/下划线，字母开头"}, status=400)
    data = await request.json()
    description = str(data.get("description") or "").strip()
    code = str(data.get("code") or "").strip()
    if not description:
        return web.json_response({"ok": False, "reason": "description 不能为空"}, status=400)
    if not code:
        return web.json_response({"ok": False, "reason": "code 不能为空"}, status=400)
    try:
        parameters = data.get("parameters") or {"type": "object", "properties": {}}
        if not isinstance(parameters, dict):
            raise ValueError
        _json.dumps(parameters)   # 必须可 JSON 序列化（进 manifest 与 schema）
    except Exception:
        return web.json_response({"ok": False, "reason": "parameters 需为 JSON Schema 对象"}, status=400)
    result = register_tool(
        name=name, description=description, parameters=parameters,
        code=code, scope="personal", instance_id=iid,
    )
    if not result.get("ok"):
        return web.json_response({"ok": False, "reason": result.get("reason", "注册失败")}, status=400)
    return web.json_response({"ok": True, "name": f"app_{name}", "hint": "已注册 · 下次唤醒进入工具面"})


async def delete_custom_tool(request: web.Request) -> web.Response:
    """DELETE /api/app/instances/{id}/custom-tools/{name} —— 删除自定义工具。"""
    from interfaces.tools.registry import registry as tool_registry
    from domain.capability.store import _read_manifest, _write_manifest, resolve_manifest_path

    iid = request.match_info["instance_id"]
    name = request.match_info["name"]
    manifest = _project_root() / resolve_manifest_path("personal", "tools", instance_id=iid)
    data = _read_manifest(manifest)
    before = len(data.get("items", []))
    data["items"] = [it for it in data.get("items", []) if it.get("name") != name]
    if len(data["items"]) == before:
        return web.json_response({"ok": False, "reason": "工具不存在"}, status=404)
    _write_manifest(manifest, data)
    p = _project_root() / "apps" / iid / "tools" / f"{name}.py"
    if p.exists():
        p.unlink()
    try:
        tool_registry.deregister(f"app_{name}")
    except Exception:
        pass
    return web.json_response({"ok": True, "name": name})


async def get_instance_tools(request: web.Request) -> web.Response:
    """GET /api/app/instances/{id}/tools —— 全量工具清单 + 当前白名单。"""
    from interfaces.tools import ensure_loaded
    from interfaces.tools.registry import registry as tool_registry
    from infrastructure.config import get_tool_whitelist

    ensure_loaded()   # master 进程可能未 import 过工具模块（幂等，缓存命中零开销）
    iid = request.match_info["instance_id"]
    items = []
    for name in tool_registry.get_all_tool_names():
        schema = tool_registry.get_schema(name) or {}
        items.append({
            "name": name,
            "toolset": tool_registry.get_toolset_for_tool(name) or "",
            "description": str(schema.get("description") or "").split("\n")[0][:120],
        })
    wl = get_tool_whitelist(iid)
    return web.json_response({"ok": True, "tools": items, "whitelist": wl})
    # whitelist=null 表示"未配置=全量"（与后端语义逐字一致，前端据此显示开关态）


_LLM_DUMP_NAME_RE = re.compile(r"^.+__wake_(\d+)__call_(\d+)\.json$")
# llm_payload_dumps 命名：末尾多一段 unix_ms（HTTP 完整字节流 dump，见
# agent._dump_llm_payload——含 tools/reasoning，排查查看器的权威源）
_LLM_PAYLOAD_NAME_RE = re.compile(r"^.+__wake_(\d+)__call_(\d+)__\d+\.json$")


def _llm_dumps_dir(instance_id: str) -> Path:
    return _inst_dir(instance_id) / "data" / "sessions_dumps"


async def get_instance_llm_dumps(request: web.Request) -> web.Response:
    """GET /api/app/instances/{id}/llm-dumps[?session=<sid>][&source=full] —— LLM 调用输入 dump 清单。

    执行明细抽屉「模型输入 JSON」的数据源①：带 session 列出本会话的全部
    dump 文件（文件名 <session>__wake_<n>__call_<k>.json，全平铺在
    sessions_dumps/）。清单只回头部元数据（model/call_seq/timestamp，
    部分读取不碰大 messages），内容按名取（llm-dump）。2026-12-01 zhp 需求4。

    排序=**最新在前**（2026-12-08 zhp：查看器从最上面读最新，旧实现按
    (wake,call) 升序把最旧放顶=反着来的）。

    不带 session：跨会话汇总（2026-12-08 zhp「到底是哪个 session」）——
    按会话分组（条数+最新落盘时刻），最新会话在前；查看器据此出会话
    选择器，先选会话再看清单。
    """
    try:
        iid = request.match_info["instance_id"]
        d = _llm_dumps_dir(iid)
    except (web.HTTPBadRequest, web.HTTPNotFound) as e:
        return web.json_response({"ok": False, "error": str(e)}, status=e.status)
    sid = (request.query.get("session") or "").strip()
    safe = sid.replace("/", "").replace("\\", "")
    if safe != sid or ".." in safe:
        return web.json_response({"ok": False, "error": "invalid session"}, status=400)
    prefix = f"{safe}__"
    # source=full → llm_payload_dumps/（HTTP 发出的完整字节流，含 tools/
    # reasoning/thinking——「模型真正看到的」唯一权威源）；缺省=会话级轻量
    # dump（仅 messages）。查看器（执行抽屉「模型输入」）走 full。
    full = (request.query.get("source") or "").strip() == "full"
    if full:
        d = d.parent / "llm_payload_dumps"
        name_re = _LLM_PAYLOAD_NAME_RE
    else:
        name_re = _LLM_DUMP_NAME_RE
    # ── 跨会话汇总（不带 session）：分组账 + 最新会话在前 ──────────────
    if not safe:
        sessions: dict[str, dict] = {}
        try:
            for p in d.glob("*.json"):
                if not name_re.match(p.name):
                    continue
                grp = p.name.split("__wake_")[0]
                if not grp:
                    continue
                try:
                    mt = p.stat().st_mtime
                except OSError:
                    continue
                s = sessions.setdefault(grp, {"session": grp, "count": 0, "latest_mtime": 0.0})
                s["count"] += 1
                s["latest_mtime"] = max(s["latest_mtime"], mt)
        except OSError:
            pass
        out = sorted(sessions.values(), key=lambda x: -x["latest_mtime"])
        for s in out:
            s["latest"] = time.strftime("%m-%d %H:%M:%S", time.localtime(s.pop("latest_mtime")))
        return web.json_response({"ok": True, "sessions": out})
    dumps = []
    try:
        for p in sorted(d.glob("*.json")):
            if not p.name.startswith(prefix):
                continue
            m = name_re.match(p.name)
            if not m:
                continue
            # 头部元数据部分读取（messages 可到百 KB 级，清单页不整读）。
            # dump 是 indent=2 漂亮打印，截断后拼不回合法 JSON——直接对头部
            # 片段做字段正则抽取（model/timestamp 均为无引号冲突的简单串）。
            head_blob = p.read_text(encoding="utf-8")[:800]
            _mv = re.search(r'"model":\s*"([^"]*)"', head_blob)
            _tv = re.search(r'"timestamp":\s*"([^"]*)"', head_blob)
            # usage（真实 token 数）由 _record_token_usage 响应后回填到文件尾——
            # 尾部 800 字节读取即可拿到（usage 是最后一个顶层键、纯平铺整数）。
            usage = None
            try:
                sz = p.stat().st_size
                with open(p, "rb") as f:
                    f.seek(max(0, sz - 800))
                    tail_blob = f.read().decode("utf-8", "ignore")
                _uv = re.search(r'"usage":\s*\{([^{}]*)\}', tail_blob)
                if _uv:
                    def _gi(key: str) -> int:
                        _x = re.search(rf'"{key}":\s*(\d+)', _uv.group(1))
                        return int(_x.group(1)) if _x else 0
                    usage = {
                        "in": _gi("prompt_tokens"),
                        "out": _gi("completion_tokens"),
                        "cached": _gi("cached_tokens"),
                    }
            except OSError:
                pass
            dumps.append({
                "file": p.name,
                "wake": int(m.group(1)),
                "call": int(m.group(2)),
                "model": _mv.group(1) if _mv else "",
                "timestamp": _tv.group(1) if _tv else "",
                "usage": usage,
            })
    except OSError:
        return web.json_response({"ok": True, "dumps": []})
    # 最新在前（2026-12-08 zhp）：查看器从最上面读最新；同秒内按 call 降序稳定
    dumps.sort(key=lambda x: (x["wake"], x["call"]), reverse=True)
    return web.json_response({"ok": True, "dumps": dumps})


async def get_instance_llm_dump(request: web.Request) -> web.Response:
    """GET /api/app/instances/{id}/llm-dump?name=<file> —— 单次调用输入 dump 全文。

    数据源②：按名取一个 dump 的解析后全文（模型看到的字面 messages——
    ground truth，与前端渲染可能不一致）。文件名白名单正则（无路径分隔）+
    限定本实例 sessions_dumps 目录内，防穿越。"""
    try:
        iid = request.match_info["instance_id"]
        d = _llm_dumps_dir(iid)
    except (web.HTTPBadRequest, web.HTTPNotFound) as e:
        return web.json_response({"ok": False, "error": str(e)}, status=e.status)
    name = (request.query.get("name") or "").strip()
    # 两种命名都放行：sessions_dumps 的 <sid>__wake_<n>__call_<k>.json 与
    # llm_payload_dumps 的 <sid>__wake_<n>__call_<k>__<unix_ms>.json（完整
    # HTTP 字节流含 tools/reasoning——「原本的内容」唯一权威源）。按名归 dir。
    if "/" in name or "\\" in name or ".." in name or not (
        _LLM_DUMP_NAME_RE.match(name) or _LLM_PAYLOAD_NAME_RE.match(name)
    ):
        return web.json_response({"ok": False, "error": "invalid name"}, status=400)
    if _LLM_PAYLOAD_NAME_RE.match(name):
        d = d.parent / "llm_payload_dumps"
    p = d / name
    if not p.is_file():
        return web.json_response({"ok": False, "error": "dump not found"}, status=404)
    try:
        dump = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return web.json_response({"ok": False, "error": "failed to parse dump"}, status=500)
    return web.json_response({"ok": True, "dump": dump})


async def put_instance_tools(request: web.Request) -> web.Response:
    """PUT /api/app/instances/{id}/tools —— 写工具白名单。

    Body {"whitelist": null | [name...]}. null=清除白名单（回全量）；
    列表中的未注册名（历史裁剪/可选模块）静默剔除——整单 400 会把带
    老名单实例的全部开关打死；写 app.yaml tools 段（yaml 全量重写）。
    """
    import yaml

    from interfaces.tools import ensure_loaded
    from interfaces.tools.registry import registry as tool_registry

    ensure_loaded()
    iid = request.match_info["instance_id"]
    data = await request.json()
    raw = data.get("whitelist", None)
    if raw is None:
        whitelist = None
    elif isinstance(raw, list):
        whitelist = sorted({str(x).strip() for x in raw if str(x).strip()})
        known = set(tool_registry.get_all_tool_names())
        # toolset 名（整组放行）也合法：从 registry 元数据收当前全部 toolset
        toolsets = {tool_registry.get_toolset_for_tool(n) or "" for n in known}
        # 未注册名静默剔除而非整单 400（2026-11-10 实锤）：实例 app.yaml 的
        # 工具白名单是历史累积面——工具裁剪后已注销/可选模块未装载的名字
        # 合法存在。整单拒绝会让带老名单的实例所有工具开关 400 废掉
        # （前端翻任何开关=整单 PUT）。剔除并记日志，第一次保存自然清洗。
        stale = [x for x in whitelist if x not in known and x not in toolsets]
        if stale:
            logger.warning("tool whitelist dropped unregistered names iid=%s: %s",
                           iid, ", ".join(stale))
        whitelist = [x for x in whitelist if x in known or x in toolsets]
    else:
        return web.json_response({"ok": False, "reason": "whitelist 需为 null 或数组"}, status=400)

    from infrastructure.config import get_instance_config_path

    path = get_instance_config_path(iid)
    cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {} if path.exists() else {}
    if not isinstance(cfg, dict):
        cfg = {}
    tools = cfg.get("tools") if isinstance(cfg.get("tools"), dict) else {}
    if whitelist is None:
        tools.pop("whitelist", None)
    else:
        tools["whitelist"] = whitelist
    if tools:
        cfg["tools"] = tools
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return web.json_response({"ok": True, "whitelist": whitelist, "hint": "下次唤醒生效"})


# ════════════════════════════════════════════════════════════════════════════
# 自定义技能（实例私有 apps/{id}/skills/ · personal scope）
# 创建/上传即自动订阅（app.yaml skills 列表，单一来源=system_routes 的既有函数）
# ════════════════════════════════════════════════════════════════════════════

_SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$")


def _inst_skills_dir(instance_id: str) -> Path:
    return _inst_dir(instance_id) / "skills"


def _auto_subscribe_skill(iid: str, name: str, on: bool = True) -> None:
    """自定义技能创建/删除时同步 app.yaml skills 列表（订阅单一来源复用）。"""
    from application.api.system_routes import _patch_instance_app_yaml, _read_instance_skills

    current = _read_instance_skills(iid)
    if on:
        current.add(name)
    else:
        current.discard(name)
    _patch_instance_app_yaml(iid, {"skills": sorted(current)})


async def put_instance_skill(request: web.Request) -> web.Response:
    """PUT /api/app/instances/{id}/skills/{name} —— 新建/保存自定义技能 SKILL.md。"""
    iid = request.match_info["instance_id"]
    name = request.match_info["name"]
    if not _SKILL_NAME_RE.fullmatch(name):
        return web.json_response(
            {"ok": False, "reason": "技能名需 2-48 位小写字母/数字/-_"}, status=400)
    data = await request.json()
    content = str(data.get("content") or "")
    if not content.strip():
        return web.json_response({"ok": False, "reason": "内容不能为空"}, status=400)
    if len(content) > 200_000:
        return web.json_response({"ok": False, "reason": "内容过长（>200k）"}, status=400)
    skill_dir = _inst_skills_dir(iid) / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(content, encoding="utf-8")
    _auto_subscribe_skill(iid, name, on=True)   # 创建即订阅
    return web.json_response({"ok": True, "name": name, "hint": "已保存并启用 · 下次唤醒生效"})


async def delete_instance_skill(request: web.Request) -> web.Response:
    """DELETE /api/app/instances/{id}/skills/{name} —— 删除自定义技能（目录级）。"""
    import shutil

    iid = request.match_info["instance_id"]
    name = request.match_info["name"]
    if not _SKILL_NAME_RE.fullmatch(name):
        return web.json_response({"ok": False, "reason": "bad skill name"}, status=400)
    skill_dir = _inst_skills_dir(iid) / name
    if not skill_dir.is_dir():
        return web.json_response({"ok": False, "reason": "技能不存在"}, status=404)
    shutil.rmtree(skill_dir)
    _auto_subscribe_skill(iid, name, on=False)
    return web.json_response({"ok": True, "name": name})


async def upload_instance_skill(request: web.Request) -> web.Response:
    """POST /api/app/instances/{id}/skills/upload —— 上传 zip（内含 SKILL.md）。

    与业务侧上传同语义：zip ≤2MB，名字从 SKILL.md frontmatter 解析。
    校验逻辑单一来源 _parse_skill_zip（system_routes，与系统层上传共用）。
    """
    iid = request.match_info["instance_id"]
    post = await request.post()
    f = post.get("file")
    if f is None or not hasattr(f, "read"):
        return web.json_response({"ok": False, "reason": "缺少 zip 文件"}, status=400)
    try:
        from application.api.system_routes import _parse_skill_zip

        name, files = _parse_skill_zip(f.read())
    except ValueError as exc:
        return web.json_response({"ok": False, "reason": str(exc)}, status=400)

    skill_dir = _inst_skills_dir(iid) / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    for rel, blob in files:
        dest = skill_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(blob)
    _auto_subscribe_skill(iid, name, on=True)
    return web.json_response({"ok": True, "skill": name, "files": len(files),
                              "hint": "已上传并启用 · 下次唤醒生效"})


async def get_instance_skill_content(request: web.Request) -> web.Response:
    """GET /api/app/instances/{id}/skills/{name} —— 自定义技能 SKILL.md 原文（编辑器数据源）。"""
    name = request.match_info["name"]
    if not _SKILL_NAME_RE.fullmatch(name):
        return web.json_response({"ok": False, "reason": "bad skill name"}, status=400)
    skill_md = _inst_skills_dir(request.match_info["instance_id"]) / name / "SKILL.md"
    content = skill_md.read_text(encoding="utf-8") if skill_md.exists() else ""
    return web.json_response({"ok": True, "name": name, "content": content})

