"""语音输出通道（TTS）—— 本地播放，不依赖飞书。

引擎策略（2026-08-18 更新）：三引擎并存——
Kokoro（本地 ONNX，离线高音质，~3s 出声）；
macOS Siri 神经语音（say，本地合成，
零网络零抖动，~1s 出声）；edge-tts（微软云端，音质上限更高但端点
间歇抖动严重——半小时内每条都重试）作为可选高音质配置
（app.yaml perception.tts_engine: edge / tts_voice: zh-CN-YunxiNeural）。

voice 参数兼容两种形式：
  - "zh-CN-YunxiNeural" 等 edge-tts 名 → edge 引擎
  - "Reed"/"Rocko"/"Eddy" 等 macOS 声音名 → say 引擎
未配置时默认 say + Reed（Siri 神经男声，本地）。
"""
from __future__ import annotations

import logging
import os
import sys
import queue
import re
import subprocess
import tempfile
import threading
import time
from collections import deque
from pathlib import Path

from infrastructure.perception.voice.ports import playback_port


def _report_alert(kind: str, message: str, instance_id: str = "") -> None:
    """上报告警中心（壳告警条可见面）；失败静默——告警绝不炸播报链路。"""
    try:
        from infrastructure.observability.alerts import report_alert
        report_alert(kind, message, instance_id)
    except Exception:
        pass


# ── 回声判别数据源（2026-12-08 zhp：回声问题优先）─────────────────────────
# 事故：23:18:18 小满播「在吗？」→ +2.0s sauc definite '在吗？' → EMIT 5155
# 自唤。播放事实源在本模块（speak 收文本），web_voice 的回声闸读这里。
# 仅覆盖 master 侧 speak（B5 豆包路）；重型引擎 worker 本地合成不经此处，
# 该路回声闸失明（挂账）。
_PLAYED_RING: deque = deque(maxlen=8)          # (text, t_submit, t_est_end)
_PLAYED_RING_LOCK = threading.Lock()


def _record_played_text(clean: str) -> None:
    """speak 入队即登记。t_end 用字数估（中文 ~4.5 字/秒 + 起播/缓冲 1s）。"""
    now = time.time()
    est = len(clean) / 4.5 + 1.0
    with _PLAYED_RING_LOCK:
        _PLAYED_RING.append((clean, now, now + est))


def recent_played_texts() -> list:
    with _PLAYED_RING_LOCK:
        return list(_PLAYED_RING)


def reset_played_ring_for_test() -> None:
    with _PLAYED_RING_LOCK:
        _PLAYED_RING.clear()


_ECHO_STRIP_RE = None   # 惰性编译


def _echo_norm(s: str) -> str:
    global _ECHO_STRIP_RE
    if _ECHO_STRIP_RE is None:
        import re as _re
        _ECHO_STRIP_RE = _re.compile(r"[\s，。？！,.?!：:；;·—…]")
    return _ECHO_STRIP_RE.sub("", s or "")


def echo_gate_mode() -> str:
    """回声闸档位（DIGITAL_LIFE_ECHO_GATE）：enforce（缺省，2026-12-09 zhp
    拍板「做过了就放上去」）/ shadow（只记日志）/ off（全放行）。"""
    v = (os.environ.get("DIGITAL_LIFE_ECHO_GATE") or "enforce").strip().lower()
    return v if v in ("enforce", "shadow", "off") else "enforce"


def echo_gate_shadow_verdict(text: str, now: float | None = None) -> str:
    """回声自食判别（shadow 口径）：命中返回判定描述，未命中返回空串。

    出句落在「播放窗+2s 尾巴」内且文本与刚播高度吻合 → 判回声。
    文本不同 = 真插话，永远放行（误伤插话比漏放回声更伤）。
    enforce 与否由调用方按 echo_gate_mode() 决定。"""
    try:
        import difflib

        now = now if now is not None else time.time()
        norm = _echo_norm(text)
        if not norm:
            return ""
        with _PLAYED_RING_LOCK:
            snapshot = list(_PLAYED_RING)
        for played, t0, t_end in snapshot:
            if now > t_end + 2.0:
                continue
            p = _echo_norm(played)
            if not p:
                continue
            ratio = difflib.SequenceMatcher(None, norm, p).ratio()
            if norm in p or p in norm or ratio >= 0.6:
                return (f"would drop definite {norm[:24]!r} (matches played "
                        f"{p[:24]!r}, +{now - t0:.1f}s after submit)")
    except Exception:
        pass
    return ""

# edge-tts 二进制解析：PATH 优先，绝对路径兜底（agent 子进程 PATH 常是极简版，
# 找不到 edge-tts 会 FileNotFoundError 降级 say —— 9/16 云熙切换踩坑）。
# 兜底清单四形态：开发 venv（unix/Windows 布局）+ 打包 deps --target（bin/Scripts）。
# Windows v0.1 默认引擎即 edge（无 say），解析失败=语音播报全哑。
_EDGE_TTS_FALLBACKS = (
    str(Path(__file__).resolve().parents[2] / ".venv" / "bin" / "edge-tts"),
    str(Path(__file__).resolve().parents[2] / ".venv" / "Scripts" / "edge-tts.exe"),
    str(Path(__file__).resolve().parents[2] / "deps" / "Scripts" / "edge-tts.exe"),
    str(Path(__file__).resolve().parents[2] / "deps" / "bin" / "edge-tts"),
)

def _edge_tts_exe() -> str | None:
    import shutil
    exe = shutil.which("edge-tts")
    if exe:
        return exe
    for cand in _EDGE_TTS_FALLBACKS:
        if os.access(cand, os.X_OK):
            return cand
    return None


logger = logging.getLogger(__name__)

# 默认引擎：macOS=Siri 神经语音（本地、稳定、快）；Linux/Windows 无 say →
# 豆包（API 档，凭据系统级 voice_sense.yaml/local.yaml；edge 已 403 不作缺省）。
# 平台分支放在取默认处（sys.platform 判定，env 显式配置恒优先）。
_DEFAULT_ENGINE_BY_PLATFORM = "say" if sys.platform == "darwin" else "doubao"
DEFAULT_ENGINE = os.getenv("DIGITAL_LIFE_TTS_ENGINE") or _DEFAULT_ENGINE_BY_PLATFORM
# say 默认声：Reed = Siri 神经中文男声；edge 默认声：云希
DEFAULT_SAY_VOICE = "Reed"
DEFAULT_EDGE_VOICE = "zh-CN-YunxiNeural"

DEFAULT_KOKORO_VOICE = "zf_017:0.83,zm_014:0.17"
KOKORO_SERVER_URL = os.getenv("KOKORO_SERVER_URL", "http://127.0.0.1:8300")

# 云端音色 → macOS say 音色兜底映射（kokoro/edge 失败时的最后一级回退）。
# 2026-11-01 生产事故：此定义缺失，回退链 NameError（_SAY_FALLBACK is not
# defined）让豆包失败后的所有播报无声——定义只在引用处出现从未声明，潜伏
# 到云端首次故障才炸。
_SAY_FALLBACK = {
    "zh-CN-YunxiNeural": "Tingting",
    "zh-CN-XiaoxiaoNeural": "Tingting",
    "zh-CN-YunyangNeural": "Reed",
    "zh-CN-YunxiaNeural": "Reed",
}
# Kokoro 本地 TTS 依赖独立 venv（开源版可选用）；路径环境变量优先，
# 缺省按仓库根推导（不写死开发者本机绝对路径）
_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
KOKORO_VENV_PYTHON = os.getenv(
    "DIGITAL_LIFE_KOKORO_VENV_PYTHON",
    os.path.join(_REPO_ROOT, ".venv", "bin", "python"),
)
KOKORO_SERVER_SCRIPT = os.getenv(
    "DIGITAL_LIFE_KOKORO_SERVER_SCRIPT",
    os.path.join(_REPO_ROOT, "scripts", "kokoro_tts_server.py"),
)

# 是否启用 TTS（环境变量 / 实例配置控制）
DEFAULT_ENABLED = os.getenv("DIGITAL_LIFE_TTS", "0") == "1"


def _looks_like_edge_voice(voice: str) -> bool:
    """edge-tts 声音名形如 zh-CN-YunxiNeural（含 '-' 且全 ASCII）。"""
    return bool(voice) and "-" in voice and voice.isascii()

def _looks_like_kokoro_voice(voice: str) -> bool:
    """Kokoro voice names: zf_xxx (中文女声), zm_xxx (中文男声), bf_xxx, bm_xxx, etc.
    Also supports blend syntax: zf_017:0.83,zm_014:0.17"""
    if not voice or len(voice) < 4:
        return False
    # Blend syntax: contains ':' and ','
    if ':' in voice and ',' in voice:
        parts = voice.split(',')
        for p in parts:
            tokens = p.strip().split(':')
            if len(tokens) < 2 or len(tokens[0]) < 4 or tokens[0][2] != '_' or tokens[0][0] not in ('z', 'b', 'a'):
                return False
        return True
    # Single voice: zf_xxx
    return voice[2] == "_" and voice[0] in ("z", "b", "a")


def _resolve_say_voice(voice: str) -> str:
    """say 声音名解析：多语言声（Reed/Rocko/Eddy…）必须带语言后缀。

    ``say -v Reed`` 不带语言时匹配到列表第一个（英语版）——英语声读
    中文完全没法听（"乱码感"）。本机实测正确形式：``Reed (中文（中国大陆）)``。
    已带括号后缀的（Tingting 等单语言声不需要）原样返回。
    """
    v = (voice or "").strip() or DEFAULT_SAY_VOICE
    if "(" in v:
        return v
    # Siri 多语言声名单 → 中文（中国大陆）变体
    _MULTI_LANG = {"Reed", "Rocko", "Eddy", "Flo", "Grandma", "Grandpa", "Sandy", "Shelley"}
    if v in _MULTI_LANG:
        return f"{v} (中文（中国大陆）)"
    return v


def _strip_markdown(text: str) -> str:
    """剥掉 markdown 格式符号，保留纯文本（供 TTS 朗读）。

    规则：
    - **bold** / *italic* / __bold__ / _italic_ → 去符号留文字
    - `code` / ```code``` → 去符号留文字
    - [link](url) → 只留 link 文字
    - # 标题 / ## 标题 → 去掉 # 前缀
    - - / * / 1. 列表项 → 去掉前缀符号
    - |table| → 转成逗号分隔的纯文本行
    - --- / === / *** 分隔线 → 删除
    - > 引用 → 去掉 > 前缀
    """
    # 代码块 ```...``` → 保留内容
    text = re.sub(r"```\n?", "", text)
    # 行内代码 `code` → 保留内容
    text = re.sub(r"`([^`]+)`", r"\1", text)
    # 链接 [text](url) → 只留 text
    text = re.sub(r"\[([^]]*)\]\([^)]*\)", r"\1", text)
    # 加粗+斜体 ***text*** → text
    text = re.sub(r"\*{3}([^*]+)\*{3}", r"\1", text)
    # 加粗 **text** / __text__ → text
    text = re.sub(r"\*{2}([^*]+)\*{2}", r"\1", text)
    text = re.sub(r"_{2}([^_]+)_{2}", r"\1", text)
    # 斜体 *text* / _text_ → text（注意不误伤 * 列表标记）
    text = re.sub(r"(?<!^)(?<!\*)\*([^*\n]+)\*(?!\*)", r"\1", text)
    # 分隔线 --- / === / *** → 删除整行
    text = re.sub(r"^[\s]*[-=\*]{3,}[\s]*$", "", text, flags=re.MULTILINE)
    # 标题 # / ## / ### → 去前缀
    text = re.sub(r"^#{1,6}\s+", "", text, flags=re.MULTILINE)
    # 引用 > text → text
    text = re.sub(r"^>\s?", "", text, flags=re.MULTILINE)
    # 表格分隔行 |---|---| → 删除（在处理 pipe 之前）
    text = re.sub(r"^\|?[\s:]*-{2,}[\s:]*(\|[\s:]*-{2,}[\s:]*)*\|?\s*$", "", text, flags=re.MULTILINE)
    # 表格行 | a | b | → a, b
    text = re.sub(r"^\||\|$", "", text, flags=re.MULTILINE)
    text = re.sub(r"\|", "，", text)
    # 列表标记 - / * / + 开头 → 去掉（保留内容）
    text = re.sub(r"^[\s]*[-*+]\s+", "", text, flags=re.MULTILINE)
    # 数字列表 1. / 2. → 去掉（保留内容）
    text = re.sub(r"^[\s]*\d+\.\s+", "", text, flags=re.MULTILINE)
    return text


