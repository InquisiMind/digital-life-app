"""帧进上下文的总账（2026-12-24 zhp「这一步模型看到的是谁家的帧」）。

三条注图路——跟随预取（vision_inline.follow_frame_and_mode）、唤醒事件
直传（agent._apply_inline_images）、中途注入（agent._consume_human_events
的 screen_frame 段）——各自在帧落到 payload 处记一行 JSONL：谁家的帧
（source）、什么时刻、几个文件、多大。出岔子时一条 grep 就能对出「模型
此刻手里的图是跟谁要的」，不再翻三类日志拼账。

只增不改、失败静默（诊断账不能反过来打扰主链）；按体量裁剪防无限长
（写点必须配清理点——2026-12-24 存储盘点定例）。
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_LEDGER_MAX_BYTES = 2 * 1024 * 1024   # 超 2MB 重写留尾（≈数千行，够回溯几天的实弹）
_LEDGER_KEEP_LINES = 2000


def _ledger_path(instance_id: str) -> Path | None:
    if not instance_id:
        return None
    try:
        from infrastructure.config import get_instance_data_dir

        return get_instance_data_dir(instance_id) / "frame_ledger.jsonl"
    except Exception:
        return None


def record(stage: str, source: str, images: Any, *,
           instance_id: str = "", session_id: str = "",
           note: str = "") -> None:
    """记一行帧入账。images 是附件 dict 列表或路径列表；任何失败静默。

    source 用各注图路自己的口径：follow=取帧源名（desktop/deskop），
    wake_event=事件 payload.source（cli:desktopctl:screenshot 等），
    mid_inject=同左。文件名本身也带出身（follow_*/screen_*/evi_*）。"""
    try:
        rows = []
        for a in images or []:
            p = str(a.get("path") or "") if isinstance(a, dict) else str(a or "")
            if not p:
                continue
            try:
                sz = os.path.getsize(p)
            except OSError:
                sz = 0
            rows.append({"path": p, "bytes": sz})
        if not rows:
            return
        if not instance_id:
            try:
                from infrastructure.config import get_app_instance_id

                instance_id = get_app_instance_id() or ""
            except Exception:
                pass
        path = _ledger_path(instance_id)
        if path is None:
            return
        line = json.dumps({"ts": round(time.time(), 3), "stage": stage,
                           "source": source, "instance": instance_id,
                           "session": session_id, "n": len(rows),
                           "files": rows, "note": note},
                          ensure_ascii=False)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        _prune(path)
    except Exception:
        logger.debug("frame ledger write failed", exc_info=True)


def read_tail(instance_id: str, last_n: int = 50) -> list[dict]:
    """读最近 last_n 行（对账用）。文件不存在/坏行跳过。"""
    path = _ledger_path(instance_id)
    if path is None or not path.exists():
        return []
    rows: list[dict] = []
    try:
        with open(path, encoding="utf-8") as f:
            for ln in f:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    rows.append(json.loads(ln))
                except Exception:
                    continue
    except OSError:
        return []
    return rows[-last_n:]


def _prune(path: Path) -> None:
    """体量闸：超上限重写留尾。计数便宜（一次 getsize），重写罕见。"""
    try:
        if path.stat().st_size <= _LEDGER_MAX_BYTES:
            return
        lines = path.read_text(encoding="utf-8").splitlines()
        keep = lines[-_LEDGER_KEEP_LINES:]
        tmp = path.with_suffix(".jsonl.tmp")
        tmp.write_text("\n".join(keep) + ("\n" if keep else ""), encoding="utf-8")
        os.replace(tmp, path)
        logger.info("frame ledger pruned: kept %d lines", len(keep))
    except Exception:
        logger.debug("frame ledger prune failed", exc_info=True)
