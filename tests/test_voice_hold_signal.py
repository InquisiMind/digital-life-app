"""「听见了但没投」可观测：draft_state 带 hold（投递闸暂扣原因）。

病理（zhp 主诉「不知道声音是否收到、转写还是投递出了问题」）：短句闸
（<4字无定稿不成段）与不清楚道等待都静默发生——用户说了半句没下文时，
收音明细只显示「收音中 · 成句后进对话框」，说不出为什么没进。

口径：队列有待注入内容且投递闸判不投时，draft_state 带上闸的原文原因
（decide() 是纯谓词可安全预演；preview=True 不落判定日志）。壳侧映射成
大白话展示，不显示「已听懂」——闸没放行就没有听懂。
"""
from __future__ import annotations

import time
from unittest import mock

import pytest

from infrastructure.perception.config import PerceptionConfig
from infrastructure.perception.web_voice import WebVoiceSession


@pytest.fixture
def sess(tmp_path, monkeypatch):
    pushed: list = []
    monkeypatch.setattr("infrastructure.perception.web_voice.tts_marker_path",
                        lambda iid: tmp_path / f"tts_{iid}")
    cfg = PerceptionConfig()
    with mock.patch.object(WebVoiceSession, "start", return_value=True):
        s = WebVoiceSession("iid-hold", config=cfg, push_client=pushed.append)
    return s, pushed


class _BufStub:
    """转写队列最小桩：只暴露 decide/_push_draft_state 触碰的面。"""

    def __init__(self, pending: str = "", confirmed: bool = False):
        self._pending = pending
        self._confirmed = confirmed

    def pending_preview(self) -> str:
        return self._pending

    def pending_content(self) -> bool:
        return bool(self._pending.strip())

    def is_fully_confirmed(self) -> bool:
        return self._confirmed

    def has_confirmed(self) -> bool:
        return self._confirmed

    def live_delta(self) -> str:
        return "" if self._confirmed else self._pending


def _drafts(pushed):
    return [p for p in pushed if p.get("type") == "draft_state"]


def test_draft_state_carries_hold_when_queue_held(sess):
    """有待注入内容且闸判不投 → hold 带闸的原文原因。"""
    s, pushed = sess
    s._buf = _BufStub(pending="短")   # <4 字无定稿
    s._push_draft_state()
    drafts = _drafts(pushed)
    assert len(drafts) == 1
    assert drafts[0]["pending"].strip() == "短"
    assert drafts[0]["hold"], "队列被扣时必须带 hold 原因"


def test_draft_state_hold_empty_when_queue_empty(sess):
    """队列空 → 不给 hold（没东西可投谈不上扣）。"""
    s, pushed = sess
    s._buf = _BufStub(pending="")
    s._push_draft_state()
    drafts = _drafts(pushed)
    assert len(drafts) == 1
    assert drafts[0]["hold"] == ""


def test_decide_preview_does_not_log(sess, caplog):
    """预演（preview=True）不落判定日志，判定结果与正式调用一致。"""
    s, _ = sess
    s._buf = _BufStub(pending="短")
    s._retranscribe_until = time.time() + 10   # 禁手分支活跃窗
    import logging
    from infrastructure.perception.voice.gates import deliver

    with caplog.at_level(logging.INFO, logger="infrastructure.perception.voice.gates.deliver"):
        ok1, reason1 = deliver.decide(s, force=False, preview=True)
        n_after_preview = len(caplog.records)
        ok2, reason2 = deliver.decide(s, force=False)
        n_after_real = len(caplog.records)
    assert ok1 == ok2 and reason1 == reason2
    assert n_after_preview == 0, "预演不得写判定日志"
    assert n_after_real >= n_after_preview


def test_shell_draft_state_renders_hold():
    """壳侧契约：draft_state 分支收 hold，收音明细展示大白话暂扣原因。"""
    from pathlib import Path

    html = (Path(__file__).resolve().parents[1]
            / "interfaces/web/app-shell/index.html").read_text(encoding="utf-8")
    a = html.index('case "draft_state"')
    b = html.index('case "silent_enter"', a)
    case = html[a:b]
    assert "hold" in case, "draft_state 分支必须收 hold"
    det = html[html.index("function renderRecDetail"):
              html.index("function toggleRecDetail")]
    assert "hold" in det, "收音明细必须展示 hold"
    # 不虚构「已听懂」：闸没放行就没有听懂
    assert "已听懂" not in det