def _clean_text_for_tts(text: str) -> str:
    """清理文本供 TTS 朗读：去 @ 标签、剥 markdown 格式、合并空白。

    markdown 格式符号（星号、竖线、井号等）被 TTS 读出来会非常奇怪，
    必须在送入合成引擎前剥掉，只保留纯文本内容。
    """
    # 去 @ 标签
    text = re.sub(r"<at[^>]*>.*?</at>", "", text)
    text = re.sub(r"<at[^>]*/>", "", text)
    # 剥 markdown 格式
    text = _strip_markdown(text)
    # 去多余空白
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _is_mostly_cjk(text: str) -> bool:
    """文本是否以中文为主（用于 say 降级判定——Tingting 读中文可以，读英文很怪）。"""
    cjk = sum(1 for c in text if "\u4e00" <= c <= "\u9fff")
    letters = sum(1 for c in text if c.isalpha())
    return letters == 0 or cjk / letters >= 0.5


def _notify_turn_anchor(iid: str, key: str) -> None:
    """链路计时锚点上报（no-op 安全）：web_voice 会话在收集时记首轮时刻。"""
    if not iid:
        return
    try:
        playback_port().note_tts_timing(iid, key)
    except Exception:
        pass


def _notify_engine_fallback(iid: str, from_engine: str) -> None:
    """引擎回退通知（2026-11-01 交接「音色忽变」根因③）：云端合成失败降级
    本地引擎时声音会变——此前静默回退没人察觉。控制台提示 + 日志可见。"""
    logger.warning("TTS engine fallback: %s -> local (iid=%s)", from_engine, (iid or "-")[:8])
    if not iid:
        return
    try:
        playback_port().push_json_event(iid, {"type": "tts_fallback", "engine": from_engine})
    except Exception:
        pass


# ── B5 合成归 master（2026-12-07，语音栈重构计划 B5 批）─────────────────────
# worker 只交「要说的话」文本：轻/云引擎（doubao/edge/kokoro/say/vox，全是
# 子进程或纯网络）的合成挪进 master——ws 会话就在 master 进程，本地 speak
# 的 outbox 首片判定拿到真会话，B4 流式自动点亮；音频不再经 HTTP 回环。
# 重型进程内引擎（vits:/qwen3:，sherpa/mlx 依赖随 worker runtime）维持本地
# 旧路，对齐重构计划明文「重型本地引擎保持独立进程，不进 master」。
# 迁移开关 DL_TTS_IN_MASTER 已随 B6 终清删除（12-07 soak 过，zhp 批准）：
# worker+轻引擎一律提交 master，不再有本地合成回退。
_MASTER_SYNTH_HEAVY_PREFIXES = ("vits:", "qwen3:")


def _running_as_worker() -> bool:
    """本进程是否实例 worker（与 _send_web_tts 跨进程判定同一口径）。"""
    return bool(os.getenv("L4_INSTANCE_ID") or os.getenv("DIGITAL_LIFE_INSTANCE_ID"))


def _speak_via_master(text: str, voice: str, rate: str, iid: str) -> bool:
    """worker → master 提交一段待说文本。返回 master 是否受理（已入队合成）。

    reply_ts 带 worker 侧 armed 值过河：agent 在 worker 进程里
    mark_agent_reply_start，回复归属锚不能换进程重取。提交失败不本地兜底
    （单一写者：同引擎两进程同时合成会互抢豆包 section 服务端会话=音色抽卡
    复发）——本轮按未受理处理，调用方按 sent:false 语义自行决定重试。
    """
    try:
        import httpx as _httpx

        port = os.getenv("API_SERVER_PORT") or "8642"
        r = _httpx.post(
            f"http://127.0.0.1:{port}/internal/voice/speak",
            json={"instance": iid, "text": text, "voice": voice, "rate": rate,
                  "reply_ts": _cur_reply_ts},
            timeout=8.0,
        )
        return bool(r.status_code == 200 and r.json().get("ok"))
    except Exception:
        logger.debug("speak submit to master failed", exc_info=True)
        return False


def speak(text: str, *, voice: str = "", rate: str = "+0%", instance_id: str = "",
          reply_ts: float = 0.0, local_master: bool = False) -> bool:
    """语音播报一段文本（排队，异步）。返回是否成功入队。

    多次调用自动排队串行播放（zero 可以分多次表达，不会叠音）；
    stop_playback() 打断当前播放并丢弃全部未播的排队项。

    Args:
        text: 要播放的文本（会自动清理标记）
        voice: 声音名。Kokoro 声（"zf_001"/"zm_030"…）→ 本地 ONNX 合成（离线高音质）；
            macOS 声（"Reed"/"Rocko"/"Eddy"…）→ say 本地合成；
            edge-tts 名（"zh-CN-YunxiNeural"…）→ 云端合成（高音质，有抖动）；
            豆包（"doubao:zh_female_vv_uranus_bigtts"）→ 云端合成。
            空串 = 引擎默认声（say→Reed / edge→云希 / kokoro→zf_001）。
        rate: 语速调整（"+0%" 正常 / "+60%" 快60%；edge 和 Kokoro 引擎均生效）
        instance_id: 显式指定实例（master 侧无 ContextVar 的调用方用；省略时
            从调用线程 ContextVar 解析）。决定 web sink 推送目标与豆包凭据来源。
        reply_ts: 回复起点锚（2026-12-07 B5：跨进程提交方带 worker 侧 armed 值；
            缺省 0 = 用本进程 mark_agent_reply_start 的 armed 值，未 armed = 0
            = 独立段，不吃作废水位）。
    """
    clean = _clean_text_for_tts(text)
    if not clean:
        return False
    _record_played_text(clean)   # 回声判别数据源（master 侧播放登记）
    # 实例 ID 必须在调用线程（唤醒线程，ContextVar 有效）捕获——合成/播放
    # 线程没有实例上下文，web sink 推送会找错对象（2026-10-28 实测踩坑）。
    # master 侧调用方（如 web_voice 假打断恢复）没有 ContextVar，显式传
    # instance_id 覆盖；豆包凭据也按同一实例解析（管理台「语音对话」段）。
    try:
        from infrastructure.config import get_app_instance_id as _gii

        iid = instance_id or _gii() or ""
    except Exception:
        iid = instance_id
    # 扬声器开关（收口判定第一层，2026-11-09 播报体系收口）：关着直接不合成
    # （省算力），文字链路照常。⚠ 开关查必须用解析后的 iid——early-speak 等
    # 调用方不传 instance_id，空串会掉进 is_tts_enabled 的"缺省=关"回落，
    # 把配置为开的实例拦成哑巴（16:29 实测三遍全拦的翻车根因）。
    if not is_tts_enabled(iid):
        logger.info("TTS skipped (speaker off), text-only: %s", clean[:30])
        return True   # True=文字照常走，只是不出声（调用方 sent 语义不变）
    _ensure_player()
    _write_tts_marker()  # 入队即写：合成期间也算"即将播"，防回声句钻合成间隙
    if not voice:
        # 空 voice = 实例配置音色（perception.tts_voice，多为 doubao:）——
        # 2026-11-06 修正：此前空 voice 直落 say 默认声，引擎侧提示语
        # 全变 Siri 系统音（zhp"整段话播放是系统语音"的引擎侧根因）。
        voice = get_tts_voice(iid)
    if not voice:
        # 音色全链（调用方/实例/系统）都没配 → 不发声（2026-12-01 zhp
        # 拍板「音色配置为空不能发」）：不引擎兜底默认声，按只发文字处理。
        logger.info("TTS skipped (no voice configured), text-only: %s", clean[:30])
        return True
    # B5 合成归 master：worker + 轻引擎 → 文本提交 master 本地合成（见上方
    # 批注）。重型引擎（vits/qwen3）落下方本地路径原样不变；master 进程
    # （resume/注册播报/跨进程端点自身）不进此分支。
    # local_master=True：本次调用就发生在网关 master 的 HTTP 端点里（/internal/voice/speak）。
    # 该端点本身就是 worker 的转交目标，若此时再按 _running_as_worker() 转交，
    # master 会 POST 回自己 → 事件循环被 to_thread 占住 → 双向等到 8s 超时 → 每次播报
    # 都返回 ok:false（2026-12-12 17:2x 实测：curl 该端点 16s、{"ok":false}，两层自锁）。
    if (not local_master and _running_as_worker()
            and not voice.startswith(_MASTER_SYNTH_HEAVY_PREFIXES)):
        if _speak_via_master(clean, voice, rate, iid):
            logger.info("speak → master submitted (B5): %d chars iid=%s voice=%s",
                        len(clean), iid[:8], voice[:24])
            return True
        logger.warning("speak submit to master failed, text-only: %s", clean[:30])
        return False
    # 云端合成：入队时按句切块（2026-10-30 首段延迟实测根因——整句一次合成
    # RTF≈0.2，8s 长句要合成 2s，"文字到了声音姗姗来迟"的大头）。句级块独立
    # seq，3 个合成线程并行出声：首句 ~0.3-0.8s 即起播，浏览器队列无缝续播。
    # 注意要句级不要逗号碎块——块边界=韵律断点，逗号级切碎 = 一顿一顿。
    # 豆包同享句级切块（同属云端整块合成，首包 ~0.4s 并行更利于续播）。
    parts: list[str] = [clean]
    if (voice or "").startswith("doubao:"):
        parts = split_for_cloud(clean) or [clean]
    # 纯标点块（如切出的光杆逗号）无法合成：豆包报 No readable text → 回退
    # 本地引擎造成"音色忽变"。直接丢弃，只合成有实字的块（2026-11-01）。
    if (voice or "").startswith("doubao:"):
        parts = [q for q in parts if any(("\u4e00" <= c <= "\u9fff") or c.isalnum() for c in q)] or [clean]
    global _next_seq
    base = _next_seq
    _next_seq += len(parts)
    reply_ts = reply_ts or _cur_reply_ts   # 段归属的回复起点（抢话抑制/旧尾巴作废的裁决材料）
    # 豆包 TTS2.0 section_id：同一通会话共用一个 ID——服务端跨请求保存对话
    # 历史，续合成带上下文，抑制独立生成的韵律/情感"抽卡"漂移（官方建议
    # 同一会话一个 UUID）。11-11 版按 speak() 调用生成，粒度选小了：语音
    # 流式回复一轮含多次 speak（提前播报/尾巴/逐轮 express，15:24 实况一轮
    # 七八次爆发各带各的 ID）→ 段间照样重新抽卡。2026-11-14 改会话级：
    # 静默 10 分钟或 reset_doubao_section 才换新（见 _doubao_section）。
    section = ""
    if (voice or "").startswith("doubao:"):
        section = _doubao_section(iid, voice)
    _outbox_assign(list(range(base, base + len(parts))))   # 分配即登记在飞（发送端保序）
    for i, part in enumerate(parts):
        _tts_queue.put((base + i, part, voice, rate, iid, reply_ts, section))
    _notify_turn_anchor(iid, "speak")  # 链路锚点④：模型首条可解析输出 → TTS 调用
    return True


# ── 合成队列：合成完即交 master 裁决（2026-11-09 播报体系收口）───────────────
# 旧结构（synth∥play 双线程 + 代数快照 + 跨进程文件信号）已退役：判定散在
# worker（gen 快照）/master（barge-in）/页面（audioEpoch）三处互相猜时序，
# 15:10 实证打断信号迟到 3.5 分钟把 TA 新回复全误杀（skip stale gen）。
# 新结构：唯一队列=壳页面播放队列；master 在收货点（合成产物交回时）单点
# 判定"扬声器开着吗 + 这段是不是清空前开始合成的"；出声前实时核对权威源，
# 观察时机漂移天然无害。
_tts_queue: "queue.Queue[tuple[int, str, str, str, str, float]]" = queue.Queue()
_cur_reply_ts = 0.0   # 当前回复的起点时刻（early-speak armed 时标记；抢话抑制/旧尾巴作废裁决材料）

_section_synth_locks: dict[str, threading.Lock] = {}
_section_synth_mx = threading.Lock()


def _section_synth_lock(section: str) -> threading.Lock:
    """per-section 合成锁：同 section 的段严格串行打服务端（会话态续合成
    承受不起并发），空 section（非豆包声）各自独立不锁。"""
    if not section:
        return threading.Lock()
    with _section_synth_mx:
        lk = _section_synth_locks.get(section)
        if lk is None:
            lk = _section_synth_locks[section] = threading.Lock()
        return lk

# ── 豆包 section 会话级账本（2026-11-14 声音一致性）────────────────────────
# iid:voice → 会话 UUID；静默超阈值视为新会话才换新（reset_doubao_section
# 供语音会话生命周期显式重置）。同一会话内所有段共一个 UUID=声音底色整场一致。
_doubao_sections: dict[str, str] = {}
_doubao_section_used_at: dict[str, float] = {}
_DOUBAO_SECTION_IDLE_S = 600.0
_doubao_section_mx = threading.Lock()
_doubao_section_loaded = False   # 进程内只从盘载一次（懒加载旗标）


def _doubao_section_file() -> "Path":
    """section 账本落盘路径（runtime/doubao_sections.json）。

    23:00 实案：账本纯内存，引擎每次重启=UUID 丢=服务端丢上下文=重新
    抽卡（zhp 听到"明显音调变化"）。落盘后重启续用同 UUID，声音底色
    跨重启稳定；10 分钟静默换新规则不变。损坏即弃（退回重新抽卡）。"""
    from infrastructure.config import get_runtime_home

    return get_runtime_home() / "doubao_sections.json"


