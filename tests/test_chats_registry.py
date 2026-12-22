"""窗口档案（chats 表）与 ID 语义测试。

产品模型（2026-08-26 联系人机制重构）：
  OC = 窗口 ID（群/私聊一律平等）；dm|group 是 type 字段（只写真值，不猜前缀）
  OU = 用户 ID
  名称三层：事件自带 → 本地缓存（contacts/chats）→ 飞书 API 兜底
"""
from __future__ import annotations

import pytest

from domain.contacts import (
    upsert_chat,
    lookup_chat,
    search_chats,
    list_chats,
)


@pytest.fixture
def temp_db(tmp_path, monkeypatch):
    """chats 表测试指向 tmp（避开真实实例库）。"""
    monkeypatch.setattr(
        "infrastructure.config.get_runtime_state_db_path",
        lambda: tmp_path / "state.db",
    )
    yield tmp_path


def test_upsert_and_lookup_roundtrip(temp_db):
    upsert_chat("oc_test_group", "三人协作群", "group")
    ch = lookup_chat("oc_test_group")
    assert ch == {"chat_id": "oc_test_group", "name": "三人协作群", "type": "group", "notes": ""}


def test_upsert_dm_window(temp_db):
    """私聊窗口与群窗口一律平等建档。"""
    upsert_chat("oc_dm_window", "李明", "dm")
    ch = lookup_chat("oc_dm_window")
    assert ch["type"] == "dm" and ch["name"] == "李明"


def test_type_only_accepts_truth_values(temp_db):
    """非法 type（如从前缀猜的）被拒：留空中性，绝不猜。"""
    upsert_chat("oc_x", "n", "p2p")  # 非法值 → 空
    assert lookup_chat("oc_x")["type"] == ""


def test_upsert_empty_values_do_not_overwrite(temp_db):
    """空 name/type 不覆盖已有（增量信息只增不减）。"""
    upsert_chat("oc_y", "旧名", "group")
    upsert_chat("oc_y", "", "")  # 后续消息没带信息
    ch = lookup_chat("oc_y")
    assert ch["name"] == "旧名" and ch["type"] == "group"


def test_search_chats_by_name(temp_db):
    upsert_chat("oc_a", "三人协作群", "group")
    upsert_chat("oc_b", "项目群", "group")
    hits = search_chats("协作")
    assert len(hits) == 1 and hits[0]["chat_id"] == "oc_a"


def test_list_chats(temp_db):
    upsert_chat("oc_a", "a", "group")
    upsert_chat("oc_b", "b", "dm")
    assert len(list_chats()) == 2


def test_lookup_unknown_returns_none(temp_db):
    """无档案 → None（中性显示，不猜类型）。"""
    assert lookup_chat("oc_never_seen") is None


def test_dm_window_is_not_group_by_prefix(temp_db):
    """核心回归：私聊窗口 oc_ 开头，type=dm——前缀推断时代它会被标 group。"""
    upsert_chat("oc_55fbac_priv", "", "dm")
    assert lookup_chat("oc_55fbac_priv")["type"] == "dm"


def test_update_chat_notes(temp_db):
    """窗口备注可更新（群聊语境由人维护，模型可见）。"""
    from domain.contacts import update_chat_notes
    upsert_chat("oc_grp", "群", "group")
    assert update_chat_notes("oc_grp", "开发讨论群") is True
    assert lookup_chat("oc_grp")["notes"] == "开发讨论群"
    assert update_chat_notes("oc_none", "x") is False  # 不存在的窗口


# ── contact_id 外键（2026-11-09 zhp 拍板：窗口↔人不靠名字快照）──────────

def test_upsert_chat_binds_contact_and_list_carries_it(temp_db):
    """dm 窗口落账带 contact_id → list_chats 带出绑定与联系人名。"""
    from domain.contacts import get_or_create_stub, update_contact
    stub = get_or_create_stub("wechat", "o9cq_demo@im.wechat", kind="human")
    update_contact(stub["id"], name="李明")
    upsert_chat("o9cq_demo@im.wechat", name="", chat_type="dm",
                contact_id=stub["id"])
    row = next(c for c in list_chats() if c["chat_id"] == "o9cq_demo@im.wechat")
    assert row["contact_id"] == stub["id"]
    assert row["contact_name"] == "李明"


def test_empty_contact_id_does_not_overwrite(temp_db):
    """空 contact_id 不覆盖已有绑定（与 name 同语义：增量只增不减）。"""
    from domain.contacts import get_or_create_stub
    stub = get_or_create_stub("voice", "zhp", kind="human")
    upsert_chat("customer:zhp_voice", name="李明", chat_type="dm",
                contact_id=stub["id"])
    upsert_chat("customer:zhp_voice", name="", chat_type="dm")   # 无绑落账
    row = next(c for c in list_chats() if c["chat_id"] == "customer:zhp_voice")
    assert row["contact_id"] == stub["id"]


