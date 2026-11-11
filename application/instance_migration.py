"""实例搬家·导入后订阅对账。

2026-11-07 zhp 定案语义：导入实例时对账它订阅的资产——
技能 / MCP 工具（模块）/ 事件。目标环境存在的直接用；不存在的不订阅
（从 app.yaml 摘除引用并出报告），保证实例在新环境一次点亮。

分层：本模块是应用层用例（知道订阅语义与资产目录）；纯压缩包生成/加载在
infrastructure.instance_archive，互不依赖对方的领域知识。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger("digital_life.instance_migration")


def _catalog_skill_names(root: Path) -> set[str]:
    """目标环境可用技能名全集（system/shared 两层公有目录 + 各实例 personal）。

    口径对齐 system_routes._build_skills_catalog：interfaces/skills +
    shared/skills + apps/*/skills；跳过 . _ 开头目录。
    """
    names: set[str] = set()
    for base in (root / "interfaces" / "skills", root / "shared" / "skills"):
        if base.is_dir():
            for entry in base.iterdir():
                if entry.is_dir() and not entry.name.startswith((".", "_")):
                    names.add(entry.name)
    apps = root / "apps"
    if apps.is_dir():
        for inst in apps.iterdir():
            personal = inst / "skills"
            if personal.is_dir():
                for entry in personal.iterdir():
                    if entry.is_dir() and not entry.name.startswith((".", "_")):
                        names.add(entry.name)
    return names


def _known_module_ids(root: Path) -> set[str] | None:
    """目标环境已注册模块 id 全集（只读 module store；读不到返回 None=跳过校验）。

    module 机制在演进中（ecosystem v1），这里只做存在性查询，不写它的存储。
    """
    try:
        from infrastructure.module_store import STORE

        items = STORE.list() or []
        return {str(it.get("module_id") or it.get("id") or "") for it in items} - {""}
    except Exception as exc:  # noqa: BLE001 —— 存储在演进，读不到就对账跳过
        logger.info("module store 不可读，导入对账跳过模块面: %s", exc)
        return None


def _known_event_type_ids(root: Path) -> set[str] | None:
    """目标环境全局事件类型 id 全集（config/event_types.yaml，读不到 None）。"""
    try:
        from infrastructure.config import get_global_event_types_path

        path = get_global_event_types_path()
        if not path.exists():
            return None
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        events = data.get("event_types") if isinstance(data, dict) else None
        if isinstance(events, dict):
            return set(events.keys())
        if isinstance(events, list):
            return {str(e.get("type_id")) for e in events if isinstance(e, dict)}
        return set()
    except Exception as exc:  # noqa: BLE001 —— 注册表读不到就跳过校验
        logger.info("事件类型注册表不可读，导入对账跳过事件面: %s", exc)
        return None


def _prune(refs: list[str], known: set[str] | None, label: str) -> dict[str, Any]:
    """通用对账：known=None 表示无法校验（原样保留）；缺失项摘除并报告。"""
    if known is None:
        return {"checked": False, "reason": f"{label}资产目录不可读，订阅原样保留", "kept": refs, "missing": []}
    missing = sorted(r for r in refs if r not in known)
    kept = [r for r in refs if r in known]
    return {"checked": True, "kept": kept, "missing": missing, "pruned": bool(missing)}


def reconcile_imported_instance(instance_dir: Path, root: Path) -> dict[str, Any]:
    """导入落位后对账订阅面，缺的从 app.yaml 摘除。返回对账报告。"""
    cfg_path = Path(instance_dir) / "config" / "app.yaml"
    report: dict[str, Any] = {"app_yaml_changed": False}
    if not cfg_path.exists():
        report["note"] = "无 config/app.yaml，跳过订阅对账"
        return report
    data = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}

    # ── 技能：app.yaml skills 列表 vs 目标技能目录 ──
    skills = [str(s) for s in (data.get("skills") or []) if str(s).strip()]
    skills_report = _prune(skills, _catalog_skill_names(root), "技能")
    if skills_report.get("pruned"):
        data["skills"] = skills_report["kept"]
        report["app_yaml_changed"] = True
    report["skills"] = skills_report

    # ── MCP 工具（模块）：实例订阅条目落位后对模块存在性（机制演进中，best-effort） ──
    module_refs = [str(m) for m in (data.get("modules") or []) if str(m).strip()]
    known_modules = _known_module_ids(root)
    modules_report = _prune(module_refs, known_modules, "模块")
    if modules_report.get("pruned"):
        data["modules"] = modules_report["kept"]
        report["app_yaml_changed"] = True
    report["modules"] = modules_report

    # ── 事件：实例配置当前不携带事件订阅（事件门由基座/业务层注册，属全局
    #    资源，随引擎走）——只校验注册表可读性，给出明示而非默默跳过 ──
    known_events = _known_event_type_ids(root)
    report["events"] = {
        "checked": known_events is not None,
        "note": "实例配置不携带事件订阅；事件类型是全局资源，随目标环境引擎走",
        "registry_types": len(known_events) if known_events is not None else None,
    }

    if report["app_yaml_changed"]:
        cfg_path.write_text(
            yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )
    return report
