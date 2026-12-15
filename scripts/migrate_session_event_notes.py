#!/usr/bin/env python3
"""历史事件渲染一次性收敛：会话里的唤醒 user 消息压缩为事件层形态。

背景（2026-12-03 zhp 事件注入/提示注入双通道拍板）：旧版唤醒渲染把行为引导、
打断三件套、模式纪律等提示层文本逐字写进会话历史（state.db messages 表 +
data/sessions/*.json），36 轮语音会话实测 1 万+ 字符死重，且每轮重复。
新协议下事件层=元数据+必要信息+完整环境（落历史），提示层=装配时现算不落
历史——本工具把存量历史压到同一形态。

设计约束：
- 结构锚点匹配，不依赖具体模板文案（历史跨多代模板：人称/措辞改过三轮，
  还有实例覆盖与 event_templates_override.yaml 用户层），只认稳定事实行
  「听觉信号：/窗口：/发言：」等。
- 只动两类主力（语音两 kind + 消息两 kind，实测死重大头）；其余 kind 的
  历史事实无法从渲染文本可靠还原（routine 只有 prompt 全文），保持原样
  不越权重写。
- 两种存储都处理：state.db 的 messages 表（下次唤醒的历史重载真身）与
  sessions/*.json（会话 JSON 日志）。
- 可回滚：apply 前自动备份（DB 整文件拷贝 / JSON 目录镜像）。

用法：
    python3 migrate_session_event_notes.py <instance_data_dir> [--apply]
    instance_data_dir = 含 state.db 与 sessions/ 的实例数据目录
（缺省 dry-run：只统计与预览，不写任何文件）
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sqlite3
import sys
from pathlib import Path

BACKUP_TAG = "backup-eventnote-1203"

# ── 结构锚点 ──
ENVELOPE_RE = re.compile(r"^## ── ↓ 当下事件 ↓ ──", re.M)
TIME_LINE_RE = re.compile(r"^⏰ 当前时间：.*$", re.M)
SIGNAL_RE = re.compile(r"^[你的我]的听觉信号：(.*?)(?=\n\n|\n── /当下事件 ──|\Z)", re.S | re.M)
WINDOW_RE = re.compile(r"^窗口：(.*)$", re.M)
SPEAKER_RE = re.compile(r"^发言：(.*)$", re.M)
DELAY_RE = re.compile(r"^⏳ 该发言发生于.*$", re.M)
MERGED_RE = re.compile(r"^  之前合并的 \d+ 条消息（合并窗口内陆续到达）:\n(?:    .*\n?)*", re.M)
ATTACH_RE = re.compile(r"^  附件（调 sense_image\(attachment_id\) 或按需处理）:\n(?:    .*\n?)*", re.M)

# 事实重建模板（与 config/event_types.yaml 新版事件层同文）
REBUILD = {
    "voice_note": "👂 环境语音（没点名唤我）。\n我的听觉信号：{signal}\n{merged}",
    "perception_signal": "👁️ 语音消息（点名/对话延续）。\n我的听觉信号：{signal}\n{merged}",
    "message": "💬 新消息。\n窗口：{window}\n发言：{speaker}\n{delay}\n{atts}",
    "group_message": "💬 有新消息。\n窗口：{window}\n发言：{speaker}\n{delay}\n{merged}\n{atts}",
}


def _classify(text: str) -> str | None:
    """按结构锚点判 kind；认不出的返回 None（保持原样）。

    消息两 kind 的头行 2026-12-11 改过措辞（去掉「私聊/群聊」标注）：新文按
    头行认，旧文仍按窗口行里的类型标注认。
    """
    has_signal = SIGNAL_RE.search(text) is not None
    has_window = WINDOW_RE.search(text) is not None
    if has_signal:
        return "voice_note" if ("没有点名" in text or "不点名" in text) else "perception_signal"
    if has_window:
        if "💬 有新消息。" in text or "💬 群聊有新消息。" in text:
            return "group_message"
        if "💬 新消息" in text:
            return "message"
        return "group_message" if ("，群）" in text or "（群" in text or "群）" in text) else "message"
    return None


def _normalize_window(window: str) -> str:
    """窗口行去掉上一代的类型标注尾（「（私聊）」「，群」）——窗口就是窗口。"""
    if window.endswith("（私聊）"):
        return window[: -len("（私聊）")]
    if window.endswith("，群）"):
        return window[: -len("，群）")] + "）"
    return window


def rewrite_wake_text(text: str) -> tuple[str, str] | None:
    """旧唤醒渲染 → 事件层形态。返回 (new_text, kind)；不匹配返回 None。"""
    if not ENVELOPE_RE.search(text):
        return None
    kind = _classify(text)
    if kind is None:
        return None
    tm = TIME_LINE_RE.search(text)
    time_line = tm.group(0) if tm else ""
    merged = (MERGED_RE.search(text).group(0).rstrip("\n") if MERGED_RE.search(text) else "")
    atts = (ATTACH_RE.search(text).group(0).rstrip("\n") if ATTACH_RE.search(text) else "")
    delay = (DELAY_RE.search(text).group(0) if DELAY_RE.search(text) else "")
    body = REBUILD[kind]
    if kind in ("voice_note", "perception_signal"):
        signal = SIGNAL_RE.search(text).group(1).strip()
        body = body.format(signal=signal, merged=("\n" + merged if merged else ""))
    else:
        window = _normalize_window(WINDOW_RE.search(text).group(1).strip())
        speaker = SPEAKER_RE.search(text).group(1).strip()
        parts = [body.format(window=window, speaker=speaker,
                             delay=("\n" + delay if delay else ""),
                             merged=("\n" + merged if merged else ""),
                             atts=("\n" + atts if atts else ""))]
        body = parts[0]
    envelope = "## ── ↓ 当下事件 ↓ ──\n\n" + (time_line + "\n\n" if time_line else "")
    new_text = envelope + "### 唤醒原因\n\n" + body + "\n\n── /当下事件 ──"
    return new_text, kind


def migrate_json_sessions(sessions_dir: Path, apply: bool, stats: dict) -> None:
    backup_dir = sessions_dir.parent / f"sessions.{BACKUP_TAG}"
    files = sorted(sessions_dir.glob("*.json"))
    if apply and files and not backup_dir.exists():
        shutil.copytree(sessions_dir, backup_dir)
    for fp in files:
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            continue
        msgs = data.get("messages")
        if not isinstance(msgs, list):
            continue
        changed = 0
        saved = 0
        for m in msgs:
            if m.get("role") != "user":
                continue
            c = m.get("content")
            if not isinstance(c, str):
                continue
            r = rewrite_wake_text(c)
            if r is None:
                continue
            new_text, kind = r
            stats[kind] = stats.get(kind, 0) + 1
            saved += len(c) - len(new_text)
            m["content"] = new_text
            changed += 1
        if changed and apply:
            fp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        stats["_json_msgs"] = stats.get("_json_msgs", 0) + changed
        stats["_json_saved"] = stats.get("_json_saved", 0) + saved


def migrate_state_db(db_path: Path, apply: bool, stats: dict) -> None:
    if not db_path.exists():
        return
    backup = db_path.parent / f"state.db.{BACKUP_TAG}"
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT id, content FROM messages WHERE role='user' AND content LIKE '%当下事件%'"
        ).fetchall()
        if apply and rows and not backup.exists():
            conn.close()
            shutil.copy2(db_path, backup)
            conn = sqlite3.connect(str(db_path))
        updates: list[tuple[str, int, str]] = []
        for row in rows:
            c = row["content"] or ""
            r = rewrite_wake_text(c)
            if r is None:
                continue
            new_text, kind = r
            stats[kind] = stats.get(kind, 0) + 1
            stats["_db_saved"] = stats.get("_db_saved", 0) + len(c) - len(new_text)
            updates.append((new_text, len(c) - len(new_text), row["id"]))
        stats["_db_msgs"] = stats.get("_db_msgs", 0) + len(updates)
        if apply and updates:
            conn.executemany(
                "UPDATE messages SET content=? WHERE id=?",
                [(u[0], u[2]) for u in updates],
            )
            conn.commit()
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("data_dir", type=Path, help="实例数据目录（含 state.db 与 sessions/）")
    ap.add_argument("--apply", action="store_true", help="执行写入（缺省 dry-run）")
    args = ap.parse_args()
    d: Path = args.data_dir
    if not d.exists():
        print(f"目录不存在: {d}")
        return 1
    stats: dict = {}
    sessions_dir = d / "sessions"
    if sessions_dir.exists():
        migrate_json_sessions(sessions_dir, args.apply, stats)
    if (d / "state.db").exists():
        migrate_state_db(d / "state.db", args.apply, stats)
    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"[{mode}] {d}")
    print(f"  json 消息改写: {stats.get('_json_msgs', 0)} 条，省 {stats.get('_json_saved', 0)} 字符")
    print(f"  db 行改写:     {stats.get('_db_msgs', 0)} 条，省 {stats.get('_db_saved', 0)} 字符")
    for k in sorted(k for k in stats if not k.startswith("_")):
        print(f"  {k}: {stats[k]}")
    if args.apply:
        print(f"  备份: sessions.{BACKUP_TAG}/ 与 state.db.{BACKUP_TAG}（存在则跳过备份创建）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
