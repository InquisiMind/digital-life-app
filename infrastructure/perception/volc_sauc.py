"""火山豆包流式语音识别（Seed-ASR / SAUC 大模型版）——RtasrLlmStream 同构适配。

2026-11-01 建（协议层同日按真实回环实测重写）。接口与 web_voice 会话层对齐
一一对应（start/feed/finish/ok + on_partial/on_sentence/on_error），web_voice.py
按 provider 切换。on_sentence 对齐 RTASR 签名 (text, bg_ms, ed_ms)——bg/ed 取
utterance 的 start_time/end_time，喂 _slice_sentence_pcm 环切声纹链。

协议备忘（2026-11-01 TTS↔ASR 回环实测）：
- 端点 wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async，鉴权头
  X-Api-App-Key(AppID) + X-Api-Access-Key(Access Token) + X-Api-Resource-Id。
  ⚠ 资源↔端点强绑定：应用 1354939921 实测——seedasr 2.0(volc.seedasr.sauc.*)
  只在 bigmodel_async 放行（bigmodel 报 400 resourceId not allowed）；
  bigasr 1.0(volc.bigasr.sauc.*) 该应用未开通（403）。默认按 2.0 配。
- 二进制帧（大端）：byte0=0x11；byte1=msg_type<<4|flags（flags: bit0=带seq、
  bit1=last）；byte2=serialization<<4|compression；随后 [seq(4B)]+size(4B)+gzip
  负载——**上下行全量 gzip**（含音频帧）。客户端上行两类：
  FullClientRequest=0x11 10 11 00（type1 JSON+gzip，会话配置）；
  AudioOnly=0x11 20 01 00（type2 raw+gzip），末帧 0x11 22 01 00（flags=0b0010）。
- 下行 JSON：result.text=当前句累积文本（→ on_partial）；result.utterances[]
  含 definite/start_time/end_time（→ on_sentence）；seq<0 或 flags&0b0010=流
  结束。错误帧 msg_type=0xF：code(4B)+size+gzip message。
- 实测识别质量：Vivi TTS 音频回环逐字全对（含标点恢复），partial 增量流畅。
"""

from __future__ import annotations

import gzip
import json
import logging
import os
import queue
import struct
import threading
import time
from collections import deque
from typing import Any, Callable

import websocket

from infrastructure.perception import asr_tap

logger = logging.getLogger(__name__)

ENDPOINT = "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async"
RESOURCE_ID = "volc.seedasr.sauc.duration"  # Seed-ASR 2.0 时长版（实测已开通）

FRAME_SIZE = 3200          # 100ms @ 16k/16bit/mono
# 空闲静音保活：服务端音频包间隔超时 ~6-15s（45000081 实测判死），4s 留足余量
KEEPALIVE_INTERVAL = 4.0
# 协议级保活探测（2026-12-11 对话档不关流的配套）：上面的静音保活帧只防服务端
# 判死，防不了「连接黑洞」——路由断了连接却不报错时，音频照发、云端永远不回，
# 流开着却转不出字。此前每轮关流重开顺手把它换掉；对话档不关流后必须自己认。
# WebSocket 协议自带的 ping/pong 就是标准探测（实测火山回 pong 往返 ~40ms）：
# 发送线程每 PING_INTERVAL 秒发一次 ping，接收线程记 pong；这条连接见过 pong
# 之后，发过 ping 却 PONG_DEAD_S 内一个都没回来 = 连接已死 → 走既有「接收侧
# 死亡→本线程重连」路，排队的音频重连后照发。没见过 pong 就不考核（服务端
# 哪天不回 ping，宁可退回不探测，也不能每 8 秒重连一次）。
PING_INTERVAL = 3.0
PONG_DEAD_S = 8.0

# ── 节拍闸（2026-12-04 夜间烧钱根修）────────────────────────────────────
# 计费=火山收到的音频秒数；本发送循环原为无节拍透传。12-04 凌晨实锤：
# 壳一次往上行灌了多路麦克风音频（泵速 579KB/s = 9× 实时，正常 192KB/3s），
# 墙钟 3.2h 被计成十几小时。真机制 12-07 查实=每条 ws 连接各建一套采集
# 链、旧的停不掉，多路叠音（当时记成「AEC3 发散」；壳 3597b3b 已根修）。
# 本闸把队列消费钉死在 1× 实时（令牌桶，3s 突发额度抗抖动）：超速帧只会
# 来自壳侧泵异常（多路采集链叠加出的重复/陈旧音频），正常实时进料物理上
# 不可能超速，丢弃无损。壳修好之后它是防复发的保险，不是日常在丢东西。
# 档位：voice_sense.yaml perception.stream.pace_mode（显式配置）> env
# ASR_PACE_MODE > 缺省 enforce。off=逃生舱（回退纯透传）；shadow（计数+
# 日志仍放行）；enforce（真丢）。缺省 enforce 的理由：正常实时进料物理上
# 不可能超速，真超速必是壳侧泵异常的重复/陈旧垃圾帧，丢弃无损——这是
# 正确性闸不是实验开关（12-05 zhp 拍板转正；此前 launchctl 塞 env 的
# shadow 属临时观测协议，重启即丢不持久）。
#
# 引擎自己补送的音频不过闸（2026-12-12）：开流/重开时补喂的回看、预滚、交棒是
# 一次性突发（值守唤醒的回看=2s 回看+1.2s 余量+开流延迟=3.4~3.6s），本就不是
# 壳侧进料。此前它和活帧走同一个 feed：闸只放 3.1s，最新的 0.3~0.5s（检测器
# 响之前 0.1s 到响之后 0.2~0.4s）被真丢——名字后面紧跟着说的字没了
# （「小满在么」→「小满在」），丢帧又要攒满 1000 帧才记一行日志，无人察觉。
# 现在 feed(..., replay=True) 走补送口（_send_loop 里不过闸）。保活静音帧与
# 尾包本就不过闸，同一个道理：这道闸要拦的只可能是壳侧进料。
_PACE_RATE = FRAME_SIZE * 10      # 实时 = 10 帧/秒 × 3200B = 32000 B/s（1× 墙钟）
_PACE_BURST_FRAMES = 30           # 3 秒突发额度
_PACE_LOG_EVERY = 1000            # 超速记账每 1000 帧记一行日志


