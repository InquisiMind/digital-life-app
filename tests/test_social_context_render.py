"""social_context 通道化渲染测试（2026-12-01 v3：人→私聊通道 / 社群→成员名册）。"""

from __future__ import annotations

import domain.social_context as sc
from domain.social_context import render_social_context

OWNER_ID = "11111111-1111-4111-8111-111111111111"
PEER_ID = "22222222-2222-4222-8222-222222222222"


def _patch(monkeypatch, contacts, chats, activity, members=None):
    import domain.contacts as contacts_pkg
    import domain.messages as messages_pkg

    monkeypatch.setattr(contacts_pkg, "list_contacts", lambda *a, **k: contacts)
    monkeypatch.setattr(contacts_pkg, "list_chats", lambda *a, **k: chats)
    monkeypatch.setattr(messages_pkg, "activity_by_chat", lambda *a, **k: activity)
    monkeypatch.setattr(messages_pkg, "chat_members", lambda chat_id, **k: (members or {}).get(chat_id, []))


def _owner():
    return {
        "id": OWNER_ID, "name": "小明", "kind": "human", "notes": "auto-registered stub",
        "platform_ids": [
            {"platform": "feishu", "platform_id": "ou_test11111111111111111111111111", "notes": ""},
            {"platform": "feishu", "platform_id": "ou_test22222222222222222222222222", "notes": "小号"},
            {"platform": "voice", "platform_id": "owner", "notes": ""},
            {"platform": "wechat", "platform_id": "o_test_wechat0000000000000@im.wechat", "notes": ""},
        ],
    }


def _chats():
    return [
        {"chat_id": "customer:owner_voice", "name": "小明", "type": "dm",
         "contact_id": OWNER_ID, "notes": "", "updated_at": "2026-12-01T18:36"},
        {"chat_id": "app:group:aaaabbbbcccc", "name": "内部群", "type": "group",
         "contact_id": PEER_ID, "notes": "", "updated_at": "2026-12-01T09:33"},
        {"chat_id": "oc_test000000000000000000000000001", "name": "小明", "type": "dm",
         "contact_id": OWNER_ID, "notes": "", "updated_at": "2026-11-20T10:00"},
        {"chat_id": "subagent:svc-test0000aa", "name": "比亚迪股价速查", "type": "dm",
         "contact_id": "", "notes": "", "updated_at": "2026-11-09T22:23"},
    ]


def _activity():
    return {
        "customer:owner_voice": {"count": 2381, "last_ts": "2026-12-01T18:36:18"},
        "app:group:aaaabbbbcccc": {"count": 65, "last_ts": "2026-12-01T09:33:26"},
        "subagent:svc-test0000aa": {"count": 1, "last_ts": "2026-11-09T22:23:30"},
    }


def test_person_channels_dm_addresses(monkeypatch):
    _patch(monkeypatch, [_owner()], _chats(), _activity())
    out = render_social_context("inst")
    # 飞书/微信私聊地址 = contact_ids 直出；语音=活窗地址+声纹身份括注
    assert "- 飞书私聊 feishu:dm:ou_test11111111111111111111111111" in out
    assert "- 飞书私聊 feishu:dm:ou_test22222222222222222222222222（备注：小号）" in out
    assert "- 微信私聊 wechat:o_test_wechat0000000000000@im.wechat" in out
    assert "- 数字生命私聊 customer:owner_voice（声纹身份 voice:owner）" in out


def test_stub_note_filtered_real_note_kept(monkeypatch):
    c = _owner()
    _patch(monkeypatch, [c], _chats(), _activity())
    out = render_social_context("inst")
    assert "auto-registered stub" not in out
    c["notes"] = "主人"
    out2 = render_social_context("inst")
    assert "备注：主人" in out2


def test_zero_traffic_windows_not_listed(monkeypatch):
    _patch(monkeypatch, [_owner()], _chats(), _activity())
    out = render_social_context("inst")
    # 死飞书窗/未命名微信窗不出现（私聊地址走 contact_ids，不走窗）
    assert "oc_test000000000000000000000000001" not in out
    assert "(未命名)" not in out


def test_subagent_window_excluded(monkeypatch):
    _patch(monkeypatch, [_owner()], _chats(), _activity())
    out = render_social_context("inst")
    assert "subagent:svc-test0000aa" not in out
    assert "比亚迪" not in out


def test_group_with_member_roster(monkeypatch):
    members = {
        "app:group:aaaabbbbcccc": [
            {"platform_sender": "owner", "sender_name": "", "count": 5, "last_ts": "x"},
            {"platform_sender": "33333333-3333-4333-8333-333333333333", "sender_name": "", "count": 3, "last_ts": "x"},
        ]
    }
    xiaoli = {"id": PEER_ID, "name": "小力", "kind": "agent", "notes": "",
              "platform_ids": [{"platform": "voice", "platform_id": "33333333-3333-4333-8333-333333333333", "notes": ""}]}
    _patch(monkeypatch, [_owner(), xiaoli], _chats(), _activity(), members)
    out = render_social_context("inst")
    assert "内部群 app:group:aaaabbbbcccc" in out
    assert "成员：小明、小力" in out  # 身份反查成名字


def test_instance_voice_channel_address(monkeypatch):
    xiaoli = {"id": PEER_ID, "name": "小力", "kind": "agent", "notes": "我的助手",
              "platform_ids": [{"platform": "voice", "platform_id": "33333333-3333-4333-8333-333333333333", "notes": ""}]}
    _patch(monkeypatch, [xiaoli], _chats(), _activity())
    out = render_social_context("inst")
    assert "- 数字生命私聊 voice:33333333-3333-4333-8333-333333333333" in out


def test_group_speaker_not_friend_but_in_roster(monkeypatch):
    """1202 模拟实证的行为契约：群发言人（有显示名、无备注无私聊）不占朋友位，
    只在社群名册显示名字。"""
    zhang = {"id": "id-zhang", "name": "张三", "kind": "human", "notes": "",
             "platform_ids": [{"platform": "feishu", "platform_id": "ou_zhangsan", "notes": ""}]}
    members = {"oc_sim_newgroup": [
        {"platform_sender": "ou_zhangsan", "sender_name": "张三", "count": 1, "last_ts": "x"},
    ]}
    chats = [{"chat_id": "oc_sim_newgroup", "name": "产品讨论群", "type": "group",
              "contact_id": "", "notes": "", "updated_at": "2026-12-02T10:00"}]
    activity = {"oc_sim_newgroup": {"count": 2, "last_ts": "2026-12-02T10:01"}}
    _patch(monkeypatch, [zhang], chats, activity, members)
    out = render_social_context("inst")
    assert "· 张三" not in out.split("社群：")[0]  # 朋友段没有张三
    assert "成员：张三" in out  # 名册有张三（真名）


def test_hint_points_to_contact_manage(monkeypatch):
    _patch(monkeypatch, [_owner()], _chats(), _activity())
    out = render_social_context("inst")
    assert "contact_manage" in out and "tool_more" in out


def test_empty_returns_empty(monkeypatch):
    _patch(monkeypatch, [], [], {})
    assert render_social_context("inst") == ""

def test_friend_without_channels_still_listed(monkeypatch):
    bare = {"id": "id-bare", "name": "林语", "kind": "human", "notes": "同事",
            "platform_ids": []}
    _patch(monkeypatch, [bare], [], {})
    out = render_social_context("inst")
    assert "· 林语" in out and "备注：同事" in out
    assert "还没记录到他的私聊通道" in out
