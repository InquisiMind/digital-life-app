"""行动工具集 (Actions) — Agent 对外部世界与自我状态施加影响。

工具分类：
  通信类：
    - send_message: 发送消息给用户（飞书 API 直连）
    - rest: 进入休息（WaitIntent + BLOCKED；设闹钟或无闹钟静眠等外部事件）

  记忆类：
    - record_thought: 留思绪（意识残留，穿越睡眠保持连续性）
    - write_diary: 写日记
    - remember_him: 记录关于用户的观察
    - update_scratchpad: 更新草稿本（append/replace）
    - add_lesson: 记录经验教训

  管理类：
    - manage_work: 工作看板 CRUD
    - manage_goals: 目标管理
    - manage_plan: 长期计划里程碑
    - manage_daily: 每日计划
    - update_rules: 长期行为规则
    - update_context: 交接上下文

send_message 发送拦截：
  调用前会经过 communication.check_before_send() 检查是否有未读消息。
  如果被拦截 → 返回完整消息上下文，让模型看到新消息后重新决定回复内容。
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any, Dict

logger = logging.getLogger("tools.action_tools")

# 注：旧 _schedule_hint_shown_sessions cache 已随 schedule_check 删除（rest 新语义不再用）

from datetime import timedelta, datetime
from domain.memory.memory.consciousness.runtime import (
    record_thought as _record,
    write_diary as _diary,
    write_about_him as _him,
    update_scratchpad as _scratchpad,
    add_work_item as _add_work,
    start_work_item as _start_work,
    complete_work_item as _complete_work,
    remove_work_item as _remove_work,
    manage_goal as _manage_goal,
    manage_plan_item as _manage_plan,
    plan_daily as _plan_daily,
    add_planned_item as _add_daily,
    complete_planned_item as _complete_daily,
    check_daily as _check_daily,
    update_rules as _update_rules,
    update_context as _update_context,
    add_lesson as _add_lesson,
    append_insight as _append_insight,
)

from interfaces.tools.registry import registry


_BLOCK_SENTINEL = "__l4_block__"


def _j(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


def _list_contact_candidates() -> list[dict]:
    """列出可用联系人/群的 channel 候选——send_message 报错时返回给模型。"""
    out = []
    try:
        from domain.contacts import list_contacts as _lc
        for c in (_lc() or []):
            for p in (c.get("platform_ids") or []):
                pf = (p.get("platform") or "").strip()
                pid = (p.get("platform_id") or "").strip()
                if not pid:
                    continue
                if pf == "feishu":
                    prefix = "feishu"
                elif pf == "wechat":
                    prefix = "wechat"
                else:
                    prefix = pf
                is_group = pid.startswith("oc_")
                kind = "group" if is_group else "dm"
                name = (c.get("name") or "").strip() or "(未命名)"
                out.append({"name": name, "channel": f"{prefix}:{kind}:{pid}"})
    except Exception:
        pass
    # 「已知群聊」候选段已删（2026-11-30）：它导入的 domain.social_context._collect_known_chats
    # 早已不存在、整段一直静默失败；群作为联系人（platform_ids 以 oc_ 开头）由上面那段覆盖，
    # 「猜我想发的窗口」另有 _guess_target_windows 走 contacts.list_chats。
    return out[:15]  # cap


def _guess_target_windows(*, small: int = 6, top: int = 5) -> dict:
    """必填报错时的"猜我想发的窗口"清单（zhp 2026-09-24 定稿）。

    来源：contacts.list_chats（窗口档案，含 name/type/updated_at，按活跃倒序）。
    规则：窗口总数 ≤6 全列；>6 取最近活跃 5 个。当前唤醒事件源排首位并标 ★。
    清单仅展示、不做默认值——模型必须显式复制一个 ID 填 chat_id。
    """
    windows: list[dict] = []
    try:
        from domain.contacts import list_chats as _lch
        from domain.messages import (
    group_id_from_channel,
    is_app_group_channel,
    is_voice_channel,
    )
        for w in (_lch(limit=50) or []):
            cid = (w.get("chat_id") or "").strip()
            if is_app_group_channel(cid):
                # 群聊通道窗口（2026-11-06 群=通道）：群名取注册表，落"猜窗口"清单
                try:
                    from domain.app_groups import get_group as _gg
                    gname = (_gg(group_id_from_channel(cid)) or {}).get("name") or "群聊"
                except Exception:
                    gname = "群聊"
                windows.append({
                    "chat_id": cid, "name": gname, "kind": "group",
                    "updated_at": (w.get("updated_at") or ""),
                })
                continue
            is_voice = is_voice_channel(cid)
            if not cid.startswith(("oc_", "ou_", "on_")) and not is_voice:
                continue
            kind = "group" if (cid.startswith("oc_") and not is_voice) else "dm"
            name = (w.get("name") or "").strip() or (
                "语音对话" if is_voice else ("群" if kind == "group" else "私聊"))
            windows.append({
                "chat_id": cid, "name": name, "kind": kind,
                "updated_at": (w.get("updated_at") or ""),
            })
    except Exception:
        pass
    # 兜底：窗口档案为空时退回联系人候选（无活跃时间信息）
    if not windows:
        for c in _list_contact_candidates()[:top]:
            pid = (c.get("channel") or "").split(":")[-1]
            if not pid:
                continue
            windows.append({
                "chat_id": pid, "name": c.get("name") or "",
                "kind": "group" if pid.startswith("oc_") else "dm",
                "updated_at": "",
            })

    curr = ""
    try:
        from domain.lifecycle.runtime_context import get_current_event_chat_id
        curr = (get_current_event_chat_id() or "").strip()
    except Exception:
        pass

    star = [w for w in windows if w["chat_id"] == curr]
    rest = [w for w in windows if w["chat_id"] != curr]
    keep = rest if len(windows) <= small else rest[:top]
    ordered = star + keep

    def _ts(raw: str) -> str:
        s = (str(raw) or "").strip()
        return (s[:16].replace("T", " ") + " 活跃") if s else "活跃时间未知"

    def _fmt(w: dict) -> str:
        tag = "群" if w["kind"] == "group" else "私聊"
        base = f"（{w['name']}·{tag}，{_ts(w['updated_at'])}）"
        if w["chat_id"] == curr:
            return f"★ {w['chat_id']}{base} ← 当前事件源"
        return f"· {w['chat_id']}{base}"

    lines_txt = "\n".join(_fmt(w) for w in ordered) or "（暂无窗口记录，请先调 sense_contacts 查）"
    return {
        "lines": lines_txt,
        "candidates": [
            {"chat_id": w["chat_id"], "name": w["name"], "kind": w["kind"],
             "updated_at": w.get("updated_at") or ""}
            for w in ordered
        ],
    }


def _get_runtime_channel_prefix() -> str:
    """返回当前事件来源的平台前缀（feishu / wechat / 默认 feishu）。

    用于 send_message 合成默认 channel 字符串——决定走飞书还是微信发送路径。
    优先级：runtime_context ContextVar > _REPLY_CONTEXT 全局 dict > 默认 feishu。
    （_REPLY_CONTEXT 用于跨线程可见；to_thread 里 set 的 ContextVar 主线程看不到）

    旧版本归一为内部代号 "lark"，现已统一为更直观的 "feishu"。
    读侧需同时认 "feishu" 与历史存量 "lark"。
    """
    try:
        from domain.lifecycle.runtime_context import get_current_event_platform
        pf = get_current_event_platform()
        if pf:
            return pf
    except Exception:
        pass
    # fallback：从 _REPLY_CONTEXT 读（跨线程可见）
    try:
        # 优先用全局 mirror（不依赖 ContextVar），其次用 ContextVar
        _iid = _CURRENT_INSTANCE_ID or ""
        if not _iid:
            from infrastructure.config import get_app_instance_id as _get_iid
            _iid = _get_iid() or ""
        if _iid:
            ctx = _REPLY_CONTEXT.get(_iid) or {}
            pf2 = str(ctx.get("platform") or "").strip()
            if pf2:
                return "feishu" if pf2 in ("feishu", "lark") else pf2
    except Exception:
        pass
    return "feishu"


_FEISHU_PREFIXES = ("feishu:", "lark:")


def _is_feishu_channel(channel: str) -> bool:
    """判定是否飞书发送路径——同时认 feishu 与历史遗留 lark 前缀。"""
    return channel.startswith(_FEISHU_PREFIXES)


def _channel_has_prefix(channel: str, kind: str) -> bool:
    """channel 是否形如 <pf>:<kind>:... （pf = feishu 或 lark）。

    kind 应含尾部冒号，如 'group:' / 'dm:'。
    """
    return any(
        channel.startswith(f"{pf}{kind}")
        for pf in _FEISHU_PREFIXES
    )


def _strip_feishu_prefix(channel: str, *, kind: str) -> str:
    """剥离飞书平台前缀 + kind 段，返回剩余 id 段。

    kind 应含尾部冒号（'group:' / 'dm:'）。同时认 feishu/lark 前缀。
    """
    for pf in _FEISHU_PREFIXES:
        marker = f"{pf}{kind}"
        if channel.startswith(marker):
            return channel[len(marker):]
    return channel


def _channel_has_raw_suffix(channel: str, suffix: str) -> bool:
    """channel 是否形如 <pf>:<suffix>（如 feishu:oc_xxx）——用于 reply context 直接匹配。"""
    return channel.endswith(suffix) and _is_feishu_channel(channel) and channel.count(":") == 1


def _resolve_chat_id(short_or_full: str) -> str:
    """通用短码→完整 ID 补全。模型传 chat_id 时可能给的是 prompt 里的短码
    (oc_5ff7967bf5… / ou_eb5083…)，本函数负责还原成完整 ID 给飞书 API。

    对 oc_(群) 和 ou_(私聊 open_id) 一视同仁——补全是通用机制，不分通道。
    匹配策略（依次尝试）：
      1) 已是完整 ID（>= 32 字符）→ 透传
      2) 当前实例的 reply context（group/dm 上下文）反查前缀匹配
      3) 全局 reply context 变量反查
      4) contacts DB：遍历 platform_ids 找前缀匹配（覆盖 ou_ 私聊）
    失败 → 返回原值，让飞书报 invalid receive_id，便于排查。
    """
    if not short_or_full:
        return ""
    candidate = short_or_full.strip()
    if len(candidate) >= 32:
        return candidate
    needle = candidate.rstrip("…")
    if not needle:
        return candidate

    # (2) 当前实例 reply context
    iid = _get_instance_id_for_context()
    for full_chat in (_REPLY_CONTEXT.get(iid) or {}).values():
        if full_chat and full_chat.startswith(needle):
            return full_chat
    # (3) 全局 reply context 变量
    global _DM_REPLY_CHAT_ID, _GROUP_REPLY_CHAT_ID
    for full_chat in [_DM_REPLY_CHAT_ID or "", _GROUP_REPLY_CHAT_ID or ""]:
        if full_chat and full_chat.startswith(needle):
            return full_chat
    # (4) contacts DB：ou_/oc_ 通用前缀匹配（私聊补全从此覆盖）
    try:
        from domain.contacts import list_contacts
        for c in list_contacts() or []:
            for p in (c.get("platform_ids") or []):
                if p.get("platform") == "feishu":
                    pid = (p.get("platform_id") or "").strip()
                    if pid.startswith(needle):
                        return pid
    except Exception as exc:
        logger.debug("chat_id resolve via contacts failed: %s", exc)
    return candidate  # 无法解析，按原值由飞书报错提示


def _feishu_receive_id_type(receive_id: str) -> str:
    """按 ID 前缀识别飞书 receive_id_type。

    飞书 ID 规范：
      ou_  → open_id
      oc_  → chat_id（群/单聊 chat 都用这个）
      on_  → union_id
      其他 → 默认 open_id（最宽松假设）
    """
    if not receive_id:
        return "open_id"
    if receive_id.startswith("ou_"):
        return "open_id"
    if receive_id.startswith("oc_"):
        return "chat_id"
    if receive_id.startswith("on_"):
        return "union_id"
    return "open_id"


def _explain_feishu_send_failure(resp: dict, channel: str, receive_id: str) -> str:
    """把飞书 IM 消息发送的错误返回翻译成模型可 actionable 的诊断。

    飞书的 msg 是面向开发者的（如 "invalid receive_id"），模型读不出根因，
    会不断切换 chat_id / kind 重试也救不回来。这里按 code/msg 关键词给出
    下一步建议：换 chat / 用其他 chat_id / 沉默退出 / 等接口恢复。
    """
    code = resp.get("code")
    msg = resp.get("msg") or ""
    raw = f"feishu code={code}, msg={msg}"

    # code 230002: chat not exist / bot not in chat
    # 关键词 "invalid receive_id" 历史上=bot 不在该群/chat_id 失效
    if code in (230002, 230009) or "invalid receive_id" in msg.lower():
        return (
            f"{raw} | 我（这个 bot）不在 chat_id={receive_id[:16]}… 里，"
            "或该 chat 已失效。请改用 sense_conversation 查看我真实在的 chat，"
            "别再用当前 channel。"
        )
    # code 99991663 / 99991668 等 token/permission 类
    if code and 99991000 <= code <= 99992000:
        return (
            f"{raw} | 飞书 token/权限临时异常，短期重试或暂不发送；"
            "如需静默可调 rest()。"
        )
    # code 11200 系列：消息被审计/风控
    if code and 11200 <= code <= 11299:
        return (
            f"{raw} | 消息触发了飞书内容合规策略。检查 text 是否含敏感词或过长。"
        )
    # 兜底
    return raw


# ──────────────────────────────── send_message ────────────────────────────────

# 全局变量：存储群聊回复上下文（备用）
# 多实例隔离的回复上下文：每个 instance 维护自己的 group/dm chat_id
_REPLY_CONTEXT: dict[str, dict[str, str]] = {}  # instance_id -> {group, dm, platform, wechat_context_token}

# 全局 mirror —— 任何线程可读可写，不依赖 ContextVar 跨线程语义
# handler._route_to_life (子线程) 写，send_message (agent 主线程) 读
_CURRENT_INSTANCE_ID: str = ""


def _set_current_instance_id_mirror(iid: str) -> None:
    """供 handler 调：记住当前进程在处理哪个实例。"""
    global _CURRENT_INSTANCE_ID
    _CURRENT_INSTANCE_ID = iid or ""

_GROUP_REPLY_CHAT_ID = None
_DM_REPLY_CHAT_ID = None


def _get_instance_id_for_context() -> str:
    try:
        from infrastructure.config import get_app_instance_id
        return get_app_instance_id() or "_default"
    except Exception:
        return "_default"


def set_group_reply_context(chat_id: str) -> None:
    """设置群聊回复上下文（由 wake_digital_life 调用）。"""
    global _GROUP_REPLY_CHAT_ID
    _GROUP_REPLY_CHAT_ID = chat_id
    iid = _get_instance_id_for_context()
    _REPLY_CONTEXT.setdefault(iid, {})["group"] = chat_id
    logger.info("set_group_reply_context: instance=%s chat_id=%s", iid[:8], chat_id)


def set_dm_reply_context(chat_id: str) -> None:
    """设置私聊回复上下文（飞书 _route_to_life 调用）。"""
    global _DM_REPLY_CHAT_ID
    _DM_REPLY_CHAT_ID = chat_id
    iid = _get_instance_id_for_context()
    _REPLY_CONTEXT.setdefault(iid, {})["dm"] = chat_id
    logger.info("set_dm_reply_context: instance=%s chat_id=%s", iid[:8], chat_id)


def _get_group_reply_chat_id() -> str:
    iid = _get_instance_id_for_context()
    return (_REPLY_CONTEXT.get(iid) or {}).get("group") or _GROUP_REPLY_CHAT_ID


def _get_dm_reply_chat_id() -> str:
    iid = _get_instance_id_for_context()
    return (_REPLY_CONTEXT.get(iid) or {}).get("dm") or _DM_REPLY_CHAT_ID


def _handle_send_message(args: Dict[str, Any], **context) -> str:
    """把消息发给对方 — 数字生命唯一的对外表达通道。

    channel 参数（字符串或数组）：同一 text 依次发到目标通道；传数组即
    多通道扇出（如语音说一句 + 飞书留文字版）。任何一路被发送前拦截
    （未读消息/未看通道）→ 全部中止（拦截语义是"回复过时，重写"，
    继续发没有意义）；普通发送失败不影响其他通道。

    发送流程（每一路）：
      1. 发送前拦截（communication.check_before_send）— 检查未读消息
      2. 通道直发（飞书 API 直连 / 语音合成 / 群广播）
      3. 发送成功 → 记录到 SENT_LOG + 设置 awaiting_reply 闹钟
    """
    raw_targets = args.get("channel")
    if isinstance(raw_targets, str):
        targets = [raw_targets.strip()] if raw_targets.strip() else []
    elif isinstance(raw_targets, list):
        targets = [str(c or "").strip() for c in raw_targets if str(c or "").strip()]
    else:
        targets = []
    # format 归一在扇出之前做一次（007 契约 §2）：非法取值回 text 并带
    # format_note；归一值写回 args，各通道分支拿到的就是干净值
    from domain.messages.rich_content import normalize_format

    _fmt, _fmt_note = normalize_format(args.get("format"))
    args = dict(args)
    args["format"] = _fmt
    if len(targets) <= 1:
        # 单通道原路径（空 channel → 走失败-附候选清单路径）
        return _express_one(args, targets[0] if targets else "", **context)

    # 多通道扇出：依次发；拦截即全部中止（拦截有事件消费副作用）
    results: list[dict] = []
    for i, ch in enumerate(targets):
        per_args = dict(args)
        per_args["channel"] = ch
        out = _express_one(per_args, ch, **context)
        try:
            parsed = json.loads(out) if isinstance(out, str) else dict(out)
        except Exception:
            parsed = {"raw": out}
        # 被拦截（sent=False 且带拦截语义）→ 中止剩余通道，保留拦截上下文
        if parsed.get("sent") is False and (
            parsed.get("recent_chat_log") or parsed.get("result_summary")
        ):
            parsed.setdefault("aborted_channels", targets[i + 1:])
            return _j(parsed)
        results.append(parsed)

    ok = [r for r in results if r.get("sent")]
    return _j({
        "sent": bool(ok),
        "multi": True,
        "format": _fmt,
        **({"format_note": _fmt_note} if _fmt_note else {}),
        "results": results,
        "result_summary": (
            f"已发送到 {len(ok)}/{len(results)} 个通道"
            if ok else "全部通道发送失败"
        ),
    })


def _read_instance_feishu_secret() -> str:
    """从当前实例 apps/<iid>/config/secrets.env 解析 FEISHU_APP_SECRET（不经过 os.environ）。

    修复 #3627：os.environ 是 master 进程级共享的，多实例交错唤醒时被 FORCED_ENV_KEYS
    反复覆盖（最后唤醒者赢）。发送方与 app_id 必须同实例配对，直接读文件绕开共享 env。
    """
    try:
        from infrastructure.config import get_project_root, get_app_instance_id
        iid = get_app_instance_id()
        if not iid:
            return ""
        secrets_path = get_project_root() / "apps" / iid / "config" / "secrets.env"
        if not secrets_path.exists():
            return ""
        for line in secrets_path.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if s.startswith("FEISHU_APP_SECRET="):
                return s.split("=", 1)[1].strip().strip('"').strip("'")
    except Exception:
        pass
    return ""


def _resolve_secret_for_env_app_id(app_id: str) -> str:
    """env 兜底配对读取（B根治 #3627, 2026-09-18）。

    共享 os.environ 里 FEISHU_APP_SECRET 被 FORCED_ENV_KEYS 末写者覆盖、
    FEISHU_APP_ID 却是 setdefault 首写者粘住——两个 key 可能来自不同实例，
    直接拼凑即 app_id(A)+secret(B) 错配（飞书 40013）。
    这里按 env 里的 app_id 反查归属实例（apps/*/config/app.yaml），从该实例
    secrets.env 读 secret，保证身份配对。查不到归属/读不到 → ""（调用方
    落回旧 env 行为，单实例部署语义不变）。
    """
    if not app_id:
        return ""
    try:
        import yaml as _yaml
        from infrastructure.config import get_project_root
        apps_dir = get_project_root() / "apps"
        if not apps_dir.is_dir():
            return ""
        for app_cfg in apps_dir.glob("*/config/app.yaml"):
            try:
                cfg = _yaml.safe_load(app_cfg.read_text(encoding="utf-8")) or {}
                channels = cfg.get("channels") or {}
                feishu = channels.get("feishu") or {} if isinstance(channels, dict) else {}
                owner_app_id = (feishu.get("app_id") or "").strip() if isinstance(feishu, dict) else ""
                if owner_app_id != app_id:
                    continue
                secrets_path = app_cfg.parent / "secrets.env"
                if not secrets_path.exists():
                    continue
                for line in secrets_path.read_text(encoding="utf-8", errors="replace").splitlines():
                    s = line.strip()
                    if s.startswith("FEISHU_APP_SECRET="):
                        return s.split("=", 1)[1].strip().strip('"').strip("'")
            except Exception:
                continue
    except Exception:
        pass
    return ""


