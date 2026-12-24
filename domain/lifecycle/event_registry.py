"""L4 事件注册表 — 以 config/event_types.yaml 为唯一数据源。

所有 12 种事件类型定义在 YAML 文件中，无 Python 硬编码定义或 heartbeat.py 回退。
实例级 prompt 覆写通过热加载在运行时应用到注册表。

事件类型结构（EventTypeDefinition）：
  type_id: 事件标识（如 message、timer、initiative）
  display_name: 显示名称
  description: 描述
  priority: 优先级（越高越优先唤醒）
  prompt_template: 唤醒时注入的事件层模板（落历史）
  note_template:   提示层模板（yaml `note:`，临时注入不落历史）
  trigger_type: 触发类型（external/cron/system）
  debounce_window_s: 防抖窗口（秒）
  merge_policy: 合并策略（latest/accumulate/count）
  storm_defer: 防抖窗口要不要带「风暴延后攒批」（缺省 True；False=只并队列里
               还没被取走的同类事件，绝不延后叫醒——人叫语音用）
"""

from __future__ import annotations

import logging
from pathlib import Path

from domain.core.models import EventTriggerType, EventTypeDefinition
from infrastructure.persistence.repositories.events import InMemoryEventRegistry

logger = logging.getLogger(__name__)

_registry = InMemoryEventRegistry()


def _parse_debounce_window(value) -> tuple[int, int]:
    """解析 debounce_window_s 配置，统一返回 (min, max) 的 tuple。

    支持两种格式：
      int:    30 → (30, 30)  固定窗口
      [a, b]: [20, 40] → (20, 40)  范围内随机窗口

    范围窗口的意义：让多实例的 wake 时点自然错峰，避免同时响应
    群消息导致并行 LLM call 抢资源。
    """
    if isinstance(value, (list, tuple)):
        if len(value) >= 2:
            lo, hi = int(value[0]), int(value[1])
            if lo > hi:
                lo, hi = hi, lo
            return (max(0, lo), max(0, hi))
        if len(value) == 1:
            v = max(0, int(value[0]))
            return (v, v)
        return (0, 0)
    try:
        v = int(value)
        return (v, v)
    except (TypeError, ValueError):
        return (0, 0)


