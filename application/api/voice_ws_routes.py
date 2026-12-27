"""HTTP/WS 路由：网页全双工语音会话。

仅 master 进程。两个入口：

  GET  /voice                 → 语音控制台页面（interfaces/web/voice-console）
  GET  /internal/voice/ws     → WebSocket：浏览器推 16k/16bit/mono PCM 二进制帧，
                                收下行 JSON（partial/sentence/echo_dropped/状态）。

下行消息（JSON）：
  {"type": "hello", "instance_id": ...}            连接成功（RTASR 已就绪）
  {"type": "partial", "text": ...}                 实时字幕（豆包中间结果；草稿预览，不算投递）
  {"type": "sentence", "text": ...}                这段话已投递（断句判断通过、通道行与事件
                                                   都已写入；先于 event_sent 到，页面据此
                                                   收起草稿。定稿到达时不再单独下发）
  {"type": "echo_dropped", "text": ...}            回声句被闸门丢弃
  {"type": "event_sent", "event_id":..., "text":...} utterance 已成事件（text=这段话全文）
  {"type": "agent_step", "name", "phase", "args", "result"}  执行步骤（思考/工具起止）
  {"type": "thinking_delta", "text": ...}          LLM 思考流式增量（攒批下发）
  {"type": "thinking_end", "text": ...}            一轮思考结束（全文）
  {"type": "agent_reply", "text", "format"?, "attachments"?}  send_message 回复全文（007 切片A：可携带格式与结构化附件视图，缺省不带键=旧前端按纯文本处理）
  {"type": "tts_segment", "text": ...}             一段 TTS 文字标签（紧随 WAV 二进制帧）
  {"type": "stop_tts"}                             通知停播（打断）
  {"type": "barge_in", "partial", ...}             检测到真人打断
  {"type": "other_speaker", "text", "speaker"}     声纹门禁拦截的他人说话
  {"type": "asr_error", "message": ...}            流式 ASR 错误
  {"type": "error", "message": ...}                会话错误（即将关闭）
  {"type": "stopped", ...}                         会话结束摘要

上行：二进制帧 = raw PCM；文本帧 {"type": "stop"} = 主动结束，
     {"type": "tts_playback", "state": "start"|"end"} = 浏览器播放起止回报，
     {"type": "playback_level", "rms_dbfs", "ts", "playing", "muted"} = 播放响度
     遥测（回声门，2026-12-25 施工单：前端在播放链上量实际播出的数字电平，
     约 150ms 一条；引擎能量门按它放宽，只降不升，没遥测退回老阈值）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
import time
from pathlib import Path

from aiohttp import WSMsgType, web

logger = logging.getLogger(__name__)

_PAGE_PATH = Path(__file__).resolve().parents[2] / "interfaces" / "web" / "voice-console" / "index.html"
_PANEL_PAGE_PATH = (
    Path(__file__).resolve().parents[2] / "interfaces" / "web" / "voice-panel" / "index.html"
)
_APP_SHELL_PATH = (
    Path(__file__).resolve().parents[2] / "interfaces" / "web" / "app-shell" / "index.html"
)
_SETTINGS_PAGE_PATH = (
    Path(__file__).resolve().parents[2] / "interfaces" / "web" / "app-shell" / "settings.html"
)
_GUIDE_PAGE_PATH = (
    Path(__file__).resolve().parents[2] / "interfaces" / "web" / "app-shell" / "guide.html"
)
# 007 切片A（T015）：app-shell 页面渲染库的本地副本目录（无构建单文件页面
# 的 vendor 资产经白名单路由提供，副本随仓库、离线可用）
_APP_VENDOR_DIR = Path(__file__).resolve().parents[2] / "interfaces" / "web" / "app-shell" / "vendor"
# 实例 id 形状（UUID 或测试里的短名）：写盘的接口拿它拼路径，先卡一道，不让 ../ 混进来
_INSTANCE_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,80}")


def _default_web_voice_instance() -> str:
    """默认语音会话实例（config/voice_sense.yaml 的 web_voice.default_instance）。"""
    try:
        import yaml

        from infrastructure.config import get_project_root

        cfg_path = get_project_root() / "config" / "voice_sense.yaml"
        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        return str((cfg.get("web_voice") or {}).get("default_instance") or "").strip()
    except Exception:
        return ""


def _voice_channel_for(instance_id: str, customer: str) -> str:
    """这次语音挂到哪个通道（2026-12-06 语音栈重构 B2：应用层解析后传给会话）。

    客户会话自带通道（会话按 customer=<cid> 挂到 customer:{cid}），这里返回
    空串、不解析；其余由实例的通道绑定决定。会话（基础设施层）不自己解析。
    """
    if customer:
        return ""
    from domain.lifecycle.voice_channel import resolve_bound_voice_channel

    return resolve_bound_voice_channel(instance_id)


async def _handle_voice_page(_: web.Request) -> web.Response:
    # 网页语音控制台已下线（2026-11-04 zhp：浏览器第二客户端会抢 Mac 端语音
    # 会话——"不应该存在网页控制台，彻底杜绝掉"）。410 明确迁移信号；
    # settings/enroll/history 等 /internal/voice API 保留（app-shell 继续消费）。
    return web.Response(
        status=410,
        text="voice web console retired — 语音入口已迁移至 Mac 客户端",
        headers={"Cache-Control": "no-store"},
    )


async def _handle_voice_panel_page(_: web.Request) -> web.StreamResponse:
    """菜单栏小面板（380×520 专用 UI，Mac 端壳加载的就是这页）。"""
    if not _PANEL_PAGE_PATH.exists():
        return web.Response(status=404, text="voice panel page missing")
    return web.FileResponse(_PANEL_PAGE_PATH, headers={"Cache-Control": "no-store"})


async def _handle_app_shell_page(_: web.Request) -> web.StreamResponse:
    """Mac 主窗口（app shell：实例侧栏 + 会话模块）。"""
    if not _APP_SHELL_PATH.exists():
        return web.Response(status=404, text="app shell page missing")
    return web.FileResponse(_APP_SHELL_PATH, headers={"Cache-Control": "no-store"})


async def _handle_settings_page(_: web.Request) -> web.StreamResponse:
    """系统设置页（app-shell 内嵌 iframe）。页面在 /app 下以绝对路径 /settings
    引用——相对路径会解析成 /settings.html 而路由不存在（2026-11-06 404 实锤），
    与 /app 同构注册。"""
    if not _SETTINGS_PAGE_PATH.exists():
        return web.Response(status=404, text="settings page missing")
    return web.FileResponse(_SETTINGS_PAGE_PATH, headers={"Cache-Control": "no-store"})


async def _handle_guide_page(_: web.Request) -> web.StreamResponse:
    """配置指南页（2026-11-10 zhp：独立简单文档——欢迎页与 sysOverlay 共用，
    与 /settings 同构注册；深链锚点 #models/#voice/#feishu/#wechat）。"""
    if not _GUIDE_PAGE_PATH.exists():
        return web.Response(status=404, text="guide page missing")
    return web.FileResponse(_GUIDE_PAGE_PATH, headers={"Cache-Control": "no-store"})


# ── app-shell vendor 静态资产（007 切片A T015）────────────────────────

_VENDOR_WHITELIST = {
    # 白名单文件名 → (仓库内文件名, MIME)。白名单外一律 404（不暴露目录）。
    "markdown-it.min.js": ("markdown-it.min.js", "text/javascript; charset=utf-8"),
}


async def _handle_app_vendor_asset(request: web.Request) -> web.Response:
    """GET /app/vendor/{name} —— app-shell 本地静态资产白名单路由。

    app-shell 是无构建单文件页面（/app 整文件提供，没有静态目录路由）；
    页面渲染库的本地副本经此白名单提供，长缓存（内容随版本走，版本参数
    在引用 URL 上做失效）。"""
    entry = _VENDOR_WHITELIST.get(request.match_info.get("name") or "")
    if entry is None:
        return web.Response(status=404, text="vendor asset not found")
    path = _APP_VENDOR_DIR / entry[0]
    if not path.is_file():
        return web.Response(status=404, text="vendor asset missing")
    return web.FileResponse(path, headers={
        "Content-Type": entry[1],
        "Cache-Control": "public, max-age=86400",
    })


# 活跃语音 WS 登记（2026-11-06 退出慢根治：SIGTERM 后 aiohttp runner.cleanup()
# 等 handler 自然退出，而 handler 卡在等客户端帧——shutdown 主动 close 让
# finally 落库链路走完，cleanup 秒过。实测此前一次收尾空等 38s）
_ACTIVE_VOICE_WS: set[web.WebSocketResponse] = set()


