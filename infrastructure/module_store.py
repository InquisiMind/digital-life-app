"""模块注册表与 token 管理 — 生态模块机制的系统级存储（G1）。

specs/ecosystem-module-mechanism.md §0/§1 的落点：
- ``config/modules.json``：模块条目（身份/授权/状态/运行配置）的单一来源
- token 签发/轮换/撤销：明文只在签发响应出现一次，落盘只存 sha256
- 校验链的前两环：token 有效性 × 类型 ∈ 授权书（schema 校验与 emit 在路由层）

只做存储与凭据，不含 HTTP（路由层在 application/api/module_routes.py，
声明读取在 infrastructure/module_manifest.py，
进程监督在 infrastructure/connector_supervisor.py）。

模块数据目录 config/module_data/<id>/（§0.5 对接标准第 1 条，监督器启动时从这里取）：
- connection.json  令牌 + 网关地址——登记/轮换时写入，撤销/删除时清掉
- config.json      业务参数（config_schema 驱动）——保存配置时写入，模块只读
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import threading
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("digital_life.module_store")

_TOKEN_PREFIX = "dlk_"
_DEFAULT_RATE_LIMIT = 60  # 每分钟事件提交上限（60s 滑窗）
# 声明里随重装更新的字段；令牌、启停态、业务配置、创建时间不在其中
_DECLARATION_FIELDS = (
    "name", "author", "version", "description", "runtime", "config_schema",
    "tools", "cli", "source_dir", "rate_limit",
)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def module_data_dir(module_id: str):
    """模块数据目录：config/module_data/<id>/（不入 git；凭据、业务参数、连接器日志都在这）。"""
    from infrastructure.config import get_project_root

    return get_project_root() / "config" / "module_data" / module_id


def _write_private(path, data: dict[str, Any]) -> Path:
    """数据目录文件原子写入，权限 0600（connection.json 里是明文令牌）。"""
    from infrastructure.filesystem import atomic_write_text

    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    try:
        os.chmod(path, 0o600)
    except OSError:  # Windows / 某些文件系统不支持：目录本身已是用户私有
        pass
    return path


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
                # source_dir 相对形态（出厂模板 2026-12-25）：按数据根补全成
                # 绝对路径——消费方（模块技能目录/连接器启动）只认绝对路径。
                from infrastructure.config import get_project_root as _gpr

                root = Path(_gpr())
                for rec in self._modules.values():
                    sd = str(rec.get("source_dir") or "")
                    if sd and not os.path.isabs(sd):
                        rec["source_dir"] = str((root / sd).resolve())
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
        source_dir: str = "",
        tools: Optional[list[dict]] = None,
        cli: str = "",
    ) -> dict[str, Any]:
        """注册模块并签发 token。返回 {"module_id", "token", "record"}——token 明文仅此处可得。

        events 可空（§0.1：契约必填，内容可空——纯声明或只供工具的模块）。
        """
        module_id = self._slugify(name)
        bad = [e for e in events if not e.startswith(f"{module_id}.")]
        if bad:
            raise ValueError(f"event types must be namespaced as {module_id}.<event>: {bad}")
        with self._lock:
            self._load()
            if module_id in self._modules:
                raise ValueError(f"module id already exists: {module_id}")
            token = _TOKEN_PREFIX + secrets.token_urlsafe(24)
            from datetime import datetime, timezone

            record = self._new_record(
                module_id, name, list(dict.fromkeys(events)), author=author, version=version,
                description=description, rate_limit=rate_limit, config_schema=config_schema or [],
                runtime=runtime or {}, source_dir=source_dir, tools=tools or [], cli=cli,
                created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
            self._modules[module_id] = {**record, "token_hash": _hash_token(token)}
            self._save()
            logger.info("MODULE_REGISTERED id=%s events=%s", module_id, record["events"])
            return {"module_id": module_id, "token": token, "record": record}

    def upsert(self, manifest: dict[str, Any]) -> dict[str, Any]:
        """按一份模块声明登记或更新（从目录安装）。

        首次安装 = register + 签发 token；重新安装 = 只更新声明字段（_DECLARATION_FIELDS），
        令牌、启停态、业务配置、创建时间原样不动。授权书取并集：运行期经管理面扩过的
        事件类型不因重装而丢。返回 {"module_id", "token"（仅首次非空）, "record", "created"}。
        """
        module_id = manifest["id"]
        events = [str(e["id"]) for e in manifest.get("events") or []]
        bad = [e for e in events if not e.startswith(f"{module_id}.")]
        if bad:
            raise ValueError(f"event types must be namespaced as {module_id}.<event>: {bad}")
        # tools 原样入表：引用型条目（只有 mcp 名 + ref_only）留在声明里，
        # 安装时据此只写带启动信息的服务（application/api/module_routes）
        tools = [dict(t) for t in (manifest.get("tools") or [])]
        with self._lock:
            self._load()
            existing = self._modules.get(module_id)
            if existing is None:
                token = _TOKEN_PREFIX + secrets.token_urlsafe(24)
                from datetime import datetime, timezone

                record = self._new_record(
                    module_id, manifest["name"], events, author=manifest.get("author", ""),
                    version=manifest.get("version") or "0.0.0",
                    description=manifest.get("description", ""),
                    rate_limit=int(manifest.get("rate_limit") or _DEFAULT_RATE_LIMIT),
                    config_schema=list(manifest.get("config_schema") or []),
                    runtime=dict(manifest.get("runtime") or {}),
                    source_dir=str(manifest.get("dir") or ""), tools=tools,
                    cli=str(manifest.get("cli") or ""),
                    created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
                self._modules[module_id] = {**record, "token_hash": _hash_token(token)}
                created = True
            else:
                token = ""
                # 并集且保序：原有授权书在前，声明里新加的在后
                merged = list(dict.fromkeys(
                    [str(e) for e in (existing.get("events") or [])] + events))
                declaration = {
                    "name": manifest["name"],
                    "author": manifest.get("author", ""),
                    "version": manifest.get("version") or "0.0.0",
                    "description": manifest.get("description", ""),
                    "rate_limit": int(manifest.get("rate_limit") or _DEFAULT_RATE_LIMIT),
                    "config_schema": list(manifest.get("config_schema") or []),
                    "runtime": dict(manifest.get("runtime") or {}),
                    "source_dir": str(manifest.get("dir") or ""),
                    "tools": tools,
                    "cli": str(manifest.get("cli") or ""),
                    "events": merged,
                }
                existing.update(declaration)
                created = False
            self._save()
            record = {k: v for k, v in self._modules[module_id].items() if k != "token_hash"}
        logger.info("MODULE_%s id=%s events=%s", "INSTALLED" if created else "REINSTALLED",
                    module_id, record["events"])
        return {"module_id": module_id, "token": token, "record": record, "created": created}

    @staticmethod
    def _new_record(module_id: str, name: str, events: list[str], *, author: str, version: str,
                    description: str, rate_limit: int, config_schema: list, runtime: dict,
                    source_dir: str, tools: list, cli: str, created_at: str) -> dict[str, Any]:
        return {
            "id": module_id,
            "name": name,
            "kind": "external",
            "author": author,
            "version": version,
            "description": description,
            "events": list(events),
            "rate_limit": int(rate_limit),
            "config_schema": config_schema,
            "runtime": runtime,
            "tools": tools,
            "cli": cli,
            "source_dir": source_dir,
            "config": {},
            "enabled": True,
            "created_at": created_at,
        }

    # ── 数据目录（§0.5 对接标准第 1 条）────────────────────────────────

    def write_connection(self, module_id: str, token: str, gateway_url: str) -> None:
        """凭据落盘：监督器启动时读成 DL_MODULE_TOKEN / DL_GATEWAY_URL / DL_MODULE_DIR。"""
        _write_private(module_data_dir(module_id) / "connection.json",
                       {"token": token, "gateway_url": gateway_url, "module_id": module_id})

    def clear_connection(self, module_id: str) -> None:
        """撤销/删除时清凭据：监督器随之进 no_credentials，不再拉起。"""
        path = module_data_dir(module_id) / "connection.json"
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.warning("connection.json clear failed: %s", path, exc_info=True)

    def write_config_file(self, module_id: str, config: dict[str, Any]) -> None:
        """业务参数落盘到 <数据目录>/config.json；托管中的进程由调用方重启后生效。"""
        _write_private(module_data_dir(module_id) / "config.json", dict(config or {}))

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

    def has_token(self, module_id: str) -> bool:
        """模块手里是否还有有效令牌（未撤销、未删除）——托管拉起的前提。"""
        rec = self._get_internal(module_id)
        return bool(rec and rec.get("token_hash"))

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
        from infrastructure.module_manifest import slugify

        return slugify(name)


STORE = ModuleStore()
