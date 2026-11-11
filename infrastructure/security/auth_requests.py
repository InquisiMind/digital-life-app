"""授权请求簿（005 M2 下一刀 · 2026-11-06）。

档位/路径守卫拦截时生成 auth_request：落盘待决清单 + 推前端授权卡；
用户决定（允许/永久允许目录/拒绝）→ 会话放行集合/授权目录更新 → agent 直接重试。
不做同步挂起——拒绝即时返回、批准后重试放行，贴合事件驱动架构。

存储：数据根 var/auth_requests.json（原子写）；会话放行集仅内存（重启失效=合理）。
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_LOCK = threading.Lock()
# 会话级放行：(instance_id, tool, args_fingerprint)——用户批准后本次会话内同形调用直行
_SESSION_ALLOW: set[tuple[str, str, str]] = set()
_TTL_S = 30 * 60   # 未决请求 30 分钟过期（agent 可能早已换了话题）


def _store_path() -> Path:
    from infrastructure.config import get_project_root

    return get_project_root() / "var" / "auth_requests.json"


def _load_all() -> list[dict[str, Any]]:
    p = _store_path()
    try:
        return json.loads(p.read_text(encoding="utf-8")) or []
    except Exception:
        return []


def _save_all(items: list[dict[str, Any]]) -> None:
    p = _store_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def _fingerprint(args: dict[str, Any] | None) -> str:
    try:
        return json.dumps(args or {}, ensure_ascii=False, sort_keys=True)[:512]
    except Exception:
        return str(args)[:512]


def args_fingerprint(args: dict[str, Any] | None) -> str:
    return _fingerprint(args)


def create(instance_id: str, tool: str, args: dict[str, Any] | None,
           reason: str, level: str) -> dict[str, Any]:
    """守卫拦截时落一条待决授权请求。"""
    req = {
        "id": uuid.uuid4().hex[:12],
        "instance_id": instance_id,
        "tool": tool,
        "args_fp": _fingerprint(args),
        "args": args or {},
        "reason": reason,
        "level": level,
        "created_at": time.time(),
        "status": "pending",
    }
    with _LOCK:
        items = [r for r in _load_all()
                 if r.get("status") == "pending" and time.time() - r.get("created_at", 0) < _TTL_S]
        items.append(req)
        _save_all(items)
    logger.info("[auth] 请求授权 %s %s (%s)", tool, req["id"], level)
    return req


def is_session_allowed(instance_id: str, tool: str, args: dict[str, Any] | None) -> bool:
    """用户批准过同形调用 → 本次会话直行。"""
    with _LOCK:
        return (instance_id, tool, _fingerprint(args)) in _SESSION_ALLOW


def allow_session(instance_id: str, tool: str, args: dict[str, Any] | None) -> None:
    with _LOCK:
        _SESSION_ALLOW.add((instance_id, tool, _fingerprint(args)))


def list_pending(instance_id: str | None = None) -> list[dict[str, Any]]:
    with _LOCK:
        now = time.time()
        items = [r for r in _load_all()
                 if r.get("status") == "pending" and now - r.get("created_at", 0) < _TTL_S
                 and (instance_id is None or r.get("instance_id") == instance_id)]
    # 前端只要摘要，不回传完整参数（可能含敏感值）
    return [{"id": r["id"], "tool": r["tool"], "reason": r["reason"],
             "level": r["level"], "created_at": r["created_at"],
             "args_preview": json.dumps(r.get("args") or {}, ensure_ascii=False)[:200]}
            for r in items]


def decide(req_id: str, decision: str) -> dict[str, Any]:
    """decision: allow | always_dir | deny。返回被决定的请求（供端点回执）。"""
    with _LOCK:
        items = _load_all()
        hit = None
        for r in items:
            if r.get("id") == req_id and r.get("status") == "pending":
                hit = r
                break
        if hit is None:
            return {}
        hit["status"] = decision
        hit["decided_at"] = time.time()
        _save_all(items)
    if decision in ("allow", "always_dir"):
        allow_session(hit["instance_id"], hit["tool"], hit.get("args"))
    if decision == "always_dir":
        # 永久允许：把请求里带过的路径参数目录追加进 security.allowed_paths
        target = _first_path_arg(hit.get("args") or {})
        if target:
            _append_allowed_dir(hit["instance_id"], target)
    logger.info("[auth] 决定 %s %s → %s", hit["tool"], req_id, decision)
    return hit


def _first_path_arg(args: dict[str, Any]) -> str:
    for key in ("path", "file_path", "output_path", "save_path", "download_path", "dir"):
        v = str(args.get(key) or "").strip()
        if v:
            return v
    return ""


def _append_allowed_dir(instance_id: str, target: str) -> None:
    try:
        import yaml

        from infrastructure.config import get_instance_config_path

        p = get_instance_config_path(instance_id)
        cfg = yaml.safe_load(p.read_text(encoding="utf-8")) or {} if p.exists() else {}
        if not isinstance(cfg, dict):
            cfg = {}
        sec = cfg.get("security") if isinstance(cfg.get("security"), dict) else {}
        paths = list(sec.get("allowed_paths") or [])
        target = str(Path(target).expanduser().resolve())
        if target not in paths:
            paths.append(target)
        sec["allowed_paths"] = paths
        cfg["security"] = sec
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True), encoding="utf-8")
        logger.info("[auth] 已授权目录追加 %s", target)
    except Exception as exc:
        logger.warning("[auth] allowed_paths 追加失败：%s", exc)
