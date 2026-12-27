"""语音会话专用工具（2026-10-29 建；2026-11-01 终稿定稿：纯状态查询）。

get_latest_input = 聆听信号层对 agent 的唯一查询：**当前用户说完了吗**。
不携带转写内容（内容永远走事件通知，事件里已有就不重复搬运）；语义是否
完整、要不要回应，由模型自己判断。与 rest 解耦——查询不置任何状态。

三态：
  ① asr_active=true → 他还在说话（录音/转写活跃）——别出声，等事件；
  ② is_done=true（沉默 ≥ 阈值）→ 用户没有说话了，大概率是说完了；
 ③ 之间（刚停但未满阈值）→ 可能在组织语言，结合停顿时长自己判断。
"""
from __future__ import annotations

import json
from typing import Any, Dict

from interfaces.tools import registry

# 会话快照里给发送关卡（domain.lifecycle.communication）用的字段——关卡经同一个
# 快照跨进程取「对方这一轮说完没」。它们不随回执出：模型看到的返回字段不变。
_SEND_GATE_FIELDS = ("other_holds_floor",)


def _latest_input_reply(snapshot: Dict[str, Any], attending: str,
                        attention_note: str) -> str:
    """组装 get_latest_input 的成功返回（直调/跨进程两条路径共用，单一来源）。"""
    public = {k: v for k, v in snapshot.items() if k not in _SEND_GATE_FIELDS}
    return json.dumps(
        {"ok": True, **public,
         "attending": attending or "全部声纹人",
         **({"attention_note": attention_note} if attention_note else {})},
        ensure_ascii=False,
    )


def _handle_get_latest_input(args: Dict[str, Any], **kwargs) -> str:
    """纯状态查询（2026-11-01 终稿 + zhp 口述）：只答"说完没"，不带内容。

    attention 参数（2026-11-02 zhp 注意力机制）：指定后只听该声纹人、以
    TA 的停顿做截断（其他声音不延长轮次）；可覆盖；会话级——重连重置。

    worker 进程内无会话 → HTTP 回环 master 取快照（与静默期工具同一兜底）。
    """
    try:
        from infrastructure.config import get_app_instance_id
        from infrastructure.perception.web_voice import get_web_voice_hub

        iid = get_app_instance_id() or ""
        session = get_web_voice_hub()._session
        if not iid or session is None or session.instance_id != iid:
            resp = _remote_session_control(
                "get_latest_input", {"attention": str(args.get("attention") or "")}
            )
            if resp is None or not resp.get("ok"):
                if resp is None or resp.get("code") == "no_session":
                    err = "当前没有活跃的语音会话（用户不在线上）"   # 原无会话文案
                else:
                    err = str(resp.get("error") or "跨进程调用语音会话失败")
                return json.dumps({"ok": False, "error": err}, ensure_ascii=False)
            return _latest_input_reply(resp.get("snapshot") or {},
                                       str(resp.get("attending") or ""),
                                       str(resp.get("attention_note") or ""))
        attention_note = ""
        _want = str(args.get("attention") or "").strip()
        if _want:
            attention_note = session.set_attention_speaker(_want)
        snapshot = session.latest_input_snapshot()
        try:
            attending = session.attention_label()
        except Exception:
            attending = ""
        return _latest_input_reply(snapshot, attending, attention_note)
    except Exception as exc:
        return json.dumps({"ok": False, "error": f"get_latest_input failed: {exc}"}, ensure_ascii=False)


def _handle_resume_tts_playback(args, **kwargs):
    """续播被打断的播报（模型判误打断后手动调用，2026-12-01 zhp 需求3）。

    进程内有会话直调；worker 进程内无会话 → HTTP 回环 master 的
    session_control("resume_tts")（与 get_latest_input 同一兜底架构位）。
    返回 master 的 res dict 原样（ok/resumed_segments/total/preview）。
    """
    try:
        include = bool(args.get("include_interrupted"))
        session = _voice_session()
        if session is not None:
            res = session.resume_tts_playback(include_interrupted=include)
        else:
            res = _remote_session_control("resume_tts",
                                          {"include_interrupted": include})
            if res is None:
                res = {"ok": False, "error": "当前没有活跃的语音会话（用户不在线上）"}
        if not res.get("ok"):
            return json.dumps({"ok": False,
                               "error": str(res.get("error") or "续播失败")},
                              ensure_ascii=False)
        return json.dumps({"ok": True,
                           "resumed_segments": int(res.get("resumed_segments") or 0),
                           "total": int(res.get("total") or 0),
                           "preview": str(res.get("preview") or "")},
                          ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"ok": False,
                           "error": f"resume_tts_playback failed: {exc}"},
                          ensure_ascii=False)


