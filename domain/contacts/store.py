"""Contacts storage — 用户为单位的多平台 ID 映射 + 黑名单。

Schema:
  contacts(id PK, name, notes, about, kind, blocked, block_reason, updated_at)
    -- notes: 短备注；about: 自由文本画像（替代已退役的 HIM.md）
    -- kind: 'human' / 'bot' / 'system'
  contact_ids(contact_id, platform, platform_id, PRIMARY KEY(compound))
    -- platform: 'feishu' / 'dingtalk' / 'wechat' / ...
    -- platform_id: 该平台下的 user identifier

Lookup: 给 (platform, platform_id) → 返回 contact（含 name 和 blocked flag）。
"""

from __future__ import annotations

import logging
import sqlite3
import uuid
from pathlib import Path

from domain.lifecycle.clock import now_iso as _now_iso

logger = logging.getLogger(__name__)

# 占位档案名（2026-11-09 zhp：机制而非一次性修复）——声纹未判出人时落账
# 名落进 contacts.name，此后被当"已有真名"挡住一切补名 → 档案永久叫占位
# 名。占位不是名字：补名守卫和写入守卫都认它。
# 措辞（2026-12-08 zhp 拍板）：占位显示名「说话人」；旧数据里还有存量
# 「未知说话人」，占位判定两类都认（判断一律走 is_placeholder_speaker_name，
# 不要裸比常量——存量行与存量档案才会被正确放行补名）。
UNKNOWN_SPEAKER_NAME = "说话人"
LEGACY_UNKNOWN_SPEAKER_NAMES = ("未知说话人",)
# 「其他说话人」（2026-12-18 zhp：不是我说的话标「其他说话人」）——说的是「不是我」，
# 不是哪一个人的名字：联系人补名同样不能把它当真名写进去。
OTHER_SPEAKER_NAME = "其他说话人"


def is_placeholder_speaker_name(name: str | None) -> bool:
    """说话人占位名判定（含历史措辞和「其他说话人」）：占位不是名字，补名/写名守卫用它。"""
    n = str(name or "").strip()
    return (not n or n == UNKNOWN_SPEAKER_NAME or n in LEGACY_UNKNOWN_SPEAKER_NAMES
            or n == OTHER_SPEAKER_NAME)


def _state_db_path() -> Path:
    from infrastructure.config import get_runtime_state_db_path
    return get_runtime_state_db_path()


# 进程级 schema 记忆：同一库路径全套 DDL/迁移只跑一遍。
# 社交圈引导一次会连调上百次 store 操作，此前每次操作都全量过 ensure_schema
# （连接+DDL+PRAGMA+dupes 扫描+commit ≈ 15ms/次），是新建服务记录 POST 同步段
# 15s 的大头（2026-10-13 实测定位）。库文件按路径幂等，进程内 schema 不会回退。
_SCHEMA_READY: set[str] = set()


