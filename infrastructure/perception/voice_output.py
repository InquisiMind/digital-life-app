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
from infrastructure.perception.voice.speech_text import skip_symbols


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
    # 斜体 *text* / _text_ → text（注意不误伤 * 列表标记）。开头的 * 不能贴着字或
    # 数字、内侧不能贴空格——否则 2*3*4、2 * 3 * 4 这类乘式会被当成一对斜体吃掉
    # （2026-12-24 符号对照实测：2 * 3 * 4 被念成「二三四」）。
    text = re.sub(r"(?<!^)(?<![\w*])\*(?!\s)([^*\n]+?)(?<!\s)\*(?!\*)", r"\1", text)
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
    """清理文本供 TTS 朗读：去 @ 标签、剥 markdown 格式、跳过念出来不好听的符号、合并空白。

    markdown 格式符号（星号、竖线、井号等）被 TTS 读出来会非常奇怪，
    必须在送入合成引擎前剥掉，只保留纯文本内容。引擎念得难听的其他符号
    （箭头、贴着字的下划线、英文路径里的斜杠、网址…）在 skip_symbols 里跳过；
    念得好的原样留，口径见 voice/speech_text.py 模块头。
    """
    # 去 @ 标签
    text = re.sub(r"<at[^>]*>.*?</at>", "", text)
    text = re.sub(r"<at[^>]*/>", "", text)
    # 剥 markdown 格式
    text = _strip_markdown(text)
    # 跳过引擎念得难听的符号
    text = skip_symbols(text)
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


def _speak_via_master(text: str, voice: str, rate: str, iid: str,
                      _timing: "dict | None" = None) -> bool:
    """worker → master 提交一段待说文本。返回 master 是否受理（已入队合成）。

    reply_ts 带 worker 侧 armed 值过河：agent 在 worker 进程里
    mark_agent_reply_start，回复归属锚不能换进程重取。提交失败不本地兜底
    （单一写者：同引擎两进程同时合成会互抢豆包 section 服务端会话=音色抽卡
    复发）——本轮按未受理处理，调用方按 sent:false 语义自行决定重试。
    timing_v2：_timing=本进程首句锚时记 C（提交开始）并随 POST 过河
    （A/B/C + verdict_ms 交 master 续记 D..K）；None（后续句/开关关）不带货。
    """
    try:
        import httpx as _httpx

        port = os.getenv("API_SERVER_PORT") or "8642"
        payload = {"instance": iid, "text": text, "voice": voice, "rate": rate,
                   "reply_ts": _cur_reply_ts}
        if _timing is not None:
            _timing["t"]["C"] = _timing_stamp()
            payload["timing_v2"] = _timing
        r = _httpx.post(
            f"http://127.0.0.1:{port}/internal/voice/speak",
            json=payload,
            timeout=8.0,
        )
        return bool(r.status_code == 200 and r.json().get("ok"))
    except Exception:
        logger.debug("speak submit to master failed", exc_info=True)
        return False


def _send_verdict_pending() -> bool:
    """这一句出声要不要先问发送裁决：当前线程是不是实例的一次唤醒。

    send_message 的参数在这里逐句流出、逐句提交合成，出声因此排在发送裁决
    前面。不问唤醒来自哪个平台——被飞书消息叫醒、小满却用嘴回（2026-12-12
    10:42 实有）同样是先出声后裁决。判据=唤醒上下文（调度器每次唤醒都设
    wake reason；master 不跑唤醒，恒为空）。所以 master 侧的两类出声都不在其
    内：提示语（声纹录制等）和跨进程提交的执行端（同一次出声在提交方已经
    问过）。"""
    try:
        from domain.lifecycle.runtime_context import get_current_wake_reason

        return bool((get_current_wake_reason() or "").strip())
    except Exception:
        return False


def _send_verdict_mode() -> str:
    """出声前裁决的档位：env 覆盖，非法值回落缺省档（缺省=影子，见 settings）。"""
    from infrastructure.perception.voice import settings as _vset

    v = (os.getenv("ASR_SEND_VERDICT_BEFORE_SPEECH")
         or _vset.SEND_VERDICT_BEFORE_SPEECH).strip().lower()
    return v if v in _vset.SEND_VERDICT_BEFORE_SPEECH_MODES else _vset.SEND_VERDICT_BEFORE_SPEECH