def _pace_mode(configured: str = "") -> str:
    """档位解析：显式配置 > env > 缺省 enforce。"""
    v = (configured or os.environ.get("ASR_PACE_MODE", "")).strip().lower()
    return v if v in ("off", "shadow", "enforce") else "enforce"
# 服务端"等音频包超时，会话已结束"（长时间无音频包）——可恢复：静默重开新会话
_ERR_AUDIO_TIMEOUT = 45000081

# 二进制头：protocol=1/header=1 | type<<4|flags | serialization<<4|compression
_HDR_FULL_CLIENT = bytes([0x11, 0x10, 0x11, 0x00])   # type1 FullClientRequest JSON+gzip
_HDR_AUDIO = bytes([0x11, 0x20, 0x01, 0x00])         # type2 AudioOnly raw+gzip
_HDR_AUDIO_LAST = bytes([0x11, 0x22, 0x01, 0x00])    # type2 末帧（flags=0b0010）


def make_frame(header: bytes, payload: bytes) -> bytes:
    """header + size(4B 大端) + gzip(payload)——上下行同一格式。"""
    g = gzip.compress(payload)
    return header + struct.pack(">I", len(g)) + g


def full_request(app_uid: str, boosting_table_id: str = "") -> bytes:
    """会话配置帧负载（FullClientRequest 的 JSON，gzip 由 make_frame 做）。

    boosting_table_id：火山控制台热词表 id（非空时随请求下发——热词命中
    提升专有名词转写准确率）。
    """
    payload = {
        "user": {"uid": app_uid or "digital-life", "platform": "digital-life"},
        "audio": {
            "format": "pcm", "codec": "raw", "rate": 16000,
            "bits": 16, "channel": 1,
        },
        "request": {
            "model_name": "bigmodel",
            "enable_itn": True,       # 数字/金额/日期规范化
            "enable_punc": True,      # 标点恢复（回环实测逐字全对含标点）
            "enable_ddc": False,      # 语义顺滑（保守关闭，保转写忠实）
            "show_utterances": True,  # 拿 definite/start/end（成句+时间戳）
            "result_type": "full",    # 全量文本（2026-11-01 实测：single 声明
                                      # 增量、实际也回全量——转写队列的 live
                                      # 语义就是累积全量，明确用 full 消歧义）
            "enable_nonstream": True, # 二遍识别（2026-11-01 补：句末重识别提
                                      # 准确率 + definite 判停走 end_window_size
                                      # 静音阈值，不再纯靠流式 VAD——吵闹环境
                                      # 大段慢定稿 9s+ 的根因之一）
        },
    }
    if boosting_table_id:
        payload["request"]["boosting_table_id"] = boosting_table_id
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def parse_response(data: bytes) -> dict[str, Any]:
    """下行帧 → dict。错误帧加 ``_error`` 键；正常帧带 ``_seq``/``_flags``。

    布局：4B 头 + [seq(4B) if flags&0b0001] + size(4B) + gzip(JSON)；
    错误帧（msg_type=0xF）：4B 错误码 + size + gzip(message)。
    """
    if len(data) < 4:
        return {"_error": -1, "message": f"bad frame: {data[:32]!r}"}
    msg_type = data[1] >> 4
    flags = data[1] & 0x0F
    compressed = (data[2] & 0x0F) == 0x01
    off = 4
    if msg_type == 0x0F:
        if len(data) < off + 8:
            return {"_error": -1, "message": f"bad error frame: {data[:32]!r}"}
        code = struct.unpack(">I", data[off:off + 4])[0]
        off += 4
        size = struct.unpack(">I", data[off:off + 4])[0]
        off += 4
        body = data[off:off + size]
        if compressed or body[:2] == b"\x1f\x8b":
            try:
                body = gzip.decompress(body)
            except Exception:
                pass
        return {"_error": code, "message": body.decode("utf-8", "replace")}
    seq: int | None = None
    if flags & 0x01:
        if len(data) < off + 4:
            return {"_error": -1, "message": f"bad seq frame: {data[:32]!r}"}
        seq = struct.unpack(">i", data[off:off + 4])[0]
        off += 4
    if len(data) < off + 4:
        return {"_error": -1, "message": f"bad size frame: {data[:32]!r}"}
    size = struct.unpack(">I", data[off:off + 4])[0]
    off += 4
    body = data[off:off + size]
    if compressed or body[:2] == b"\x1f\x8b":
        try:
            body = gzip.decompress(body)
        except Exception:
            pass
    obj: dict[str, Any] = json.loads(body) if body else {}
    obj["_seq"] = seq
    obj["_flags"] = flags
    return obj


