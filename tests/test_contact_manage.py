"""contact_manage 工具测试（合并改绑 / 名字解析 / 通道备注 / 拉黑拒绝）。

merge 走既有 merge_contacts(source, target) bool 契约（console 同款）。
"""

from __future__ import annotations

import interfaces.tools.contact_tools as ct
from interfaces.tools.contact_tools import _handle_contact_manage


class _FakeRegistry:
    def __init__(self):
        self.entries = {}

    def register(self, *, name, toolset, schema, handler, **meta):
        self.entries[name] = {"toolset": toolset, "schema": schema, "handler": handler}


def test_register_binds_senses_toolset():
    r = _FakeRegistry()
    ct.register(r)
    assert r.entries["contact_manage"]["toolset"] == "senses"
    assert r.entries["contact_manage"]["schema"]["name"] == "contact_manage"


def _patch_contacts(monkeypatch, contacts, calls):
    """calls = list 收集调用；contacts 为可辨析的假档案。"""
    import domain.contacts as cp

    def _find(q):
        hits = [c for c in contacts if c["id"] == q or c["name"] == q]
        if len(hits) == 1:
            return hits[0]
        subs = [c for c in contacts if q and q in c["name"]]
        return subs[0] if len(subs) == 1 else None

    monkeypatch.setattr(cp, "resolve_contact", lambda q: _find(q))
    monkeypatch.setattr(cp, "get_contact", lambda cid: next((c for c in contacts if c["id"] == cid), None))
    monkeypatch.setattr(cp, "merge_contacts",
                        lambda source, target: calls.append(("merge", source, target)) or True)
    monkeypatch.setattr(cp, "update_contact",
                        lambda cid, **kw: calls.append(("update", cid, kw)) or {"id": cid})
    monkeypatch.setattr(cp, "set_channel_note",
                        lambda cid, pf, pid, note: calls.append(("chnote", cid, pf, pid, note)) or True)


def _person(cid="aaaa1111", name="小明"):
    return {"id": cid, "name": name, "kind": "human", "blocked": False,
            "notes": "", "platform_ids": [{"platform": "feishu", "platform_id": "ou_a", "notes": ""}]}


def test_merge_maps_primary_keep_duplicate_drop(monkeypatch):
    calls = []
    _patch_contacts(monkeypatch, [_person("aaaa1111", "小明"), _person("bbbb2222", "张小明")], calls)
    out = _handle_contact_manage({"action": "merge", "contact": "小明", "duplicate": "张小明"})
    assert '"ok": true' in out.replace("True", "true").lower()
    # source=重复档（被并掉），target=主档（保留）
    assert calls[0] == ("merge", "bbbb2222", "aaaa1111")


def test_merge_blocked_refused(monkeypatch):
    import domain.contacts as cp
    calls = []
    _patch_contacts(monkeypatch, [], calls)
    blocked = _person("dup1", "甲")
    blocked["blocked"] = True
    monkeypatch.setattr(cp, "resolve_contact",
                        lambda q: _person("p1", "主档") if q == "主档" else blocked)
    out = _handle_contact_manage({"action": "merge", "contact": "主档", "duplicate": "甲"})
    assert "拉黑" in out
    assert calls == []


def test_rename_and_note(monkeypatch):
    calls = []
    _patch_contacts(monkeypatch, [_person()], calls)
    _handle_contact_manage({"action": "rename", "contact": "小明", "name": "小明（主人）"})
    _handle_contact_manage({"action": "note", "contact": "小明", "note": "主人"})
    assert ("update", "aaaa1111", {"name": "小明（主人）"}) in calls
    assert ("update", "aaaa1111", {"notes": "主人"}) in calls


def test_channel_note_single_channel(monkeypatch):
    calls = []
    _patch_contacts(monkeypatch, [_person()], calls)
    out = _handle_contact_manage({"action": "channel_note", "contact": "小明",
                                  "platform": "feishu", "note": "工作号"})
    assert '"ok": true' in out.replace("True", "true").lower()
    assert calls[0][:4] == ("chnote", "aaaa1111", "feishu", "ou_a") and calls[0][4] == "工作号"


def test_ambiguous_channel_requires_platform_id(monkeypatch):
    import domain.contacts as cp
    calls = []
    c = _person()
    c["platform_ids"].append({"platform": "feishu", "platform_id": "ou_b", "notes": ""})
    _patch_contacts(monkeypatch, [c], calls)
    out = _handle_contact_manage({"action": "channel_note", "contact": "小明",
                                  "platform": "feishu", "note": "x"})
    assert "platform_id" in out and calls == []


def test_unknown_contact_and_action(monkeypatch):
    import domain.contacts as cp
    calls = []
    _patch_contacts(monkeypatch, [], calls)
    out = _handle_contact_manage({"action": "merge", "contact": "不存在", "duplicate": "x"})
    assert "找不到联系人" in out
    out2 = _handle_contact_manage({"action": "bad", "contact": "x"})
    assert "action" in out2
    assert calls == []
