"""配置路径工具 — L4 运行时的实例作用域路径解析。

两个 ContextVar 系统（多实例隔离的关键基础设施）：
  1. _instance_id_var — DB 路径隔离（apps/{uuid}/data/）
     用于 set_current_instance_id() / get_app_instance_id()
     所有路径函数（get_instance_state_db_path 等）都基于此解析

  2. _current_session_id_var — 当前唤醒会话 ID
     用于 consume_event() 记录 consumed_by_session_id（日历聚合展示用）

为什么用 ContextVar 而非环境变量：
  os.environ 是进程全局的，cron 循环切换实例时会覆盖。
  ContextVar 在线程间传播——agent 子线程继承正确的实例 ID，
  即使主线程已切换到下一个实例也不会受影响。

实例发现（动态）：
  扫 apps/*/config/app.yaml 里的 display_name 字段构建注册表。
  不再持久化到 apps/instances.yaml（2026-06-18 已废弃）。
  discover_active_instances() 返回 active=true 的实例列表。
"""

from __future__ import annotations

import contextvars
import logging
import os
import re
import tempfile
import uuid as _uuid
from datetime import datetime, timezone
from pathlib import Path

import yaml

# Per-thread/coroutine instance ID context.
# os.environ is process-global and gets overwritten by the cron loop when it
# switches between instances. ContextVar propagates to child threads — so
# agent threads inherit the correct instance ID even when the main thread
# moves on to the next instance.
_instance_id_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    "digital_life_instance_id", default=""
)

# Current session ID — set by scheduler when a wake session starts,
# consumed by events.consume_event() to record which session consumed the event.
_current_session_id_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    "digital_life_session_id", default=""
)

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)


def _looks_like_uuid(value: str) -> bool:
    return bool(_UUID_RE.match(value))


# ── Registry ──────────────────────────────────────────────────────────

# 注册表指纹缓存：apps/*/config/app.yaml 的 (mtime_ns, size) 指纹命中则直接
# 返回上次结果。文件系统仍是唯一事实源（新建/删除/改写 app.yaml 都会改变
# 指纹→重建），但热路径不再每次全量解析 YAML——2026-10-13 实测：社交圈
# 引导一次连调上百次实例路径解析，每次全量扫 56+ 个 app.yaml ≈ 39ms，
# 是新建服务记录 POST 同步段 15s 的大头；指纹本身只需 56 次 stat（亚毫秒）。
_REGISTRY_CACHE: dict[str, dict] | None = None
_REGISTRY_CACHE_FP: tuple | None = None


def _registry_fingerprint() -> tuple | None:
    """apps/ 下所有 config/app.yaml 的 (mtime_ns, size) 指纹；apps/ 不存在返回 None。

    用 os.scandir + 裸 os.stat：本仓 apps/ 有数百目录（测试残留），pathlib
    逐对象 stat 的 Python 开销实测 13ms/次， scandir 版 ~1-2ms。
    """
    apps_dir = get_project_root() / "apps"
    try:
        with os.scandir(apps_dir) as it:
            entries = list(it)
        fps: list[tuple] = []
        for e in sorted(entries, key=lambda x: x.name):
            try:
                if not e.is_dir():
                    continue
                st = os.stat(f"{e.path}/config/app.yaml")
                fps.append((e.name, st.st_mtime_ns, st.st_size))
            except OSError:
                fps.append((e.name, None))
        return tuple(fps)
    except OSError:
        return None


def _load_registry() -> dict[str, dict]:
    """Scan apps/*/config/app.yaml to build {uuid: {display_name, ...}}.

    实例发现的唯一事实源是 apps/<uuid>/config/app.yaml 存在 + 含 display_name。
    指纹缓存见上：文件一变即重建，热路径免重复 YAML 解析。
    """
    global _REGISTRY_CACHE, _REGISTRY_CACHE_FP
    fp = _registry_fingerprint()
    if _REGISTRY_CACHE is not None and fp is not None and fp == _REGISTRY_CACHE_FP:
        return _REGISTRY_CACHE
    registry = _rebuild_registry_from_apps()
    if fp is not None:
        _REGISTRY_CACHE = registry
        _REGISTRY_CACHE_FP = fp
    return registry