def _load_yaml_config() -> dict[str, dict]:
    """从 config/event_types.yaml 加载所有事件类型定义。"""
    try:
        # config/ 全局配置落点走 get_project_root()（DIGITAL_LIFE_ROOT 重定向）。
        # event_types.yaml 是引擎内置只读定义（无运行时写入方），bundle 分发
        # 下首启拷贝前数据根可能尚无此文件——此时回退 _code_root() 读 bundle
        # 拷贝源，保证引擎定义不因重定向而丢失。
        from infrastructure.config import _code_root, get_project_root

        config_path = get_project_root() / "config" / "event_types.yaml"
        if not config_path.exists():
            fallback = _code_root() / "config" / "event_types.yaml"
            if fallback.exists():
                config_path = fallback
            else:
                logger.warning("event_types.yaml not found at %s", config_path)
                return {}
        import yaml
        with open(config_path, "r", encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
        merged = raw.get("event_types", {}) or {}
        # 模块事件类型（config/module_event_types.yaml）并入——管理 API 动态注册的持久层
        module_path = _module_types_path()
        if module_path.exists():
            try:
                with open(module_path, "r", encoding="utf-8") as f:
                    mod_raw = yaml.safe_load(f) or {}
                for type_id, cfg in (mod_raw.get("event_types") or {}).items():
                    if isinstance(cfg, dict) and type_id not in merged:
                        merged[type_id] = cfg
            except Exception as exc:
                logger.warning("failed to merge module_event_types.yaml: %s", exc)
        # 用户改过的全局唤醒模板（config/event_templates_override.yaml）覆盖
        # 出厂定义——出厂 yaml 随引擎升级会被整替换，用户编辑必须另落一层
        # overlay（2026-11-11 zhp：内置事件支持改全局唤醒模版）。同 key 覆盖
        # （与 module 合并"只补缺"不同：这里语义就是用户要改这个出厂事件）。
        override_path = _user_override_path()
        if override_path.exists():
            try:
                with open(override_path, "r", encoding="utf-8") as f:
                    ov_raw = yaml.safe_load(f) or {}
                for type_id, cfg in (ov_raw.get("event_types") or {}).items():
                    if not (isinstance(cfg, dict) and type_id in merged):
                        continue
                    # 同 key 覆盖语义对模板族两键同构生效（事件层/提示层）；
                    # 缺哪个键就只覆盖出现的那个。
                    if cfg.get("wake_prompt"):
                        merged[type_id]["wake_prompt"] = str(cfg["wake_prompt"])
                    if cfg.get("note"):
                        merged[type_id]["note"] = str(cfg["note"])
            except Exception as exc:
                logger.warning("failed to merge event_templates_override.yaml: %s", exc)
        return merged
    except Exception as exc:
        logger.warning("failed to load event_types.yaml: %s", exc)
        return {}


def _entry_from_cfg(type_id: str, cfg: dict):
    trigger_type_str = cfg.get("trigger_type", "external")
    try:
        trigger_type = EventTriggerType(trigger_type_str)
    except ValueError:
        trigger_type = EventTriggerType.EXTERNAL
    return EventTypeDefinition(
        type_id=type_id,
        display_name=cfg.get("display_name", type_id),
        trigger_type=trigger_type,
        payload_schema=cfg.get("payload_schema", {}),
        prompt_template=cfg.get("wake_prompt", ""),
        note_template=str(cfg.get("note", "") or ""),
        allowed_tools=tuple(cfg.get("allowed_tools", [])),
        context_policy=cfg.get("context_policy", {}),
        auth_policy={},
        description=cfg.get("description", ""),
        priority=int(cfg.get("priority", 5)),
        debounce_window_s=_parse_debounce_window(cfg.get("debounce_window_s", 0)),
        merge_policy=cfg.get("merge_policy", "latest"),
        consumption_policy=cfg.get("consumption_policy", "on_detail"),
        trigger_description=cfg.get("trigger_description", ""),
        module=cfg.get("module", "base"),
        storm_defer=str(cfg.get("storm_defer", True)).strip().lower()
        not in ("false", "0", "no", "off"),
    )


def register_extension_types() -> int:
    """并入业务扩展事件类型（extension 注册的额外 yaml）。

    可重入：已注册的 type 以扩展定义整体替换（业务类型归业务定义）。
    在 load_extensions() 完成后调用——业务 activate 比本模块首次 import
    晚时，靠这里补齐。
    """
    from infrastructure import extension

    n = 0
    for path in extension.event_type_files():
        try:
            import yaml
            raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except Exception as exc:
            logger.warning("failed to load extension event types %s: %s", path, exc)
            continue
        for type_id, cfg in (raw.get("event_types") or {}).items():
            if not isinstance(cfg, dict):
                continue
            entry = _entry_from_cfg(type_id, cfg)
            if _registry.get(type_id) is not None:
                _registry._definitions[type_id] = entry
            else:
                try:
                    _registry.register(entry)
                except ValueError:
                    pass
            n += 1
    return n


def _module_types_path():
    """模块事件类型的持久化文件（config/module_event_types.yaml）。

    与基座 event_types.yaml 分文件：模块类型是运行时动态注册的
    （管理 API 添加模块时写入），基座类型是引擎内置只读定义。
    """
    from infrastructure.config import get_project_root

    return get_project_root() / "config" / "module_event_types.yaml"


def _user_override_path() -> Path:
    """用户改过的全局唤醒模板持久层（config/event_templates_override.yaml）。

    出厂 event_types.yaml 随包升级整体替换，用户编辑不能写进去；overlay
    读时并入（_load_all），与 module_event_types.yaml 同构的第二持久层。
    （2026-11-11 zhp：内置事件支持改全局唤醒模版，实例级另有 app.yaml
    prompts_override 渲染时优先）
    """
    from infrastructure.config import get_project_root

    return get_project_root() / "config" / "event_templates_override.yaml"


def _read_types_file(path: Path) -> dict[str, dict] | None:
    """读一份 {event_types: {id: cfg}} 形式的文件 → {id: cfg}。文件不存在 = 空；读不出来 = None。"""
    try:
        if not path.exists():
            return {}
        import yaml
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as exc:
        logger.warning("event types file unreadable: %s (%s)", path, exc)
        return None
    return {str(k): dict(v) for k, v in (raw.get("event_types") or {}).items() if isinstance(v, dict)}


def register_module_event_type(type_id: str, cfg: dict) -> None:
    """注册（或更新）一个模块事件类型：内存注册表 + 持久化落盘。

    管理面添加模块时调用。type_id 必须带模块命名空间（<module>.<event>），
    路由层负责校验；本函数信任调用方已做命名空间检查。
    """
    import yaml

    from infrastructure.filesystem import atomic_write_text

    # 归属从命名空间派生（<module>.<event>），显式声明优先
    cfg.setdefault("module", type_id.rsplit(".", 1)[0] if "." in type_id else "base")
    entry = _entry_from_cfg(type_id, cfg)
    if _registry.get(type_id) is not None:
        _registry._definitions[type_id] = entry
    else:
        _registry.register(entry)

    path = _module_types_path()
    data: dict = {}
    if path.exists():
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except Exception:
            logger.warning("module_event_types.yaml unreadable, rewriting: %s", path)
            data = {}
    types = _module_types_table(data)
    cfg["module"] = entry.module
    types[type_id] = cfg
    atomic_write_text(path, yaml.safe_dump(data, allow_unicode=True, sort_keys=True))
    logger.info("MODULE_EVENT_TYPE_REGISTERED id=%s module=%s", type_id, entry.module)


def _module_types_table(data: dict) -> dict:
    """module_event_types.yaml 里的 event_types 表，保证是个字典。

    文件里写着 `event_types: null`（注销过模块的引擎就是这样）时，setdefault 拿回来的是空值，
    往里写会崩，之后任何模块的事件类型都登记不上。这里统一归成空表再写回去。
    """
    types = data.get("event_types")
    if not isinstance(types, dict):
        types = data["event_types"] = {}
    return types


def unregister_module_events(module_id: str) -> int:
    """注销一个模块的全部事件类型（内存注册表 + module_event_types.yaml）。

    模块删除时调用（2026-11-10 zhp：模块中心可删）。返回注销条数。"""
    import yaml

    from infrastructure.filesystem import atomic_write_text

    owned = [tid for tid in _registry._definitions
             if getattr(_registry._definitions[tid], "module", "") == module_id]
    for tid in owned:
        _registry._definitions.pop(tid, None)

    path = _module_types_path()
    removed = len(owned)
    if path.exists():
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except Exception:
            data = {}
        types = _module_types_table(data)
        stale = [tid for tid in types if str(tid).startswith(f"{module_id}.")]
        for tid in stale:
            types.pop(tid, None)
        removed = max(removed, len(stale))
        atomic_write_text(path, yaml.safe_dump(data, allow_unicode=True, sort_keys=True))
    if owned:
        logger.info("MODULE_EVENT_TYPES_UNREGISTERED module=%s n=%d", module_id, len(owned))
    return removed


def module_of_event_type(type_id: str) -> str:
    """事件归属模块 id；"base" = 基座自有类型（元数据，非约束）。"""
    entry = _registry.get(type_id)
    return entry.module if entry else "base"


def _register_all() -> None:
    """从 event_types.yaml 构建注册表——唯一数据源（+ 扩展点业务类型 + 模块类型）。"""
    yaml_configs = _load_yaml_config()

    for type_id, cfg in yaml_configs.items():
        try:
            _registry.register(_entry_from_cfg(type_id, cfg))
        except ValueError:
            pass  # idempotent on re-import


# 注册表装好那一刻，两份运行时会被改写的文件长这样（对账基准：之后别的进程改了文件，按差重放）
_module_types_layer: dict[str, dict] | None = _read_types_file(_module_types_path())
_override_layer: dict[str, dict] | None = _read_types_file(_user_override_path())


def sync_event_types() -> bool:
    """让注册表跟上磁盘上后来改过的两层：模块事件类型、全局模板覆写。

    引擎是「主进程 + 每个实例一个执行进程」，注册表每个进程各一份，启动时按文件装一次。
    装模块、改模板都发生在主进程（它的注册表当场改了）；执行进程不自己重放一遍文件，
    就得等到重启才认识新的事件类型、还在用旧模板。执行进程每拍唤醒前调这里。
    两份文件和上次对账时一样就什么都不做。出厂定义（event_types.yaml）和扩展点登记的
    类型不归这里管，不动。返回注册表动没动。
    """
    global _module_types_layer, _override_layer
    module_now = _read_types_file(_module_types_path())
    override_now = _read_types_file(_user_override_path())
    if module_now is None or override_now is None:
        return False  # 文件这会儿读不出来（正被改写、写坏了）：这一拍不对账，下一拍再看
    module_before = _module_types_layer if _module_types_layer is not None else {}
    override_before = _override_layer if _override_layer is not None else {}
    if module_now == module_before and override_now == override_before:
        return False
    _module_types_layer, _override_layer = module_now, override_now
    factory = _factory_types()
    touched = [
        type_id for type_id in sorted(set(module_before) | set(module_now) | set(override_before) | set(override_now))
        if _replay_type(type_id, module_now, module_before, override_now, override_before, factory)
    ]
    if touched:
        logger.info("EVENT_TYPES_SYNCED types=%s", touched)
    return bool(touched)


def _replay_type(type_id: str, module_now: dict, module_before: dict, override_now: dict,
                 override_before: dict, factory: dict) -> bool:
    """一个类型按文件现状重放：模块层给定义（出厂已有同名类型时让给出厂，同启动时的规矩），
    覆写层盖模板。只管模块层的类型和出厂类型的模板，别处登记进来的类型不碰。"""
    from dataclasses import replace

    current = _registry.get(type_id)
    removed = False
    if type_id in module_before and type_id not in module_now and type_id not in factory and current is not None:
        del _registry._definitions[type_id]  # 模块注销了（卸载时从文件里删掉）
        removed, current = True, None
    if type_id in module_now and type_id not in factory:
        cfg = dict(module_now[type_id])
        cfg.setdefault("module", type_id.rsplit(".", 1)[0] if "." in type_id else "base")
        entry = _entry_from_cfg(type_id, cfg)
    elif type_id in factory and current is not None:
        # 先回到出厂，再盖覆写：撤掉的覆写才回得去
        base = factory[type_id]
        entry = replace(current, prompt_template=str(base.get("wake_prompt") or ""),
                        note_template=str(base.get("note") or ""))
    else:
        return removed  # 覆写文件里留着、注册表里却没有的类型：和启动时一样不管
    layer = override_now.get(type_id) or {}
    if layer.get("wake_prompt"):
        entry = replace(entry, prompt_template=str(layer["wake_prompt"]))
    if layer.get("note"):
        entry = replace(entry, note_template=str(layer["note"]))
    if current == entry:
        return removed
    if current is None:
        _registry.register(entry)
    else:
        _registry._definitions[type_id] = entry
    return True


_register_all()


def get_user_template_overrides() -> dict[str, dict[str, str]]:
    """读全局模板覆写 {type_id: {"wake_prompt":…, "note":…}}（模板族同构）。

    双通道（2026-12-03 zhp）：事件层/提示层两键同构存取。只出现用户改过
    的键（缺键=该层跟随出厂）。
    """
    p = _user_override_path()
    if not p.exists():
        return {}
    try:
        import yaml
        raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        out = {}
        for type_id, cfg in (raw.get("event_types") or {}).items():
            if not isinstance(cfg, dict):
                continue
            entry = {}
            if cfg.get("wake_prompt"):
                entry["wake_prompt"] = str(cfg["wake_prompt"])
            if cfg.get("note"):
                entry["note"] = str(cfg["note"])
            if entry:
                out[str(type_id)] = entry
        return out
    except Exception:
        return {}


def set_user_template_override(type_id: str, prompt: str | None,
                               note: str | None = None) -> bool:
    """写/清全局模板覆写并热应用。prompt/note 为空 = 该层恢复出厂。

    双通道（2026-12-03 zhp）：事件层（wake_prompt）与提示层（note）同构
    写入——同 key 覆盖语义，只动传入的层；两层都空且无存量 = 删整个键。
    """
    if type_id not in _registry._definitions:
        return False
    import yaml as _yaml
    p = _user_override_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        # 出厂基线先算好（热应用回落用），再落盘——半写状态不留盘
        effective = str(prompt).strip() if (prompt and str(prompt).strip()) else get_factory_prompt(type_id)
        effective_note = str(note).strip() if (note is not None and str(note).strip()) else get_factory_prompt(type_id, layer="note")
        raw = {}
        if p.exists():
            raw = _yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        types = raw.get("event_types") or {}
        entry = dict(types.get(type_id) or {})
        if prompt is not None:
            if str(prompt).strip():
                entry["wake_prompt"] = str(prompt)
            else:
                entry.pop("wake_prompt", None)
        if note is not None:
            if str(note).strip():
                entry["note"] = str(note)
            else:
                entry.pop("note", None)
        if entry:
            types[type_id] = entry
        else:
            types.pop(type_id, None)
        if types:
            raw["event_types"] = types
        else:
            raw.pop("event_types", None)
        if raw:
            p.write_text(_yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
        elif p.exists():
            p.unlink()
        # 热应用（不重启生效）：只动传入的层，另一层保持现值
        from dataclasses import replace
        definition = _registry.get(type_id)
        if definition:
            _registry._definitions[type_id] = replace(
                definition,
                prompt_template=effective or "" if prompt is not None else definition.prompt_template,
                note_template=effective_note or "" if note is not None else definition.note_template,
            )
        return True
    except Exception as exc:
        logger.warning("set_user_template_override(%s) failed: %s", type_id, exc)
        return False


def _factory_types() -> dict[str, dict]:
    """出厂 event_types.yaml 原文 {type_id: cfg}。数据根没有时回退代码目录，同 _load_yaml_config。"""
    try:
        from infrastructure.config import _code_root, get_project_root
        import yaml
        cfg_path = get_project_root() / "config" / "event_types.yaml"
        if not cfg_path.exists():
            cfg_path = _code_root() / "config" / "event_types.yaml"
        if not cfg_path.exists():
            return {}
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        return {str(k): v for k, v in (raw.get("event_types") or {}).items() if isinstance(v, dict)}
    except Exception:
        return {}


def get_factory_prompt(type_id: str, layer: str = "wake_prompt") -> str:
    """出厂模板值——overlay/实例覆写的对照基线，也是「恢复出厂」的落点。

    layer = "wake_prompt"（事件层）| "note"（提示层），双通道同构。

    基座类型在 config/event_types.yaml；模块/业务登记的类型（deskop.*、
    town.event…）不在基座里，它们的出厂=登记时那份（module_event_types.yaml）。
    只认基座的话，模板编辑页对这两类显示空白，清空覆写还会把模板抹成空串
    （2026-12-24 zhp「有两个事件里面没内容」的现场）。
    """
    base = _factory_types().get(type_id) or {}
    value = str(base.get(layer) or "")
    if value:
        return value
    module_layer = (_read_types_file(_module_types_path()) or {}).get(type_id) or {}
    return str(module_layer.get(layer) or "")


def get_instance_template_override(instance_id: str | None, type_id: str) -> str:
    """读实例级模板覆写（app.yaml prompts_override.{type_id}）；空 = 跟随全局。

    渲染时读取（heartbeat._resolve_event_prompt），不再在 import 时一次性
    折进全局注册表——那个时机拿不到正确实例上下文，多实例会串模板。
    """
    if not instance_id:
        try:
            from infrastructure.config import get_app_instance_id
            instance_id = get_app_instance_id()
        except Exception:
            return ""
    try:
        from infrastructure.config import get_instance_config_path
        import yaml
        cfg_path = get_instance_config_path(instance_id)
        if not cfg_path.exists():
            return ""
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        ov = raw.get("prompts_override") or {}
        return str(ov.get(type_id) or "") if isinstance(ov, dict) else ""
    except Exception:
        return ""


def set_instance_template_override(instance_id: str, type_id: str, prompt: str | None) -> bool:
    """写/清实例级模板覆写（app.yaml prompts_override 段）。空 = 清除跟随全局。

    整文件 safe_dump 写回（与 _write_model_cfg 同姿势）；含注释行拒绝写。
    """
    if type_id not in _registry._definitions:
        return False
    try:
        from infrastructure.config import get_instance_config_path
        import yaml
        cfg_path = get_instance_config_path(instance_id)
        old = cfg_path.read_text(encoding="utf-8") if cfg_path.exists() else ""
        if any(line.lstrip().startswith("#") for line in old.splitlines()):
            logger.warning("instance app.yaml has comments — refusing auto write")
            return False
        cfg = yaml.safe_load(old) or {} if old else {}
        ov = cfg.get("prompts_override") or {}
        if isinstance(ov, dict):
            if prompt and str(prompt).strip():
                ov[type_id] = str(prompt)
            else:
                ov.pop(type_id, None)
            if ov:
                cfg["prompts_override"] = ov
            else:
                cfg.pop("prompts_override", None)
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")
        return True
    except Exception as exc:
        logger.warning("set_instance_template_override(%s, %s) failed: %s", instance_id, type_id, exc)
        return False


# ─────────────────────────── Registry accessors ────────────────────────────


def get_event_type(type_id: str) -> EventTypeDefinition | None:
    """返回 type_id 的注册定义，未注册返回 None。"""
    return _registry.get(type_id)


def list_event_types() -> tuple[EventTypeDefinition, ...]:
    """返回所有已注册的事件类型定义。"""
    return _registry.list()


def resolve_prompt_template(type_id: str) -> str | None:
    """从注册表中解析 type_id 的 prompt 模板。"""
    definition = _registry.get(type_id)
    if definition and definition.prompt_template:
        return definition.prompt_template
    return None


def resolve_allowed_tools(type_id: str) -> tuple[str, ...]:
    """返回 type_id 的允许工具列表，未注册返回空元组。"""
    definition = _registry.get(type_id)
    if definition:
        return definition.allowed_tools
    return ()


def resolve_event_config(type_id: str) -> dict:
    """返回 type_id 的完整事件配置（priority, debounce_window_s, merge_policy, consumption_policy, storm_defer）。"""
    definition = _registry.get(type_id)
    if not definition:
        return {}
    return {
        "priority": definition.priority,
        "debounce_window_s": definition.debounce_window_s,
        "merge_policy": definition.merge_policy,
        "consumption_policy": definition.consumption_policy,
        # 防抖窗口要不要带「风暴延后攒批」（False=只并队列里已有的，不延后）
        "storm_defer": getattr(definition, "storm_defer", True),
    }


def validate_event_type(type_id: str, *, raise_on_unknown: bool = False) -> bool:
    """校验 type_id 是否已注册。

    Args:
        type_id: 事件类型字符串。
        raise_on_unknown: True 时未知类型抛 ValueError；False 时仅 warning。
    Returns:
        True 已注册，False 未注册。
    """
    if _registry.get(type_id) is not None:
        return True
    if raise_on_unknown:
        raise ValueError(f"unregistered event type: {type_id!r}")
    logger.warning("unregistered event type emitted: %r — consider registering it", type_id)
    return False


__all__ = [
    "get_event_type",
    "list_event_types",
    "resolve_prompt_template",
    "resolve_allowed_tools",
    "resolve_event_config",
    "sync_event_types",
    "validate_event_type",
]