# ──────────────────────── 附件发送（飞书文件消息，2026-09-22 zhp 拍板） ────────────────────────
# send_message 的 attachments 参数底层实现：文本发完后逐个上传本地文件
# (im/v1/files) + 发 file 消息。通道能力差异（微信/语音不支持附件）在
# _express_one 分支层报错给 agent，不进这里。

_FEISHU_FILE_TYPE_BY_EXT = {
    "pdf": "pdf", "doc": "doc", "docx": "doc",
    "xls": "xls", "xlsx": "xls", "csv": "stream",
    "txt": "stream", "md": "stream", "json": "stream", "log": "stream",
    "mp3": "opus", "m4a": "opus", "wav": "opus", "amr": "opus", "opus": "opus",
}
# 图片不走 files/opus（2026-11-10 zhp 报"发图飞书 2300"根因：png 曾被映射成
# opus 语音类型上传+file 消息发送=类型不匹配）——图片走 im/v1/images 拿
# image_key + msg_type=image，飞书端才有图片渲染
_FEISHU_IMAGE_EXTS = {"png", "jpg", "jpeg", "gif", "webp", "bmp"}


def _normalize_attachment_list(raw) -> list[str]:
    """attachments 参数规范化：str→[str]，list[str]去重保序。非法项丢弃。"""
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    seen, out = set(), []
    for it in raw:
        s = str(it or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _json_inject(out: str, key: str, value) -> str:
    """把字段塞进 handler 返回的 JSON 字符串；非 JSON（纯文本报错）时改包一层。"""
    try:
        obj = json.loads(out) if isinstance(out, str) else dict(out)
        obj[key] = value
        return json.dumps(obj, ensure_ascii=False)
    except Exception:
        return json.dumps({"raw": out, key: value}, ensure_ascii=False)


def _send_feishu_file_messages(
    app_id: str, app_secret: str, receive_id: str, files: list[str]
) -> list[dict]:
    """同步上传并发送飞书 file 消息。返回逐文件结果（不抛异常）。"""
    import httpx
    from pathlib import Path as _P

    results: list[dict] = []
    if not (app_id and app_secret and receive_id and files):
        return [
            {"file": f, "ok": False, "error": f"内部参数缺失(receive_id={receive_id[:12]}…)"}
            for f in files
        ]
    try:
        tr = httpx.post(
            "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
            json={"app_id": app_id, "app_secret": app_secret}, timeout=15)
        token = tr.json().get("tenant_access_token", "")
    except Exception as e:
        return [{"file": f, "ok": False, "error": f"取 token 异常: {e}"} for f in files]
    if not token:
        return [{"file": f, "ok": False, "error": "failed to get token"} for f in files]
    headers = {"Authorization": f"Bearer {token}"}
    for f in files:
        fp = _P(f).expanduser()
        entry: dict = {"file": f}
        try:
            if not fp.is_file():
                # 落日志（2026-12-14：此前只进回执不打日志、不发 HTTP——12-14
                # 上午附件 0/2 判案时零痕迹，只能靠回执反推模型记错文件名）
                logger.warning("feishu file send: 文件不存在 file=%r", f)
                entry.update(ok=False, error=f"文件不存在: {fp}")
                results.append(entry)
                continue
            size = fp.stat().st_size
            if size > 30 * 1024 * 1024:
                entry.update(ok=False, error=f"{size}B 超飞书 30MB 上限")
                results.append(entry)
                continue
            ext = fp.suffix.lower().lstrip(".")
            with fp.open("rb") as fh:
                if ext in _FEISHU_IMAGE_EXTS:
                    # 图片：im/v1/images（image_type=message）拿 image_key → image 消息
                    up = httpx.post(
                        "https://open.feishu.cn/open-apis/im/v1/images",
                        headers=headers,
                        data={"image_type": "message"},
                        files={"image": (fp.name, fh)}, timeout=60)
                    ud = up.json()
                    if ud.get("code") != 0:
                        entry.update(ok=False, error=f"图片上传失败 code={ud.get('code')} {ud.get('msg')}")
                        results.append(entry)
                        continue
                    file_key = (ud.get("data") or {}).get("image_key", "")
                    msg_type, content_key = "image", "image_key"
                else:
                    # 非图片：im/v1/files（file_type 按扩展名，音频=opus）→ file 消息
                    ftype = _FEISHU_FILE_TYPE_BY_EXT.get(ext, "stream")
                    up = httpx.post(
                        "https://open.feishu.cn/open-apis/im/v1/files",
                        headers=headers,
                        data={"file_type": ftype, "file_name": fp.name},
                        files={"file": (fp.name, fh)}, timeout=60)
                    ud = up.json()
                    if ud.get("code") != 0:
                        entry.update(ok=False, error=f"上传失败 code={ud.get('code')} {ud.get('msg')}")
                        results.append(entry)
                        continue
                    file_key = (ud.get("data") or {}).get("file_key", "")
                    msg_type, content_key = "file", "file_key"
            mr = httpx.post(
                "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=chat_id",
                headers={**headers, "Content-Type": "application/json"},
                json={"receive_id": receive_id, "msg_type": msg_type,
                      "content": json.dumps({content_key: file_key})}, timeout=15)
            md_ = mr.json()
            if md_.get("code") != 0:
                entry.update(ok=False, error=f"发送失败 code={md_.get('code')} {md_.get('msg')}")
            else:
                entry.update(ok=True, msg_id=(md_.get("data") or {}).get("message_id", ""))
        except Exception as e:
            entry.update(ok=False, error=f"异常: {e}")
        results.append(entry)
    return results


def _md_attach_merge(text: str, fmt: str, attach_files: list) -> list:
    """R-MarkdownImages（007 US2/T028）：markdown 源码里的本机图片并入附件清单
    （按 path 去重，围栏内/http(s) 不取——local_image_paths 管）。只语音/群两路
    生效（T028 契约）；飞书走 image_key 内联（T047），不在此合并以免双发。"""
    if (fmt or "text") != "markdown" or not text:
        return attach_files
    try:
        from domain.messages.rich_content import local_image_paths

        seen = {str(p) for p in attach_files}
        merged = list(attach_files)
        for p in local_image_paths(text):
            if p and p not in seen:
                seen.add(p)
                merged.append(p)
        return merged
    except Exception:
        logger.debug("markdown local-image pickup failed", exc_info=True)
        return attach_files


def _with_format_note(out: str, note: str | None) -> str:
    """回执注入 format_note（007 契约 §2：非法取值归 text 时必须说实话）。"""
    if not note:
        return out
    try:
        d = json.loads(out) if isinstance(out, str) else dict(out)
    except Exception:
        return out
    if isinstance(d, dict):
        d["format_note"] = note
        return _j(d)
    return out


def _express_one(args: Dict[str, Any], channel: str, **context) -> str:
    """单通道发送（原 _handle_send_message 主体）。"""
    logger.info("send_message CALLED: text=%s, channel=%s",
                args.get("text", "")[:50], channel)
    # 显式 import os（函数顶部）；之前在 try 内 import, line 465 提前调 os.getenv 触发
    # UnboundLocalError。把 import 移到这里，所有 os 用法都被绑定。
    import os
    text = (args.get("text") or "").strip()
    # attachments：本地文件附件路径列表（飞书通道支持；微信/语音不支持会报错给 agent）
    _attach_files = _normalize_attachment_list(args.get("attachments"))
    # format（007 切片A 作者契约）：归一收口 rich_content。T020（schema 参数
    # 暴露）随 US1，但群/语音分支先吃归一值——内部接线不欠账。
    from domain.messages.rich_content import normalize_format

    _fmt, _fmt_note = normalize_format(args.get("format"))
    # channel 优先取扇出层传入的值（多通道时每轮不同），args 里的作 fallback
    channel = channel or args.get("channel") or ""
    if isinstance(channel, list):
        channel = channel[0] if channel else ""
    channel = channel.strip()
    # ⚠ awaiting_reply 参数解析
    # 模型用 wait_reply 显式表达意图: "auto" / "none" / 数字分钟数
    # 三种值:
    #   "auto" (默认): 系统自动判断——私聊等5min; 群聊@了真人等5min; 群聊没@真人不等
    #   "none": 明确不等(同步信息/通知类, 不需要回复)
    #   数字(N): 明确等N分钟(1-15)
    wait_reply_raw = str(args.get("wait_reply", "auto")).strip().lower()
    if wait_reply_raw in ("none", "no", "false", "0"):
        wait_minutes = 0
    elif wait_reply_raw in ("auto", ""):
        wait_minutes = -1  # 哨兵: 表示需要走自动策略(下面 channel 确定后判定)
    else:
        try:
            wait_minutes = max(0, min(int(wait_reply_raw), 15))
        except ValueError:
            wait_minutes = -1  # 解析失败 fallback to auto

    # mention 名单：模型在 text 里写 "@名字"，下面自动 @ 转换按 contacts 解析回填
    mention_user_ids: list[str] = []

    # 自动 @ 转换：扫 text 里的 "@<displayName>"，按 contacts 表里 kind=human/bot
    # 的 contact name 匹配 → 替换为 <at user_id="ou_xxx"></at> 标签
    # 模型只需要在 text 里写"@zero 看看这个"，不用记 open_id 也能命中
    try:
        from domain.contacts import list_contacts
        from infrastructure.config import get_instance_display_name
        my_display = (get_instance_display_name() or "").strip().lower()
        all_contacts = list_contacts() or []
        # 按 name 长度倒序匹配，避免"@小张"被"@张"先命中
        named = sorted(
            [c for c in all_contacts if (c.get("name") or "").strip()],
            key=lambda c: len(c["name"]),
            reverse=True,
        )
        for c in named:
            cname = c["name"]
            # @name 形式（带 @ 前缀，更明确）
            mention_target = f"@{cname}"
            if mention_target not in text:
                continue
            # 跳过自己（不让 bot @ 自己 — 会自循环）
            if cname.lower() == my_display:
                continue
            # 找平台 ID（暂只支持 feishu）
            feishu_ids = [p["platform_id"] for p in (c.get("platform_ids") or [])
                          if p.get("platform") == "feishu" and (p.get("platform_id") or "").startswith("ou_")]
            if not feishu_ids:
                continue
            ou = feishu_ids[0]
            at_tag = f'<at user_id="{ou}"></at>'
            text = text.replace(mention_target, at_tag)
            if ou not in mention_user_ids:
                mention_user_ids.append(ou)
            logger.info("auto-mention: replaced @%s → %s", cname, ou[:12])
    except Exception as exc:
        logger.debug("auto-mention scan failed: %s", exc)

    if not text:
        return registry.tool_error("text is required")

    # ─── chat_id vs channel 解析（2026-11-10 zhp 定案：channel 是唯一目标权威）───
    #   - 显式 channel → 直接按它发送（chat_id 同时给值时被忽略，仅记日志）
    #   - 只给 chat_id（兼容层：oc_/ou_ 短码或通道形 ID）→ 内部归一成 channel
    #   - 都不给 / default 模糊标记 → 发送失败（必填报错 + 候选清单），绝不猜目标

    # 补全是通用机制：channel 形式里嵌入的短码 ID 也要补全（之前只有 chat_id 参数走补全，
    # 模型写 feishu:dm:ou_eb5083… 时短码会被原样发给飞书触发 invalid receive_id）。
    # 形如 <平台>:<kind>:<id> → 取 <id> 过 _resolve_chat_id，重组回 feishu: 前缀
    # （同时认历史遗留的 lark: 前缀，归一输出统一用 feishu:）。
    if _is_feishu_channel(channel) and channel.count(":") >= 2:
        _parts = channel.split(":", 2)
        _id = _parts[2].strip()
        if _id:
            channel = f"feishu:{_parts[1]}:" + _resolve_chat_id(_id)

    if not channel:
        # ── chat_id/channel 必填制（2026-09-24 定稿，三起误发事故根治；
        # 2026-11-10 zhp 二次收紧："为空的时候，甚至应该发送失败"——语音
        # 唤醒兜底、voice:default 等全部隐式解析通道一并取消，没有任何
        # 猜目标路径。报错 + 候选清单，模型必须显式给 channel 再发）──
        _win = _guess_target_windows()
        return _j({
            "sent": False,
            "channel": "",
            "text": text,
            "error": (
                "channel 必填（本次留空已拦截，未发送）。"
                "猜我想发的窗口：\n" + _win["lines"] + "\n"
                "→ 把目标通道 ID（如 customer:x_voice / app:group:<gid> / "
                "feishu:dm:ou_xxx）复制进 channel 参数再发。"
            ),
            "candidates": _win["candidates"],
        })

    # 模糊 default 标记同样拦截（2026-11-10 收紧：voice:default 自动归一
    # 例外取消——能发出去的通道必须由模型显式点名）。
    if channel in ("lark:default", "feishu:default", "wechat:default", "voice:default"):
        _win = _guess_target_windows()
        return _j({
            "sent": False,
            "channel": channel,
            "text": text,
            "error": (
                "channel=" + channel + " 是模糊目标（default 标记），已拦截。"
                "猜我想发的窗口：\n" + _win["lines"] + "\n"
                "→ 用显式通道 ID（channel=customer:x_voice / app:group:<gid> / "
                "feishu:group:oc_xxx）再发。"
            ),
            "candidates": _win["candidates"],
        })

    # ── awaiting_reply 自动策略(在 channel 确定后, mention 解析完) ──
    # wait_minutes=-1 表示模型选了 "auto", 需要根据通道+@情况自动判定
    if wait_minutes == -1:
        is_dm = ":dm:" in channel or channel.split(":")[-1].startswith("ou_")
        mentioned_specific = bool(mention_user_ids)
        if is_dm or mentioned_specific:
            wait_minutes = 5  # 私聊 或 群聊@真人 → 等5min
        else:
            wait_minutes = 0  # 群聊没@真人 → 不等
        logger.info("send_message: awaiting_reply auto → %dmin (dm=%s, @human=%s)",
                     wait_minutes, is_dm, mentioned_specific)

    # ── 发送前校验（通道已 100% 确定，此刻执行顺序：先未读消息，再目标通道是否查看过）──
    # 从已解析 channel 反解目标 chat_id（形如 lark:group:oc_xxx → oc_xxx）。
    target_chat_id = ""
    try:
        if channel.count(":") >= 2 and not channel.split(":", 2)[2].strip().lower() == "default":
            target_chat_id = channel.split(":", 2)[2].strip()
    except Exception:
        target_chat_id = ""
    try:
        from domain.lifecycle.communication import check_before_send
        # session_id 形参从未在本作用域定义（开源底版遗留）——此前每次
        # NameError 被 except 吞掉，这道发送关卡整体静默失效。关卡本就
        # 不依赖 session（缺省 ""），去掉假实参让关卡真正执行。
        block = check_before_send(text, target_chat_id=target_chat_id)
        if block:
            return _j(block)
    except Exception:
        pass

    # ── 群聊通道（app:group:<gid>）发送路径 —— 2026-11-06 zhp：群=通道 ──
    # 复刻单聊通道逻辑：自己账本记 out；其余成员经通道统一入口
    # submit_voice_channel_message 广播（落账 chat_type=group + message 事件唤醒）。
    if channel.startswith("app:group:"):
        return _with_format_note(
            _send_app_group(channel, text,
                            _md_attach_merge(text, _fmt, _attach_files), fmt=_fmt),
            _fmt_note)

    # ── WeChat (ClawBot) 发送路径 —— 按 channel 前缀分发 ──
    if channel.startswith("wechat:"):
        # R-WeChat（007 契约 §4/T049）：markdown 在读凭证与 context_token
        # 之前直接拒绝——不联网、不碰密钥，回执明确"不送达"
        if _fmt != "text":
            return _j({
                "sent": False,
                "channel": channel,
                "format": _fmt,
                "not_sent_reason": "format_unsupported",
                "error": "wechat 通道只支持纯文本（format=text），Markdown 不会送达。"
                         "请去掉 format=markdown 后重发。",
            })
        _out = _send_wechat_clawbot(channel, text, context, mention_user_ids)
        if _attach_files:
            _out = _json_inject(_out, "attachments_error",
                                "wechat 通道暂不支持附件，未发送: " + "; ".join(_attach_files)
                                + "。请改走飞书通道(chat_id=oc_xxx)。")
        return _out

    # ── 语音输出路径（本地 TTS 播放，不依赖飞书）──
    # 通道判定走 is_voice_channel（2026-11-05 zhp 通道抽象：channel=通道 ID，
    # customer:*_voice 即语音通道；类型是通道属性，不再要求 voice: 前缀）
    from domain.messages import is_voice_channel

    if is_voice_channel(channel):
        # 附件与群聊/飞书一致（2026-11-10 zhp：通道差异工具内化，agent 无感）——
        # 登记账本+落账 attachments_json→对话窗口附件卡；TTS 只念文字。
        return _with_format_note(
            _send_voice_local(channel, text, context, mention_user_ids,
                              attach_files=_md_attach_merge(text, _fmt, _attach_files),
                              fmt=_fmt),
            _fmt_note)

    
# Send via feishu direct API (primary path)
    sent = False
    err = None
    # 分段发送统计（仅飞书工具直发路径会填；其它路径保持 None 兼容老契约）
    segments_sent: int | None = None
    segments_total: int | None = None
    # 附件结果（飞书路径且文本发送成功才填；其余 None）
    _attach_results: list[dict] | None = None
    # 私聊路径的默认目标：仅用当前实例自己的回复上下文（DM/group），不读全局 FEISHU_FALLBACK。
    # 全局值跨实例串味（alpha 会拿 zero 的 chat 撞 cross app）。找不到时留空，
    # 由闭包内的 DM 分支按 channel 显式失败（提示模型用 sense_contacts 查 ID）。
    FEISHU_CHAT_ID = _get_dm_reply_chat_id() or _get_group_reply_chat_id()
    try:
        import httpx
        import os

        # 优先从 apps/{instance_id}/config/app.yaml 读飞书凭证（channels.feishu.*）
        # 多实例共享进程时 env 是 Zero 启动时填的，Alpha 不能复用
        app_id = ""
        app_secret = ""
        try:
            from pathlib import Path as _P
            import yaml as _yaml
            from infrastructure.config import get_project_root, get_app_instance_id
            iid = get_app_instance_id()
            if iid:
                cfg_path = get_project_root() / "apps" / iid / "config" / "app.yaml"
                if cfg_path.exists():
                    cfg = _yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
                    channels = cfg.get("channels") or {}
                    feishu = channels.get("feishu") or {} if isinstance(channels, dict) else {}
                    app_id = (feishu.get("app_id") or "").strip() if isinstance(feishu, dict) else ""
                    # app_secret 直接从本实例 config/secrets.env 文件解析（A档修复 9/18，zhp 拍板各自读取）。
                    # 不再走 os.getenv：FORCED_ENV_KEYS 在 scheduler 每次唤醒时强制覆盖共享进程 env，
                    # 多实例交错活跃时 env 里是"最后被唤醒实例"的 secret → 我的 app_id + 他的 secret = 凭证错配。
                    # get_app_instance_id 走 ContextVar（asyncio 任务隔离），与 app_id 同源同实例，无竞态。
                    app_secret = _read_instance_feishu_secret() or ""
        except Exception:
            pass
        # 兜底 env（单实例部署不受竞态影响，保持兼容）。
        # B根治：env 里 app_id（首写者粘住）与 secret（FORCED 末写者覆盖）可能
        # 来自不同实例——凭 app_id 反查归属实例文件读 secret，先配对再兜底。
        if not app_id:
            app_id = os.getenv("FEISHU_APP_ID") or os.getenv("LARK_APP_ID") or ""
        if not app_secret:
            app_secret = (
                _resolve_secret_for_env_app_id(app_id)
                or os.getenv("FEISHU_APP_SECRET")
                or os.getenv("LARK_APP_SECRET")
                or ""
            )
        if app_id and app_secret:
            logger.info("send_message: using feishu credentials app_id=%s (instance=%s)",
                        app_id[:12], _get_instance_id_for_context()[:8])
            _token_url = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
            _msg_url = "https://open.feishu.cn/open-apis/im/v1/messages"
            # 飞书 text 消息字符上限（与 FeishuAdapter.capabilities.max_text_length 对齐，
            # 见 interfaces/ingress/feishu.py:96）。超长→分段发送而非静默截断。
            FEISHU_MAX_LEN = 4000

            # Outer-scope state shared with _send_feishu_direct — values needed
            # after run_async returns for the fan-out path. Closure-internal
            # assignment pattern (without ``nonlocal``) used to silently fail
            # NameError when fan-out code read them.
            target_chat = ""
            routed_id = ""
            send_text = text
            # 真实的 chat 类型（dm/group），由 _send_feishu_direct 内部 _真实_ 决定后写入。
            # 写 conversation_log 必须用这个，不能凭 channel 字符串推断——
            # 因为 line 626-630 会把 lark:dm:oc_xxx 重写成 lark:group:oc_xxx，
            # 导致 conversation_log 把私聊全部误标为 group（污染 social_context）。
            real_chat_type = "dm"

            async def _send_segments_in_loop(
                segments: list[str],
                post_one,
                asyncio_mod,
            ) -> tuple[bool, str | None, int, int]:
                """循环发送多段文本：保留已成功段，部分成功即 True。

                Args:
                    segments: 已切好段的文本列表（split_text_for_send 产物）。
                    post_one: async callable(seg) -> (ok: bool, err: str | None)。
                    asyncio_mod: asyncio 模块（用于 sleep；外层注入避免重复 import 查找）。

                Returns:
                    (any_sent, first_err, sent_count, total)
                """
                sent_count = 0
                first_err: str | None = None
                for idx, seg in enumerate(segments):
                    try:
                        ok, e = await post_one(seg)
                    except Exception as exc:
                        # 单段异常：记录但不中断，继续后续段（保留已发段）
                        logger.warning(
                            "send_message feishu: segment %d/%d exception: %s",
                            idx + 1, len(segments), exc,
                        )
                        ok, e = False, str(exc)
                    if ok:
                        sent_count += 1
                    elif first_err is None:
                        first_err = e
                    # 段间适度等待，避免触发飞书发消息 QPS 限制；末段不 sleep
                    if idx < len(segments) - 1:
                        await asyncio_mod.sleep(0.2)
                return sent_count > 0, first_err, sent_count, len(segments)

            FEISHU_MD_MAX_BYTES = 29 * 1024
            # 富文本 30KB 请求体上限（官方 create 页原文「卡片消息、富文本消息
            # 请求体最大不能超过 30 KB」），留 ~1KB 给 JSON 包装与转义余量

            async def _feishu_upload_image(c, token, path: str) -> str:
                """本机图片 → im/v1/images 换 image_key（007 US7/T047）。

                image_type 固定 message（飞书枚举）；缺文件/上传失败返回 ""，
                由调用方退化为文字占位（路径对飞书读者无意义）。"""
                from pathlib import Path as _Path

                try:
                    p = _Path(path).expanduser()
                    if not p.is_file():
                        return ""
                    r = await c.post(
                        "https://open.feishu.cn/open-apis/im/v1/images",
                        headers={"Authorization": f"Bearer {token}"},
                        data={"image_type": "message"},
                        files={"image": (p.name, p.read_bytes(),
                                         "application/octet-stream")},
                    )
                    rd = r.json()
                    return (rd.get("data") or {}).get("image_key") or ""
                except Exception:
                    logger.debug("feishu image upload failed: %s", path,
                                 exc_info=True)
                    return ""

            async def _send_feishu_markdown(c, token):
                """R-Feishu（007 US7/T047）：markdown → post + 单 ``md`` 段投影。

                本机图传 im/v1/images 换 image_key 后内联；外部图退化为链接
                （FR-027：外图不上传不内嵌）；按块切 30KB（围栏外空行切，
                单块超限报错不切）；沿用 _send_segments_in_loop 部分成功语义。
                账本/群聚合仍记原始 md（image_key 是飞书内部句柄，不外泄）。
                text 路径一字不动（R-TextUnchanged——本函数只在 fmt=markdown 进入）。
                """
                import asyncio as _aio
                import re as _re_md
                from domain.contacts import lookup_chat, lookup_name
                from interfaces.ingress.markdown_post import (
                    build_markdown_post,
                    external_images_to_links,
                    split_markdown_blocks,
                )

                nonlocal target_chat, send_text, real_chat_type

                # ── 目标判定（与 text 路径同源规则，含 dm:oc_ → 群重写）──
                _gctx = _get_group_reply_chat_id()
                _is_group = (
                    _channel_has_prefix(channel, "group:")
                    or (bool(_gctx) and _channel_has_raw_suffix(channel, f"{_gctx}"))
                )
                if not _is_group and _channel_has_prefix(channel, "dm:"):
                    _tail = _strip_feishu_prefix(channel, kind="dm:").strip()
                    if _tail.startswith("oc_"):
                        _is_group = True
                if _is_group:
                    target_chat = (_strip_feishu_prefix(channel, kind="group:").strip()
                                   if _channel_has_prefix(channel, "group:") else _gctx)
                    try:
                        _reg = lookup_chat(target_chat) or {}
                        real_chat_type = _reg.get("type") or (
                            "group" if target_chat == (_gctx or "") else "dm")
                    except Exception:
                        real_chat_type = "group" if target_chat == (_gctx or "") else "dm"
                    _receive_type = "chat_id"
                else:
                    target_chat = FEISHU_CHAT_ID
                    _rid = ""
                    if _channel_has_prefix(channel, "dm:"):
                        _rid = _strip_feishu_prefix(channel, kind="dm:").strip()
                    elif target_chat:
                        _rid = target_chat
                    if not _rid:
                        return False, (
                            "私聊发送需要 ou_xxx(open_id) 或 oc_xxx(chat_id)，但我没填且无 DM 上下文。"
                            "用 sense_contacts 查看联系人拿到 ou_xxx 后，"
                            "调 send_message(text, channel='feishu:dm:ou_xxx') 再发。"
                        ), 0, 0
                    target_chat = _rid
                    _receive_type = _feishu_receive_id_type(_rid)
                    real_chat_type = "dm"

                # ── md 源准备 ──
                md_src = text
                if _is_group:
                    # mention 前缀与 text 路径同规则（text 里已有的 ou_ 不重复 @）
                    _ats = set(_re_md.findall(
                        r'<at user_id="(ou_[a-zA-Z0-9_-]+)"></at>', text))
                    _prep = [ou for ou in mention_user_ids if ou not in _ats]
                    if _prep:
                        md_src = " ".join(
                            f'<at user_id="{ou}"></at>' for ou in _prep) + " " + md_src
                    # md 标签的 @ 语法是 <at id="ou_xxx">（官方 markdown 组件示例）
                    md_src = _re_md.sub(
                        r'<at user_id="(ou_[a-zA-Z0-9_-]+)"></at>',
                        r'<at id="\1"></at>', md_src)
                else:
                    # 私聊剥 <at>（沿用 text 路径语义：命中显示名，否则删干净）
                    def _strip_md_at(m):
                        n = lookup_name("feishu", m.group(1))
                        return f"@{n}" if n else ""
                    md_src = _re_md.sub(
                        r'<at (?:user_)?id="(ou_[a-zA-Z0-9_-]+)"></at>',
                        _strip_md_at, md_src)

                # 本机图 → image_key 内联；传失败的退化为文字占位。
                # 怎么认「哪一处是这个路径的图片」交给 replace_local_image：路径在源码里
                # 可能是尖括号包住的、也可能是百分号转义过的，按原串硬替会替不到。
                from domain.messages.rich_content import (
                    local_image_paths,
                    replace_local_image,
                )

                for p in local_image_paths(md_src):
                    key = await _feishu_upload_image(c, token, p)
                    if key:
                        md_src = replace_local_image(md_src, p, lambda alt: f"![{alt}]({key})")
                    else:
                        md_src = replace_local_image(
                            md_src, p, lambda alt: f"[图片：{alt or '未命名'}（上传失败）]")
                md_src = external_images_to_links(md_src)

                send_text = text   # 账本/群聚合用原始 md（image_key 不外泄）

                segs = split_markdown_blocks(md_src, FEISHU_MD_MAX_BYTES)
                if any(len(s.encode("utf-8")) > FEISHU_MD_MAX_BYTES for s in segs):
                    return False, ("有一段含不可切块（如超长代码块），超过飞书富文本 30KB 上限；"
                                   "请把这一段拆成多条消息或精简后重发。"), 0, 0

                async def _post_md(seg: str) -> tuple[bool, str | None]:
                    r = await c.post(
                        _msg_url,
                        headers={"Authorization": f"Bearer {token}"},
                        params={"receive_id_type": _receive_type},
                        json={
                            "receive_id": target_chat,
                            "msg_type": "post",
                            "content": json.dumps(
                                build_markdown_post(seg), ensure_ascii=False),
                        },
                    )
                    rd = r.json()
                    if rd.get("code") == 0:
                        return True, None
                    return False, _explain_feishu_send_failure(rd, channel, target_chat)

                return await _send_segments_in_loop(segs, _post_md, _aio)

            async def _send_feishu_direct():
                """发送飞书消息。超长文本自动分段循环发送。

                返回 tuple[Any, str | None, int, int]：
                    (ok_or_partial, err, segments_sent, segments_total)
                - ok_or_partial: bool —— 至少一段成功即 True（保留已发段语义）
                - err: 首个失败原因（全成功为 None）
                - segments_sent/total: 给外层 fan-out / JSON 透出用
                """
                # routed_id 在 DM 分支赋值，group 分支读不到会 UnboundLocalError —— 在
                # group 分支失败时 _explain_feishu_send_failure 读 routed_id 就会炸
                # （单测 hit 不到这条路径）。一并加入 nonlocal。
                nonlocal target_chat, send_text, channel, routed_id, real_chat_type
                import asyncio as _aio
                from interfaces.ingress.text_segmenter import split_text_for_send

                async with httpx.AsyncClient(timeout=30) as c:
                    tr = await c.post(_token_url, json={"app_id": app_id, "app_secret": app_secret})
                    try:
                        _tb = tr.json()
                    except Exception:
                        _tb = {}
                    token = _tb.get("tenant_access_token", "")
                    if not token:
                        # 诊断增强（无行为变更）：token 拿不到时把飞书返回的 code/msg
                        # 打进日志——此前这里只留 "failed to get token"，响应体被
                        # 整个丢弃（9/18 间歇故障排查因此多花一小时）。
                        logger.warning(
                            "send_message: token fetch failed app_id=%s (instance=%s) "
                            "http_status=%s feishu_code=%s feishu_msg=%s",
                            app_id[:12], _get_instance_id_for_context()[:8],
                            tr.status_code, _tb.get("code"), _tb.get("msg"))
                        return False, "failed to get token", 0, 0
                    if (_fmt or "text") == "markdown":
                        # R-Feishu（007 US7/T047）：markdown 走 post+md 段投影；
                        # text 路径一字不动（R-TextUnchanged）
                        return await _send_feishu_markdown(c, token)
                    # 由 channel 决定发送目标（channel 前缀 feishu: 或历史遗留 lark: 均识别）：
                    #   - <pf>:group:<chat_id> 或 <pf>:<group_chat_id>（_GROUP_REPLY_CHAT_ID 命中）→ 群聊
                    #   - <pf>:dm:<open_id (ou_)>                                  → 私聊（按 open_id）
                    #   - <pf>:dm:<chat_id (oc_)>  ← 模型经常误写 dm 前缀但 target 是群 chat_id
                    #                                                            → 重写成 group 路径，按 chat_id 发到群
                    #   - <pf>:<chat_id (oc_)>                                     → 群聊（按 chat_id 直发）
                    #   - 兜底：FEISHU_ALLOWED_USERS 第一个 open_id                → 私聊
                    _grp_ctx = _get_group_reply_chat_id()
                    is_group_channel = (
                        _channel_has_prefix(channel, "group:")
                        or (bool(_grp_ctx) and _channel_has_raw_suffix(channel, f"{_grp_ctx}"))
                    )
                    # Backwards-compat: model sometimes writes "<pf>:dm:oc_xxx" — read DM prefix
                    # but the id is actually a group chat_id (oc_). Detect and rewrite to group.
                    if not is_group_channel and _channel_has_prefix(channel, "dm:"):
                        tail = _strip_feishu_prefix(channel, kind="dm:").strip()
                        if tail.startswith("oc_"):
                            channel = f"feishu:group:{tail}"
                            is_group_channel = True

                    # 超长文本分段（飞书 text 消息上限，与 FeishuAdapter.capabilities.max_text_length=4000 对齐）。
                    # send_text 已含 mention 前缀（群聊）或 cleaned text（私聊）；先解析出实际要发的文本。
                    if is_group_channel:
                        # 群聊路径：从 channel 解析 group chat_id，不用 FEISHU_CHAT_ID
                        # （那个可能被 DM context 污染）
                        if _channel_has_prefix(channel, "group:"):
                            target_chat = _strip_feishu_prefix(channel, kind="group:").strip()
                        else:
                            target_chat = _grp_ctx
                        # ⚠️ 真实 chat_type：优先查会话登记表（chats），登记了就以
                        # 登记为准；查不到再回退"等于 group reply context 才算群"。
                        # 2026-09-21 小王@小张蒸发案例：主动发起到品类群（非本唤醒
                        # 的回复群）→ 旧判定误判 dm → fan-out 广播整块跳过 + 群聚合
                        # 漏记，订阅该群的 peers（小张）永远收不到。
                        # 回退保留旧语义：oc_ 私聊被 rewrite 的情形仍不算群。
                        try:
                            from domain.contacts import lookup_chat
                            _reg = lookup_chat(target_chat) or {}
                            if _reg.get("type"):
                                real_chat_type = _reg["type"]
                            else:
                                real_chat_type = "group" if target_chat == (_grp_ctx or "") else "dm"
                        except Exception:
                            real_chat_type = "group" if target_chat == (_grp_ctx or "") else "dm"
                        # mention_user_ids：默认 prepend 到 text 前；
                        # 但若 text 里已经含 <at user_id="ou_xxx"></at> 标签，
                        # 跳过那些 ou_（auto-mention 已经替换过，避免重复）
                        ats_already_in_text = set()
                        import re as _re_at
                        for m_ou in _re_at.findall(
                            r'<at user_id="(ou_[a-zA-Z0-9_-]+)"></at>', text
                        ):
                            ats_already_in_text.add(m_ou)
                        prepend_ids = [ou for ou in mention_user_ids if ou not in ats_already_in_text]
                        if prepend_ids:
                            mention_prefix = " ".join(
                                f'<at user_id="{ou}"></at>' for ou in prepend_ids
                            ) + " "
                            send_text = mention_prefix + text
                        else:
                            send_text = text

                        async def _post_one(seg: str) -> tuple[bool, str | None]:
                            payload: dict = {"text": seg}
                            # mentioned_list 仅随首段发送——避免分 N 段时群里把人 @ N 次。
                            # 首段已含 <at> 标签前缀（mention_prefix），mentioned_list 与之配套。
                            if mention_user_ids and _grp_seg_idx[0] == 0:
                                payload["mentioned_list"] = mention_user_ids
                            _grp_seg_idx[0] += 1
                            msg_resp = await c.post(
                                _msg_url,
                                headers={"Authorization": f"Bearer {token}"},
                                params={"receive_id_type": "chat_id"},
                                json={
                                    "receive_id": target_chat,
                                    "msg_type": "text",
                                    "content": json.dumps(payload),
                                },
                            )
                            rd = msg_resp.json()
                            if rd.get("code") == 0:
                                return True, None
                            return False, _explain_feishu_send_failure(rd, channel, target_chat)

                        # mention 前缀只在首段附加（前缀在 send_text 开头，切分时随首段）；
                        # mentioned_list 也只在首段发，避免群里多次 @。
                        _grp_seg_idx = [0]  # 闭包计数器：标记当前段是否首段
                        segments = split_text_for_send(send_text, FEISHU_MAX_LEN)
                        return await _send_segments_in_loop(segments, _post_one, _aio)
                    else:
                        # 私聊路径：接受 open_id (ou_) 或 chat_id (oc_) 形式
                        target_chat = FEISHU_CHAT_ID
                        routed_id = ""
                        if _channel_has_prefix(channel, "dm:"):
                            routed_id = _strip_feishu_prefix(channel, kind="dm:").strip()
                        elif target_chat:
                            routed_id = target_chat
                        # 找不到目标：直接失败，把根因和下一步交给模型。
                        # 不再偷读全局 FEISHU_ALLOWED_USERS（跨实例串味）。
                        if not routed_id:
                            return False, (
                                "私聊发送需要 ou_xxx(open_id) 或 oc_xxx(chat_id)，但我没填且无 DM 上下文。"
                                "用 sense_contacts 查看联系人拿到 ou_xxx 后，"
                                "调 send_message(text, chat_id='ou_xxx') 再发。"
                            ), 0, 0
                        routed_type = _feishu_receive_id_type(routed_id)
                        # DM path: strip 私聊不支持的 <at> 标签，避免显示多余 "@"
                        # 私聊本身是一对一，没必要 @ 谁。把 <at user_id=".."></at> 替换为 @<name> 或 删除
                        dm_clean_text = text
                        try:
                            import re as _re_dm_at
                            from domain.contacts import lookup_name
                            def _strip_at(m):
                                ou = m.group(1)
                                n = lookup_name("feishu", ou)
                                return f"@{n}" if n else ""  # 命中显示名字，否则删干净
                            dm_clean_text = _re_dm_at.sub(
                                r'<at user_id="(ou_[a-zA-Z0-9_-]+)"></at>', _strip_at, dm_clean_text
                            )
                        except Exception:
                            pass

                        async def _post_one_dm(seg: str) -> tuple[bool, str | None]:
                            msg_resp = await c.post(
                                _msg_url,
                                headers={"Authorization": f"Bearer {token}"},
                                params={"receive_id_type": routed_type},
                                json={
                                    "receive_id": routed_id,
                                    "msg_type": "text",
                                    "content": json.dumps({"text": seg}),
                                },
                            )
                            rd = msg_resp.json()
                            if rd.get("code") == 0:
                                return True, None
                            return False, _explain_feishu_send_failure(rd, channel, routed_id)

                        segments = split_text_for_send(dm_clean_text, FEISHU_MAX_LEN)
                        return await _send_segments_in_loop(segments, _post_one_dm, _aio)

            from interfaces.tools.interrupt import is_interrupted
            if not is_interrupted():
                from interfaces.tools.async_utils import run_async
                # 提前算好 group vs dm，与 _send_feishu_direct 内的 is_group_channel
                # 完全一致（否则外层以为非 group，fan-out 不触发，sibling 收不到）。
                _grp_ctx = _get_group_reply_chat_id() or ""
                _is_group_send = (
                    _channel_has_prefix(channel, "group:")
                    or (bool(_grp_ctx) and _channel_has_raw_suffix(channel, f"{_grp_ctx}"))
                )
                result = run_async(_send_feishu_direct())
                if isinstance(result, tuple) and len(result) == 4 and result[0]:
                    sent = True
                    seg_sent, seg_total = result[2], result[3]
                    segments_sent, segments_total = seg_sent, seg_total
                    # 部分送达：保留已成功段，但把首失败原因透出给模型
                    if result[1] and seg_sent < seg_total:
                        err = f"部分送达 {seg_sent}/{seg_total} 段：{result[1]}"
                        logger.warning("send_message: partial send %d/%d: %s",
                                       seg_sent, seg_total, result[1])
                    else:
                        err = None
                    logger.info("send_message: sent OK (segments=%d/%d)",
                                seg_sent, seg_total)
                    # Fan-out 给其他实例事件（账本归一 2026-12-08：本实例的账
                    # 由下方统一一次写，publish_chat_message 的 record_outbound
                    # 双写退役——这里只剩广播副作用）。
                    # ⚠️ 必须用 real_chat_type=='group'（与下方账写入同源），
                    # 不能用 _is_group_send——后者在 oc_ 私聊被 rewrite 成 lark:group:oc_xxx
                    # 时也是 True，会把私聊误广播给兄弟实例（隐私泄漏）。
                    if real_chat_type == "group":
                        try:
                            from infrastructure.config import get_app_instance_id, get_instance_display_name
                            sender_iid = get_app_instance_id() or ""
                            sender_display = get_instance_display_name() or "Zero"
                            # 原始 text（去掉 mention 前缀的部分，因为飞书已渲染）
                            # 用 send_text 包含 <at> 标签，fan-out 不含 bother 标签
                            from domain.contacts import lookup_name, any_id_is_bot
                            import re as _re
                            _at_pat = r'<at user_id="(ou_[a-zA-Z0-9_-]+)"></at>'
                            plain_text = _re.sub(
                                _at_pat,
                                lambda m: f"@{lookup_name('feishu', m.group(1)) or '网友'}",
                                send_text,
                            )
                            # 去重决策：正文若 @ 到了本群机器人（兄弟实例或第三方
                            # bot），飞书会把消息单独推给被@的机器人——已送达。
                            # 本侧再广播就是重复（receiver 收两遍）。提取全部被 @ 的
                            # open_id，任一对应 kind=bot 联系人→本次不广播。
                            _mentioned_ids = _re.findall(_at_pat, send_text)
                            _skip_broadcast = bool(_mentioned_ids) and any_id_is_bot("feishu", _mentioned_ids)
                            if _skip_broadcast:
                                logger.info(
                                    "send_message: broadcast skipped (text @-mentioned a bot peer, chat=%s)",
                                    target_chat[:16],
                                )
                            else:
                                from domain.messages.broadcast import broadcast_outbound
                                delivered = broadcast_outbound(
                                    from_instance_id=sender_iid,
                                    from_display_name=sender_display,
                                    chat_id=target_chat,
                                    text=plain_text,
                                    msg_ref="",
                                )
                                logger.info(
                                    "send_message: broadcast delivered to %d peer(s) (chat=%s)",
                                    delivered, target_chat[:16],
                                )
                        except Exception as exc:
                            # 升级到 warning 之前是 debug——历史上 fan_out 静默失败过
                            # （sibling 没收到消息、模型误以为已通知）。
                            logger.warning(
                                "send_message: group fan-out failed: %s", exc,
                                exc_info=True,
                            )
                    # ── 附件发送（文本成功后；target/routed_id 由闭包 nonlocal 暴露）──
                    if _attach_files:
                        _attach_target = target_chat or routed_id or ""
                        if _attach_target:
                            _attach_results = _send_feishu_file_messages(
                                app_id, app_secret, _attach_target, _attach_files)
                            _ok_n = sum(1 for r in _attach_results if r.get("ok"))
                            logger.info(
                                "send_message: attachments %d/%d sent → %s",
                                _ok_n, len(_attach_results), _attach_target[:16])
                        else:
                            _attach_results = [
                                {"file": f, "ok": False,
                                 "error": "无法确定附件目标会话(target_chat/routed_id 均空)"}
                                for f in _attach_files]
                elif isinstance(result, tuple) and len(result) == 4:
                    err = result[1] or "feishu direct send failed"
                    segments_sent, segments_total = result[2], result[3]
                    logger.warning("send_message: send failed: %s", err)
                else:
                    # 兜底：旧式 2 元组或异常形态（防御性，正常不会到这）
                    if isinstance(result, tuple) and result[0]:
                        sent = True
                        err = None
                    elif isinstance(result, tuple):
                        err = result[1] if len(result) > 1 else "feishu direct send failed"
                        logger.warning("send_message: send failed: %s", err)
        else:
            err = "no FEISHU_APP_ID/SECRET in env"
            logger.warning("send_message: %s", err)
    except Exception as e2:
        err = f"feishu send error: {e2}"
        logger.warning("send_message: send exception: %s", e2)

    # 发送成功 → 记录到对话日志 + 排队"等回复"事件
    if sent:
        # 三态收条-态 3: 发送成功 → 撤掉 ⚙️(消息本身即是回应)
        try:
            from application.ingress.reaction_state import clear_all_reactions_sync
            clear_all_reactions_sync()
        except Exception as _ce:
            logger.debug("clear_all_reactions failed: %s", _ce)
        try:
            from domain.messages import log_conversation
            parts = channel.split(":")
            _raw_pf = parts[0] if parts else "feishu"
            # 归一平台前缀：历史存量可能写 lark/feishu，统一记 feishu。
            platform = "feishu" if _raw_pf in ("feishu", "lark") else _raw_pf
            # ⚠️ conversation_id 与 chat_type 必须从 _send_feishu_direct 闭包暴露出的
            # real_chat_type + target_chat/routed_id 取（它们是 send 真正用的值）。
            # 早期版本凭 channel 字符串推断 chat_type，但 line 626-630 会把 `lark:dm:oc_xxx`
            # （真实是私聊，只是飞书 conversation_id 碰巧 oc_ 开头）rewrite 成 group，
            # 导致 conversation_log 把私聊全误标 group → social_context 把私聊当群。
            if target_chat:
                conv_id = target_chat
            elif routed_id:
                conv_id = routed_id
            elif len(parts) >= 3 and parts[1] in ("group", "dm"):
                conv_id = parts[2]
            elif len(parts) >= 2:
                conv_id = parts[1]
            else:
                conv_id = channel
            chat_type = real_chat_type  # 真实 dm/group，由 send 路径决定
            # conversation_log 是 snippet 数据源，截 text 防止 prompt 膨胀
            # out 也带 sender_name（实例的 display_name），让 chat_stream 渲染自然
            # e.g. "Zero：xxx" 而不是 "我：xxx"
            out_sender = ""
            try:
                from infrastructure.config import get_instance_display_name
                out_sender = (get_instance_display_name() or "").strip()
            except Exception:
                pass
            if not out_sender:
                out_sender = "我"  # 退化兜底

            # 账本只存可读文本（不含 <at user_id="ou_xxx"></at>)：
            # contacts 反查 mentioned open_id → @<name>；未命中的 ou 用 "用户短码"。
            # 全文入库（2026-12-08 归一：本行是唯一账行，FR-019 全文契约；
            # 读侧 sense_conversation 自带 [:300] 展示裁剪）
            log_text = text
            try:
                import re as _re_at_strip
                from domain.contacts import lookup_name
                def _replace_at_tag(m: _re_at_strip.Match) -> str:
                    ou = m.group(1)
                    n = lookup_name("feishu", ou)
                    if n:
                        return f"@{n}"
                    short = ou[3:11] if len(ou) > 11 else ou
                    return f"@用户{short}"
                log_text = _re_at_strip.sub(r'<at user_id="(ou_[a-zA-Z0-9_-]+)"></at>', _replace_at_tag, log_text)
            except Exception:
                pass

            log_conversation(
                platform=platform,
                conversation_id=conv_id,
                chat_type=chat_type,
                direction="out",
                text=log_text,
                sender_name=out_sender,
            )
        except Exception:
            pass
        try:
            from domain.lifecycle.runtime_context import set_current_conversation_id
            set_current_conversation_id(channel.split(":")[-1] if ":" in channel else channel)
        except Exception:
            pass
        try:
            if wait_minutes > 0:
                # ⚠ 2026-06-24 引入了 find_alarms_by_filter 这个 import，但它
                # 在 alarms.py 里从未定义（死 import）→ 整行 ImportError 被
                # 下方 except 静默吞掉，导致 cancel_alarms_by_filter + set_alarm
                # 自 6/24 起从未执行 → awaiting_reply 事件再也没被设上。
                # DEDUP 用的是 events.list_recent_events（920 行），与此 import 无关，删除即可。
                from domain.lifecycle.alarms import cancel_alarms_by_filter, set_alarm
                from domain.lifecycle import clock as _clock
                # 同通道精确清旧闹钟：发到群 A 时只清群 A 的 awaiting_reply，
                # 保留群 B 等待（之前用 cancel_alarms_by_kind 会全局清，跨通道误取消）
                cancel_alarms_by_filter(
                    "awaiting_reply",
                    payload_filter={"channel": channel},
                )

                # ⚠ 2026-06-24 修复:多消息不重复催的事件 DEDUP。
                # 真人习惯:正在等回复时不会再说"我没收到回复"——会接着等。
                # 历史现象:用户连发 3 条消息,系统在同通道设了 3 个 awaiting_reply
                # 闹钟,每个 fire 各自叫醒一次 agent —— 后续 wake 1177 醒来一次性
                # 收到 3 条 await 事件,显得"卡在处理多事件"。
                # 修法:SET 新 timer 前,先看 events 表有没有同通道的未消费 awaiting_reply。
                # 有 → 不再 SET(沿用老的),只清掉过长 fire_at 让它顶 15min 即可;
                #      这样不会拉升事件队列里 awaiting 数量。
                # 无 → 真的需要新 await,正常 SET。
                should_set_new = True
                try:
                    from domain.lifecycle.events import list_recent_events
                    recent = list_recent_events(hours=1, include_consumed=False, limit=50) or []
                    for ev in recent:
                        if (ev.get("kind") == "awaiting_reply"
                                and (ev.get("payload") or {}).get("channel") == channel
                                and ev.get("consumed_at") in (None, "")):
                            should_set_new = False
                            logger.info(
                                "send_message: channel=%s 仍在 awaiting_reply(event_id=%s) "
                                "— 不重复设新 timer(沿用原 await 队列)",
                                channel, ev.get("event_id"),
                            )
                            break
                except Exception as exc:
                    logger.debug("awaiting dedup check failed (will still SET): %s", exc)

                if should_set_new:
                    set_alarm(
                        event_kind="awaiting_reply",
                        fire_at=(_clock.now_dt() + timedelta(minutes=wait_minutes)).isoformat(timespec="seconds"),
                        payload={
                            "last_sent_text": text[:200],
                            "channel": channel,
                            "hint": "或许该去做自己的事了？看看计划或笔记里有没有想继续的。",
                        },
                    )
        except Exception as exc:
            # awaiting_reply 的设立是 send_message 的关键副作用，失败必须有日志
            # —— 历史上这里是 `except: pass`，曾把 ImportError 静默吞掉一周才被发现。
            logger.warning("send_message: set awaiting_reply failed: %s", exc, exc_info=True)

    try:
        from domain.todos import record_session_human_reply

        record_session_human_reply(
            context.get("session_id"),
            sent=sent,
            text=text,
            channel=channel,
            error=err,
        )
    except Exception:
        pass

    if sent and _attach_results is not None:
        _a_ok = sum(1 for r in _attach_results if r.get("ok"))
        if _a_ok == len(_attach_results) and _attach_results:
            note_add = f"附件 {len(_attach_results)} 个全部送达。"
        elif _attach_results:
            note_add = f"附件 {_a_ok}/{len(_attach_results)} 送达。"
        else:
            note_add = ""
    else:
        note_add = ("附件未发送（文本已送达，附件失败详情见 attachments 字段）。"
                    if (sent and _attach_files) else "")
    if sent:
        if segments_total and segments_total > 1:
            if segments_sent == segments_total:
                note = f"已送达（channel={channel}，共 {segments_total} 段）。"
            else:
                note = (f"已部分送达（channel={channel}，{segments_sent}/{segments_total} 段"
                        f"{f'，失败：{err}' if err else ''}）。")
        else:
            note = f"已送达（channel={channel}）。"
    else:
        note = f"未送达（channel={channel}, error={err}）。"

    if note_add:
        note = note + " " + note_add
    return _j({
        "sent": sent,
        "channel": channel,
        "text_length": len(text),
        "error": err,
        "note": note,
        "segments_sent": segments_sent,
        "segments_total": segments_total,
        "attachments": _attach_results,
    })


registry.register(
    name="send_message",
    toolset="actions",
    schema={
        "name": "send_message",
        "description": (
            "发消息——回应、分享、求助、状态同步、关心，发给对方的通道"
            "（人类或另一个 agent 同理，通道决定对象）。这是'表达'不是'回复'："
            "我有权选择说什么、何时说、对谁说；没话可以沉默做事，信息齐全再统一同步。\n"
            "形态：像微信聊天，不像群发邮件——一条 1-3 句，一次汇报拆 2-4 条连发；"
            "结论先行，细节收进文档后在消息里点名文档名，别粘贴大段正文。\n"
            "输出格式 format（默认 text）：text 像说话，语音通道会朗读；markdown 只显示"
            "不朗读，适合对比表格、代码块、步骤清单、带链接的资料。"
            "各通道：桌面窗口、应用群、飞书支持 text/markdown 和附件；微信只收 text——"
            "发 markdown 会直接报错、不送达，也不支持附件。"
        ),
        "parameters": {
            "type": "object",
            # 字段序=模型流式吐参数的先后，两条契约都靠它：channel 先于
            # text——语音逐句提前播报要在念出第一个字之前知道这条消息发给
            # 谁（tool_stream 目的地门；2026-12-11 zhp「发送失败的应该是不播
            # 的」）；format 先于 text——格式嗅探要在正文开始流动前锁死
            # （007 T020）。
            "properties": {
                "channel": {
                    "type": ["string", "array"],
                    "description": (
                        "目标通道 ID（必填，取自上下文/联系人/日程里给的 ID），"
                        "传数组=一次发多个（如语音+飞书留文字版），任一被拦截则中止剩余。"
                        "留空直接发送失败（附候选清单），不会自动猜目标。"
                    ),
                },
                "format": {
                    "type": "string",
                    "default": "text",
                    "description": (
                        "输出格式。'text'（默认）：纯文本，语音通道会朗读。"
                        "'markdown'：只显示不朗读——支持表格、代码块、列表、链接、图片；"
                        "语音通道收到 markdown 只上屏不出声，需要口头说明时另发一条 text。"
                        "微信通道不支持 markdown（直接报错、不送达）。"
                        "引用本机图片写成 ![说明](<绝对路径>)：路径用尖括号包住、用正斜杠"
                        "（Windows 也写 C:/…），这样带空格、带中文、带括号的路径也认得。"
                    ),
                },
                "text": {
                    "type": "string",
                    "description": "要说的话。@某人直接在文本里写 @名字（如 @张三），系统自动解析",
                },
                "attachments": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "（可选）附件本地路径列表（绝对路径）。"
                        "支持 md/txt/csv/xlsx/pdf/doc/png/jpg/mp3/mp4 等，单个 ≤30MB；"
                        "不支持附件的通道文本照发。视频/音频也会在桌面窗口内显示。"
                    ),
                },
                "wait_reply": {
                    "type": "string",
                    "description": (
                        "发出消息后是否等对方回复。awaiting_reply 闹钟到期没收到回复会叫醒我做别的。\n"
                        "可选值:\n"
                        "  - 'auto' (默认): 系统自动判断——私聊等5min; 群聊@了对方等5min; 群聊没@对方不等。\n"
                        "  - 'none': 明确不等(通知/同步/闲聊类消息)。\n"
                        "  - 数字(1-15): 明确等N分钟。\n"
                        "判断规则: 我发消息是否期待对方回应?\n"
                        "  期待→填 'auto' 或具体分钟数; 不期待(同步/报告/通知)→填 'none'。"
                    ),
                    "default": "auto",
                },
            },
            "required": ["text"],
        },
    },
    handler=_handle_send_message,
    check_fn=lambda: True,
    emoji="💬",
    host_only=True,  # 服务没有"对人的嘴"：web 部署无飞书凭据必败诱发重试（2026-10-13 事故）
)


