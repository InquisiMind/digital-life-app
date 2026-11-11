"""Persona context selector.

Employee-specific persona text is an app asset, stored under
``apps/{employee_id}/persona/LIFE_PERSONA.md``.  The memory context layer only
selects and loads that material for prompt assembly.
"""

from __future__ import annotations

from pathlib import Path

MISSING_LIFE_PERSONA = (
    "Persona is loaded from apps/{employee_id}/persona/LIFE_PERSONA.md. "
    "Create that file in the digital employee app space."
)


def get_life_persona_path(instance_id: str | None = None) -> Path:
    """Return the app-space persona prompt path for an employee instance.

    服务型：服务目录下存在 persona 覆盖（overlay）时优先，否则二跳
    定义层共享 persona（D1=B，行为不变）。
    """
    if instance_id:
        try:
            from domain.identity.agent_definition import persona_path

            overlay = persona_path(instance_id)
            if overlay is not None and overlay.exists():
                return overlay
        except Exception:  # noqa: BLE001 — 覆盖层异常时回退共享路径
            pass
    from infrastructure.config import get_app_persona_path

    return get_app_persona_path(instance_id)


def _structured_header(instance_id: str | None) -> str:
    """结构化身份头（2026-11-06 zhp：名字解耦定案）——名字/角色来自 app.yaml
    结构化字段，人设正文只写个性。显示名改动即时联动，不再要求人设文本
    手动同步（配置页曾因此只能把名字字段藏起来的死结就此解开）。存量人设
    文件自带「# 意识内核」头的不拼（原样兼容）。"""
    if not instance_id:
        return ""
    try:
        import yaml

        from infrastructure.config import get_project_root

        p = get_project_root() / "apps" / instance_id / "config" / "app.yaml"
        if not p.is_file():
            return ""
        cfg = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        name = str(cfg.get("display_name") or "").strip()
        if not name:
            return ""
        role = str(cfg.get("role") or "").strip() or "数字生命"
        return f"# 意识内核：我是谁\n\n- **名字**：{name}\n- **角色**：{role}\n\n"
    except Exception:
        return ""


def load_life_persona(instance_id: str | None = None) -> str:
    """Load the active employee persona from the app-space instance directory."""
    try:
        content = get_life_persona_path(instance_id).read_text(encoding="utf-8").strip()
        if content:
            if not content.startswith("# 意识内核"):
                head = _structured_header(instance_id)
                if head:
                    return head + content
            return content
    except Exception:
        return MISSING_LIFE_PERSONA
    return MISSING_LIFE_PERSONA


LIFE_PERSONA = load_life_persona()


__all__ = [
    "LIFE_PERSONA",
    "MISSING_LIFE_PERSONA",
    "get_life_persona_path",
    "load_life_persona",
]