def ensure_schema() -> None:
    """建表（幂等）。在 instance ContextVar 已设置后调用。

    Migrations:
      - v1: contacts(open_id PK, name, notes, updated_at) + blocked_contacts
      - v2: 用户为单位的多平台 ID。检测旧表自动 migrate。
    """
    db_path = _state_db_path()
    _key = str(db_path)
    if _key in _SCHEMA_READY:
        return
    if not db_path.exists():
        db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS contacts (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL DEFAULT '',
                notes TEXT DEFAULT '',
                about TEXT DEFAULT '',
                kind TEXT NOT NULL DEFAULT 'human',
                blocked INTEGER NOT NULL DEFAULT 0,
                block_reason TEXT DEFAULT '',
                updated_at TEXT DEFAULT ''
            )
            """
        )
        # 兼容旧 DB:若 contacts 表无 about 列(remember_him 退役前), ADD COLUMN。
        # about 替代 HIM.md 自由文本画像;非破坏性迁移,老 rows 默认空串。
        try:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(contacts)").fetchall()]
            if cols and "about" not in cols:
                conn.execute("ALTER TABLE contacts ADD COLUMN about TEXT DEFAULT ''")
        except sqlite3.Error:
            pass
        # 若列 DEFAULT 是历史 naive localtime 值，全表回填一次 + 切到应用层主动写入。
        # 保持表结构兼容（无需 ALTER DEFAULT），所有 INSERT/UPDATE 在应用层显式传入 clock.now_iso()。
        # 兜底：存量列 DEFAULT 失效时，确保未传入的 INSERT 行也能拿到 UTC ISO（用 AFTER INSERT 触发器代价大，未启用）。
        # 接下来的 INSERT/UPDATE 处会主动写入更新时间。
        # 兼容旧 DB：添加 kind 列（不存在则加）
        try:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(contacts)").fetchall()]
            if cols and "kind" not in cols:
                conn.execute("ALTER TABLE contacts ADD COLUMN kind TEXT NOT NULL DEFAULT 'human'")
        except sqlite3.Error:
            pass
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS contact_ids (
                contact_id TEXT NOT NULL,
                platform TEXT NOT NULL,
                platform_id TEXT NOT NULL,
                notes TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (contact_id, platform, platform_id)
            )
            """
        )
        # 兼容旧库：contact_ids.notes 可能不存在（通道级备注，2026-12-01）
        try:
            conn.execute("ALTER TABLE contact_ids ADD COLUMN notes TEXT NOT NULL DEFAULT ''")
        except sqlite3.Error:
            pass
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_contact_ids_lookup "
            "ON contact_ids(platform, platform_id)"
        )
        # ── chats 窗口档案表（2026-08-26 联系人机制重构）──
        # OC = 窗口 ID（群窗口/私聊窗口一律平等）；dm|group 是 type 字段，
        # 只从 ingress 的 is_group 真值写入，永不从 ID 前缀推断。
        # 自动建档（ingress 每条消息 upsert），模型只读。
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS chats (
                chat_id TEXT PRIMARY KEY,
                name TEXT NOT NULL DEFAULT '',
                type TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                updated_at TEXT DEFAULT '',
                contact_id TEXT NOT NULL DEFAULT ''
            )
            """
        )
        # 旧库迁移：contact_id 外键（2026-11-09 zhp 拍板——窗口↔人靠名字快照
        # 是弱关联，微信窗口建档名空即断链）。幂等：无列才 ALTER。
        _cols = {r[1] for r in conn.execute("PRAGMA table_info(chats)").fetchall()}
        if "contact_id" not in _cols:
            conn.execute("ALTER TABLE chats ADD COLUMN contact_id TEXT NOT NULL DEFAULT ''")
        # 一次性回填存量（两条确定性映射，都只填空行、命中才填，不猜）：
        # ① 同键窗口：微信 chat_id=open_id 即身份键，直接反查。
        # ② 语音窗口：chat_id=customer:{X}_voice 是 voice_channel_chat_id 的
        #    账本约定 → 身份 voice|{X}。substr 算术：剥 'customer:'(9) 与
        #    '_voice'(6) 得 X。
        # 飞书 chat_id=oc_（会话）与身份 ou_（open id）无账本映射，留空靠
        # 下次落账补。
        try:
            conn.execute(
                """
                UPDATE chats SET contact_id = (
                    SELECT ci.contact_id FROM contact_ids ci
                    WHERE ci.platform_id = chats.chat_id
                    ORDER BY ci.contact_id LIMIT 1
                )
                WHERE chats.type = 'dm' AND chats.contact_id = ''
                  AND EXISTS (
                      SELECT 1 FROM contact_ids ci
                      WHERE ci.platform_id = chats.chat_id
                  )
                """
            )
            conn.execute(
                """
                UPDATE chats SET contact_id = (
                    SELECT ci.contact_id FROM contact_ids ci
                    WHERE ci.platform = 'voice'
                      AND ci.platform_id = substr(
                          chats.chat_id, 10, length(chats.chat_id) - 15)
                    ORDER BY ci.contact_id LIMIT 1
                )
                WHERE chats.type = 'dm' AND chats.contact_id = ''
                  AND chats.chat_id LIKE 'customer:%'
                  AND substr(chats.chat_id, -6) = '_voice'
                  AND EXISTS (
                      SELECT 1 FROM contact_ids ci
                      WHERE ci.platform = 'voice'
                        AND ci.platform_id = substr(
                            chats.chat_id, 10, length(chats.chat_id) - 15)
                  )
                """
            )
        except sqlite3.Error:
            pass
        # 群窗口不绑人（2026-12-22 zhp）：历史数据里群行可能挂着联系人
        # （内部群→小力，显示名联系人优先被顶成「一个人的群聊」），存量清洗。
        # 幂等：每次 ensure_schema 都跑，群行 contact_id 恒为空。
        try:
            conn.execute("UPDATE chats SET contact_id = '' WHERE type = 'group' AND contact_id != ''")
        except sqlite3.Error:
            pass
        # ── contact_ids 唯一性防线：同一 (platform, platform_id) 只能挂一个联系人。
        # 旧数据可能已有重复（alpha 曾有同 ou 双挂）——建 UNIQUE 索引前清一次：
        # 每组重复保留 contact_id 字典序最小的一行（确定性去重）。
        try:
            dupes = conn.execute(
                """
                SELECT platform, platform_id, COUNT(*) c
                FROM contact_ids GROUP BY platform, platform_id HAVING c > 1
                """
            ).fetchall()
            if dupes:
                conn.execute(
                    """
                    DELETE FROM contact_ids WHERE rowid NOT IN (
                        SELECT MIN(rowid) FROM contact_ids
                        GROUP BY platform, platform_id
                    )
                    """
                )
                logger.info("contact_ids dedup: removed duplicates for %d id group(s)", len(dupes))
        except sqlite3.Error:
            pass
        # 存量 chats 表补 notes 列（幂等）
        try:
            chat_cols = [r[1] for r in conn.execute("PRAGMA table_info(chats)").fetchall()]
            if chat_cols and "notes" not in chat_cols:
                conn.execute("ALTER TABLE chats ADD COLUMN notes TEXT NOT NULL DEFAULT ''")
        except sqlite3.Error:
            pass
        # 存量 chats 表补 group_policy 列（幂等，2026-11-06 zhp：群消息响应策略
        # 维护在联系人窗口档案——每 agent 对每群一份：all/mentioned/none，
        # 空串=默认 mentioned 被艾特才查看）
        try:
            chat_cols = [r[1] for r in conn.execute("PRAGMA table_info(chats)").fetchall()]
            if chat_cols and "group_policy" not in chat_cols:
                conn.execute("ALTER TABLE chats ADD COLUMN group_policy TEXT NOT NULL DEFAULT ''")
        except sqlite3.Error:
            pass
        # INSERT OR IGNORE 的写入方依赖此约束拦截跨联系人重复
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_contact_ids_platform_id "
            "ON contact_ids(platform, platform_id)"
        )
        # Migration: 旧 contacts 表（v1, open_id 为 PK）→ v2
            # 仅在 schema 是 v1 时执行；用 PRAGMA 检测。
        try:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(contacts)").fetchall()]
            if cols and "open_id" in cols and "id" not in cols:
                _migrate_v1_to_v2(conn)
        except sqlite3.Error:
            pass
        conn.commit()
        _SCHEMA_READY.add(_key)
    finally:
        conn.close()


def _migrate_v1_to_v2(conn: sqlite3.Connection) -> None:
    """v1 schema → v2: open_id-as-PK → contact + contact_ids. blocked_contacts 也并入。"""
    logger.info("Migrating contacts schema v1 → v2")
    conn.executescript(
        """
        ALTER TABLE contacts RENAME TO contacts_v1_legacy;
        CREATE TABLE contacts (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL DEFAULT '',
            notes TEXT DEFAULT '',
            about TEXT DEFAULT '',
            blocked INTEGER NOT NULL DEFAULT 0,
            block_reason TEXT DEFAULT '',
            updated_at TEXT DEFAULT ''
        );
        CREATE TABLE contact_ids (
            contact_id TEXT NOT NULL,
            platform TEXT NOT NULL,
            platform_id TEXT NOT NULL,
            PRIMARY KEY (contact_id, platform, platform_id)
        );
        """
    )
    blocks: dict[str, str] = {}
    try:
        for row in conn.execute("SELECT open_id, reason FROM blocked_contacts"):
            blocks[row[0]] = row[1] or ""
    except sqlite3.Error:
        pass

    for row in conn.execute("SELECT open_id, name, notes FROM contacts_v1_legacy"):
        open_id, name, notes = row
        if not open_id:
            continue
        cid = str(uuid.uuid4())
        is_blocked = 1 if open_id in blocks else 0
        reason = blocks.get(open_id, "")
        conn.execute(
            "INSERT INTO contacts (id, name, notes, blocked, block_reason, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (cid, name or "", notes or "", is_blocked, reason, _now_iso()),
        )
        conn.execute(
            "INSERT INTO contact_ids (contact_id, platform, platform_id) VALUES (?, 'feishu', ?)",
            (cid, open_id),
        )
    try:
        conn.execute("DROP TABLE blocked_contacts")
    except sqlite3.Error:
        pass
    logger.info("Migration v1 → v2 done")


# ──────────────────────────────── CRUD: contacts ────────────────────────────────


def _row_to_contact(row: sqlite3.Row, *, ids_by_contact: dict | None = None) -> dict:
    d = dict(row)
    d["blocked"] = bool(d.get("blocked", 0))
    if ids_by_contact is not None:
        d["platform_ids"] = ids_by_contact.get(d["id"], [])
    return d


def _load_ids_grouped(conn: sqlite3.Connection, contact_ids: list[str]) -> dict[str, list[dict]]:
    if not contact_ids:
        return {}
    placeholders = ",".join("?" * len(contact_ids))
    rows = conn.execute(
        f"SELECT contact_id, platform, platform_id, notes FROM contact_ids "
        f"WHERE contact_id IN ({placeholders}) ORDER BY platform, platform_id",
        contact_ids,
    ).fetchall()
    out: dict[str, list[dict]] = {}
    for cid, platform, platform_id, notes in rows:
        out.setdefault(cid, []).append(
            {"platform": platform, "platform_id": platform_id, "notes": notes or ""}
        )
    return out


def list_contacts(*, include_blocked: bool = True) -> list[dict]:
    """列全部联系人。include_blocked=False 时仅返回未拉黑的。"""
    if not _state_db_path().exists():
        return []
    try:
        conn = sqlite3.connect(str(_state_db_path()))
        conn.row_factory = sqlite3.Row
        try:
            sql = "SELECT id, name, notes, about, kind, blocked, block_reason, updated_at FROM contacts"
            if not include_blocked:
                sql += " WHERE blocked = 0"
            sql += " ORDER BY name"
            rows = conn.execute(sql).fetchall()
            ids_by_contact = _load_ids_grouped(conn, [r["id"] for r in rows])
            return [_row_to_contact(r, ids_by_contact=ids_by_contact) for r in rows]
        finally:
            conn.close()
    except sqlite3.Error:
        return []


def get_contact(contact_id: str) -> dict | None:
    if not contact_id or not _state_db_path().exists():
        return None
    try:
        conn = sqlite3.connect(str(_state_db_path()))
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT id, name, notes, about, kind, blocked, block_reason, updated_at FROM contacts WHERE id = ?",
                (contact_id,),
            ).fetchone()
            if not row:
                return None
            ids = _load_ids_grouped(conn, [row["id"]]).get(row["id"], [])
            d = _row_to_contact(row)
            d["platform_ids"] = ids
            return d
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def create_contact(
    *,
    name: str,
    notes: str = "",
    about: str = "",
    kind: str = "human",
    platform_ids: list[dict] | None = None,
) -> dict:
    """新建一个 contact。platform_ids: [{"platform": "feishu", "platform_id": "ou_xxx"}, ...]

    kind ∈ {"human", "bot", "system"}：
      - human:  真人用户（默认）
      - bot:    其他实例/机器人（用于 mention auto-detect）
      - system: 系统通知账号

    about: 自由文本画像（替代已退役的 HIM.md）；notes 是短备注，about 是长画像。

    跨平台合并：若某个 platform_id 已绑给 stub（name 空），自动合并进新 contact。
    """
    ensure_schema()
    kind = (kind or "human").strip().lower() or "human"
    if kind not in ("human", "bot", "system"):
        kind = "human"
    cid = str(uuid.uuid4())
    conn = sqlite3.connect(str(_state_db_path()))
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO contacts (id, name, notes, about, kind, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (cid, name, notes, about, kind, _now_iso()),
        )
        for pid in platform_ids or []:
            p = (pid.get("platform") or "").strip()
            v = (pid.get("platform_id") or "").strip()
            if not (p and v):
                continue
            # 检测是否已绑给 stub → 自动合并
            existing = conn.execute(
                "SELECT contact_id FROM contact_ids WHERE platform = ? AND platform_id = ? AND contact_id != ?",
                (p, v, cid),
            ).fetchall()
            for (other_cid,) in existing:
                other_name = conn.execute(
                    "SELECT name FROM contacts WHERE id = ?", (other_cid,)
                ).fetchone()
                if other_name and (other_name[0] or "") == "":
                    conn.execute(
                        "DELETE FROM contact_ids WHERE contact_id = ?",
                        (other_cid,),
                    )
                    conn.execute("DELETE FROM contacts WHERE id = ?", (other_cid,))
                    logger.info(
                        "create_contact: auto-merged stub %s into %s",
                        other_cid[:8], cid[:8],
                    )
            conn.execute(
                "INSERT OR IGNORE INTO contact_ids (contact_id, platform, platform_id) VALUES (?, ?, ?)",
                (cid, p, v),
            )
        conn.commit()
    except sqlite3.Error as exc:
        conn.rollback()
        logger.warning("create_contact failed: %s", exc)
    finally:
        conn.close()
    result = get_contact(cid) or {"id": cid, "name": name, "notes": notes, "about": about, "platform_ids": []}

    # 自动注册联系人到 entity_index——让联想召回能命中
    try:
        from domain.memory.memory.consciousness.entity_index import sync_entity_from_source
        entity_name = name if name and name.strip() else cid[:8]
        sync_entity_from_source(
            entity_name,
            entity_type="person",
            summary=f"联系人: {name or '(未命名)'}" + (f"，备注: {notes}" if notes else ""),
            extra={"contact_id": cid, "kind": kind},
        )
        # 如果有 name 且 name != cid，也注册 cid 作为 alias
        if name and name.strip() and name != cid:
            import contextlib
            with contextlib.suppress(Exception):
                from domain.memory.memory.consciousness.entity_index import mark_entity_status
                # 不注册 cid 为别名——太长了。但如果 name 为空的 stub，
                # 后续 merge_contacts 时会触发 entity 同步。
                pass
    except Exception:
        pass

    return result


def update_contact(contact_id: str, *, name: str | None = None, notes: str | None = None,
                   about: str | None = None,
                   kind: str | None = None,
                   platform_ids: list[dict] | None = None) -> dict | None:
    """更新 contact 字段。platform_ids 给定时**整体替换**该 contact 的所有 platform_id。

    about: 自由文本画像(替代 HIM.md)。传 None 不动;传空串/非空都按字面更新。
    kind ∈ {"human", "bot", "system"}，可选。

    跨平台合并语义：若新 platform_id 已绑给其他 contact（且对方是 stub —— name 空 + 单 ID），
    则自动解除对方的绑定并删除该 stub，避免重复 scatter。事务保护。
    """
    if not contact_id:
        return None
    ensure_schema()
    if kind is not None:
        k = (kind or "human").strip().lower() or "human"
        if k not in ("human", "bot", "system"):
            k = "human"
        kind = k
    conn = sqlite3.connect(str(_state_db_path()))
    try:
        conn.execute("BEGIN IMMEDIATE")
        sets: list[str] = []
        args: list = []
        if name is not None:
            sets.append("name = ?")
            args.append(name)
        if notes is not None:
            sets.append("notes = ?")
            args.append(notes)
        if about is not None:
            sets.append("about = ?")
            args.append(about)
        if kind is not None:
            sets.append("kind = ?")
            args.append(kind)
        if sets:
            sets.append("updated_at = ?")
            args.append(_now_iso())
            args.append(contact_id)
            sql = "UPDATE contacts SET " + ", ".join(sets) + " WHERE id = ?"
            conn.execute(
                sql,
                args,
            )
        if platform_ids is not None:
            # 跨平台合并：检测即将绑定的 platform_id 是否已属于其他 contact
            # 仅自动合并 stub（name 空）；非 stub contact 视为冲突，跳过该条插入
            conn.execute("DELETE FROM contact_ids WHERE contact_id = ?", (contact_id,))
            for pid in platform_ids:
                p = (pid.get("platform") or "").strip()
                v = (pid.get("platform_id") or "").strip()
                if not (p and v):
                    continue
                # 检测该 (platform, platform_id) 是否已绑给其他 contact
                existing = conn.execute(
                    "SELECT contact_id FROM contact_ids WHERE platform = ? AND platform_id = ? AND contact_id != ?",
                    (p, v, contact_id),
                ).fetchall()
                for (other_cid,) in existing:
                    # 判断对方是否是 stub：name 空
                    other_name = conn.execute(
                        "SELECT name FROM contacts WHERE id = ?", (other_cid,)
                    ).fetchone()
                    if other_name and (other_name[0] or "") == "":
                        # stub → 解除该 platform_id 绑定；若 stub 因此无任何绑定则自动删除
                        conn.execute(
                            "DELETE FROM contact_ids WHERE contact_id = ? AND platform = ? AND platform_id = ?",
                            (other_cid, p, v),
                        )
                        remaining = conn.execute(
                            "SELECT COUNT(*) FROM contact_ids WHERE contact_id = ?", (other_cid,)
                        ).fetchone()[0]
                        if remaining == 0:
                            conn.execute("DELETE FROM contacts WHERE id = ?", (other_cid,))
                            logger.info(
                                "Auto-merged stub %s into %s (platform=%s)",
                                other_cid[:8], contact_id[:8], p,
                            )
                    # 非 stub contact：保留绑定，本侧 INSERT OR IGNORE 会自然跳过
                conn.execute(
                    "INSERT OR IGNORE INTO contact_ids (contact_id, platform, platform_id) VALUES (?, ?, ?)",
                    (contact_id, p, v),
                )
        conn.commit()
    except sqlite3.Error as exc:
        conn.rollback()
        logger.warning("update_contact failed: %s", exc)
        return None
    finally:
        conn.close()
    return get_contact(contact_id)


def enrich_last_inbound(contacts: list[dict]) -> list[dict]:
    """给联系人列表补最近一条入站消息（last_message/last_ts/chat_id/chat_kind）。

    单一来源：控制台 ContactsTab 与产品面「联系人」tab 共用（2026-11-06）。
    批拉 messages.db：收集全部 platform_id 一次 SQL，再按 ts 最大归到人。
    """
    try:
        from domain.messages import last_inbound_per_sender

        sender_ids = []
        for c in contacts:
            for pid in (c.get("platform_ids") or []):
                pidv = pid.get("platform_id") or ""
                if pidv:
                    sender_ids.append(pidv)
        last_map = last_inbound_per_sender(sender_ids) if sender_ids else {}
    except Exception:
        last_map = {}
    for c in contacts:
        best = None
        for pid in (c.get("platform_ids") or []):
            pidv = pid.get("platform_id") or ""
            hit = last_map.get(pidv)
            if hit and (best is None or hit.get("ts", "") > best.get("ts", "")):
                best = hit
        if best:
            c["last_message"] = best.get("text", "")[:200]
            c["last_ts"] = best.get("ts", "")
            c["chat_id"] = best.get("chat_id", "")
            c["chat_kind"] = best.get("chat_kind", "")
        else:
            c["last_message"] = ""
            c["last_ts"] = ""
            c["chat_id"] = ""
            c["chat_kind"] = ""
    return contacts


def del_contact(contact_id: str) -> bool:
    if not contact_id:
        return False
    if not _state_db_path().exists():
        return False
    try:
        conn = sqlite3.connect(str(_state_db_path()))
        try:
            cur = conn.execute("DELETE FROM contacts WHERE id = ?", (contact_id,))
            conn.execute("DELETE FROM contact_ids WHERE contact_id = ?", (contact_id,))
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("contacts delete failed: %s", exc)
        return False


def merge_contacts(source_id: str, target_id: str) -> bool:
    """把 source contact 合并到 target——source 的所有 platform_ids 迁移到 target，
    然后删除 source。

    用于"同一个人在系统里被注册成两条 contact"的人工合并场景。

    合并规则：
      - source 的 platform_ids 逐条 INSERT OR IGNORE 到 target
      - target 的 name/notes/kind 保留不变（用户可以在合并后编辑）
      - 如果 source 有 notes 且 target notes 为空，把 source notes 复制过去
      - 删除 source contact + source 的 contact_ids
    """
    if not source_id or not target_id or source_id == target_id:
        return False
    if not _state_db_path().exists():
        return False
    ensure_schema()
    # 双侧存在性校验（缺失时静默成功会让调用方误以为合并完成）
    try:
        conn = sqlite3.connect(str(_state_db_path()))
        try:
            both = conn.execute(
                "SELECT COUNT(*) FROM contacts WHERE id IN (?, ?)",
                (source_id, target_id),
            ).fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error:
        return False
    if both != 2:
        logger.warning("merge_contacts: source/target 不齐全 (%d/2)，拒绝合并", both)
        return False
    try:
        conn = sqlite3.connect(str(_state_db_path()))
        try:
            conn.execute("BEGIN IMMEDIATE")
            # 读取 source 的 platform_ids。注意顺序（2026-11-06 实测丢失事故）：
            # 库上有 UNIQUE INDEX uq_contact_ids_platform_id(platform, platform_id)，
            # 若先 INSERT target 行会撞唯一索引被 OR IGNORE 静默吞掉，随后
            # DELETE source 把原行删掉 → 标识凭空丢失。必须先删 source 行、
            # 再插 target 行，同一事务内原子完成。
            source_pids = conn.execute(
                "SELECT platform, platform_id FROM contact_ids WHERE contact_id = ?",
                (source_id,),
            ).fetchall()
            # 1. 先释放 source 占用的通道标识
            conn.execute("DELETE FROM contact_ids WHERE contact_id = ?", (source_id,))
            # 2. 迁移到 target（此时唯一索引无冲突；真撞车=同一标识本来就重复挂两个联系人，IGNORE 保先到者）
            moved = 0
            for p, pid in source_pids:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO contact_ids (contact_id, platform, platform_id) "
                    "VALUES (?, ?, ?)",
                    (target_id, p, pid),
                )
                moved += cur.rowcount
            # 3. 如果 target notes 为空，把 source 的 notes 补过来
            src = conn.execute(
                "SELECT notes FROM contacts WHERE id = ?", (source_id,)
            ).fetchone()
            tgt = conn.execute(
                "SELECT notes FROM contacts WHERE id = ?", (target_id,)
            ).fetchone()
            if src and tgt and not (tgt[0] or "").strip() and (src[0] or "").strip():
                conn.execute(
                    "UPDATE contacts SET notes = ?, updated_at = ? WHERE id = ?",
                    (src[0], _now_iso(), target_id),
                )
            # 4. 窗口外键跟随（2026-11-09 外键改造配套）：指向 source 的窗口
            # 改指 target——否则合并删档后窗口绑定悬空，前端全亮"未关联"。
            conn.execute(
                "UPDATE chats SET contact_id = ? WHERE contact_id = ?",
                (target_id, source_id),
            )
            # 5. 删除 source 本体
            conn.execute("DELETE FROM contacts WHERE id = ?", (source_id,))
            conn.commit()
            logger.info(
                "merge_contacts: source %s → target %s (%d/%d platform_ids moved)",
                source_id[:8], target_id[:8], moved, len(source_pids),
            )
            logger.info(
                "merge_contacts: source %s → target %s (%d platform_ids moved)",
                source_id[:8], target_id[:8], len(source_pids),
            )
            # 同步 entity_index——如果 source 和 target 都有对应实体、做 entity merge
            try:
                from domain.memory.memory.consciousness.entity_index import merge_entities, sync_entity_from_source
                src_name = conn.execute(
                    "SELECT name FROM contacts WHERE id = ?", (source_id,)
                ).fetchone()
                tgt_name = conn.execute(
                    "SELECT name FROM contacts WHERE id = ?", (target_id,)
                ).fetchone()
                src_name_val = (src_name[0] if src_name else "") or source_id[:8]
                tgt_name_val = (tgt_name[0] if tgt_name else "") or target_id[:8]
                merge_entities(src_name_val, tgt_name_val)
                sync_entity_from_source(tgt_name_val, entity_type="person",
                                       extra={"contact_id": target_id, "merged_from": source_id[:8]})
            except Exception:
                pass
            return True
        except sqlite3.Error:
            conn.rollback()
            raise
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("merge_contacts failed: %s", exc)
        return False


def set_blocked(contact_id: str, blocked: bool, reason: str = "") -> bool:
    """设置黑名单状态。返回是否真改了一行。"""
    if not contact_id or not _state_db_path().exists():
        return False
    try:
        conn = sqlite3.connect(str(_state_db_path()))
        try:
            cur = conn.execute(
                "UPDATE contacts SET blocked = ?, block_reason = ?, "
                "updated_at = ? WHERE id = ?",
                (1 if blocked else 0, reason, _now_iso(), contact_id),
            )
            conn.commit()
            result = cur.rowcount > 0
            if result:
                try:
                    from domain.memory.memory.consciousness.entity_index import mark_entity_status
                    name_row = conn.execute(
                        "SELECT name FROM contacts WHERE id = ?", (contact_id,)
                    ).fetchone()
                    entity_name = (name_row[0] if name_row and name_row[0] else "") or contact_id[:8]
                    mark_entity_status(entity_name, contact_blocked=blocked,
                                       block_reason=reason if blocked else "")
                except Exception:
                    pass
            return result
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("set_blocked failed: %s", exc)
        return False


# ──────────────────────────────── Lookup helpers ────────────────────────────────


# ── chats 窗口档案（OC → name/type；自动建档，模型只读）──────────────────────


def upsert_chat(chat_id: str, name: str = "", chat_type: str = "",
                notes: str | None = None, contact_id: str = "") -> None:
    """窗口档案 upsert（ingress 每条入站消息调用）。

    chat_type 只接受 'dm' | 'group'——必须来自 ingress 的 is_group 真值，
    永不从 OC 前缀推断（私聊窗口也是 oc_ 开头，前缀推断是历史 bug 源头）。
    name：群窗口为群名；私聊窗口为对方人名（展示用）。空值不覆盖已有。
    notes：窗口备注（如群收发规则）。None=不动；非 None 按字面覆盖。
    contact_id：dm 窗口对方的联系人外键（2026-11-09 结构改造——绑定不再靠
    名字快照）。群窗口不绑（成员多人）；空值不覆盖已有（与 name 同语义）。
    """
    cid = (chat_id or "").strip()
    if not cid:
        return
    _name = (name or "").strip()
    _type = (chat_type or "").strip().lower()
    if _type not in ("dm", "group"):
        _type = ""  # 未知类型留空（中性），绝不猜
    _notes = "" if notes is None else notes.strip()
    _ct = (contact_id or "").strip()
    if _type == "group":
        # 群窗口不绑人（成员多人）——2026-12-22 zhp：内部群身上曾挂着 agent
        # 联系人，显示名联系人优先，群名被顶成「小力」成了「一个人的群聊」。
        # 写入守卫：群行一律不落 contact_id，历史坏数据由 ensure_schema 清洗。
        _ct = ""
    ensure_schema()
    conn = sqlite3.connect(str(_state_db_path()))
    try:
        conn.execute(
            """
            INSERT INTO chats (chat_id, name, type, notes, updated_at, contact_id)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                name = CASE WHEN excluded.name != '' THEN excluded.name ELSE chats.name END,
                type = CASE WHEN excluded.type != '' THEN excluded.type ELSE chats.type END,
                notes = CASE WHEN excluded.notes != '' THEN excluded.notes ELSE chats.notes END,
                updated_at = excluded.updated_at,
                contact_id = CASE WHEN excluded.contact_id != '' THEN excluded.contact_id
                                  ELSE chats.contact_id END
            """,
            (cid, _name, _type, _notes, _now_iso(), _ct),
        )
        conn.commit()
    finally:
        conn.close()


def resolve_contact(query: str) -> dict | None:
    """按 UUID / 精确名 / 唯一子串找联系人。找不到或歧义返回 None。

    contact_manage 等代理工具用：agent 看到的是名字，不是 UUID。
    """
    q = (query or "").strip()
    if not q:
        return None
    cs = list_contacts() or []
    for c in cs:
        if c.get("id") == q:
            return c
    exact = [c for c in cs if (c.get("name") or "").strip() == q]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        return None  # 同名多条 = 该整理了，别猜
    hits = [c for c in cs if q in (c.get("name") or "")]
    return hits[0] if len(hits) == 1 else None


def set_channel_note(contact_id: str, platform: str, platform_id: str, note: str) -> bool:
    """写通道级备注（contact_ids.notes，2026-12-01）。"""
    if not contact_id or not (platform or "").strip() or not (platform_id or "").strip():
        return False
    try:
        conn = sqlite3.connect(str(_state_db_path()))
        conn.execute("PRAGMA busy_timeout=5000")
        try:
            cur = conn.execute(
                "UPDATE contact_ids SET notes=? WHERE contact_id=? AND platform=? AND platform_id=?",
                ((note or "").strip(), contact_id, platform.strip(), platform_id.strip()),
            )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("set_channel_note failed: %s", exc)
        return False


def lookup_chat(chat_id: str) -> dict | None:
    """OC → {name, type}。无档案返回 None（调用方中性显示，不猜类型）。"""
    cid = (chat_id or "").strip()
    if not cid:
        return None
    try:
        conn = sqlite3.connect(str(_state_db_path()))
        try:
            row = conn.execute(
                "SELECT name, type, notes FROM chats WHERE chat_id = ?", (cid,)
            ).fetchone()
            if row:
                return {"chat_id": cid, "name": row[0] or "", "type": row[1] or "", "notes": row[2] or ""}
            return None
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def search_chats(name_query: str, *, limit: int = 10) -> list[dict]:
    """按名称（含部分匹配）搜窗口档案 → [{chat_id, name, type}]。"""
    q = (name_query or "").strip()
    if not q:
        return []
    try:
        conn = sqlite3.connect(str(_state_db_path()))
        try:
            rows = conn.execute(
                "SELECT chat_id, name, type, notes FROM chats WHERE name LIKE ? "
                "ORDER BY updated_at DESC LIMIT ?",
                (f"%{q}%", limit),
            ).fetchall()
            return [{"chat_id": r[0], "name": r[1] or "", "type": r[2] or "", "notes": r[3] or ""} for r in rows]
        finally:
            conn.close()
    except sqlite3.Error:
        return []


def update_chat_notes(chat_id: str, notes: str) -> bool:
    """更新窗口备注（console 前端编辑）。群备注="这个群是干嘛的"——
    人补的语境信息，注入社交关系时给模型。返回是否命中。"""
    cid = (chat_id or "").strip()
    if not cid:
        return False
    ensure_schema()
    conn = sqlite3.connect(str(_state_db_path()))
    try:
        cur = conn.execute(
            "UPDATE chats SET notes = ?, updated_at = ? WHERE chat_id = ?",
            ((notes or "").strip(), _now_iso(), cid),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


# 通道归属平台（2026-11-07 zhp：壳联系人面板要求标明 飞书/微信/内部）。
# platform 没有落库真值（chats 表不存），展示层按 chat_id 约定前缀读；
# 新平台接入时在这里扩规则表——全系统通道平台口径的唯一出处。
# 注意与 type 的分工：type(dm/group) 有 ingress is_group 真值，绝不从前缀猜。
_CHAT_PLATFORM_RULES = (
    ("oc_", "feishu"),
    ("customer:", "internal"),
    ("app:", "internal"),
    ("subagent:", "internal"),
)


def chat_platform(chat_id: str) -> str:
    """chat_id → 归属平台标识（feishu/wechat/internal/...）。无规则命中返回空。"""
    cid = (chat_id or "").strip()
    for prefix, platform in _CHAT_PLATFORM_RULES:
        if cid.startswith(prefix):
            return platform
    return ""


def list_chats(*, limit: int = 50) -> list[dict]:
    """全部窗口档案（social_context 渲染用），按更新时间倒序。platform=展示层归属平台。"""
    try:
        conn = sqlite3.connect(str(_state_db_path()))
        try:
            # contact_name 随行带出（2026-11-09 外键改造）：绑定缺失前端直接
            # 可见，不再拿窗口名空不空猜（名字快照会空、绑定不会）。
            rows = conn.execute(
                """
                SELECT c.chat_id, c.name, c.type, c.notes, c.updated_at,
                       c.contact_id, k.name
                FROM chats c
                LEFT JOIN contacts k ON k.id = c.contact_id
                ORDER BY c.updated_at DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [{"chat_id": r[0], "name": r[1] or "", "type": r[2] or "", "notes": r[3] or "",
                     "updated_at": r[4] or "", "contact_id": r[5] or "",
                     "contact_name": r[6] or "",
                     "platform": chat_platform(r[0])} for r in rows]
        finally:
            conn.close()
    except sqlite3.Error:
        return []