def _log_dropped_push(fut: "asyncio.Future") -> None:
    """推送任务异常回收：客户端已走=纯噪音，debug 记一笔即可。"""
    if fut.cancelled():
        return
    exc = fut.exception()
    if exc is not None:
        logger.debug("voice ws push dropped (client gone): %s", exc)


async def shutdown_voice_ws() -> None:
    """master shutdown 序列调用：关闭所有活跃语音 WS（handler 正常收尾落库）。"""
    for ws in list(_ACTIVE_VOICE_WS):
        try:
            await ws.close()
        except Exception:
            pass
    _ACTIVE_VOICE_WS.clear()


async def _handle_voice_ws(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse(heartbeat=25)
    await ws.prepare(request)
    _ACTIVE_VOICE_WS.add(ws)

    instance_id = (request.query.get("instance") or "").strip() or _default_web_voice_instance()
    if not instance_id:
        await ws.send_json({"type": "error", "message": "missing ?instance=<id> and no default configured"})
        await ws.close()
        return ws

    from infrastructure.perception.web_voice import get_web_voice_hub

    hub = get_web_voice_hub()
    loop = asyncio.get_running_loop()
    _client_gone = asyncio.Event()

    def _push(msg: dict) -> None:
        """RTASR 接收线程 → event loop（线程安全下行 JSON）。"""

        def _send() -> None:
            if ws.closed:
                return
            # 挂 done-callback 回收异常（2026-11-08：客户端早关时 send_json 抛
            # ClientConnectionResetError，裸 ensure_future 无人 await →
            # "Task exception was never retrieved" 刷屏；推送失败=客户端已走，纯噪音）
            fut = asyncio.ensure_future(ws.send_json(msg))
            fut.add_done_callback(_log_dropped_push)

        if not _client_gone.is_set():
            loop.call_soon_threadsafe(_send)

    def _push_binary(data: bytes) -> None:
        """TTS WAV → event loop（WS binary 帧，前端按帧类型区分音频/JSON）。"""

        def _send() -> None:
            if ws.closed:
                return
            fut = asyncio.ensure_future(ws.send_bytes(data))
            fut.add_done_callback(_log_dropped_push)

        if not _client_gone.is_set():
            loop.call_soon_threadsafe(_send)

    # 线程化（2026-11-07 死锁修复配套）：start_session 含旧会话 flush/豆包
    # 连接，可秒级阻塞——此前同步跑在事件循环上，卡一次全引擎 HTTP/WS 全停。
    # mode=前端收音意图随握手走（2026-11-09 双勾+自动待机根修）：dialog=
    # 点对话绝不进待机；缺省（旧页面/控制台）→ 引擎侧 11-06 默认待机。
    _mode = (request.query.get("mode") or "").strip().lower()
    _silent_intent = _mode if _mode in ("dialog", "silent", "persist") else None
    # customer=<cid>（2026-11-16 外部业务语音）：客户页语音会话——语音挂到
    # 该客户的既有窗口通道（customer:{cid}），声纹/注意力门强制关。
    _customer = (request.query.get("customer") or "").strip()
    _customer_name = (request.query.get("name") or "").strip()[:40]

    def _start() -> tuple[bool, str, int]:
        # 线程体：解析通道 → 起会话（解析可能读盘，留在工作线程里做）
        channel = _voice_channel_for(instance_id, _customer)
        return hub.start_session(instance_id, _push, _silent_intent, _customer,
                                 _customer_name, channel=channel)

    ok, message, token = await asyncio.to_thread(_start)
    if not ok:
        await ws.send_json({"type": "error", "message": message})
        await ws.close()
        return ws
    # hello 也收进 try（2026-11-08 孤儿会话根治）：客户端可能在 start_session
    # 的线程窗口内先断（实测 hello 撞 closing transport 抛异常——异常点在
    # try/finally 之前 → finally 不执行 → 会话无人 stop，孤儿占坑直到被下一条
    # 连接逐旧）。收进 try 后任何失败都走 finally 的 stop_session 对账清理。
    try:
        hub._session and hub._session.set_binary_push(_push_binary)
        logger.info("voice ws connected: instance=%s token=%s", instance_id[:8], token)
        await ws.send_json({"type": "hello", "instance_id": instance_id,
                            "channel_id": getattr(hub._session, "channel_id", "")})
        async for msg in ws:
            if msg.type == WSMsgType.BINARY:
                hub.feed_pcm(msg.data)
            elif msg.type == WSMsgType.TEXT:
                try:
                    control = msg.json()
                except Exception:
                    continue
                ctype = str(control.get("type") or "")
                if ctype == "stop":
                    break
                if ctype == "tts_playback":
                    session = hub._session
                    started = bool(control.get("state") == "start")
                    if session is not None:
                        session.note_browser_playback(started)
                    # 壳播放起止 → TTS 标记精确生命周期（2026-11-11 根修配套）：
                    # is_tts_active 从「合成入队+30s 过期」升级为「真播出/真播
                    # 完」——打断/回声判定窗口拿真值（note_web_playback 此前是
                    # 孤儿函数，浏览器模式也从未接过，标记只靠 30s 过期）
                    try:
                        from infrastructure.perception.voice_output import note_web_playback

                        note_web_playback(instance_id, started)
                    except Exception:
                        logger.debug("note_web_playback failed", exc_info=True)
                elif ctype == "tts_interrupted_at_seq":
                    # 浏览器回报：stop_tts 到达时正在播的段序号（假打断恢复起点）
                    session = hub._session
                    if session is not None:
                        session.note_interrupted_at_seq(control.get("seq"))
                elif ctype == "playback_level":
                    # 播放响度遥测（回声门，2026-12-25 施工单）：只进会话滚动窗，
                    # 不落任何账。高频轻量（~150ms 一条），解析失败静默丢——
                    # 遥测缺位时引擎自然退回老阈值，这里绝不阻塞 WS 主链。
                    session = hub._session
                    if session is not None and hasattr(session, "note_playback_level"):
                        try:
                            session.note_playback_level(
                                control.get("rms_dbfs"),
                                playing=bool(control.get("playing")),
                                muted=bool(control.get("muted")),
                            )
                        except (TypeError, ValueError):
                            pass
                elif ctype == "playback_stopped_at":
                    # 壳回报：打断时刻正在播的段号+文本（2026-11-09 zhp"打断
                    # 位置事件注入"）——随该用户话事件带出，agent 才知道
                    # "自己说到哪一句被掐断"（未播段清单早已带出，缺的是
                    # 正在播的这半句的位置）
                    session = hub._session
                    if session is not None:
                        session.note_playback_stopped_at(
                            control.get("seq"), str(control.get("text") or ""))
                elif ctype == "enroll_start":
                    # 声纹注册模式（系统设置入口）：注册期句子只入档不投递
                    # 2026-11-06 多声纹：target=重录指定档 / 缺省=录新档
                    session = hub._session
                    if session is not None:
                        session.begin_enrollment(
                            target_id=str(control.get("target") or "") or None,
                            label=str(control.get("label") or ""),
                            fresh=bool(control.get("fresh", False)),   # 缺省不清锚（2026-11-12 zhp「没成功就不要丢」）
                        )
                elif ctype == "enroll_cancel":
                    session = hub._session
                    if session is not None:
                        session.cancel_enrollment()
            elif msg.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
                break
    finally:
        _ACTIVE_VOICE_WS.discard(ws)
        _client_gone.set()
        # 带 token 对账：若本连接已被新连接逐旧，这里 no-op 不误杀接管者
        summary = await asyncio.to_thread(hub.stop_session, token)
        logger.info("voice ws closed: %s", summary)
        try:
            await ws.close()
        except Exception:
            pass
    return ws


async def _handle_voice_settings(request: web.Request) -> web.Response:
    """GET/POST /internal/voice/settings —— 前端实时配置（音色/灵敏度/倾听模式/提示词）。"""
    from infrastructure.perception.voice import settings as voice_settings
    from infrastructure.perception.web_voice import get_web_voice_hub

    hub = get_web_voice_hub()
    if request.method == "GET":
        instances = []
        try:
            from infrastructure.config import discover_active_instances, get_instance_display_name

            for iid in discover_active_instances():
                try:
                    instances.append({"id": iid, "name": get_instance_display_name(iid) or iid[:8]})
                except Exception:
                    instances.append({"id": iid, "name": iid[:8]})
        except Exception:
            instances = []
        return web.json_response({
            "settings": dict(hub.settings),
            "voices": voice_settings.TTS_VOICE_CANDIDATES,
            "rates": voice_settings.TTS_RATE_CANDIDATES,
            "sensitivities": [
                {"value": "low", "label": "低（办公吵/少误触发）"},
                {"value": "mid", "label": "中（默认）"},
                {"value": "high", "label": "高（安静房间/抢话即停）"},
                {"value": "custom", "label": "自定义（展开数值）"},
            ],
            "instances": instances,
            "default_instance": _default_web_voice_instance(),
        })
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid JSON"}, status=400)
    applied = hub.apply_settings(body or {})
    return web.json_response({"ok": True, "settings": applied})


def _silent_state_now(session: object, now: float | None = None) -> tuple[bool, bool]:
    """此刻的收音态（只读）：(在不在静默期, 是不是待机)。

    会话的 `_silent_until`：inf=无限期，>0=到期时刻，0=不在静默期。这里按时间算、
    不走会话自己的 `_in_silent()`——那个会把到期的静默期顺手关掉并推一条
    silent_exit，GET 不该有副作用。直接读私有字段是为了不动 web_voice.py（别的
    线在改）；字段不在（旧会话对象）就当不在静默期。"""
    until = getattr(session, "_silent_until", 0.0) or 0.0
    now = time.time() if now is None else now
    silent = until == float("inf") or (until > 0 and now < until)
    return silent, bool(silent and getattr(session, "_silent_persist", False))


async def _handle_voice_session_state(request: web.Request) -> web.Response:
    """GET /internal/voice/session_state?instance=<iid> —— 语音会话实况。

    声纹录制代开判定用（2026-11-07 zhp"录制完成恢复实例之前的状态"）：
    前端内存标记（voiceBoundInst/wantSession）会与实况漂移——录制前语音
    开着被误判未开→代开新会话→录完还原=把本来开着的语音关掉。判定
    一律以引擎 hub 会话为准：active=true 不代开、录完不动语音。

    收音态（2026-12-23 zhp「重启后显示对话、但说不了话——假的对话状态」）：
    页面刷新/重开窗口后重新接上一个没断的会话，壳对「已在会话中」直接回成功、
    引擎也不再发 silent_enter/hello，页面只能到这里问「此刻在不在待机」。
    silent=在静默期（待机或聆听），persist=待机；不在会话里两个都是 false。
    """
    from infrastructure.perception.web_voice import get_web_voice_hub

    instance = str(request.query.get("instance") or "").strip() or _default_web_voice_instance()
    session = get_web_voice_hub()._session
    active = session is not None and (not instance or session.instance_id == instance)
    silent, persist = _silent_state_now(session) if active else (False, False)
    return web.json_response({"ok": True, "active": active, "silent": silent, "persist": persist})


async def _handle_voice_enroll_ctl(request: web.Request) -> web.Response:
    """POST /internal/voice/enroll-ctl —— 声纹录制控制（HTTP）。

    2026-11-06：壳模式语音 WS 只推音频帧（Rust 侧无控制消息通道），
    设置页的录制请求原走页面 ws.send 在壳下到不了引擎——录制"完全无
    反应"的根因。改走 HTTP：{instance, action: start|cancel,
    target?, label?, fresh?}。前提=语音会话已开（录制吃实时麦克风推流）；
    未开时返回 need_voice，由前端引导先开语音。
    """
    from infrastructure.perception.web_voice import get_web_voice_hub

    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid JSON"}, status=400)
    instance = str(data.get("instance") or "").strip() or _default_web_voice_instance()
    action = str(data.get("action") or "")
    session = get_web_voice_hub()._session
    if session is None or (instance and session.instance_id != instance):
        return web.json_response({
            "ok": False, "need_voice": True,
            "error": "语音会话未开启——请先在主界面打开语音（麦克风）再录制声纹",
        })
    if action == "start":
        session.begin_enrollment(
            target_id=str(data.get("target") or "") or None,
            label=str(data.get("label") or ""),
            fresh=bool(data.get("fresh", False)),   # 缺省不清锚（2026-11-12 zhp「没成功就不要丢」：显式 fresh=true 才换血）
        )
    elif action == "cancel":
        session.cancel_enrollment()
    elif action == "finish":
        session.finish_enrollment()   # 用户读够了手动收口（2026-11-07 zhp）
    else:
        return web.json_response({"ok": False, "error": f"未知动作 {action}"}, status=400)
    return web.json_response({"ok": True, "action": action})


async def _handle_voice_enroll(request: web.Request) -> web.Response:
    """POST /internal/voice/enroll —— 上传注册音频（binary PCM 16k/16bit/mono）。

    body = 原始 PCM 字节（前端用现有麦克风流录 15 秒直接 POST）。
    """
    from infrastructure.perception import voiceprint as vp

    instance_id = (request.query.get("instance") or "").strip()
    if not instance_id:
        instance_id = _default_web_voice_instance()
    if not instance_id:
        return web.json_response({"ok": False, "error": "missing instance"}, status=400)
    body = await request.read()
    if len(body) < 16000 * 2 * 5:  # <5 秒
        return web.json_response({"ok": False, "error": "音频太短（至少 5 秒）"}, status=400)
    ok = vp.enroll(instance_id, body)
    if not ok:
        # 失败必须带原因（2026-10-30 事故：ok=false 无 error，前端只显示"音频不足"
        # 兜底文案，用户注册无感知失败）——区分模型不可用 vs 提取失败
        error = (
            "声纹模型不可用（models/speaker-embed 缺失或损坏）"
            if vp._extractor_failed or vp._get_extractor() is None
            else "声纹提取失败（15 秒内有效语音不足，请对着麦克风正常说话）"
        )
        return web.json_response({"ok": False, "error": error, "enrolled": False})
    return web.json_response({"ok": True, "enrolled": True})


async def _handle_voice_enroll_status(request: web.Request) -> web.Response:
    """GET /internal/voice/enroll?instance=… —— 查注册状态。DELETE 清除。"""
    from infrastructure.perception import voiceprint as vp

    instance_id = (request.query.get("instance") or "").strip() or _default_web_voice_instance()
    if not instance_id:
        return web.json_response({"ok": False, "error": "missing instance"}, status=400)
    if request.method == "DELETE":
        vp.clear(instance_id)
        return web.json_response({"ok": True, "enrolled": False})
    return web.json_response({"ok": True, "enrolled": vp.is_enrolled(instance_id)})


async def _handle_speakers(request: web.Request) -> web.Response:
    """GET /internal/voice/speakers —— 说话人列表。
    POST {speaker_id, role?, label?} —— 手动标注（"这是我"/"这是背景"）。
    DELETE —— 清空注册表（重学）。"""
    from infrastructure.perception.speaker_registry import get_speaker_registry

    instance_id = (request.query.get("instance") or "").strip() or _default_web_voice_instance()
    if not instance_id:
        return web.json_response({"ok": False, "error": "missing instance"}, status=400)
    registry = get_speaker_registry(instance_id)
    if request.method == "GET":
        return web.json_response({"ok": True, "speakers": registry.list_speakers()})
    if request.method == "DELETE":
        registry.clear()
        return web.json_response({"ok": True, "cleared": True})
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid JSON"}, status=400)
    sid = str(body.get("speaker_id") or "").strip()
    if not sid:
        return web.json_response({"ok": False, "error": "missing speaker_id"}, status=400)
    if body.get("role"):
        registry.set_role(sid, str(body["role"]))
    if body.get("label"):
        registry.set_label(sid, str(body["label"]))
    return web.json_response({"ok": True, "speakers": registry.list_speakers()})


async def _handle_voice_events(request: web.Request) -> web.Response:
    """GET /internal/voice/events —— 会话判定事件日志（调试灵敏度用）。"""
    from infrastructure.perception.web_voice import get_web_voice_hub

    session = get_web_voice_hub()._session
    events = session.recent_events() if session is not None else []
    return web.json_response({"events": events})


async def _handle_voice_history(request: web.Request) -> web.Response:
    """GET /internal/voice/history —— 最近对话历史（hub 级环形缓冲，跨会话存活）。

    前端页面加载时恢复对话流：item = {kind: user|agent|interrupt, text, ts}。

    ?instance=<id>（可选，2026-11-04）：切实例后前端要按实例取各自历史。
    历史条目本身不带产生时实例（hub.record_history 只落 kind/text/ts，
    条目级过滤不可行），故以 hub 当前语音会话实例为过滤键：会话正跑在
    该实例上 → 返回整份历史；不匹配（含无活跃会话）→ 空列表 + instance
    回显。不带参数行为不变（voice-panel 等旧消费方兼容）。
    """
    from infrastructure.perception.web_voice import get_web_voice_hub

    hub = get_web_voice_hub()
    want = (request.query.get("instance") or "").strip()
    if want:
        session = hub._session
        current = getattr(session, "instance_id", "") if session is not None else ""
        if current != want:
            return web.json_response({"history": [], "instance": want})
    return web.json_response({"history": hub.history()})


async def _handle_voice_push_tts(request: web.Request) -> web.Response:
    """worker 进程跨进程推 TTS（音频+段文本）→ master hub 收货裁决 → ws 会话。"""
    data = None   # 请求体读不出来时，下面的失败记账也要能走（2026-12-07：此前 data 未赋值，日志语句自己先崩，那一行反而丢了）
    try:
        import base64 as _b64
        data = await request.json()
        iid = str(data.get("instance") or "")
        text = str(data.get("text") or "")
        _s = data.get("seq")
        seq = int(_s) if _s is not None else -1   # ⚠ 不能写 `or -1`：seq=0 是
        # falsy，首段永远被吞成 -1 直推（18:36 实证"哈哈没事"播了、后续整段
        # 在排序缓冲死等 0——锚定段被拐走）
        t0 = float(data.get("t0") or 0.0)   # 合成开始时刻（清空水位裁决材料）
        reply_ts = float(data.get("reply_ts") or 0.0)   # 回复起点（抢话抑制/旧尾巴作废裁决材料）
        audio = _b64.b64decode(str(data.get("audio_b64") or ""))
        if not iid or not audio:
            return web.json_response({"ok": False, "reason": "instance/audio required"}, status=400)
        from infrastructure.perception.web_voice import get_web_voice_hub
        # 收货裁决下线程（2026-12-06 语音栈重构 B3）：插话失败门在"听到声音
        # 但还没转出字"时最多等 1 秒再判——不能把这 1 秒堵在事件循环上
        # （PCM 上行、播放回报、转写下行都走它）。
        ok = await asyncio.to_thread(
            get_web_voice_hub().push_tts_audio, iid, audio, text, seq, t0, reply_ts,
        )
        # ok is None = master 无该实例语音会话（页面没连）：音频注定无人听——
        # 丢弃、只回文字，正文账本里本来就有。不告警（zhp 2026-12-22「这个又
        # 不是异常」：控制台整体连的就是小满，别的实例没人听是正常拓扑——
        # 上过半天告警，他看完撤掉；判定拒绝/扣队 ok=False 同样只是正常裁决，
        # 都不动告警中心）。
        return web.json_response({"ok": bool(ok)})
    except Exception as exc:
        # 观测（2026-12-06）：此前 500 只回 body 不落日志——段被静默丢弃只能
        # 靠 HTTP access 行倒推（实弹：10:11:06 一段长音频 500 无声无息）。
        import logging as _log

        _log.getLogger(__name__).warning(
            "push_tts failed (audio_b64_len=%s iid=%s text=%r): %s",
            len(str(data.get("audio_b64") or "")) if isinstance(data, dict) else "?",
            data.get("instance") if isinstance(data, dict) else "?",
            (data.get("text") or "")[:24] if isinstance(data, dict) else "?",
            exc,
        )
        return web.json_response({"ok": False, "reason": str(exc)}, status=500)


async def _handle_voice_push_event(request: web.Request) -> web.Response:
    """worker 进程跨进程推 JSON 事件（agent_reply/思考流/执行明细）→ master hub → ws 会话。"""
    try:
        data = await request.json()
        iid = str(data.get("instance") or "")
        event = data.get("event")
        if not iid or not isinstance(event, dict):
            return web.json_response({"ok": False, "reason": "instance/event required"}, status=400)
        from infrastructure.perception.web_voice import get_web_voice_hub
        ok = get_web_voice_hub().push_event(iid, event)
        return web.json_response({"ok": bool(ok)})
    except Exception as exc:
        return web.json_response({"ok": False, "reason": str(exc)}, status=500)


async def _handle_voice_speak(request: web.Request) -> web.Response:
    """worker 进程跨进程提交待说文本（B5 合成归 master）→ master 本地合成。

    worker 只交「要说的话」（语音栈重构计划 B5 批原文）；音频不再经 HTTP
    回环——master 的合成线程在会话所在进程，outbox 首片判定拿到真会话，
    B4 流式自动点亮。reply_ts 由 worker 带过来（agent 在 worker 里
    mark_agent_reply_start，回复归属锚不能换进程重取）。判定门零改动：
    出声判定仍在 master 会话收货点。重型引擎（vits/qwen3）不经此端点——
    worker 本地旧路（「重型不进 master」）。
    """
    try:
        data = await request.json()
        iid = str(data.get("instance") or "")
        text = str(data.get("text") or "")
        voice = str(data.get("voice") or "")
        rate = str(data.get("rate") or "+0%")
        _rts = data.get("reply_ts")
        reply_ts = float(_rts) if _rts is not None else 0.0
        if not iid or not text:
            return web.json_response({"ok": False, "reason": "instance/text required"}, status=400)
        from infrastructure.perception import voice_output as _vo
        ok = await asyncio.to_thread(
            _vo.speak, text, voice=voice, rate=rate,
            instance_id=iid, reply_ts=reply_ts, local_master=True,
        )
        return web.json_response({"ok": bool(ok)})
    except Exception as exc:
        import logging as _log

        _log.getLogger(__name__).warning("voice speak submit failed: %s", exc)
        return web.json_response({"ok": False, "reason": str(exc)}, status=500)


async def _handle_voice_message(request: web.Request) -> web.Response:
    """POST /internal/voice/message —— 语音控制台的文字输入（2026-11-01 zhp）。

    复用业务层客户消息的同一入站范式——核心两步：record_inbound 落消息库 + 标准
    ``message`` 事件唤醒），**不新增任何消息通道类型**——通道只是来源之一
    （飞书/微信/网页同理），对模型来说这就是一条普通的「人类消息」；
    payload 带 reply_channel=voice（与语音 utterance 同款标记），回复
    自动路由回语音会话（TTS 出声 + 控制台文字）。落库让飞书/网页/语音
    的对话历史对模型是同一本账（recent_context / 会话续接都吃它）。
    """
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "body 必须是 JSON"}, status=400)
    text = str(body.get("text") or "").strip()
    instance_id = str(body.get("instance") or "").strip() or _default_web_voice_instance()
    attachments = _sanitize_attachments(body.get("attachments"), instance_id)
    if not text and not attachments:
        return web.json_response({"ok": False, "error": "text 必填"}, status=400)
    if not instance_id:
        return web.json_response({"ok": False, "error": "missing instance"}, status=400)
    # 实例存在性前置校验（2026-11-06 zhp"打字被吞+误报重复"）：实例被删后
    # 前端还停在旧 selId，落库目录不存在 → record 异常 → 被误报成"内容与
    # 上一条重复"（record_voice_inbound False 的三种语义被 submit 折叠了）。
    # 在此拦住给出真话。
    from infrastructure.config import get_project_root
    _cfg = get_project_root() / "apps" / instance_id / "config" / "app.yaml"
    if not _cfg.is_file():
        return web.json_response(
            {"ok": False, "error": "实例不存在或已被删除，请刷新页面重新选择"},
            status=400,
        )

    from domain.lifecycle.voice_channel import submit_voice_channel_message
    from infrastructure.perception.web_voice import get_web_voice_hub

    sender_id = str(body.get("sender_id") or "zhp")
    sender_name = str(body.get("sender_name") or "对方")

    # 通道统一入口（2026-11-05 zhp 通道抽象：落入通道、由通道触发事件）
    # ——文字框与 ws 麦共用，落账+事件都不随调用方分叉。
    # meta.media="text"（2026-11-09 zhp"会话中打字不上屏"根修）：打字不经
    # ws 语音流（引擎对打字无下行），渲染只能靠投影——tickHist 会话中分支
    # 靠它区分"ws 已实时上屏的语音行（跳）"与"文字行（必须渲染）"。
    res = submit_voice_channel_message(
        instance_id=instance_id, text=text, media="text",
        sender_id=sender_id, sender_name=sender_name,
        attachments=attachments,
        meta_json='{"media": "text"}',
    )
    if not res["inserted"]:
        return web.json_response({"ok": False, "error": "duplicate"}, status=200)
    # 控制台历史（刷新恢复用），与语音 utterance 同账
    try:
        _hub = get_web_voice_hub()
        _hub.record_history({"kind": "user", "text": text})
        # 打字提交=用户话提交（2026-11-09 需求2）：旧回复尾巴作废水位刷新
        _hub.note_user_submit(instance_id)
    except Exception:
        pass
    return web.json_response({"ok": True, "event_id": res["event_id"]})


