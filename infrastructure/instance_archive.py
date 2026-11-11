"""实例搬家压缩包：生成（导出）与加载（导入）。

2026-11-07 zhp 拍板：实例搬家是基座能力，核心=压缩包生成+压缩包加载。

压缩包形态（tar.gz）：
- 根下 ``MANIFEST.json`` —— 零丢失对账账本：逐文件 sha256 + 大小 + 排除项记录
- ``apps/{iid}/...`` —— 实例目录全量（config/persona/skills/memories/data/workspace...）

一致性规则：
- ``*.db`` 一律走 sqlite3 backup API 快照——源实例在跑也拿得到一致截面
  （含未 checkpoint 的 wal 内容）；``-shm``/``-wal`` 本身不入包。
- 排除项显式记录进 MANIFEST（对账时知道什么没进包）：调试转储等非资产。

加载 fail-closed：
- 逐条 hash 对账，缺文件/哈希不符即拒（ArchiveVerifyError）
- tar 成员路径安全校验（拒绝绝对路径/穿越/重名）
- 目标已存在默认拒；``force=True`` 先把现有目录挪成 ``.bak-<时间戳>`` 再落位

订阅对账（技能/MCP 工具/事件：目标没有就不订阅，有就直接用）不在这层——
纯文件/库层不知道订阅语义，见 application.instance_migration。
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
import tarfile
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger("digital_life.instance_archive")

ARCHIVE_FORMAT_VERSION = 1
MANIFEST_NAME = "MANIFEST.json"

# 不入包的目录/后缀：调试转储与 sqlite 伴生文件（.db 本体走 backup 快照）
EXCLUDED_DIR_NAMES = {"llm_payload_dumps", "__pycache__"}
EXCLUDED_SUFFIXES = (".db-shm", ".db-wal", ".DS_Store")

# 实例目录名：字母数字开头，允许 - _，不允许 . / 空白（uuid 与测试短名都兼容）
_IID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


class ArchiveError(Exception):
    """实例压缩包操作失败的基类。"""


class InstanceNotFoundError(ArchiveError):
    """要导出的实例目录不存在。"""


class InstanceExistsError(ArchiveError):
    """目标位置已有实例目录，且未指定 force。"""


class BadArchiveError(ArchiveError):
    """压缩包形态不合法（缺账本/版本不符/路径不安全）。"""


class ArchiveVerifyError(ArchiveError):
    """对账失败：包内文件缺失或哈希与账本不符。"""


def is_safe_iid(iid: str) -> bool:
    """实例目录名是否安全（防穿越：不含路径分隔符/点开头）。"""
    return bool(_IID_RE.match(iid or ""))


def _sha256_of(path: Path) -> str:
    import hashlib

    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _snapshot_sqlite(src: Path, dest: Path) -> None:
    """sqlite backup API 快照（只读方式连源，含未 checkpoint 的 wal 内容）。"""
    src_conn = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dst_conn = sqlite3.connect(str(dest))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
    finally:
        src_conn.close()


def _stage_instance(src: Path, stage: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """把实例目录物化到 stage（apps/{iid}/ 布局），返回（文件账目, 排除记录）。"""
    files_meta: list[dict[str, Any]] = []
    excluded: dict[str, Any] = {"dirs": {}, "files": 0}
    for cur, dirnames, filenames in os.walk(src):
        # 原地剪枝：排除目录整棵不进包，并记数
        pruned = []
        for d in sorted(dirnames):
            if d in EXCLUDED_DIR_NAMES:
                excluded["dirs"][d] = excluded["dirs"].get(d, 0) + 1
            else:
                pruned.append(d)
        dirnames[:] = pruned
        rel_cur = Path(cur).relative_to(src)
        for fn in sorted(filenames):
            if fn.endswith(EXCLUDED_SUFFIXES):
                excluded["files"] += 1
                continue
            s = Path(cur) / fn
            rel = (rel_cur / fn).as_posix()
            dest = stage / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            if fn.endswith(".db"):
                _snapshot_sqlite(s, dest)
            else:
                shutil.copy2(s, dest)
            files_meta.append({
                "path": rel,
                "size": dest.stat().st_size,
                "sha256": _sha256_of(dest),
            })
    files_meta.sort(key=lambda e: e["path"])
    return files_meta, excluded


def export_instance(root: Path, iid: str, out_path: Path) -> dict[str, Any]:
    """把 ``root/apps/{iid}`` 打成搬家压缩包，返回账本摘要。

    源实例在跑也安全（.db 走 backup 快照，拿到的是调用时刻的一致截面；
    快照之后的源端新数据留在源端——真正搬家前先停源是运维规程，不在这层）。
    """
    if not is_safe_iid(iid):
        raise BadArchiveError(f"非法实例目录名: {iid!r}")
    src = Path(root) / "apps" / iid
    if not src.is_dir():
        raise InstanceNotFoundError(f"实例目录不存在: {src}")
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="dl-export-") as td:
        tdp = Path(td)
        stage = tdp / "apps" / iid
        stage.mkdir(parents=True)
        files_meta, excluded = _stage_instance(src, stage)
        manifest = {
            "format_version": ARCHIVE_FORMAT_VERSION,
            "instance_id": iid,
            "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "files": files_meta,
            "totals": {
                "files": len(files_meta),
                "bytes": sum(e["size"] for e in files_meta),
            },
            "excluded": excluded,
        }
        (tdp / MANIFEST_NAME).write_text(
            json.dumps(manifest, ensure_ascii=False, indent=1, sort_keys=True),
            encoding="utf-8",
        )
        tmp_out = out_path.with_name(out_path.name + ".part")
        with tarfile.open(tmp_out, "w:gz") as tar:
            tar.add(tdp / MANIFEST_NAME, arcname=MANIFEST_NAME)
            tar.add(tdp / "apps", arcname="apps")
        os.replace(tmp_out, out_path)
    return {
        "instance_id": iid,
        "archive": str(out_path),
        "files": len(files_meta),
        "bytes": sum(e["size"] for e in files_meta),
        "archive_bytes": out_path.stat().st_size,
        "excluded": excluded,
    }


def inspect_archive(archive: Path) -> dict[str, Any]:
    """只读打开压缩包读账本（不解包不落位），供导入前预览。"""
    archive = Path(archive)
    if not archive.is_file():
        raise BadArchiveError(f"压缩包不存在: {archive}")
    try:
        tar_ctx = tarfile.open(archive, "r:gz")
    except (tarfile.ReadError, OSError) as exc:
        raise BadArchiveError(f"不是合法的 gzip 压缩包: {exc}") from exc
    with tar_ctx as tar:
        m = tar.extractfile(MANIFEST_NAME)
        if m is None:
            raise BadArchiveError(f"账本缺失（{MANIFEST_NAME}）——不是实例搬家包")
        try:
            manifest = json.loads(m.read().decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BadArchiveError(f"账本不可读: {exc}") from exc
    if manifest.get("format_version") != ARCHIVE_FORMAT_VERSION:
        raise BadArchiveError(
            f"包格式版本不符: 包={manifest.get('format_version')} 本机={ARCHIVE_FORMAT_VERSION}"
        )
    return {
        "instance_id": manifest.get("instance_id", ""),
        "created_at": manifest.get("created_at", ""),
        "totals": manifest.get("totals", {}),
        "excluded": manifest.get("excluded", {}),
    }


def load_instance_archive(
    archive: Path,
    root: Path,
    *,
    as_iid: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """把搬家压缩包落到 ``root/apps/{iid}``。

    - 对账 fail-closed：账本逐条核对包内文件（存在+sha256）
    - ``as_iid`` 换名落位（实例身份=目录名，app.yaml 不含 id 字段）
    - 目标已存在：默认拒；``force=True`` 先挪成 ``apps/{iid}.bak-<时间戳>``
    """
    archive = Path(archive)
    if not archive.is_file():
        raise BadArchiveError(f"压缩包不存在: {archive}")
    root = Path(root)
    try:
        tar_ctx = tarfile.open(archive, "r:gz")
    except (tarfile.ReadError, OSError) as exc:
        raise BadArchiveError(f"不是合法的 gzip 压缩包: {exc}") from exc
    with tar_ctx as tar:
        members = tar.getmembers()
        by_name: dict[str, tarfile.TarInfo] = {}
        for m in members:
            name = m.name
            if name.startswith("/") or ".." in Path(name).parts:
                raise BadArchiveError(f"压缩包含不安全路径: {name}")
            if name in by_name:
                raise BadArchiveError(f"压缩包含重名成员: {name}")
            by_name[name] = m
        mf = by_name.get(MANIFEST_NAME)
        if mf is None or not mf.isfile():
            raise BadArchiveError(f"账本缺失（{MANIFEST_NAME}）——不是实例搬家包")
        fobj = tar.extractfile(mf)
        if fobj is None:
            raise BadArchiveError("账本不可读")
        manifest = json.loads(fobj.read().decode("utf-8"))
        if manifest.get("format_version") != ARCHIVE_FORMAT_VERSION:
            raise BadArchiveError(
                f"包格式版本不符: 包={manifest.get('format_version')} 本机={ARCHIVE_FORMAT_VERSION}"
            )
        src_iid = str(manifest.get("instance_id", ""))
        if not is_safe_iid(src_iid):
            raise BadArchiveError(f"账本实例名不合法: {src_iid!r}")
        iid = as_iid or src_iid
        if not is_safe_iid(iid):
            raise BadArchiveError(f"非法目标实例名: {iid!r}")

        # 逐条对账（零丢失账本：缺/错即拒）
        entries = manifest.get("files") or []
        for entry in entries:
            arcname = f"apps/{src_iid}/{entry['path']}"
            m = by_name.get(arcname)
            if m is None or not m.isfile():
                raise ArchiveVerifyError(f"账实不符：包内缺文件 {entry['path']}")
            fobj = tar.extractfile(m)
            if fobj is None:
                raise ArchiveVerifyError(f"账实不符：文件不可读 {entry['path']}")
            import hashlib

            h = hashlib.sha256()
            for chunk in iter(lambda: fobj.read(1024 * 1024), b""):
                h.update(chunk)
            if h.hexdigest() != entry["sha256"]:
                raise ArchiveVerifyError(f"账实不符：哈希不符 {entry['path']}")

        target = root / "apps" / iid
        backup: str | None = None
        if target.exists():
            if not force:
                raise InstanceExistsError(f"目标已存在: {target}（force=True 可覆盖）")
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            backup_path = target.with_name(f"{iid}.bak-{stamp}")
            target.rename(backup_path)
            backup = str(backup_path)

        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        staging = root / f".import-{iid}-{stamp}"
        staging.mkdir(parents=True)
        try:
            src_members = [
                by_name[f"apps/{src_iid}/{e['path']}"] for e in entries
            ]
            tar.extractall(path=staging, members=src_members, filter="data")
            extracted = staging / "apps" / src_iid
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(extracted, target)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    return {
        "instance_id": iid,
        "source_instance_id": src_iid,
        "files": len(entries),
        "target": str(target),
        "backup": backup,
        "warnings": [],
    }
