"""别人话的攒批（voice_batch，2026-12-21 zhp「避免形成多个事件，多句话能说在一起」）。

锁六件事：
  - 只攒 UNKNOWN（认不出 / 判不了兜底）；KNOWN/MIXED/GRAY 永远秒到
  - 秒到的顺手把积压冲出去（合成一条，先于这一句送出，顺序不乱）
  - 点名（named）的话从不攒（别人使唤她的通道保留）
  - 静默满 HOLD_GAP_S / 攒满 HOLD_MAX_S，定时器合成一条送出
  - 重入闸：合条投递期间队列一律直通（不然自己攒自己 / 死锁）
  - merge 可注入（投递口要剥后续条目的说话人前缀）
"""
from __future__ import annotations

import time

from infrastructure.perception import voice_batch as vb


def _q(**kw):
    got: list[dict] = []
    q = vb.BatchQueue(lambda m: got.append(m), **kw)
    return q, got


def test_unknown_is_held_known_flushes_and_passes_through():
    q, got = _q()
    assert q.offer(vb.UNKNOWN, named=False,
                   kwargs={"text": "旁人一句", "speaker_label": "其他说话人"}) is True
    assert got == [] and q.pending() == 1
    assert q.offer(vb.KNOWN, named=False, kwargs={"text": "我的"}) is False   # 秒到 + 冲水
    assert len(got) == 1 and got[0]["text"] == "旁人一句"                      # 合条 = 首条形参 + 合并文本
    assert got[0]["speaker_label"] == "其他说话人"
    assert q.pending() == 0


def test_mixed_gray_and_named_unknown_pass_through():
    q, got = _q()
    assert q.offer(vb.MIXED, named=False, kwargs={"text": "a"}) is False
    assert q.offer(vb.GRAY, named=False, kwargs={"text": "a"}) is False
    assert q.offer(vb.UNKNOWN, named=True, kwargs={"text": "小满帮个忙"}) is False
    assert got == [] and q.pending() == 0                                     # 谁都没攒


def test_classify_maps_the_four_classes():
    assert vb.classify(None) is None
    assert vb.classify({"who": ""}) is None                    # 判不了：调用方兜
    assert vb.classify({"who": "me", "score": 0.9}) == vb.KNOWN
    assert vb.classify({"who": "mixed"}) == vb.MIXED
    assert vb.classify({"who": "other", "score": 0.45}) == vb.GRAY
    assert vb.classify({"who": "other", "score": 0.2}) == vb.UNKNOWN
    assert vb.classify({"who": "other"}) == vb.UNKNOWN         # 没分 = 认不出


def test_timer_flushes_after_the_quiet_gap(monkeypatch):
    monkeypatch.setattr(vb, "HOLD_GAP_S", 0.2)
    monkeypatch.setattr(vb, "HOLD_MAX_S", 30.0)
    q, got = _q()
    assert q.offer(vb.UNKNOWN, named=False, kwargs={"text": "a"}) is True
    deadline = time.time() + 2
    while time.time() < deadline and not got:
        time.sleep(0.02)
    assert len(got) == 1 and got[0]["text"] == "a"


def test_max_hold_caps_a_long_chatter(monkeypatch):
    """连续说个不停（静默一直不到）：攒满 HOLD_MAX_S 照样先送，防会议里越滚越大。"""
    monkeypatch.setattr(vb, "HOLD_GAP_S", 30.0)                # 静默线抬高：quiet 永不触发
    monkeypatch.setattr(vb, "HOLD_MAX_S", 0.3)
    q, got = _q()
    assert q.offer(vb.UNKNOWN, named=False, kwargs={"text": "a"}) is True
    time.sleep(0.15)
    q.offer(vb.UNKNOWN, named=False, kwargs={"text": "b"})     # 中途又一句：定时器重排
    deadline = time.time() + 2
    while time.time() < deadline and not got:
        time.sleep(0.02)
    assert len(got) == 1 and "a" in got[0]["text"] and "b" in got[0]["text"]


def test_bypass_lets_the_merged_message_pass_the_queue():
    """合条投递会再走一遍队列口：闸挂着时一律直通（不然自己攒自己 / 死锁）。"""
    seen: list[object] = []

    def emit(m: dict) -> None:
        seen.append(q.bypassed())
        seen.append(q.offer(vb.UNKNOWN, named=False, kwargs={"text": "x"}))

    q = vb.BatchQueue(emit)
    assert q.offer(vb.UNKNOWN, named=False, kwargs={"text": "a"}) is True
    assert q.flush("quiet") is True
    assert seen[0] is True and seen[1] is False
    assert q.pending() == 0                                    # 直通的那条没被攒回去
    assert q.flush("quiet") is False                           # 没积压：再冲无事


def test_merge_is_injectable():
    q, got = _q(merge=lambda items: {"text": "合并:" + "|".join(
        str(i["text"]) for i in items)})
    q.offer(vb.UNKNOWN, named=False, kwargs={"text": "a"})
    q.offer(vb.KNOWN, named=False, kwargs={"text": "b"})
    assert len(got) == 1 and got[0]["text"] == "合并:a"