def _send_verdict_withholds(clean: str) -> bool:
    """出声前的发送裁决预判：True=这一句先不念（影子档只留痕、照念）。

    只扣执行时真会拦的：预判结果里 enforced=False 的是影子档的关卡（执行时
    只留痕），这里也只能留痕——出声口比执行时裁决先扣，会出「没念出声、却
    照常发出去」的错位。两道档位因此可以各转各的，先后都安全。
    裁决自己出错按放行（关卡故障不拦发送，与 check_before_send 同口径）——
    出声出口绝不能因为裁决坏了就把小满变哑。"""
    mode = _send_verdict_mode()
    if mode == "off" or not _send_verdict_pending():
        return False
    started = time.monotonic()
    try:
        from domain.lifecycle.communication import send_block_reason

        why = send_block_reason()
    except Exception:
        logger.debug("pre-speech send verdict failed (fail-open)", exc_info=True)
        return False
    # 耗时进留痕：每一句出声前都要问一次，这笔账要在影子期量出来
    cost = int((time.monotonic() - started) * 1000)
    if not why:
        if mode == "shadow":
            # 影子期要能分清「没问」和「问了、判放行」：放行也留一行（转正后不记）
            logger.info("[shadow] pre-speech send verdict clear: %d chars (%dms)",
                        len(clean), cost)
        return False
    withheld = mode == "on" and bool(why.get("enforced", True))
    logger.info(
        "%svoice %s before send verdict (%s): %d chars (%dms)",
        "" if withheld else "[shadow] ",
        "withheld" if withheld else "would be withheld",
        why.get("gate"), len(clean), cost,
    )
    return withheld


# ── timing_v2 首响打点（第一批只计时不改行为；DL_TTS_TIMING_V2 缺省关）─────────
# 量「首句文本就绪 → 第一声 PCM 出门」整条链的 11 个点，每个回复只记首句首片一次：
#   A 首句文本就绪 → B 出声前裁决通过(verdict_ms 单列) → C worker 提交开始 →
#   D master 收到 → E 合成队列入队 → F synth begin → G section 锁取得 →
#   H 实际云端请求发出 → I 首个可用 PCM 回调 → J 首片入 outbox → K outbox 实际发送。
# 锚（对齐键 turn_id+reply_id+seq+first_chunk）：
#   worker 侧按 reply_ts 变化认「新回复的首句」，A/B/C 记在锚上随 POST 过河
#   （payload timing_v2 字段）；master 端点记 D 后经 speak(timing_seed=…) 接住，
#   seq 分配即把锚挂到 seq（重型引擎不经 master，A/B/E..K 全在本进程账）。
# 口径：进程内分段用 monotonic 差；跨进程（C→D）只保留原始戳不出相减结论；
#   锚过期/缺失=该点 invalid，负差值原样上报不钳 0，绝不沿用上一轮的锚。
# K 点收账打一行 `timing_v2 …`；K 不发生（裁决拦/合成失败/判定拒绝）就不打行。
_TIMING_TTL_S = 120.0
_timing_mx = threading.Lock()
_timing_cur_reply_ts: float = -1.0        # 上次认作「新回复首句」的 reply_ts（同值=同回复后续句）
_timing_anchors: "dict[int, dict]" = {}   # seq → 锚（F..K 挂账；K 收账即摘）


def _timing_v2_enabled() -> bool:
    return os.getenv("DL_TTS_TIMING_V2", "0") not in ("", "0")


def _timing_stamp() -> "dict[str, float]":
    return {"mono": time.monotonic(), "wall": time.time()}


def _timing_new_reply_anchor(reply_ts: float) -> "dict | None":
    """worker：这句是不是新回复的第一句。是→造锚并记 A；同回复后续句→None。

    未 armed（reply_ts<=0）的独立段（提示语/恢复播报）不进首响账；同回复的
    迟到句也不补账——首片账只记一次，绝不沿用上一轮的锚。"""
    global _timing_cur_reply_ts
    if not _timing_v2_enabled() or reply_ts <= 0:
        return None
    with _timing_mx:
        if reply_ts == _timing_cur_reply_ts:
            return None
        _timing_cur_reply_ts = reply_ts
        try:
            from domain.lifecycle.runtime_context import get_current_wake_id

            turn_id = get_current_wake_id() or ""
        except Exception:
            turn_id = ""
        return {"turn_id": turn_id, "reply_id": int(reply_ts * 1000),
                "t": {"A": _timing_stamp()}, "verdict_ms": None,
                "born_wall": time.time()}


def _timing_register_seq(seq: int, anchor: "dict | None") -> None:
    """seq 分配后把锚挂到 seq（master 收到的过河锚 / 重型引擎本进程锚共用此口）。

    顺带清过期锚：没走到 K 的链整条作废——宁可缺账不串账。"""
    if anchor is None or not _timing_v2_enabled():
        return
    with _timing_mx:
        now = time.time()
        for s in [s for s, a in _timing_anchors.items()
                  if now - a["born_wall"] > _TIMING_TTL_S]:
            _timing_anchors.pop(s, None)
        _timing_anchors[seq] = anchor


def _timing_mark(seq: int, point: str, *, once: bool = False) -> None:
    """在 seq 的锚上记一个点。锚缺失/过期→跳过（收尾行里该点=invalid）。"""
    if not _timing_v2_enabled():
        return
    with _timing_mx:
        a = _timing_anchors.get(seq)
        if a is None or (once and point in a["t"]):
            return
        if time.time() - a["born_wall"] > _TIMING_TTL_S:
            a["expired"] = True   # 锚过期：不再收点，链断了就如实缺账
            return
        a["t"][point] = _timing_stamp()