def _rebuild_registry_from_apps() -> dict[str, dict]:
    """Scan apps/ — entry is an instance iff it has config/app.yaml with display_name.

    透出供前端实例卡片使用：display_name + 以下展示元数据（app.yaml 里全部用
    `.get(...)` 读取，缺失则给空默认，对老 app.yaml 零破坏）：
      - avatar        — 头像/动图 URL（相对 apps/{id}/assets/ 或绝对 URL）
      - accent_color  — 主题色 #rrggbb
      - tagline       — 一句话个性/职责描述
      - sort_order    — 卡片排列序号（缺省 100）
    """
    apps_dir = get_project_root() / "apps"
    if not apps_dir.exists():
        return {}
    raw_entries: list[tuple[str, dict]] = []
    for entry in sorted(apps_dir.iterdir()):
        if not entry.is_dir():
            continue
        cfg_path = entry / "config" / "app.yaml"
        if not cfg_path.exists():
            continue
        uuid_str = entry.name
        display_name = uuid_str[:8]
        avatar = ""
        accent_color = ""
        tagline = ""
        sort_order = 100
        try:
            cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
            if isinstance(cfg, dict):
                # agent 定义目录（runtime_kind: definition）不是可运行实例：
                # 不进实例注册表（前端实例卡片/发现/ supervisor 都不该看到它）。
                # 其下的 services/ 子目录才是运行体，且服务目录没有 config/app.yaml。
                if str(cfg.get("runtime_kind") or "").strip() == "definition":
                    continue
                if cfg.get("display_name"):
                    display_name = cfg["display_name"]
                avatar = str(cfg.get("avatar") or "").strip()
                accent_color = str(cfg.get("accent_color") or "").strip()
                tagline = str(cfg.get("tagline") or "").strip()
                try:
                    sort_order = int(cfg.get("sort_order") or 100)
                except (TypeError, ValueError):
                    sort_order = 100
        except Exception:
            pass
        raw_entries.append(
            (
                uuid_str,
                {
                    "display_name": display_name,
                    "legacy_name": display_name,
                    "created_at": "",
                    "avatar": avatar,
                    "accent_color": accent_color,
                    "tagline": tagline,
                    "sort_order": sort_order,
                },
            )
        )
    # 按 sort_order 升序构建 dict（同序号时 fallback 到 UUID 字符序）
    raw_entries.sort(key=lambda kv: (kv[1]["sort_order"], kv[0]))
    return dict(raw_entries)


def _save_registry(registry: dict[str, dict]) -> None:
    """No-op: registry is derived from apps/*/config/app.yaml on each load.

    2026-06-18 起不再持久化 instances.yaml —— display_name 是 app.yaml 的
    单一字段，没有任何写盘的必要。本函数仅保留兼容已有的三个调用方。
    """
    return None


# ── Instance ID resolution ────────────────────────────────────────────


_default_fallback_warned = False


def _default_instance_id() -> str:
    """Return the default instance UUID (first in registry, or legacy fallback).

    8/26 跨库写入 bug 修复（case_20260826）：静默 fallback 曾导致 env/ContextVar
    缺失的调用路径无声路由进 1 号实例库。保留 fallback 行为（master 启动路径
    依赖），但首次触发时打 WARNING 日志——变"静默"为"有声"，
    所有变体 bug 的触发瞬间都会留痕。
    """
    global _default_fallback_warned
    if not _default_fallback_warned:
        import inspect
        caller = ""
        for frame_info in inspect.stack()[1:]:
            fname = frame_info.filename
            if "/infrastructure/config/" not in fname:
                caller = f"{fname.split('/')[-1]}:{frame_info.lineno}"
                break
        import logging
        logging.getLogger("digital_life.config").warning(
            "instance fallback engaged: no explicit instance context "
            "(env/ContextVar), defaulting to registry-first. caller=%s "
            "[case_20260826 cross-db write bug] — if this fires during "
            "add_cognition/write paths, the write may land in the WRONG "
            "instance library", caller,
        )
        _default_fallback_warned = True
    registry = _load_registry()
    if registry:
        return next(iter(registry))
    # Legacy: scan apps/ for persona dirs
    apps_dir = get_project_root() / "apps"
    if apps_dir.exists():
        for entry in sorted(apps_dir.iterdir()):
            if entry.is_dir() and (entry / "persona").is_dir():
                return entry.name
    return "zero"


def is_registered_instance(iid: str | None) -> bool:
    """是否为合法运行时身份：注册实例（app.yaml 存在）或注册服务（services 表有行）。

    9/17 影子目录防护的共享校验函数：resolve_instance_id 对不认识的串原样返回，
    env/ContextVar 中的变形 id（截断/去横杠/前代化石）一旦流到 mkdir/DB 初始化，
    就会凭空出生 apps/<怪名>/ 目录。所有会创建 apps/<iid>/ 子目录的代码
    （workspace 兜底、todo workspace、InstanceDB）都必须先过这道闸。
    服务型运行体没有 apps/<sid>/config/app.yaml（服务目录无此文件），靠
    services 注册表放行——服务的 state.db 在 apps/{def}/services/{sid}/ 树内，
    同样受 InstanceDB 的影子目录闸保护。
    """
    if not iid:
        return False
    if (get_project_root() / "apps" / iid / "config" / "app.yaml").exists():
        return True
    return _service_def_id(iid) is not None


def resolve_instance_id(raw: str) -> str:
    """Resolve a display name or UUID to the canonical instance UUID.

    Resolution order:
    1. Already a UUID present in registry → return as-is
    2. Matches a display_name in registry → return that UUID
    3. Legacy: directory name under apps/ with persona/ → return as-is (transition)
    4. UUID not in registry but directory exists → return as-is
    5. Unrecognized → return as-is (caller handles)
    """
    if not raw:
        return _default_instance_id()

    raw = raw.strip("/")

    # 注册表只加载一次（旧版 uuid 检查与 display_name 查找各加载一遍——
    # 每次全量指纹/扫描，热路径上翻倍）
    registry = _load_registry()

    # 1. UUID already in registry
    if _looks_like_uuid(raw):
        if raw in registry:
            return raw

    # 2. Look up by display_name
    for uuid_key, meta in registry.items():
        if meta.get("display_name") == raw:
            return uuid_key

    # 3. Legacy fallback: directory exists under apps/
    apps_dir = get_project_root() / "apps"
    if (apps_dir / raw / "persona").is_dir():
        return raw

    # 4. UUID not in registry but directory exists
    if _looks_like_uuid(raw) and (apps_dir / raw).is_dir():
        return raw

    return raw