def _ms(v: Any) -> int | None:
    """utterance 时间戳 → int 毫秒（容错 None/字符串）。"""
    if isinstance(v, bool) or v is None:
        return None
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def _keepalive_step(buf: bytes) -> tuple[bytes, bytes]:
    """保活要发的包与新缓冲。

    有残留尾巴（VAD 关门时会留下 <100ms 的残块）→ 先把尾巴当普通帧冲掉，
    否则发静音帧。2026-11-01 生产踩坑：残块非空曾把 `not buf` 条件的保活
    整个卡死 → 服务端 45000081 音频包超时判死会话。
    """
    if buf:
        return buf, b""
    return b"\x00" * FRAME_SIZE, b""


# 已发音频 ↔ 采集环位置的对账只留最近这么多云端音频（字节）：采集环只留最近
# ~120s 墙钟时间，已发音频不会比墙钟更长，更早的账目用不上
_RING_MAP_SPAN = 150 * 32000
# 查的位置比账本里最晚一段还靠后时，最多容这么多（保活静音垫在尾巴上的情形）
_RING_MAP_TAIL = 32000


class _Replay:
    """发送队列里的一条「补送」：引擎自己补送的音频，发送环里不过节拍闸。

    ring_abs（可选）= 这批音频首字节在采集环里的绝对字节位，对账用（见
    VolcSaucStream.ring_abs_at）。"""

    __slots__ = ("pcm", "ring_abs")

    def __init__(self, pcm: bytes, ring_abs: int | None = None) -> None:
        self.pcm = pcm
        self.ring_abs = ring_abs


class _Live:
    """发送队列里的一条带环坐标的活帧（过节拍闸，其余同普通活帧）。"""

    __slots__ = ("pcm", "ring_abs")

    def __init__(self, pcm: bytes, ring_abs: int) -> None:
        self.pcm = pcm
        self.ring_abs = ring_abs