def _timing_finish(seq: int) -> None:
    """K 点收账：一行 timing_v2（各点 wall 原始戳 + 进程内可算的分段毫秒）。

    分段只算同进程相邻对（A→B→C 在 worker、D→…→K 在 master）；C→D 跨进程
    只留原始戳。负差值原样上报并缀 ! 绝不钳 0；缺失/过期点进 invalid=。"""
    with _timing_mx:
        a = _timing_anchors.pop(seq, None)
    if a is None:
        return
    t = a["t"]
    pts = ("A", "B", "C", "D", "E", "F", "G", "H", "I", "J", "K")
    invalid = [p for p in pts if p not in t]
    if a.get("expired"):
        invalid.append("ttl")
    kv = [f"turn_id={a['turn_id'] or '-'}", f"reply_id={a['reply_id']}",
          f"seq={seq}", "first_chunk=1"]
    kv += [f"{p}={t[p]['wall']:.3f}" for p in pts if p in t]
    for key, lo, hi in (("ab_ms", "A", "B"), ("bc_ms", "B", "C"),
                        ("de_ms", "D", "E"), ("ef_ms", "E", "F"),
                        ("fg_ms", "F", "G"), ("gh_ms", "G", "H"),
                        ("hi_ms", "H", "I"), ("ij_ms", "I", "J"),
                        ("jk_ms", "J", "K")):
        if lo in t and hi in t:
            d = int(round((t[hi]["mono"] - t[lo]["mono"]) * 1000))
            kv.append(f"{key}={d}" + ("!" if d < 0 else ""))
    if a.get("verdict_ms") is not None:
        kv.append(f"verdict_ms={a['verdict_ms']}")
    if invalid:
        kv.append("invalid=" + ",".join(invalid))
    logger.info("timing_v2 %s", " ".join(kv))


def timing_v2_master_recv(payload: dict) -> "dict | None":
    """master 端点用：取 POST 里 worker 过河锚、记 D 点，返回 speak(timing_seed=…)
    用的锚。开关关 / payload 无锚 / 字段残缺 → None（端点行为零变化）。

    过河锚在此重建（字段逐项校验），D 记在本进程——C→D 跨进程只有各点原始戳
    可对，不做相减结论（见 timing_v2 节头口径）。"""
    if not _timing_v2_enabled() or not isinstance(payload, dict):
        return None
    raw = payload.get("timing_v2")
    if not isinstance(raw, dict):
        return None
    a: "dict" = {"turn_id": str(raw.get("turn_id") or ""),
                 "reply_id": 0, "t": {}, "verdict_ms": None,
                 "born_wall": time.time()}
    try:
        a["reply_id"] = int(raw.get("reply_id") or 0)
    except (TypeError, ValueError):
        return None
    for p in ("A", "B", "C"):
        v = (raw.get("t") or {}).get(p)
        if (isinstance(v, dict) and isinstance(v.get("mono"), (int, float))
                and isinstance(v.get("wall"), (int, float))):
            a["t"][p] = {"mono": float(v["mono"]), "wall": float(v["wall"])}
    vm = raw.get("verdict_ms")
    if isinstance(vm, (int, float)):
        a["verdict_ms"] = int(vm)
    a["t"]["D"] = _timing_stamp()
    return a