def test_migration_backfills_wechat_chat_by_same_key(temp_db):
    """旧库迁移回填（真实升级路径）：手工造旧 schema 库（chats 无 contact_id
    列 + 身份表已有同键绑定）→ ensure_schema 补列并回填 dm 同键窗口。"""
    import sqlite3
    db = temp_db / "state.db"
    ct_id = "ct-backfill-demo"
    conn = sqlite3.connect(str(db))
    # 旧 schema：chats 无 contact_id 列
    conn.execute(
        """CREATE TABLE chats (
            chat_id TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '',
            type TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '',
            updated_at TEXT DEFAULT '')""")
    conn.execute(
        """CREATE TABLE contact_ids (
            contact_id TEXT NOT NULL, platform TEXT NOT NULL,
            platform_id TEXT NOT NULL,
            PRIMARY KEY (contact_id, platform, platform_id))""")
    conn.execute("INSERT INTO contact_ids VALUES (?,?,?)",
                 (ct_id, "wechat", "o9cq_old@im.wechat"))
    conn.execute(
        "INSERT INTO chats (chat_id, name, type, updated_at) VALUES (?,?,?,?)",
        ("o9cq_old@im.wechat", "", "dm", "2026-11-09T20:00:00+08:00"))
    conn.commit(); conn.close()
    # 任意窗口写操作内部 ensure_schema → 触发 ALTER + 一次性回填
    upsert_chat("o9cq_old@im.wechat", name="", chat_type="dm")
    row = next(c for c in list_chats() if c["chat_id"] == "o9cq_old@im.wechat")
    assert row["contact_id"] == ct_id


def test_migration_backfills_voice_window_by_convention(temp_db):
    """语音窗口回填：chat_id=customer:{X}_voice ↔ 身份 voice|{X} 是账本约定
    （voice_channel_chat_id），确定性映射随迁移补绑，不等下次落账。"""
    import sqlite3
    db = temp_db / "state.db"
    ct_id = "ct-voice-demo"
    conn = sqlite3.connect(str(db))
    conn.execute(
        """CREATE TABLE chats (
            chat_id TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '',
            type TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '',
            updated_at TEXT DEFAULT '')""")
    conn.execute(
        """CREATE TABLE contact_ids (
            contact_id TEXT NOT NULL, platform TEXT NOT NULL,
            platform_id TEXT NOT NULL,
            PRIMARY KEY (contact_id, platform, platform_id))""")
    conn.execute("INSERT INTO contact_ids VALUES (?,?,?)", (ct_id, "voice", "zhp"))
    conn.execute(
        "INSERT INTO chats (chat_id, name, type, updated_at) VALUES (?,?,?,?)",
        ("customer:zhp_voice", "未知说话人", "dm", "2026-11-09T21:00:00+08:00"))
    conn.commit(); conn.close()
    upsert_chat("customer:zhp_voice", name="", chat_type="dm")   # 触发迁移
    row = next(c for c in list_chats() if c["chat_id"] == "customer:zhp_voice")
    assert row["contact_id"] == ct_id


# ── 占位名机制（2026-11-09 zhp：机制而非一次性修复）──────────────────────

def test_register_voice_contact_refreshes_placeholder_name(temp_db, monkeypatch):
    """占位不是名字：档案现名"未知说话人"时，声纹判定名要能刷掉它。"""
    from domain.contacts import get_contact, get_or_create_stub
    from domain.lifecycle.voice_channel import _register_voice_contact

    class _NoProfile:
        def get_user_profile(self):
            return None

    monkeypatch.setattr(
        "infrastructure.perception.speaker_registry.get_speaker_registry",
        lambda iid: _NoProfile())
    get_or_create_stub("voice", "zhp", kind="human")
    stub = get_or_create_stub("voice", "zhp", kind="human")
    from domain.contacts import update_contact
    update_contact(stub["id"], name="未知说话人")   # 历史占位名（小满实锤）
    _register_voice_contact("iid-x", "zhp", "李明", "")
    assert get_contact(stub["id"])["name"] == "李明"


def test_register_voice_contact_rejects_sender_id_as_name(temp_db, monkeypatch):
    """ID 不是名字（zero 实锤）：sender_name 传了 sender_id 本身 → 不命名。"""
    from domain.contacts import get_contact, get_or_create_stub
    from domain.lifecycle.voice_channel import _register_voice_contact

    class _NoProfile:
        def get_user_profile(self):
            return None

    monkeypatch.setattr(
        "infrastructure.perception.speaker_registry.get_speaker_registry",
        lambda iid: _NoProfile())
    stub = get_or_create_stub("voice", "zhp", kind="human")
    _register_voice_contact("iid-x", "zhp", "", "zhp")   # 主界面入口传 ID 当名
    assert (get_contact(stub["id"])["name"] or "") == ""


