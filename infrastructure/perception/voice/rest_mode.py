"""闲置档策略（2026-12-11 zhp 四模式）：对话闲置后回哪一档。

聆听 / 待机是「闲置档」二选一——人选或模型选一次，引擎记住（落实例数据
目录，仿 asr_budget.json）。缺省待机。待机→聆听只能手动或模型工具；聆听→
待机可以自动降：选定聆听满一个窗口、窗口内转写出的句子稀疏就降。

纯逻辑与文件 IO，不依赖会话：会话适配器（web_voice）只接线。
"""
from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from pathlib import Path

logger = logging.getLogger(__name__)

# 选定的闲置档：True=待机（本地只听唤醒词）/ False=聆听（云端转写照常记录）
DEFAULT_PERSIST = True   # 缺省待机（zhp 2026-12-11）


def load(path: Path) -> bool:
    """读选定的闲置档；没选过或读不出来 → 缺省待机（读失败留痕不抛）。"""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return DEFAULT_PERSIST
    except (OSError, ValueError) as exc:
        logger.info("rest mode load failed, using default: %s", exc)
        return DEFAULT_PERSIST
    return bool(data.get("persist", DEFAULT_PERSIST)) if isinstance(data, dict) else DEFAULT_PERSIST


def save(path: Path, persist: bool) -> None:
    """记住选定的闲置档。写失败只留痕——记住是便利，不该让切换失败。"""
    try:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"persist": bool(persist)}), encoding="utf-8")
    except OSError as exc:
        logger.info("rest mode save failed: %s", exc)


def listen_downgrade_due(*, now: float, selected_at: float,
                         utt_times: Sequence[float], window_s: float,
                         max_utts: int) -> int | None:
    """聆听是否该自动降待机：选定满 ``window_s``，且这 ``window_s`` 内的句子
    数不超过 ``max_utts``。返回窗口内的句子数；不该降返回 None。"""
    if now - selected_at < window_s:
        return None
    cut = now - window_s
    n = sum(1 for t in utt_times if t >= cut)
    return n if n <= max_utts else None