def speak(text: str, *, voice: str = "", rate: str = "+0%", instance_id: str = "",
          reply_ts: float = 0.0, local_master: bool = False,
          timing_seed: "dict | None" = None) -> bool:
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
        timing_seed: timing_v2（只计时）master 端点传入的 worker 过河锚
            （timing_v2_master_recv 产物，A/B/C/D 已记）；缺省 None=本进程自管锚
            （新回复首句才造）或不开账（开关关）。
    """
    clean = _clean_text_for_tts(text)
    if not clean:
        return False
    # timing_v2（只计时）：A=首句文本就绪。reply_ts 提前解析——锚要在裁决/提交
    # 前挂上。过河锚（master 端点路）直接接手不再补 A/B；本进程路自造锚
    # （只有新回复首句才造，后续句 None=不进账）。
    reply_ts = reply_ts or _cur_reply_ts
    _self_anchor = timing_seed is None
    _tanchor = timing_seed if not _self_anchor else _timing_new_reply_anchor(reply_ts)
    _vt0 = time.monotonic() if _self_anchor else 0.0
    # 发送裁决先于出声（2026-12-12 zhp：发送失败的那句话被念出来了）。语音
    # 回复是逐句提前提交合成的——第一句出声早于 send_message 真正执行，也早于
    # 发送关卡。这里让同一套关卡的只读预判跑在每一句出声前面：此刻会被拦的
    # 一句都不提交，整条留给工具执行时裁决（被拦=无声，模型拿到的就是拦截
    # 回执，页面上的草稿气泡也一并收掉——见 communication._withhold）。缺省是
    # 影子档：只留痕、照念（档位见 voice/settings）。
    if _send_verdict_withholds(clean):
        return False
    if _tanchor is not None and _self_anchor:
        _tanchor["verdict_ms"] = int((time.monotonic() - _vt0) * 1000)
        _tanchor["t"]["B"] = _timing_stamp()   # B=裁决通过（被拦的句子链到此为止，不打行）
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
        if _speak_via_master(clean, voice, rate, iid, _timing=_tanchor):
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
    _timing_register_seq(base, _tanchor)   # timing_v2：锚挂首段 seq（只记首句首片）
    _outbox_assign(list(range(base, base + len(parts))))   # 分配即登记在飞（发送端保序）
    for i, part in enumerate(parts):
        if i == 0:
            _timing_mark(base, "E")   # timing_v2：合成队列入队（首段）
        _tts_queue.put((base + i, part, voice, rate, iid, reply_ts, section))
    _tts_dequeue_ready.set()   # 入队即唤醒合成线程（它们不持取段锁等队列，见取段权注释）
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
# 取段权（2026-12-12 在飞自检）：一个 seq「活着」= 还在排队 / 正在合成 / 有音频
# 待发。出队与登记「正在合成」必须在同一把锁里做完（_next_segment），发送线程
# 的在飞自检（_inflight_forgotten）才判得准。所以合成线程等活儿时**不持**这把
# 锁——持锁等队列会让在飞自检（以及下一个取段的线程）排在它后面干等；等在
# _tts_dequeue_ready 上（入队即置位，轮询兜底），取段那一刻才拿锁。
# 丢弃排队段的另一方（stop_playback 清队）取段也要经这把锁。
_tts_dequeue_lock = threading.Lock()
_tts_dequeue_ready = threading.Event()
_synth_active: set[int] = set()   # 已出队、还没走到终态的 seq（合成线程写，在飞自检读）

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
    取段只走 _next_segment（在飞自检依赖「出队与登记正在合成不可分割」）。

    合成开始时刻 t0 随段上交——master 清空水位（drop_until）的裁决材料：
    t0 早于水位的段=清空前开始合成的旧段，收货点丢弃；晚于水位的段=清空
    后的新回应（往往正是被打断唤醒后的回答），必须放行（15:10 误杀根因）。
    """
    while True:
        item = _next_segment()
        try:
            _synthesize_item(item)
        finally:
            with _send_outbox_lock:
                _synth_active.discard(item[0])


def _next_segment() -> tuple:
    """合成线程唯一的取段口：出队与登记「正在合成」在同一把锁里做完（见取段权注释）。

    等活儿时不持取段锁——等在事件上，入队即醒（与旧版阻塞 get 同样的即时性）。
    """
    while True:
        _tts_dequeue_ready.wait(timeout=0.3)   # 轮询兜底：事件可能被先到的线程清掉
        with _tts_dequeue_lock:
            _tts_dequeue_ready.clear()
            try:
                item = _tts_queue.get_nowait()
            except queue.Empty:
                continue
            with _send_outbox_lock:
                _synth_active.add(item[0])
        return item


