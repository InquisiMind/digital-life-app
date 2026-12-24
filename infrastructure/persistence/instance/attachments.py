"""Per-instance attachment registry.

Stores metadata about received/created media files (images, files, audio).
Binary data lives on the filesystem at ``apps/<id>/data/attachments/{sha}.{ext}``;
this table only stores references + sha256 dedup.

Design: source-agnostic — every channel (feishu/wechat/local) registers
attachments here; downstream tools (sense_image) only see attachment_id and
mime, never caring where the bytes came from.
"""
from __future__ import annotations

import hashlib
import logging
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from domain.lifecycle.clock import parse_iso
from infrastructure.config import get_app_instance_id, get_instance_data_dir
from infrastructure.persistence.instance.base import InstanceDB

logger = logging.getLogger(__name__)


# ── MIME → ext 映射（覆盖常见类型；未知 mime 默认 bin）──
_MIME_EXT = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/bmp": "bmp",
    "audio/opus": "opus",
    "audio/mp3": "mp3",
    "audio/mpeg": "mp3",
    "audio/wav": "wav",
    "video/mp4": "mp4",
    "application/pdf": "pdf",
}


def ext_from_mime(mime: str) -> str:
    """MIME → 文件扩展名，未知 fallback 'bin'。"""
    return _MIME_EXT.get((mime or "").lower(), "bin")


