"""附件回收契约（2026-12-24 zhp「画面只有实时有用，没有视觉残留；用久了别把存储占满」）。

回收只认一条线——来源：
  · 人给的（upload / feishu / wechat…）永不清；
  · 本机产生的（source=local）且字节归附件目录所有的，时间 + 体量双维度；
  · 只登记了路径、文件在别处的行（工作区文件、desktopctl/shots…）不碰。
守护与 dump_gc / event_gc 同族节奏；md 内联图的副本被回收后原图还在就复活；
sense_image 查不到时说实话（本机画面有保留期），不再说「附件不会过期」。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import socket
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import aiohttp
import pytest
from aiohttp import web

DAY = 86400


@pytest.fixture
def iso(tmp_path, monkeypatch):
    """隔离实例 + 附件目录 + state.db 到 tmp_path（与 test_attachment_multimodal 同款）。"""
    import infrastructure.config as ic
    import infrastructure.persistence.instance.attachments as att_mod

    iid = "test-att-gc-iid"
    token = ic.set_current_instance_id(iid)
    monkeypatch.setattr(ic, "get_project_root", lambda: tmp_path)
    att_mod._dbs.clear()
    try:
        yield iid, tmp_path
    finally:
        att_mod._dbs.clear()
        ic.reset_current_instance_id(token)


def _iso_ts(ts: float) -> str:
    from domain.lifecycle.clock import LOCAL

    return datetime.fromtimestamp(ts, LOCAL).isoformat(timespec="seconds")


def _mk(iid: str, name: str, *, source: str = "local", age_s: float = 0.0,
        size: int = 1000, inside: bool = True, data: bytes | None = None,
        ) -> tuple[Path, str]:
    """落一个文件并登记；把行时间与文件 mtime 都拨到 age_s 之前。"""
    import infrastructure.persistence.instance.attachments as att_mod

    root = att_mod.attachments_dir(iid)
    path = (root / name) if inside else (root.parent / "workspace-out" / name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if data is not None else bytes([len(name) % 200 + 1]) * size)
    att = att_mod.register_attachment(
        instance_id=iid, source=source, source_key=f"k-{name}", mime="image/png",
        local_path=str(path), size_bytes=path.stat().st_size,
    )
    ts = time.time() - age_s
    os.utime(path, (ts, ts))
    db = att_mod._get_db(iid)
    with db._lock:
        db._conn.execute("UPDATE attachments SET created_at=? WHERE attachment_id=?",
                         (_iso_ts(ts), att.attachment_id))
        db._conn.commit()
    return path, att.attachment_id


def _alive(aid: str) -> bool:
    from infrastructure.persistence.instance.attachments import get_attachment

    return get_attachment(aid) is not None


def _prune(iid: str, *, days: float = 7, mb: int = 300, now: float | None = None):
    from infrastructure.persistence.instance.attachments import prune_attachments

    return prune_attachments(iid, max_age_s=days * DAY, max_mb=mb, now=now)


# ── prune_attachments：谁走谁留 ───────────────────────────────────────


def test_old_local_image_is_reclaimed(iso):
    """本机画面过保留期：文件删、行删、账上报字节数。"""
    iid, _root = iso
    now = time.time()
    path, aid = _mk(iid, "shot-old.png", age_s=8 * DAY, size=4096)
    res = _prune(iid, now=now)
    assert not path.exists() and not _alive(aid)
    assert res.removed == 1 and res.freed_bytes == 4096 and res.kept == 0


def test_fresh_local_image_stays(iso):
    iid, _root = iso
    path, aid = _mk(iid, "shot-new.png", age_s=2 * DAY)
    res = _prune(iid)
    assert path.exists() and _alive(aid)
    assert res.removed == 0 and res.kept == 1


def test_user_upload_never_reclaimed_even_when_old(iso):
    """人给的图是主人的东西：多老都不清（文件与行都在）。"""
    iid, _root = iso
    path, aid = _mk(iid, "photo.png", source="upload", age_s=400 * DAY)
    res = _prune(iid)
    assert path.exists() and _alive(aid)
    assert res.removed == 0 and res.kept == 0      # 不进「可回收」的账


def test_same_bytes_referenced_by_user_row_is_protected(iso):
    """同一份字节还有一行「人给的」在引用——本机那行也不动，整份留下。"""
    import infrastructure.persistence.instance.attachments as att_mod

    iid, _root = iso
    path, local_aid = _mk(iid, "shared.png", age_s=30 * DAY)
    up = att_mod.register_attachment(
        instance_id=iid, source="upload", source_key="20261224/shared.png",
        mime="image/png", local_path=str(path), size_bytes=path.stat().st_size,
    )
    _prune(iid)
    assert path.exists()
    assert _alive(local_aid) and _alive(up.attachment_id)


def test_by_path_registration_outside_dir_is_untouched(iso):
    """只登记了路径、文件在附件目录外（工作区文件）——行和文件都不碰。"""
    iid, _root = iso
    path, aid = _mk(iid, "deliverable.png", age_s=30 * DAY, inside=False)
    _prune(iid)
    assert path.exists() and _alive(aid)


def test_volume_cap_evicts_oldest_first(iso):
    """都没过保留期，但合计超体量：从最久没动的删起，删到线以下为止。"""
    iid, _root = iso
    now = time.time()
    p1, a1 = _mk(iid, "v1.png", age_s=5 * DAY, size=600 * 1024)
    p2, a2 = _mk(iid, "v2.png", age_s=4 * DAY, size=600 * 1024)
    p3, a3 = _mk(iid, "v3.png", age_s=3 * DAY, size=600 * 1024)
    res = _prune(iid, mb=1, now=now)
    assert not p1.exists() and not p2.exists() and not _alive(a1) and not _alive(a2)
    assert p3.exists() and _alive(a3)
    assert res.removed == 2 and res.kept == 1


def test_dead_row_is_removed_and_reported_without_bytes(iso):
    """文件已经不在的行是死账：删行；释放字节不虚报。"""
    iid, _root = iso
    path, aid = _mk(iid, "gone.png", age_s=8 * DAY)
    path.unlink()
    res = _prune(iid)
    assert not _alive(aid)
    assert res.removed == 1 and res.freed_bytes == 0


def test_undatable_row_falls_back_to_file_mtime(iso):
    """行时间说不清（脏数据）→ 按文件修改时间兜底：老的就走、新的就留；
    连修改时间都没有（0）→ 不删。"""
    import infrastructure.persistence.instance.attachments as att_mod

    iid, _root = iso
    now = time.time()
    p_old, a_old = _mk(iid, "weird-old.png", age_s=30 * DAY)
    p_new, a_new = _mk(iid, "weird-new.png", age_s=1 * DAY)
    p_zero, a_zero = _mk(iid, "weird-zero.png", age_s=30 * DAY)
    db = att_mod._get_db(iid)
    with db._lock:
        for aid in (a_old, a_new, a_zero):
            db._conn.execute(
                "UPDATE attachments SET created_at='not-a-date' WHERE attachment_id=?",
                (aid,))
        db._conn.commit()
    os.utime(p_zero, (0, 0))
    res = _prune(iid, now=now)
    assert not p_old.exists() and not _alive(a_old)
    assert p_new.exists() and _alive(a_new)
    assert p_zero.exists() and _alive(a_zero)
    assert res.removed == 1 and res.kept == 1      # zero 那份连「可回收」的账都不进


def test_undeletable_file_keeps_its_row(iso, monkeypatch):
    """文件删不掉（被占用等）：行留着下轮再试——账本永远说实话。"""
    iid, _root = iso
    path, aid = _mk(iid, "busy.png", age_s=30 * DAY)
    orig = Path.unlink

    def boom(self, *a, **k):
        if self == path:
            raise PermissionError("busy")
        return orig(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", boom)
    res = _prune(iid)
    assert path.exists() and _alive(aid)
    assert res.removed == 0 and res.freed_bytes == 0


def test_recopied_copy_counts_as_recent_activity(iso):
    """行是 30 天前登记的，但文件刚被重新拷出来（md 内联图复活）→ 再留一个保留期。"""
    iid, _root = iso
    now = time.time()
    path, aid = _mk(iid, "inline.png", age_s=30 * DAY)
    fresh = now - 3600
    os.utime(path, (fresh, fresh))
    _prune(iid, now=now)
    assert path.exists() and _alive(aid)


def test_nothing_to_do_on_empty_instance(iso):
    iid, _root = iso
    res = _prune(iid)
    assert res.removed == 0 and res.freed_bytes == 0 and res.kept == 0


# ── 守护：全实例、定时 ───────────────────────────────────────────────


def test_sweep_app_attachments_top_level_layout(iso):
    iid, root = iso
    old_path, old_aid = _mk(iid, "old.png", age_s=8 * DAY, size=2048)
    new_path, new_aid = _mk(iid, "new.png", age_s=1 * DAY)
    from infrastructure.scheduler.attachment_gc import sweep_app_attachments

    instances, removed, freed = sweep_app_attachments(root / "apps")
    assert (instances, removed) == (1, 1)
    assert freed == pytest.approx(2048 / 1e6)
    assert not old_path.exists() and not _alive(old_aid)
    assert new_path.exists() and _alive(new_aid)


def test_sweep_skips_identity_that_resolves_elsewhere(tmp_path, monkeypatch):
    """目录→身份是按目录名反推的；身份解析到别处（服务型身份注册表不认）
    → 跳过，绝不去别处建目录动手。"""
    import infrastructure.config as ic
    import infrastructure.persistence.instance.attachments as att_mod
    from infrastructure.scheduler.attachment_gc import (
        discover_attachment_roots, sweep_app_attachments,
    )

    monkeypatch.setattr(ic, "get_project_root", lambda: tmp_path)
    att_mod._dbs.clear()
    try:
        stale = tmp_path / "apps" / "some-def" / "services" / "sid-x" / "data" / "attachments"
        stale.mkdir(parents=True)
        found = discover_attachment_roots(tmp_path / "apps")
        assert [iid for iid, _d in found] == ["sid-x"]

        instances, removed, freed = sweep_app_attachments(tmp_path / "apps")
        assert (instances, removed, freed) == (0, 0, 0.0)
        assert not (tmp_path / "apps" / "sid-x").exists(), "不许凭空建出影子目录"
    finally:
        att_mod._dbs.clear()


def test_knobs_default_and_env(tmp_path, monkeypatch):
    from infrastructure.scheduler import attachment_gc

    monkeypatch.delenv("ATTACHMENT_RETENTION_DAYS", raising=False)
    monkeypatch.delenv("ATTACHMENT_MAX_MB", raising=False)
    assert attachment_gc.retention_days() == 7 and attachment_gc.max_mb() == 300
    monkeypatch.setenv("ATTACHMENT_RETENTION_DAYS", "30")
    monkeypatch.setenv("ATTACHMENT_MAX_MB", "1024")
    assert attachment_gc.retention_days() == 30 and attachment_gc.max_mb() == 1024
    monkeypatch.setenv("ATTACHMENT_RETENTION_DAYS", "0")
    monkeypatch.setenv("ATTACHMENT_MAX_MB", "junk")
    assert attachment_gc.retention_days() == 1 and attachment_gc.max_mb() == 300


def test_daemon_thread_starts_and_stops():
    import threading

    from infrastructure.scheduler.attachment_gc import start_attachment_gc_daemon

    stop = threading.Event()
    t = start_attachment_gc_daemon(stop_event=stop, interval_s=3600)
    assert t.daemon and t.is_alive()
    stop.set()
    t.join(timeout=2)
    assert not t.is_alive()


# ── md 内联图：副本被回收，原图还在就复活 ────────────────────────────


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


async def _get_raw(aid: str) -> tuple[int, bytes]:
    import application.api.app_config_routes as acr

    app = web.Application()
    app.router.add_get("/api/app/attachments/{attachment_id}/raw", acr.get_attachment_raw)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", _free_port())
    await site.start()
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as s:
            async with s.get(f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
                             f"/api/app/attachments/{quote(aid, safe='')}/raw") as resp:
                return resp.status, await resp.read()
    finally:
        await runner.cleanup()


@pytest.fixture
def one_instance(tmp_path, monkeypatch):
    import infrastructure.config as ic
    import infrastructure.persistence.instance.attachments as att_mod

    root = tmp_path
    (root / "apps" / "i-a" / "data").mkdir(parents=True)
    reg = root / "var" / "instances.json"
    reg.parent.mkdir(parents=True, exist_ok=True)
    reg.write_text(json.dumps({
        "i-a": {"display_name": "甲", "created_at": "2026-12-24T10:00:00"},
    }), encoding="utf-8")
    monkeypatch.setattr(ic, "get_project_root", lambda: root)
    att_mod._dbs.clear()
    token = ic.set_current_instance_id("i-a")
    try:
        yield root
    finally:
        ic.reset_current_instance_id(token)
        att_mod._dbs.clear()


def _register_inline_copy(root: Path, name: str, content: bytes):
    """工作区原图 + 一行 md 内联图登记（source_key=原图绝对路径，副本不存在）。"""
    import infrastructure.persistence.instance.attachments as att_mod

    img = root / "workspaces" / "demo" / name
    img.parent.mkdir(parents=True, exist_ok=True)
    img.write_bytes(content)
    copy = att_mod.attachments_dir("i-a") / (hashlib.sha256(content).hexdigest()[:16] + ".png")
    att = att_mod.register_attachment(
        instance_id="i-a", source="local", source_key=str(img.resolve()),
        mime="image/png", local_path=str(copy), size_bytes=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
    )
    assert not copy.exists()
    return img, copy, att


def test_raw_revives_md_inline_copy_from_workspace_original(one_instance):
    img, copy, att = _register_inline_copy(one_instance, "chart.png", b"PNG-ORIGINAL" * 50)
    status, body = asyncio.run(_get_raw(att.attachment_id))
    assert status == 200 and body == img.read_bytes()
    assert copy.exists() and copy.read_bytes() == img.read_bytes()
    # 复活算又一次活跃：刚拷回来的副本不会被下一轮回收立刻带走
    from infrastructure.persistence.instance.attachments import prune_attachments

    db_copy_ts = copy.stat().st_mtime
    assert db_copy_ts > time.time() - 60
    prune_attachments("i-a", max_age_s=7 * DAY, max_mb=300)
    assert copy.exists()


def test_raw_does_not_revive_when_original_changed(one_instance):
    """原图被换过（同名不同图）：宁可 404 也不给错图。"""
    img, copy, att = _register_inline_copy(one_instance, "chart.png", b"PNG-ORIGINAL" * 50)
    img.write_bytes(b"PNG-REPLACED" * 50)
    status, _body = asyncio.run(_get_raw(att.attachment_id))
    assert status == 404 and not copy.exists()


def test_raw_does_not_revive_user_upload_or_missing_original(one_instance):
    """人给的不走复活；原图也没了就 404（与回收前行为一致）。"""
    import infrastructure.persistence.instance.attachments as att_mod

    gone = att_mod.attachments_dir("i-a") / "aaaa.png"
    up = att_mod.register_attachment(
        instance_id="i-a", source="upload", source_key=str(gone),
        mime="image/png", local_path=str(gone), size_bytes=10, sha256="0" * 64,
    )
    assert asyncio.run(_get_raw(up.attachment_id))[0] == 404
    assert not gone.exists()

    img, copy, att = _register_inline_copy(one_instance, "chart.png", b"PNG-ORIGINAL" * 50)
    img.unlink()
    assert asyncio.run(_get_raw(att.attachment_id))[0] == 404
    assert not copy.exists()


# ── sense_image：查不到时说实话 ──────────────────────────────────────


def test_sense_image_says_local_images_expire(one_instance):
    """旧的「附件不会过期」是假话（本机画面有保留期）——必须换成实话。"""
    import interfaces.tools.vision_tool as vt

    out = vt._handle_sense_image({"attachment_id": "local:deadbeef0000"})
    assert "不存在" in out and "保留" in out and "不会过期" not in out