# ── 群消息响应策略（2026-11-06 zhp：维护在联系人窗口档案，每 agent 对每群一份）──
# all=全部查看（每条都自动触发，窗口=emit 防抖合批）；mentioned=被艾特查看
# （默认）；none=不查看（在群里但不被消息唤醒）。空串按 mentioned 处理。

GROUP_POLICY_VALUES = ("all", "mentioned", "none")
GROUP_POLICY_DEFAULT = "mentioned"


def get_chat_policy(chat_id: str) -> str:
    """读窗口的群响应策略（当前实例上下文的 chats.group_policy）。"""
    try:
        conn = sqlite3.connect(str(_state_db_path()))
        try:
            row = conn.execute(
                "SELECT group_policy FROM chats WHERE chat_id=?", (chat_id,)
            ).fetchone()
            return (row[0] or "").strip() if row else ""
        finally:
            conn.close()
    except sqlite3.Error:
        return ""


def set_chat_policy(chat_id: str, policy: str) -> bool:
    """写窗口的群响应策略。窗口不存在时创建一行（name 留空，落账时补）。
    Returns True=已写入。"""
    p = (policy or "").strip().lower()
    if p not in GROUP_POLICY_VALUES:
        raise ValueError(f"非法策略: {policy}（可选 {', '.join(GROUP_POLICY_VALUES)}）")
    ensure_schema()
    conn = sqlite3.connect(str(_state_db_path()))
    try:
        conn.execute(
            """
            INSERT INTO chats (chat_id, name, type, notes, updated_at, group_policy)
            VALUES (?, '', 'group', '', ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET group_policy=excluded.group_policy
            """,
            (chat_id, _now_iso(), p),
        )
        conn.commit()
        return True
    finally:
        conn.close()