# ──────────────────────────────── write_diary ────────────────────────────────


# ──────────────────────────────── record_thought ────────────────────────────────

_THOUGHT_CALL_COUNT = 0
_THOUGHT_MAX_PER_SESSION = 15


def _handle_record_thought(args: Dict[str, Any], **_) -> str:
    global _THOUGHT_CALL_COUNT
    _THOUGHT_CALL_COUNT += 1
    text = (args.get("text") or "").strip()
    tag = (args.get("tag") or "").strip()
    kind = (args.get("kind") or "status").strip().lower()
    if not text:
        return registry.tool_error("text is required")

    # kind 归一化
    valid_kinds = {"idea", "doubt", "block", "warning", "status"}
    if kind not in valid_kinds:
        kind = "status"

    if kind != "status" and _THOUGHT_CALL_COUNT > _THOUGHT_MAX_PER_SESSION:
        return _j({
            "ok": False,
            "note": (
                f"本轮已记录 {_THOUGHT_CALL_COUNT} 次思绪，够了。"
                f"请现在决定：rest() 休息，或 send_message() 联系用户。"
            ),
            "calls_this_session": _THOUGHT_CALL_COUNT,
        })

    # kind 进入 tag（保持 tag 作为自由标签的可选性），同时同步到 INSIGHTS.md
    effective_tag = tag if tag else kind
    entities = args.get("entities")
    if entities and isinstance(entities, list):
        _record(text, tag=effective_tag, entities=entities)
    else:
        _record(text, tag=effective_tag)

    # 非 status 的 kind 同步写 INSIGHTS.md，晚上 self_review 用 sense_insights 拾起来
    if kind != "status":
        try:
            from domain.memory.memory.consciousness.runtime import append_insight
            append_insight(kind=kind, text=text, tag=tag, entities=entities or [])
        except Exception:
            pass

    remaining = _THOUGHT_MAX_PER_SESSION - _THOUGHT_CALL_COUNT
    hint = ""
    kind_hint = ""
    if kind == "block":
        kind_hint = " [block 已记入 INSIGHTS，今晚 self_review 会拾起来]"
    elif kind == "doubt":
        kind_hint = " [doubt 已记入 INSIGHTS，self_review 时必答]"
    elif kind == "idea":
        kind_hint = " [idea 已记入 INSIGHTS，self_review 时验证真伪]"
    elif kind == "warning":
        kind_hint = " [warning 已记入 INSIGHTS，明日 morning_plan 会回头提醒]"
    if remaining <= 0:
        hint = " 已达上限，现在请调用 rest(until=...) 或 rest(reuse=...) 进入休息。"
    elif remaining <= 3:
        hint = f" 还可记录{remaining}次，建议尽快调用 rest(until=...) 或 rest(reuse=...) 休息。"

    return _j({
        "ok": True,
        "note": f"思绪已留下（kind={kind}）。{kind_hint}{hint}",
        "thoughts_remaining": remaining,
        "kind": kind,
    })


