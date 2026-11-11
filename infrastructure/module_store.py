"""模块注册表与 token 管理 — 生态模块机制的系统级存储（G1）。

specs/ecosystem-module-mechanism.md §0/§1 的落点：
- ``config/modules.json``：模块条目（身份/授权/状态/运行配置）的单一来源
- token 签发/轮换/撤销：明文只在签发响应出现一次，落盘只存 sha256
- 校验链的前两环：token 有效性 × 类型 ∈ 授权书（schema 校验与 emit 在路由层）

只做存储与凭据，不含 HTTP（路由层在 application/api/module_routes.py，
进程监督在 infrastructure/connector_supervisor.py）。
"""

from __future__ import annotations

import hashlib
import logging
import re
import secrets
import threading
from typing import Any, Optional

logger = logging.getLogger("digital_life.module_store")

_TOKEN_PREFIX = "dlk_"
_ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,63}$")
_DEFAULT_RATE_LIMIT = 60  # 每分钟事件提交上限（60s 滑窗）


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class ModuleStore:
    """config/modules.json 的内存缓存 + 原子落盘。线程安全（引擎/网关两处访问）。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._modules: dict[str, dict[str, Any]] = {}
        self._loaded = False

    # ── 落盘 ──────────────────────────────────────────────────────────

    def _path(self):
        from infrastructure.config import get_project_root

        return get_project_root() / "config" / "modules.json"

    def _load(self) -> None:
        if self._loaded:
            return
        path = self._path()
        if path.exists():
            try:
                import json

                data = json.loads(path.read_text(encoding="utf-8"))
                self._modules = {
                    mid: rec for mid, rec in (data.get("modules") or {}).items()
                    if isinstance(rec, dict)
                }
            except Exception:
                logger.warning("modules.json unreadable, starting empty: %s", path, exc_info=True)
                self._modules = {}
        self._loaded = True

    def _save(self) -> None:
        import json

        from infrastructure.filesystem import atomic_write_text

        atomic_write_text(
            self._path(),
            json.dumps({"modules": self._modules}, ensure_ascii=False, indent=2),
        )

    # ── 查询 ──────────────────────────────────────────────────────────

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            self._load()
            out = []
            for rec in self._modules.values():
                pub = {k: v for k, v in rec.items() if k != "token_hash"}
                out.append(pub)
            return sorted(out, key=lambda r: r.get("created_at", ""))

    def get(self, module_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            self._load()
            rec = self._modules.get(module_id)
            if rec is None:
                return None
            return {k: v for k, v in rec.items() if k != "token_hash"}

    def _get_internal(self, module_id: str) -> Optional[dict[str, Any]]:
        self._load()
        return self._modules.get(module_id)

    # ── 签发 / 轮换 / 撤销 ────────────────────────────────────────────

    def register(
        self,
        name: str,
        events: list[str],
        *,
        author: str = "",
        version: str = "1.0.0",
        description: str = "",
        config_schema: Optional[list[dict]] = None,
        runtime: Optional[dict] = None,
        rate_limit: int = _DEFAULT_RATE_LIMIT,
    ) -> dict[str, Any]:
        """注册模块并签发 token。返回 {"module_id", "token", "record"}——token 明文仅此处可得。"""
        module_id = self._slugify(name)
        if not events:
            raise ValueError("module must declare at least one event type")
        bad = [e for e in events if not e.startswith(f"{module_id}.")]
        if bad:
            raise ValueError(f"event types must be namespaced as {module_id}.<event>: {bad}")
        with self._lock:
            self._load()
            if module_id in self._modules:
                raise ValueError(f"module id already exists: {module_id}")
            token = _TOKEN_PREFIX + secrets.token_urlsafe(24)
            from datetime import datetime, timezone

            record = {
                "id": module_id,
                "name": name,
                "kind": "external",
                "author": author,
                "version": version,
                "description": description,
                "events": list(dict.fromkeys(events)),
                "rate_limit": int(rate_limit),
                "config_schema": config_schema or [],
                "runtime": runtime or {},
                "config": {},
                "enabled": True,
                "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            self._modules[module_id] = {**record, "token_hash": _hash_token(token)}
            self._save()
            logger.info("MODULE_REGISTERED id=%s events=%s", module_id, record["events"])
            return {"module_id": module_id, "token": token, "record": record}

    def rotate(self, module_id: str) -> Optional[str]:
        """轮换 token：旧 token 立即失效，新明文仅本次返回。"""
        with self._lock:
            rec = self._get_internal(module_id)
            if rec is None:
                return None
            token = _TOKEN_PREFIX + secrets.token_urlsafe(24)
            rec["token_hash"] = _hash_token(token)
            self._save()
            logger.info("MODULE_TOKEN_ROTATED id=%s", module_id)
            return token

    def revoke(self, module_id: str) -> bool:
        """撤销：token 哈希清空，验证链从此 401。"""
        with self._lock:
            rec = self._get_internal(module_id)
            if rec is None:
                return False
            rec["token_hash"] = None
            self._save()
            logger.info("MODULE_TOKEN_REVOKED id=%s", module_id)
            return True

    def delete(self, module_id: str) -> bool:
        """删除模块注册（2026-11-10 zhp：模块中心可删，预设模块同权）。

        记录整体移除=token 自然失效（验证链 401）、授权书/启停态一并消失；
        事件类型清理由路由层调 event_registry.unregister_module_events。
        """
        with self._lock:
            if self._get_internal(module_id) is None:
                return False
            # dict 语义删除（2026-11-10 实锤）：原写法 [m for m in self._modules
            # if m.get(...)] 对 dict 迭代出的是键字符串，赋回去把存储打烂
            # （后续任何 m.get 全崩 500，模块中心删除恒失败）。
            self._modules.pop(module_id, None)
            self._save()
            logger.info("MODULE_DELETED id=%s", module_id)
            return True

    def set_enabled(self, module_id: str, enabled: bool) -> bool:
        """总闸（系统级启停）：停用后网关拒绝其事件（403），实例订阅面不动。"""
        with self._lock:
            rec = self._get_internal(module_id)
            if rec is None:
                return False
            rec["enabled"] = bool(enabled)
            self._save()
            return True

    def update_events(self, module_id: str, events: list[str]) -> None:
        """扩授权书（新增事件类型）：校验命名空间后并入并落盘。"""
        bad = [e for e in events if not e.startswith(f"{module_id}.")]
        if bad:
            raise ValueError(f"event types must be namespaced as {module_id}.<event>: {bad}")
        with self._lock:
            rec = self._get_internal(module_id)
            if rec is None:
                raise KeyError(module_id)
            rec["events"] = list(dict.fromkeys((rec.get("events") or []) + list(events)))
            self._save()
            logger.info("MODULE_GRANT_EXTENDED id=%s events=%s", module_id, rec["events"])

    # ── 校验链前两环 ─────────────────────────────────────────────────

    def verify_token(self, token: str) -> Optional[dict[str, Any]]:
        """Bearer token → 模块公开记录；无效/已撤销返回 None（HTTP 401）。"""
        if not token or not token.startswith(_TOKEN_PREFIX):
            return None
        digest = _hash_token(token)
        with self._lock:
            self._load()
            for rec in self._modules.values():
                if rec.get("token_hash") == digest:
                    return {k: v for k, v in rec.items() if k != "token_hash"}
            return None

    @staticmethod
    def authorize_emit(record: dict[str, Any], type_id: str) -> bool:
        """授权书校验：类型必须在该模块声明的 events 里。"""
        return type_id in (record.get("events") or [])

    @staticmethod
    def is_enabled(record: dict[str, Any]) -> bool:
        return bool(record.get("enabled", False))

    @staticmethod
    def rate_limit_of(record: dict[str, Any]) -> int:
        try:
            return max(1, int(record.get("rate_limit") or _DEFAULT_RATE_LIMIT))
        except (TypeError, ValueError):
            return _DEFAULT_RATE_LIMIT

    # ── 业务参数（config_schema 驱动，引擎代存） ─────────────────────

    def get_config(self, module_id: str) -> Optional[dict[str, Any]]:
        rec = self.get(module_id)
        return None if rec is None else dict(rec.get("config") or {})

    def set_config(self, module_id: str, config: dict[str, Any]) -> bool:
        with self._lock:
            rec = self._get_internal(module_id)
            if rec is None:
                return False
            rec["config"] = dict(config)
            self._save()
            return True

    # ── 内部 ─────────────────────────────────────────────────────────

    @staticmethod
    def _slugify(name: str) -> str:
        slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
        if not _ID_RE.match(slug):
            raise ValueError(f"cannot derive module id from name: {name!r}")
        return slug


STORE = ModuleStore()