def _synthesize_item(item: tuple) -> None:
    """合成一段并投 outbox。三种结局必有其一：分片流出（补结束片）/ 整段音频 /
    失败经 _outbox_skip 宣告。调用方（合成线程）在 finally 里摘「正在合成」。"""
    seq, text, voice, rate, iid, reply_ts, section = item
    t0 = time.time()
    # voice/rate/section 入日志（23:09 同句内音调漂移排查）：段间声音
    # 参数不一致=抽卡断链直接判案——section 没续上/voice 解析分叉一眼可见
    logger.info(
        "TTS synth begin: seq=%d %r iid=%s voice=%r rate=%r section=%s",
        seq, text[:20], iid[:8], voice, rate, (section or "")[:8],
    )
    _timing_mark(seq, "F")   # timing_v2：synth begin（现日志所在处）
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
            if first:
                _timing_mark(_seq, "I")   # timing_v2：首个可用 PCM 回调（空包/连接确认到不了这）
            _outbox_put_chunk(_seq, pcm, first=first, text=_text,
                              iid=_iid, t0=_t0, reply_ts=_rt)

        with _sec_lock:
            _timing_mark(seq, "G")   # timing_v2：section 锁取得
            if _tts_stream_enabled() and (voice or "").startswith("doubao:"):
                # B4 流式下发：云端首帧 ~0.4s 即入发送队列，攒整段的 1~3s 拆掉
                data, _ext = _synth_one(text, voice, rate, iid, section_id=section,
                                        on_chunk=_on_chunk, timing_seq=seq)
            else:
                data, _ext = _synth_one(text, voice, rate, iid, section_id=section,
                                        timing_seq=seq)  # ext 仅本地播放时代产物，页面路径不用
    except Exception as exc:
        logger.warning("TTS synth failed: %s (%s)", exc, text[:30])
        _report_alert("tts_failed", f"语音合成失败：{exc}", iid or "")
        if streamed["any"]:
            # 已经流出分片：补失败结束片，让壳把半截段收尾（槽位不悬挂）
            _outbox_put_end(seq, False, text, iid, t0, reply_ts)
        else:
            _outbox_skip(seq)   # 该段不存在也要占位推进发送序，勿让发送线程死等
        return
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
# 铁律（2026-12-12 一次打断后永久哑的事故）：**登记过在飞的 seq 必须走到
# 终态**——整段 / 流式结束片 / _outbox_skip 的「无音频」占位，三者必有其一。
# 任何「这个段不出声了」的处置（合成失败、打断时把排队里没开合成的段丢掉…）
# 都要回到 _outbox_skip 宣告；直接把段从队列里拿走而不宣告，那个 seq 就永远
# 留在在飞里，发送线程判「有更小的段还没好」而死等，后面所有段全堵。
# 铁律的第二道防线=发送线程的在飞自检（_inflight_forgotten）：等的那一段要是
# 既不在排队、也不在合成、又没有音频待发，就是被忘了——越过并告警。纪律靠
# 人记，这一层保证下次谁再漏宣告，后果是一行告警而不是又一次永久哑。
# B4 流式下发：同一段的分片排进本 seq 的 FIFO（首片携带段元数据，过收货
# 裁决一次裁定整段；结束片=宣告本段在飞完成）。裁决三种走向：通过=逐片
# 直发（云端首帧 ~0.4s 即到，攒整段的 1~3s 是自己攒出来的）；扣住=攒满
# 整段按旧扣住路走（扣住语义不变：整段进 hold 队、停嘴 2s 补播）；拒绝=
# 剩余分片丢弃。线上同一时刻只有最小 seq 在发，分片永不跨段交错。
_send_outbox: "dict[int, deque]" = {}          # seq → 分片 FIFO（见上方模型注释）
_SEND_SKIP = object()                  # 无音频占位的首元素：(_SEND_SKIP, 原因)，发送线程见之即越过
_SKIP_SYNTH_FAILED = "合成失败"
_SKIP_REVOKED = "打断时排队即撤"
_SKIP_FORGOTTEN = "在飞自检：不在排队/合成/待发"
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
    if first:
        _timing_mark(seq, "J")   # timing_v2：首片入 outbox（锁外记账，不动 outbox 铁律）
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


def _outbox_skip(seq: int, reason: str = _SKIP_SYNTH_FAILED) -> None:
    """宣告一个已分配的 seq 永不会有音频（合成失败 / 打断时排队即撤）。

    这是「无音频」唯一的终态出口：占位推进发送序 + 摘除在飞（见 outbox 模型
    的铁律）。2026-12-12 实证：打断时的排队即撤只把段从 _tts_queue 丢掉、
    没宣告，那个 seq 永远留在在飞里——13:37:29 一次打断丢了 2 段，之后合成
    的 80 多段一段都没推出去，直到重启。"""
    with _send_outbox_lock:
        _send_outbox[seq] = deque([(_SEND_SKIP, reason)])
        _send_inflight.discard(seq)
    _send_outbox_ready.set()


def _drain_outbox() -> None:
    """单轮冲发送缓冲：只发"没有更小 seq 在飞"的最小段（严格保序）。

    cand > 在飞最小 → 有更早的段还没收完（整段未合成完 / 流式未到结束片），
    等它（回 wait）；cand ≤ 在飞最小（在飞的都比它大）或在飞空 → 该段就是
    顺序上的下一段，发。同一 seq 的分片 FIFO 一次冲完才轮到下一段——线上
    分片永不跨段交错。所有跳过路径留日志（zhp：丢弃无日志=断案无门）。

    在飞自检（2026-12-12）：等的那一段要是「被忘了」（见 _inflight_forgotten）
    就越过并告警——不让一条漏宣告的丢弃路径把后面的段全堵死。
    """
    while True:
        with _send_outbox_lock:
            if not _send_outbox:
                return
            cand = min(_send_outbox)
            infl_min = min(_send_inflight) if _send_inflight else None
            if infl_min is not None and cand > infl_min:
                waiting = infl_min
            else:
                waiting = None
                q = _send_outbox[cand]
                item = q.popleft()
                if not q:
                    _send_outbox.pop(cand, None)
        if waiting is not None:
            # 有更小 seq 还在飞：它活着（排队中/合成中/有音频待发）就等它
            if _inflight_selfcheck_enabled() and _inflight_forgotten(waiting):
                logger.warning(
                    "TTS 在飞自检：seq=%d 不在排队、不在合成、也没有音频待发——"
                    "按无音频越过（在飞铁律被破坏：有丢弃路径没宣告）", waiting)
                _report_alert(
                    "tts_inflight_leak",
                    f"语音播排在飞序号 seq={waiting} 被遗忘，已自动越过"
                    "（有丢弃路径没经 _outbox_skip 宣告）", "")
                _outbox_skip(waiting, _SKIP_FORGOTTEN)
                continue
            return
        _send_one_item(cand, item)