_UPLOAD_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp",           # 图片
    ".mp4", ".mov", ".webm", ".m4v", ".avi", ".mkv",            # 视频（2026-11-14 zhp：粘贴/上传视频）
    ".mp3", ".m4a", ".wav", ".opus", ".aac", ".ogg", ".flac",   # 音频（007 切片A US4：语音附件窗口内播放）
    ".pdf", ".md", ".txt", ".docx", ".xlsx", ".csv", ".json",
    ".py", ".js", ".ts", ".html", ".css", ".yaml", ".yml", ".toml",
}
_UPLOAD_MAX_BYTES = 20 * 1024 * 1024        # 20MB（图片/文档）
_UPLOAD_VIDEO_MAX_BYTES = 200 * 1024 * 1024  # 200MB（视频放宽，与壳端 addAttFiles 同值）
_VIDEO_EXTS = {".mp4", ".mov", ".webm", ".m4v", ".avi", ".mkv"}


def _uploads_root(instance_id: str):
    """实例上传目录 apps/{iid}/uploads/（resolve 后，安全判定基准）。"""
    from pathlib import Path

    from infrastructure.config import get_project_root

    return (Path(get_project_root()) / "apps" / instance_id / "uploads").resolve()


def _sanitize_attachments(raw, instance_id: str) -> list[dict]:
    """消息附件白名单化：路径必须在本实例 uploads/ 内（防伪造路径读任意文件）。"""
    from pathlib import Path

    if not isinstance(raw, list):
        return []
    root = _uploads_root(instance_id)
    out = []
    for item in raw[:8]:
        if not isinstance(item, dict):
            continue
        try:
            p = Path(str(item.get("path") or "")).expanduser().resolve()
            p.relative_to(root)
        except Exception:
            continue
        out.append({
            "path": str(p),
            "name": str(item.get("name") or p.name)[:120],
            # 四类透传（007 切片A）：上传端点已按 kind_from_ext 判定，
            # 这里只做词汇白名单，非法值兜回 file
            "kind": item.get("kind") if item.get("kind") in ("image", "video", "audio", "file") else "file",
            "attachment_id": str(item.get("attachment_id") or "")[:64],
        })
    return out