registry.register(
    name="record_thought",
    toolset="actions",
    schema={
        "name": "record_thought",
        "description": (
            "随手捕捉过程中的灵感/卡点/质疑（kind=idea/doubt/block/warning），遇到 insight 立刻调，不要等晚上。\n\n"
            "kind 语义：\n"
            "- status: 状态快照——**要沉淀进记忆**的当前状态/判断（会进意识流被固化；也是"
            "睡眠被意外打断时的恢复保险）。单纯的接续断点不用它——交给 rest 的 mental_context（醒来第一眼直达）。\n"
            "- idea: 闪现的洞察或猜测（不一定对，记下来晚上自审）。\n"
            "- doubt: 对当前做法/假设的质疑。\n"
            "- block: 卡点——具体卡在哪、缺什么、可能解法。\n"
            "- warning: 反复出现的模式或今天违反了某条规则——警觉信号。\n\n"
            "非 status 类的 kind 会同步写入 INSIGHTS.md，晚上 self_review 用 sense_insights 拾起来。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "记的具体内容。一句话，不是流水账。"},
                "kind": {
                    "type": "string",
                    "description": "思绪分类：status / idea / doubt / block / warning。默认 status。",
                    "enum": ["status", "idea", "doubt", "block", "warning"],
                },
                "tag":  {"type": "string", "description": "可选标签——给 status 自由标签，其他 kind 已隐含 tag"},
                "entities": {"type": "array", "items": {"type": "string"}, "description": "关联的实体，用于后续检索。如股票代码、工具名、概念名等"},
            },
            "required": ["text"],
        },
    },
    handler=_handle_record_thought,
    check_fn=lambda: True,
    emoji="💭",
)


