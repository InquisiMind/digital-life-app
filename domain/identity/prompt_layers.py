"""Digital-life gateway prompt providers."""

from __future__ import annotations

import os
from typing import Any

from infrastructure.config import get_instance_app_config_path


def _digital_life_prompts_enabled() -> bool:
    raw = os.getenv("DIGITAL_LIFE_PROMPTS_ENABLED", "true").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _load_prompt_overrides() -> dict[str, str]:
    try:
        import yaml

        # 实例配置统一在 config/app.yaml；旧的 data/config.yaml 已废弃
        cfg_path = get_instance_app_config_path()
        if not cfg_path.exists():
            return {}
        with cfg_path.open(encoding="utf-8") as handle:
            cfg = yaml.safe_load(handle) or {}
        overrides = cfg.get("prompts_override", {})
        if isinstance(overrides, dict):
            return {
                str(key): str(value)
                for key, value in overrides.items()
                if value is not None
            }
    except Exception:
        pass
    return {}


def _prompt(name: str, default: str, overrides: dict[str, str]) -> str:
    return (overrides.get(name, default) or "").strip()