def _inflight_selfcheck_enabled() -> bool:
    """在飞自检开关（env ``DL_TTS_INFLIGHT_SELFCHECK``，缺省开）。关=发送线程
    回到「死等更小 seq」的旧行为（回退用）。"""
    return os.getenv("DL_TTS_INFLIGHT_SELFCHECK", "1") != "0"


def _inflight_forgotten(seq: int) -> bool:
    """在飞自检：这个在飞 seq 是不是被忘了——不在排队、不在合成、也没有音频待发。

    活着的三个位置任占其一就不动它。锁序=先取段锁、后 outbox 锁（与合成线程
    取段、打断清队同一顺序）；两把锁的持有者都只做微秒级的事，所以这里等不到。
    自检自己出错一律当「活着」（宁可多等一轮，不因为自检误越过一段真音频）。
    """
    try:
        with _tts_dequeue_lock, _send_outbox_lock:
            if seq not in _send_inflight or seq in _synth_active or seq in _send_outbox:
                return False
            with _tts_queue.mutex:
                return all(it[0] != seq for it in _tts_queue.queue)
    except Exception:
        logger.debug("inflight selfcheck failed (treated as alive)", exc_info=True)
        return False


def _send_one_item(seq: int, item) -> None:
    """发送一项：无音频占位越过；整段（旧元组）直发；分片按段状态机走（见 outbox 模型注释）。"""
    global _push_activity
    if isinstance(item, tuple) and len(item) == 2 and item[0] is _SEND_SKIP:
        logger.info("TTS send skip: seq=%d（%s，越过）", seq, item[1])
        return
    if not (isinstance(item, tuple) and isinstance(item[0], str)):
        # 整段模式：合成完的一次性 WAV（整段项=该 seq 的终结项，发完即摘在飞；
        # 旧版在 _outbox_put 时摘，B4 入队/发送分离后归位到发送完成处）
        data, text, iid, t0, reply_ts = item
        try:
            _send_web_tts(data, text, iid, seq, t0, reply_ts)
            _timing_mark(seq, "K", once=True)   # timing_v2：outbox 实际发送（整段路）
            _timing_finish(seq)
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
                _timing_mark(seq, "K", once=True)   # timing_v2：首片实际出门（扣住/拒绝不走这）
                _timing_finish(seq)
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
                if sent_ok:
                    _timing_mark(seq, "K", once=True)   # timing_v2：扣住段延到收尾才实际出门
                    _timing_finish(seq)
            elif state == "nosession":
                # worker 拓扑收尾：攒成的整段 WAV 走 _send_web_tts（跨进程投递，
                # master 侧全量裁决；合成中断=无音频，与旧整段失败占位同语义）
                if ok:
                    sent_ok = bool(_send_web_tts(
                        _pcm24_to_wav(b"".join(held or [])), text, iid, seq, t0, reply_ts))
                    if sent_ok:
                        _timing_mark(seq, "K", once=True)   # timing_v2：worker 拓扑跨进程实际出门
                        _timing_finish(seq)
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
    """发送线程：事件驱动的唯一交付出口（合成完 set 唤醒，0.5s 轮询兜底）。

    循环体兜底（2026-12-12）：这是唯一的交付出口，它一死就是永久哑、连在飞自检
    也没了——冲发送缓冲时出任何错都记日志、下一轮继续，线程不死。冲到一半丢的
    那一项如果让某个 seq 回不到终态，在飞自检会把它越过。"""
    while True:
        _send_outbox_ready.wait(timeout=0.5)
        _send_outbox_ready.clear()
        try:
            _drain_outbox()
        except Exception:
            logger.exception("TTS send loop error（发送线程不死，下一轮继续）")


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