async def _handle_voice_upload(request: web.Request) -> web.Response:
    """POST /internal/voice/upload —— 对话框拖拽/选择上传（2026-11-06）。

    multipart 单文件：field name=file。落 apps/{iid}/uploads/YYYYMMDD/，
    文件名去路径分量+时间戳前缀防覆盖。返回相对 ROOT 的 path（后续消息
    attachments 与 agent 读取都用它）。
    """
    instance_id = (request.query.get("instance") or "").strip() or _default_web_voice_instance()
    if not instance_id:
        return web.json_response({"ok": False, "error": "missing instance"}, status=400)
    if not request.can_read_body:
        return web.json_response({"ok": False, "error": "缺少文件"}, status=400)
    reader = await request.multipart()
    fname, data = "", b""
    while True:
        part = await reader.next()
        if part is None:
            break
        if part.name != "file":
            continue
        fname = part.filename or "file"
        # 分级上限（视频放宽）：ext 在流起始即已知，边收边按各自档位拦
        from pathlib import Path as _PathEarly

        _ext = _PathEarly(fname).suffix.lower()
        limit = (_UPLOAD_VIDEO_MAX_BYTES if _ext in _VIDEO_EXTS else _UPLOAD_MAX_BYTES)
        limit_desc = ("视频超过 200MB" if _ext in _VIDEO_EXTS else "文件超过 20MB")
        while True:
            chunk = await part.read_chunk(64 * 1024)
            if not chunk:
                break
            data += chunk
            if len(data) > limit:
                return web.json_response({"ok": False, "error": limit_desc}, status=400)
    if not data:
        return web.json_response({"ok": False, "error": "缺少文件"}, status=400)
    from pathlib import Path

    from domain.lifecycle.clock import beijing_now_dt

    ext = Path(fname).suffix.lower()
    if ext not in _UPLOAD_EXTS:
        return web.json_response({"ok": False, "error": f"不支持的类型 {ext or '(无扩展名)'}"}, status=400)
    safe_name = Path(fname).name.replace("\\", "_")[:80] or "file"
    day = beijing_now_dt().strftime("%Y%m%d")
    target_dir = _uploads_root(instance_id) / day
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{beijing_now_dt().strftime('%H%M%S')}-{safe_name}"
    target.write_bytes(data)
    from pathlib import Path as _P

    from infrastructure.config import get_project_root

    rel = str(_P(get_project_root()).joinpath("apps", instance_id, "uploads", day, target.name))
    # 007 切片A（US4/T034）：kind 判定收口 attachments.kind_from_ext；且所有
    # 类型都登记附件账本（此前只有图片登记）——agent 的 attachments 上行、
    # 窗口附件视图寻址（FR-032 只按登记结果读取）都依赖登记记录。登记失败
    # 不阻塞消息（宁无卡不丢文）。
    from infrastructure.persistence.instance.attachments import kind_from_ext, mime_from_ext

    kind = kind_from_ext(ext)
    attachment_id = ""
    try:
        import hashlib as _hash

        from infrastructure.config import get_app_instance_id
        from infrastructure.persistence.instance.attachments import (
            attachments_dir, ext_from_mime, register_attachment,
        )

        # 登记实例=本次上传的窗口实例（query 显式点名）优先——裸上下文里
        # get_app_instance_id() 会兜底成注册表第一实例（跨库写错桶的老坑），
        # 这里 query 才是权威。
        iid_now = instance_id or get_app_instance_id()
        mime = mime_from_ext(ext)
        sha = _hash.sha256(data).hexdigest()
        dest_ext = ext_from_mime(mime)
        if dest_ext == "bin":
            dest_ext = ext.lstrip(".") or "bin"   # 映射表外的扩展名保留原名
        dest = attachments_dir(iid_now) / f"{sha[:16]}.{dest_ext}"
        if not dest.exists():
            import shutil as _sh

            _sh.copy2(target, dest)
        att = register_attachment(
            instance_id=iid_now, source="upload",
            source_key=f"{day}/{target.name}", mime=mime,
            local_path=str(dest), size_bytes=len(data), sha256=sha,
        )
        attachment_id = att.attachment_id
    except Exception:
        logger.warning("upload 登记附件失败（非阻塞）", exc_info=True)
    return web.json_response({
        "ok": True, "path": rel, "name": safe_name, "kind": kind,
        "size": len(data), "attachment_id": attachment_id,
    })