def get_app_instance_id(explicit: str | None = None) -> str:
    """Return the active digital employee instance UUID.

    Resolution order: explicit arg → ContextVar → env var → default.
    All inputs are resolved through resolve_instance_id() for UUID normalisation.
    """
    if explicit:
        return resolve_instance_id(explicit.strip("/") or "zero")
    ctx_val = _instance_id_var.get()
    if ctx_val:
        return resolve_instance_id(ctx_val)
    raw = (
        os.environ.get("DIGITAL_LIFE_INSTANCE_ID")
        or os.environ.get("L4_AGENT_ID")
        or os.environ.get("DIGITAL_LIFE_EMPLOYEE_ID")
        or ""
    ).strip("/")
    if raw:
        return resolve_instance_id(raw)
    return _default_instance_id()


def get_tool_whitelist(instance_id: str | None = None) -> list[str] | None:
    """实例级工具白名单 — apps/<iid>/config/app.yaml 的 tools.whitelist。

    条目可为 toolset 名（整组放行）或具体工具名（单点放行），与
    AIAgent.enabled_toolsets 的混合语义对齐。AND 叠加在 reason 层过滤之上：
    白名单只会收紧，不会越过 reason 层放行。
    未配置 / 空列表 / 解析失败 → None（全量行为，对老 app.yaml 零破坏）。
    路径走 get_instance_config_path（2026-11-16：服务实例二跳 def 层——
    与 is_tts_enabled 同族硬路径病根治，硬拼 apps/{sid} 服务读不到 def 的
    tools.whitelist）。
    """
    try:
        cfg_path = get_instance_config_path(instance_id)
        if not cfg_path or not Path(cfg_path).exists():
            return None
        cfg = yaml.safe_load(Path(cfg_path).read_text(encoding="utf-8")) or {}
    except Exception:
        return None
    tools = cfg.get("tools") or {}
    if not isinstance(tools, dict):
        return None
    wl = tools.get("whitelist")
    if isinstance(wl, list) and wl:
        items = [str(x).strip() for x in wl if str(x).strip()]
        return items or None
    return None


def get_instance_display_name(instance_id: str | None = None) -> str:
    """Return the human-readable display_name for an instance UUID."""
    uuid_key = get_app_instance_id(instance_id)
    registry = _load_registry()
    meta = registry.get(uuid_key, {})
    return meta.get("display_name") or uuid_key


# ── Registry mutations ─────────────────────────────────────────────────