# ──────────────────────────────── remember_him ────────────────────────────────


# ──────────────────────────────── update_scratchpad ────────────────────────────────


# ──────────────────────────────── manage_work (兼容别名) ────────────────────────────────


# ──────────────────────────────── manage_goals ────────────────────────────────


# ──────────────────────────────── manage_plan ────────────────────────────────


def _create_plan_item_alarms(text: str) -> list[dict]:
    """解析 plan text 中的 HH:MM 时间项，给每个到点项注册一个 timer 闹钟。

    产品语义: manage_daily plan 写的计划项应当走通用闹钟事件(timer),
    不再独立成 daily_item 类型——timer 一律是"到点了告诉模型该做某事",
    与来源(rest/timer/daily plan)无关。

    修复: 创建前检查是否已有相同时间的闹钟,避免重复。
    """
    import re
    from datetime import datetime, timedelta
    from domain.lifecycle.alarms import set_alarm, list_pending_alarms
    from domain.lifecycle import clock as _clock

    created = []
    # 北京作息：HH:MM 解析按北京日历；fire_at 写库时再 astimezone(UTC) 保证存储统一。
    now_bj = _clock.beijing_now_dt()

    # 查询现有未触发的闹钟，按 fire_at 分组
    try:
        pending_alarms = list_pending_alarms(kind=None)  # 不限制类型，查所有
        existing_times = set()
        for alarm in pending_alarms:
            fire_at = alarm.get("fire_at", "")
            if fire_at:
                # 提取 HH:MM 部分（解析为 UTC 后转回北京小时数）
                try:
                    fire_dt = _clock.parse_iso(fire_at)
                    existing_times.add(fire_dt.astimezone(_clock.BEIJING).strftime("%H:%M"))
                except Exception:
                    pass
    except Exception as exc:
        logger.warning("Failed to check existing alarms, proceeding without dedup: %s", exc)
        existing_times = set()

    for line in text.strip().splitlines():
        line = line.strip()
        if not line:
            continue
        m = re.match(r"(\d{1,2}:\d{2})\s+(.+)", line)
        if not m:
            continue
        time_str = m.group(1)
        item_text = m.group(2).strip()

        # 去重检查：如果该时间已有闹钟，跳过
        if time_str in existing_times:
            logger.info("Skipping duplicate alarm for %s: already exists", time_str)
            continue

        try:
            h, m_min = map(int, time_str.split(":"))
            fire_dt = now_bj.replace(hour=h, minute=m_min, second=0, microsecond=0)
            # 如果时间已过今天，设到明天
            if fire_dt <= now_bj:
                fire_dt += timedelta(days=1)
            alarm_id = set_alarm(
                event_kind="timer",
                fire_at=_clock.to_storage_iso(fire_dt),
                # timer 类型的 payload 字段: reason(简短描述) + mental_context(留空,
                # 让模型调 sense_event_detail 时只看 reason 一行) + source(来源标记)
                payload={
                    "reason": f"📋 {item_text}",
                    "mental_context": "",
                    "source": "manage_daily",
                },
            )
            created.append({"time": time_str, "text": item_text, "alarm_id": alarm_id})
            existing_times.add(time_str)  # 防止同一次调用中重复
        except Exception as exc:
            logger.debug("Failed to create plan-item timer for %s: %s", line, exc)

    return created

# ──────────────────────────────── manage_daily ────────────────────────────────


# ──────────────────────────────── update_rules ────────────────────────────────


def _build_rule_payload(args: Dict[str, Any], entities: Any) -> dict | None:
    """V2: 从 update_rules 入参构造认知 payload (cog_key + value)。

    规则类认知大多有清晰的 subject:predicate 形态, 把 entities[0] 当 subject,
    并用模糊 predicate 推断(如"止损"→ stop_loss_line, "仓位"→ position_size)。

    若无法推 cog_key → 返回 None, 走 V1 兜底。
    """
    p = args.get("payload")
    if isinstance(p, dict) and p.get("key"):
        # 模型直接给了完整 payload — 优先用
        return p
    # 简单启发式: 用第一个 entity + 文本提取一个粗粒度 predicate
    if not isinstance(entities, list) or not entities:
        return None
    subject = str(entities[0]).strip()
    if not subject or len(subject) > 20:
        return None
    # 不强行造 predicate(会乱); 让模型有需要时自己手动写 payload
    return None


# ──────────────────────────────── update_context ────────────────────────────────


# ──────────────────────────────── add_lesson ────────────────────────────────


# ──────────────────────────────── add_insight ─────────────────────────────────────────
# 之前 INSIGHTS.md 是 record_thought(kind != status) 内部副带写,模型不知道这回事,
# 没有专门写入入口。补 add_insight 让模型显式记灵感/质疑/卡点/警告。


# ──────────────────────────────── search_history ────────────────────────────────

def _handle_search_history(args: Dict[str, Any], **_) -> str:
    """检索历史对话片段——通过内容/时间/工具类型搜索旧段。

    用途：在需要回顾之前做过什么时使用（如修复 bug、重拾任务线索）。
    返回匹配片段的上下文（前后各几条消息）。
    """
    from domain.memory.memory.summaries.recall_utils import search_session_messages

    query = args.get("query", "").strip()
    session_id = args.get("session_id")
    time_range = args.get("time_range", "24h")  # 1h/6h/24h/7d
    tool_type = args.get("tool_type")  # execute_code/terminal/read_file 等
    limit = min(int(args.get("limit", 5)), 20)

    if not query:
        return registry.tool_error("query is required")

    results = search_session_messages(
        query=query,
        session_id=session_id,
        time_range=time_range,
        tool_type=tool_type,
        limit=limit,
    )

    if not results:
        return _j({"ok": True, "results": [], "note": f"未找到与「{query}」相关的对话片段"})

    return _j({
        "ok": True,
        "results": results,
        "count": len(results),
    })


registry.register(
    name="search_history",
    toolset="actions",
    schema={
        "name": "search_history",
        "description": "检索历史对话片段——通过关键词搜索之前的对话内容。用于需要回顾之前做过什么时（修复 bug、重拾任务线索等）。",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "搜索关键词（文件名、函数名、错误信息等）"},
                "session_id": {"type": "string", "description": "可选，限定搜索某个 session"},
                "time_range": {"type": "string", "description": "时间范围：1h/6h/24h/7d，默认 24h", "enum": ["1h", "6h", "24h", "7d"]},
                "tool_type": {"type": "string", "description": "可选，限定工具类型：execute_code/terminal/read_file 等"},
                "limit": {"type": "integer", "description": "返回结果数量，默认 5，最大 20"},
            },
            "required": ["query"],
        },
    },
    handler=_handle_search_history,
    check_fn=lambda: True,
    emoji="🔍",
)


# ──────────────────────────────── read_archive ────────────────────────────────

def _handle_read_archive(args: Dict[str, Any], **_) -> str:
    """读取归档的工具输出——压缩时归档的大文件可以通过此工具回溯。"""
    import os
    from pathlib import Path
    from infrastructure.config import get_app_instance_id

    archive_id = args.get("archive_id", "").strip()
    session_id = args.get("session_id", "").strip()

    if not archive_id:
        return registry.tool_error("archive_id is required")

    instance_id = get_app_instance_id()
    base_dir = Path("var/tool_archives") / instance_id
    if session_id:
        archive_path = base_dir / session_id / f"{archive_id}.txt"
    else:
        # 搜索所有 session 中的该 archive_id
        candidates = list(base_dir.glob(f"*/{archive_id}.txt"))
        if candidates:
            archive_path = candidates[0]
        else:
            return registry.tool_error(f"Archive {archive_id} not found")

    if not archive_path.exists():
        return registry.tool_error(f"Archive file not found: {archive_id}")

    try:
        content = archive_path.read_text(encoding="utf-8")
        # 截断过长的归档内容
        if len(content) > 5000:
            content = content[:5000] + f"\n... (共 {len(content)} 字符，已截断)"
        return _j({
            "ok": True,
            "archive_id": archive_id,
            "session_id": session_id,
            "content": content,
            "size": len(content),
        })
    except Exception as e:
        return registry.tool_error(f"Failed to read archive: {e}")


registry.register(
    name="read_archive",
    toolset="actions",
    schema={
        "name": "read_archive",
        "description": "读取归档的工具输出——压缩时归档的大文件内容回溯。",
        "parameters": {
            "type": "object",
            "properties": {
                "archive_id": {"type": "string", "description": "归档文件 ID（叙事中会标注 archive_id）"},
                "session_id": {"type": "string", "description": "可选，session ID 用于定位归档路径"},
            },
            "required": ["archive_id"],
        },
    },
    handler=_handle_read_archive,
    check_fn=lambda: True,
    emoji="📦",
    schema_visible=False,  # V6 工具精简: 降级
)


# ──────────────────────────────── recall_tool_result ────────────────────────────────


def _handle_recall_tool_result(args: Dict[str, Any], **context) -> str:
    """取回之前被上下文压缩的工具结果原文。

    agent 的 _compact_old_tool_messages 会把 >depth 轮以前且 >min_chars 的真实
    tool 消息在「发给 LLM 的 payload」里就地替换为指针("该结果已压缩"),DB 保留
    原文。当模型在历史里看到 "[旧工具结果已压缩] ... → recall_tool_result(...)"
    并需要再次读取该次调用的完整结果时，通过本工具按 tool_call_id 精确取回。
    """
    session_id = str(context.get("session_id") or "")
    tool_call_id = (args.get("tool_call_id") or "").strip()
    if not tool_call_id:
        return registry.tool_error("tool_call_id is required")
    if not session_id:
        # 没有 session 上下文无法定位；按协议报错而不是隐式跨 session 全扫，
        # 避免取到同名工具调用但不相关的历史行。
        return registry.tool_error(
            "session 上下文缺失，无法定位 tool_call_id（多半是工具被在 session 外调用）"
        )

    from infrastructure.ai.session_db import SessionDB
    db = SessionDB()
    row = db.get_tool_message_by_call_id(session_id, tool_call_id)
    if not row:
        return registry.tool_error(
            f"未找到 tool_call_id={tool_call_id} 的历史结果。"
            "可能是：(1) id 来自其他 session；(2) 旧 session 已被清理；"
            "(3) 该 id 不是真实工具调用（fake 注入项不会被压缩，也无原文可召回）。"
        )
    return _j({
        "tool_call_id": tool_call_id,
        "tool_name": row.get("tool_name", ""),
        "timestamp": row.get("timestamp", 0),
        "content": row.get("content", ""),
    })


registry.register(
    name="recall_tool_result",
    toolset="senses",
    schema={
        "name": "recall_tool_result",
        "description": (
            "取回之前被上下文压缩的工具结果原文。"
            "当历史消息中出现 '[旧工具结果已压缩] ... → recall_tool_result(...)' "
            "提示、且我需要再次读取该次工具调用的完整结果时使用。注意只有"
            "同时「够老」且「够大」的工具结果才会被压缩；最近几轮的、或短结果"
            "仍然在上下文里，不必召回。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "tool_call_id": {
                    "type": "string",
                    "description": "消息里标注的工具调用 id（形如 call_xxx）",
                },
            },
            "required": ["tool_call_id"],
        },
    },
    handler=_handle_recall_tool_result,
    check_fn=lambda: True,
    emoji="🔍",
    schema_visible=False,  # V6 工具精简: 降级
    # 召回的就是「当初被压掉的全量」，不能用默认 8KB 再截一道——
    # 否则花一次调用却还是拿不到完整内容，召回机制失效。
    max_result_size_chars=50000,
)