def _doubao_section_load() -> None:
    try:
        import json as _json

        p = _doubao_section_file()
        if not p.exists():
            return
        data = _json.loads(p.read_text(encoding="utf-8"))
        secs = data.get("sections") or {}
        used = data.get("used_at") or {}
        if isinstance(secs, dict) and isinstance(used, dict):
            _doubao_sections.update({str(k): str(v) for k, v in secs.items()})
            _doubao_section_used_at.update(
                {str(k): float(v) for k, v in used.items() if str(v).replace(".", "", 1).isdigit()}
            )
    except Exception:
        pass   # 损坏/缺失=退回重新抽卡，绝不阻塞合成


def _doubao_section_save() -> None:
    try:
        import json as _json

        _doubao_section_file().write_text(
            _json.dumps(
                {"sections": _doubao_sections, "used_at": _doubao_section_used_at},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    except Exception:
        pass


def _doubao_section(iid: str, voice: str) -> str:
    key = f"{iid}:{voice or ''}"
    now = time.time()
    with _doubao_section_mx:
        if not _doubao_sections and not _doubao_section_loaded:
            globals()["_doubao_section_loaded"] = True
            _doubao_section_load()
        sec = _doubao_sections.get(key)
        if sec and now - _doubao_section_used_at.get(key, 0.0) > _DOUBAO_SECTION_IDLE_S:
            sec = ""   # 久静=新会话，重新定底色
        if not sec:
            import uuid as _uuid

            sec = _doubao_sections[key] = _uuid.uuid4().hex
        _doubao_section_used_at[key] = now
        _doubao_section_save()
        return sec


def reset_doubao_section(iid: str) -> None:
    """语音会话开始/结束 → 清该实例的会话 section（新会话重新定底色）。"""
    with _doubao_section_mx:
        for k in [k for k in _doubao_sections if k.startswith(f"{iid}:")]:
            _doubao_sections.pop(k, None)
            _doubao_section_used_at.pop(k, None)
        _doubao_section_save()


def mark_agent_reply_start() -> None:
    """标记一条新回复的开始（agent early-speak armed 时调用）。

    之后 speak() 的所有段携带该时刻=同一回复的归属凭证：用户提交
    （note_submit）晚于它的段=被打断的旧回复尾巴，收货点作废（需求2）；
    新 armed 的回复晚于提交 → 放行。
    """
    global _cur_reply_ts
    _cur_reply_ts = time.time()
    # 观测（2026-11-11「第一次没播放」排查）：armed 时刻+调用方一次可见，
    # 与 stale drop 行的 reply_ts/void 值对账——armed 断没断一眼判案
    try:
        import sys as _sys

        logger.info(
            "reply armed at %.2f by %s", _cur_reply_ts,
            _sys._getframe(1).f_code.co_name,
        )
    except Exception:
        pass
_player_lock = threading.Lock()
_player_thread: threading.Thread | None = None


def _ensure_player() -> None:
    """懒启动合成线程×3 + 发送线程×1（第一次 speak 时起，常驻）。"""
    with _player_lock:
        global _player_thread
        if _player_thread is None:
            for i in range(3):
                threading.Thread(
                    target=_synth_worker_loop, name=f"tts-synth-{i}", daemon=True
                ).start()
            threading.Thread(target=_send_worker_loop, name="tts-send", daemon=True).start()
            _player_thread = True


# ── 段序号与推送账（2026-11-09 收口版）───────────────────────────────────────
# 唯一队列=壳页面播放队列（audioQueue）；master 收货判定通过即推页面。
# seq：本进程合成顺序号（页面断点回报/恢复续播的账本键）。
_next_seq = 0
# 已推浏览器的段账（假打断恢复的续播材料；收货点在 master 单点记账）。
# 三账按实例分桶（2026-11-09 zhp 跨实例质疑：B 实例的输入不得误带/误清
# A 实例的打断残局——投递/清除/续播消费口全部带 iid 取自家桶）
_web_segment_log: dict[str, list[tuple[int, str]]] = {}   # iid → 已推浏览器的段（seq, text）
_web_last_push_at: dict[str, float] = {}                  # iid → 最近推段时刻（打断注入的时效闸）
_pending_recovery: dict[str, dict[int, str]] = {}   # iid → 停播时捕获的未播段（seq → text）
_pending_recovery_at: dict[str, float] = {}         # iid → 捕获时刻（断点信息的 TTL 基准）


def note_web_playback(instance_id: str, started: bool) -> None:
    """浏览器回报音频播放起止（web 会话的 TTS 标记精确生命周期）。

    浏览器 AudioContext 开始出声 → started=True（touch 标记）；队列播空/
    被 stop_tts 打断 → started=False（清标记）。旧模式靠本地 afplay 进程
    结束清标记，浏览器模式没有本地进程——没有这个回报，标记只能 30s 过期，
    回声闸门和打断判断全建立在过时的"正在播报"状态上（2026-10-28 打断
    失灵事故根因）。
    """
    p_ = _tts_marker_path_for(instance_id)
    if p_ is None:
        return
    try:
        if started:
            p_.parent.mkdir(parents=True, exist_ok=True)
            p_.touch()
        else:
            p_.unlink(missing_ok=True)
    except Exception:
        pass


def _tts_marker_path_for(instance_id: str) -> "Path | None":
    try:
        from infrastructure.config import get_project_root

        if not instance_id:
            return None
        return get_project_root() / "var" / "run" / "voice" / f"tts_active_{instance_id}"
    except Exception:
        return None


def push_activity() -> int:
    """推送活动计数（每次成功推给浏览器 +1）。假打断恢复前用它检测
    "停播后是否已有新推送开始"——有则不续播，避免叠音。
    （替代旧 play_activity：本地播放线程退役后，"出声"=推到页面。）"""
    return _push_activity


_push_activity = 0


# ── 收声闸（2026-11-08 zhp"打断没生效"根治：打断只停播不收声）──────────
# 实证（11-08 15:27-15:30）：用户 3 分钟内连打 7 次——每次停掉当前段后，
# 在飞 LLM turn 继续生成，下一句 1~2s 后又推出来播（seq=7/8 在 stop 后
# 5s 照常下发）。停播解决"现在别出声"，收声闸解决"别再生成"。
# **载体=文件（var/run/voice/cut_signal_<iid>，原子写）**：生成与推送分属
# 两个进程——voice WS/推送在 master，实例 LLM 生成在 worker（16:09:42
# "wake owned by instance process" 实证）——进程内 dict 跨进程不可见
# （16:09:54 master 置闸后 worker 照常生成推送）。同进程/跨进程/未来
# master-execution 三种形态统一读写同一路径；与 tts_active_<iid> 标记同构。
# 链路：确凿人声打断（partial 级/句子级/STOP 指令）→ 停播 + 置闸 →
# agent 的 LLM 流式循环每 16 个事件查一次，命中即提前收声（voice_cut）。
# 归属：check 带 since_ts（流诞生时刻），只命中"流诞生之后置的闸"——
# flush 后立刻启动的新回答流不被旧插话的闸误杀；新一轮再被打断则命中。
# 时效自清：置位后 TTL 无流命中即自然失效（读口过期判定，无需清理线程）。
_CUT_TTL_DEFAULT_S = 30.0


def _cut_signal_path(instance_id: str) -> Path | None:
    try:
        from infrastructure.config import get_project_root

        iid = (instance_id or "").strip()
        if not iid:
            return None
        return get_project_root() / "var" / "run" / "voice" / f"cut_signal_{iid}"
    except Exception:
        return None


def arm_cut_signal(instance_id: str, ttl_s: float = 30.0) -> None:
    """置收声闸：确凿人声打断后调用。partial 级 8s（留恢复判定窗），
    句子级/STOP 指令 30s（白字/显式喊停=确凿）。"""
    p = _cut_signal_path(instance_id)
    if p is None:
        return
    try:
        import json

        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({"armed_at": time.time(), "ttl": ttl_s}))
        os.replace(tmp, p)   # 原子落盘：读侧永不见半截 JSON
    except Exception:
        logger.debug("arm_cut_signal write failed", exc_info=True)


def cut_signal_armed(instance_id: str, *, since_ts: float = 0.0) -> bool:
    """LLM 流检查点读口（非阻塞）：since_ts 之后置的闸才算命中本流。"""
    p = _cut_signal_path(instance_id)
    if p is None:
        return False
    try:
        import json

        d = json.loads(p.read_text())
        armed_at = float(d.get("armed_at", 0.0))
        ttl = float(d.get("ttl", _CUT_TTL_DEFAULT_S))
    except Exception:
        return False   # 无文件/半截文件（不应发生，原子写兜底）= 未置闸
    if armed_at <= 0.0 or armed_at <= since_ts:
        return False
    return time.time() - armed_at <= ttl


def _synth_worker_loop() -> None:
    """合成线程：取段→合成→投发送 outbox（保序交付，见 _send_worker_loop）。

    合成开始时刻 t0 随段上交——master 清空水位（drop_until）的裁决材料：
    t0 早于水位的段=清空前开始合成的旧段，收货点丢弃；晚于水位的段=清空
    后的新回应（往往正是被打断唤醒后的回答），必须放行（15:10 误杀根因）。
    """
    while True:
        seq, text, voice, rate, iid, reply_ts, section = _tts_queue.get()
        t0 = time.time()
        # voice/rate/section 入日志（23:09 同句内音调漂移排查）：段间声音
        # 参数不一致=抽卡断链直接判案——section 没续上/voice 解析分叉一眼可见
        logger.info(
            "TTS synth begin: seq=%d %r iid=%s voice=%r rate=%r section=%s",
            seq, text[:20], iid[:8], voice, rate, (section or "")[:8],
        )
        _notify_turn_anchor(iid, "synth")  # 链路锚点⑤：合成线程取到首块
        try:
            # 同 section 串行（23:09 同句内音调漂移实锤）：section 续合成是
            # 服务端会话态，同 section 并发请求互相抢上下文=第二段独立抽卡
            # （seq=5/6 同秒推完=并行同打）。per-section 锁：同一段声音的段
            # 严格顺序合成，不同 section（别的回复/实例）照旧并行不误伤。
            _sec_lock = _section_synth_lock(section)
            streamed = {"any": False}   # 是否已有分片流出（失败时决定 END vs skip）

            def _on_chunk(pcm: bytes, _seq=seq, _text=text, _iid=iid,
                          _t0=t0, _rt=reply_ts, _st=streamed) -> None:
                first = not _st["any"]
                _st["any"] = True
                _outbox_put_chunk(_seq, pcm, first=first, text=_text,
                                  iid=_iid, t0=_t0, reply_ts=_rt)

            with _sec_lock:
                if _tts_stream_enabled() and (voice or "").startswith("doubao:"):
                    # B4 流式下发：云端首帧 ~0.4s 即入发送队列，攒整段的 1~3s 拆掉
                    data, _ext = _synth_one(text, voice, rate, iid, section_id=section,
                                            on_chunk=_on_chunk)
                else:
                    data, _ext = _synth_one(text, voice, rate, iid, section_id=section)  # ext 仅本地播放时代产物，页面路径不用
        except Exception as exc:
            logger.warning("TTS synth failed: %s (%s)", exc, text[:30])
            _report_alert("tts_failed", f"语音合成失败：{exc}", iid or "")
            if streamed["any"]:
                # 已经流出分片：补失败结束片，让壳把半截段收尾（槽位不悬挂）
                _outbox_put_end(seq, False, text, iid, t0, reply_ts)
            else:
                _outbox_skip(seq)   # 该段不存在也要占位推进发送序，勿让发送线程死等
            continue
        if streamed["any"]:
            _outbox_put_end(seq, True, text, iid, t0, reply_ts)
        else:
            _outbox_put(seq, data, text, iid, t0, reply_ts)


# ── 发送端串行化 outbox（2026-11-09 乱序/吞段根治）───────────────────────────
# 3 合成线程并行，完成顺序≠seq 顺序；壳/页面播放器都是 FIFO（到货即播），
# 乱序交付即乱序播。master 收货排序救不了已发出的段（18:47 实证：短句先
# 合成完先到、master 锚定即播，真第一句晚到被当重复静默丢弃——seq=0/1
# 无任何日志凭空消失）——顺序必须在发送端保证。
# 模型：分配即登记在飞（_outbox_assign，speak 分配 seq 时同步做，消除
# "取段→登记"竞态窗口）；合成完成/失败进 outbox 并摘除在飞；唯一发送线程
# 只发"没有更小 seq 在飞"的最小段——严格保序、零固定等待（首段未完成时
# 后续段等待=播放器本来就该空窗等首段，不是额外延迟）。
# B4 流式下发：同一段的分片排进本 seq 的 FIFO（首片携带段元数据，过收货
# 裁决一次裁定整段；结束片=宣告本段在飞完成）。裁决三种走向：通过=逐片
# 直发（云端首帧 ~0.4s 即到，攒整段的 1~3s 是自己攒出来的）；扣住=攒满
# 整段按旧扣住路走（扣住语义不变：整段进 hold 队、停嘴 2s 补播）；拒绝=
# 剩余分片丢弃。线上同一时刻只有最小 seq 在发，分片永不跨段交错。
_send_outbox: "dict[int, deque]" = {}          # seq → 分片 FIFO（见上方模型注释）
_SEND_SKIP = object()                  # 合成失败占位：发送线程见之即越过（该段不存在）——整段模式专用
_SEND_FIRST = "first"                  # 流式首片：携带段元数据，发送线程据此过收货裁决（判定一次裁定整段）
_SEND_CHUNK = "chunk"                  # 流式后续片
_SEND_END = "end"                      # 流式结束片：宣告本段分片终结（在飞摘除点）
_send_inflight: set[int] = set()       # 已分配未完成的 seq（结束片/失败占位摘除）
_send_outbox_lock = threading.Lock()
_send_outbox_ready = threading.Event()
_send_stream_state: "dict[int, str]" = {}   # seq → streaming/held/blocked（仅发送线程读写）
_send_held_pcm: "dict[int, list]" = {}     # seq → 扣住段的 PCM 分片缓存（结束片时攒成整段走旧扣住路）

def _tts_stream_enabled() -> bool:
    """B4 流式下发开关（env ``DL_TTS_STREAM``，缺省开）：首片过闸后逐片直发，
    云端首帧 ~0.4s 即起播，与句长无关；关=整段攒完一次下发（旧行为，回退用）。"""
    return os.getenv("DL_TTS_STREAM", "1") != "0"


def _outbox_put_chunk(seq: int, pcm: bytes, *, first: bool,
                      text: str, iid: str, t0: float, reply_ts: float) -> None:
    """流式分片入队：first=True 的那片携带段元数据（发送线程据此过收货裁决）。"""
    with _send_outbox_lock:
        _send_outbox.setdefault(seq, deque()).append(
            (_SEND_FIRST if first else _SEND_CHUNK, pcm, text, iid, t0, reply_ts))
    _send_outbox_ready.set()


def _outbox_put_end(seq: int, ok: bool, text: str, iid: str,
                    t0: float, reply_ts: float) -> None:
    """流式段尾片：宣告本段分片终结（发送线程据此收尾并摘除在飞）。"""
    with _send_outbox_lock:
        _send_outbox.setdefault(seq, deque()).append(
            (_SEND_END, ok, text, iid, t0, reply_ts))
    _send_outbox_ready.set()


def _pcm24_to_wav(pcm: bytes) -> bytes:
    """裸 PCM（24k/16bit/mono）→ WAV 字节（扣住攒整段/跨进程兜底用）。"""
    import io as _io
    import wave as _wave

    buf = _io.BytesIO()
    with _wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(pcm)
    return buf.getvalue()


def _outbox_assign(seqs: list[int]) -> None:
    """speak 分配 seq 时登记在飞（必须在入合成队列之前）。"""
    with _send_outbox_lock:
        _send_inflight.update(seqs)
    _send_outbox_ready.set()


def _outbox_put(seq: int, data, text: str, iid: str, t0: float, reply_ts: float) -> None:
    """整段模式（B4 开关关/本地引擎）：合成完成整段入队。"""
    with _send_outbox_lock:
        _send_outbox.setdefault(seq, deque()).append((data, text, iid, t0, reply_ts))
    _send_outbox_ready.set()


def _outbox_skip(seq: int) -> None:
    """合成失败段占位（整段模式）：该 seq 永不会有音频，发送线程见之即越过。"""
    with _send_outbox_lock:
        _send_outbox[seq] = deque([_SEND_SKIP])
        _send_inflight.discard(seq)
    _send_outbox_ready.set()


def _drain_outbox() -> None:
    """单轮冲发送缓冲：只发"没有更小 seq 在飞"的最小段（严格保序）。

    cand > 在飞最小 → 有更早的段还没收完（整段未合成完 / 流式未到结束片），
    等它（回 wait）；cand ≤ 在飞最小（在飞的都比它大）或在飞空 → 该段就是
    顺序上的下一段，发。同一 seq 的分片 FIFO 一次冲完才轮到下一段——线上
    分片永不跨段交错。所有跳过路径留日志（zhp：丢弃无日志=断案无门）。
    """
    while True:
        with _send_outbox_lock:
            if not _send_outbox:
                return
            cand = min(_send_outbox)
            infl_min = min(_send_inflight) if _send_inflight else None
            if infl_min is not None and cand > infl_min:
                return   # 有更小 seq 还在合成/收片中：等它
            q = _send_outbox[cand]
            item = q.popleft()
            if not q:
                _send_outbox.pop(cand, None)
        _send_one_item(cand, item)


def _send_one_item(seq: int, item) -> None:
    """发送一项：整段（旧元组）直发；分片按段状态机走（见 outbox 模型注释）。"""
    global _push_activity
    if item is _SEND_SKIP:
        logger.info("TTS send skip: seq=%d（合成失败占位越过）", seq)
        return
    if not (isinstance(item, tuple) and isinstance(item[0], str)):
        # 整段模式：合成完的一次性 WAV（整段项=该 seq 的终结项，发完即摘在飞；
        # 旧版在 _outbox_put 时摘，B4 入队/发送分离后归位到发送完成处）
        data, text, iid, t0, reply_ts = item
        try:
            _send_web_tts(data, text, iid, seq, t0, reply_ts)
        except Exception as exc:
            logger.exception("TTS send failed seq=%d (loop continues)", seq)
            _report_alert("tts_failed", f"语音下发失败（seq={seq}）：{exc}", iid or "")
        finally:
            with _send_outbox_lock:
                _send_inflight.discard(seq)
        return

    kind = item[0]
    if kind == _SEND_FIRST:
        _, pcm, text, iid, t0, reply_ts = item
        try:
            verdict = playback_port().push_tts_stream_start(iid, seq, text, t0, reply_ts)
        except Exception:
            logger.exception("tts stream start failed seq=%d（按拒绝处理）", seq)
            verdict = "drop"
        if verdict == "ok":
            _send_stream_state[seq] = "streaming"
            try:
                playback_port().push_tts_stream_data(iid, seq, pcm)
            except Exception:
                logger.exception("tts stream data failed seq=%d", seq)
        elif verdict == "hold":
            # 扣住（用户在说话/出口冻结）：攒满整段按旧扣住路走，语义不变
            _send_stream_state[seq] = "held"
            _send_held_pcm[seq] = [pcm]
            logger.info("TTS stream seq=%d held（闸判扣住，攒整段）", seq)
        elif verdict is None:
            # 本进程无该实例会话（worker 合成拓扑，ws 会话在 master）：攒整段走
            # 旧跨进程兜底——_send_web_tts 内置 HTTP push→master 全量裁决，与
            # B4 前整段路逐字节同语义。流式收益只在「合成进程=会话进程」成立
            # （B5 合成归 master 后此处自动点亮流式，无需再改）。
            _send_stream_state[seq] = "nosession"
            _send_held_pcm[seq] = [pcm]
            logger.info("TTS stream seq=%d no-session（worker 拓扑）→攒整段跨进程", seq)
        else:
            _send_stream_state[seq] = "blocked"
            logger.info("TTS stream seq=%d blocked（判定拒绝，剩余分片丢弃）", seq)
        return
    if kind == _SEND_CHUNK:
        state = _send_stream_state.get(seq)
        if state == "streaming":
            try:
                playback_port().push_tts_stream_data(item[3], seq, item[1])
            except Exception:
                logger.exception("tts stream data failed seq=%d", seq)
        elif state in ("held", "nosession"):
            _send_held_pcm.setdefault(seq, []).append(item[1])
        elif state != "blocked":
            # 没有首片就来了分片=不该发生的状态错位：留痕丢弃
            logger.warning("TTS stream seq=%d chunk without start（丢弃）", seq)
        return
    if kind == _SEND_END:
        _, ok, text, iid, t0, reply_ts = item
        state = _send_stream_state.pop(seq, None)
        held = _send_held_pcm.pop(seq, None)
        sent_ok = False
        try:
            if state == "streaming":
                sent_ok = bool(playback_port().push_tts_stream_end(iid, seq, ok))
            elif state == "held":
                # 扣住段收尾：攒成整段 WAV 走旧扣住路（整段进 hold 队，停嘴补播）
                sent_ok = bool(playback_port().hold_tts_stream(
                    iid, _pcm24_to_wav(b"".join(held or [])), text, seq, t0, reply_ts))
            elif state == "nosession":
                # worker 拓扑收尾：攒成的整段 WAV 走 _send_web_tts（跨进程投递，
                # master 侧全量裁决；合成中断=无音频，与旧整段失败占位同语义）
                if ok:
                    sent_ok = bool(_send_web_tts(
                        _pcm24_to_wav(b"".join(held or [])), text, iid, seq, t0, reply_ts))
                else:
                    logger.info("TTS stream seq=%d nosession 合成中断：无音频占位越过", seq)
            elif state is None:
                logger.info("TTS stream seq=%d skip（未发出任何分片即失败，占位越过）", seq)
            # blocked：判定拒绝，收尾即收，无副作用
        except Exception:
            logger.exception("tts stream end failed seq=%d", seq)
        finally:
            with _send_outbox_lock:
                _send_inflight.discard(seq)   # 结束片=本段在飞完成，下一段才可发
        if sent_ok and state != "nosession":   # nosession 的记账在 _send_web_tts 内已做，勿双写
            if seq >= 0:
                seg_log = _web_segment_log.setdefault(iid, [])
                seg_log.append((seq, text))
                _web_last_push_at[iid] = time.time()
                del seg_log[:-40]  # 有界：只留最近的（恢复窗口只看最近一轮）
            _push_activity += 1
            logger.info("voice → web browser (stream): %d chars", len(text))
        return
    logger.warning("TTS send unknown item seq=%d kind=%r（丢弃）", seq, kind)


def _send_worker_loop() -> None:
    """发送线程：事件驱动的唯一交付出口（合成完 set 唤醒，0.5s 轮询兜底）。"""
    while True:
        _send_outbox_ready.wait(timeout=0.5)
        _send_outbox_ready.clear()
        _drain_outbox()


# ── Kokoro 本地引擎（离线、无抖动）────────────────────────────────────────────
_kokoro_server_checked = False
_kokoro_server_available = False


def _ensure_kokoro_server() -> bool:
    """检查 Kokoro server 是否在运行，没运行则自动启动。返回是否可用。

    Server 启动需要 ~5s（加载 ONNX 模型），首次调用会阻塞等待。
    """
    global _kokoro_server_checked, _kokoro_server_available, _kokoro_server_last_check
    if _kokoro_server_checked:
        if not _kokoro_server_available:
            # 每 60s 重试一次
            import time as _t
            if _t.time() - _kokoro_server_last_check > 60:
                _kokoro_server_checked = False
            else:
                return False
        else:
            return True

    import time as _t
    _kokoro_server_last_check = _t.time()
    _kokoro_server_checked = True

    # Check health
    try:
        import requests
        r = requests.get(f"{KOKORO_SERVER_URL}/api/health", timeout=2)
        # 兼容两代 server 响应：新版 {"engine": "kokoro"}；旧版（2026-10 起
        # 常驻的那只）{"status":"ok","model":"kokoro-v1.1-zh..."} 无 engine 字段
        # ——只认 engine 会把健康服务判死，全部回退 say（2026-10-28 播报变声事故）
        body = {}
        try:
            body = r.json()
        except Exception:
            body = {}
        healthy = (
            r.status_code == 200
            and (body.get("engine") == "kokoro"
                 or str(body.get("status")) == "ok"
                 or "kokoro" in str(body.get("model") or ""))
        )
        if healthy:
            _kokoro_server_available = True
            logger.info("Kokoro server already running (model=%s)", body.get("model"))
            return True
    except Exception:
        pass

    # Start server in background
    logger.info("Starting Kokoro server...")
    try:
        subprocess.Popen(
            [KOKORO_VENV_PYTHON, KOKORO_SERVER_SCRIPT],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd=_REPO_ROOT,
        )
    except Exception as exc:
        logger.warning("Failed to start Kokoro server: %s", exc)
        _kokoro_server_available = False
        return False

    # Wait for server to be ready (max 15s)
    for _ in range(30):
        _t.sleep(0.5)
        try:
            import requests
            r = requests.get(f"{KOKORO_SERVER_URL}/api/health", timeout=2)
            if r.status_code == 200 and r.json().get("engine") == "kokoro":
                _kokoro_server_available = True
                logger.info("Kokoro server started successfully")
                return True
        except Exception:
            pass

    logger.warning("Kokoro server failed to start within 15s")
    _kokoro_server_available = False
    return False


def _rate_to_speed(rate: str) -> float:
    """将 edge-tts 风格 rate ('+60%', '-20%') 转为 Kokoro speed (1.6, 0.8)。"""
    try:
        pct = int(rate.replace('%', '').replace('+', ''))
        speed = 1.0 + pct / 100.0
        return min(max(speed, 0.5), 2.0)
    except (ValueError, AttributeError):
        return 1.0


# ── Kokoro 长句拆短并行合成（2026-10-28 播报提速）─────────────────────────────
# 实测 kokoro ONNX 合成耗时 ∝ 文本长度（6字 0.8s / 30字 5.1s），整句串行让
# "提前播报"的收益被合成吃掉。按标点拆 ≤12 字的子句并行请求再拼接 WAV，
# 30 字 5.1s → 3 路并行 ≈ 1.7s，首句出声时间 ≈ 最短子句的合成时间。

_KOKORO_CHUNK_MAX = 9
_KOKORO_CHUNK_SPLIT = "，。！？；、,.!?; \n"

# 云端合成块长（2026-10-30，原为讯飞所设、今豆包沿用）：句级切块的上限。首版按 12 字碎块切导致
# 每个逗号一次独立合成 = 每个逗号一次韵律停顿，听感"一顿一顿"（zhp 卡顿
# 反馈）——云端 RTF≈0.2-0.3 吃得下句级块（20-30 字 ≈5-7s 音频合成 1-2s），
# 停顿只应出现在句子边界（自然节奏）。
# 2026-11-01 30→100（zhp"大段 TTS 让语气连贯更自然"）：块边界=韵律断点，
# 句级 30 字切块每块独立推理、跨句语气全断。豆包是**请求内流式**
# 出音频（首包 0.3-0.4s 与块大小无关）——加大窗口首声不变，块内（2-4 句）
# 语气连贯。100 字约 3-4 句：兼顾连贯与单块重试粒度。
_CLOUD_CHUNK_MAX = 100


def split_for_cloud(text: str, max_len: int = _CLOUD_CHUNK_MAX) -> list[str]:
    """云端引擎朗读块：句级优先（保韵律连读），超长句逗号二段切。

    与 split_for_tts（kokoro，9 字碎块）语义不同：合成器按块独立出声，
    块边界 = 韵律断点——只在句号级断才自然。逗号只在句子超过 max_len 时
    作为兜底切点，无任何标点的超长串硬切。
    """
    import re

    out: list[str] = []
    # 1) 句号级切分（终止符保留在句尾）
    for s in re.findall(r"[^。！？；!?;\n]*[。！？；!?;\n]|[^。！？；!?;\n]+", text):
        s = s.strip()
        if not s:
            continue
        if len(s) <= max_len:
            out.append(s)
            continue
        # 2) 超长句：逗号/顿号处贪心合并到 ~max_len
        parts = [p for p in re.split(r"(?<=[，、,])", s) if p]
        buf = ""
        for p in parts:
            if buf and len(buf) + len(p) > max_len:
                out.append(buf)
                buf = p
            else:
                buf += p
        if buf:
            out.append(buf)
    # 3) 无标点的超长残片（如长数字串）：硬切
    final: list[str] = []
    for piece in out:
        while len(piece) > max_len:
            final.append(piece[:max_len])
            piece = piece[max_len:]
        if piece:
            final.append(piece)
    return final or [text]


def split_for_tts(text: str, max_len: int = _KOKORO_CHUNK_MAX) -> list[str]:
    """把文本拆成 ≤max_len 的朗读子句（标点处切，不劈词尽量保语义）。"""
    out: list[str] = []
    buf = ""
    for ch in text:
        buf += ch
        if ch in _KOKORO_CHUNK_SPLIT and len(buf) >= max_len // 2:
            out.append(buf)
            buf = ""
    if buf.strip():
        out.append(buf)
    return [c for c in out if c.strip()]


def merge_wav_bytes(wavs: list[bytes]) -> bytes:
    """把同一参数的多个 WAV 字节流按序合并为一个（wave 模块解包再打包）。"""
    import io
    import wave

    if len(wavs) == 1:
        return wavs[0]
    params = None
    frames = b""
    for w in wavs:
        with wave.open(io.BytesIO(w), "rb") as wf:
            if params is None:
                params = wf.getparams()
            frames += wf.readframes(wf.getnframes())
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setparams(params)
        out.writeframes(frames)
    return buf.getvalue()


def _kokoro_synth(text: str, voice: str, rate: str, timeout: int = 30) -> bytes:
    """合成整段文本为 WAV 字节。长文本拆短并行请求（单请求 ∝ 长度）。"""
    import requests as _req
    from concurrent.futures import ThreadPoolExecutor

    chunks = split_for_tts(text)
    speed = _rate_to_speed(rate)

    def _one(chunk: str) -> bytes:
        r = _req.post(
            f"{KOKORO_SERVER_URL}/api/tts",
            json={"text": chunk, "voice": voice or DEFAULT_KOKORO_VOICE, "speed": speed},
            timeout=timeout,
        )
        if r.status_code != 200:
            raise RuntimeError(f"kokoro HTTP {r.status_code}")
        return r.content

    if len(chunks) <= 1:
        return _one(text.strip() or text)
    with ThreadPoolExecutor(max_workers=min(4, len(chunks))) as pool:
        parts = list(pool.map(_one, chunks))
    return merge_wav_bytes(parts)


def _tail_pad_ms(text: str) -> int:
    """块尾呼吸垫按标点分级（2026-11-01 zhp"句中的停顿都短，节奏赶"）：
    句号级块边界 380ms（人句间停顿 350-500ms）、逗号级 220ms、其他 180。
    块内部（100 字窗口内 3-4 句）的韵律由合成器推理给出，这里只管块边界。"""
    t = (text or "").rstrip()
    if not t:
        return 180
    if t[-1] in "。？！!?；":
        return 380
    if t[-1] in "，、,;":
        return 220
    return 180


def _trim_edge_silence(
    pcm: bytes, rate: int, *, head_keep_ms: int = 60, tail_keep_ms: int = 180,
    threshold: float = 0.008,
) -> bytes:
    """裁掉合成音频自带的边缘静音（2026-10-30 zhp"块间卡顿"实测根因）。

    超拟人每块尾部自带 ~750ms 静音（逗号/句号无差别）、头部 ~78ms——切块
    播报时每个块边界都叠 0.75s 死寂。裁到保留自然呼吸的短垫（尾 180ms /
    头 60ms，≈-42dB 以下算静音）。v2 小燕尾静音仅 16ms，本函数为 no-op。
    """
    try:
        import numpy as _np

        x = _np.frombuffer(pcm, dtype=_np.int16)
        if x.size < rate // 5:
            return pcm  # 太短不动
        amp = _np.abs(x.astype(_np.float32) / 32768.0)
        nz = _np.where(amp > threshold)[0]
        if nz.size == 0:
            return pcm  # 全静音（异常合成）不动，交给上层报错逻辑
        head = max(0, nz[0] - int(rate * head_keep_ms / 1000))
        tail = min(x.size, nz[-1] + 1 + int(rate * tail_keep_ms / 1000))
        out = x[head:tail]
        # 尾垫不足（豆包尾部静音比目标垫短）→ 补零到垫长：保证块间最小
        # 停顿（节奏自然），裁剪本身只裁不加
        voiced_end = nz[-1] + 1 - head
        pad_needed = int(rate * tail_keep_ms / 1000) - (out.size - voiced_end)
        if pad_needed > 0:
            out = _np.concatenate([out, _np.zeros(pad_needed, dtype=_np.int16)])
        return out.tobytes()
    except Exception:
        return pcm  # 裁剪失败宁可留静音也不能坏音频


# ── 豆包（火山引擎）TTS 2.0（2026-11-01 zhp 提供凭据接入，doubao: 前缀路由）────
# wss://openspeech.bytedance.com/api/v3/tts/unidirectional/stream ｜ 单向流式：
# 一次性发全文、流式收音频。凭据：App ID + Access Token 两件套
# （Secret Key 不参与 WS 鉴权），ASR 同源共用（见 volc_sauc.py）。解析序
# （_doubao_creds）：系统 config/local.yaml perception.doubao（设置页写
# 入点=唯一归属；2026-11-11 zhp 定案 ASR/TTS 凭据不按 agent 配，实例层
# 退役）→ voice_sense.yaml web_voice.doubao（旧全局兜底）。
# 协议要点（2026-11-01 连通性实测踩坑，整数一律大端）：
#   1. sendText 帧无 event 号：11 10 10 00 + payload_len(4B) + JSON
#      {user.uid, req_params{text/speaker/audio_params}}——照双向流式的带
#      event 帧写会被报 55000000 resource mismatch。
#   2. FinishConnection（11 14 10 00 + event=2 + len=2 + "{}"）必须在收到
#      SessionFinished(152) 之后发——提前发=掐断合成只回 52 关闭。
#   3. 资源↔音色必须同代：seed-tts-2.0 只配 *_uranus_bigtts（2.0 音色）；
#      moon/mars 后缀是 1.0 音色，报 "resource ID is mismatched with
#      speaker related resource"。uranus=TTS2.0 / jupiter=S2S-O / saturn=SC2.0。
#   4. 错误帧 byte1=0xF0：4-7 位错误码 + JSON message；正常帧布局
#      event(4B) + sid_len(4B) + sid + payload_len(4B) + payload，音频帧
#      （byte1 高 4 位=0b1011）payload 为原始 PCM 字节，非 base64。
# 实测延迟（24k pcm，12 字块）：首包 ~0.4s、全程 ~0.5-1.0s。
_DOUBAO_TTS_URL = "wss://openspeech.bytedance.com/api/v3/tts/unidirectional/stream"
_DOUBAO_DEFAULT_SPEAKER = "zh_female_vv_uranus_bigtts"  # Vivi 2.0，实测可用


def _doubao_creds(instance_id: str | None = None) -> tuple[str, str]:
    """(app_id, access_token)——豆包应用凭据，TTS 与 ASR 共用同一应用授权。

    两层解析（齐套才生效，逐层回退），全部系统级——**实例层已退役**
    （2026-11-11 zhp 定案：LLM 脑子可以按 agent 分配，ASR/TTS 配置不需
    要按 agent 配，实例层只保音色等行为项；实例前端也没有语音凭据配置
    面）。当日实锤：实例 app.yaml 残留欠费旧账号遮蔽系统层新凭据，
    sauc 握手 403 循环——退役而非降优先级。

    1. 系统 config/local.yaml perception.doubao（2026-11-10 独立存储定案
       =管理台「语音对话」段写入点，唯一归属）
    2. 全局 config/voice_sense.yaml 的 web_voice.doubao（旧全局兜底，
       迁移兼容）
    兼容旧段名 doubao_tts。instance_id 形参保留（调用面带 iid 传入），
    但不再参与解析。
    """
    # 系统级凭据（2026-11-10 zhp 独立存储定案；2026-11-11 定为唯一归属）：
    # 管理台「语音对话」段写入 config/local.yaml 的 perception.doubao，
    # 与 perception/config.py 机器层合并同一事实源——凭据合体后旧两处读
    # 不到新写入口，豆包 TTS/ASR 会静默丢凭据（test_written_creds_flow 实锤）。
    try:
        from infrastructure.config import get_system_config_path
        import yaml

        sp = get_system_config_path()
        if sp.exists():
            sys_perc = (yaml.safe_load(sp.read_text(encoding="utf-8")) or {}).get("perception") or {}
            db = (sys_perc or {}).get("doubao") or (sys_perc or {}).get("doubao_tts") or {}
            pair = tuple(str(db.get(k) or "").strip() for k in ("app_id", "access_token"))
            if all(pair):
                return pair  # type: ignore[return-value]
    except Exception:
        logger.debug("system doubao creds read failed", exc_info=True)
    # 旧全局兜底（voice_sense.yaml，迁移兼容；齐套才生效）
    try:
        from infrastructure.config import get_project_root
        import yaml

        cfg = yaml.safe_load(
            (get_project_root() / "config" / "voice_sense.yaml").read_text(encoding="utf-8")
        ) or {}
        wv = cfg.get("web_voice") or {}
        db = wv.get("doubao") or wv.get("doubao_tts") or {}
        return str(db.get("app_id") or ""), str(db.get("access_token") or "")
    except Exception:
        return ("", "")


def _rate_to_doubao_speech_rate(rate: str) -> int:
    """edge 风格 rate ('+30%') → 豆包 speech_rate [-50,100]（0=默认，100=两倍速）。"""
    try:
        pct = int(rate.replace("%", "").replace("+", ""))
        return int(min(100, max(-50, pct)))
    except (ValueError, AttributeError):
        return 0


# ── 豆包连接复用（2026-11-11 zhp"跨句子音色不统一"根修）─────────────────────
# section_id 已每回复一个，但旧实现每段各自建连+FinishConnection 即关——服务
# 端会话连续性锚在连接生命周期上，一段一连接=N 个独立小会话，韵律/情感仍逐
# 请求抽卡。改同一 (实例,音色,section) 复用一条连接串行请求（152 会话结束后
# 连接不关不发 FinishConnection），段间空隙超时/失败即弃并自动回退一次性
# 连接。3 合成线程并发：同 key 持锁串行（同回复段本就该顺序合成），跨 key
# 不受影响。kill-switch：DL_DOUBAO_WS_REUSE=0。
_DOUBAO_WS_IDLE_S = 10.0    # 段间空隙超过即弃（回复已结束/段太散）
_DOUBAO_WS_CACHE_MAX = 8    # 缓存上限（key 含随机 uuid，防泄漏式积累）
_doubao_ws_cache: "dict[str, dict]" = {}
_doubao_ws_cache_guard = threading.Lock()
_doubao_section_locks: "dict[str, tuple]" = {}   # key → (RLock, 创建时刻)
_doubao_section_locks_guard = threading.Lock()
_DOUBAO_SECTION_LOCKS_MAX = 64


def _doubao_section_lock(key: str) -> threading.Lock:
    """同一 section（=同一轮回复）整轮合成串行化（2026-11-12 跨句音色漂移根修）。

    902 行注释的设计意图是「同 key 持锁串行」，但池锁实现是「锁忙即新建」
    ——3 合成线程并行时同回复各段各建连接；且首段合成期间连接尚未入缓存，
    后续段照样扑空新建。N 连接=N 个独立服务端会话=韵律逐请求抽卡（10:xx
    zhp 复听实证）。段级 RLock 让整轮回复顺序复用同一条连接：与 seq 保序
    播放天然匹配（后句本就排在后句播），不增首响；fresh-retry 同线程重入
    由 RLock 吸收。"""
    with _doubao_section_locks_guard:
        ent = _doubao_section_locks.get(key)
        if ent is None:
            ent = (threading.RLock(), time.time())
            _doubao_section_locks[key] = ent
            while len(_doubao_section_locks) > _DOUBAO_SECTION_LOCKS_MAX:
                k = min(_doubao_section_locks, key=lambda x: _doubao_section_locks[x][1])
                if _doubao_section_locks[k][0] is ent:
                    break
                _doubao_section_locks.pop(k)
        return ent[0]


def _doubao_ws_take(key: str, timeout: float):
    """取同 section 的复用连接：持锁返回 entry；无/过期/锁忙 → None（走新建）。"""
    with _doubao_ws_cache_guard:
        entry = _doubao_ws_cache.get(key)
    if entry is None:
        return None
    if not entry["lock"].acquire(timeout=max(1.0, float(timeout))):
        return None   # 别的线程正在同回复顺序合成中 → 新建，不阻塞
    with _doubao_ws_cache_guard:
        entry = _doubao_ws_cache.get(key)
    if entry is None or entry.get("ws") is None:
        if entry is not None:
            entry["lock"].release()
        return None
    if time.time() - entry["at"] > _DOUBAO_WS_IDLE_S:
        try:
            entry["ws"].close()
        except Exception:
            pass
        with _doubao_ws_cache_guard:
            _doubao_ws_cache.pop(key, None)
        entry["lock"].release()
        return None
    return entry   # 调用方收尾必须 _doubao_ws_put / _doubao_ws_drop（释放锁）


def _doubao_ws_put(key: str, ws, entry: dict) -> None:
    """成功一段：连接回缓存刷新时刻（释放锁，所有权移交缓存）。"""
    entry["ws"] = ws
    entry["at"] = time.time()
    entry["lock"].release()


def _doubao_ws_drop(entry: dict) -> None:
    """连接坏掉/被淘汰：关闭并释放锁（缓存摘除由调用方做）。"""
    try:
        entry["ws"].close()
    except Exception:
        pass
    try:
        entry["lock"].release()
    except Exception:
        pass


def _doubao_ws_store(key: str, ws) -> None:
    """新连接用完一段且可复用：入缓存；超限顺手关最旧（防 uuid key 积累）。"""
    stale = None
    with _doubao_ws_cache_guard:
        _doubao_ws_cache[key] = {"ws": ws, "at": time.time(),
                                 "lock": threading.Lock()}
        while len(_doubao_ws_cache) > _DOUBAO_WS_CACHE_MAX:
            k = min(_doubao_ws_cache, key=lambda x: _doubao_ws_cache[x]["at"])
            if k == key:
                break
            stale = _doubao_ws_cache.pop(k)
    if stale:
        _doubao_ws_drop(stale)


def _doubao_synth(text: str, speaker: str, rate: str, timeout: int = 15,
                  instance_id: str = "", section_id: str = "",
                  on_chunk=None, _retry: bool = True) -> bytes:
    """豆包单向流式合成 → WAV 字节（24k/16bit/mono）。凭据见 _doubao_creds。

    ``section_id``（TTS2.0）：跨请求会话 ID，同一轮回复全段共用；并配合
    连接复用（上方缓存注释）——服务端一段一连接会退化成 N 个独立小会话
    （韵律逐请求抽卡=跨句音色漂移）。

    ``on_chunk``：流式出口（B4 流式下发）。给了就**每收一帧音频原样回调**
    （24k/16bit/mono 裸 PCM，未去首尾静音），调用方边收边往下发；返回值仍
    是完整 WAV（段尾时长/回声基准用）。云端首帧 ~0.4s 就到，攒整段的那
    1~3s 是我们攒出来的——回调把它拆掉。注意：已经回调过的流不再走「复用
    连接坏了→重连重试」——重试会从头再发一遍=前段音频重复播。"""
    import io as _io
    import json as _json
    import uuid as _uuid
    import wave as _wave
    from websocket import create_connection as _cw

    emitted = False

    def _emit(d: bytes) -> None:
        nonlocal emitted
        emitted = True
        on_chunk(d)

    app_id, access_token = _doubao_creds(instance_id)
    if not (app_id and access_token):
        raise RuntimeError(
            "doubao TTS credentials missing (config/local.yaml perception.doubao "
            "/ voice_sense.yaml web_voice.doubao)"
        )

    payload = _json.dumps({
        "user": {"uid": "digital-life"},
        "req_params": {
            "text": text,
            "speaker": speaker or _DOUBAO_DEFAULT_SPEAKER,
            **({"section_id": section_id} if section_id else {}),
            "audio_params": {
                "format": "pcm", "sample_rate": 24000,
                "speech_rate": _rate_to_doubao_speech_rate(rate),
            },
        },
    }).encode("utf-8")
    _reuse = os.getenv("DL_DOUBAO_WS_REUSE", "1") != "0" and bool(section_id)
    key = (f"{instance_id}:{speaker or _DOUBAO_DEFAULT_SPEAKER}:{section_id}"
           if _reuse else "")
    _sec_lk = _doubao_section_lock(key) if key else None
    if _sec_lk is not None:
        _sec_lk.acquire()   # 同回复整轮串行（fresh-retry 同线程重入由 RLock 吸收）
    entry = _doubao_ws_take(key, timeout) if key else None
    reused = entry is not None
    if not reused:
        ws = _cw(_DOUBAO_TTS_URL, timeout=timeout, header=[
            f"X-Api-App-Key: {app_id}",
            f"X-Api-Access-Key: {access_token}",
            "X-Api-Resource-Id: seed-tts-2.0",
            f"X-Api-Request-Id: {_uuid.uuid4()}",
        ])
    else:
        ws = entry["ws"]
    logger.info("TTS doubao conn %s section=%s...", "reuse" if reused else "fresh",
                (section_id or "")[:8])
    try:
        # sendText：无 event 号（段头注释踩坑 1）
        ws.send_binary(b"\x11\x10\x10\x00" + len(payload).to_bytes(4, "big") + payload)
        pcm = b""
        frames = 0
        while True:
            res = ws.recv()
            frames += 1
            if not isinstance(res, (bytes, bytearray)) or len(res) < 4:
                raise RuntimeError(f"doubao TTS bad frame: {str(res)[:80]}")
            msg_type = res[1] >> 4
            if msg_type == 0b1111:  # 错误帧
                code = int.from_bytes(res[4:8], "big")
                raise RuntimeError(
                    f"doubao TTS code={code}: {bytes(res[8:])[:160].decode('utf-8', 'replace')}"
                )
            # 正常帧：event(4B) + sid_len(4B) + sid + payload_len(4B) + payload
            event = int.from_bytes(res[4:8], "big")
            pos = 8
            sid_len = int.from_bytes(res[pos:pos + 4], "big")
            pos += 4 + sid_len
            payload_len = int.from_bytes(res[pos:pos + 4], "big")
            pos += 4
            data = bytes(res[pos:pos + payload_len])
            if msg_type == 0b1011:  # 音频帧
                pcm += data
                if on_chunk is not None and data:
                    _emit(data)
            elif event == 152:  # SessionFinished
                break
            elif event == 153:  # SessionFailed
                raise RuntimeError(f"doubao TTS session failed: {data[:160].decode('utf-8', 'replace')}")
            if frames > 2000:
                raise RuntimeError("doubao TTS too many frames")
        # 152 会话结束=本段完成：复用模式下连接回缓存（不发 FinishConnection
        # 不关——踩坑 2 的 FinishConnection 只在最终弃连时发），下段续用
        if key:
            if reused:
                _doubao_ws_put(key, ws, entry)
            else:
                _doubao_ws_store(key, ws)
            ws = None   # 所有权移交缓存，finally 不再关
    except Exception:
        if entry is not None:
            with _doubao_ws_cache_guard:
                _doubao_ws_cache.pop(key, None)
            _doubao_ws_drop(entry)
        if reused and _retry and not emitted:
            # 复用连接已坏（服务端提前关/协议失步）：回退一次性连接重试一次。
            # 已经流出去帧的流不重试——重试=从头再发=前段重复播（B4 流式口径）
            logger.warning("doubao TTS reused conn failed → fresh retry: %r", text[:20])
            return _doubao_synth(text, speaker, rate, timeout=timeout,
                                 instance_id=instance_id, section_id=section_id,
                                 on_chunk=on_chunk, _retry=False)
        raise
    finally:
        if _sec_lk is not None:
            _sec_lk.release()
        if ws is not None:
            if not reused:
                # FinishConnection 必须在 152 之后发（段头注释踩坑 2）；此后即关
                try:
                    ws.send_binary(b"\x11\x14\x10\x00" + (2).to_bytes(4, "big")
                                   + (2).to_bytes(4, "big") + b"{}")
                except Exception:
                    pass
            try:
                ws.close()
            except Exception:
                pass
    if not pcm:
        raise RuntimeError("doubao TTS returned no audio")
    pcm = _trim_edge_silence(pcm, 24000, tail_keep_ms=_tail_pad_ms(text))
    buf = _io.BytesIO()
    with _wave.open(buf, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(24000)
        w.writeframes(pcm)
    return buf.getvalue()


# ── VoxCPM2（Yoolee 内网 TTS，2026-10-29 zhp 提供接口）─────────────────────────
# ws://<host>/ws/tts?api_key=... ｜ JSON 控制帧 + 二进制 48k PCM16LE mono
# 一次性调用模式：每次合成单独建连、发完即关（文档 2.3 兼容说明支持）。
# 音色名以 "vox:" 前缀路由（如 vox:cs_lora_refmix），端点/密钥在
# voice_sense.yaml web_voice.voxcpm 段。内网不可达时回退 say。

def _voxcpm_endpoint() -> tuple[str, str, str, str]:
    """(ws_url_with_key, voice, quality, api_key) 从 voice_sense.yaml 读。"""
    try:
        import yaml

        from infrastructure.config import get_project_root

        cfg = yaml.safe_load(
            (get_project_root() / "config" / "voice_sense.yaml").read_text(encoding="utf-8")
        ) or {}
        vx = (cfg.get("web_voice") or {}).get("voxcpm") or {}
        url = str(vx.get("url") or "ws://172.31.3.159:18083/ws/tts")
        key = str(vx.get("api_key") or "test")
        sep = "&" if "?" in url else "?"
        return (
            f"{url}{sep}api_key={key}",
            str(vx.get("voice") or "cs_lora_refmix"),
            str(vx.get("quality") or "standard"),
            key,
        )
    except Exception:
        return ("ws://172.31.3.159:18083/ws/tts?api_key=test", "cs_lora_refmix", "standard", "test")


# VoxCPM 熔断（2026-10-29：key 失效 403 时每句白试一次握手再回退，拖慢出声）
_voxcpm_fail_streak = 0
_voxcpm_blocked_until = 0.0


def _voxcpm_available() -> bool:
    return time.time() >= _voxcpm_blocked_until


def _note_voxcpm_result(ok: bool) -> None:
    global _voxcpm_fail_streak, _voxcpm_blocked_until
    if ok:
        _voxcpm_fail_streak = 0
        return
    _voxcpm_fail_streak += 1
    if _voxcpm_fail_streak >= 3:
        _voxcpm_blocked_until = time.time() + 300  # 冷却 5 分钟
        _voxcpm_fail_streak = 0
        logger.warning("voxcpm 熔断 5 分钟（连续失败）——期间直接走回退引擎")


def _voxcpm_synth(text: str, voice: str) -> bytes:
    """一段文本 → WAV 字节（48k PCM 包装成 RIFF，浏览器/afplay 通吃）。"""
    import json as _json
    import uuid as _uuid
    import wave as _wave
    import io as _io

    import websocket as _ws

    url, default_voice, quality, _ = _voxcpm_endpoint()
    turn = _uuid.uuid4().hex[:12]
    req = {
        "id": f"{turn}-0",
        "text": text,
        "voice": voice or default_voice,
        "quality": quality,
        "turn_id": turn,
        "sticky_key": turn,
        "tts_unit_index": 0,
    }
    ws = _ws.create_connection(url, timeout=3)
    pcm = bytearray()
    started = False
    try:
        ws.send(_json.dumps(req, ensure_ascii=False))
        ws.settimeout(20)  # 首块 5s 由下方整体限时兜底；块间空闲 20s
        import time as _time

        deadline = _time.time() + 20
        first_deadline = _time.time() + 5
        while _time.time() < deadline:
            msg = ws.recv()
            if isinstance(msg, (bytes, bytearray)):
                if not started:
                    continue  # start 前的残留音频丢弃（协议 2.4）
                pcm.extend(msg)
                continue
            try:
                ev = _json.loads(msg)
            except Exception:
                raise RuntimeError("voxcpm 非法响应（非 JSON 文本帧）")
            et = ev.get("type")
            if et == "start":
                started = True
                first_deadline = _time.time() + 5
            elif et in ("done", "skip"):
                break
            elif et == "error":
                raise RuntimeError(f"voxcpm error 事件: {str(ev)[:120]}")
            # queued / candidate_selected / speaker_gate_result → 忽略
            if not pcm and _time.time() > first_deadline + 15:
                raise RuntimeError("voxcpm 超时无音频")
        else:
            raise RuntimeError("voxcpm 合成超时")
    finally:
        try:
            ws.close()
        except Exception:
            pass
    if not pcm:
        raise RuntimeError("voxcpm 无音频输出")
    # 48k PCM16LE mono → WAV
    buf = _io.BytesIO()
    with _wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(48000)
        w.writeframes(bytes(pcm))
    return buf.getvalue()


def _synth_one(text: str, voice: str, rate: str, iid: str = "",
               section_id: str = "", on_chunk=None) -> tuple[bytes, str]:
    """合成一段文本为音频字节 ``(data, ext)``。引擎按 voice 名分流，失败自动降级 say。

    （2026-11-09 收口：gen 位退役——段合法性裁决在 master 收货点，合成层无状态。）
    ``section_id``：豆包 TTS2.0 跨段会话 ID（同一轮回复共用，音色/韵律续合成）。
    ``on_chunk``：流式出口（仅豆包支持，B4）——见 _doubao_synth。
    """
    if (voice or "").startswith("doubao:"):
        # 豆包（火山）2.0（2026-11-01 接入）：doubao:<speaker_id>。失败降级本地链
        try:
            return _doubao_synth(text, voice[7:], rate, instance_id=iid,
                                 section_id=section_id, on_chunk=on_chunk), "wav"
        except Exception as exc:
            logger.warning("doubao synth failed: %s (%s) — fallback local", str(exc)[:120], text[:30])
            _notify_engine_fallback(iid, "doubao")
            if _ensure_kokoro_server():
                try:
                    return _kokoro_synth(text, DEFAULT_KOKORO_VOICE, rate), "wav"
                except Exception:
                    pass
            return _terminal_fallback(text)
    if (voice or "").startswith("say:"):
        # 最简档（2026-11-07 三档产品）：系统合成，0 下载零依赖。say:<macOS 声名>
        return _terminal_fallback(text, say_voice=voice[4:] or DEFAULT_SAY_VOICE)
    if (voice or "").startswith("vits:"):
        # 本地 vits 中文（2026-11-07 三档接入，115MB CPU 即时）：vits:<sid>（缺省 2）。
        # 失败走既有降级链（kokoro→say），与 qwen3: 同构。
        from .local_speech import get_local_vits
        vtts = get_local_vits()
        if not vtts.available():
            logger.warning("vits-tts 不可用（缺 sherpa-onnx 或模型）— fallback local")
            _notify_engine_fallback(iid, "vits")
        else:
            try:
                return vtts.synthesize(text, voice[5:] or "2"), "wav"
            except Exception as exc:
                logger.warning("vits synth failed: %s (%s) — fallback local", str(exc)[:120], text[:30])
                _notify_engine_fallback(iid, "vits")
        if _ensure_kokoro_server():
            try:
                return _kokoro_synth(text, DEFAULT_KOKORO_VOICE, rate), "wav"
            except Exception:
                pass
        return _terminal_fallback(text)
    if (voice or "").startswith("qwen3:"):
        # 本地 Qwen3-TTS（2026-11-07 接入，MLX 0.6B-8bit）：qwen3:<speaker>（缺省 vivian）。
        # 依赖/模型缺失或合成失败 → 走既有降级链（kokoro→say），与 vox: 同构。
        from .local_speech import get_local_tts
        tts = get_local_tts()
        if not tts.available():
            logger.warning("qwen3-tts 不可用（缺 mlx-audio 或模型）— fallback local")
            _notify_engine_fallback(iid, "qwen3")
        else:
            try:
                return tts.synthesize(text, voice[6:] or "vivian"), "wav"
            except Exception as exc:
                logger.warning("qwen3 synth failed: %s (%s) — fallback local", str(exc)[:120], text[:30])
                _notify_engine_fallback(iid, "qwen3")
        if _ensure_kokoro_server():
            try:
                return _kokoro_synth(text, DEFAULT_KOKORO_VOICE, rate), "wav"
            except Exception:
                pass
        return _terminal_fallback(text)
    if (voice or "").startswith("vox:"):
        if not _voxcpm_available():
            return _terminal_fallback(text)
        try:
            data = _voxcpm_synth(text, voice[4:])
            _note_voxcpm_result(True)
            return data, "wav"
        except Exception as exc:
            _note_voxcpm_result(False)
            logger.warning("voxcpm synth failed（内网不通/key 失效？）: %s — fallback say", str(exc)[:100])
            return _terminal_fallback(text)
    if _looks_like_kokoro_voice(voice):
        if _ensure_kokoro_server():
            try:
                return _kokoro_synth(text, voice, rate), "wav"
            except Exception as exc:
                logger.warning("kokoro synth failed: %s (%s)", exc, text[:30])
        return _terminal_fallback(text)
    if _looks_like_edge_voice(voice or ""):
        data = _edge_synth(text, voice or DEFAULT_EDGE_VOICE, rate)
        if data:
            return data, "mp3"
        if _is_mostly_cjk(text):
            return _terminal_fallback(text)
        raise RuntimeError("edge-tts synth failed (non-CJK, no fallback)")
    return _terminal_fallback(text, say_voice=voice or DEFAULT_SAY_VOICE)


def _say_synth(text: str, say_voice: str) -> bytes:
    """macOS say 合成为 WAV 字节（LEI16@24k，浏览器 decodeAudioData / afplay 通吃）。"""
    tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False, dir=tempfile.gettempdir())
    tmp.close()
    try:
        subprocess.run(
            ["/usr/bin/say", "-v", _resolve_say_voice(say_voice), "-o", tmp.name,
             "--data-format=LEI16@24000", text],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=120, check=True,
        )
        with open(tmp.name, "rb") as f:
            return f.read()
    finally:
        try:
            os.unlink(tmp.name)
        except Exception:
            pass


def _edge_synth(text: str, voice: str, rate: str) -> bytes | None:
    """edge-tts 云端合成为 mp3 字节。快速窗口 2 次重试扛瞬时抖动；失败返回 None。"""
    exe = _edge_tts_exe()
    if not exe:
        return None
    tmp = tempfile.NamedTemporaryFile(suffix=".mp3", delete=False, dir=tempfile.gettempdir())
    tmp.close()
    try:
        for backoff in (0, 1):
            if backoff:
                time.sleep(backoff)
            r = subprocess.run(
                [exe, "--voice", voice, "--rate", rate,
                 "--text", text, "--write-media", tmp.name],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20,
            )
            if r.returncode == 0 and os.path.getsize(tmp.name) > 0:
                with open(tmp.name, "rb") as f:
                    return f.read()
        return None
    finally:
        try:
            os.unlink(tmp.name)
        except Exception:
            pass


def _send_web_tts(audio_bytes: bytes, text: str, iid: str = "", seq: int = -1,
                  t0: float = 0.0, reply_ts: float = 0.0) -> bool:
    """合成产物交 master 裁决后推浏览器播放（唯一出声位=壳页面）。

    ``t0``=合成开始时刻（清空水位的裁决材料）：master 收货点比对
    ``t0 < drop_until`` → 清空前开始合成的旧段，丢弃；否则推页面。
    无页面会话/推送失败 → 直接丢弃返回 False（本地 afplay 兜底已退役：
    壳/云端场景页面都在场，页面断线时正确行为=静默只回文字）。

    ``iid`` 优先用 speak 时捕获的（合成线程无实例上下文，必须显式传）；
    空则退回当前线程 ContextVar。删除本函数用编译+grep 双验证
    （2026-10-28 批量清理误删 → 播放线程 NameError 崩死的事故教训）。
    """
    global _push_activity
    if not iid:
        try:
            from infrastructure.config import get_app_instance_id

            iid = get_app_instance_id() or ""
        except Exception:
            iid = ""
    if not iid:
        return False
    try:
        ok = playback_port().push_tts_audio(iid, audio_bytes, text, seq, t0, reply_ts)
        if ok:  # True：判定通过且已推页面
            if seq >= 0:
                seg_log = _web_segment_log.setdefault(iid, [])
                seg_log.append((seq, text))
                _web_last_push_at[iid] = time.time()
                del seg_log[:-40]  # 有界：只留最近的（恢复窗口只看最近一轮）
            _push_activity += 1
            logger.info("voice → web browser: %d chars (%dKB)", len(text), len(audio_bytes) // 1024)
            return True
        if ok is False:
            # 收货判定拒绝（关着/清空水位前旧段）——丢弃，无兜底
            return False
        # ok is None：本进程没有该实例的会话（worker 场景）→ 继续走跨进程投递
    except Exception:
        logger.debug("web tts push failed (in-process hub)", exc_info=True)
        # 进程内 hub 失败/无会话 → 继续走跨进程投递（worker 场景）

    # 004 进程拆分：ws 会话在 master 进程，worker 进程内 hub 必空 → 经 HTTP 推给
    # master 转发（回流缺口修复 2026-11-03，specs/mac-app-functions.md §6.3-1）。
    import os as _os
    if _os.getenv("L4_INSTANCE_ID") or _os.getenv("DIGITAL_LIFE_INSTANCE_ID"):
        try:
            import base64 as _b64
            import httpx as _httpx
            port = _os.getenv("API_SERVER_PORT") or "8642"
            r = _httpx.post(
                f"http://127.0.0.1:{port}/internal/voice/push_tts",
                json={
                    "instance": iid,
                    "text": text,
                    "seq": seq,
                    "t0": t0,
                    "reply_ts": reply_ts,
                    "audio_b64": _b64.b64encode(audio_bytes).decode("ascii"),
                },
                timeout=5.0,
            )
            if r.status_code == 200 and r.json().get("ok"):
                if seq >= 0:
                    seg_log = _web_segment_log.setdefault(iid, [])
                    seg_log.append((seq, text))
                    _web_last_push_at[iid] = time.time()
                    del seg_log[:-40]
                _push_activity += 1
                logger.info("voice → master → web browser (cross-process): %d chars", len(text))
                return True
        except Exception:
            logger.debug("cross-process tts push failed", exc_info=True)
    # 页面不可达：静默丢弃（唯一出声位=页面，无本地兜底——断线时正确行为
    # =只回文字）。文字链路不受影响。
    logger.info("voice dropped (no web session): %d chars", len(text))
    return False


def stop_playback(grace_seconds: float = 2.0, instance_id: str = "") -> bool:
    """统一清空动作（2026-11-09 播报体系收口）。返回页面侧是否有东西被打断。

    语义（zhp 模型）：停页面当前播 + 页面队列全清 + 设清空水位（清空前
    开始合成的在飞段在收货点丢弃；水位后入队的段=打断唤起的新回应，放行）
    + 清回声标记。三个语义钩子：收声闸由打断触发点（web_voice）先行设置；
    未播记账=页面账（本函数不重复捕获——本地队列/afplay 时代已退役）；
    界面截断标记随 stop_tts 页面事件。

    两个触发者：打断检测（不动扬声器开关）、右上角关闭（先置关再清空）。
    ``instance_id``：桶归属（web 会话/多实例必须传；热键/旧 VAD 落默认解析）。
    """
    iid = (instance_id or "").strip()
    try:
        from infrastructure.config import get_app_instance_id
        iid = iid or get_app_instance_id() or ""
    except Exception:
        pass

    # ① 清空水位：此后交回的合成产物（synth_begin 早于水位）在 master
    #    收货点丢弃。worker 无需实时知晓——判定单点在收货，观察迟到无害。
    _wm = 0.0
    try:
        _wm = playback_port().drop_tts_from(iid, time.time())
        if not isinstance(_wm, (int, float)):   # 测试替身/兼容壳层返回非数值时按无水位
            _wm = 0.0
    except Exception:
        pass

    # ⓪ 排队即撤（2026-12-05 zhp 模型实锤）：打断决定当下生效——还在
    #    _tts_queue 里没开合成的旧段当场丢弃。此前只设水位等合成回来再丢，
    #    而同 section 合成全程串行锁（会话级 section 防抽卡），打断后新回
    #    应段排在整个 stale 链尾：679 字旧回复 7 块 ×1.2s ≈8s，下一短句
    #    文字早出声迟到 8s 的主诉。按 reply_ts<水位过滤——打断到清队之间
    #    入队的新回应段放行；在飞段（≤3，已被线程取走）不可撤，收货点兜底。
    if _wm > 0 and iid:
        _drained = 0
        _kept: list[tuple] = []
        while True:
            try:
                _item = _tts_queue.get_nowait()
            except Exception:
                break
            if _item[4] == iid and _item[5] < _wm:
                _drained += 1
                continue
            _kept.append(_item)
        for _it in _kept:
            _tts_queue.put(_it)
        if _drained:
            logger.info(
                "tts queue drained on interrupt: dropped %d stale queued chunk(s) iid=%s",
                _drained, iid[:8],
            )

    # ② 停页面当前播 + 页面队列全清（stop_tts 必须无条件发，2026-10-28
    #    打断失灵主因：挂在本地判定分支里 → 浏览器永远收不到停播指令）。
    web_stopped = False
    try:
        web_stopped = playback_port().stop_web_tts(iid)
    except Exception:
        pass

    # ③ 清回声标记：真人打断后紧接着注入的转写句是真话，不能被残留标记
    #    当回声丢掉。按传入实例清（全局解析在 master=默认实例，跨实例停播
    #    清错桶=残留标记污染，2026-11-09 排查实证）。
    p = _tts_marker_path(iid)
    if p is not None:
        try:
            p.unlink(missing_ok=True)
        except Exception:
            pass
    if web_stopped:
        logger.info("TTS cleared (barge-in): web_stopped=True iid=%s", iid[:8])
    return web_stopped


def pending_breakpoint_snapshot(instance_id: str = "",
                                max_age_s: float = 60.0) -> dict | None:
    """打断断点的带 TTL 只读快照（2026-11-01 方案增补：投递给 agent 的边界标记）。

    返回 {remaining_text, segments, age_s}；无捕获或超龄（陈旧断点不该再
    影响模型判断）返回 None。**不消费**——消费分两个出口：假打断恢复的
    collect_recovery_texts（续播）或断点投递的 consume_breakpoint（随
    用户打断句的事件发走）。按实例取自家桶，别家的账看不见。
    """
    acct = _pending_recovery.get(instance_id) or {}
    if not acct:
        return None
    age = time.time() - _pending_recovery_at.get(instance_id, 0.0)
    if age > max_age_s:
        return None
    return {
        "remaining_text": "".join(t for _, t in sorted(acct.items())),
        "segments": len(acct),
        "age_s": round(age, 1),
    }


def consume_breakpoint(instance_id: str = "") -> dict | None:
    """取走断点（投递出口：随用户打断句的事件 payload 发给 agent 后调用）。
    只取本实例桶——B 实例的 flush 永远误带不了 A 实例的残局。"""
    snap = pending_breakpoint_snapshot(instance_id)
    _pending_recovery.pop(instance_id, None)
    _pending_recovery_at.pop(instance_id, None)
    return snap


def collect_recovery_texts(instance_id: str, after_seq: int | None) -> list[str]:
    """取走假打断续播文本（调用即消费，状态清零）。只取本实例桶。

    ``after_seq``：浏览器回报的"stop_tts 时正在播的段序号"——浏览器队列里
    排在它之后被丢弃的段（已下发未播）+ 停播时服务端未下发的段，按 seq
    序返回。``None`` = 无浏览器回报（本地 afplay 模式），从最近下发/正在播
    的段全部恢复。
    """
    seg_log = _web_segment_log.get(instance_id) or []
    merged: dict[int, str] = {}
    if after_seq is None:
        merged.update(seg_log)
    else:
        merged.update((s, t) for s, t in seg_log if s > after_seq)
    merged.update(_pending_recovery.get(instance_id) or {})
    _web_segment_log.pop(instance_id, None)
    _pending_recovery.pop(instance_id, None)
    return [merged[s] for s in sorted(merged) if (merged[s] or "").strip()]


def collect_web_remaining(instance_id: str, after_seq: int | None) -> dict | None:
    """web 会话打断剩余段的**只读**快照（打断注入用，2026-11-07 zhp 实证缺口）。

    断点捕获（stop_playback）只看本地队列——web 会话的段在浏览器队列里，
    服务端唯一事实=_web_segment_log + 浏览器回报的停播位置
    （tts_interrupted_at_seq → session._interrupted_at_seq）。此前的注入
    路径（consume_breakpoint）从不读它们 → 打断的剩余段从不进事件注入。

    ``after_seq``：stop_tts 时正在播的段序号——它本体算"只听到一半"，注入
    口径含它（>=；与续播口径 > 不同：续播重推整段会重叠，注入只是告知）。
    时效闸 120s：过期内容注入只会污染下一轮回应。不消费 _web_segment_log
    （所有权在续播路径 collect_recovery_texts）。按实例取自家桶。
    """
    seg_log = _web_segment_log.get(instance_id) or []
    at = _web_last_push_at.get(instance_id, 0.0)
    if time.time() - at > 120 or not seg_log:
        return None
    if after_seq is None:
        merged = dict(seg_log)
    else:
        merged = {s: t for s, t in seg_log if s >= after_seq}
    text = "".join(t for _, t in sorted(merged.items()) if (t or "").strip())
    if not text:
        return None
    return {"remaining_text": text, "segments": len(merged),
            "age_s": round(time.time() - at, 1)}


def _register_playback(proc) -> None:
    """（退役占位）本地 afplay 播放进程登记已随本地播放路径退役。"""


# ── 回声闸门标记（2026-10-28 网页语音会话）──────────────────────────────────
# 播放期间写 var/run/voice/tts_active_<iid>；master 的 web_voice 会话在注入
# 转写句前查此标记，丢弃"扬声器→麦克风"回声转写出的假句子（详见
# web_voice.is_tts_active）。进程崩溃不清除时靠 mtime 新鲜窗口兜底。

def _tts_marker_path(instance_id: str | None = None) -> Path | None:
    """回声标记路径。``instance_id`` 显式传入优先——master 进程的全局解析
    是默认实例，为默认人设停播时写进别的实例的桶=跨进程纪元断链（2026-11-09
    打断排查实锤：tts_stop 标记落 A 实例而 B 实例缺失）。"""
    try:
        from infrastructure.config import get_app_instance_id, get_project_root
        iid = instance_id or get_app_instance_id()
        if not iid:
            return None
        return get_project_root() / "var" / "run" / "voice" / f"tts_active_{iid}"
    except Exception:
        return None


def _write_tts_marker() -> None:
    p = _tts_marker_path()
    if p is None:
        return
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.touch()
    except Exception:
        pass


def is_tts_enabled(instance_id: str | None = None) -> bool:
    """检查 TTS 是否启用。

    优先读实例 app.yaml 的 perception.tts_enabled；**键缺失=开**（2026-12-01
    zhp 拍板：产品缺省有声，与右上角开关 GET/配置中心「默认开」同一口径——
    此前缺省=关 曾造成 UI 显示开、运行时哑巴的两口径打架，小力实锤）。
    无实例配置文件时 fallback 到环境变量（部署级强制关，如无音频环境）。
    路径走 get_instance_config_path（2026-11-16 外部业务语音：服务实例
    service_id 二跳到 def 层共享配置，硬拼 apps/{sid} 服务读不到）。
    """
    if instance_id:
        try:
            import yaml

            from infrastructure.config import get_instance_config_path

            cfg_path = get_instance_config_path(instance_id)
            if cfg_path and Path(cfg_path).exists():
                cfg = yaml.safe_load(Path(cfg_path).read_text(encoding="utf-8")) or {}
                perc = cfg.get("perception") or {}
                return bool(perc.get("tts_enabled", True))
        except Exception:
            pass
    return DEFAULT_ENABLED


def get_tts_voice(instance_id: str | None = None) -> str:
    """读取配置的 TTS 语音（决定引擎：macOS 声名 → say，edge-tts 名 → 云端）。

    解析序（2026-11-11 zhp 拍板）：实例 app.yaml perception.tts_voice
    （按 agent 覆盖位，当前无 UI 写入面）→ 系统 config/local.yaml
    perception.tts_voice（设置语音 tab 写入点=日常配置的家）。音色是
    「可能是需要按 agent 配」的唯一语音项，其余 ASR/TTS 凭据已系统级
    唯一归属。
    **全链空=返回空串**（2026-12-01 zhp 拍板「音色配置为空不能发」）：
    不再引擎兜底默认声——没选过音色的实例保持无声，而不是莫名用
    Reed/豆包默认音色开口。speak() 对空音色按「只发文字」处理。
    """
    return _normalize_tts_voice(
        _get_perc_field(instance_id, "tts_voice")
        or _system_tts_voice()
        or ""
    )


def _normalize_tts_voice(voice: str) -> str:
    """裸豆包音色 ID 补引擎前缀（2026-12-06 实弹「换音色不生效」）。

    合成路由只认 doubao:/say:/vits: 前缀（_synthesize_engine 分发）；
    设置页音色库写入的是裸 ID（实锤：zh_female_qingchezizi_uranus_bigtts
    落盘 local.yaml perception.tts_voice 无前缀）→ 不匹配任何引擎 →
    落回旧链=换了没生效。读取口统一归一，写侧漏前缀也能响对音色。"""
    v = (voice or "").strip()
    if not v or ":" in v:
        return v
    if v.startswith(("zh_female", "zh_male", "BV", "female", "male")) or "_bigtts" in v:
        return f"doubao:{v}"
    return v


def _system_tts_voice() -> str:
    """系统层音色（设置语音 tab「TTS 音色」写入 config/local.yaml）。"""
    try:
        import yaml

        from infrastructure.config import get_system_config_path

        sp = get_system_config_path()
        if sp.exists():
            sys_perc = (yaml.safe_load(sp.read_text(encoding="utf-8")) or {}).get("perception") or {}
            return str((sys_perc or {}).get("tts_voice") or "").strip()
    except Exception:
        logger.debug("system tts_voice read failed", exc_info=True)
    return ""


def get_tts_rate(instance_id: str | None = None) -> str:
    """读取配置的 TTS 语速（"+10%" 形式；仅 edge-tts 生效，say 忽略）。"""
    return _get_perc_field(instance_id, "tts_rate") or "+0%"


def _get_perc_field(instance_id: str | None, key: str) -> str:
    if instance_id:
        try:
            import yaml

            from infrastructure.config import get_instance_config_path

            # 二跳解析（2026-11-16）：服务实例 service_id → def 层 app.yaml
            cfg_path = get_instance_config_path(instance_id)
            if cfg_path and Path(cfg_path).exists():
                cfg = yaml.safe_load(Path(cfg_path).read_text(encoding="utf-8")) or {}
                perc = cfg.get("perception") or {}
                val = str(perc.get(key) or "").strip()
                if val:
                    return val
        except Exception:
            pass
    return ""



def _terminal_fallback_synth(text: str) -> bytes | None:
    """降级链终点（2026-11-16 Linux 化）：mac=/usr/bin/say；Linux 无 say，
    终点=kokoro 本地合成（服务端常驻档）。都不可用返回 None——调用方抛错
    让该段失败可观测（宁可有日志也不能静默无声）。"""
    if sys.platform == "darwin":
        try:
            return _say_synth(text, DEFAULT_SAY_VOICE)
        except Exception as exc:
            logger.warning("terminal say fallback failed: %s", str(exc)[:120])
            return None
    if _ensure_kokoro_server():
        try:
            return _kokoro_synth(text, DEFAULT_KOKORO_VOICE, "+0%")
        except Exception as exc:
            logger.warning("terminal kokoro fallback failed: %s", str(exc)[:120])
    return None


def _terminal_fallback(text: str, say_voice: str = "") -> tuple[bytes, str]:
    """所有降级链的统一终点：mac 用 say（保留指定声名），Linux 落 kokoro。
    替换此前 8 处直落 `_say_synth` 的写法（Linux 上 say 不存在=无声段）。"""
    if sys.platform == "darwin":
        return _say_synth(text, say_voice or DEFAULT_SAY_VOICE), "wav"
    _fb = _terminal_fallback_synth(text)
    if not _fb:
        raise RuntimeError("tts 终点兜底不可用（say 缺失且 kokoro 未起）")
    return _fb, "wav"
