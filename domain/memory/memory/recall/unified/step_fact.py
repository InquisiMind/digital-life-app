#!/usr/bin/env python3
"""一步操作的事实——成败判定与报错摘要（操作现场联想的共用底座）。

这里只回答两个问题，都是纯函数、零模型调用、永不抛：
  · 这一步算不算失败（verdict）——按返回结构判（error 字段 / JSON 的 ok=false /
    success=false / error 非空 / status=error），纯文本返回才看字样。失败是联想的
    开口闸（离线数据：她写经验的位置里「前一步失败」是最强信号，区分度 0.95）。
  · 失败的话错在哪（error_head）——取最有信息量的一小段（Python 回溯取最后一行）。
"""
from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping

SWITCH = "DL_OP_RECALL"

OK, FAIL, RUNNING = "ok", "fail", "running"
DEAD_STATES = ("archived", "replaced", "challenged")   # 与 spread/fts 主路同口径

# 例行失败：工具报了 error，但对这类工具是日常（命令非零退出是 terminal 的日常），不算失败。
ROUTINE_FAILURES: Mapping[str, re.Pattern[str]] = {
    "terminal": re.compile(r"^Command exited with code \d+\b"),
}

_FAIL_STATUS = frozenset({"error", "failed", "failure", "timeout"})
_RUNNING_STATUS = frozenset({"running", "queued", "pending"})
_PLAIN_FAIL = re.compile(
    r"Traceback|Exception|失败|必须先|[Tt]imed?\s?-?out|超时|Invalid|denied|"
    r"权限不足|not allowed|No such")


def enabled() -> bool:
    """DL_OP_RECALL=1 才启用；默认关=全链零行为（同 refiner/features_lane 口径）。"""
    return os.environ.get(SWITCH) == "1"


def verdict(content: str | None, error: str | None = None, *, tool: str = "") -> str:
    """一次工具调用的结局：ok / fail / running。永不抛。"""
    if error and str(error).strip():
        return FAIL
    text = (content or "").lstrip()
    if text[:1] not in "{[":
        return FAIL if _PLAIN_FAIL.search(text) else OK
    try:
        data = json.loads(text)
    except ValueError:
        return OK
    items = data if isinstance(data, list) else [data]
    outcome = OK
    for item in items:
        if not isinstance(item, dict):
            continue
        err = item.get("error")
        if (item.get("ok") is False or item.get("success") is False
                or (isinstance(err, dict) and bool(err))):
            return FAIL
        if isinstance(err, str) and err.strip():
            routine = ROUTINE_FAILURES.get(tool)
            if routine is None or not routine.match(err.strip()):
                return FAIL
        status = str(item.get("status") or "").lower()
        if status in _FAIL_STATUS:
            return FAIL
        if status in _RUNNING_STATUS:
            outcome = RUNNING
    return outcome


def error_head(content: str | None, error: str | None = None) -> str:
    """失败返回里「错在哪」的一小段话（≤80 字）。取不到就空串。永不抛。"""
    if error and str(error).strip():
        return str(error).strip()[:80]
    text = (content or "").lstrip()
    if text[:1] not in "{[":
        m = _PLAIN_FAIL.search(text)
        return text[max(0, m.start() - 10): m.end() + 50][:80] if m else ""
    try:
        data = json.loads(text)
    except ValueError:
        return ""
    for item in (data if isinstance(data, list) else [data]):
        if not isinstance(item, dict):
            continue
        err = item.get("error")
        if isinstance(err, str) and err.strip():
            return _short_error(err.strip())
        if isinstance(err, dict) and err:
            return json.dumps(err, ensure_ascii=False)[:80]
        status = str(item.get("status") or "").lower()
        if status in _FAIL_STATUS:
            return status
    return ""


def _short_error(err: str) -> str:
    """报错摘要取最有信息量的一段：Python 回溯取最后一行（异常那一行），别的一律取开头。"""
    if "Traceback (most recent call last)" in err:
        last = [x.strip() for x in err.splitlines() if x.strip()]
        if last:
            return last[-1][:80]
    return err[:80]


__all__ = [
    "SWITCH", "OK", "FAIL", "RUNNING", "DEAD_STATES", "ROUTINE_FAILURES",
    "enabled", "verdict", "error_head",
]