async def _handle_voice_upload_read(request: web.Request) -> web.StreamResponse:
    """GET /internal/voice/uploads?instance=&p= —— 只读回显（历史气泡预览）。

    p 为绝对路径（或 uploads 内相对路径），白名单同上：必须落在该实例
    uploads/ 内，越界 403。
    007 切片A（US4/T035）：整读改 FileResponse——视频/音频能拖进度条的
    前提是 Range 分段读取（aiohttp FileResponse 原生 206/416），整读会把
    大文件一次性拉进内存再整体下发。
    """
    from pathlib import Path

    from infrastructure.persistence.instance.attachments import mime_from_ext

    instance_id = (request.query.get("instance") or "").strip() or _default_web_voice_instance()
    if not instance_id:
        return web.json_response({"ok": False, "error": "missing instance"}, status=400)
    raw = request.query.get("p") or ""
    try:
        p = Path(raw).expanduser().resolve()
        p.relative_to(_uploads_root(instance_id))
    except Exception:
        return web.json_response({"ok": False, "error": "路径越界"}, status=403)
    if not p.is_file():
        return web.json_response({"ok": False, "error": "not found"}, status=404)
    return web.FileResponse(p, headers={
        "Content-Type": mime_from_ext(p.suffix.lower()),
    })


async def _handle_voice_attachment_open(request: web.Request) -> web.Response:
    """POST /internal/voice/attachment_open —— 交给系统默认应用打开（007 US4/T037）。

    body: {"instance"?, "attachment_id"? | "path"?}。范围=已登记附件（get_attachment
    自动跨实例寻址）或本实例 uploads/ 内路径（FR-032）；越界 403、缺失 404。
    打开走 platform_compat.open_with_system_app（参数列表，不经 shell；macOS
   =open / Linux=xdg-open / Windows=os.startfile，平台分支只在兼容层）。
    """
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "body 必须是 JSON"}, status=400)
    from pathlib import Path as _P

    from infrastructure.config import (
        get_project_root, reset_current_instance_id, set_current_instance_id,
    )
    from infrastructure.persistence.instance.attachments import get_attachment
    from infrastructure.platform_compat import open_with_system_app

    instance_id = str(body.get("instance") or "").strip() or _default_web_voice_instance()
    aid = str(body.get("attachment_id") or "").strip()
    raw_path = str(body.get("path") or "").strip()
    target = ""
    if aid:
        # 先落请求实例的上下文再寻址（master 裸上下文里 get_app_instance_id
        # 会兜底成注册表首实例）；get_attachment 内部仍有跨实例扫描兜底。
        _tok = set_current_instance_id(instance_id) if instance_id else None
        try:
            att = get_attachment(aid)
        finally:
            if _tok is not None:
                reset_current_instance_id(_tok)
        if att is None:
            return web.json_response(
                {"ok": False, "error": f"附件未登记: {aid[:40]}"}, status=404)
        target = att.local_path
    elif raw_path:
        if not instance_id:
            return web.json_response({"ok": False, "error": "missing instance"}, status=400)
        try:
            p = _P(raw_path).expanduser().resolve()
            root = (_P(get_project_root()) / "apps" / instance_id / "uploads").resolve()
            p.relative_to(root)
        except Exception:
            return web.json_response(
                {"ok": False, "error": "路径越界（只允许本实例 uploads 内或已登记附件）"},
                status=403)
        target = str(p)
    else:
        return web.json_response({"ok": False, "error": "attachment_id 或 path 必填"}, status=400)
    if not _P(target).is_file():
        return web.json_response({"ok": False, "error": "文件已不在本地"}, status=404)
    open_with_system_app(target)
    return web.json_response({"ok": True, "path": target})