def test_merge_moves_window_foreign_keys(temp_db):
    """合并迁移窗口外键：指向 source 的 chats 改指 target，不留悬空绑定。"""
    from domain.contacts import (
        get_or_create_stub, list_chats, merge_contacts, upsert_chat,
    )
    src = get_or_create_stub("voice", "zhp", kind="human")
    tgt = get_or_create_stub("feishu", "ou_demo", kind="human")
    upsert_chat("customer:zhp_voice", name="x", chat_type="dm",
                contact_id=src["id"])
    assert merge_contacts(src["id"], tgt["id"]) is True
    row = next(c for c in list_chats() if c["chat_id"] == "customer:zhp_voice")
    assert row["contact_id"] == tgt["id"]


# ── 群窗口不绑人（2026-12-22 zhp：内部群绑着 agent 联系人，显示名联系人
#    优先，群名被顶成「小力」成了「一个人的群聊」）────────────────────────

def test_group_window_never_binds_contact(temp_db):
    """写入守卫：群窗口落账带 contact_id 也不落库（成员多人，人不绑群）。"""
    from domain.contacts import get_or_create_stub, list_chats
    stub = get_or_create_stub("voice", "zhp", kind="human")
    upsert_chat("app:group:demo", name="内部群", chat_type="group",
                contact_id=stub["id"])
    row = next(c for c in list_chats() if c["chat_id"] == "app:group:demo")
    assert row["contact_id"] == "" and row["contact_name"] == ""
    assert row["name"] == "内部群"


def test_existing_group_binding_gets_cleaned(temp_db, monkeypatch):
    """存量清洗：历史数据里已绑人的群行，下次启动（ensure_schema）清空。"""
    import sqlite3

    from domain.contacts import ensure_schema, list_chats, store
    from infrastructure.config import get_runtime_state_db_path
    ensure_schema()  # 先建表，绕过写入守卫直接塞一条历史坏数据
    conn = sqlite3.connect(str(get_runtime_state_db_path()))
    try:
        conn.execute(
            "INSERT INTO chats (chat_id, name, type, updated_at, contact_id) "
            "VALUES ('app:group:bad', '内部群', 'group', '2026-01-01', 'stale-id')"
        )
        conn.commit()
    finally:
        conn.close()
    # ensure_schema 有进程级缓存，重置模拟「引擎重启后首跑」——清洗发生在下次启动
    monkeypatch.setattr(store, "_SCHEMA_READY", set())
    ensure_schema()
    row = next(c for c in list_chats() if c["chat_id"] == "app:group:bad")
    assert row["contact_id"] == "" and row["contact_name"] == ""


# ── 出厂配套：首建实例自动配马仔+内部群（2026-11-09 zhp 拍板）─────────────

def test_provision_first_minion_full_set(tmp_path, monkeypatch):
    """provision 产出四件套（app.yaml/订阅闸/secrets/persona）+建内部群+主人
    persona 追加派活段；二次调用幂等（同名群不重建）。"""
    from infrastructure.bootstrap.instance import provision_first_minion

    root = tmp_path / "root"
    (root / "data").mkdir(parents=True)
    owner = "aaaa1111-0000-0000-0000-000000000000"
    odir = root / "apps" / owner
    (odir / "config").mkdir(parents=True)
    (odir / "persona").mkdir(parents=True)
    (odir / "config" / "app.yaml").write_text("display_name: 小满\n", encoding="utf-8")
    (odir / "config" / "secrets.env").write_text("LLM_API_KEY=sk-test\n", encoding="utf-8")
    (odir / "persona" / "LIFE_PERSONA.md").write_text("## 开口\n", encoding="utf-8")
    # 注册表指向 tmp：get_project_root 决定 groups.json 与实例发现
    monkeypatch.setattr("infrastructure.config.get_project_root", lambda: root)
    # instance_dir 也走 project_root 解析——注入 DIGITAL_LIFE_ROOT 等价物
    monkeypatch.setenv("DIGITAL_LIFE_ROOT", str(root))

    r = provision_first_minion(owner, "小满",
                               {"provider": "custom:deepseek-official",
                                "name": "deepseek-chat"}, "sk-test")
    assert r and r["group_gid"]
    mid = r["minion_iid"]
    app = (root / "apps" / mid / "config" / "app.yaml").read_text(encoding="utf-8")
    # 马仔 model=主实例快照（含引用——同源引用系统档案，主人换家马仔跟随）
    assert "display_name: 小力" in app and "provider: custom:deepseek-official" in app
    subs = (root / "apps" / mid / "config" / "event_subscriptions.yaml").read_text(encoding="utf-8")
    assert "message" in subs and "group_message" in subs
    assert "LLM_API_KEY=sk-test" in (root / "apps" / mid / "config" / "secrets.env").read_text(encoding="utf-8")
    owner_persona = (odir / "persona" / "LIFE_PERSONA.md").read_text(encoding="utf-8")
    assert "内部群" in owner_persona and "小力" in owner_persona
    # 幂等：再跑一次群数不变
    from domain.app_groups import list_groups
    n = len(list_groups())
    provision_first_minion(owner, "小满", {}, "")
    assert len(list_groups()) == n