def _voice_session():
    """取当前实例的活跃语音会话（无则 None）。"""
    from infrastructure.config import get_app_instance_id
    from infrastructure.perception.web_voice import get_web_voice_hub

    iid = get_app_instance_id() or ""
    session = get_web_voice_hub()._session
    return session if (iid and session and session.instance_id == iid) else None


def _remote_session_control(action: str, params: Dict[str, Any]):
    """worker 进程兜底：进程内拿不到会话 → HTTP 回环调 master。

    会话对象挂在 master 的 HTTP server 进程内（004 进程拆分后 worker 内
    hub._session 必空），经 POST /internal/voice/session_control 操作真实
    会话。返回 master 的 JSON dict；非 worker 进程（master 内同样无会话）
    或传输失败返回 None，调用方回落进程内"无会话"原语义。
    """
    try:
        from infrastructure.config import get_app_instance_id
        from infrastructure.perception.web_voice import voice_session_control_cross_process

        iid = get_app_instance_id() or ""
        if not iid:
            return None
        return voice_session_control_cross_process(iid, action, params)
    except Exception:
        return None


def _handle_set_silent_period(args, **kwargs):
    """进入闲置档（2026-11-02 zhp 设计；12-11 四模式定两档：待机/聆听）。

    进程内有会话直调；worker 进程内无会话 → HTTP 回环 master
    （2026-11-05 修复跨进程误报"当前没有活跃的语音会话"）。
    """
    import json as _json
    from infrastructure.perception.voice import settings as _voice_settings

    try:
        minutes = float(args.get("minutes") or 0)          # 0=无限期
        # keywords 已废除（2026-11-10 zhp：静默唤醒词与实例「唤醒词」合体，
        # 同一词表 perception.wake_words，模型不得自定义）——args 一律忽略。
        # 档位（2026-12-11 zhp）：缺省待机（本地只听唤醒词，别的话不转写不
        # 记录），listen=true 聆听（云端转写照常记录）。11-11 曾定「模型进
        # 的永远是聆听」（当时待机=进去出不来的长期档）；12-11 起待机是缺省
        # 闲置档、喊唤醒词即回对话，所以缺省跟着缺省闲置档走。
        persist = not bool(args.get("listen"))
        session = _voice_session()
        if session is not None:
            session.enter_silent_period(minutes=minutes,
                                        reason="模型设置", persist=persist,
                                        rest=persist)
            keywords = list(session._silent_keywords)
        else:
            resp = _remote_session_control("set_silent_period",
                                           {"minutes": minutes, "persist": persist})
            if resp is None or not resp.get("ok"):
                if resp is None or resp.get("code") == "no_session":
                    err = "当前没有活跃的语音会话"      # 原无会话文案（agent 可读不变）
                else:
                    err = str(resp.get("error") or "跨进程调用语音会话失败")
                return _json.dumps({"ok": False, "error": err}, ensure_ascii=False)
            keywords = list(resp.get("keywords") or [])
        dur = f"{minutes:g}分钟" if minutes > 0 else "无限期"
        kw = "、".join(keywords) if keywords else "无"
        if persist:
            note = (
                f"已进入待机（{dur}）：本地只听唤醒词「{kw}」，别的话不转写不记录；"
                f"喊「{kw}」会叫醒我并回到对话。"
            )
        else:
            note = (
                f"已进入聆听（{dur}，唤醒词「{kw}」）：期间转写照常记录（每条带时间，"
                "get_silent_log 可查）但不叫醒我；喊唤醒词会汇总叫醒我。"
            )
        return _json.dumps({
            "ok": True,
            "note": note + (
                f"这一档会被记住：之后每轮对话闲置 {int(_voice_settings.SILENT_AUTO_S)} 秒"
                "都回到这里。"
                "接下来可能还有一两条残余的信息事件进来（置位前已入队在途），属正常现象。"
            ),
            "keywords": keywords,
            "persist": persist,
            "hint": "残余事件若唤醒我，简短交代即可，不必当作用户在叫我；"
                    "回对话=对方喊唤醒词，或我调 end_silent_period。",
        }, ensure_ascii=False)
    except Exception as exc:
        return _json.dumps({"ok": False, "error": str(exc)[:120]}, ensure_ascii=False)


