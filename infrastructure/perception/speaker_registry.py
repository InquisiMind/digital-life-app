"""渐进式说话人注册表（2026-10-30 zhp：自动注册声纹，不需要提前录 15 秒）。

人的做法：第一次听到声音分不清谁是谁，但能听出"有区别"；跟你聊天的那个人
就是"对话者"（交互确认身份），旁边说的是"背景"。下次同样的声音出现直接识别。

技术：每句成句 → 提取声纹嵌入 → 与已有说话人比对（余弦>阈值=同一人）
→ 匹配到 → 更新该说话人的质心；匹配不到 → 新建说话人。
角色判定：头 N 句说了话且触发了 agent 回应的说话人 = "user"，
其余 = "background"。支持手动改标签（"这是我"/"这是背景"）。

存储：apps/<iid>/data/speaker_registry.json（含每个说话人的质心向量 + 元信息）
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

# 同一说话人判定阈值（余弦）：实测同人不同句 ~0.6-0.8，不同人 ~0.1-0.3
MATCH_THRESHOLD = 0.55
# 锚点收纳门槛：sim≥此值才允许把样本并入锚点集（低置信命中只计数不动档案）
# 2026-11-02 质心漂移事故：EMA(0.8/0.2) 冲刷 1296 次后质心变成"带噪样本均值"，
# 同人相似度从 0.6-0.8 塌到 0.3x、全员 UNKNOWN。锚点集保留离散高置信样本，
# 从机制上杜绝冲刷。
ANCHOR_UPDATE_SIM = 0.60
# 在线锚点自适应缺省冻结（2026-12-05 zhp 声纹失准止损）：identify 命中
# ≥0.60 也不再自动平均进锚点——「换新去旧」把播报混音/背景段的"高置信"
# 命中一并收了进去，spk_1 八锚点两两相似度实测均值仅 0.21（分布摊成散点，
# 真人 0.41-0.46 与背景 0.37-0.49 在任何单一阈值上都切不开）。冻结=档案
# 回归报名态，只认人显式给的样本（absorb/enroll 不受影响）。
# VP_ANCHOR_AUTO_UPDATE=1 可临时恢复旧行为观测。
ANCHOR_AUTO_UPDATE = os.getenv("VP_ANCHOR_AUTO_UPDATE", "").strip().lower() in (
    "1",
    "true",
    "on",
)
# 自动成为 user 需要的最少"触发过 agent 回应"句数
AUTO_USER_MIN_SENTENCES = 2


class SpeakerProfile:
    """一个说话人的声纹档案（锚点集版）。

    similarity = 与任一锚点余弦的最大值。锚点=高置信离散样本，天然表达
    "同一人在不同噪声/距离/语气下的嵌入分布"；同一模式的新样本只与最近
    锚点轻微平均（防单锚点过拟合），不再全局 EMA。
    """

    ANCHOR_MAX = 8  # 锚点容量（不同环境的干净样本各占一席）
    NEGATIVE_MAX = 8  # 负样本容量（"这不是我"的嵌入，抬 per-speaker 阈值）

    def __init__(self, speaker_id: str, label: str = "", role: str = "unknown"):
        self.speaker_id = speaker_id
        self.label = label or speaker_id
        self.role = role  # "user" | "background" | "unknown"
        self.anchors: list[np.ndarray] = []  # 归一化锚点嵌入集
        self.negatives: list[np.ndarray] = []  # 负样本嵌入（2026-11-11 zhp 立项）
        self.centroid: np.ndarray | None = None  # 派生量（锚点均值，兼容旧读方）
        self.count = 0                     # 累计句数
        self.agent_interactions = 0        # 触发过 agent 回应的句数
        self.last_seen = 0.0

    # ── 内部 ──

    def _recalc_centroid(self) -> None:
        if not self.anchors:
            self.centroid = None
            return
        m = np.mean(np.stack(self.anchors), axis=0)
        n = float(np.linalg.norm(m))
        self.centroid = m / n if n > 0 else None

    # ── 对外 ──

    def update(self, embedding: np.ndarray) -> str:
        """样本并入锚点集（调用方负责置信度门槛，注册入口无条件并入）。

        返回入样模式（2026-11-09 日常标注撤销语义）：new_anchor=新增了
        锚点（可弹出行撤销）；merged=融入既有模式（不可逆，无撤销面）。"""
        e = np.asarray(embedding, dtype=np.float32).flatten()
        n = float(np.linalg.norm(e))
        if n <= 0:
            return "merged"
        e = e / n
        mode = "merged"
        if not self.anchors:
            self.anchors.append(e)
            mode = "new_anchor"
        else:
            sims = [float(np.dot(e, a)) for a in self.anchors]
            i = int(int(np.argmax(sims)))
            if sims[i] > 0.97 or len(self.anchors) >= self.ANCHOR_MAX:
                # 同模式微调：与最近锚点平均（换新去旧，保持模式离散）
                m = self.anchors[i] + e
                mn = float(np.linalg.norm(m))
                self.anchors[i] = m / mn if mn > 0 else self.anchors[i]
            else:
                self.anchors.append(e)  # 新环境模式 → 新锚点
                mode = "new_anchor"
        self._recalc_centroid()
        self.count += 1
        self.last_seen = time.time()
        return mode

    def clear_anchors(self) -> None:
        """清空锚点（enroll_fresh 完全重录用）。"""
        self.anchors = []
        self.centroid = None

    def similarity(self, embedding: np.ndarray) -> float:
        if not self.anchors:
            return 0.0
        e = np.asarray(embedding, dtype=np.float32).flatten()
        n = float(np.linalg.norm(e))
        if n <= 0:
            return 0.0
        e = e / n
        return max(float(np.dot(e, a)) for a in self.anchors)

    def add_negative(self, embedding: np.ndarray) -> bool:
        """记负样本（2026-11-11 zhp："这不是我"）。与既有负样本 sim>0.97
        去重；容量满淘汰最旧。返回是否新增（False=重复）。"""
        e = np.asarray(embedding, dtype=np.float32).flatten()
        n = float(np.linalg.norm(e))
        if n <= 0:
            return False
        e = e / n
        for nv in self.negatives:
            if float(np.dot(e, nv)) > 0.97:
                return False
        if len(self.negatives) >= self.NEGATIVE_MAX:
            self.negatives.pop(0)
        self.negatives.append(e)
        return True

    def effective_threshold(self, base: float) -> float:
        """per-speaker 动态阈值：负样本贴近锚点即抬高该区边界。

        正样本说"中心在哪"，负样本说"边界在哪"——同屋相近声线是天然难
        负样本，max(负样本×锚点相似度)+margin 起拒。"""
        if not self.negatives or not self.anchors:
            return base
        m = 0.0
        for neg in self.negatives:
            m = max(m, max(float(np.dot(neg, a)) for a in self.anchors))
        return max(base, m + 0.03)

    def to_dict(self) -> dict[str, Any]:
        return {
            "speaker_id": self.speaker_id,
            "label": self.label,
            "role": self.role,
            "anchors": [a.tolist() for a in self.anchors],
            "negatives": [a.tolist() for a in self.negatives],
            "centroid": self.centroid.tolist() if self.centroid is not None else None,
            "count": self.count,
            "agent_interactions": self.agent_interactions,
            "last_seen": self.last_seen,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "SpeakerProfile":
        p = cls(d["speaker_id"], d.get("label", ""), d.get("role", "unknown"))
        anchors = d.get("anchors")
        if anchors:
            for a in anchors:
                v = np.asarray(a, dtype=np.float32)
                nv = float(np.linalg.norm(v))
                if nv > 0:
                    p.anchors.append(v / nv)
        elif d.get("centroid"):
            # 旧档迁移：唯一质心 → 唯一锚点（随后可重注册补充多环境锚点）
            v = np.asarray(d["centroid"], dtype=np.float32)
            nv = float(np.linalg.norm(v))
            if nv > 0:
                p.anchors.append(v / nv)
        for a in d.get("negatives") or []:
            v = np.asarray(a, dtype=np.float32)
            nv = float(np.linalg.norm(v))
            if nv > 0:
                p.negatives.append(v / nv)
        p._recalc_centroid()
        p.count = d.get("count", 0)
        p.agent_interactions = d.get("agent_interactions", 0)
        p.last_seen = d.get("last_seen", 0)
        return p


class SpeakerRegistry:
    """一个实例的说话人注册表。自动聚类 + 角色判定 + 持久化。"""

    def __init__(self, instance_id: str):
        self.instance_id = instance_id
        self._profiles: dict[str, SpeakerProfile] = {}
        self._next_id = 1
        self._lock = threading.Lock()
        self._load()

    # ── 持久化 ──

    def _path(self) -> Path:
        # 2026-11-03 人档上移（Z 拍板）：系统级共享一份，跨实例同一个「我」。
        # 首次访问时自动迁移旧的实例内文件（apps/<iid>/data/speaker_registry.json）。
        from infrastructure.config import get_project_root
        root = get_project_root()
        shared = root / "config" / "voiceprint" / "speaker_registry.json"
        if not shared.exists():
            legacy = root / "apps" / self.instance_id / "data" / "speaker_registry.json"
            if legacy.exists():
                shared.parent.mkdir(parents=True, exist_ok=True)
                try:
                    shared.write_bytes(legacy.read_bytes())
                except Exception:
                    logger.debug("voiceprint migrate failed", exc_info=True)
        return shared

    def _load(self) -> None:
        try:
            path = self._path()
            if not path.exists():
                return
            data = json.loads(path.read_text(encoding="utf-8"))
            for d in data.get("profiles", []):
                p = SpeakerProfile.from_dict(d)
                self._profiles[p.speaker_id] = p
                num = int(p.speaker_id.split("_")[-1]) if p.speaker_id.startswith("spk_") else 0
                self._next_id = max(self._next_id, num + 1)
        except Exception:
            logger.debug("speaker registry load failed", exc_info=True)

    def _save(self) -> None:
        try:
            path = self._path()
            path.parent.mkdir(parents=True, exist_ok=True)
            data = {"profiles": [p.to_dict() for p in self._profiles.values()]}
            path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        except Exception:
            logger.debug("speaker registry save failed", exc_info=True)

    # ── 核心操作 ──

    def identify(self, embedding: np.ndarray) -> tuple[SpeakerProfile, float]:
        """将一段嵌入匹配到说话人。已知 → 返回 (profile, 相似度)；
        未知 → 新建 profile 并返回 (新profile, 0.0)。"""
        with self._lock:
            best: SpeakerProfile | None = None
            best_sim = 0.0
            for p in self._profiles.values():
                if p.centroid is None:
                    continue
                sim = p.similarity(embedding)
                if sim > best_sim:
                    best_sim = sim
                    best = p
            if best is not None and best_sim >= best.effective_threshold(MATCH_THRESHOLD):
                # 锚点收纳门槛：低置信命中只计数/刷新 last_seen，不动锚点集
                # ——带噪句子不再把档案拖向"平均噪声"（2026-11-02 漂移根因）
                # 高置信命中同样冻结（2026-12-05 ANCHOR_AUTO_UPDATE 缺省关）：
                # 在线平均正是锚点摊宽的来路，显式标注/报名之外一律只读。
                if ANCHOR_AUTO_UPDATE and best_sim >= ANCHOR_UPDATE_SIM:
                    best.update(embedding)
                    self._save()
                else:
                    best.count += 1
                    best.last_seen = time.time()
                return best, best_sim
            # 2026-11-01 12:30 自动注册关闭（TTS 回声不停开新档污染库）。
            # 低于阈值：返回最佳档案 + 真实 sim，放行与否由 role 门禁决定；
            # 库空：返回 (None, 0.0)（首句场景由 enroll 建立 user 档）。
            if best is None:
                logger.info("speaker registry: no profile (empty registry)")
            return (best, best_sim) if best is not None else (None, 0.0)

    def get(self, speaker_id: str) -> SpeakerProfile | None:
        with self._lock:
            return self._profiles.get(speaker_id)

    def ensure_profile(self, label: str) -> SpeakerProfile:
        """按 label 取档（无则建**空档**，无锚点——identify 跳过 centroid None，
        后续干净样本 annotate 吸样后自然开始命中。2026-11-11 嘈杂标注语义：
        标签先生效，样本等干净的）。"""
        with self._lock:
            for p in self._profiles.values():
                if p.label == label:
                    return p
            used = set(self._profiles)
            n = self._next_id
            while f"spk_{n}" in used:
                n += 1
            p = SpeakerProfile(f"spk_{n}", label=label, role="unknown")
            self._profiles[p.speaker_id] = p
            self._next_id = n + 1
            self._save()
            return p

    def reject_for(self, speaker_id: str, embedding: np.ndarray) -> SpeakerProfile | None:
        """记负样本（2026-11-11 zhp："这段不是 TA 说的"）——抬该档案动态阈值，
        今后相似声线不再认成 TA。返回该档案；不存在返回 None。"""
        with self._lock:
            p = self._profiles.get(speaker_id)
            if p is None:
                return None
            p.add_negative(embedding)
            self._save()
            return p

    def enroll_speaker(
        self,
        embedding: np.ndarray,
        speaker_id: str | None = None,
        label: str = "",
        fresh: bool = False,
    ) -> SpeakerProfile:
        """注册/重录指定档案；speaker_id=None → 新建档（2026-11-06 多声纹）。

        新建档 role=unknown 且不自动升 user——回声污染教训（2026-11-01），
        "主要用户"只能由人手动授予（set_role）。fresh=True 清锚点从零吸收
        （重录语义）；新档天然 fresh。
        """
        with self._lock:
            p = self._profiles.get(speaker_id) if speaker_id else None
            if p is None:
                used = set(self._profiles)
                n = self._next_id
                while f"spk_{n}" in used:
                    n += 1
                p = SpeakerProfile(f"spk_{n}", label=label or f"说话人 {n}", role="unknown")
                self._profiles[p.speaker_id] = p
                self._next_id = n + 1
                fresh = True
            if fresh:
                p.clear_anchors()
                p.count = 0
            if label:
                p.label = label
            p.update(embedding)
            self._save()
            logger.info("speaker registry: enroll %s (%s) count=%d", p.speaker_id, p.label, p.count)
            return p

    def enroll_user(self, embedding: np.ndarray, label: str = "联系人") -> SpeakerProfile:
        """现场注册/刷新唯一 user 档（"重新录声纹"入口，2026-11-01）。

        默认 label 中性化（2026-11-10 打包凭据终扫；2026-12-03 主人语义
        消解）：模板/出厂形态不得预设具体称谓——真实注册链走
        enroll_speaker（调用方显式传 label），本默认只在直调兜底时生效。
        """
        with self._lock:
            p = self.get_user_profile()
            if getattr(self, "_enroll_fresh", False):
                self._enroll_fresh = False
                if p is not None:
                    p.clear_anchors()
                    p.count = 0
        out = self.enroll_speaker(
            embedding, speaker_id=p.speaker_id if p is not None else None,
            label=label, fresh=p is None)
        with self._lock:
            out.role = "user"
            out.label = label
            self._save()
        return out

    def enroll_fresh(self) -> None:
        """下次 enroll_user 前清质心（完全重录）。"""
        self._enroll_fresh = True

    def enroll_agent(self, embedding: np.ndarray, label: str = "小满(回声)") -> SpeakerProfile:
        """注册/更新 agent 自身 TTS 声纹档（role=background，命中即拦）。
        2026-11-01 12:31 zhp"你的声音一定要被拦截，这是前提"：
        每次播报把 TTS embedding 喂进来累积质心 → 我的回声走跟真人
        同一条 identify 链路命中 background 档 → other_speaker 分支过滤。
        """
        with self._lock:
            p = self._profiles.get("agent_tts")
            if p is None:
                p = SpeakerProfile("agent_tts", label=label, role="background")
                self._profiles["agent_tts"] = p
            p.update(embedding)
            p.role = "background"
            p.label = label
            self._save()
            return p

    def remove(self, speaker_id: str) -> None:
        """删除档案（TTS 回声误注册的清洗用）。"""
        with self._lock:
            if self._profiles.pop(speaker_id, None) is not None:
                self._save()
                logger.info("speaker registry: removed %s", speaker_id)

    def absorb(self, speaker_id: str, embedding: np.ndarray) -> tuple[str, "SpeakerProfile | None"]:
        """日常标注入样（2026-11-09 zhp 闭环）：人的显式标注走此口——置信
        语义高于自动命中，但质量门（太短/嘈杂）仍由能力入口把关后再进。
        返回 (mode, profile)：mode=new_anchor（新增锚点，可撤销）/ merged
        （融入既有模式，不可逆）；档案不存在 → ("", None)。"""
        with self._lock:
            p = self._profiles.get(speaker_id)
            if p is None:
                return "", None
            mode = p.update(embedding)
            self._save()
            logger.info("speaker registry: absorb %s (%s) mode=%s",
                        speaker_id, p.label, mode)
            return mode, p

    def note_agent_interaction(self, speaker_id: str) -> None:
        """该说话人的一句话触发了 agent 回应 → 加分。"""
        with self._lock:
            p = self._profiles.get(speaker_id)
            if p is None:
                return
            p.agent_interactions += 1
            # 2026-11-01: auto-promote 关闭（回声档案冒充 USER 的根因之一），
            # user 身份只能由 set_role 手动授予
            self._save()

    def set_role(self, speaker_id: str, role: str) -> bool:
        """手动设置角色（"这是我"/"这是背景"）。"""
        with self._lock:
            p = self._profiles.get(speaker_id)
            if p is None:
                return False
            # 设为 user 时其他 user 降为 background（只有一个对话者）
            if role == "user":
                for other in self._profiles.values():
                    if other.speaker_id != speaker_id and other.role == "user":
                        other.role = "background"
            p.role = role
            self._save()
            return True

    def set_label(self, speaker_id: str, label: str) -> bool:
        """设置显示名（"张三"/"背景"等）。"""
        with self._lock:
            p = self._profiles.get(speaker_id)
            if p is None:
                return False
            p.label = label
            self._save()
            return True

    def get_user_profile(self) -> SpeakerProfile | None:
        """当前被识别为"user"的说话人（声纹门禁用）。"""
        for p in self._profiles.values():
            if p.role == "user":
                return p
        return None

    def is_user(self, speaker_id: str) -> bool:
        p = self._profiles.get(speaker_id)
        return p is not None and p.role == "user"

    def should_inject(self, speaker_id: str) -> bool:
        """该说话人的话是否该注入 agent。

        2026-11-01 12:30 zhp 定调"只放行我的声音"：未知说话人不再自动
        放行（此前 unknown 先给机会 + auto-promote 导致 TTS 回声换音色
        后注册新档并升 USER，挤掉真用户）。库空时放行（首句建档场景）。
        """
        p = self._profiles.get(speaker_id)
        if p is None:
            # 无档案：identify 刚建的新档都会走到这里判断前已带档；
            # 真正 None 只剩库被清空/并发窗口，保守放行一次
            return len(self._profiles) <= 1
        return p.role == "user"

    def list_speakers(self) -> list[dict[str, Any]]:
        """列出所有说话人（前端显示/手动标注用）。"""
        return [
            {"speaker_id": p.speaker_id, "label": p.label, "role": p.role,
             "count": p.count, "interactions": p.agent_interactions}
            for p in self._profiles.values()
        ]

    def clear(self) -> None:
        """清空注册表。"""
        with self._lock:
            self._profiles.clear()
            self._next_id = 1
            self._save()


# ── 实例级单例 ──

_registries: dict[str, SpeakerRegistry] = {}
_registry_lock = threading.Lock()


def get_speaker_registry(instance_id: str) -> SpeakerRegistry:
    global _registries
    with _registry_lock:
        if instance_id not in _registries:
            _registries[instance_id] = SpeakerRegistry(instance_id)
        return _registries[instance_id]