def register_instance(uuid_str: str, display_name: str) -> None:
    """Add a new instance to the registry."""
    registry = _load_registry()
    registry[uuid_str] = {
        "display_name": display_name,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    _save_registry(registry)


def update_instance_display_name(uuid_str: str, display_name: str) -> None:
    """Update the display_name for an existing instance."""
    registry = _load_registry()
    if uuid_str not in registry:
        raise KeyError(f"Instance not found in registry: {uuid_str}")
    registry[uuid_str]["display_name"] = display_name
    _save_registry(registry)


def remove_instance_from_registry(uuid_str: str) -> None:
    """Remove an instance from the registry (does not delete files)."""
    registry = _load_registry()
    registry.pop(uuid_str, None)
    _save_registry(registry)


# ── ContextVar helpers ─────────────────────────────────────────────────


def set_current_instance_id(instance_id: str) -> contextvars.Token:
    """Set the current instance ID for the calling thread/coroutine subtree."""
    return _instance_id_var.set(instance_id)


def reset_current_instance_id(token: contextvars.Token) -> None:
    """Reset the instance ID to the previous value."""
    _instance_id_var.reset(token)


def current_instance_id() -> str:
    """当前实例 ID——仅 ContextVar/env，无默认兜底；没有上下文返回空串。

    与 get_app_instance_id 的差别：后者无上下文时回落到默认实例（对路径
    解析是对的），而"有没有实例上下文"本身有语义的场景（006：MCP 转发
    只在确有调用者时附带 X-DL-Instance 头）必须能区分出来。
    """
    try:
        ctx_val = _instance_id_var.get()
    except LookupError:
        ctx_val = ""
    if ctx_val:
        return ctx_val
    return (
        os.environ.get("DIGITAL_LIFE_INSTANCE_ID")
        or os.environ.get("L4_AGENT_ID")
        or os.environ.get("DIGITAL_LIFE_EMPLOYEE_ID")
        or ""
    ).strip("/")


def set_current_session_id(session_id: str) -> contextvars.Token:
    """Set the current session ID for the calling thread/coroutine subtree."""
    return _current_session_id_var.set(session_id)


def reset_current_session_id(token: contextvars.Token) -> None:
    """Reset the session ID to the previous value."""
    _current_session_id_var.reset(token)


def get_current_session_id() -> str:
    """Return the current session ID, or empty string if not set."""
    return _current_session_id_var.get()


# ── Project root ──────────────────────────────────────────────────────


_project_root_cache: tuple[str, Path] | None = None


def get_project_root() -> Path:
    """Return the repository root, or the DIGITAL_LIFE_ROOT data root when set.

    根目录重定向（全本地架构 M1，Mac 单机分发）：.app bundle 内的引擎代码
    只读且受签名完整性保护，运行数据/配置不能写回 bundle。分发壳启动引擎
    前设置 DIGITAL_LIFE_ROOT 指向用户数据根目录（如 ~/Library/Application
    Support/DigitalLife/root），bundle 内代码仅作首启拷贝源。设置后所有经
    本函数解析的 apps/ 实例数据与 config/ 全局配置都落在该目录；未设置时
    保持原仓库根推导（Path(__file__).parents[2]）行为不变。
    env 值原样返回、不校验存在（调用方各自 mkdir），仅做 expanduser
    （壳可能传字面 ~ 路径）；bundle 内模板类资产（首启拷贝源）走
    _code_root()，不受本重定向影响。
    """
    # 进程内按 env 签名缓存（2026-12-22 烧核根修第二刀）：本函数是全引擎最热
    # 路径函数，service-runner 每 tick×每活跃服务(1289)经它 realpath——曾独烧
    # 一个核（pathlib resolve 对 __file__ 逐级 stat/readlink）。env 变化即失效。
    global _project_root_cache
    env_root = os.environ.get("DIGITAL_LIFE_ROOT", "")
    if _project_root_cache and _project_root_cache[0] == env_root:
        return _project_root_cache[1]
    root = Path(env_root).expanduser() if env_root else Path(__file__).resolve().parents[2]
    _project_root_cache = (env_root, root)
    return root


def _code_root() -> Path:
    """Return the engine code root (bundle 内)，不受 DIGITAL_LIFE_ROOT 重定向影响。

    get_project_root() 被重定向到用户数据目录后，读取"首启拷贝源"资产
    （config/ 下的模板/示例文件）时走本函数——业务包（business/）同理属
    仓库资产，见 infrastructure/extension.py 的既有惯例。
    """
    return Path(__file__).resolve().parents[2]


# ── Instance-scoped paths (canonical) ──────────────────────────────────


def _service_def_id(runtime_id: str) -> str | None:
    """runtime_id 是服务型运行体时返回其 agent_def_id，否则 None。

    查询走 services.db 的 mtime 缓存（resolve_service_def）；表不存在 /
    id 不在表中一律 None——存量实例零额外开销、行为零变化（2026-09-29
    服务型改造，设计文档 v1.1 收束一：下游只认运行时身份，读配置时才
    service_id → agent_def_id 二跳）。
    """
    if not runtime_id:
        return None
    try:
        from infrastructure.persistence.services_registry import resolve_service_def
        return resolve_service_def(runtime_id)
    except Exception:
        return None


def resolve_runtime_dir(runtime_id: str) -> Path:
    """运行时身份 → 目录。

    实例型：apps/{id}/（原有布局）。
    服务型：apps/{agent_def_id}/services/{service_id}/（设计文档 D1=B：
    同一定义的服务共享定义层资产，服务目录只放运行时数据）。
    """
    def_id = _service_def_id(runtime_id)
    if def_id:
        return get_project_root() / "apps" / def_id / "services" / runtime_id
    return get_project_root() / "apps" / runtime_id


def get_instance_dir(instance_id: str | None = None) -> Path:
    """Return the runtime directory: apps/{uuid}/（实例）or apps/{def}/services/{sid}/（服务）"""
    return resolve_runtime_dir(get_app_instance_id(instance_id))


def get_instance_data_dir(instance_id: str | None = None) -> Path:
    """Return the runtime data directory for an instance: apps/{uuid}/data/"""
    return get_instance_dir(instance_id) / "data"


def get_instance_config_dir(instance_id: str | None = None) -> Path:
    """Return the instance config override directory: apps/{uuid}/config/"""
    return get_instance_dir(instance_id) / "config"


# ── Workspace resolution (shallow mode, 设计书 workspace浅层配置设计_v0.2) ──


def _load_yaml_if_exists(path: Path) -> dict:
    """安全读 yaml；不存在/解析失败返回空 dict（调用方按未配置处理）。"""
    try:
        if not path.is_file():
            return {}
        with open(path, "r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


class WorkspaceRefusedError(ValueError):
    """workspace.unregistered_fallback=reject 时抛出：实例未注册，拒绝解析工作区。

    ValueError 子类（设计书 §8.2）：消费层可精确 catch，也可按 ValueError 兼容。
    """


def _workspace_global_cfg() -> dict:
    """全局 default.yaml 的 workspace 段（缺省容错）。"""
    import yaml as _yaml  # noqa: F401  (顶部已 import，此处保可读)
    ws = _load_yaml_if_exists(get_global_default_config_path()).get("workspace")
    return ws if isinstance(ws, dict) else {}


def _workspace_fallback_dir(iid: str, policy: str, *, probe: bool = False):
    """未注册实例的降级落点（设计书第七节）。

    probe=True（只读展示，如 scheduler wake 注入）时永不 raise：reject 也降级为
    repo root + WARNING——wake 注入炸掉比展示一个降级路径伤害大得多。
    返回目录；非 probe 的 reject 才 raise。
    """
    log = logging.getLogger("digital_life.config")
    if policy == "tmp":
        log.warning("workspace: unregistered id %s -> tmp (policy=tmp)", iid)
        return Path(tempfile.gettempdir()) / "digital_life_workspace" / iid
    if policy == "reject":
        if probe:
            log.warning(
                "workspace: probe of unregistered id %s under reject -> repo root "
                "(display-only, no raise)", iid,
            )
            return get_project_root()
        log.warning("workspace: unregistered id %s rejected (policy=reject)", iid)
        raise WorkspaceRefusedError(
            f"workspace: instance {iid!r} not registered (policy=reject)"
        )
    # 默认 warn_repo_root：与 9/17 影子目录补丁（d88811d）行为一致
    log.warning(
        "workspace: unregistered id %s -> repo root (policy=warn_repo_root)", iid
    )
    return get_project_root()


def get_workspace_dir(instance_id: str | None = None, *, only_probe: bool = False) -> Path:
    """实例默认工作空间（设计书：workspace浅层配置设计_v0.2）。

    解析优先级：实例 app.yaml ``workspace_root`` > 全局
    ``workspace.root_template`` × {display_name} > legacy ``apps/<iid>/workspace``。
    首次访问 mkdir(parents=True)；创建失败 WARNING + 回落 legacy（实例不死）。
    沿用注册实例 guard：未注册 id 不创建任何新路径，按全局
    ``workspace.unregistered_fallback``（warn_repo_root|tmp|reject）降级。
    """
    log = logging.getLogger("digital_life.config")
    iid = get_app_instance_id(instance_id)

    # 服务型：挂项目的服务 → 项目内个人区 projects/{pid}/members/{sid}/
    # （草稿自由写；shared/ 共享区走 deliver 转正，见 domain/project/customer）；
    # 未挂项目 → 服务私有 workspace。两条路径都不读 def 的 app.yaml
    # workspace_root——那是定义层配置，会被同定义的所有服务共享，直接破坏隔离。
    if _service_def_id(iid):
        svc_ws = None
        try:
            # 业务工作区 provider（挂项目的服务 → 项目内个人区）——经扩展点
            # 注册；基座不知道"项目"是什么，未注册时回落私有 workspace。
            from infrastructure import extension

            svc_ws = extension.service_workspace_dir(iid)
        except Exception as exc:
            log.debug("workspace: extension provider failed for %s: %s", iid[:12], exc)
        if svc_ws is None:
            svc_ws = resolve_runtime_dir(iid) / "workspace"
        if only_probe:
            return svc_ws
        try:
            svc_ws.mkdir(parents=True, exist_ok=True)
            return svc_ws
        except OSError as exc:
            log.warning("workspace: service dir %s unusable (%s)", svc_ws, exc)
            return svc_ws

    if not is_registered_instance(iid):
        policy = str(
            _workspace_global_cfg().get("unregistered_fallback") or "warn_repo_root"
        )
        return _workspace_fallback_dir(iid, policy, probe=only_probe)

    legacy_ws = get_instance_dir(iid) / "workspace"
    gcfg = _workspace_global_cfg()
    if str(gcfg.get("mode") or "shallow") == "legacy":
        return legacy_ws

    # 1) 实例显式配置（zhp 9/17 拍板"默认给一个"：创建时写入，维护改这一行）
    app_cfg = _load_yaml_if_exists(get_instance_config_path(iid))
    raw = app_cfg.get("workspace_root")
    if isinstance(raw, str) and raw.strip():
        ws = Path(raw.strip()).expanduser()
    else:
        # 2) 全局模板渲染；display_name 缺席用 uuid 前 8 位，目录名永远人可读。
        #    缺省落数据根内 workspaces/（2026-11-06 zhp：Documents 受 macOS TCC
        #    保护，壳引擎每实例启动都弹权限——数据根 Application Support 不触发）
        template = gcfg.get("root_template")
        if not isinstance(template, str) or not template.strip():
            template = "{data_root}/workspaces/{instance_name}"
        name = get_instance_display_name(iid)
        if _looks_like_uuid(name):
            name = name[:8]
        ws = Path(template.strip().format(
            instance_name=name, data_root=str(get_project_root()))).expanduser()

    # only_probe=True：只解析不 mkdir——wake 注入等只读展示场景（设计书 §8.3），
    # 防止 scheduler 渲染文案时抢跑建目录。
    if only_probe:
        return ws

    # 3) mkdir 失败回落 legacy——浅层是优化不是依赖，实例永不停摆
    try:
        ws.mkdir(parents=True, exist_ok=True)
        return ws
    except OSError as exc:
        log.warning(
            "workspace: shallow dir %s unusable (%s); fallback to legacy %s",
            ws,
            exc,
            legacy_ws,
        )
        return legacy_ws


def get_instance_state_db_path(instance_id: str | None = None) -> Path:
    """Return the state DB path: apps/{uuid}/data/state.db"""
    return get_instance_data_dir(instance_id) / "state.db"


def get_instance_sessions_db_path(instance_id: str | None = None) -> Path:
    """Return the sessions DB path: apps/{uuid}/data/sessions.db"""
    return get_instance_data_dir(instance_id) / "sessions.db"


def get_instance_memories_dir(instance_id: str | None = None) -> Path:
    """Return the memories directory: apps/{uuid}/data/memories/"""
    return get_instance_data_dir(instance_id) / "memories"


def _definition_dir(runtime_id: str) -> Path | None:
    """服务型运行体的定义层目录 apps/{def}/；实例返回自身目录（退化二跳跳到自己）。

    persona/skills/app.yaml/secrets 都是定义层资产：同一 agent 定义派生的
    所有服务共享一份（设计文档 v1.1 收束二"要读配置的二跳"）。
    """
    def_id = _service_def_id(runtime_id)
    if def_id:
        return get_project_root() / "apps" / def_id
    return resolve_runtime_dir(runtime_id)


def get_instance_persona_path(instance_id: str | None = None) -> Path:
    """Return the runtime persona prompt path: apps/{uuid}/persona/LIFE_PERSONA.md（服务二跳到定义层）"""
    return _definition_dir(get_app_instance_id(instance_id)) / "persona" / "LIFE_PERSONA.md"


def get_instance_skills_dir(instance_id: str | None = None) -> Path:
    """Return the skills directory: apps/{uuid}/skills/（服务二跳到定义层共享技能）"""
    return _definition_dir(get_app_instance_id(instance_id)) / "skills"


def get_instance_config_path(instance_id: str | None = None) -> Path:
    """Return the canonical instance config path: apps/{uuid}/config/app.yaml.

    2026-06-17 重构后实例配置统一在 config/app.yaml（旧的 data/config.yaml 已废弃并删除）。
    读写都指向这里——prompts_override / set_instance_active / config_center 写到这里，
    load_runtime_config(path) / 日志读这里。维持单一信息源，避免再分裂。
    服务型二跳到定义层 app.yaml（模型/提示词覆盖等配置共享自 agent 定义）；
    服务级差异（capabilities/subscriptions）在 services 注册表，不在这里。
    """
    return _definition_dir(get_app_instance_id(instance_id)) / "config" / "app.yaml"


def get_instance_app_config_path(instance_id: str | None = None) -> Path:
    """Return the app config path: apps/{uuid}/config/app.yaml (飞书路由等实例配置)。"""
    return get_instance_dir(instance_id) / "config" / "app.yaml"


def get_instance_env_path(instance_id: str | None = None) -> Path:
    """Return the instance secrets env file: apps/{uuid}/config/secrets.env

    实际文件在 apps/<id>/config/secrets.env（不在 data/.env）——这是
    infrastructure/ai/config.py:60 / digital-life init / 各处 worker loader 共同
    认定的事实源。之前这里误返 data/.env，导致 ConfigCenter 写 GLM_API_KEY /
    FEISHU_APP_SECRET 等凭证时落到不存在的路径 → 改了不生效。
    服务型二跳到定义层 secrets.env（同一 agent 定义的服务共享密钥）。
    """
    iid = instance_id or get_app_instance_id()
    def_dir = _definition_dir(iid) if iid else None
    if def_dir is not None:
        return def_dir / "config" / "secrets.env"
    apps_root = get_project_root() / "apps"
    return apps_root / "default" / "config" / "secrets.env"




# ── Global config paths ───────────────────────────────────────────────


def get_global_config_dir() -> Path:
    """Return the global config directory: config/"""
    return get_project_root() / "config"


def get_global_event_types_path() -> Path:
    """Return the global event types YAML: config/event_types.yaml"""
    return get_global_config_dir() / "event_types.yaml"


def get_global_routines_path() -> Path:
    """Return the global routines YAML: config/routines.yaml"""
    return get_global_config_dir() / "routines.yaml"


def get_instance_routines_path(instance_id: str | None = None) -> Path:
    """Return per-instance routines YAML: apps/{iid}/config/routines.yaml.

    作息 2026-06-29 下沉到实例级后的路径。实例存在该文件时，routine_scheduler
    用实例版作息（完全覆盖全局）；不存在时回退全局 get_global_routines_path()
    （由 routine_scheduler.load_routines 决定回退逻辑，本函数只返路径）。

    与 get_instance_config_path 同级风格——作息是一个独立的有结构清单，
    不挤在 app.yaml 的扁平配置里。
    """
    # get_instance_config_path 返 app.yaml 文件，.parent 得到 config/ 目录。
    return get_instance_config_path(instance_id).parent / "routines.yaml"


def get_global_default_config_path() -> Path:
    """Return the global default config: config/default.yaml"""
    return get_global_config_dir() / "default.yaml"


def get_system_config_path() -> Path:
    """Return the system settings path: config/local.yaml（系统级唯一地址）.

    2026-11-10 zhp 拍板：系统设置页的配置独立于实例（此前整页落实例
    app.yaml/secrets.env=分层错误，切实例即漂移）。系统级字段（外观、
    全局凭据/策略、供应商档案等）统一落 config/local.yaml——机器级/密钥
    层（不入 git），custom_providers 已在此，不再造第三个文件。实例级
    字段（通道凭据/唤醒词/行为策略等）仍走 get_instance_config_path()。
    """
    return get_global_config_dir() / "local.yaml"


# ── voice_sense.yaml 缺失自动生成（全本地架构 M1）─────────────────────

# voice_sense.yaml 是 gitignore 的运行时可写文件（承载豆包等凭据，
# 网页语音控制台会实时回写），不会随 bundle 打包进用户数据目录。首启
# 数据根为空时由 ensure_voice_sense_config 落一份安全默认。
_VOICE_SENSE_FILENAME = "voice_sense.yaml"

# 凭据键：骨架照抄时一律清空（密钥不进用户数据目录；voxcpm.url 含内网
# 地址同样按凭据处理）。
_VOICE_SENSE_CREDENTIAL_KEYS = frozenset(
    {"app_id", "api_key", "api_secret", "access_token", "url"}
)

# 内置安全默认（config/voice_sense.yaml 与 .example.yaml 都不在时的兜底）。
# 字段骨架与仓库模板严格对齐（config/voice_sense.example.yaml）。
_VOICE_SENSE_BUILTIN: dict = {
    "enabled": False,
    "kws": {
        "model_dir": "",
        "keywords_file": "",
        "threshold": 0.2,
        "use_int8": True,
    },
    "asr": {"engine": "cloud"},
    "dialog": {"timeout_seconds": 120},
    "focus": {"timeout_seconds": 60, "retention_days": 3},
    "quiet_hours": {"start": "23:00", "end": "08:00"},
    "default_instance": "",
    "web_voice": {
        "default_instance": "",
        "ambient": True,
        "tts_voice": "",
        "barge_sensitivity": "high",
        "mode_note": "",
        "attention": "user",
        "stream_asr": {
            "provider": "",
            "app_id": "",
            "api_key": "",
            "api_secret": "",
        },
        "doubao": {"app_id": "", "access_token": ""},
        "voxcpm": {"url": "", "api_key": "", "voice": "", "quality": "standard"},
        "tts_rate": "+0%",
        "sens_min_chars": 2,
        "sens_imm_len": 6,
        "sens_imm_cov": 0.35,
        "sens_echo_cov": 0.6,
        "sens_hold_s": 0.8,
        "sens_energy_gate_db": -45.0,
    },
}


def get_voice_sense_config_path() -> Path:
    """Return the global voice_sense config path: config/voice_sense.yaml."""
    return get_global_config_dir() / _VOICE_SENSE_FILENAME


def _voice_sense_cleared_skeleton(data: object) -> object:
    """深拷贝骨架并清空凭据键的标量值（dict/list 结构原样保留）。"""
    if isinstance(data, dict):
        out: dict = {}
        for key, value in data.items():
            key_str = str(key)
            if (
                key_str in _VOICE_SENSE_CREDENTIAL_KEYS
                and not isinstance(value, (dict, list))
            ):
                out[key_str] = ""
            else:
                out[key_str] = _voice_sense_cleared_skeleton(value)
        return out
    if isinstance(data, list):
        return [_voice_sense_cleared_skeleton(item) for item in data]
    return data


def ensure_voice_sense_config(path: str | Path | None = None) -> Path:
    """config/voice_sense.yaml 缺失时生成一份安全默认并落盘，返回其路径。

    调用方约定：读取 voice_sense.yaml 前先调本函数（读不到且文件也不存在
    时生成再读）。已存在则原样返回——用户配置是唯一事实源，永不覆写。

    生成来源（依次回退）：
      1. bundle 代码里 config/voice_sense.yaml（现成工作副本）→ 照抄字段
         骨架、清空凭据值，enabled 强制 False；
      2. config/voice_sense.example.yaml 同样处理；
      3. 内置 _VOICE_SENSE_BUILTIN 安全默认（enabled=false、web_voice 含
         default_instance 空值与 stream_asr/doubao 空占位结构）。
    写盘失败仅 WARNING——生成是便利不是依赖，缺文件时读取方本就按内置
    默认值兜底（如 load_voice_sense_config 的 VoiceSenseConfig() 默认）。
    """
    target = Path(path) if path is not None else get_voice_sense_config_path()
    if target.is_file():
        return target

    skeleton: dict | None = None
    code_cfg_dir = _code_root() / "config"
    # 第二候选是入库的出厂基线副本 config/voice_sense.example.yaml——此前写成
    # voice_sense.yaml.example（仓库里没有这个名字），这一层兜底一直是死的
    for candidate in (code_cfg_dir / _VOICE_SENSE_FILENAME, code_cfg_dir / "voice_sense.example.yaml"):
        try:
            if candidate.is_file():
                data = yaml.safe_load(candidate.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data:
                    skeleton = _voice_sense_cleared_skeleton(data)
                    break
        except Exception:
            continue
    if skeleton is None:
        skeleton = _voice_sense_cleared_skeleton(_VOICE_SENSE_BUILTIN)
    # 安全默认的底线（无论骨架来自哪里）：
    #   - 永不自启语音采集；
    #   - 实例绑定不照抄（default_instance 是机器本地绑定，换了数据根
    #     就该留空由控制台/壳重新选择）；
    #   - stream_asr / doubao 空占位结构必须存在（控制台设置面板按此渲染）。
    skeleton["enabled"] = False
    skeleton["default_instance"] = ""
    web_voice = skeleton.get("web_voice")
    if not isinstance(web_voice, dict):
        web_voice = {}
        skeleton["web_voice"] = web_voice
    web_voice["default_instance"] = ""
    stream_asr = web_voice.get("stream_asr")
    if not isinstance(stream_asr, dict):
        stream_asr = {}
        web_voice["stream_asr"] = stream_asr
    for key in ("provider", "app_id", "api_key", "api_secret"):
        stream_asr.setdefault(key, "")
    doubao = web_voice.get("doubao")
    if not isinstance(doubao, dict):
        doubao = {}
        web_voice["doubao"] = doubao
    doubao.setdefault("app_id", "")
    doubao.setdefault("access_token", "")

    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        target.write_text(
            "# 由 infrastructure.config.ensure_voice_sense_config 自动生成：\n"
            "# 安全默认（enabled=false，凭据留空）。凭据推荐配到实例级：\n"
            "# /instance/<id>/config 的「语音对话」段，本文件仅作全局兜底。\n"
            + yaml.dump(
                skeleton,
                default_flow_style=False,
                allow_unicode=True,
                sort_keys=False,
            ),
            encoding="utf-8",
        )
    except OSError as exc:
        logging.getLogger("digital_life.config").warning(
            "voice_sense.yaml 自动生成失败（沿用读取方内置默认）: %s", exc
        )
    return target


# ── Legacy aliases (delegate to instance-scoped with default id) ──────


def get_runtime_home() -> Path:
    """Legacy: delegates to get_instance_data_dir()."""
    return get_instance_data_dir()


def get_runtime_config_path() -> Path:
    """Legacy: delegates to get_instance_config_path()."""
    return get_instance_config_path()


def get_runtime_env_path() -> Path:
    """Legacy: delegates to get_instance_env_path()."""
    return get_instance_env_path()


def get_runtime_memories_dir() -> Path:
    """Legacy: delegates to get_instance_memories_dir()."""
    return get_instance_memories_dir()


def get_runtime_state_db_path() -> Path:
    """Legacy: delegates to get_instance_state_db_path()."""
    return get_instance_state_db_path()


def get_app_instance_dir(instance_id: str | None = None) -> Path:
    """Legacy: delegates to get_instance_dir()."""
    return get_instance_dir(instance_id)


def get_app_persona_path(instance_id: str | None = None) -> Path:
    """Legacy: delegates to get_instance_persona_path()."""
    return get_instance_persona_path(instance_id)


def get_app_skills_dir(instance_id: str | None = None) -> Path:
    """Legacy: delegates to get_instance_skills_dir()."""
    return get_instance_skills_dir(instance_id)


# ── Instance discovery ────────────────────────────────────────────────


def discover_instances() -> list[str]:
    """Return UUIDs of all registered instances (from registry or legacy scan)."""
    registry = _load_registry()
    if registry:
        return list(registry.keys())
    # Legacy fallback: scan apps/ for persona/ subdirectories
    apps_dir = get_project_root() / "apps"
    if not apps_dir.exists():
        return []
    instances = []
    for entry in sorted(apps_dir.iterdir()):
        if entry.is_dir() and (entry / "persona").is_dir():
            instances.append(entry.name)
    return instances


def is_instance_active(instance_id: str) -> bool:
    """Check whether an instance is active (should be started on boot).

    Single source of truth: apps/<id>/config/app.yaml → active field.
    Default True if instance dir exists (未显式置 active 的老实例回退为启用)。
    服务型运行体的判活源是 services 注册表 status（active/archived）——
    不能读定义层 app.yaml（runtime_kind: definition 会误判）。
    agent 定义目录永远 False——定义不是可运行实例，InstanceSupervisor 不
    拉起它；它的运行体是 services 表里的服务，由服务调度循环按需拉起。
    """
    if _service_def_id(instance_id):
        try:
            from infrastructure.persistence import services_registry

            svc = services_registry.lookup_service(instance_id)
            return bool(svc) and svc["status"] == services_registry.SERVICE_STATUS_ACTIVE
        except Exception:
            return False

    app_yaml = get_instance_config_path(instance_id)
    if app_yaml.exists():
        try:
            cfg = yaml.safe_load(app_yaml.read_text(encoding="utf-8")) or {}
            if isinstance(cfg, dict):
                if str(cfg.get("runtime_kind") or "").strip() == "definition":
                    return False
                if "active" in cfg:
                    return bool(cfg["active"])
        except Exception:
            pass

    instance_dir = get_project_root() / "apps" / instance_id
    return instance_dir.is_dir()


def set_instance_active(instance_id: str, active: bool) -> None:
    """Set the active flag for an instance. True = start on boot, False = paused."""
    cfg_path = get_instance_config_path(instance_id)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg = {}
    if cfg_path.exists():
        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    cfg["active"] = active
    cfg_path.write_text(
        yaml.dump(cfg, default_flow_style=False, allow_unicode=True), encoding="utf-8"
    )


def discover_active_instances() -> list[str]:
    """Return only instances whose active flag is True."""
    return [i for i in discover_instances() if is_instance_active(i)]


__all__ = [
    # Canonical (prefer these)
    "discover_active_instances",
    "discover_instances",
    "ensure_voice_sense_config",
    "get_app_instance_id",
    "get_current_session_id",
    "get_global_config_dir",
    "get_global_default_config_path",
    "get_global_event_types_path",
    "get_global_routines_path",
    "get_instance_config_dir",
    "get_instance_config_path",
    "get_instance_app_config_path",
    "get_instance_data_dir",
    "get_instance_dir",
    "get_instance_display_name",
    "WorkspaceRefusedError",
    "get_instance_env_path",
    "get_instance_memories_dir",
    "get_instance_persona_path",
    "get_instance_sessions_db_path",
    "get_instance_skills_dir",
    "get_instance_state_db_path",
    "get_project_root",
    "get_voice_sense_config_path",
    "register_instance",
    "remove_instance_from_registry",
    "reset_current_instance_id",
    "reset_current_session_id",
    "resolve_instance_id",
    "set_current_instance_id",
    "set_current_session_id",
    "update_instance_display_name",
    # Legacy (delegate to instance-scoped)
    "get_app_instance_dir",
    "get_app_persona_path",
    "get_app_skills_dir",
    "get_runtime_config_path",
    "get_runtime_env_path",
    "get_runtime_home",
    "get_runtime_memories_dir",
    "get_runtime_state_db_path",
]