# ──────────────────────────────── rest ────────────────────────────────

def _summarize_current_session_outputs() -> str:
    """当前 session 内的产出汇总——只抓"产出类"工具(写文件/沉淀/认知形成/
    完成任务/重要发消息), 不抓纯 sense/记忆查询。用于 rest 提示卡前的"本轮产出"。

    返回 "<N> 项: file1, file2, lesson X, task done #abc, ..." 形式, 无产出时返 ""。
    """
    try:
        from infrastructure.config import get_current_session_id
        session_id = get_current_session_id()
        if not session_id:
            return ""
        # 从 session_db 拿当前 session 所有 tool_calls
        from infrastructure.ai.session_db import SessionDB
        session_db = SessionDB()
        messages = session_db.get_messages(session_id)
        # 产出类关键词(与 digest 抓产出对齐)
        OUTPUT_PREFIXES = ("写文件: ", "沉淀 ", "形成认知", "取代认知", "修订认知",
                           "更新规则: ", "更新自我认知: ", "注册 ", "登记附件: ",
                           "完成任务: ", "创建待办: ", "日记: ")
        outputs: list[str] = []
        for m in messages:
            tc = m.get("tool_calls")
            if not tc:
                continue
            try:
                calls = tc if isinstance(tc, list) else json.loads(tc or "[]")
            except Exception:
                continue
            for call in calls:
                fn = call.get("function", {})
                name = fn.get("name", "")
                try:
                    args = json.loads(fn.get("arguments", "{}"))
                except Exception:
                    args = {}
                from domain.memory.memory.summaries import summarize_tool_call
                s = summarize_tool_call(name, args)
                if s and any(s.startswith(p) for p in OUTPUT_PREFIXES):
                    # 简短化: 取前 50 chars
                    short = s[:50] + ("…" if len(s) > 50 else "")
                    if short not in outputs:  # 去重
                        outputs.append(short)
        if not outputs:
            return ""
        if len(outputs) > 6:
            head = "; ".join(outputs[:5])
            return f"{len(outputs)} 项 — {head} 等"
        return "; ".join(outputs)
    except Exception:
        return ""


# 提示卡标题行。rest 闸靠它在模型可见上下文里认「提示卡还在不在」（见
# _rest_card_in_context）——标题和判定必须同源，改文案只改这一处。
PRE_REST_CARD_HEAD = "## 🌙 睡前提示卡（rest 前 30 秒扫一眼，决定要不要补一刀）"


def _build_pre_rest_card() -> str:
    """睡前的简短提示卡：让模型在 rest 前扫一眼"是否还有该改/该记的事"。

    设计原则：
      - **轻量、提示为主**——只显示统计 + 突出的几条详情，不强制 rest 前必做某事。
        模型看到后自己决定要不要在 sleep 前补一刀。
      - **只在"有事"时给详情**——大量行枯燥统计反而被当作噪音忽略。
      - **覆盖三类容易睡一觉就忘的事**：
        1. todo：长期挂在 in_progress、过期的、可能做完没改状态的
        2. 项目交付物：过期/长期未推进的（按用户选定的"项目相关"项）
        3. 记忆碎片：今天新增的 idea/doubt/warning（"要不要固化为 todo"避免丢失）
        4. 闹钟：8 小时内会触发的，让模型心里有数（不要起冲突）

    失败时返回空串（绝不让 rest 流程因为提示卡出错而崩）。
    """
    try:
        from infrastructure.config import get_app_instance_id
        iid = get_app_instance_id() or ""
    except Exception:
        iid = ""

    parts: list[str] = []

    # ── 0. 本轮产出（session 内的产出汇总, 来自同一 session 的 summarize_tool_call） ──
    try:
        outputs_summary = _summarize_current_session_outputs()
        if outputs_summary:
            parts.append(f"📤 本轮产出: {outputs_summary}")
    except Exception as exc:
        logger.debug("pre_rest_card outputs summary failed: %s", exc)

    # ── 1. 待办（todo）盘点 ──
    try:
        from domain.todos.crud import list_tasks
        from domain.lifecycle.clock import beijing_now_dt
        from datetime import timedelta
        now = beijing_now_dt()
        in_progress = list_tasks(status_filter="in_progress", assignee_instance=iid, include_unassigned=False) if iid else list_tasks(status_filter="in_progress")
        planned = list_tasks(status_filter="planned", assignee_instance=iid, include_unassigned=False) if iid else list_tasks(status_filter="planned")

        # 过期识别：deadline < now 的 in_progress
        overdue_in_progress: list[dict] = []
        from datetime import datetime
        for t in in_progress:
            dl = t.get("deadline") or ""
            if dl:
                try:
                    ddt = datetime.fromisoformat(dl.replace("Z", "+00:00")) if "T" in dl else None
                    if ddt and ddt < now:
                        overdue_in_progress.append(t)
                except Exception:
                    pass

        open_total = len(in_progress) + len(planned)
        if open_total == 0 and not overdue_in_progress:
            # 没有任意开口的待办 → 该段不输出，避免每次 rest 都污染返回
            pass
        else:
            parts.append(
                f"📋 待办：{len(in_progress)} in_progress · {len(planned)} planned"
                + (f" · ⚠️ 其中 {len(overdue_in_progress)} 个 in_progress 已过期未关" if overdue_in_progress else "")
            )
            # 断点续接（2026-12-01 zhp 五点定稿：每次 rest 提示补充进度）。
            # 休息后是全新上下文，做到哪/下一步只有落盘才带得过夜——追加进度
            # 日志 + mental_context 留言双保险；每晚复盘（self_review 4.0）会重排。
            if in_progress:
                names = "、".join(((t.get("title") or "")[:16]) for t in in_progress[:2])
                parts.append(
                    f"  - 🔖 {len(in_progress)} 条干过一半（{names}…）：睡前给它们各追加一条"
                    "进度 `todo_note`（做到哪/下一步是什么），再在 mental_context 里留给明天的"
                    "自己（整条重写留言：过时的删、仍有效的留、新情况补上）——今晚复盘时才接得上"
                )
            for t in overdue_in_progress[:3]:  # 最多列 3 条
                tid = t.get("id", "?")
                title = (t.get("title") or t.get("description") or "")[:40]
                parts.append(f"  - #{tid} 过期：{title}（决定 done / paused / 继续？）")
    except Exception as exc:
        logger.debug("pre_rest_card todos gather failed: %s", exc)

    # ── 2. 项目交付物（仅 active 项目的过期 deliverable） ──
    try:
        from domain.project.loader import load_all_projects
        from domain.project.crud import list_deliverables
        active_projects = {pid: cfg for pid, cfg in (load_all_projects() or {}).items()
                           if cfg.manager == iid or any(p.assignees and iid in p.assignees for p in (cfg.positions or []))}
        overdue_dl_count = 0
        for pid, cfg in active_projects.items():
            # list_deliverables 自己走 global_todos.db，db 参数不使用（与其余调用点一致传 None）；
            # 此前这里导入早已改名的 get_db，整段静默失败，卡片上从没出现过这一行（2026-11-30 修）。
            delivs = list_deliverables(db=None, project_id=pid)
            for d in delivs:
                status = str(d.get("status") or "").lower()
                if status in ("done", "cancelled"):
                    continue
                due = d.get("due_date") or ""
                if due:
                    try:
                        from datetime import datetime
                        from domain.lifecycle.clock import beijing_now_dt
                        due_dt = datetime.fromisoformat(due.replace("Z", "+00:00"))
                        if due_dt < beijing_now_dt():
                            overdue_dl_count += 1
                    except Exception:
                        pass
        if active_projects:
            parts.append(f"📁 项目：参与 {len(active_projects)} 个 active 项目" +
                         (f" · ⚠️ {overdue_dl_count} 个交付物过期" if overdue_dl_count else ""))
    except Exception as exc:
        logger.debug("pre_rest_card project gather failed: %s", exc)

    # ── 3. 记忆碎片（INSIGHTS.md）──
    try:
        from domain.memory.memory.consciousness.runtime import read_insights
        todays_insights = read_insights(days_back=1)
        todays_count = len([l for l in todays_insights.splitlines() if l.startswith("- [")]) if todays_insights else 0
        if todays_count > 0:
            # 按 kind 分一下
            kinds_count: dict[str, int] = {}
            for line in todays_insights.splitlines():
                m_k = line.split("]", 1)[0].lstrip("- [").strip()
                if m_k:
                    kinds_count[m_k] = kinds_count.get(m_k, 0) + 1
            kind_str = " / ".join(f"{k}={v}" for k, v in sorted(kinds_count.items()))
            parts.append(
                f"💡 今日灵感碎片：{todays_count} 条（{kind_str}）"
                f"—— 若有该固化成 todo 的（idea 转任务、doubt 待验证、warning 待避坑），"
                f"建议在 sleep 前用 todo create 或 task_note 记下，避免睡一觉就忘"
            )
    except Exception as exc:
        logger.debug("pre_rest_card insights gather failed: %s", exc)

    # ── 3.5 业务扩展段（团队待办等——经 extension 注册，按运行体身份出段，
    #     与基座无关：没有业务注册时这段自然为空） ──
    try:
        from infrastructure import extension

        for section in extension.rest_card_sections(iid):
            parts.append(section)
    except Exception as exc:
        logger.debug("pre_rest_card extension sections failed: %s", exc)

    # ── 4. 闹钟（未来 8 小时会触发的） ──
    parts.extend(_upcoming_alarm_lines())

    if not parts:
        return ""

    return PRE_REST_CARD_HEAD + "\n\n" + "\n".join(parts)


def _upcoming_alarm_lines() -> list[str]:
    """未来 8 小时会触发的闹钟行（实例/服务提示卡共用）。"""
    try:
        from domain.lifecycle.alarms import list_pending_alarms
        from domain.lifecycle.clock import beijing_now_dt
        from datetime import datetime, timedelta
        horizon = beijing_now_dt() + timedelta(hours=8)
        upcoming: list[dict] = []
        # timer + routine 都看
        for kind in ("timer", "routine"):
            for a in list_pending_alarms(kind):
                fa = a.get("fire_at") or ""
                try:
                    fa_dt = datetime.fromisoformat(fa.replace("Z", "+00:00"))
                    if fa_dt <= horizon:
                        upcoming.append({"id": a.get("id"), "kind": kind, "fire_at": fa,
                                         "reason": (a.get("payload_json") or "")[:60]})
                except Exception:
                    continue
        upcoming.sort(key=lambda x: x["fire_at"])
        if upcoming:
            preview = "、".join(
                f"#{u['id']}({u['fire_at'][11:16] if len(u['fire_at']) > 16 else u['fire_at']})"
                for u in upcoming[:4]
            )
            return [f"⏰ 未来 8h 内 {len(upcoming)} 个闹钟会触发：{preview}（避免起冲突）"]
    except Exception as exc:
        logger.debug("pre_rest_card alarms gather failed: %s", exc)
    return []


# 睡前提示卡闸（2026-12-12 zhp 改判据）：弹不弹卡看「模型这次看到的上下文里
# 有没有提示卡」——有（看过、且还没被压缩掉）就直接睡，没有就弹卡。
# 不再按 session 记"弹过没有"：session 延续横跨多次苏醒，卡被压成 {CMP} 指针后
# 模型其实看不到，旧标记却放行 → 睡前待办忘了更新（2026-11-10 的老问题，当时
# 用"每次唤醒重新弹"兜，代价是频繁对话里每次唤醒都多一轮 + 一整张卡）。
# 判定材料 = agent._chat 发布的压缩后上下文（runtime_context.get_model_context）；
# 拿不到（不是从唤醒循环分派来的）一律弹卡。


def _get_request_session_id(**kwargs) -> str:
    """从 dispatch kwargs 取 session_id；为空则用空串作为 fallback key。"""
    return str(kwargs.get("session_id") or "")


PRE_REST_PREVIEW_MARK = '"preview": true'


def _rest_card_in_context(session_id: str) -> bool:
    """模型这次决定调 rest 时，它看到的上下文里是否已有提示卡。

    两条认法，任一命中即算：
      - 任意未压缩的工具结果正文里有提示卡标题（rest 预览、或 recall_tool_result
        取回的原文都算）；
      - 未压缩的 rest 结果是预览（``"preview": true``）——卡为空时预览结果里
        没有卡文，靠它兜住，否则空卡会无限预览、永远睡不下去。
    """
    from domain.lifecycle.runtime_context import get_model_context
    from infrastructure.ai.tool_compaction import has_live_tool_result

    ctx = get_model_context(session_id)
    if not ctx:
        return False
    return (
        has_live_tool_result(ctx, needle=PRE_REST_CARD_HEAD)
        or has_live_tool_result(ctx, name="rest", needle=PRE_REST_PREVIEW_MARK)
    )


def _should_show_pre_rest_card(args: Dict[str, Any], **kwargs) -> bool:
    """判断本次 rest 调用要不要展示提示卡（True=展示预览，False=直接睡）。

    逻辑：
      - 显式 confirm=true → 直接睡（不展示）
      - 模型可见上下文里已有提示卡 → 直接睡（不重复打扰）
      - 其它 → 展示
    """
    if bool(args.get("confirm")):
        return False
    return not _rest_card_in_context(_get_request_session_id(**kwargs))


