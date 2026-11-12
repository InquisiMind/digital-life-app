"""实例搬家压缩包测试：生成→加载 roundtrip / 对账 fail-closed / 冲突处理 / 排除项。

全部走 tmp_path 注入 root，不碰真实 apps/（测试隔离欠账的教训）。
订阅对账（application.instance_migration）单独一组：缺的摘、有的留。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
import yaml

from infrastructure.instance_archive import (
    ArchiveVerifyError,
    BadArchiveError,
    InstanceExistsError,
    export_instance,
    inspect_archive,
    load_instance_archive,
)


def _make_instance(root: Path, iid: str = "11111111-test") -> Path:
    """造一个最小真实形态的实例目录（yaml + sqlite + md + 调试转储）。"""
    inst = root / "apps" / iid
    (inst / "config").mkdir(parents=True)
    (inst / "memories").mkdir()
    (inst / "config" / "app.yaml").write_text(
        yaml.safe_dump({
            "active": True,
            "display_name": "搬家测试",
            "skills": ["daily_planner", "ghost_skill"],
        }, allow_unicode=True),
        encoding="utf-8",
    )
    (inst / "memories" / "NOTE.md").write_text("# 认知\n\n要点一条\n", encoding="utf-8")
    db = inst / "memories" / "memory_vectors.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE chunks (id INTEGER PRIMARY KEY, text TEXT)")
    conn.execute("INSERT INTO chunks (text) VALUES ('认知一')")
    conn.commit()
    conn.close()
    # 应被排除的东西
    (inst / "memories" / "llm_payload_dumps").mkdir()
    (inst / "memories" / "llm_payload_dumps" / "dump.json").write_text("{}", encoding="utf-8")
    (inst / "memories" / "memory_vectors.db-wal").write_bytes(b"wal-noise")
    return inst


def test_export_load_roundtrip(tmp_path: Path) -> None:
    src_root, dst_root = tmp_path / "src", tmp_path / "dst"
    _make_instance(src_root)
    archive = tmp_path / "move.tgz"

    summary = export_instance(src_root, "11111111-test", archive)
    assert summary["files"] >= 3
    assert archive.is_file()

    info = inspect_archive(archive)
    assert info["instance_id"] == "11111111-test"

    result = load_instance_archive(archive, dst_root)
    assert result["instance_id"] == "11111111-test"
    moved = dst_root / "apps" / "11111111-test"
    assert (moved / "memories" / "NOTE.md").read_text(encoding="utf-8").startswith("# 认知")
    # sqlite 快照可开、数据在
    conn = sqlite3.connect(str(moved / "memories" / "memory_vectors.db"))
    rows = conn.execute("SELECT text FROM chunks").fetchall()
    conn.close()
    assert rows == [("认知一",)]


def test_load_refuses_tampered_archive(tmp_path: Path) -> None:
    """账实不符 fail-closed：改包内一个字节，加载必须拒（零丢失账本语义）。"""
    import tarfile

    src_root = tmp_path / "src"
    _make_instance(src_root)
    archive = tmp_path / "move.tgz"
    export_instance(src_root, "11111111-test", archive)

    # 重打一个 MANIFEST 原样、内容被改的包
    unpack = tmp_path / "unpack"
    unpack.mkdir()
    with tarfile.open(archive) as tar:
        tar.extractall(unpack, filter="data")
    victim = unpack / "apps" / "11111111-test" / "memories" / "NOTE.md"
    victim.write_text("# 认知\n\n被篡改的内容\n", encoding="utf-8")
    tampered = tmp_path / "tampered.tgz"
    with tarfile.open(tampered, "w:gz") as tar:
        for p in sorted(unpack.rglob("*")):
            if p.is_file():
                tar.add(p, arcname=p.relative_to(unpack).as_posix())

    dst_root = tmp_path / "dst2"
    with pytest.raises(ArchiveVerifyError):
        load_instance_archive(tampered, dst_root)
    # 拒绝后不落位
    assert not (dst_root / "apps" / "11111111-test").exists()


def test_load_conflict_and_force_backup(tmp_path: Path) -> None:
    src_root, dst_root = tmp_path / "src", tmp_path / "dst"
    _make_instance(src_root)
    archive = tmp_path / "move.tgz"
    export_instance(src_root, "11111111-test", archive)

    load_instance_archive(archive, dst_root)
    # 二次导入同 id：默认拒
    with pytest.raises(InstanceExistsError):
        load_instance_archive(archive, dst_root)
    # force：旧的挪 .bak，新包落位
    (dst_root / "apps" / "11111111-test" / "memories" / "NOTE.md").write_text(
        "旧内容", encoding="utf-8")
    result = load_instance_archive(archive, dst_root, force=True)
    assert result["backup"]
    bak = Path(result["backup"])
    assert bak.is_dir() and (bak / "memories" / "NOTE.md").read_text(encoding="utf-8") == "旧内容"
    assert (dst_root / "apps" / "11111111-test" / "memories" / "NOTE.md").read_text(
        encoding="utf-8").startswith("# 认知")


def test_load_as_iid_rename(tmp_path: Path) -> None:
    src_root, dst_root = tmp_path / "src", tmp_path / "dst"
    _make_instance(src_root, "22222222-old")
    archive = tmp_path / "move.tgz"
    export_instance(src_root, "22222222-old", archive)
    result = load_instance_archive(archive, dst_root, as_iid="33333333-new")
    assert result["instance_id"] == "33333333-new"
    assert (dst_root / "apps" / "33333333-new" / "memories" / "NOTE.md").is_file()
    assert not (dst_root / "apps" / "22222222-old").exists()


def test_excluded_debug_dumps(tmp_path: Path) -> None:
    """llm_payload_dumps / -wal 不入包（账本记录排除项），恢复树里也没有。"""
    src_root, dst_root = tmp_path / "src", tmp_path / "dst"
    _make_instance(src_root)
    archive = tmp_path / "move.tgz"
    export_instance(src_root, "11111111-test", archive)
    assert not (dst_root / "x").exists()
    load_instance_archive(archive, dst_root)
    moved = dst_root / "apps" / "11111111-test"
    assert not (moved / "memories" / "llm_payload_dumps").exists()
    assert not list(moved.rglob("*.db-wal"))
    info = inspect_archive(archive)
    assert info["excluded"]["files"] >= 1


def test_bad_archive_and_missing_instance(tmp_path: Path) -> None:
    from infrastructure.instance_archive import InstanceNotFoundError

    with pytest.raises(InstanceNotFoundError):
        export_instance(tmp_path, "nope-none", tmp_path / "x.tgz")
    junk = tmp_path / "junk.tgz"
    junk.write_bytes(b"not a tarball")
    with pytest.raises(BadArchiveError):
        inspect_archive(junk)


# ── 订阅对账：缺的摘、有的留（zhp 2026-11-07）───────────────────────────


def test_reconcile_prunes_missing_skills_keeps_present(tmp_path: Path) -> None:
    from application.instance_migration import reconcile_imported_instance

    root = tmp_path / "target"
    (root / "interfaces" / "skills" / "daily_planner").mkdir(parents=True)
    inst = root / "apps" / "11111111-test"
    (inst / "config").mkdir(parents=True)
    (inst / "config" / "app.yaml").write_text(
        yaml.safe_dump({"skills": ["daily_planner", "ghost_skill"]}), encoding="utf-8")

    report = reconcile_imported_instance(inst, root)
    assert report["app_yaml_changed"] is True
    assert report["skills"]["missing"] == ["ghost_skill"]
    assert report["skills"]["kept"] == ["daily_planner"]
    data = yaml.safe_load((inst / "config" / "app.yaml").read_text(encoding="utf-8"))
    assert data["skills"] == ["daily_planner"]


def test_reconcile_personal_skill_counts_as_present(tmp_path: Path) -> None:
    """别的实例 personal 技能也算可用（市场口径：可见可挂载）。"""
    from application.instance_migration import reconcile_imported_instance

    root = tmp_path / "target"
    (root / "apps" / "99999999-src" / "skills" / "retail_query").mkdir(parents=True)
    inst = root / "apps" / "11111111-test"
    (inst / "config").mkdir(parents=True)
    (inst / "config" / "app.yaml").write_text(
        yaml.safe_dump({"skills": ["retail_query"]}), encoding="utf-8")

    report = reconcile_imported_instance(inst, root)
    assert report["skills"]["missing"] == []
    assert report["app_yaml_changed"] is False