async def _handle_voice_eval(request: web.Request) -> web.Response:
    """声纹评测集（2026-11-02 zhp"要评测集区分效果"）：

    GET  /internal/voice/eval —— 数据集状态 + 提词文本 + 评测快照
    POST /internal/voice/eval/sample?kind=user|noise —— 上传录音（binary PCM 16k）
    POST /internal/voice/eval/run?regenerate=1 —— 后台跑评测
    """
    from infrastructure.perception import voice_eval

    instance_id = (request.query.get("instance") or "").strip()
    if not instance_id:
        instance_id = _default_web_voice_instance()
    if not instance_id:
        return web.json_response({"ok": False, "error": "missing instance"}, status=400)

    if request.method == "GET":
        return web.json_response({
            "ok": True,
            "script": voice_eval.EVAL_SCRIPT_USER,
            "dataset": voice_eval.dataset_status(),
            "eval": voice_eval.get_evaluator(instance_id).snapshot(),
        })

    if request.path.endswith("/sample"):
        kind = (request.query.get("kind") or "user").strip()
        if kind not in ("user", "noise", "other"):
            return web.json_response({"ok": False, "error": "kind 必须 user|noise|other"}, status=400)
        body = await request.read()
        if len(body) < 16000 * 2 * 5:
            return web.json_response({"ok": False, "error": "音频太短（至少 5 秒）"}, status=400)
        d = voice_eval.eval_dir()
        d.mkdir(parents=True, exist_ok=True)
        fname = {"user": "user_clean.raw", "noise": "noise.raw",
                 "other": "other.raw"}[kind]
        (d / fname).write_bytes(body)
        return web.json_response({"ok": True, "seconds": round(len(body) / 32000, 1),
                                  "dataset": voice_eval.dataset_status()})

    if request.path.endswith("/label"):
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid JSON"}, status=400)
        ok = voice_eval.add_label(body or {})
        return web.json_response({"ok": ok,
                                  "dataset": voice_eval.dataset_status()})

    if request.path.endswith("/run"):
        regenerate = (request.query.get("regenerate") or "").strip() in ("1", "true")
        started = voice_eval.get_evaluator(instance_id).start(
            regenerate_impostors=regenerate)
        return web.json_response({"ok": started,
                                  "eval": voice_eval.get_evaluator(instance_id).snapshot()})

    return web.json_response({"ok": False, "error": "unknown eval route"}, status=404)


async def _handle_voice_session_control(request: web.Request) -> web.Response:
    """POST /internal/voice/session_control —— worker 进程跨进程操作语音会话。

    语音工具在 worker 进程执行，WebVoiceSession 挂在本（master）进程；
    worker 内 hub._session 必空 → 工具走 HTTP 回环到这里调会话真实方法
    （enter_silent_period / end_silent_period / _silent_buf /
    latest_input_snapshot，2026-11-05 修复 set_silent_period 误报
    "当前没有活跃的语音会话"）。

    body = {"instance": <iid>,
            "action": "set_silent_period" | "end_silent_period"
                      | "get_silent_log" | "get_latest_input"
                      | "resume_tts" | "discard_inflight",
            "params": {...}}
    返回该动作的原始事实（keywords/collected/in_silent/entries/snapshot），
    文案组装留在 worker 侧工具（单一来源）；无活跃会话 →
    {"ok": False, "error": "当前没有活跃的语音会话"}。
    """
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid JSON"}, status=400)
    iid = str(body.get("instance") or "").strip()
    action = str(body.get("action") or "").strip()
    params = body.get("params") or {}
    if not iid or not action:
        return web.json_response({"ok": False, "error": "instance/action required"}, status=400)

    from infrastructure.perception.web_voice import get_web_voice_hub

    hub = get_web_voice_hub()
    session = hub._session
    live_iid = getattr(session, "instance_id", "") if session is not None else ""
    if action == "stop_playback":
        # 打断无实例门（2026-11-09 zhp"右上角打断只停一句/根本不停"根因）：
        # 打断="让正在响的声音停下"，对象是活跃语音会话本身。"切实例不动
        # 语音"设计下页面选中实例≠语音绑定实例是常态，按 body.instance
        # 匹配会把该场景全部 no_session 静默拒掉（实证 14:39:20 连点 4 次
        # 全 200 但 stop 从未执行）。绑定实例优先，body.instance 仅兜底；
        # 纪元桶也必须落会话真身——iid 用页面选中值会写错桶。
        from infrastructure.perception import voice_output

        target = live_iid or iid
        stopped_local = voice_output.stop_playback(instance_id=target)
        stopped_web = hub.stop_web_tts(target)
        return web.json_response({"ok": True, "local": bool(stopped_local),
                                  "web": bool(stopped_web),
                                  "bound_instance": live_iid,
                                  "requested_instance": iid})
    if session is None or live_iid != iid:
        # code=no_session：worker 侧据此回落各工具原"无会话"错误文案
        return web.json_response(
            {"ok": False, "error": "当前没有活跃的语音会话", "code": "no_session"}
        )
    try:
        if action == "set_silent_period":
            session.enter_silent_period(
                minutes=float(params.get("minutes") or 0),          # 0=无限期
                # keywords 已废除（2026-11-10 zhp：唤醒词与实例「唤醒词」合体
                # =perception.wake_words），params 里的 keywords 一律忽略
                reason=str(params.get("reason") or "模型设置"),
                persist=bool(params.get("persist")),                # 待机模式（2026-11-05 zhp）
                # 走这个口的都是显式选择（页面菜单 / 模型工具）：记住为选定
                # 闲置档，之后对话闲置回这一档（2026-12-11 zhp 四模式）
                rest=bool(params.get("persist")),
            )
            return web.json_response({"ok": True, "keywords": list(session._silent_keywords),
                                      "persist": session._silent_persist})
        if action == "end_silent_period":
            if not session._in_silent():
                return web.json_response({"ok": True, "in_silent": False})
            collected = len(session._silent_buf)
            session.end_silent_period(trigger=str(params.get("trigger") or "模型手动结束"))
            if collected:
                session._silent_flush("（模型手动结束静默期）")
            return web.json_response({"ok": True, "in_silent": True, "collected": collected})
        if action == "get_silent_log":
            import time as _time
            last_n = int(params.get("last_n") or 100)
            buf = session._silent_buf[-last_n:]
            return web.json_response({
                "ok": True,
                "in_silent": session._in_silent(),
                "total": len(session._silent_buf),
                "entries": [
                    {"time": _time.strftime("%H:%M:%S", _time.localtime(ts)), "text": t}
                    for ts, t in buf
                ],
            })
        if action == "get_latest_input":
            attention_note = ""
            want = str(params.get("attention") or "").strip()
            if want:
                attention_note = session.set_attention_speaker(want)
            snapshot = session.latest_input_snapshot()
            try:
                attending = session.attention_label()
            except Exception:
                attending = ""
            return web.json_response({
                "ok": True, "snapshot": snapshot,
                "attending": attending, "attention_note": attention_note,
            })
        if action == "resume_tts":
            # 断点续播（2026-12-01 zhp 需求3）：模型判误打断后手动续播——
            # 真账在会话（_interrupted_at_seq + 段账本），必须回 master 调
            res = session.resume_tts_playback(
                include_interrupted=bool(params.get("include_interrupted")))
            return web.json_response(res)
        if action == "discard_inflight":
            # 静音收口（2026-12-14 zhp 拍板）：页面点静音同拍调——壳停上行
            # 是源头闸，已上行音频的云端滴漏尾巴在这里丢（清在途+丢弃水位）。
            # 实例门与上面各动作同口径：只对绑定会话动手。
            return web.json_response(session.discard_inflight_for_mute())
        return web.json_response({"ok": False, "error": f"unknown action: {action}"}, status=400)
    except Exception as exc:
        return web.json_response({"ok": False, "error": str(exc)[:120]})