# ── 豆包（火山引擎）TTS 2.0 —— 已退役（2026-12-12 zhp 单钥匙收口）───────────
# WS 单向流式通路连同 App ID/Access Token 两件套鉴权一并删除（zhp：旧字段直接
# 删、不留兼容）；doubao:<speaker> 现统一走下方 3.0 HTTP 通路（X-Api-Key 单
# 钥匙）。当年协议教训（大端整数/事件序/资源↔音色同代）已载史册，不再赘述。
# ── 豆包 TTS 3.0（2026-12-12 zhp 定案切换；doubao:<speaker> 且音色名带 _v3_ 走这条）──
# 与 2.0 是两套协议，2026-12-12 实测定清（绕了一小时的坑都在这）：
#   1. 3.0 只有 **HTTP 单向流式**：POST .../api/v3/text-to-speech/<speaker>/streaming，
#      header 只需 X-Api-Key（管理台热词表那串即可直接打 3.0，不必另建应用、
#      也不是 2.0 的 X-Api-App-Key+X-Api-Access-Key 两件套），
#      body {text, model_id:"doubao-seed-tts-3.0", speech_rate}。
#   2. 响应是 NDJSON，每行 {"audio": "<base64 mp3 分片>"}——**只有 mp3**；
#      audio_params / output_format 一律不生效（2.0 的裸 PCM 口径在 3.0 不存在）。
#      mp3 本身 24k 单声道，与本模块 24k/16bit/mono 契约只差一层解码。
#   3. 3.0 音色打 WS 单向流式端点一律 403（resource seed-tts-3.0 与
#      volc.service_type.10029 都试过）——别再往 WS 上试。
#   4. 解码用系统 afconvert（macOS 自带，零依赖；失败丢异常走降级链，不静默）。
#   5. 延迟实测（整段等）：7 字 0.46s、28 字 0.65s，对比 2.0 首包 0.4s 只多
#      0.2~0.3s——本版整段给（on_chunk 一次回调），不做 MP3 增量解码：
#      MP3 帧间 bit reservoir 让增量解码只可能出错或复杂化，收益不值。
_DOUBAO_TTS3_URL_TMPL = (
    "https://voice.cn-beijing.volces.com/api/v3/text-to-speech/{speaker}/streaming"
)
_DOUBAO_TTS3_MODEL = "doubao-seed-tts-3.0"
_DOUBAO_TTS3_AFCONVERT = "/usr/bin/afconvert"


def _doubao_tts3_key(instance_id: str | None = None) -> str:
    """豆包单串 API Key（X-Api-Key）——TTS 3.0 / ASR volc_sauc / 热词上传
    共用的唯一凭据解析口（2026-12-12 zhp 单钥匙收口，两件套退役）。

    config/local.yaml perception.doubao.api_key（设置页写入点=唯一归属）
    → 环境变量 DL_DOUBAO_API_KEY。instance_id 形参保留（调用面带 iid 传入）
    但不参与解析——凭据系统级，不按实例配。
    """
    try:
        import yaml

        from infrastructure.config import get_project_root, get_system_config_path

        for path in dict.fromkeys(str(p) for p in (
                get_system_config_path(),
                get_project_root() / "config" / "local.yaml")):
            p = Path(path)
            if not p.exists():
                continue
            per = (yaml.safe_load(p.read_text(encoding="utf-8")) or {}).get("perception") or {}
            v = (per.get("doubao") or {}).get("api_key")
            if v and str(v).strip():
                return str(v).strip()
    except Exception:
        logger.debug("doubao key resolve failed", exc_info=True)
    return str(os.getenv("DL_DOUBAO_API_KEY", "") or "").strip()


def _rate_to_tts3_speech_rate(rate: str) -> float:
    """edge 风格 rate（'+30%'）→ 3.0 speech_rate 倍率（1.0=原速）。"""
    try:
        pct = int(str(rate).replace("%", "").replace("+", ""))
        return round(max(0.25, min(3.0, 1.0 + pct / 100.0)), 2)
    except (ValueError, TypeError):
        return 1.0


def _mp3_to_pcm24(mp3: bytes) -> bytes:
    """MP3 → 24k/16bit/mono 裸 PCM（系统 afconvert）。失败抛异常走降级链。"""
    import os as _os
    import subprocess as _sp
    import tempfile as _tf
    import wave as _wv

    fd_in, path_in = _tf.mkstemp(suffix=".mp3", prefix="dl_tts3_")
    fd_out, path_out = _tf.mkstemp(suffix=".wav", prefix="dl_tts3_")
    try:
        with _os.fdopen(fd_in, "wb") as f:
            f.write(mp3)
        _os.close(fd_out)
        r = _sp.run(
            [_DOUBAO_TTS3_AFCONVERT, "-f", "WAVE", "-d", "LEI16@24000", "-c", "1",
             path_in, path_out],
            capture_output=True, timeout=30,
        )
        if r.returncode != 0:
            raise RuntimeError(f"afconvert failed: {r.stderr[:160]!r}")
        with _wv.open(path_out, "rb") as w:
            if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (24000, 1, 2):
                raise RuntimeError(
                    f"afconvert 输出格式异常: {w.getframerate()}Hz/"
                    f"{w.getnchannels()}ch/{w.getsampwidth()*8}bit"
                )
            return w.readframes(w.getnframes())
    finally:
        for _p in (path_in, path_out):
            try:
                _os.unlink(_p)
            except OSError:
                pass


