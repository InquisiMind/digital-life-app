"""模块本地配置——环境变量优先，其次 modules/town/config.yaml。

不读基座 config/（机器级 local.yaml 是引擎的），凭据独立管理；
仓库根由包位置推导（modules/town/town/config.py → 上三级）。
"""

from __future__ import annotations

import os
from pathlib import Path

# 仓库根：town/config.py → town → town(外层) → modules → 仓库根
REPO_ROOT = Path(__file__).resolve().parents[3]
MODULE_DIR = REPO_ROOT / "modules" / "town"
APPS_DIR = REPO_ROOT / "apps"


def _from_env_or_yaml(env_key: str, yaml_key: str, default: str = "") -> str:
    v = os.environ.get(env_key, "").strip()
    if v:
        return v
    try:
        import yaml

        p = MODULE_DIR / "config.yaml"
        if p.exists():
            data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            return str(data.get(yaml_key) or "").strip()
    except Exception:  # noqa: BLE001 — 配置缺失等同默认值
        pass
    return default


def engine_base_url() -> str:
    return _from_env_or_yaml("TOWN_ENGINE_URL", "engine_url", "http://127.0.0.1:8642").rstrip("/")


def listen_port() -> int:
    return int(_from_env_or_yaml("TOWN_PORT", "port", "8790"))


def data_dir() -> Path:
    d = Path(_from_env_or_yaml("TOWN_DATA_DIR", "data_dir", str(MODULE_DIR / "data")))
    d.mkdir(parents=True, exist_ok=True)
    return d


def db_path() -> Path:
    return data_dir() / "town.db"


def archives_dir() -> Path:
    d = data_dir() / "archives"
    d.mkdir(parents=True, exist_ok=True)
    return d


def token_path() -> Path:
    return data_dir() / "token"


def llm_base_url() -> str:
    """一句话生成用的 OpenAI 兼容端点（与引擎同款约定）。"""
    return _from_env_or_yaml(
        "TOWN_LLM_BASE_URL", "llm_base_url",
        "https://open.bigmodel.cn/api/coding/paas/v4").rstrip("/")


def llm_api_key() -> str:
    return _from_env_or_yaml("TOWN_LLM_API_KEY", "llm_api_key", "")


def llm_model() -> str:
    return _from_env_or_yaml("TOWN_LLM_MODEL", "llm_model", "glm-5.2")
