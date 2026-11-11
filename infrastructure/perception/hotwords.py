"""ASR 热词库 — 认知实体到语音识别的词表桥（2026-11-05 zhp 定稿）。

模块解耦：热词库是独立的词表存储——
  · 写入方：认知写入（add_cognition 的 entity_links，模型自维护）；
  · 读取方：感知配置装配（合并进 asr_hotwords 喂 ASR provider 请求级热词）
    与前端只读查看；
  · 本模块不理解认知语义，也不关心 ASR provider——只做收录/读取/上限。

纠错映射（corrections）废弃后，这里是专有名词识别的唯一增强机制。
存储 apps/{iid}/data/hotwords.json（词表小、纯列表，原子写足够）。
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)

# 词表上限：过长会稀释 provider 侧权重（豆包词表建议 ≤200）
HOTWORDS_MAX = 200
_WORD_MAX_LEN = 20


def hotwords_path(instance_id: str) -> Path:
    from infrastructure.config import get_project_root

    return get_project_root() / "apps" / (instance_id or "") / "data" / "hotwords.json"


def get_hotwords(instance_id: str) -> list[str]:
    """全部热词（收录序）。库不存在/损坏返回空列表（装配侧静默降级）。"""
    p = hotwords_path(instance_id)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return [str(w).strip() for w in data if str(w).strip()]
    except FileNotFoundError:
        pass
    except Exception:
        logger.debug("read hotwords failed: %s", p, exc_info=True)
    return []


def add_hotwords(instance_id: str, words) -> int:
    """收录热词：去重、清洗（2~20 字）、超上限 FIFO 淘汰。返回新增数。"""
    clean: list[str] = []
    for w in words or []:
        w = str(w).strip()
        if len(w) < 2 or len(w) > _WORD_MAX_LEN:
            continue
        if w not in clean:
            clean.append(w)
    if not clean:
        return 0
    existing = get_hotwords(instance_id)
    merged = [w for w in existing if w not in clean]
    added = [w for w in clean if w not in existing]
    merged = clean + merged  # 新词置顶（FIFO 淘汰尾部）
    if len(merged) > HOTWORDS_MAX:
        merged = merged[:HOTWORDS_MAX]
    p = hotwords_path(instance_id)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        # 原子写：tmp + rename，防半写
        fd, tmp = tempfile.mkstemp(dir=str(p.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(merged, f, ensure_ascii=False, indent=0)
            os.replace(tmp, p)
        except Exception:
            try:
                os.unlink(tmp)
            except Exception:
                pass
            raise
    except Exception:
        logger.debug("write hotwords failed: %s", p, exc_info=True)
        return 0
    return len(added)