def _handle_rest(args: Dict[str, Any], **kwargs) -> str:
    """rest 工具 handler（实现层注释；模型契约在 schema 描述，勿在此复制）。

    机制要点：
      - until/hours 新建闹钟；reuse 复用现有 timer（±10min 重叠检测会提示 id）
      - 模型可见上下文里没有提示卡时首调返提示卡（见 _should_show_pre_rest_card）；
        上下文里已有卡、或 confirm=true → 直接真睡
      - 静眠 = 不设闹钟，WaitIntent(EVENT) 等外部事件
      - mental_context 落在闹钟 payload，写入方式由 mental_mode 决定
        （replace=整条替换 / append=忠实拼接，不带留言零写盘）
      - 返回 _BLOCK_SENTINEL JSON；affair_id + wake_at 是 revoke_rest 依赖字段
        （test_rest_boundary_message_retention 锁定该契约）
    """
    from datetime import timedelta, datetime
    from domain.lifecycle import clock as _clock

    # ── 解析参数 ──
    # 三种语义：
    #   until=<ISO8601>          新建/覆盖闹钟，到点唤醒
    #   reuse=<alarm_id>         复用现有 timer 闹钟（重叠场景）
    #   都不传                   上下文里没卡=提示卡预览；已有卡/confirm=true=静眠
    #                           （无闹钟，等外部事件唤醒——事件到达时 _wake_or_inject 会拉起）
    until = (args.get("until") or "").strip()
    hours = args.get("hours")
    reuse_raw = args.get("reuse")
    reason = (args.get("reason") or "").strip() or "休息"
    mental = (args.get("mental_context") or "").strip()
    # 留言双动词（2026-12-03 zhp 场景推演定稿，与 update_scratchpad 的 mode
    # 同构）：replace=整条重写（默认）/ append=在上一条后追加补充。
    # 旧实现无动词、强制 concat——「追加」成为唯一动作、覆写不可达，才会
    # 每醒膨胀一段（#171 七段实锤）。非法值回落 replace。
    mental_mode = (args.get("mental_mode") or "replace").strip().lower()
    if mental_mode not in ("replace", "append"):
        mental_mode = "replace"
    # 提示卡展示逻辑（见 _should_show_pre_rest_card）：模型可见上下文里还没有
    # 提示卡时，第一次调 rest（until / reuse / 重叠场景都一样）→ 返回提示卡预览；
    # 上下文里已有卡（本次苏醒看过、还没被压缩掉）→ 直接真睡。
    # 显式 confirm=true 视为"模型已确认"→ 直接睡，跳过预览。
    # 真睡的返回不带卡：模型睡下那一刻看不到这份返回，塞了只占历史。
    show_card = _should_show_pre_rest_card(args, **kwargs)
    # 处理 reuse（可能是 int 或 str）
    reuse_id: int = 0
    if reuse_raw not in (None, "", 0):
        try:
            reuse_id = int(reuse_raw)
            if reuse_id <= 0:
                reuse_id = 0
        except (ValueError, TypeError):
            return registry.tool_error(f"invalid reuse: {reuse_raw!r} 必须是 alarm_id（正整数）")

    # ── 解析目标时间（仅 until 或 hours 路径需要） ──
    from domain.lifecycle import clock as _clock
    from domain.lifecycle.alarms import set_alarm, cancel_alarm, list_pending_alarms
    from domain.lifecycle.runtime_context import get_current_affair
    from domain.lifecycle.affairs.runtime import (
        set_wait_intent, WaitIntent, update_affair, get_affair,
    )
    from domain.lifecycle.state_machine import AffairStatus, WaitType
    from datetime import datetime, timedelta

    now = _clock.beijing_now_dt()

    # ─── 路径 A：reuse=<alarm_id>，复用现有 timer/routine ───
    if reuse_id > 0:
        # 找对应的闹钟（查 timer + routine，和重叠检测的数据源一致）
        target_alarm = None
        for a in list_pending_alarms("timer") + list_pending_alarms("routine"):
            if (a.get("id") or 0) == reuse_id:
                target_alarm = a
                break
        if not target_alarm:
            # 闹钟已触发或不存在 — 列出可用 pending 闹钟（timer + routine）让模型重选
            pending = list_pending_alarms("timer") + list_pending_alarms("routine")
            import json as _j_reuse_fallback
            timer_lines = []
            for a in pending[:5]:
                try:
                    p = _j_reuse_fallback.loads(a.get("payload_json") or "{}") or {}
                    r = p.get("reason", "")
                except Exception:
                    r = ""
                timer_lines.append(f"  · id={a.get('id')} {a.get('fire_at')}" + (f" ({r})" if r else ""))
            reuse_fallback = {
                "preview": True,
                "note": f"reuse={reuse_id} 对应的 timer 已触发或不存在。以下是当前可用的 pending timer, 请从中选一个 reuse:",
                "available_alarms": "\n".join(timer_lines) if timer_lines else "(当前没有任何 pending timer, 请用 rest(until=...) 新建)",
                "pre_rest_card": _build_pre_rest_card() or None,
            }
            return _j(reuse_fallback)

        target_fire_at = target_alarm.get("fire_at") or ""
        if show_card:
            # 上下文里还没有提示卡：预览模式，返回提示卡
            existing_payload_preview = {}
            try:
                import json as _j_preview
                existing_payload_preview = _j_preview.loads(target_alarm.get("payload_json") or "{}") or {}
            except Exception:
                pass
            return _j({
                "preview": True,
                "will_reuse_alarm_id": reuse_id,
                "fire_at": target_fire_at,
                "existing_reason": existing_payload_preview.get("reason", ""),
                "previous_mental_context": (existing_payload_preview.get("mental_context") or "").strip(),
                "pre_rest_card": _build_pre_rest_card() or None,
                "message": (
                    f"⏸️ 预览：将复用 timer 闹钟 #{reuse_id}（{target_fire_at}）休息。"
                    "看完提示卡决定要不要补 todo/project 的事，处理完再调 rest 任意参数进入休息。"
                    "带留言时用 mental_mode 选：replace（默认）=整条重写上面那条"
                    "（像重写便签：过时的删、有效的留、新的补）；append=在旧留言后追加补充。"
                ),
            })
        # 留言写盘（2026-12-03 zhp 场景推演定稿）：replace=原样存储（整条
        # 替换）；append=忠实拼接在上一条后（旧留言仍有效的补充场景）。
        # 框架按所选动词机械执行，永不背自动留言原文。
        import json as _j_reuse
        try:
            existing_payload = _j_reuse.loads(target_alarm.get("payload_json") or "{}") or {}
        except Exception:
            existing_payload = {}
        previous_mental = (existing_payload.get("mental_context") or "").strip()
        # 写回闹钟 payload (直接 UPDATE, 不 cancel+rebuild)
        if mental:
            new_payload = dict(existing_payload)
            new_payload["mental_context"] = (
                mental if mental_mode == "replace"
                else (previous_mental + ("\n\n" if previous_mental else "") + mental).strip()
            )
            try:
                from domain.lifecycle.alarms import update_alarm_payload
                update_alarm_payload(reuse_id, new_payload)
            except Exception as exc:
                logger.warning("rest: reuse mental_context update failed: %s", exc)

        # 标 BLOCKED + 设 WaitIntent 复用 fire_at
        effective_mental = (
            mental if mental_mode == "replace"
            else (previous_mental + ("\n\n" if previous_mental else "") + mental).strip()
        ) if mental else previous_mental
        aid = get_current_affair()
        if aid:
            existing_affair = get_affair(aid)
            if existing_affair:
                update_affair(aid, status=AffairStatus.BLOCKED)
            intent = WaitIntent(
                wait_type=WaitType.UNTIL,
                resume_when=target_fire_at,
                reason=reason,
                resume_action="",
                meta={"reused_alarm_id": reuse_id},
            )
            set_wait_intent(aid, intent)

        return _j({
            _BLOCK_SENTINEL: True,
            "started": True,
            "set_alarm": False,
            "reused_alarm_id": reuse_id,
            "fire_at": target_fire_at,
            "existing_reason": existing_payload.get("reason", ""),
            "mental_context": effective_mental,
            "message": f"复用 timer 闹钟 #{reuse_id}（{target_fire_at}），已结束 session",
        })

    # ─── 路径 B：解析 until/hours 设新闹钟 ───
    target_dt = None
    if until:
        try:
            target_dt = datetime.fromisoformat(until)
            if target_dt.tzinfo is None:
                target_dt = target_dt.replace(tzinfo=_clock.BEIJING)
        except Exception as e:
            return registry.tool_error(f"invalid until: {e}")
    elif hours is not None:
        try:
            target_dt = now + timedelta(hours=float(hours))
        except Exception:
            return registry.tool_error("hours must be a number")

    # 设计: 上下文里还没有提示卡时 rest() 无参 = 看"睡前提示卡", 模型拿到后处理
    # 再决定怎么睡。之前这里永远只返 preview（把模型往 reuse/until 上逼——没事也
    # 得硬编个时间）；现在上下文里已有卡后的无参调用（或 confirm=true）→ 静眠
    # 真睡：不设闹钟，等外部事件唤醒。
    if target_dt is None and not show_card:
        aid = get_current_affair()
        if aid:
            existing_affair = get_affair(aid)
            if existing_affair:
                update_affair(aid, status=AffairStatus.BLOCKED)
            intent = WaitIntent(
                wait_type=WaitType.EVENT,
                resume_when="",
                reason=reason,
                resume_action="",
                meta={"silent": True},
            )
            set_wait_intent(aid, intent)
        return _j({
            _BLOCK_SENTINEL: True,
            "started": True,
            "affair_id": aid,
            "wake_at": None,
            "silent": True,
            "mental_context": mental,
            "message": (
                "已进入休息（未设闹钟）。有新消息、任务指派或日程闹钟时会自然唤醒——"
                "没事的时候不必硬给自己设一个时间。"
            ),
        })

    if target_dt is None:
        existing_timers = list_pending_alarms("timer")
        import json as _j_hint
        timer_lines = []
        suggested_reuse = None
        if existing_timers:
            for a in existing_timers[:5]:
                try:
                    p = _j_hint.loads(a.get("payload_json") or "{}") or {}
                    r = p.get("reason", "")
                except Exception:
                    r = ""
                timer_lines.append(f"  · id={a.get('id')} {a.get('fire_at')}" + (f" ({r})" if r else ""))
                if suggested_reuse is None:
                    suggested_reuse = a.get("id")
        card = _build_pre_rest_card() or ""
        no_args_preview = {
            "preview": True,
            "note": (
                "rest 无参数 = 预览睡前提示卡。看完后三选一：\n"
                "  · rest(reuse=<id>) 复用现有闹钟\n"
                "  · rest(until='...') 新建闹钟\n"
                "  · 再次 rest()（或 rest(confirm=true)）静眠——不设闹钟，"
                "等新消息/任务指派唤醒。\n"
                "无事可等或阻塞在别人身上时选静眠即可，不必硬给自己设一个时间。"
            ),
            "will_reuse_alarm_id": suggested_reuse,
            "pre_rest_card": card or None,
            "available_alarms": "\n".join(timer_lines) if timer_lines else "(无未触发 timer)",
        }
        return _j(no_args_preview)

    target_iso = _clock.to_storage_iso(target_dt)

    sleep_msg = f"进入休息，预计 {target_iso} 醒来。闹钟已设置。有新消息、任务指派或其他事件时会提前唤醒我。"

    # ── 查现有闹钟：精确同 fire_at OR ±10min 近似重叠 ──
    # 设计语义：模型 rest(until=15:00) 时如果已有 15:00（或 14:55-15:05）的 timer
    # → 报错提示"和 #X 重叠，用 reuse=X 复用"。模型看到 ID 后调用 rest(reuse=X) 复用。
    import json as _j_overlap
    from datetime import datetime as _dt

    def _parse_payload(a: dict) -> dict:
        try:
            return _j_overlap.loads(a.get("payload_json") or "{}") or {}
        except Exception:
            return {}

    target_dt_ts = target_dt.timestamp()
    overlap_alarm_id = 0
    overlap_alarm_fire_at = ""
    overlap_alarm_reason = ""
    for a in list_pending_alarms("timer") + list_pending_alarms("routine"):  # V6.1: 不含 awaiting_reply (语义不同, 不该互相干扰)
        fa = a.get("fire_at") or ""
        if not fa:
            continue
        try:
            other_dt = _dt.fromisoformat(fa)
            if other_dt.tzinfo is None:
                other_dt = other_dt.replace(tzinfo=now.tzinfo)
            diff = abs(other_dt.timestamp() - target_dt_ts)
            if diff <= 600:  # ±10min 视为重叠
                overlap_alarm_id = a.get("id") or 0
                overlap_alarm_fire_at = fa
                p = _parse_payload(a)
                overlap_alarm_reason = p.get("reason") or ""
                break
        except Exception:
            continue

    # 重叠 → 返回提示信息。若模型上下文里还没有提示卡，附带 pre_rest_card
    # 让模型先扫一眼要不要补 todo/project，处理完再 reuse 或换时间。
    if overlap_alarm_id:
        overlap_msg = (
            f"until={target_iso} 和现有 timer 闹钟 #{overlap_alarm_id}"
            f"（{overlap_alarm_fire_at}"
            + (f"，reason={overlap_alarm_reason}" if overlap_alarm_reason else "")
            + f"）重叠。\n"
            f"→ 复用现有 → rest(reuse={overlap_alarm_id}, mental_context='给未来的留言')\n"
            f"→ 换个时间 → rest(until='')"
        )
        if show_card:
            return _j({
                "preview": True,
                "overlap": True,
                "overlap_alarm_id": overlap_alarm_id,
                "pre_rest_card": _build_pre_rest_card() or None,
                "error_hint": overlap_msg,
                "message": (
                    f"⏸️ 预览：我设的 until={target_iso} 与现有 timer #{overlap_alarm_id}"
                    f"（{overlap_alarm_fire_at}）重叠。下面是我的睡前提示卡，看完决定："
                    f"补完待办后再 rest(reuse={overlap_alarm_id}) 真睡，"
                    f"或 rest(until='换的时间')。"
                ),
            })
        # 上下文里已有提示卡 → 直接返 overlap error（让模型选 reuse 或换时间，重复调不会卡）
        return registry.tool_error(overlap_msg)

    # until 路径：上下文里还没有提示卡 → 预览；已有卡 / 显式 confirm=true → 真睡
    if show_card:
        return _j({
            "preview": True,
            "will_set_until": target_iso,
            "pre_rest_card": _build_pre_rest_card() or None,
            "message": (
                f"⏸️ 预览：将在 {target_iso} 休息（新建 timer 闹钟）。"
                "看完提示卡决定要不要补 todo/project 的事，处理完再调 "
                f"rest(until='{target_iso}') 真睡。"
            ),
        })

    # 不重叠 → 设新闹钟
    payload = {
        "reason": reason,
        "mental_context": mental,
    }

    # ── 设置 WaitIntent + 标 BLOCKED + set_alarm ──
    from domain.lifecycle.state_machine import WaitType

    aid = get_current_affair()
    if not aid:
        # 兼容兜底（affair 不存在时仍允许设闹钟）
        try:
            set_alarm("timer", fire_at=target_iso, payload=payload)
        except Exception as exc:
            logger.warning("rest: set_alarm failed (no affair): %s", exc)
        return _j({
            _BLOCK_SENTINEL: True,
            "started": True,
            "affair_id": None,
            "wake_at": target_iso,
            "mental_context": mental,
            "message": sleep_msg,
        })

    intent = WaitIntent(
        wait_type=WaitType.UNTIL,
        resume_when=target_iso,
        reason=reason,
        resume_action="",
        meta={},
    )

    existing_affair = get_affair(aid)
    if existing_affair:
        update_affair(aid, status=AffairStatus.BLOCKED)
    else:
        logger.warning("_handle_rest: affair %s 不在 DB 中", aid)

    set_wait_intent(aid, intent)
    try:
        # set_alarm 内置 dedup：(event_kind="timer", fire_at=target_iso) 已有则 UPDATE payload
        # 我们只需调用即可，自动覆盖（但前面应该已经拦截重叠，这里是干净的新建）
        set_alarm("timer", fire_at=target_iso, payload=payload)
    except Exception as exc:
        logger.warning("rest: set_alarm failed: %s", exc)

    return _j({
        _BLOCK_SENTINEL: True,
        "started": True,
        "affair_id": aid,
        "wake_at": target_iso,
        "mental_context": mental,
        "message": sleep_msg,
    })


registry.register(
    name="rest",
    toolset="actions",
    schema={
        "name": "rest",
        "description": (
            "休息——设闹钟或静眠 + 结束 session（闹钟走 until/reuse 参数，详见参数说明）。"
            "收尾动作：睡前先把待办状态修正到位（做完的勾掉、新后续补成待办），再休息。"
            "两步式：本次上下文里还没有睡前提示卡时，首次调用返回提示卡（待办/灵感/"
            "闹钟清单），处理完再次调用（或 confirm=true）才真睡；上下文里已有提示卡"
            "则直接真睡。设了闹钟到点醒（期间新消息/任务指派会提前醒）；"
            "静眠等新消息/任务/闹钟自然醒。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "until": {
                    "type": "string",
                    "description": "ISO8601 唤醒时间。不填且不填 reuse = 静眠（不设闹钟，等外部事件唤醒）。",
                },
                "reuse": {
                    "type": "integer",
                    "description": "复用现有闹钟 id：只用睡前提示卡 ⏰ 行里的 #id（rest 首次调用就返回，最顺手）、本次 wake 日程段标注的 #N、或复用报错提示里查到的——别凭记忆传（上次看到的可能已触发）。和 until 二选一；都不填则静眠。",
                },
                "hours": {"type": "number", "description": "（兼容）睡多少小时，until 优先"},
                "mental_context": {"type": "string", "description": "给未来自己的留言"},
                "mental_mode": {
                    "type": "string",
                    "enum": ["replace", "append"],
                    "default": "replace",
                    "description": (
                        "留言写入方式（与 update_scratchpad 的 mode 同构）："
                        "replace=整条重写上一条留言（默认——留言是当前状态便签）；"
                        "append=在上一条后追加补充（旧留言仍有效时用）。"
                        "不带 mental_context 时本参数无效。"
                    ),
                },
                "reason": {"type": "string", "description": "为何休息（简短说明，内部记录）"},
                "confirm": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "显式跳过提示卡、直接真睡。default=false。一般不用传——"
                        "上下文里已有提示卡时再调 rest 会自动真睡。"
                        "仅在还没看过提示卡、又确定已处理完毕时传 confirm=true。"
                    ),
                },
            },
        },
    },
    handler=_handle_rest,
    check_fn=lambda: True,
    emoji="😴",
    reveals_tools_on=["record_thought"],  # V6: preview 时暴露"写思绪"
)


__all__ = []


# ── 语音输出（send_message 的 voice 路径）──────────────────────────


# ── 群聊通道发送（send_message 的 app:group:* 路径）──────────────
# 2026-11-06 zhp 定稿：群=通道，复刻单聊通道逻辑。群目录=domain/app_groups
# （data/groups.json）；消息账本=各成员实例 state.db（conversation_id=
# app:group:<gid>, chat_type=group 由通道 ID 派生，不单传类型）。
# 发送=自己记 out + 其他成员经通道统一入口广播，无本分支私货。

def _register_local_attachments(iid: str, files: list) -> tuple[list[dict], list[str]]:
    """本地文件→附件账本登记（群聊/语音通道共用，2026-11-10 附件一致性）。

    返回 (atts, failed)：atts=[{attachment_id, name, path, kind, size}]（与
    单聊上行 submit 透传结构同构，另含 attachment_id 便于账本寻址）；failed=
    登记失败的文件路径点名（007 切片A：不再静默跳过——「模型以为发到了、
    窗口却没有」的 bug 面之一，回执必须能说实话）。kind 判定收口到
    attachments.kind_from_ext（此前手写图片/视频集合，音频/文档登记不了）。
    ⚠ 2026-12-05 实锤：本函数引用的 _P 曾是别函数的局部导入——NameError
    被吞、登记静默全空，agent 发附件从 2026-11-10 起一个都没进过账本。"""
    import hashlib as _hashlib
    from pathlib import Path as _P

    from infrastructure.persistence.instance.attachments import (
        kind_from_ext, mime_from_ext, register_attachment,
    )

    atts: list[dict] = []
    failed: list[str] = []
    for f in files or []:
        try:
            fp = _P(f).expanduser()
            if not fp.is_file():
                failed.append(str(f))
                continue
            ext = fp.suffix.lower().lstrip(".")
            mime = mime_from_ext(ext)
            sha = _hashlib.sha256(fp.read_bytes()).hexdigest()[:16]
            att = register_attachment(
                instance_id=iid, source="local", source_key=sha,
                mime=mime, local_path=str(fp), size_bytes=fp.stat().st_size, sha256=sha)
            atts.append({"attachment_id": att.attachment_id, "name": fp.name,
                         "path": str(fp), "kind": kind_from_ext(ext),
                         "size": fp.stat().st_size})
        except Exception:
            logger.debug("attach register failed: %s", f, exc_info=True)
            failed.append(str(f))
    return atts, failed


def _send_app_group(channel: str, text: str, attach_files: list, fmt: str = "text") -> str:
    from domain.app_groups import (
        get_group,
        list_groups,
        member_context,
        policy_for_member,
    )
    from domain.messages import (
        group_id_from_channel,
        log_conversation,
    )
    from domain.lifecycle.voice_channel import submit_voice_channel_message
    from infrastructure.config import get_app_instance_id, get_instance_display_name

    gid = group_id_from_channel(channel)
    group = get_group(gid)
    if not group:
        _glist = "、".join(
            f"{g.get('name')}({g.get('gid')})" for g in list_groups()[:5]) or "（无群）"
        return _j({
            "sent": False, "channel": channel, "error":
                f"群 {gid} 不存在。可用群：{_glist}。频道格式 channel=app:group:<gid>。",
        })

    me = (get_app_instance_id() or "").strip()
    members = [str(m) for m in (group.get("members") or [])]
    if me and me not in members:
        return _j({
            "sent": False, "channel": channel, "error":
                f"你不是群「{group.get('name')}」成员（成员："
                + "、".join(get_instance_display_name(m) for m in members)
                + "），消息未发送。",
        })
    my_name = (get_instance_display_name(me) if me else "").strip() or "agent"

    # 附件登记（2026-11-10 zhp：通道差异工具内化——群聊不再丢附件，agent 调用
    # 无感：attachments=本地路径，工具内部登记→账本 attachments_json→前端渲染）。
    # 007 切片A：failed 点名带回执——不再静默跳过缺失文件。
    atts: list[dict] = []
    _attach_failed: list[str] = []
    if attach_files:
        atts, _attach_failed = _register_local_attachments(me, attach_files)

    # 自己账本记 out（群房视图以任一成员库为完整流；附件随行→气泡渲染）。
    # 全文入库（007 FR-019）——截断曾把超过 2000 字的群发正文无声砍掉。
    try:
        log_conversation(platform="app", conversation_id=channel, chat_type="group",
                         direction="out", text=text, sender_name=my_name,
                         attachments=atts or None, format=fmt or "text")
    except Exception:
        logger.debug("group own log failed", exc_info=True)

    # 其他成员广播（落账 in + 按各成员响应策略决定是否投递事件唤醒；
    # zhp 2026-11-06：全部查看=每条自动触发（窗口=emit 防抖合批）、
    # 被艾特查看=默认、不查看=只进账本不唤醒）。format 随通道统一入口透传。
    delivered, failed = [], []
    for iid in members:
        if iid == me:
            continue
        try:
            ctx = member_context(
                group=group, channel=channel, sender_name=my_name,
                member_id=iid, text=text,
                reply_how=(f"要在群里回应请用 send_message，channel={channel}"
                           "（群里所有成员都能看到）"),
            )
            pol = policy_for_member(iid, group.get("gid") or "")
            do_emit = pol == "all" or (pol == "mentioned" and ctx.get("mentioned"))
            r = submit_voice_channel_message(
                instance_id=iid, text=text, media="text", channel_id=channel,
                sender_id=me or "agent", sender_name=my_name,
                extra_payload=ctx,
                attachments=atts or None,
                format=fmt or "text",
                emit=do_emit,
            )
            (delivered if r.get("inserted") else failed).append(
                get_instance_display_name(iid))
        except Exception:
            logger.debug("group broadcast to %s failed", iid, exc_info=True)
            failed.append(get_instance_display_name(iid))

    # 注记只说真话（007 切片A，zhp 2026-12-04 确认的既有 bug 面）：群通道
    # 早已支持附件，旧文案「暂不支持已丢弃」是谎报；只有登记失败的文件
    # （缺失/读不到）才真的没随发。
    _attach_note = ""
    if _attach_failed:
        _attach_note = ("部分附件未能随发（登记失败或文件缺失，已丢弃）: "
                        + "; ".join(_attach_failed)
                        + "。如需分享请把文件路径写进消息正文。")

    # 发送成功 → 撤收条（与飞书/语音路径一致）
    if delivered:
        try:
            from application.ingress.reaction_state import clear_all_reactions_sync
            clear_all_reactions_sync()
        except Exception:
            pass

    return _j({
        "sent": True,
        "channel": channel,
        "format": fmt or "text",
        "group_name": group.get("name") or "",
        "delivered": delivered,
        "failed": failed,
        "attachments_error": _attach_note or None,
        "note": (f"已发到群聊「{group.get('name')}」"
                 + ("，已投递：" + "、".join(delivered) if delivered else "")
                 + ("；投递失败：" + "、".join(failed) if failed else "")
                 + (_attach_note or "")),
    })