def _handle_end_silent_period(args, **kwargs):
    import json as _json
    try:
        session = _voice_session()
        if session is not None:
            if not session._in_silent():
                return _json.dumps({"ok": True, "note": "当前不在静默期"}, ensure_ascii=False)
            n = len(session._silent_buf)
            session.end_silent_period(trigger="模型手动结束")
            if n:
                session._silent_flush("（模型手动结束静默期）")
            return _json.dumps({"ok": True, "note": f"静默期已结束（收集 {n} 条已丢弃/或已汇总）"},
                               ensure_ascii=False)
        # worker 兜底：无会话/传输失败按原"不在静默期"友好语义回落；
        # master 侧真实异常（ok=False 无 no_session 码）则如实透传
        resp = _remote_session_control("end_silent_period", {})
        if resp is not None and resp.get("ok") and resp.get("in_silent"):
            return _json.dumps(
                {"ok": True,
                 "note": f"静默期已结束（收集 {resp.get('collected', 0)} 条已丢弃/或已汇总）"},
                ensure_ascii=False,
            )
        if resp is not None and not resp.get("ok") and resp.get("code") != "no_session":
            return _json.dumps({"ok": False,
                                "error": str(resp.get("error") or "跨进程调用语音会话失败")},
                               ensure_ascii=False)
        return _json.dumps({"ok": True, "note": "当前不在静默期"}, ensure_ascii=False)
    except Exception as exc:
        return _json.dumps({"ok": False, "error": str(exc)[:120]}, ensure_ascii=False)


def _handle_get_silent_log(args, **kwargs):
    import json as _json
    import time as _time
    try:
        session = _voice_session()
        if session is not None:
            last_n = int(args.get("last_n") or 100)
            buf = session._silent_buf[-last_n:]
            payload = {
                "ok": True,
                "in_silent": session._in_silent(),
                "total": len(session._silent_buf),
                "entries": [
                    {"time": _time.strftime("%H:%M:%S", _time.localtime(ts)), "text": t}
                    for ts, t in buf
                ],
            }
        else:
            resp = _remote_session_control("get_silent_log",
                                           {"last_n": int(args.get("last_n") or 100)})
            if resp is None or not resp.get("ok"):
                if resp is None or resp.get("code") == "no_session":
                    err = "当前没有活跃的语音会话"      # 原无会话文案
                else:
                    err = str(resp.get("error") or "跨进程调用语音会话失败")
                return _json.dumps({"ok": False, "error": err}, ensure_ascii=False)
            payload = {
                "ok": True,
                "in_silent": bool(resp.get("in_silent")),
                "total": int(resp.get("total") or 0),
                "entries": list(resp.get("entries") or []),
            }
        return _json.dumps(payload, ensure_ascii=False)
    except Exception as exc:
        return _json.dumps({"ok": False, "error": str(exc)[:120]}, ensure_ascii=False)