def get_or_create_stub(platform: str, platform_id: str, *, kind: str = "human",
                       display_name: str = "") -> dict | None:
    """Lookup (platform, platform_id) → contact；未命中则原子创建一个 stub。

    用于入站消息时自动注册未知 sender。并发安全：transaction + UNIQUE PK。
    返回 None 当 platform/platform_id 为空。

    kind: 新建联系人时的种类（human/bot/system）。已有记录时，若旧 kind 是
    默认 'human' 且本次传入 bot/system，则升级 kind——飞书 event.sender_type
    是比"第一次见到时 name 为空"更可靠的"这是机器人"判据。

    display_name: 新建时写入平台显示名（2026-12-01：此前群发言人全建成无名档，
    社关块冒 (待识别)、@名字转不动 @ 标签）。只在新建时生效，已有档的名字不动。
    """
    if not platform or not platform_id:
        return None
    ensure_schema()
    conn = sqlite3.connect(str(_state_db_path()))
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT contact_id FROM contact_ids WHERE platform = ? AND platform_id = ?",
            (platform, platform_id),
        ).fetchone()
        if row:
            contact_row = conn.execute(
                "SELECT id, name, notes, about, kind, blocked, block_reason, updated_at FROM contacts WHERE id = ?",
                (row[0],),
            ).fetchone()
            # 升级 kind：旧 human → bot/system。已为 bot/system 不降级回 human。
            if contact_row and kind in ("bot", "system") and (contact_row[3] or "human") == "human":
                conn.execute(
                    "UPDATE contacts SET kind = ?, updated_at = ? WHERE id = ?",
                    (kind, _now_iso(), contact_row[0]),
                )
                logger.info(
                    "Upgraded contact %s kind human→%s for %s:%s",
                    contact_row[0][:8], kind, platform, platform_id[:16],
                )
            conn.commit()
            if contact_row:
                # row factory 默认是 tuple；手工转 dict
                d = {
                    "id": contact_row[0],
                    "name": contact_row[1] or "",
                    "notes": contact_row[2] or "",
                    "kind": contact_row[3] or "human",
                    "blocked": bool(contact_row[4]),
                    "block_reason": contact_row[5] or "",
                    "updated_at": contact_row[6] or "",
                }
                return d
            return None
        # 不存在 → 建 stub（notes 留空：机器文案不进库——'auto-registered stub'
        # 曾被 social_context 原样注入给模型；名字/备注该由人补）
        _kind = (kind or "human").strip().lower() or "human"
        if _kind not in ("human", "agent", "bot", "system"):
            _kind = "human"
        cid = str(uuid.uuid4())
        _dname = (display_name or "").strip()
        conn.execute(
            "INSERT INTO contacts (id, name, notes, kind, updated_at) "
            "VALUES (?, ?, '', ?, ?)",
            (cid, _dname, _kind, _now_iso()),
        )
        conn.execute(
            "INSERT INTO contact_ids (contact_id, platform, platform_id) VALUES (?, ?, ?)",
            (cid, platform, platform_id),
        )
        conn.commit()
        logger.info("Created stub contact %s (kind=%s) for %s:%s",
                    cid[:8], _kind, platform, platform_id[:16])
        return {
            "id": cid,
            "name": "",
            "notes": "",
            "kind": _kind,
            "blocked": False,
            "block_reason": "",
            "platform_ids": [{"platform": platform, "platform_id": platform_id}],
        }
    except sqlite3.Error as exc:
        conn.rollback()
        logger.warning("get_or_create_stub failed: %s", exc)
        return None
    finally:
        conn.close()