def _clean_sender(name: object) -> str:
    """读侧去「用户」抽象标签（zhp 2026-11-06）：模型与界面要见具体是谁——
    "用户"/"用户（zhp）" → "zhp"；无名字 → "对方"。存量落账数据不改，投影时净化。"""
    n = str(name or "").strip()
    if n.startswith("用户"):
        inner = n[2:].strip("（）()")
        n = inner or "对方"
    return n or "对方"


async def _handle_voice_channel_history(request: web.Request) -> web.Response:
    """GET /internal/voice/channel_history?instance=<iid>&after=<id>

    语音通道库投影（2026-11-05 zhp 通道抽象定稿）：对话窗口=本通道 IM，
    渲染=库的投影。通道=当前实例 voice 平台最近一条的 conversation_id
    （in/out 同通道；输出工具落库时按当前对话场域 chat_id 归属）。
    after=id 游标做增量；无 voice 记录返回空列表。

    内部 IM 语义（2026-11-07 zhp 定案）：壳单聊窗口只渲染 voice 通道，
    飞书等外部 IM 的私聊账不并入——那边在飞书里看。
    """
    from infrastructure.config import (
        reset_current_instance_id,
        set_current_instance_id,
    )
    from domain.messages import read_conversation

    instance_id = str(request.query.get("instance") or "").strip()
    try:
        after = int(request.query.get("after") or 0)
    except ValueError:
        after = 0

    cfg_token = set_current_instance_id(instance_id) if instance_id else None
    try:
        rows = read_conversation(platform="voice", limit=200, offset=0)
    finally:
        if cfg_token is not None:
            reset_current_instance_id(cfg_token)

    # 主通道=voice 最近一条的 conversation_id（in/out 同通道）。真通道（当前场域
    # chat_id）出现后只渲染它；尚无真通道记录时回落旧 voice_local_speaker
    # 保持历史连续（首次真通道落地即一次性切换，旧脏数据退出窗口）。
    # 投影键=通道 ID 本身（2026-11-09 zhp 拍板）：主通道只认单聊家族
    # （customer:*，通道 ID 自带语义；platform 仅作 SQL 窗口优化不作投影键
    # ——写侧 platform 本就是从通道 ID 派生的家族属性）。群（app:group:*）
    # 与外部 IM 各有独立房间，不进本窗口。
    channel = ""
    legacy = ""
    for r in rows:
        cid = str(r.get("conversation_id") or "")
        if not cid:
            continue
        if cid.startswith("customer:"):
            channel = cid
            break
        if not legacy:
            legacy = cid
    if not channel:
        channel = legacy
    items = []
    for r in rows:
        if str(r.get("conversation_id") or "") != channel or int(r.get("id") or 0) <= after:
            continue
        _m = r.get("meta") or {}
        _meta_out: dict = {}
        if isinstance(_m, dict):
            if _m.get("media"):
                _meta_out["media"] = _m["media"]
            if isinstance(_m.get("card"), dict):
                _meta_out["card"] = _m["card"]   # 出生引导交互卡（渲染类型+状态）
            _rest = {k: v for k, v in _m.items() if k != "media" and k != "card"}
            if _rest:
                _meta_out["silent"] = _rest
        # ── 007 切片A：结构化投影（显示=记录的投影，FR-016）──────────────
        # format：''=存量行 → 键省略（前端走原路径，FR-017 存量不变样）。
        # attachments：账本 attachments_json 非空就带出——不论 format 是否为
        # 空。2026-11-10 起小满发出的附件一直落在存量行里，而读取侧从未带出
        # （zhp 2026-12-04 确认的既有 bug：回执 sent:true、窗口却无卡）。
        # 正文剥提示行只在带结构化附件时做（strip_attachment_hint 确定性求
        # 逆，不模糊正则）；模型读的账本 text 不受影响（FR-018）。
        _fmt = str(r.get("format") or "").strip()
        try:
            _atts = json.loads(r.get("attachments_json") or "[]")
            if not isinstance(_atts, list):
                _atts = []
        except Exception:
            _atts = []
        _text = r.get("text") or ""
        item: dict = {
            "id": r.get("id"),
            "direction": r.get("direction"),
            "text": _text,
            "sender_name": _clean_sender(r.get("sender_name")),
            "created_at": r.get("created_at"),
            # meta 带出来源（media=text=打字）与静默注入折叠（silent）：
            # 前端 tickHist 会话中分支据此只渲染文字行（语音行由 ws 实时
            # 上屏，重复渲染即"跳"）；无 meta 的存量行={} 退回旧式整段渲染
            "meta": _meta_out,
        }
        if _atts:
            from domain.messages.rich_content import attachment_views, strip_attachment_hint

            item["text"] = strip_attachment_hint(_text, _atts)
            item["attachments"] = attachment_views(_atts, instance_id)
        if _fmt:
            item["format"] = _fmt
            if "attachments" not in item:
                item["attachments"] = []   # format 非空的行 attachments 必有（可为空列表）
        items.append(item)
    # read_conversation 按 created_at DESC（最新在前）——投影必须按 id 升序出：
    # ① 前端顺序渲染=时间线正挂；② after 游标取 items 末条=最新 id，增量才不
    # 重复回放（2026-11-05 zhp 实测：倒序投影导致旧消息在下+每轮重复渲染"一直跳"）
    items.sort(key=lambda x: int(x["id"] or 0))
    # 话语标注（2026-12-17）：标过的行带 label（me / mixed / other），前端据此画出
    # 「是我 / 混 / 不是我」的选中态。一次批量查；没标的行不带这个键，投影形状不变。
    if instance_id:
        try:
            from infrastructure.perception.utterance_archive import labels_for

            _labels = labels_for(instance_id, row_ids=[x["id"] for x in items])
        except Exception:
            logger.warning("utterance labels lookup failed", exc_info=True)
            _labels = {}
        for item in items:
            _lab = _labels.get(int(item["id"] or 0))
            if _lab and _lab.get("label"):
                item["label"] = _lab["label"]
    return web.json_response({"ok": True, "channel": channel, "items": items})


