"""居民实例的批量生命周期（FR-007/008/009/010；计划决策 1）。

每人文件契约（模块直接写，引擎按 app.yaml 扫描发现实例）：
  config/app.yaml            active/whitelist/town 归属/prompts_override，无 born_at、无通道、无技能
  config/secrets.env         复制建镇助手的模型密钥
  config/event_subscriptions.yaml  只订阅 town.event（订阅闸兜底）
  persona/LIFE_PERSONA.md    入戏人格（含只有本人知道的秘密）
  persona/L4_PROMPT.md       实例级生命周期提示词整段替换（FR-014）

创建走 POST /api/system/instances（引擎侧负责目录骨架/state.db/affair），
随后模块覆写上述文件；激活/停止走 active 端点（即时 spawn/stop）。
"""

from __future__ import annotations

import shutil
import uuid
from pathlib import Path
from typing import Any

import yaml

import town.config as config
from town.engine.http import EngineError, request

RESIDENT_TOOLS = [
    "mcp_town_look", "mcp_town_go", "mcp_town_say", "mcp_town_do", "mcp_town_give",
    "recall_memory", "rest",
]


def _read_builder_key(builder_iid: str) -> str:
    """读建镇助手的 LLM_API_KEY；占位符/缺失按未配置处理。"""
    try:
        for line in (_builder_dir(builder_iid) / "config" / "secrets.env"
                     ).read_text(encoding="utf-8").splitlines():
            if line.startswith("LLM_API_KEY="):
                return line.split("=", 1)[-1].strip()
    except OSError:
        pass
    return ""


def create_instance(display_name: str, role: str, builder_iid: str,
                    persona_md: str, l4_md: str, run_id: str, rid: str) -> str:
    """创建一个居民实例，返回 iid。失败抛 EngineError（调用方负责回滚）。"""
    result = request("POST", "/api/system/instances",
                     body={"display_name": display_name, "tagline": role})
    iid = ((result or {}).get("instance") or {}).get("id") or ""
    if not iid:
        raise EngineError(f"创建实例失败：{result}")
    _overwrite_files(iid, display_name, role, builder_iid, persona_md, l4_md, run_id, rid)
    return iid


def _builder_dir(builder_iid: str) -> Path:
    return config.APPS_DIR / builder_iid


def _overwrite_files(iid: str, display_name: str, role: str, builder_iid: str,
                     persona_md: str, l4_md: str, run_id: str, rid: str) -> None:
    idir = config.APPS_DIR / iid
    cfg_dir = idir / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)

    # 模型块沿用建镇助手（同 provider/base_url；密钥在 secrets.env）。
    # builder 用 follow_default 而机器级 default_provider 缺失时，解析不出
    # base_url → 居民永远走「未配置模型」兜底（本机实测踩中）——此时显式落到
    # 仓库约定的 GLM 编码端点（_gen_config 同款默认），密钥已随 secrets 复制。
    model_block: dict[str, Any] = {}
    try:
        bcfg = yaml.safe_load(
            (_builder_dir(builder_iid) / "config" / "app.yaml").read_text(encoding="utf-8")) or {}
        model_block = bcfg.get("model") or {}
    except Exception:  # noqa: BLE001 — 读不到就交给默认（provider glm）
        model_block = {}
    if not model_block.get("base_url") or not model_block.get("name"):
        model_block = {
            "name": str(model_block.get("name") or "glm-5.2"),
            "provider": "glm",
            "base_url": str(model_block.get("base_url")
                            or "https://open.bigmodel.cn/api/coding/paas/v4"),
        }
    workspace_root = config.REPO_ROOT / "workspaces" / display_name

    app_cfg = {
        "active": False,
        "display_name": display_name,
        "role": role,
        "sort_order": 900,
        "workspace_root": str(workspace_root),
        "model": model_block or {"name": "glm-5.2", "provider": "glm"},
        "agent": {"reasoning_depth": "quick"},
        "channels": {},           # 隔离沙盒：无外部通道（FR-012）
        "skills": [],
        "town": {"run": run_id, "resident": rid, "builder": builder_iid},
        "tools": {"whitelist": list(RESIDENT_TOOLS)},
        "prompts_override": {"town.event": "{headline}\n\n{body}"},
        # 有意不写 born_at：居民不做出生唤醒（FR-045）
    }
    (cfg_dir / "app.yaml").write_text(
        yaml.safe_dump(app_cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")

    # 密钥复制建镇助手（已接受的取舍：同机单用户，密钥明文随实例走）
    src_secrets = _builder_dir(builder_iid) / "config" / "secrets.env"
    if src_secrets.exists():
        shutil.copyfile(src_secrets, cfg_dir / "secrets.env")

    (cfg_dir / "event_subscriptions.yaml").write_text(
        "subscribed:\n  - town.event\n", encoding="utf-8")

    persona_dir = idir / "persona"
    persona_dir.mkdir(parents=True, exist_ok=True)
    (persona_dir / "LIFE_PERSONA.md").write_text(persona_md, encoding="utf-8")
    (persona_dir / "L4_PROMPT.md").write_text(l4_md, encoding="utf-8")

    # 清掉引擎默认播种、与小镇无关的资产（技能/作息/人设模板余量）
    for stale in (idir / "skills",):
        if stale.is_dir():
            shutil.rmtree(stale, ignore_errors=True)
    routines = cfg_dir / "routines.yaml"
    if routines.exists():
        routines.unlink()


def activate(iid: str, active: bool) -> None:
    """POST active——active=true 即时 spawn，false 即时停止。"""
    request("POST", f"/api/system/instances/{iid}/active", body={"active": active},
            timeout=60.0)


def export_instance(iid: str, dest_dir: Path) -> Path:
    """GET export → 存档目录（FR-010：先存档再删除；失败则中止删除）。"""
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"town-resident-{iid}.tgz"
    data = request("GET", f"/api/system/instances/{iid}/export", raw=True, timeout=120.0)
    dest.write_bytes(data)
    return dest


def delete_instance(iid: str) -> None:
    request("DELETE", f"/api/system/instances/{iid}", timeout=120.0)


def town_owned_instances(run_id: str | None = None) -> list[dict[str, str]]:
    """扫描 apps/ 下带 town 归属键的实例（解散/重开/残留清理都用它）。"""
    out: list[dict[str, str]] = []
    if not config.APPS_DIR.is_dir():
        return out
    for entry in sorted(config.APPS_DIR.iterdir()):
        cfg = entry / "config" / "app.yaml"
        if not cfg.exists():
            continue
        try:
            data = yaml.safe_load(cfg.read_text(encoding="utf-8")) or {}
        except Exception:  # noqa: BLE001 — 坏配置不拦扫描
            continue
        town = data.get("town")
        if not isinstance(town, dict):
            continue
        if run_id and town.get("run") != run_id:
            continue
        out.append({"iid": entry.name,
                    "run": str(town.get("run", "")),
                    "resident": str(town.get("resident", "")),
                    "display_name": str(data.get("display_name", "")),
                    "active": bool(data.get("active"))})
    return out


def new_iid() -> str:
    return str(uuid.uuid4())