registry.register(
    name="set_silent_period",
    toolset="senses",
    schema={
        "name": "set_silent_period",
        "description": (
            "把语音收音切到闲置档：我不被语音打扰，对方喊唤醒词才叫醒我。"
            "两个档——缺省是待机：本地只听唤醒词，别的话不转写、不记录；"
            "listen=true 是聆听：照常转写并记录期间的话，但不叫我。"
            "对方明确让我先静一静/去待机/别插话时用；对方正在跟我对话、没让我"
            "退时不要用。系统提醒「连续 N 条语音事件未回复」是另一回事——那几句"
            "多半不是冲我来的，降不降档由我自己判断，不必等对方先开口。"
            "选定的档会被记住，之后每轮对话闲置都回到这一档；"
            "回对话=对方喊唤醒词，或我调 end_silent_period。"
            "唤醒词由实例配置统一配置，不随本调用变化——需要调整唤醒词请告诉对方"
            "去实例配置里改。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "minutes": {
                    "type": "number",
                    "description": "在这一档停留多久（分钟）；0=一直，直到被唤醒词叫醒或我调 end_silent_period",
                },
                "listen": {
                    "type": "boolean",
                    "description": (
                        "true=聆听档：照常转写并记录期间的话，含唤醒词的那句才叫醒我；"
                        "false 或不填=待机档：本地只听唤醒词，别的话不转写、不记录"
                    ),
                },
            },
        },
    },
    handler=_handle_set_silent_period,
    check_fn=lambda: True,
    emoji="🔇",
    schema_visible=True,
)
registry.register(
    name="end_silent_period",
    toolset="senses",
    schema={
        "name": "end_silent_period",
        "description": (
            "手动让语音收音回到对话档（对方每句话都会叫我）。闲置档通常不需要它"
            "——对方喊唤醒词会自动回对话；用在我人在闲置档、又想听全量语音的时候"
            "（比如对方说了「别静默了」但没喊唤醒词）。"
        ),
        "parameters": {"type": "object", "properties": {}},
    },
    handler=_handle_end_silent_period,
    check_fn=lambda: True,
    emoji="🔊",
    schema_visible=True,
)
registry.register(
    name="get_silent_log",
    toolset="senses",
    schema={
        "name": "get_silent_log",
        "description": (
            "查看聆听档收集的转写记录（汇总事件里被省略的前序内容在这里；"
            "待机档不转写，没有记录）。last_n 默认 100 条。"
        ),
        "parameters": {
            "type": "object",
            "properties": {"last_n": {"type": "number", "description": "最近 N 条"}},
        },
    },
    handler=_handle_get_silent_log,
    check_fn=lambda: True,
    emoji="📋",
    schema_visible=True,
)
registry.register(
    name="get_latest_input",
    toolset="senses",
    schema={
        "name": "get_latest_input",
        "description": (
            "检测对方当前是否说完了（纯状态查询，立即返回，不带转写内容——"
            "内容由事件通道送达）。三态：asr_active=true=他还在说话/转写活跃"
            "（别出声，等事件）；is_done=true=沉默≥阈值（默认3s），大概率"
            "说完了；之间=刚停未满阈值，可能还在组织语言。语义完整性与"
            "该不该回应由我自己判断——它只告诉我客观的说话状态。"
            "可选参数 attention：指定只听某个声纹人，以 TA 的"
            "停顿做截断、其他声音不再延长轮次；传 'all' 恢复听全部声纹人。"
            "指定效果持续到本次语音会话结束（重连重置）。返回里的 attending"
            "字段=当前在听谁。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "attention": {
                    "type": "string",
                    "description": "（可选）声纹人名字：只听 TA、以 TA 停顿截断；'all'=恢复全部",
                },
            },
        },
    },
    handler=_handle_get_latest_input,
    check_fn=lambda: True,
    emoji="📥",
    schema_visible=True,
)
registry.register(
    name="resume_tts_playback",
    toolset="senses",
    schema={
        "name": "resume_tts_playback",
        "description": (
            "续播被打断的播报。仅当对方打断后我判断是误打断（不是真要插话，"
            "比如环境嘈杂的误触发、半截无关词），且没播完的内容仍值得讲完"
            "时调用——从打断点把未播的段落重新合成播出。"
            "include_interrupted=true 时把被打断的半截句整句重播（对方只听"
            "到一半时用）；默认从下一段起续。对方打断后已经说了新内容的，"
            "不要调用——直接顺着新对话走。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "include_interrupted": {
                    "type": "boolean",
                    "description": "（可选）把被打断的半截句整句重播，默认从下一句续",
                },
            },
        },
    },
    handler=_handle_resume_tts_playback,
    check_fn=lambda: True,
    emoji="▶️",
    schema_visible=True,
)