async def _handle_voice_utterance_label(request: web.Request) -> web.Response:
    """POST /internal/voice/utterance_label  body={"instance","row_id","label"[,"text"]}

    话语标注（2026-12-17 zhp「说完话顺手标一下，后台自动加工」）：主窗口里我说的
    话气泡下点「是我 / 混 / 不是我」→ 按账本行号存进该实例的
    data/perception/utterance_archive/labels.json，永不自动删。label ∈ me / mixed /
    other，空串 = 取消这一行的标注。写文件放进 to_thread，不卡事件循环。
    """
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "body 必须是 JSON"}, status=400)
    instance_id = str(body.get("instance") or "").strip() or _default_web_voice_instance()
    if not _INSTANCE_ID_RE.fullmatch(instance_id):
        return web.json_response({"ok": False, "error": "missing instance"}, status=400)
    # 实例存在性前置校验（同 /internal/voice/message）：实例被删后前端还停在旧
    # selId → 别往一个不存在的实例目录里写标注
    from infrastructure.config import get_project_root

    if not (get_project_root() / "apps" / instance_id / "config" / "app.yaml").is_file():
        return web.json_response(
            {"ok": False, "error": "实例不存在或已被删除，请刷新页面重新选择"}, status=400)
    # 保留值归一小写交给 set_label；成员名字原样传（不能大小写归一，名字就是名字）
    label = str(body.get("label") or "").strip()
    text = str(body.get("text") or "").strip()[:500]
    try:
        row_id = int(body.get("row_id") or 0)
    except (TypeError, ValueError):
        row_id = 0
    from infrastructure.perception.utterance_archive import set_label

    try:
        saved = await asyncio.to_thread(set_label, instance_id, row_id, label, text=text)
    except Exception as exc:   # 存档模块自己不抛；真抛了也别把 500 藏成「成功」
        logger.warning("utterance label failed row=%s", row_id, exc_info=True)
        return web.json_response({"ok": False, "error": f"{type(exc).__name__}"}, status=500)
    if not saved:
        return web.json_response({"ok": False, "error": "行号或标签不对"}, status=400)
    try:
        from infrastructure.perception import speaker_tag

        speaker_tag.on_label_changed(instance_id)   # 说话人标注开着：后台重算「我的声音」
    except Exception:
        logger.debug("speaker tag label kick failed", exc_info=True)
    return web.json_response({"ok": True, "row_id": row_id, "label": label})


async def _handle_voice_speaker_roster(request: web.Request) -> web.Response:
    """GET /internal/voice/speaker_roster?instance=… —— 声纹注册表名册。

    给主窗口的标注面板列成员：[{"name", "n"(已标句数), "line", "active"}]，
    主人排最前；active=声纹档案已建起来（认得出他），没 active 的也能标、能显示。
    """
    instance_id = request.query.get("instance") or _default_web_voice_instance()
    if not _INSTANCE_ID_RE.fullmatch(instance_id):
        return web.json_response({"ok": False, "error": "missing instance"}, status=400)
    from infrastructure.perception import speaker_tag

    return web.json_response({"ok": True, "instance": instance_id,
                              "members": speaker_tag.roster(instance_id)})


async def _handle_local_models(request: web.Request) -> web.Response:
    """GET /internal/voice/local_models —— 三档本地语音模型状态（zhp 2026-11-07 产品：
    选中档→右侧下载按钮+预计体积→下载完成自动配置生效）。"""
    from infrastructure.perception.local_speech import MODELS, get_model_downloader

    dl = get_model_downloader()
    items = {}
    for kind, m in MODELS.items():
        items[kind] = {
            "label": m["label"],
            "size_mb": m["size_mb"],
            "installed": dl.installed(kind),
            **dl.status(kind),
        }
    # 本地引擎可用性（依赖面）——前端据此禁用对应档
    deps = {}
    try:
        import sherpa_onnx  # noqa: F401
        deps["sherpa"] = True
    except Exception:
        deps["sherpa"] = False
    try:
        import mlx_audio  # noqa: F401
        deps["mlx"] = True
    except Exception:
        deps["mlx"] = False
    return web.json_response({"ok": True, "models": items, "deps": deps})


async def _handle_local_model_download(request: web.Request) -> web.Response:
    """POST /internal/voice/local_models/download  body={"kind":"tts_vits"}——后台下载。"""
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "bad json"}, status=400)
    from infrastructure.perception.local_speech import get_model_downloader

    r = get_model_downloader().start(str(body.get("kind") or ""))
    return web.json_response({"ok": r.get("ok", False), **r})


async def _handle_local_model_sample(request: web.Request) -> web.Response:
    """GET /internal/voice/local_models/sample?kind=xxx —— 档位试听样音（动态合成，
    听到的就是装上后的真实效果）。未装的档返回 412 提示先下载。"""
    kind = request.query.get("kind", "")
    text = "你好，我是小满。这是我的声音，本地合成也能很自然。"
    try:
        if kind == "tts_say":
            if sys.platform == "darwin":
                import subprocess, tempfile
                tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False, dir=tempfile.gettempdir())
                tmp.close()
                subprocess.run(["say", "-v", "Tingting", "-o", tmp.name,
                                "--data-format=LEI16@24000", text], check=True, timeout=30)
                with open(tmp.name, "rb") as f:
                    data = f.read()
            else:
                # Linux 无 say（2026-11-16 服务端化）：试听落本地 vits 同音效果，
                # 不让按钮在服务端部署上永远 412
                from infrastructure.perception.local_speech import get_local_vits
                data = get_local_vits().synthesize(text, 2)
        elif kind == "tts_vits":
            from infrastructure.perception.local_speech import get_local_vits
            data = get_local_vits().synthesize(text, 2)
        elif kind == "tts_qwen3":
            from infrastructure.perception.local_speech import get_local_tts
            data = get_local_tts().synthesize(text)
        else:
            return web.json_response({"ok": False, "error": f"未知 kind：{kind}"}, status=400)
    except Exception as exc:
        return web.json_response({"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:120]}"},
                                 status=412)
    return web.Response(body=data, content_type="audio/wav")


def add_voice_ws_routes(app: web.Application) -> None:
    """注册网页语音会话路由到 master HTTP server。"""
    app.router.add_get("/voice", _handle_voice_page)
    app.router.add_get("/voice/panel", _handle_voice_panel_page)
    app.router.add_get("/app", _handle_app_shell_page)
    app.router.add_get("/app/vendor/{name}", _handle_app_vendor_asset)
    app.router.add_get("/settings", _handle_settings_page)
    app.router.add_get("/guide", _handle_guide_page)
    app.router.add_get("/internal/voice/local_models", _handle_local_models)
    app.router.add_post("/internal/voice/local_models/download", _handle_local_model_download)
    app.router.add_get("/internal/voice/local_models/sample", _handle_local_model_sample)
    app.router.add_get("/internal/voice/ws", _handle_voice_ws)
    app.router.add_get("/internal/voice/settings", _handle_voice_settings)
    app.router.add_post("/internal/voice/settings", _handle_voice_settings)
    app.router.add_get("/internal/voice/events", _handle_voice_events)
    app.router.add_get("/internal/voice/history", _handle_voice_history)
    app.router.add_get("/internal/voice/channel_history", _handle_voice_channel_history)
    app.router.add_post("/internal/voice/utterance_label", _handle_voice_utterance_label)
    app.router.add_get("/internal/voice/speaker_roster", _handle_voice_speaker_roster)
    app.router.add_post("/internal/voice/enroll", _handle_voice_enroll)
    app.router.add_get("/internal/voice/session_state", _handle_voice_session_state)
    app.router.add_post("/internal/voice/enroll-ctl", _handle_voice_enroll_ctl)
    app.router.add_get("/internal/voice/enroll", _handle_voice_enroll_status)
    app.router.add_post("/internal/voice/message", _handle_voice_message)
    app.router.add_post("/internal/voice/upload", _handle_voice_upload)
    app.router.add_get("/internal/voice/uploads", _handle_voice_upload_read)
    app.router.add_post("/internal/voice/attachment_open", _handle_voice_attachment_open)
    app.router.add_post("/internal/voice/push_tts", _handle_voice_push_tts)
    app.router.add_post("/internal/voice/speak", _handle_voice_speak)
    app.router.add_post("/internal/voice/push_event", _handle_voice_push_event)
    app.router.add_post("/internal/voice/session_control", _handle_voice_session_control)
    app.router.add_delete("/internal/voice/enroll", _handle_voice_enroll_status)
    app.router.add_get("/internal/voice/speakers", _handle_speakers)
    app.router.add_post("/internal/voice/speakers", _handle_speakers)
    app.router.add_delete("/internal/voice/speakers", _handle_speakers)
    app.router.add_get("/internal/voice/eval", _handle_voice_eval)
    app.router.add_post("/internal/voice/eval/sample", _handle_voice_eval)
    app.router.add_post("/internal/voice/eval/label", _handle_voice_eval)
    app.router.add_post("/internal/voice/eval/run", _handle_voice_eval)
    logger.info("Voice web console registered: GET /voice + WS /internal/voice/ws + settings API")
