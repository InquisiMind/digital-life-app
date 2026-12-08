"""对话历史关键词检索（2026-11-11 zhp"翻了对话记录没找到"）：

此前 sense_conversation 只能翻最近（limit/offset），找旧沟通无从下手。
read_conversation 增加 query（LIKE 子串）+ days（时间圈范围）。
2026-12-08 账本归一：存储=messages.db，桩走 _INSTANCE_DATA_PATH_OVERRIDE。
"""
import datetime as _dt

import pytest

from domain.lifecycle import clock
from domain.lifecycle.conversation_log import log_conversation, read_conversation


@pytest.fixture
def temp_db(tmp_path, monkeypatch):
    # 账本归一后存储在 messages.db：走 domain.messages 的测试钩子重定向
    # 实例 data 目录（写进真实实例库的事故防线，2026-11-11 教训沿用）
    import domain.messages as dm

    monkeypatch.setattr(dm, "_INSTANCE_DATA_PATH_OVERRIDE", tmp_path)
    yield tmp_path


def _seed():
    kw = dict(platform="voice", conversation_id="customer:zhp_voice", chat_type="dm")
    log_conversation(**kw, direction="in", text="上周聊过 iPhone 17 的价格调研", sender_name="李明")
    log_conversation(**kw, direction="out", text="好的，我去查两个手机的差异", sender_name="小满")
    log_conversation(**kw, direction="in", text="今天晚饭吃什么", sender_name="李明")


def test_query_keyword_finds_old_talk(temp_db):
    _seed()
    hits = read_conversation(query="iPhone")
    assert len(hits) == 1
    assert "iPhone 17" in hits[0]["text"]
    assert hits[0]["created_at"]   # 检索结果必须带时刻


def test_query_no_match_empty(temp_db):
    _seed()
    assert read_conversation(query="不存在的词") == []


def test_query_scopes_across_conversations(temp_db):
    log_conversation(platform="feishu", conversation_id="oc_a", chat_type="dm",
                     direction="in", text="聊过调研计划", sender_name="李明")
    log_conversation(platform="voice", conversation_id="customer:b", chat_type="dm",
                     direction="in", text="调研的结论给你", sender_name="小满")
    hits = read_conversation(query="调研")
    assert {h["conversation_id"] for h in hits} == {"oc_a", "customer:b"}   # 跨对话检索


def test_days_window_bounds_results(temp_db, monkeypatch):
    _seed()
    # 冻结时钟到 40 天前写入一条旧记录（写完立即恢复真时钟）——账本时间戳
    # 走 clock.now_dt（messages._now_iso 内部），patch 点不变
    real_now_dt = clock.now_dt
    past = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=40)
    monkeypatch.setattr("domain.lifecycle.clock.now_dt", lambda: past)
    log_conversation(platform="voice", conversation_id="customer:zhp_voice",
                     chat_type="dm", direction="in",
                     text="一个月前聊过旧手机的调研", sender_name="李明")
    monkeypatch.setattr("domain.lifecycle.clock.now_dt", real_now_dt)
    # days=30：40 天前的记录在窗外，近期记录在窗内
    hits = read_conversation(query="调研", days=30)
    assert hits and all("旧手机" not in h["text"] for h in hits)
    assert any("调研" in h["text"] for h in hits)
    # days=45：旧记录回到窗内
    assert any("旧手机" in h["text"] for h in read_conversation(query="调研", days=45))
