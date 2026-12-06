# -*- coding: utf-8 -*-
"""说话人注册表锚点集（2026-11-02 质心漂移根治）单元测试。

背景：EMA(0.8/0.2) 冲刷 1296 次后质心塌成"带噪样本均值"，同人相似度
0.6-0.8 → 0.3x 全员 UNKNOWN。锚点集契约：
- similarity = 与任一锚点余弦的最大值（多环境模式各自保留）
- 低置信命中（<0.60）不动锚点（不再被带噪句拖走）
- 同模式新样本只与最近锚点轻微平均；新环境模式进新锚点（容量 8）
"""
import json

import numpy as np
import pytest

from infrastructure.perception import speaker_registry as sr


def _vec(seed: int, jitter: float = 0.0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    v = rng.standard_normal(16).astype(np.float32)
    if jitter:
        v = v + rng.standard_normal(16).astype(np.float32) * jitter
    return v / np.linalg.norm(v)


@pytest.fixture
def reg(tmp_path, monkeypatch):
    """根目录指向 tmp（注册表读写不碰真实 apps/）。"""
    monkeypatch.setattr(
        "infrastructure.config.get_project_root", lambda: tmp_path
    )
    return sr.SpeakerRegistry("test-instance-anchor")


class TestAnchors:
    def test_similarity_is_max_over_anchors(self, reg):
        """两环境模式各自成锚：任一模式的句子都能高相似命中（单质心会互相拉低）。"""
        p = reg.enroll_user(_vec(1), label="李明")
        p.update(_vec(2))          # 不同模式 → 新锚点
        assert len(p.anchors) == 2
        s1 = p.similarity(_vec(1))
        s2 = p.similarity(_vec(2))
        assert s1 > 0.95 and s2 > 0.95

    def test_low_confidence_hit_does_not_drift(self, reg):
        """sim ∈ [0.55, 0.60) 的命中只计数：锚点向量零变化。"""
        p = reg.enroll_user(_vec(1), label="李明")
        before = [a.copy() for a in p.anchors]
        # 按目标余弦 0.57 正交合成：cos = 0.57 的样本
        a = before[0]
        noise = _vec(3) - float(np.dot(_vec(3), a)) * a
        noise /= np.linalg.norm(noise)
        target = 0.57
        mixed = target * a + (1 - target * target) ** 0.5 * noise
        mixed /= np.linalg.norm(mixed)
        prof, sim = reg.identify(mixed)
        assert prof is p and 0.55 <= sim < 0.60
        assert np.array_equal(p.anchors[0], before[0])   # 锚点未被拉动
        assert p.count == 2                              # 句数照计

    def test_capacity_cap_and_same_mode_merge(self, reg):
        """锚点满 8 后新样本并入最近锚点（同模式平均），不无限增长。"""
        p = reg.enroll_user(_vec(1), label="李明")
        for i in range(2, 30):
            p.update(_vec(i))
        assert len(p.anchors) == p.ANCHOR_MAX

    def test_round_trip_and_legacy_migration(self, reg, tmp_path):
        """to/from_dict 往返保锚点；旧档（仅 centroid）迁移为单锚点。

        2026-11-03 人档上移（Z 拍板）：持久化真身=共享
        config/voiceprint/speaker_registry.json；实例内旧路径只在共享档
        缺失时作为迁移源被认。"""
        p = reg.enroll_user(_vec(1), label="李明")
        p.update(_vec(2))
        shared = (tmp_path / "config" / "voiceprint" / "speaker_registry.json")
        data = json.loads(shared.read_text(encoding="utf-8"))
        # 旧档形态：只留 centroid
        legacy = {"profiles": [{
            "speaker_id": "spk_1", "label": "旧档", "role": "user",
            "centroid": data["profiles"][0]["centroid"], "count": 9,
        }]}
        shared.unlink()          # 共享档缺席才触发迁移（_path 的迁移条件）
        legacy_path = (tmp_path / "apps" / "test-instance-anchor" / "data"
                       / "speaker_registry.json")
        legacy_path.parent.mkdir(parents=True, exist_ok=True)
        legacy_path.write_text(json.dumps(legacy), encoding="utf-8")
        reg2 = sr.SpeakerRegistry("test-instance-anchor")
        prof = reg2.get_user_profile()
        assert prof is not None
        assert len(prof.anchors) == 1
        assert prof.similarity(np.asarray(legacy["profiles"][0]["centroid"])) > 0.99

    def test_enroll_fresh_rebuilds(self, reg):
        """喊"注册"重录：旧锚点清空，新档案从新样本起步。"""
        reg.enroll_user(_vec(1), label="李明")
        reg.enroll_fresh()
        p2 = reg.enroll_user(_vec(2), label="李明")
        assert len(p2.anchors) == 1
        assert p2.similarity(_vec(2)) > 0.95 and p2.similarity(_vec(1)) < 0.95


class TestAttentionGate:
    """注意力门（web_voice 侧）契约见 test_web_voice；此处锁注册表角色语义。"""

    def test_user_role_survives_reload(self, reg):
        reg.enroll_user(_vec(1), label="李明")
        prof, sim = reg.identify(_vec(1))
        assert prof.role == "user" and sim >= sr.MATCH_THRESHOLD


class TestAnchorFreeze:
    """在线锚点冻结（2026-12-05 声纹失准止损）：identify 命中一律只读，
    档案只认显式给的样本（absorb/enroll）。VP_ANCHOR_AUTO_UPDATE=1 恢复旧行为。"""

    def test_high_confidence_hit_does_not_update(self, reg, monkeypatch):
        """sim≥0.60 的命中也冻结：锚点零变化，只计数。"""
        monkeypatch.setattr(sr, "ANCHOR_AUTO_UPDATE", False)
        p = reg.enroll_user(_vec(1), label="李明")
        before = [a.copy() for a in p.anchors]
        before_centroid = p.centroid.copy()
        prof, sim = reg.identify(_vec(1, jitter=0.01))
        assert prof is p and sim >= sr.ANCHOR_UPDATE_SIM
        assert np.array_equal(p.anchors[0], before[0])
        assert np.array_equal(p.centroid, before_centroid)
        assert p.count == 2                              # 句数照计

    def test_env_flag_restores_online_update(self, reg, monkeypatch):
        """VP_ANCHOR_AUTO_UPDATE=1：恢复在线收纳（换新去旧旧行为）。"""
        monkeypatch.setattr(sr, "ANCHOR_AUTO_UPDATE", True)
        p = reg.enroll_user(_vec(1), label="李明")
        before = [a.copy() for a in p.anchors]
        prof, sim = reg.identify(_vec(1, jitter=0.01))
        assert prof is p and sim >= sr.ANCHOR_UPDATE_SIM
        assert not np.array_equal(p.anchors[0], before[0])   # 锚点被拉动（旧行为）
