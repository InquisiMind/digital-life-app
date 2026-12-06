"""多人区分临时聚类 + 标注归属语义（2026-11-11 zhp 拍板，测试功能默认关）。

- _vp_tmp_assign：余弦≥0.55 归并、池满封顶、同人连说不分叉
- annotate_utterance 归属语义：标签恒生效；吸锚/负样只在好质量；归属≠原
  误配自动记负样本
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from infrastructure.perception.web_voice import WebVoiceSession


def _session() -> WebVoiceSession:
    s = WebVoiceSession.__new__(WebVoiceSession)
    s.instance_id = "itest"
    s._vp_tmp = {}
    s._vp_tmp_n = 0
    s._vp_cluster = True
    s._utt_matched_id = ""
    return s


def _vec(seed: float) -> np.ndarray:
    """正交基向量（不同 seed 互相 cos≈0，同 seed 加噪≈1）——常数向量全同向是退化。"""
    i = int(seed) % 32
    v = np.zeros(32, dtype=np.float32)
    v[i] = 1.0
    return v


# ── 临时聚类 ──

def test_cluster_assign_new_then_merge():
    s = _session()
    a, b = _vec(1.0), _vec(2.0)          # 正交（cos≈0）→ 两个临时身份
    assert s._vp_tmp_assign(a) == "未知·甲"
    assert s._vp_tmp_assign(b) == "未知·乙"
    # a 的近邻（小扰动）→ 归并回甲，不再新建
    near = a + np.full(32, 0.01, dtype=np.float32)
    assert s._vp_tmp_assign(near / np.linalg.norm(near)) == "未知·甲"
    assert s._vp_tmp_n == 2


def test_cluster_pool_cap_returns_empty():
    s = _session()
    labels = [s._vp_tmp_assign(_vec(float(i) + 1.0)) for i in range(8)]
    got = [x for x in labels if x]
    assert len(got) == WebVoiceSession._VP_TMP_MAX        # 封顶 6 个
    assert s._vp_tmp_assign(_vec(20.0)) == ""             # 池满退回未知说话人


def test_cluster_off_means_no_label():
    s = _session()
    s._vp_cluster = False
    assert s._vp_tmp_assign(_vec(1.0)) == "未知·甲"       # 方法本身可用…
    # 开关关 → 调用方传 ""（UNKNOWN 分支行为由开关短路，此处锁默认值）
    from infrastructure.perception.voice import settings as voice_settings
    assert voice_settings.DEFAULT_SETTINGS["vp_cluster"] is False


# ── 标注归属语义 ──

class _FakeRegistry:
    def __init__(self):
        self.absorbs, self.rejects, self.ensures, self.enrolls = [], [], [], []
        self._by_id = {"spk_1": MagicMock(speaker_id="spk_1", label="李明")}

    def get(self, sid):
        return self._by_id.get(sid)

    def absorb(self, sid, emb):
        self.absorbs.append((sid, emb))
        return ("merge", self._by_id[sid])

    def reject_for(self, sid, emb):
        self.rejects.append((sid, emb))
        return self._by_id.get(sid)

    def ensure_profile(self, label):
        self.ensures.append(label)
        return MagicMock(speaker_id="spk_9", label=label)

    def enroll_speaker(self, emb, label=""):
        self.enrolls.append((emb, label))
        return MagicMock(speaker_id="spk_8", label=label)


def _mk_session_with_entry(quality: str, matched_id: str = "spk_1") -> WebVoiceSession:
    s = WebVoiceSession.__new__(WebVoiceSession)
    s.instance_id = "itest"
    s._annotatables = {7: {"pcm": b"\x01" * 64000, "text": "x",
                           "speaker": "李明", "quality": quality,
                           "at": 0.0, "matched_id": matched_id}}
    return s


import contextlib


@contextlib.contextmanager
def _patch_vp(emb):
    with patch("infrastructure.perception.speaker_registry.get_speaker_registry",
               return_value=_FakeRegistry()) as reg, \
         patch("infrastructure.perception.voiceprint.embed", return_value=emb):
        yield reg, None


def test_annotate_noisy_label_only_no_absorb():
    s = _mk_session_with_entry("noisy")
    with _patch_vp(None) as (reg_patch, _):
        out = s.annotate_utterance(7, speaker_id="spk_1")
    reg = reg_patch.return_value
    assert out["ok"] is True and "未吸样" in out["hint"]
    assert reg.absorbs == []                              # 嘈杂不吸样
    assert reg.rejects == []                              # 嘈杂也不负样（emb 缺）


def test_annotate_good_attribution_auto_negative():
    s = _mk_session_with_entry("good", matched_id="spk_1")
    emb = _vec(2.0)
    with _patch_vp(emb) as (reg_patch, _):
        out = s.annotate_utterance(7, speaker_id="spk_2")
    # spk_2 不在档案 → 档案不存在（本用例只锁自动负样在存在档案时发生）
    reg = reg_patch.return_value
    reg._by_id["spk_2"] = MagicMock(speaker_id="spk_2", label="乙")
    with _patch_vp(emb) as (reg_patch2, _):
        reg2 = reg_patch2.return_value
        reg2._by_id["spk_2"] = reg._by_id["spk_2"]
        out = s.annotate_utterance(7, speaker_id="spk_2")
    assert out["ok"] is True
    assert reg2.absorbs and reg2.absorbs[0][0] == "spk_2"      # 新归属吸锚
    assert reg2.rejects and reg2.rejects[0][0] == "spk_1"      # 原误配自动负样
    assert "已记负样本" in out["hint"]


def test_annotate_same_speaker_no_negative():
    s = _mk_session_with_entry("good", matched_id="spk_1")
    with _patch_vp(_vec(1.0)) as (reg_patch, _):
        out = s.annotate_utterance(7, speaker_id="spk_1")   # 就是本人
    reg = reg_patch.return_value
    assert out["ok"] is True and reg.rejects == []              # 自己不给自己记负样


def test_annotate_good_new_label_enrolls():
    s = _mk_session_with_entry("good", matched_id="spk_1")
    with _patch_vp(_vec(5.0)) as (reg_patch, _):
        out = s.annotate_utterance(7, label="小红")
    reg = reg_patch.return_value
    assert out["ok"] is True and reg.enrolls and reg.enrolls[0][1] == "小红"


def test_annotate_noisy_new_label_creates_empty_profile():
    s = _mk_session_with_entry("noisy", matched_id="spk_1")
    with _patch_vp(None) as (reg_patch, _):
        out = s.annotate_utterance(7, label="小红")
    reg = reg_patch.return_value
    assert out["ok"] is True
    assert reg.ensures == ["小红"]                          # 空档建档
    assert reg.enrolls == []                                # 不吸样


def test_annotate_reject_matched_no_target_needed():
    """「不是 TA」不指定是谁（2026-11-11 zhp：不该强制选档案）：对原误配
    档案记负样，不吸锚不建档。"""
    s = _mk_session_with_entry("good", matched_id="spk_1")
    with _patch_vp(_vec(2.0)) as (reg_patch, _):
        out = s.annotate_utterance(7, reject_matched=True)
    reg = reg_patch.return_value
    assert out["ok"] is True and "已记负样本" in out["hint"]
    assert reg.rejects and reg.rejects[0][0] == "spk_1"
    assert reg.absorbs == [] and reg.enrolls == [] and reg.ensures == []


def test_annotate_reject_matched_no_mismatch_is_noop():
    """当时没被认成任何档案（未知说话人）→ 无从纠错，明确拒绝。"""
    s = _mk_session_with_entry("good", matched_id="")
    with _patch_vp(_vec(2.0)) as (reg_patch, _):
        out = s.annotate_utterance(7, reject_matched=True)
    assert out["ok"] is False and "无需记负样本" in out["reason"]
    assert reg_patch.return_value.rejects == []