class VolcSaucStream:
    """一次网页语音会话 = 一个 SAUC 流（断线自动重连）。接口同 RtasrLlmStream。
"""

    # 补送口声明：本实现认 feed(..., replay=True)——web_voice._feed_replay 按它
    # 分流；没有这个属性的流（本地档/别的 provider/替身）走普通 feed
    accepts_replay = True
    # 环坐标口声明：本实现认 feed(..., ring_abs=)——web_voice 只对声明了的流
    # 带环坐标（替身/别的 provider 的 feed 没有这个参数）
    accepts_ring_abs = True

    def __init__(
        self,
        *,
        api_key: str,   # 单钥匙（2026-12-12 zhp 收口：X-Api-Key 一把，TTS3/ASR/热词同源，两件套退役）
        resource_id: str = RESOURCE_ID,
        endpoint: str = ENDPOINT,
        on_partial: Callable[[str], None] | None = None,
        on_sentence: Callable[..., None] | None = None,
        on_error: Callable[[str], None] | None = None,
        hotword_id: str = "",
        pace_mode: str = "",   # 空=归 _pace_mode 落 env/缺省 enforce
    ) -> None:
        self._api_key = str(api_key or "").strip()
        self._resource_id = resource_id
        self._endpoint = endpoint
        self._on_partial = on_partial
        self._on_sentence = on_sentence
        self._on_error = on_error
        # 热词表 id（火山 boosting_table_id）——provider 协议特有字段在
        # 适配器内映射；文本纠错不在此层（通用能力归 web_voice 回调包装，
        # 见 web_voice._make_correctors——协议适配器只归一协议不做内容语义）
        self._hotword_id = str(hotword_id or "").strip()

        self._send_queue: "queue.Queue[bytes | _Replay | _Live | None]" = queue.Queue()
        self._ws: websocket.WebSocket | None = None
        self._ws_lock = threading.Lock()
        self._started = threading.Event()
        self._closed = threading.Event()
        self._recv_dead = threading.Event()  # 接收侧死亡 → 发送线程统一重连
        self._finished = False
        self._error: str | None = None
        self._send_thread: threading.Thread | None = None
        self._recv_thread: threading.Thread | None = None
        self._last_sent_at = 0.0
        # 真正发上网络的音频字节数（日预算阀的记数口径：豆包时长版按送入音频
        # 计费，32 字节=1 毫秒）。_send_raw 里发成功才累加——排队没发出去的、
        # 重连窗口丢掉的不算。
        self._fed_bytes = 0
        # 本条连接内已发的音频字节 = 云端时间轴的坐标（每条连接从 0 起算，
        # _open 时清零；与上面跨连接累计的预算口径不是一回事）
        self._epoch_fed = 0
        # 对账账本：每项 [云端位置(字节), 采集环绝对位, 字节数]，首尾相接的并成
        # 一段。见 _note_ring / ring_abs_at（2026-12-17 根修：上行是挑着发的，
        # 「连接零点 + 位置」的直线换算越过一次安静就偏，切片切到静音）
        self._ring_map: list[list[int]] = []
        # 协议级保活探测（见模块头 PING_INTERVAL）：发送线程发 ping、接收线程
        # 记 pong；每条连接重新起算（_open）
        self._last_ping_at = 0.0
        self._last_pong_at = 0.0
        self._pong_seen = False
        # 节拍闸状态（见模块头注释）：1× 实时令牌桶 + 超速记账。档位构造时
        # 一次定死（改配置重启会话生效——流生命周期与档位同代际，中途换档
        # 反而破坏对账口径）
        self._pace_mode = _pace_mode(pace_mode)
        self._pace_tokens = float(_PACE_BURST_FRAMES * FRAME_SIZE)
        self._pace_last = 0.0
        self._pace_dropped = 0
        self._pace_dropped_total = 0
        # 成句去重（同句会在后续响应里重复出现）+ 时间戳回退链。
        # 2026-12-11：去重键有界（deque+set 同滚，防长会话无界增长），且
        # 重连时清空——旧键跨连接继续生效会把用户重复说的同一句吞掉
        # （「再念一遍」类）。重复携带只在同一连接内发生。
        self._sent_sentences: set[str] = set()  # 定稿句内容去重（每帧重复携带）
        self._sent_order: deque[str] = deque()
        self._SENT_DEDUP_MAX = 128
        self._last_end_ms = 0
        self._last_partial = ""
        # 连接纪元（2026-12-11 区间身份）：云端时间轴随连接从 0 起算，本地
        # 零点必须跟着重锚（web_voice 每帧比较本值）。increment 只发生在
        # 建流成功后，等价于"这一刻起 bg/ed 的零点 = 连接首字节"。
        self.session_epoch = 0
        # 上行留底（排障用）：系统设置开着才录，一条云端流一串文件；见 asr_tap 模块头
        self._tap: asr_tap.AsrTap | None = None

    @property
    def ok(self) -> bool:
        return self._error is None

    # ── 生命周期 ────────────────────────────────────────────────────────────

    def start(self) -> bool:
        if not self._open():
            return False
        if not self._started.wait(timeout=10):
            self._error = "wait started timeout"
            self._close_ws()
            return False
        self._send_thread = threading.Thread(
            target=self._send_loop, name="sauc-send", daemon=True
        )
        self._send_thread.start()
        return True

    def feed(self, pcm: bytes, *, replay: bool = False,
             ring_abs: int | None = None) -> None:
        """一段上行音频入队。

        replay=True：引擎自己补送的音频（开流/重开时补喂的回看、预滚、交棒）——
        发送环里不过节拍闸（见模块头「引擎自己补送的音频不过闸」）。
        ring_abs：这段音频首字节在采集环里的绝对字节位——带着它，真正发出去
        时才记得上对账（ring_abs_at）；不传 = 行为同旧。"""
        if self._finished or self._error or not pcm:
            return
        if replay:
            self._send_queue.put(_Replay(pcm, ring_abs))
        elif ring_abs is not None:
            self._send_queue.put(_Live(pcm, ring_abs))
        else:
            self._send_queue.put(pcm)

    def finish(self, timeout: float = 4.0) -> None:
        if self._finished:
            return
        self._finished = True
        self._send_queue.put(None)
        self._closed.wait(timeout=timeout)
        self._close_ws()

    @property
    def fed_seconds(self) -> float:
        """已发上云端的音频时长（秒）。"""
        return self._fed_bytes / 32000.0

    # ── 内部：连接管理 ──────────────────────────────────────────────────────

    def _open(self) -> bool:
        try:
            ws = websocket.create_connection(
                self._endpoint,
                timeout=10,
                enable_multithread=True,
                header={
                    "X-Api-Key": self._api_key,
                    "X-Api-Resource-Id": self._resource_id,
                },
            )
            ws.settimeout(5.0)
        except websocket.WebSocketBadStatusException as exc:
            # 400=资源与端点不匹配（seedasr 只认 bigmodel_async）；403=资源未开通
            err = f"sauc handshake HTTP {exc.status_code}: {str(exc)[:300]}"
            self._error = err
            self._fire_error(err)
            return False
        except Exception as exc:
            err = f"sauc connect: {exc}"
            self._error = err
            self._fire_error(err)
            return False
        with self._ws_lock:
            self._ws = ws
            self._started.clear()
        try:
            ws.send_binary(make_frame(_HDR_FULL_CLIENT, full_request(
                "", boosting_table_id=self._hotword_id)))   # uid 非凭据，单钥匙下落缺省 digital-life
        except Exception as exc:
            err = f"sauc send full-request: {exc}"
            self._error = err
            self._fire_error(err)
            self._close_ws()
            return False
        # 云端时间轴从这条连接起算——留底也在这里换新的一份，两边对齐；
        # 对账账本同样从头记（新连接的位置从 0 起算）
        self._epoch_fed = 0
        self._ring_map = []
        self._release_tap()
        self._tap = asr_tap.start()
        self._recv_thread = threading.Thread(
            target=self._recv_loop, args=(ws,), name="sauc-recv", daemon=True
        )
        self._recv_thread.start()
        self._recv_dead.clear()
        self._closed.clear()  # 重连成功：finish 的等待语义重新生效
        # 保活探测随新连接重新起算：这条连接还没见过 pong，不考核
        self._last_ping_at = 0.0
        self._last_pong_at = time.time()
        self._pong_seen = False
        # 新会话时间戳从头计——旧会话的成句去重键/时间戳回退链必须清，
        # 否则新会话开头几句会被旧键误吞
        self._sent_sentences.clear()
        self._sent_order.clear()
        self._last_end_ms = 0
        self._last_partial = ""
        self.session_epoch += 1
        return True

    def _reconnect(self) -> bool:
        self._close_ws()
        if self._finished or self._error:
            return False
        logger.info("sauc reconnecting...")
        if not self._open():
            return False
        if self._started.wait(timeout=10):
            return True
        # 连上了但服务端没在 10s 内回首包：与 start() 同判死。必须落 _error——
        # 发送线程到此退出，上层（web_voice）只认 _error 摘流；不落就是一条
        # 「看着活着、没人发送」的僵尸流，音频进队列永远发不出去。以前每轮
        # 闲置关流顺手换掉它，对话档不关流（2026-12-11）后只能在这里认。
        self._error = "wait started timeout after reconnect"
        self._fire_error(self._error)
        self._close_ws()
        return False

    def _close_ws(self) -> None:
        self._release_tap()
        with self._ws_lock:
            ws, self._ws = self._ws, None
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
        self._closed.set()

    def _release_tap(self) -> None:
        tap, self._tap = self._tap, None
        if tap is not None:
            tap.close()

    def _note_sent(self, pcm: bytes) -> None:
        """真正发上网络的音频顺手留底。开关关着=空操作；留底出错=关掉留底，
        上行照常——它是旁观者。"""
        if self._tap is None or not pcm:
            return
        try:
            self._tap.write(pcm)
        except Exception:
            logger.warning("sauc tap write failed → tap off for this stream", exc_info=True)
            self._release_tap()

    def _fire_error(self, msg: str) -> None:
        # 通知的对象是「还指望这条流转写的人」。收尾阶段（finish 已请求）起就没有
        # 这个人了：此后无论哪条路发现这条流坏了——服务端回错误帧（_recv_loop）、
        # 尾包发不出去（_send_raw）——都只是「这条连接到此为止」，留一行日志、不
        # 上报。否则每条路各堵一次，漏一条就是一次「语音识别异常」误报
        # （2026-12-12 10:32 zhp 截图的那条就是收尾握手报上来的）。
        if self._finished:
            logger.info("sauc error while finishing (ignored): %s", msg[:160])
            return
        if self._on_error:
            try:
                self._on_error(msg)
            except Exception:
                logger.exception("sauc on_error callback failed")

    # ── 内部：发送线程 ──────────────────────────────────────────────────────

    def _pace_allow(self) -> bool:
        """节拍闸：1× 实时令牌桶。返回 False = 本帧超速（enforce 才真丢）。

        保活静音帧与尾包不走此闸（引擎自产，非壳侧进料）。"""
        if self._pace_mode == "off":
            return True
        now = time.time()
        if self._pace_last <= 0.0:
            self._pace_last = now
            return True  # 首帧直接放行，给桶一个起点
        self._pace_tokens = min(
            float(_PACE_BURST_FRAMES * FRAME_SIZE),
            self._pace_tokens + (now - self._pace_last) * _PACE_RATE,
        )
        self._pace_last = now
        if self._pace_tokens >= FRAME_SIZE:
            self._pace_tokens -= FRAME_SIZE
            return True
        # 超速：壳侧进料超 1× 实时（AEC3 发散泵速签名）
        self._pace_dropped += 1
        self._pace_dropped_total += 1
        if self._pace_dropped_total == 1:
            # 本连接第一次遇到超速帧就留痕（2026-12-12：此前要攒满 1000 帧才记
            # 一行——回看被截了一整天没人看见）。引擎补送不过闸之后，超速只可能
            # 来自壳侧进料。enforce=这一帧已丢弃；shadow=只记账、照发。
            logger.warning("sauc pace-guard mode=%s：本连接首次遇到超速帧",
                           self._pace_mode)
        if self._pace_dropped >= _PACE_LOG_EVERY:
            logger.warning(
                "sauc pace-guard mode=%s 超速记账累计=%d 帧 (+%d 本轮) — "
                "进料超 1× 实时（AEC3 泵速签名），超出部分为重复/陈旧垃圾音频",
                self._pace_mode, self._pace_dropped_total, self._pace_dropped,
            )
            self._pace_dropped = 0
        return self._pace_mode != "enforce"

    def _send_loop(self) -> None:
        buf = b""
        buf_abs: int | None = None    # buf[0] 在采集环里的绝对字节位；不知道 = None
        tag_at, tag_abs = -1, None    # 待生效的环坐标：buf[tag_at] 起 = tag_abs（<0 = 没有；None = 从那儿起不知道）

        def _pop(k: int) -> None:
            """从缓冲头取走 k 字节，环坐标跟着挪（跨过标记点就接上）。"""
            nonlocal buf, buf_abs, tag_at
            buf = buf[k:]
            if buf_abs is not None:
                buf_abs += k
            if tag_at >= 0:
                tag_at -= k
                if tag_at <= 0:
                    buf_abs = None if tag_abs is None else tag_abs - tag_at
                    tag_at = -1

        while True:
            # 接收侧死亡（会话超时/断连）→ 本线程统一重连（防双线程互踩），
            # 重连失败才算真错。长静音后服务端 45000081 判死会话可这样无感自愈。
            if self._recv_dead.is_set():
                self._recv_dead.clear()
                if self._finished or self._error:
                    return
                logger.warning("sauc recv side dead (session ended?), reconnecting...")
                if not self._reconnect():
                    return
            try:
                item = self._send_queue.get(timeout=0.5)
            except queue.Empty:
                item = None
            if item is None and self._finished:
                self._send_audio(buf or b"", last=True, ring_abs=buf_abs)  # 尾包带 last 标志
                return
            replay_batch = False
            if item is not None:
                # 补送口：引擎自己补送的音频不过节拍闸。上一批不足一帧的尾巴还
                # 在缓冲里——它随这一批一起发出，整批按这一批的口径（尾巴 <100ms）
                replay_batch = isinstance(item, _Replay)
                # 环坐标跟着数据走，每一批都从自己这儿重新起算：缓冲是空的，这批
                # 的头就是下一个发出去的字节；否则排在现有缓冲之后再生效。没带
                # 坐标的批（裸 bytes / 保活静音）从它起坐标作废——不能顺着上一批
                # 往下数，它未必是采集环里紧接着的音频。
                _abs = getattr(item, "ring_abs", None)
                if not buf:
                    buf_abs = _abs
                else:
                    tag_at, tag_abs = len(buf), _abs
                buf += item.pcm if (replay_batch or isinstance(item, _Live)) else item
            while len(buf) >= FRAME_SIZE:
                if not replay_batch and not self._pace_allow():
                    _pop(FRAME_SIZE)    # 超速帧：enforce 丢弃 / shadow 已记账放行
                    continue
                if not self._send_audio(buf[:FRAME_SIZE], last=False, ring_abs=buf_abs):
                    return
                _pop(FRAME_SIZE)
            now = time.time()
            if now - self._last_sent_at >= KEEPALIVE_INTERVAL:
                # 残块（<100ms）的环坐标有效；整包静音垫不在采集环里，没有坐标
                _part_abs = buf_abs if buf else None
                payload, buf = _keepalive_step(buf)  # 先冲残块再静音，别让尾巴卡死保活
                if not self._send_audio(payload, last=False, ring_abs=_part_abs):
                    return
                buf_abs, tag_at = None, -1
            # 协议级保活探测（见模块头 PING_INTERVAL）：定时 ping；这条连接见过
            # pong 之后，最近一次 ping 距上一个 pong 超过 PONG_DEAD_S = 连接黑洞
            # → 置接收侧死亡标志，循环顶部统一重连（排队的音频重连后照发）
            now = time.time()
            if now - self._last_ping_at >= PING_INTERVAL:
                self._last_ping_at = now
                if not self._send_ping():
                    self._recv_dead.set()   # ping 都发不出去：连接已坏
                    continue
            if self._pong_seen and self._last_ping_at - self._last_pong_at > PONG_DEAD_S:
                logger.warning(
                    "sauc no pong for %.0fs (connection black-holed?), reconnecting",
                    self._last_ping_at - self._last_pong_at,
                )
                self._recv_dead.set()
                continue

    def _send_ping(self) -> bool:
        """发一个协议级 ping。没有可探的连接（重连窗口）= 不算失败。"""
        with self._ws_lock:
            ws = self._ws
        if ws is None or not self._started.is_set():
            return True
        try:
            ws.ping()
            return True
        except Exception as exc:
            logger.warning("sauc ping failed: %s → reconnect", exc)
            return False

    def _send_audio(self, frame: bytes, *, last: bool,
                    ring_abs: int | None = None) -> bool:
        data = make_frame(_HDR_AUDIO_LAST if last else _HDR_AUDIO, frame)
        return self._send_raw(data, pcm=frame, ring_abs=ring_abs)

    def _send_raw(self, data: bytes, *, pcm: bytes = b"",
                  ring_abs: int | None = None) -> bool:
        """发一帧。pcm = 这一帧里真正发上去的音频（留给留底用）；ring_abs =
        这一帧首字节在采集环里的绝对字节位（留给对账用，不知道就不传）。"""
        with self._ws_lock:
            ws = self._ws
        if ws is None or not self._started.is_set():
            return True  # 重连窗口：丢帧可接受
        try:
            ws.send_binary(data)
            self._note_sent_ok(pcm, ring_abs)
            return True
        except Exception as exc:
            logger.warning("sauc send failed: %s → reconnect", exc)
            time.sleep(1.0)
            if not self._reconnect():
                self._error = f"send: {exc}"
                self._fire_error(self._error)
                self._release_tap()
                self._closed.set()
                return False
            try:
                ws2 = self._ws
                if ws2 is not None:
                    ws2.send_binary(data)
                    self._note_sent_ok(pcm, ring_abs)
                return True
            except Exception as exc2:
                self._error = f"send-after-reconnect: {exc2}"
                self._fire_error(self._error)
                self._release_tap()
                self._closed.set()
                return False

    def _note_sent_ok(self, pcm: bytes, ring_abs: int | None) -> None:
        """一帧真的发上网络了：记预算、记对账、留底。"""
        self._last_sent_at = time.time()
        self._fed_bytes += len(pcm)
        pos = self._epoch_fed
        self._epoch_fed += len(pcm)
        self._note_ring(pos, ring_abs, len(pcm))
        self._note_sent(pcm)

    def _note_ring(self, pos: int, ring_abs: int | None, n: int) -> None:
        """对账记一笔：云端位置 pos 起的 n 字节 = 采集环 ring_abs 起的 n 字节。

        首尾相接的并进上一段（一段 = 一次连续发送），账本保持很短。不知道环
        坐标的音频（保活静音、没带坐标的调用方）只占云端位置、不记——它们就是
        账本里两段之间的缝。"""
        if ring_abs is None or n <= 0:
            return
        m = self._ring_map
        if m and m[-1][0] + m[-1][2] == pos and m[-1][1] + m[-1][2] == ring_abs:
            m[-1][2] += n
        else:
            m.append([pos, ring_abs, n])
        floor = pos + n - _RING_MAP_SPAN
        while len(m) > 2 and m[0][0] + m[0][2] < floor:
            del m[0]

    def ring_abs_at(self, pos_ms: int) -> int | None:
        """云端时间轴上的位置（毫秒；definite 的 bg/ed 就在这个坐标上）→ 采集环
        绝对字节位。

        上行是挑着发的：VAD 门关着的帧不上云，保活静音不在采集环里——云端位置
        与采集时间只在「中间没漏过帧」时才是直线关系。这里按真正发出去的每
        一段音频对账。位置落在两段之间（没发的缝 / 保活静音）→ 就近取段边界；
        对不上（比账本最早一段还早，或离最晚发出去的音频太远）→ None。"""
        pos = int(pos_ms * 32)
        last = None    # 已经走过的最晚一段：(云端尾, 环尾)
        for p0, a0, n in list(self._ring_map):   # 发送线程在改，取快照
            if pos < p0:
                if last is None:
                    return None
                return last[1] if pos - last[0] <= p0 - pos else a0
            if pos < p0 + n:
                return a0 + (pos - p0)
            last = (p0 + n, a0 + n)
        if last is None:
            return None
        return last[1] if pos - last[0] <= _RING_MAP_TAIL else None

    # ── 内部：接收线程 ──────────────────────────────────────────────────────

    def _recv_loop(self, ws) -> None:
        while True:
            with self._ws_lock:
                current = self._ws
            if current is not ws or ws is None:
                return
            try:
                # control_frame=True：pong 要在接收线程才看得到（库的低层 recv()
                # 会把控制帧悄悄丢弃）——保活探测靠它，见模块头 PING_INTERVAL
                opcode, payload = ws.recv_data_frame(control_frame=True)
            except websocket.WebSocketTimeoutException:
                continue
            except Exception:
                self._recv_dead.set()  # 断连 → 发送线程统一重连
                return
            if opcode == websocket.ABNF.OPCODE_PONG:
                self._last_pong_at = time.time()
                self._pong_seen = True
                continue
            if opcode not in (websocket.ABNF.OPCODE_TEXT, websocket.ABNF.OPCODE_BINARY):
                continue   # 服务端的 ping（库已自动回 pong）/ close 等：与旧 recv() 的空消息同义
            msg = payload.data
            if not msg:
                continue
            try:
                data = parse_response(msg if isinstance(msg, bytes) else bytes(msg))
            except Exception:
                logger.debug("sauc parse failed: %r", msg[:64])
                continue

            # 收尾阶段（finish 已请求）服务端回的终止帧——错误帧也好、超时判死也好
            # ——只说明「这条连接到此为止」，不是流故障（为什么不算故障见
            # _fire_error；那里是上报的唯一出口，这里只管连接怎么收）。实测火山
            # 在我们发完尾包后回的就是 55000000（12-07、12-12 两次，都落在关流
            # 同一秒）。当成「该重连」没人重连——发送线程发完尾包就退了，finish
            # 只能干等满超时；所以这里直接叫醒 finish。正常的结束标记仍走下面
            # 原路（末个定稿先分发）。
            if "_error" in data and self._finished:
                logger.info("sauc close handshake: server replied code=%s (stream already finishing)",
                            data["_error"])
                self._closed.set()
                return

            if not self._started.is_set():
                if "_error" in data:
                    err = f"sauc code={data['_error']}: {str(data.get('message'))[:200]}"
                    self._error = err
                    self._fire_error(err)
                    self._closed.set()
                    return
                self._started.set()  # 首个正常响应（配置 ack）即建流成功
                continue
            if "_error" in data:
                # 音频包超时=会话被判死（长静音/残块卡保活时会出现）：服务端已
                # 结束本会话，静默重开一个即可，不打扰用户（2026-11-01 生产踩坑）
                if data["_error"] == _ERR_AUDIO_TIMEOUT:
                    logger.warning("sauc audio packet timeout (server ended session), "
                                   "will start a new session")
                    self._recv_dead.set()
                    return
                err = f"sauc code={data['_error']}: {str(data.get('message'))[:200]}"
                self._error = err
                self._fire_error(err)
                self._closed.set()
                return

            seq = data.get("_seq")
            flags = data.get("_flags") or 0
            # ⚠ 先分发再判结束：实测末个 definite 分句随 flags=0b0011（last）
            # 的同一帧到达，若先 continue 会整句丢掉（2026-11-01 回环踩坑）
            self._dispatch_result(data.get("result") or {})
            if isinstance(seq, int) and seq < 0 or flags & 0b0010:
                logger.info("sauc stream end marker (seq=%s flags=%s)", seq, flags)
                # 结束标记是服务端的最后一帧（末个定稿已随上面那次分发交出去）→
                # 叫醒 finish() 的等待。此前这里只打日志，finish 每次干等满 4 秒；
                # 而关流期间不许开新流，这几秒就是「开口了没字」。2026-12-12 对真
                # 服务端量 6 轮：标记在尾包后 0.43~0.59s 到，之后 0 个结果帧。
                self._closed.set()

    def _dispatch_result(self, result: dict[str, Any]) -> None:
        """下行分发（2026-11-01 协议实测重写）：

        火山每帧的 utterances 是**句级列表**且每帧重复携带（不是增量通知）：
          - definite=True 的句 = 定稿（按内容去重后 → on_sentence，
            type=0 语义；bg/ed 为该句毫秒区间）
          - 末位 definite=False 的句 = **句级** partial（→ on_partial，对齐
            "当前句累积全量"语义）
        result.text 是流级全量拼接（含已定稿部分）——**不喂转写队列**，
        旧实现把它当 partial 喂是层次错配：与定稿句双写 + 与队列的句级
        前缀假设冲突，是"同一句话重复两遍"的总根源（E2E 实测定位）。
        """
        utts = [
            u for u in (result.get("utterances") or [])
            if isinstance(u, dict) and (u.get("text") or "").strip()
        ]
        for u in utts:
            text = str(u["text"]).strip()
            if not u.get("definite"):
                continue
            if text in self._sent_sentences:
                continue  # 每帧重复携带的已定稿句
            self._sent_sentences.add(text)
            self._sent_order.append(text)
            while len(self._sent_order) > self._SENT_DEDUP_MAX:
                self._sent_sentences.discard(self._sent_order.popleft())
            bg = _ms(u.get("start_time"))
            if bg is None:
                bg = self._last_end_ms
            ed = _ms(u.get("end_time"))
            if ed is None or ed < bg:
                ed = bg
            # definite 取证（2026-11-07 跨句修订对齐升级前置）：修订重发
            # （含豆包重算分句的合并版）start_time 是否稳定决定能否按 key
            # 精确作废替换——稳定则升级按 key 模型，文本模糊对齐退为兜底。
            logger.info("sauc definite bg=%s ed=%s %r", bg, ed, text[:40])
            self._last_end_ms = ed
            if self._on_sentence:
                try:
                    self._on_sentence(text, bg, ed)
                except Exception:
                    logger.exception("sauc on_sentence callback failed")
        # 末位未定稿句 = 句级 partial（当前句累积全量）。
        # 带句 key（utterance start_time）：转写队列按 key 识别"同一句的
        # 修订版"（二遍识别两头改字时文本比对必失配→跨轮重发残余的根治）。
        if utts and not utts[-1].get("definite"):
            text = str(utts[-1]["text"]).strip()
            if text and text != self._last_partial:
                self._last_partial = text
                if self._on_partial:
                    key = _ms(utts[-1].get("start_time"))
                    if key is None:
                        # 与 definite 同一兜底（2026-12-11 15:53 双投案）：个别
                        # 连接服务端不给 utterance 时间戳。definite 侧一直回退
                        # 到上一句句尾，partial 侧却是 None——同一句的草稿和定稿
                        # 拿到两个不同的身份；草稿先被字停兜底投出后，迟到的
                        # 定稿（服务端改了首字）被队列当成新句再投一遍。
                        key = self._last_end_ms
                    try:
                        self._on_partial(text, key)
                    except TypeError:
                        self._on_partial(text)   # 兼容旧签名（key 缺省）
                    except Exception:
                        logger.exception("sauc on_partial callback failed")