def _doubao_synth_v3(text: str, speaker: str, rate: str, timeout: int = 20,
                     instance_id: str = "", on_chunk=None,
                     timing_seq: int = -1) -> bytes:
    """豆包 TTS 3.0 合成 → WAV 字节（24k/16bit/mono）。协议见上方段头。

    ``on_chunk``：本版整段回调一次（不做 MP3 增量解码），语义与 2.0 的
    逐帧回调兼容——调用方拿到即播，只是晚 0.2~0.3s 起播。
    """
    import base64 as _b64
    import io as _io2
    import json as _js
    import urllib.request as _url
    import wave as _wv2

    key = _doubao_tts3_key(instance_id)
    if not key:
        raise RuntimeError(
            "doubao TTS3 api_key missing (config/local.yaml perception.doubao.api_key)"
        )
    req = _url.Request(
        _DOUBAO_TTS3_URL_TMPL.format(speaker=speaker),
        data=_js.dumps({
            "text": text,
            "model_id": _DOUBAO_TTS3_MODEL,
            "speech_rate": _rate_to_tts3_speech_rate(rate),
        }, ensure_ascii=False).encode("utf-8"),
        headers={"X-Api-Key": key, "Content-Type": "application/json"},
        method="POST",
    )
    t0 = time.time()
    first = None
    mp3 = bytearray()
    _timing_mark(timing_seq, "H")   # timing_v2：实际云端请求发出（锚缺失=跳过）
    with _url.urlopen(req, timeout=timeout) as resp:
        buf = b""
        while True:
            chunk = resp.read(4096)
            if not chunk:
                break
            if first is None:
                first = time.time() - t0
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = _js.loads(line)
                except ValueError:
                    continue
                a = ev.get("audio")
                if a:
                    mp3 += _b64.b64decode(a)
        tail = buf.strip()   # 末行无换行
        if tail:
            try:
                a = _js.loads(tail).get("audio")
                if a:
                    mp3 += _b64.b64decode(a)
            except ValueError:
                pass
    if not mp3:
        raise RuntimeError("doubao TTS3 returned no audio")
    pcm = _mp3_to_pcm24(bytes(mp3))
    logger.info(
        "TTS doubao3 %s first=%sms total=%sms mp3=%dB pcm=%dB",
        speaker, None if first is None else int(first * 1000),
        int((time.time() - t0) * 1000), len(mp3), len(pcm),
    )
    pcm = _trim_edge_silence(pcm, 24000, tail_keep_ms=_tail_pad_ms(text))
    if on_chunk is not None and pcm:
        on_chunk(pcm)
    buf2 = _io2.BytesIO()
    with _wv2.open(buf2, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(24000)
        w.writeframes(pcm)
    return buf2.getvalue()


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
               section_id: str = "", on_chunk=None,
               timing_seq: int = -1) -> tuple[bytes, str]:
    """合成一段文本为音频字节 ``(data, ext)``。引擎按 voice 名分流，失败自动降级 say。

    （2026-11-09 收口：gen 位退役——段合法性裁决在 master 收货点，合成层无状态。）
    ``section_id``：形参保留占位（2.0 WS 跨段会话随 2.0 退役；调用链未动）。
    ``on_chunk``：流式出口（仅豆包支持，B4）——见 _doubao_synth_v3。
    ``timing_seq``：timing_v2 只计时的 seq 挂账（仅豆包通路用它记 H 点）。
    """
    if (voice or "").startswith("doubao:"):
        # 豆包（火山）：doubao:<speaker_id>，统一走 3.0 HTTP 通路（2026-12-12
        # 单钥匙收口：2.0 WS 通路退役，音色名代际不再分流）。失败降级本地链。
        _spk = voice[7:]
        try:
            return _doubao_synth_v3(text, _spk, rate, instance_id=iid,
                                    on_chunk=on_chunk, timing_seq=timing_seq), "wav"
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
    # =只回文字）。文字链路不受影响，正文账本里本来就有。不告警（zhp
    # 2026-12-22「这个又不是异常」：控制台整体连的就是小满，别的实例没人听
    # 是正常拓扑——上过半天告警，他看完撤掉）。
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
    #    丢弃必须经 _outbox_skip 宣告（2026-12-12）：这些段分配 seq 时已登记
    #    在飞，不宣告发送线程就永远等它们——一次打断后永久哑。
    if _wm > 0 and iid:
        _drained = 0
        _kept: list[tuple] = []
        #    持取段锁清队：清队期间合成线程取不走（手上这段不会被在飞自检判成
        #    被忘了）；留下的段放回队列尾（finally：中途出错也不丢）。
        with _tts_dequeue_lock:
            try:
                while True:
                    try:
                        _item = _tts_queue.get_nowait()
                    except Exception:
                        break
                    if _item[4] == iid and _item[5] < _wm:
                        _drained += 1
                        _outbox_skip(_item[0], _SKIP_REVOKED)
                        continue
                    _kept.append(_item)
            finally:
                for _it in _kept:
                    _tts_queue.put(_it)
        _tts_dequeue_ready.set()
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