def _send_voice_local(
    channel: str,
    text: str,
    context: dict,
    mention_user_ids: list,
    attach_files: list | None = None,
    fmt: str = "text",
) -> str:
    """语音输出通道：用 edge-tts 本地播放文本。

    不依赖飞书/微信 API，直接 TTS 播放。
    写 conversation_log（platform=voice）维护语音对话历史。
    返回和飞书/微信路径一致的 JSON 格式。

    注意：语音通道 = 口语短句朗读 + 控制台文字显示（一次调用两形态）。
    长文/链接/代码/路径**可以直接走本通道**：控制台渲染成可复制卡片，
    语音只念开头一句——不必绕飞书（飞书仍是并行的可选通道）。
    附件（2026-11-10 zhp：与群聊/飞书一致，通道差异工具内化）：登记进附件
    账本+落账 attachments_json→对话窗口渲染附件卡；TTS 只念文字不念图。
    """
    from interfaces.tools import registry

    if not text.strip():
        return registry.tool_error("voice: 文本为空")

    # 旧"群消息上下文禁声"闸已删（2026-11-10 zhp 定案）：它按"当前唤醒事件
    # 是群"劫持语音发送，把显式 channel=customer:*_voice（模型点名要对着
    # 本人说话）整条转发进群——小满在内部群任务里回主人语音一个字到不了，
    # 实证劫持。根因修复后，进语音路径的通道必然是模型显式点名的（必填制
    # +default 标记拦截已把隐式/模糊目标全部挡在解析层），闸失去存在意义；
    # 群会话里要对群说话走 app:group: 通道分支（_send_app_group 纯文本）。

    # TTS 播放。R-Speech（007 契约 §4）：只有 format=text 进 speak()——
    # markdown 不合成、不取提前播报偏移、不登记回声基准；照常上屏（agent_reply
    # 事件）、落账（全文+format+附件）、回执 sent:true（sent 语义=已投递）。
    sent = False
    err = None
    speaker_off = False
    from infrastructure.config import get_app_instance_id as _voice_gai

    iid = _voice_gai() or ""
    _is_md = (fmt or "text") == "markdown"
    if _is_md:
        sent = True
    try:
        if _is_md:
            pass   # 不合成（上方已置 sent=True）
        else:
            from infrastructure.perception.voice_output import speak, is_tts_enabled, get_tts_voice, get_tts_rate

            speaker_off = not is_tts_enabled(iid)
            if speaker_off:
                # 对方扬声器没开（右上角喇叭被关，2026-11-09 zhp 语义拍板）：
                # **只发文字**——TTS 跳过，但落账/前端文字下发照走。此前整段
                # tool_error 返回，"只发文字"是假的：文字也没发、模型还当发送
                # 失败重试（18:26 两次 express 重复调用实证）。
                sent = True
            else:
                from infrastructure.perception.web_voice import web_tts_rate, web_tts_voice

                voice = web_tts_voice(iid) or get_tts_voice(iid)
                rate = web_tts_rate()
                # 语音提前播报（2026-10-28 流式）：流式阶段已按句 TTS 过前 N 个字符，
                # 这里只播剩余尾巴；conversation_log 仍记全文。前缀为空/越界视为未提前播。
                prespeak = 0
                try:
                    from domain.lifecycle.runtime_context import get_voice_prespeak_offset

                    prespeak = get_voice_prespeak_offset()
                except Exception:
                    prespeak = 0
                speak_text = text[prespeak:] if prespeak > 0 else text
                # 长文守卫（2026-11-01 zhp："不能只在飞书发"——语音通道可直发文字）：
                # 控制台把全文渲染成可复制卡片，语音只念首句+提示，不整段念几分钟。
                if len(speak_text) > 800:
                    import re as _re

                    _m = _re.match(r"^[^。！？\n]{0,60}[。！？]?", speak_text)
                    spoken = (_m.group(0) if _m and _m.group(0).strip() else speak_text[:60]) \
                        + "——详细内容我发在对话窗口里。"
                    sent = bool(speak(spoken, voice=voice, rate=rate)) or prespeak > 0
                else:
                    # 尾巴为空（整句已提前播完）→ 不再调 TTS；prespeak>0 保证日志仍记全文
                    sent = (bool(speak(speak_text, voice=voice, rate=rate)) if speak_text.strip() else False) or prespeak > 0
    except FileNotFoundError:
        err = "/usr/bin/say not found（仅支持 macOS）"
    except Exception as exc:
        err = f"voice TTS error: {exc}"

    # 附件登记先于事件下发（007 切片A）：活窗事件要带结构化附件视图，而
    # 视图依赖登记出的 attachment_id。failed 点名带回执（不再静默跳过）。
    _voice_atts: list[dict] = []
    _attach_failed_voice: list[str] = []
    if sent and attach_files:
        try:
            from infrastructure.config import get_app_instance_id as _gai

            _voice_atts, _attach_failed_voice = _register_local_attachments(
                _gai() or "", attach_files)
        except Exception:
            logger.debug("voice attach register failed", exc_info=True)

    # 网页语音会话在听：回复文字下发前端（打断时音频停了文字还在）+
    # 作为 barge-in 的 partial 比对基准。关喇叭（speaker_off）同样下发——
    # 喇叭关=只闭嘴，文字照达（2026-11-09 zhp 语义）。
    # ⚠ 2026-11-05 zhp：只在真说出去（sent）才推——播报失败时前端照渲染
    # =「发送失败也渲染进对话框」，模型重试成功后再渲染一次=双重气泡。
    # 007 切片A：事件带 format 与结构化附件视图——此前 shell 事件只有 text
    # （活窗 tickHist 跳过 out 行），附件卡片要重开窗口才出现。
    if sent:
        try:
            from domain.messages.rich_content import attachment_views
            from infrastructure.perception.web_voice import get_web_voice_hub

            get_web_voice_hub().notify_agent_voice_reply(
                iid, text, format=fmt or "text",
                attachments=(attachment_views(_voice_atts, iid)
                             if _voice_atts else None))
        except Exception:
            pass

    # 写 conversation_log（维护语音对话历史，sense_conversation 可查）
    if sent:
        try:
            from domain.messages import log_conversation
            from infrastructure.config import get_instance_display_name

            # 通道归属（2026-11-05 zhp 通道抽象定稿）：输出的通道=当前对话场域
            # 的 chat_id（类型=音频，通道=具体 ID），不再是写死的无主假通道
            # voice_local_speaker——对话窗口是本通道 IM，渲染=库的投影。
            # 上下文缺 chat_id 时查库跟随输入侧已定义的通道（resolve 内置兜底）。
            from domain.lifecycle.voice_channel import resolve_voice_channel

            _voice_channel = resolve_voice_channel()

            out_sender = ""
            try:
                out_sender = (get_instance_display_name() or "").strip()
            except Exception:
                pass
            if not out_sender:
                out_sender = "我"

            log_conversation(
                platform="voice",
                conversation_id=_voice_channel,
                chat_type="dm",
                direction="out",
                # 全文入库（007 切片A FR-019）：写入侧不再截 2000——朗读侧
                # 裁剪在 TTS/prespeak，模型回看裁剪在读取侧（scheduler）。
                text=text,
                sender_name=out_sender,
                attachments=_voice_atts or None,
                format=fmt or "text",
            )
            # 回声比对基准与落账同源登记（2026-11-05 zhp 根治"回声闸失效"：
            # 通道化后 note_agent_reply 无人调用 → _agent_recent_text 窗口空
            # → coverage=0.00 → 文本闸/声纹闸全放行，回声递增句成串落账）。
            # prespeak 流式增量照旧，此处补全文登记，重复无害。
            # markdown 不登记（R-Speech：没说出去的话不做打断比对基准）。
            if not _is_md:
                try:
                    from infrastructure.config import get_app_instance_id
                    from infrastructure.perception.web_voice import get_web_voice_hub

                    _sess = get_web_voice_hub()._session
                    if _sess is not None and _sess.instance_id == (get_app_instance_id() or ""):
                        _sess.note_agent_reply(text[:2000])
                except Exception as note_exc:
                    logger.debug("echo window note failed: %s", note_exc)
        except Exception as exc:
            logger.debug("voice conversation_log failed: %s", exc)

        # 撤收条（和飞书路径一致）
        try:
            from application.ingress.reaction_state import clear_all_reactions_sync
            clear_all_reactions_sync()
        except Exception:
            pass

    if _is_md:
        note = "排版内容已显示在对话窗口（未朗读）。需要口头说明时另发一条 text。"
    elif speaker_off:
        note = ("对方扬声器没开（喇叭被关），这条只发了文字——用户听不到语音。"
                "之后回复继续用文字，除非用户重新打开喇叭。")
    else:
        note = "已通过语音播放。" if sent else f"语音播放失败（{err}）。"

    return _j({
        "sent": sent,
        "channel": channel,
        "format": fmt or "text",
        "text_length": len(text),
        "error": err,
        "note": note,
        "attachments_error": ("部分附件未能随发（登记失败或文件缺失，已丢弃）: "
                              + "; ".join(_attach_failed_voice))
        if _attach_failed_voice else None,
        "segments_sent": 1 if sent else 0,
        "segments_total": 1,
    })


# ── WeChat ClawBot 发送（send_message 的 wechat 路径）──────────────

def _send_wechat_clawbot(
    channel: str,
    text: str,
    context: dict,
    mention_user_ids: list,
) -> str:
    """通过 ClawBot API 发送微信私聊消息。

    channel 格式：wechat:dm:<user_id>
    user_id 形如 xxx@im.wechat。

    ClawBot 限制：
      - 必须带 context_token（从收到的消息里取），否则不能发
      - 仅私聊，不支持群聊
      - 不能主动推送（必须有 context_token 关联对话）
    """
    parts = channel.split(":", 2)
    if len(parts) < 3:
        return json.dumps({"sent": False, "channel": channel, "error": "channel 格式错误，应为 wechat:dm:<user_id>"}, ensure_ascii=False)
    kind, target_id = parts[1], parts[2].strip()
    if kind != "dm":
        return json.dumps({"sent": False, "channel": channel, "error": "ClawBot 仅支持私聊（dm），不支持群聊"}, ensure_ascii=False)

    # 读 ClawBot 凭证
    from infrastructure.config import get_app_instance_id, get_project_root
    iid = get_app_instance_id()
    if not iid:
        return json.dumps({"sent": False, "error": "无法确定当前实例 ID"}, ensure_ascii=False)

    bot_token = ""
    import os as _os
    bot_token = (_os.getenv("WECHAT_BOT_TOKEN") or "").strip()
    if not bot_token:
        # 从实例 secrets.env 读
        secrets_path = get_project_root() / "apps" / iid / "config" / "secrets.env"
        if secrets_path.exists():
            for line in secrets_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line.startswith("WECHAT_BOT_TOKEN="):
                    bot_token = line.split("=", 1)[1].strip().strip('"').strip("'")
                    break
    if not bot_token:
        return json.dumps({"sent": False, "error": "WECHAT_BOT_TOKEN 未配置（在 secrets.env 中填）"}, ensure_ascii=False)

    # 从 runtime_context 拿 ClawBot context_token（handler 在入站时存的）
    context_token = ""
    try:
        from domain.lifecycle.runtime_context import get_current_context_token
        context_token = get_current_context_token() or ""
    except Exception:
        pass
    # fallback：从 _REPLY_CONTEXT 取（跨线程可见）
    if not context_token:
        try:
            ctx = _REPLY_CONTEXT.get(iid) or {}
            context_token = str(ctx.get("wechat_context_token") or "")
        except Exception:
            pass

    if not context_token:
        return json.dumps({
            "sent": False,
            "channel": channel,
            "error": "ClawBot 需要 context_token 才能回复（当前会话没有微信上下文）。ClawBot 不支持主动推送。",
        }, ensure_ascii=False)

    # 超长文本分段发送（替代旧 text[:2000] 静默截断）。
    # 详见 interfaces/ingress/text_segmenter.py。
    from interfaces.ingress.text_segmenter import split_text_for_send

    max_len = 2000  # ClawBot 单条上限，与 WeChatClawBotAdapter.capabilities.max_text_length 对齐
    segments = split_text_for_send(text, max_len)

    # ClawBot 发送 header（跟 getupdates 一样）
    import base64 as _b64
    import random as _rnd
    import uuid as _uuid
    headers = {
        "Content-Type": "application/json",
        "AuthorizationType": "ilink_bot_token",
        "Authorization": f"Bearer {bot_token}",
        "X-WECHAT-UIN": _b64.b64encode(str(_rnd.randint(0, 0xFFFFFFFF)).encode()).decode(),
        "iLink-App-Id": "bot",
        "iLink-App-ClientVersion": "132100",
    }

    # ClawBot 2.4.4 sendmessage 格式（来自 npm 包 send.js buildTextMessageReq）：
    # body = { msg: { to_user_id, client_id, message_type:2(BOT), message_state:2(FINISH),
    #                 item_list: [{type:1, text_item:{text:...}}], context_token } }
    def _do_send(seg_text: str) -> dict:
        import httpx
        payload = {
            "msg": {
                "from_user_id": "",
                "to_user_id": target_id,
                "client_id": f"openclaw-weixin-{_uuid.uuid4().hex[:16]}",
                "message_type": 2,
                "message_state": 2,
                "item_list": [{"type": 1, "text_item": {"text": seg_text}}],
                "context_token": context_token,
            }
        }
        with httpx.Client(timeout=30) as c:
            r = c.post(
                "https://ilinkai.weixin.qq.com/ilink/bot/sendmessage",
                headers=headers,
                json=payload,
            )
            r.raise_for_status()
            return r.json()

    import time as _time
    sent_count = 0
    first_err: str | None = None
    try:
        for idx, seg in enumerate(segments):
            try:
                result = _do_send(seg)
            except Exception as exc:
                # 单段失败：记录但不中断，继续发后续段（保留已发段）
                logger.warning(
                    "send_message wechat: segment %d/%d send failed: %s",
                    idx + 1, len(segments), exc,
                )
                if first_err is None:
                    first_err = str(exc)
            else:
                if isinstance(result, dict) and (
                    not result or result.get("ret") == 0 or result.get("errcode") == 0
                ):
                    sent_count += 1
                else:
                    if first_err is None:
                        first_err = f"ClawBot API returned: {result}"
                    logger.warning(
                        "send_message wechat: segment %d/%d rejected: %s",
                        idx + 1, len(segments), result,
                    )
            # ClawBot 限速比飞书紧，段间稍等；末段无需 sleep
            if idx < len(segments) - 1:
                _time.sleep(0.3)

        if sent_count > 0:
            logger.info(
                "send_message wechat: sent %d/%d segments OK (target=%s)",
                sent_count, len(segments), target_id[:20],
            )
            # 记录到 conversation_log：只记第一段，避免一条回复拆成 N 条污染对话史检索。
            # text 字段加尾标记表明这是分段回复的首段。
            first_seg = segments[0]
            log_text = first_seg if len(segments) == 1 else first_seg + " ……（共 %d 段）" % len(segments)
            try:
                from domain.messages import log_conversation
                from infrastructure.config import get_instance_display_name
                out_sender = (get_instance_display_name() or "").strip() or "我"
                log_conversation(
                    platform="wechat",
                    conversation_id=target_id,
                    chat_type="dm",
                    direction="out",
                    text=log_text,
                    sender_name=out_sender,
                )
            except Exception as _le:
                logger.debug("wechat log_conversation failed: %s", _le)
            return json.dumps({
                "sent": True,
                "channel": channel,
                "text": first_seg,          # 向后兼容：取首段
                "segments_sent": sent_count,
                "segments_total": len(segments),
                **({"error": first_err} if first_err else {}),
            }, ensure_ascii=False)
        else:
            return json.dumps({
                "sent": False,
                "channel": channel,
                "segments_sent": 0,
                "segments_total": len(segments),
                "error": first_err or "ClawBot send failed",
            }, ensure_ascii=False)
    except Exception as exc:
        logger.error("send_message wechat send failed: %s", exc)
        return json.dumps({
            "sent": False,
            "channel": channel,
            "segments_sent": sent_count,
            "segments_total": len(segments),
            "error": str(exc),
        }, ensure_ascii=False)


# ──────────────────────────────── 退役工具(handler-only, schema 不暴露) ────────────────────────────────
# 这些工具的 schema 不再注入 system prompt(模型看不到自然不会主动调), 但 handler 保留:
#   - 历史 session 的 tool_calls 重放仍能 dispatch
#   - 模型偶尔幻觉调用时返回 _deprecated_hint, 引导改用新家
#
# 迁移目标见 commit 注释和 docs/design/tool-and-storage-rfc.md (待补)
# 退役时间: 2026-07-17