def _lookup_contact(platform: str, platform_id: str) -> dict | None:
    """通过 (platform, platform_id) 找 contact。返回完整 contact 行（含 blocked）。"""
    if not platform or not platform_id or not _state_db_path().exists():
        return None
    try:
        conn = sqlite3.connect(str(_state_db_path()))
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT c.id, c.name, c.notes, c.about, c.kind, c.blocked, c.block_reason, c.updated_at "
                "FROM contacts c JOIN contact_ids i ON c.id = i.contact_id "
                "WHERE i.platform = ? AND i.platform_id = ?",
                (platform, platform_id),
            ).fetchone()
            return _row_to_contact(row) if row else None
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def lookup_name(platform: str, platform_id: str) -> str:
    """legacy: 旧接口只返回 name。新 callers 应用 lookup_contact 拿完整记录。"""
    c = _lookup_contact(platform, platform_id)
    return (c.get("name") if c else "") or ""


def lookup_kind(platform: str, platform_id: str) -> str:
    """Lookup (platform, platform_id) → contact.kind ('human'/'bot'/'system')。

    未命中返回 'human'（保守:未知发送者当真人）。用于发送侧判断"@ 到的
    这个人是不是机器人"——若是机器人(peer sibling 或第三方 bot)，飞书已会
    送达它，本侧不再重复广播。
    """
    c = _lookup_contact(platform, platform_id)
    return (c.get("kind") if c else "") or "human"


def any_id_is_bot(platform: str, platform_ids: list[str]) -> bool:
    """platform_ids 中有任一对应 kind=='bot' 的联系人则返回 True。

    批量查询版，避免发送侧对每个 @ 开一次 DB。
    """
    if not platform_ids:
        return False
    for pid in platform_ids:
        if lookup_kind(platform, pid) == "bot":
            return True
    return False


def lookup_many(platform: str, platform_ids: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    if not platform_ids:
        return out
    for pid in platform_ids:
        c = _lookup_contact(platform, pid)
        if c and c.get("name"):
            out[pid] = c["name"]
    return out


def is_blocked(platform: str, platform_id: str) -> bool:
    """检查 (platform, platform_id) 是否对应一个被拉黑的 contact。"""
    c = _lookup_contact(platform, platform_id)
    return bool(c and c.get("blocked"))