# ── 扩展名 → MIME 映射（007 切片A：上传/登记/回显三处的类型判定收口；
# 此前各处手写图片扩展名集合，视频/音频无法登记）──
_EXT_MIME = {
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
    "gif": "image/gif", "webp": "image/webp", "bmp": "image/bmp",
    "opus": "audio/opus", "mp3": "audio/mpeg", "m4a": "audio/mp4",
    "wav": "audio/wav", "amr": "audio/amr", "aac": "audio/aac",
    "ogg": "audio/ogg", "flac": "audio/flac",
    "mp4": "video/mp4", "mov": "video/quicktime", "webm": "video/webm",
    "m4v": "video/x-m4v", "avi": "video/x-msvideo", "mkv": "video/x-matroska",
    "pdf": "application/pdf",
    "md": "text/markdown", "txt": "text/plain", "csv": "text/csv",
    "json": "application/json",
    "doc": "application/msword",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xls": "application/vnd.ms-excel",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


def mime_from_ext(ext: str) -> str:
    """扩展名 → MIME（点号可有可无，大小写不敏感）；未知 application/octet-stream。"""
    return _EXT_MIME.get((ext or "").lower().lstrip("."), "application/octet-stream")


def kind_from_ext(ext: str) -> str:
    """扩展名 → 附件大类（image / video / audio / file），与 Attachment.kind 同词汇。"""
    m = mime_from_ext(ext)
    if m.startswith("image/"):
        return "image"
    if m.startswith("video/"):
        return "video"
    if m.startswith("audio/"):
        return "audio"
    return "file"


def attachments_dir(instance_id: str | None = None) -> Path:
    """附件存储目录：``apps/<id>/data/attachments/``。自动创建。"""
    iid = instance_id or get_app_instance_id() or ""
    if not iid:
        raise RuntimeError("attachments_dir 需要 instance_id（ContextVar 未设）")
    d = get_instance_data_dir(iid) / "attachments"
    d.mkdir(parents=True, exist_ok=True)
    return d


@dataclass(frozen=True)
class Attachment:
    """一条附件的不可变记录。"""

    attachment_id: str
    instance_id: str
    source: str          # "feishu" / "wechat" / "local"
    source_key: str      # 渠道原始 key（image_key / file_key / sha256 子串）
    mime: str            # "image/png" / "image/jpeg" / ...
    local_path: str      # 绝对路径
    sha256: str
    size_bytes: int
    created_at: str      # ISO8601

    @property
    def kind(self) -> str:
        """资源大类——`image` / `audio` / `video` / `file`。sense_image 只允许 image。"""
        m = (self.mime or "").lower()
        if m.startswith("image/"):
            return "image"
        if m.startswith("audio/"):
            return "audio"
        if m.startswith("video/"):
            return "video"
        return "file"


_SCHEMA = """
CREATE TABLE IF NOT EXISTS attachments (
    attachment_id TEXT PRIMARY KEY,
    instance_id TEXT NOT NULL,
    source TEXT NOT NULL,
    source_key TEXT NOT NULL,
    mime TEXT NOT NULL,
    local_path TEXT NOT NULL,
    sha256 TEXT,
    size_bytes INTEGER,
    created_at TEXT NOT NULL,
    UNIQUE(source, source_key)
);
CREATE INDEX IF NOT EXISTS idx_attachments_recent ON attachments(instance_id, created_at DESC);
"""


class _AttachmentsDB(InstanceDB):
    """per-instance attachments SQL 包装（在 state.db 上建表）。"""

    SCHEMA_SQL = (_SCHEMA,)


# 全局 cache：每个iid 一个 _AttachmentsDB，避免每次调用都 open 同一份 state.db
_dbs: dict[str, _AttachmentsDB] = {}
_dbs_lock = threading.Lock()


def _get_db(instance_id: str) -> _AttachmentsDB:
    """获取/创建某 instance 的 attachments DB 包装。

    表建在 state.db 上（而非独立 attachments.db）——和 events / affairs 同库，
    schema 由本模块负责（CREATE IF NOT EXISTS），由 init_all_schemas 间接触发。
    """
    with _dbs_lock:
        db = _dbs.get(instance_id)
        if db is None:
            from infrastructure.config import get_runtime_state_db_path
            # 注意：get_runtime_state_db_path 依赖 ContextVar 已设；显式传 instance_id
            from infrastructure.config import set_current_instance_id, reset_current_instance_id
            token = set_current_instance_id(instance_id)
            try:
                db_path = get_runtime_state_db_path()
            finally:
                reset_current_instance_id(token)
            db = _AttachmentsDB(db_path)
            _dbs[instance_id] = db
        return db


def _row_to_attachment(row: sqlite3.Row) -> Attachment:
    return Attachment(
        attachment_id=row["attachment_id"],
        instance_id=row["instance_id"],
        source=row["source"],
        source_key=row["source_key"],
        mime=row["mime"],
        local_path=row["local_path"],
        sha256=row["sha256"] or "",
        size_bytes=row["size_bytes"] or 0,
        created_at=row["created_at"],
    )


def ensure_schema(instance_id: str | None = None) -> None:
    """建表（幂等）。被 init_all_schemas 调用。"""
    iid = instance_id or get_app_instance_id() or ""
    if not iid:
        return
    _get_db(iid)  # 触发 SCHEMA_SQL 应用


def register_attachment(
    *,
    instance_id: str,
    source: str,
    source_key: str,
    mime: str,
    local_path: str,
    size_bytes: int | None = None,
    sha256: str | None = None,
) -> Attachment:
    """登记一个附件，同 (source, source_key) 已存在则返回旧记录（去重）。

    Args:
        instance_id: 实例 ID
        source: 来源渠道（feishu / wechat / local）
        source_key: 在该渠道里的唯一 key
        mime: MIME 类型
        local_path: 本地落盘路径
        size_bytes: 文件大小（可选，自动从 path 读）
        sha256: sha256（可选，自动从 path 算）

    Returns:
        Attachment（新建或已存在）
    """
    db = _get_db(instance_id)
    attachment_id = f"{source}:{source_key}"

    # 先看是否已存在（去重路径）
    with db._lock:
        existing = db._conn.execute(
            "SELECT * FROM attachments WHERE source=? AND source_key=?",
            (source, source_key),
        ).fetchone()
        if existing:
            return _row_to_attachment(existing)

    # 新建——补 size_bytes / sha256
    p = Path(local_path)
    if size_bytes is None:
        try:
            size_bytes = p.stat().st_size
        except OSError:
            size_bytes = 0
    if sha256 is None:
        try:
            sha256 = hashlib.sha256(p.read_bytes()).hexdigest()
        except Exception as exc:
            logger.warning("register_attachment sha256 failed for %s: %s", local_path, exc)
            sha256 = ""

    created_at = time.strftime("%Y-%m-%dT%H:%M:%S+08:00", time.localtime())
    with db._lock:
        try:
            db._conn.execute(
                """INSERT OR IGNORE INTO attachments
                   (attachment_id, instance_id, source, source_key, mime,
                    local_path, sha256, size_bytes, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (attachment_id, instance_id, source, source_key, mime,
                 local_path, sha256, size_bytes, created_at),
            )
            db._conn.commit()
        except sqlite3.IntegrityError:
            pass  # race：另一个 thread 先建了——SELECT 兜底

        row = db._conn.execute(
            "SELECT * FROM attachments WHERE attachment_id=?",
            (attachment_id,),
        ).fetchone()
    return _row_to_attachment(row) if row else Attachment(
        attachment_id=attachment_id, instance_id=instance_id,
        source=source, source_key=source_key, mime=mime,
        local_path=local_path, sha256=sha256 or "",
        size_bytes=size_bytes or 0, created_at=created_at,
    )


def get_attachment(attachment_id: str) -> Attachment | None:
    """按 attachment_id 查（自动用 prefix 推导 instance_id 或跨实例扫）。"""
    iid = get_app_instance_id() or ""
    if iid:
        try:
            db = _get_db(iid)
            with db._lock:
                row = db._conn.execute(
                    "SELECT * FROM attachments WHERE attachment_id=?",
                    (attachment_id,),
                ).fetchone()
            if row:
                return _row_to_attachment(row)
        except Exception:
            pass

    # attachment_id 不在当前实例——可能跨实例调用（少见但仍允许）
    # fallback：扫所有 active 实例的 attachments（best-effort）
    try:
        from infrastructure.config import discover_instances
        for iid in discover_instances():
            try:
                db = _get_db(iid)
                with db._lock:
                    row = db._conn.execute(
                        "SELECT * FROM attachments WHERE attachment_id=?",
                        (attachment_id,),
                    ).fetchone()
                if row:
                    return _row_to_attachment(row)
            except Exception:
                continue
    except Exception:
        pass
    return None


def list_recent_attachments(instance_id: str, limit: int = 20) -> list[Attachment]:
    """列某实例最近的附件（按时间倒序）。"""
    db = _get_db(instance_id)
    with db._lock:
        rows = db._conn.execute(
            "SELECT * FROM attachments WHERE instance_id=? ORDER BY created_at DESC LIMIT ?",
            (instance_id, limit),
        ).fetchall()
    return [_row_to_attachment(r) for r in rows]


# ── 回收（2026-12-24 zhp「画面只有实时有用，没有视觉残留；用久了别把存储占满」）──
# 附件按来源分两类，回收只认这一条线：
#   · 人给的（upload / feishu / wechat…）——主人的东西，永不清；
#   · 本机产生的（RECLAIMABLE_SOURCES）且字节归附件目录所有——她为了「看一眼」
#     截的/登记的图，看过了就该走。时间 + 体量双维度（与 dump_gc 同一套口径）。
# 只登记了路径、文件在别处的行（工作区文件、desktopctl/shots…）不碰：那不是
# 附件目录的字节，各有各的生命周期。
RECLAIMABLE_SOURCES: tuple[str, ...] = ("local",)


@dataclass(frozen=True)
class PruneResult:
    """prune_attachments 的账：删了几行、释放多少字节、还留着几个可回收文件。"""

    removed: int = 0
    freed_bytes: int = 0
    kept: int = 0


def _owned_by_attachments_dir(path: Path, root: Path) -> bool:
    """文件字节是不是附件目录自己的（解析软链后仍落在目录内才算）。"""
    try:
        return path.resolve().is_relative_to(root.resolve())
    except (OSError, RuntimeError, ValueError):
        return False


def _row_ts(created_at: object) -> float | None:
    """账本行的时间戳（epoch 秒）；解析不了返回 None（只认文件修改时间）。"""
    try:
        return parse_iso(str(created_at or "")).timestamp()
    except (ValueError, TypeError):
        return None


@dataclass(frozen=True)
class PrunePlan:
    """一份「谁走谁留」的清单（只读、不碰盘上的任何东西）。

    expired / survivors 的每一项是 (最后活跃 epoch 秒, 字节数, 文件, 行 id 们)。
    """

    dead_rows: tuple[str, ...]
    expired: tuple[tuple[float, int, Path, tuple[str, ...]], ...]
    survivors: tuple[tuple[float, int, Path, tuple[str, ...]], ...]


def plan_attachment_prune(
    rows: Iterable[Any], root: Path, *, max_age_s: float, max_mb: int,
    now: float | None = None,
) -> PrunePlan:
    """按回收口径算出「谁走谁留」——纯读，可以先看清单再动手。

    rows 是账本行（attachment_id / source / local_path / created_at 四列）。
    只看「可回收来源 + 字节归 root 所有」的文件，两条线任一命中就走：
      · 时间：最后活跃早于 now - max_age_s。最后活跃 = 登记时间与文件修改
        时间取晚者（副本被重新拷出来算又一次活跃，md 内联图看着看着不会走）；
      · 体量：过了时间线的文件合计超过 max_mb，从最久没动的删起。
    同一份字节只要还有一行「人给的」在引用，整份不动。文件已经不在的行是
    死账（dead_rows）。
    """
    now_ts = time.time() if now is None else float(now)

    # 1) 归属判定：受保护来源的文件一律进保护集；可回收来源只收目录内的行
    protected: set[Path] = set()
    owned: dict[Path, list[tuple[str, float | None]]] = {}    # 文件 → [(行 id, 行时间)]
    for r in rows:
        try:
            path = Path(r["local_path"] or "")
        except (TypeError, ValueError):
            continue
        if r["source"] not in RECLAIMABLE_SOURCES:
            protected.add(path)
            continue
        if _owned_by_attachments_dir(path, root):
            owned.setdefault(path, []).append(
                (r["attachment_id"], _row_ts(r["created_at"])))

    # 2) 逐文件定「最后活跃」；字节已不在的先记成死账
    dead_rows: list[str] = []
    alive: list[tuple[float, int, Path, list[str]]] = []       # (最后活跃, 字节, 文件, 行 id)
    for path, refs in owned.items():
        if path in protected:
            continue                      # 同一份字节还有「人给的」行在用——整份不动
        try:
            st = path.stat()
        except OSError:
            dead_rows.extend(aid for aid, _ts in refs)
            continue
        stamps = [ts for _aid, ts in refs if ts is not None]
        # 行时间解析不了（脏数据）就只认文件修改时间；两者都没有才是不删
        last_touch = max([st.st_mtime, *stamps]) if stamps else st.st_mtime
        if last_touch <= 0:
            continue                      # 说不清多久没动——不删
        alive.append((last_touch, st.st_size, path, [aid for aid, _ts in refs]))

    # 3) 时间线，再按最久没动排序走体量线
    survivors = [a for a in alive if now_ts - a[0] <= max_age_s]
    expired = [a for a in alive if now_ts - a[0] > max_age_s]
    survivors.sort(key=lambda a: a[0])
    total = sum(a[1] for a in survivors)
    limit = max(0, int(max_mb)) * 1024 * 1024
    while total > limit and survivors:
        oldest = survivors.pop(0)
        total -= oldest[1]
        expired.append(oldest)

    def _frozen(items: list) -> tuple:
        return tuple((ts, size, path, tuple(ids)) for ts, size, path, ids in items)

    return PrunePlan(dead_rows=tuple(dead_rows), expired=_frozen(expired),
                     survivors=_frozen(survivors))


def prune_attachments(
    instance_id: str,
    *,
    max_age_s: float,
    max_mb: int,
    now: float | None = None,
) -> PruneResult:
    """回收一个实例的本机画面（时间 + 体量双维度），返回账。

    口径在 plan_attachment_prune（纯读，可以先看清单）。这里只管执行：
    文件删掉了才删行；删不掉的（被占用等）留行下轮再试——账本永远说实话：
    行在、文件就该在。返回值只报真正删掉的。
    """
    db = _get_db(instance_id)
    root = attachments_dir(instance_id)
    with db._lock:
        rows = db._conn.execute(
            "SELECT attachment_id, source, local_path, created_at FROM attachments "
            "WHERE instance_id = ?",
            (instance_id,),
        ).fetchall()
    plan = plan_attachment_prune(
        rows, root, max_age_s=max_age_s, max_mb=max_mb, now=now)

    removed: list[str] = list(plan.dead_rows)
    freed = 0
    for _ts, size, path, ids in plan.expired:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            continue                      # 删不掉：行留着，下轮再试
        removed.extend(ids)
        freed += size
    if removed:
        with db._lock:
            db._conn.executemany(
                "DELETE FROM attachments WHERE attachment_id = ?", [(a,) for a in removed])
            db._conn.commit()
    return PruneResult(removed=len(removed), freed_bytes=freed, kept=len(plan.survivors))


def save_bytes_as_attachment(
    *,
    instance_id: str,
    source: str,
    source_key: str,
    data: bytes,
    mime: str,
) -> Attachment:
    """便利函数：把 bytes 落盘 + register 一步到位。

    落盘路径：``apps/<id>/data/attachments/{sha256[:16]}.{ext}``。同 sha 自动去重。
    """
    sha = hashlib.sha256(data).hexdigest()
    ext = ext_from_mime(mime)
    dest = attachments_dir(instance_id) / f"{sha[:16]}.{ext}"
    if not dest.exists():
        dest.write_bytes(data)
    return register_attachment(
        instance_id=instance_id,
        source=source,
        source_key=source_key,
        mime=mime,
        local_path=str(dest),
        size_bytes=len(data),
        sha256=sha,
    )


__all__ = [
    "Attachment",
    "attachments_dir",
    "ensure_schema",
    "register_attachment",
    "get_attachment",
    "list_recent_attachments",
    "PrunePlan",
    "PruneResult",
    "RECLAIMABLE_SOURCES",
    "plan_attachment_prune",
    "prune_attachments",
    "save_bytes_as_attachment",
    "ext_from_mime",
    "mime_from_ext",
    "kind_from_ext",
]
