"""网页全双工语音会话：浏览器 PCM ⇄ 火山豆包流式 ASR ⇄ 实例事件。

设计（2026-10-28，spec：语音对话入口前端化）：
  - 转写与断句全部交给火山豆包 Seed-ASR 双向流式（volc_sauc.py）：partial
    推给浏览器做实时字幕，definite 确认句即断句点 → 注入目标实例。
  - 注入复用 voice_router.emit_segment_to_instance（perception_signal +
    reply_channel=voice），额外带 quick_first_reply 标记让唤醒首轮降档速答
    （scheduler/agent 侧消费）。
  - 回声闸门：小满的 TTS 播在本地扬声器，会被浏览器麦克风收回去转写成
    "假句子"。worker 播放时写 var/run/voice/tts_active_<iid> 标记（见
    voice_output._register_playback），本模块在注入前查标记——播放中确认句
    直接丢弃。打断场景（真人压过 TTS 说话）由 barge-in 停播 → 标记立即
    消失 → 句子照样注入。
  - 单槽位：同一时刻只允许一个网页语音会话（对齐 AudioSenseService 的
    _voice_session 惯例）；第二个连接收到 busy 后关闭。

模块分工（2026-12-06 语音栈重构 B2）：本模块只剩会话状态机与判定主干——
上行感知、打断/回声判定、静默期状态、Hub 装配。不碰会话状态的部分已搬进
voice/ 包：调参常量 voice.settings、转写队列 voice.transcript、降噪剥离判据
voice.ns、云端流的纯算术 voice.stream、静默期策略 voice.silent、交付门
voice.gates.deliver。发声线（voice_output）不 import 本模块，经 voice.ports
的播放端口找到 Hub；通道由调用方解析后传入，本模块不依赖 domain。

判定门（2026-12-06 语音栈重构 B3）：发言权（谁在说话）与四道门的判决在
voice.core——每个会话一个，事实与发言权同一把锁。本模块是它的会话适配器：
把发生的事逐点喂进去（_core_event），按判决执行动作（停播 / 不播 / 记账）。
开关 web_voice.gates：legacy = 只用旧门（纯旧行为）；shadow = 旧门照常
执行、新门同步算一遍只记分歧账；floor = 新门接管判定、旧门不再执行。

线程模型：feed_pcm 可从 aiohttp event loop 直接调（只入队，不阻塞）；
回调在 RTASR 接收线程里执行，下行推送由调用方注入的 push_client 负责
（routes 层用 loop.call_soon_threadsafe 编排回 event loop）。

下行 JSON 消息类型（voice_ws_routes.py 文档化，前端 voice-console 消费）：
  hello / partial / sentence / barge_in / echo_dropped / other_speaker /
  asr_error / event_sent(+text) / agent_step / thinking_delta / thinking_end /
  agent_reply / tts_segment / stop_tts / error
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable

from infrastructure.perception.config import PerceptionConfig
from infrastructure.perception.voice import core as voice_core
from infrastructure.perception.voice import (
    keywords, ns, rest_mode, silent, transcript, unanswered,
)
from infrastructure.perception.voice import settings as voice_settings
from infrastructure.perception.voice import stream as voice_stream
from infrastructure.perception.voice.gates import deliver

# 待机探测器懒构建的串行锁（会话单槽位；模块级即可，__new__ 测试替身免带字段）
_STANDBY_BUILD_LOCK = threading.Lock()

# 投出时等后台声纹结论的上限（秒）＝0：声纹不许占投递一步（12-23 实弹：等它的句子
# 1.1~1.6s，等满上限一半还是空名）。投出时算完就用、没算完就原样投；结论要在投出前
# 就绪，靠的是说话过程中实时判（拿开头那几秒就够了），不是靠投出那一刻等。
_TAG_FLUSH_WAIT_S = 0.0

# 判「是谁」时最多送多长的音频（字节）：8 秒。长句后半段对判人没有增益，只拖时间。
_TAG_PCM_MAX_BYTES = 8 * 32000

# 说话中持续判（2026-12-23 zhp「它一会算一次一会算一次……投递时取上一次算过的就好」）：
# 开口够 2 秒先判一刀，之后每 1.5 秒再判；每次只听最近 8 秒。认出「就是我」且
# 像度高出线一截 → 定论不再判。投出时取最近一次结论（一句话里早算过好几遍）。
_LIVE_TAG_FIRST_S = 2.0
_LIVE_TAG_STEP_S = 1.5
_LIVE_TAG_CONFIRM_GAP = 0.10
_LIVE_TAG_MAX_TRIES = 3      # 一句话最多判这么多刀（判不出就停手，别烧机器）

# 作废水位台账（2026-12-27 8ee54b1e「浩普一句好啦判死整条回复」案）：条目寿命
# 与上限。过期/超限淘汰见 _void_wm_prune——清理不许把当前有效水位一起清掉。
_VOID_WM_TTL_S = 300.0
_VOID_WM_MAX = 32


def _unknown_speaker() -> str:
    """说话人占位名（措辞单一来源=domain.contacts，2026-12-08 zhp：未知说话人→说话人）。

    会话层对 domain 层只许延迟 import（分层守卫 test_voice_ports）——占位名
    在运行期取，措辞改动不用碰本模块。"""
    from domain.contacts import UNKNOWN_SPEAKER_NAME
    return UNKNOWN_SPEAKER_NAME


def _report_alert(kind: str, message: str, instance_id: str = "") -> None:
    """上报告警中心（壳告警条可见面，2026-12-08 zhp：拦了/崩了必须告出来）。

    失败静默——告警绝不炸语音链路。基础设施层无分层顾虑（web_voice 顶层
    禁 import 的是 domain 层，observability 同属 infrastructure）。"""
    try:
        from infrastructure.observability.alerts import report_alert
        report_alert(kind, message, instance_id)
    except Exception:
        pass
from infrastructure.perception.voice.gates import echo
from infrastructure.perception.voice.gates import speak as speak_gate
from infrastructure.perception.voice.gates import stream as stream_gate
from infrastructure.perception.voice.ports import bind_playback_port

logger = logging.getLogger(__name__)


def tts_marker_path(instance_id: str) -> Path:
    """worker 播放 TTS 时写的标记文件路径（var/run/voice/tts_active_<iid>）。"""
    from infrastructure.config import get_project_root

    return get_project_root() / "var" / "run" / "voice" / f"tts_active_{instance_id}"


def is_tts_active(instance_id: str) -> bool:
    """目标实例的本地 TTS 是否正在播（标记存在且新鲜）。"""
    marker = tts_marker_path(instance_id)
    try:
        if not marker.exists():
            return False
        return (time.time() - marker.stat().st_mtime) < voice_settings.TTS_MARKER_MAX_AGE_S
    except OSError:
        return False


# 声纹注册照读文本（2026-11-07 zhp："一下子给一段话就好了"）：五句自然句
# 连成一段一次下发，不逐句——逐句下发+开始播报让用户干等，且逐句数 definite
# 会被 ASR 拆句/并句/转写出入卡住。完成判据=累计有效语音时长（bg→ed 区间），
# 转写内容不参与判据；读够也可面板手动点「完成」收口。
_ENROLL_TEXT = (
    "今天天气不错，适合出门走一走。我每天早上八点起床，先喝一杯温水。"
    "数字生命是我的伙伴，帮我打理日程和待办。声音是最自然的交互方式，"
    "说话比打字更轻松。今晚想尝试一道新菜，也许会有惊喜。"
)

def _reads_passage(text: str) -> bool:
    """这句像不像在读注册语段（2026-11-12 语段外话语不入档）。

    注册的定义=读 _ENROLL_TEXT——开场白/抱怨混进锚点会成为毒锚：10:13
    实证「哎，又要重新录一下声纹」入为首锚后，用户正常朗读句 sim=0.405
    被 0.60 质量闸整场误杀。判定=与语段的字符 bigram 重叠，宽松阈值——
    ASR 听错数字/个别字不卡进度（与完成判据「转写不参与判据」同精神：
    只筛语段外话语，不校对读得对不对）。"""
    t = re.sub(r"[，。！？、,.!?\s：:\"\"''（）()]", "", text or "")
    if len(t) < 4:
        return False
    p = re.sub(r"[，。！？、,.!?\s：:\"\"''（）()]", "", _ENROLL_TEXT)
    pb = {p[i:i + 2] for i in range(len(p) - 1)}
    tb = {t[i:i + 2] for i in range(len(t) - 1)}
    return len(pb & tb) >= max(2, min(len(tb), 6) // 2)


def _ring_kw(stream, ring_abs: int | None) -> dict:
    """feed() 的环坐标参数：流认这个口（accepts_ring_abs）且坐标已知才带。"""
    if ring_abs is not None and getattr(stream, "accepts_ring_abs", False):
        return {"ring_abs": ring_abs}
    return {}


def _feed_replay(stream, data: bytes, ring_abs: int | None = None) -> None:
    """引擎自己补送的音频进云流（开流/重开时补喂的回看、预滚、交棒）。

    标成「补送」而不是普通活帧：云端客户端的节拍闸只管壳侧进料，补送是一次性
    突发（待机唤醒的回看 3.4~3.6s），不过闸（2026-12-12 实锤：闸只放 3.1s，
    最新的 0.3~0.5s——检测器响之前 0.1s 到响之后 0.2~0.4s——被真丢，名字后面
    紧跟着说的字没了）。活帧（feed_pcm 里逐帧喂的那一路）照旧过节拍闸。

    流自己声明认不认这个口（accepts_replay，见 volc_sauc.VolcSaucStream）；
    不认的（本地档/别的 provider/替身）走普通 feed，行为同旧。ring_abs =
    data 首字节在采集环里的绝对字节位：流认环坐标口才带——真正发出去时据此
    对账云端位置（2026-12-17 切片根修，见 _slice_sentence_pcm）。"""
    if not data:
        return
    kw = _ring_kw(stream, ring_abs)
    if getattr(stream, "accepts_replay", False):
        stream.feed(data, replay=True, **kw)
    else:
        stream.feed(data)


class WebVoiceSession:
    """一个浏览器连接 = 一个会话：PCM 上行 → RTASR；字幕/状态下行。"""

    _next_token = 0

    # 判定门核心（2026-12-06 语音栈重构 B3）：__init__ 里建。类级缺省让未经
    # __init__ 的测试替身自然跳过所有钩子。
    _core: voice_core.VoiceCore | None = None
    _core_broken = False
    _gates = "legacy"        # web_voice.gates：legacy / shadow / floor（apply_settings 下发）
    # 四模式（2026-12-11 zhp 定共识：对话/聆听/待机/静音）里待机探测器与闲置档
    # 的状态。同样是类级缺省——未经 __init__ 的测试替身自然落到「无本地
    # 探测器 / 闲置档未加载」。__init__ 里逐项注释。
    _standby_kind: str | None = None        # 在位的待机探测器：kws / hotword；None=未构建或不可用
    _standby_ready: bool | None = None      # 探测器可用与否（探明一次；None=未探明）
    _kws = None                             # KwsDetector（kind=kws）
    _kws_broken = False                     # KWS 运行出错：本会话不再重建，降 hotword
    _kws_woke = False                       # 关键词已命中（已切对话态，云端接管转写）
    _kws_woke_at = 0.0                      # 命中时刻（唤醒句在途窗的起点）
    _kws_paused = False                     # 播报期暂停过检测 → 恢复时复位检测流
    _kws_verify_at = 0.0                    # 命中后的核对窗（>0=核对起点；0=不在核对）
    _kws_verify_cloud = False               # 核对期内云端流到过位（没到过=放行，不判拒）
    _kws_verify_live_from_abs: int | None = None   # 命中帧尾的环绝对位；之前都是回放/旧音频
    _kws_verify_rejected_at = 0.0          # 上一次核对否决的时刻（短时间内再次命中按命中放行）
    _kws_drain_until = 0.0                  # 核对否决后的排水窗终点（旧流尾包转写一律吞）
    _rest_persist: bool | None = None       # 选定的闲置档：True=待机 / False=聆听；None=未加载
    _rest_selected_at = 0.0                 # 聆听被选定的时刻（自动降待机的计时起点）
    _utt_times: deque[float] | None = None  # 转写成句的时刻（只留最近一个降档窗口）
    _unanswered: unanswered.Streak | None = None  # 未回复连击（None=未经 __init__ 的测试替身，不计数）
    # 影子对账（B1 播放对账 + B3 判定门分歧账；临时，B6 随旧核心删除）

    # 语音模式文案（payload.notes 的 mode 段→提示层，2026-10-29 挂机收音）
    MODE_NOTE_DIALOG = (
        # 2026-12-23 zhp 减法：行为纪律只留一处（event_types.yaml 的 note 定性），
        # mode 段只说「现在是什么场合」，不再重复「要不要回/怎么答」。
        "对方在通过语音和我交流（我的话会被念出来，要适合听）。"
    )
    MODE_NOTE_AMBIENT = (
        "挂机收音：对方在附近说话，不是每句都冲我来的。"
    )

    def __init__(
        self,
        instance_id: str,
        *,
        config: PerceptionConfig,
        push_client: Callable[[dict[str, Any]], None],
        barge_in_enabled: bool = True,
        ambient: bool = False,
        customer: str = "",
        channel: str = "",
    ) -> None:
        # 会话所有权令牌：hub 逐旧接管后，旧连接的 stop 不能误杀新会话
        WebVoiceSession._next_token += 1
        self.token = WebVoiceSession._next_token
        self.instance_id = instance_id
        # 通道挂载（2026-11-05 zhp：方向是"当前语音挂载/关联到哪个通道"——
        # 通道是联系人体系里的先在实体，会话建立时解析挂载；VAD/ASR/声纹/
        # 终断整条感知链路带着它）
        # 客户语音（2026-11-16 外部业务语音）：握手带 customer=<cid> 时语音
        # 直接挂到客户既有窗口通道 customer:{cid}（不带 _voice 后缀——客户
        # 页轮询只读这个窗口，语音/文字消息同窗合流；服务嘴 send_chat_message
        # 回同一 chat_id，出站落同一账本）。
        self.customer_id = (customer or "").strip()
        self.customer_name = ""
        # 通道由调用方解析后传入（应用层负责「语音挂到哪个通道」）——
        # 会话不自己解析，基础设施层不依赖 domain；缺省空串=没有挂载通道。
        self.channel_id = f"customer:{self.customer_id}" if self.customer_id else channel
        # 客户语音会话声纹门强制关（匿名客户无注册流程，开着只会误吞句——
        # 声纹门逐日吞句的历史教训；服务实例配置面可后开）
        self._vp_force_off = bool(self.customer_id)
        self.config = config
        self._push_client = push_client
        self.barge_in_enabled = barge_in_enabled
        # 指令式打断（2026-11-01）：点名判据 = 实例 persona 名（"小满"）
        self._agent_names = _persona_names(instance_id)
        # 挂机收音模式（zhp 2026-10-29）：回复是判断题不是义务，点名才说
        self.ambient = ambient
        self.started_at = time.time()
        self._sentences = 0
        self._dropped_echo = 0
        self._transcript_lines: list[str] = []
        self._transcript_path = (
            config and _transcript_file(instance_id)
        )
        # 打断（barge-in）状态：最近一次小满语音回复文本（partial 比对用）+
        # 已确认真人打断标记（放行下一句，绕过回声闸门）+ 低覆盖连击计数
        self._agent_recent_text = ""
        self._user_interrupted = False
        self._low_coverage_streak = 0
        # 播放响度遥测（回声门，2026-12-25 施工单）：前端上行 playback_level 的
        # 滚动窗 (ts, rms_dbfs, playing, muted)——能量门放宽的原料，见
        # _effective_gate_db。只攒证据不做判决。
        self._pb_level: deque[tuple[float, float, bool, bool]] = deque()
        # 语末聚合（2026-10-28 连续说话被劈成两条的修复）：成句先扣住，
        # hold 窗口内用户继续出字（新 partial/新句）就继续合并，真正停顿
        # 才把累积的句子合成一条消息注入——模型拿到的一定是完整一段话。
        self.sentence_hold_s = 1.2
        self._buf = transcript.UtteranceBuffer()      # 转写队列（推给模型=取走即移除）
        self._last_emit_at = 0.0            # 最近一次出队时刻（滞留取证基准）
        self._stuck_warned_at = 0.0         # 滞留 WARNING 限频
        self._step_turn_no = 0             # 输出轮次号（气泡↔执行过程跳转锚点）
        self._last_speech_at = 0.0
        self._last_gate_open_at = 0.0      # 声学门最后开启时刻（终断静默锚点，门开即归零）
        self._last_partial_text = ""
        self._last_partial_new_at = 0.0   # ASR 最近一次吐新字（asr_active 判据）
        self._partial_perf_n = 0            # [asr-perf] partial 计数
        self._last_partial_perf_at = 0.0    # [asr-perf] 上一个 partial 时刻
        self._first_partial_perf_at = 0.0   # [asr-perf] 首 partial 时刻（首字延迟基准）
        self._perf_provider = "volc_sauc"  # 会话 start_session 时回填实际 provider
        self._last_asr_activity_at = 0.0  # ASR 流最近活动（partial 新字/确认句都刷——静默强制出队判据）
        self._voice_epoch_at = time.time()  # 语音会话纪元（自动静默零活动兜底：模型从未落账也从开麦起算）
        # 对话活动锚：对话提交/关键词命中时刷新。2026-11-14 起退出自动静默
        # 基准（zhp 澄清触发条件=「模型 60s 未说话」，本人说话不续窗；实案：
        # 游戏解说声过声纹门被当人说话，锚被连续刷新令静默永不触发）。
        # 保留变量仅供观测日志与既有写点。
        self._last_dialogue_voice_at = self._voice_epoch_at
        # 注册成员说话锚（2026-12-24 zhp「如果能识别出来的人，等于已注册声纹人，那就
        # 没问题了」）：说话人标注认出这句是注册成员说的，_adopt_tag 记一刻；自动静默
        # 看门狗把它算进基准（_maybe_auto_silent）。跟上面那个「谁说话都刷」的对话
        # 活动锚不是一回事——只有认出的人才刷，所以 11-14 那个毛病它没有。
        self._member_spoke_at = 0.0
        # 本轮对话起点（状态机字段）：静默→对话唯一转移点 end_silent_period
        # 刷新，开局即对话=纪元。自动静默看门狗只读它，不关心是哪条路进的
        self._dialogue_entered_at = self._voice_epoch_at
        # 未回复连击（2026-12-26 zhp）：对话档里连续多少条语音事件本端没回。
        # 一个会话一份（=按实例）。别的线程也会来清这笔账（出站回流走 master 的
        # HTTP 处理线程），单独一把叶子锁，不跟 _lock 沾边。
        self._unanswered = unanswered.Streak()
        self._unanswered_lock = threading.Lock()
        self.asr_idle_s = 1.5             # 转写流静默超此值 → 立即出队送模型（最高优先级判据）
        # 分段投递（2026-11-01）：长叙述不等终断，积压够长遇自然停顿先送一段
        self._pending_speaker: str | None = None  # 当前队列归属的说话人（声纹 id；None=空）
        # 静默期（2026-11-02 zhp 设计）；唤醒词唯一词表=实例「唤醒词」
        # （perception.wake_words，2026-11-10 二次裁决与静默哨兵合体），
        # 经 _persona_names 第三源吸收进 _agent_names；模型不得自定义
        # （set_silent_period 不再收 keywords）
        self._silent_until = 0.0
        self._silent_buf: list[tuple[float, str]] = []
        self._silent_keywords: list[str] = self._load_silent_wake_keywords()

        # 「此刻在哪个闲置档」（2026-12-11 zhp 四模式）：静默期里 persist=True
        # =待机档（本地只听唤醒词，不转写不上云）/ False=聆听档（云端转写照常
        # 记录）。两档共同点=含唤醒词的那句才投递、投出即进对话；不在静默期
        # =对话档。「闲置后回哪一档」另记在 _rest_persist（类级缺省见上）。
        self._silent_persist = False
        self._last_agent_spoke_at = 0.0
        self._last_fast_lane_at = 0.0  # 最近快速道投递（对话惯性余温锚，2026-12-03 语音 lane）
        self._pending_speaker_att = False          # 归属段说话人是否在关注集合
        self._current_speaker_att = False          # 最近一句说话人是否在关注集合
        self._pending_speaker_label = _unknown_speaker()  # 显示名（主人/占位「说话人」/其他档案名）
        # 说话人标注（2026-12-18 zhp：每句标上是谁，只标不拦）——speaker_tag.judge 的结论
        # {"who": "me"/"other"/""（空=没标）, "score", "line", "n_ref", "label"}。
        # 标上了就把 _current/_pending_speaker_label 从占位换成名字，后面的路
        # （出队加前缀 / 落账 / 上屏）不用改。
        self._current_speaker_tag: dict = {}   # 最近一句的标注
        self._pending_speaker_tag: dict = {}   # 当前队列归属那一句的标注
        self._tag_no_profile_logged = False    # 「我的声音」还没建起来：每个会话只记一行
        # 停嘴时后台预判的结果（2026-12-23 草稿路补声纹）：{"bg", "tag", "at"}，
        # 投出时按开口起点认是不是同一段话；_tag_pre_th = 正在算的那个线程。
        self._tag_pre: dict = {}
        self._tag_pre_th: Any = None
        self._current_speaker_tag_at: float = 0.0   # 当前这条结论的判定时刻
        self._wait_trace_at: float = 0.0            # 「等的时候取证」上一行时刻（0.5s 一行）
        # 「字没变」钟（2026-12-23 zhp「都改」）：队列文本最后一次变化的时刻——新草稿字、
        # 或定稿改了字。定稿只是确认草稿不算。给「说完了」规则用（gates/deliver）。
        self._last_text_change_at = 0.0
        # 定稿路的声纹改后台算（同日）：流水号 / 线程 / 结果。后台线程只写结果，不碰别的。
        self._tag_def_seq = 0
        self._tag_def_th: Any = None
        self._tag_def_result: dict = {}
        self._tag_utter_gen = 0             # 「第几段话」：每投出一段加一；后台结论对不上代号就丢
        # 对照读数（同日）：云端认为最后一句结束的墙上时刻、它距定稿到达多久。
        self._cloud_end_wall = 0.0
        self._cloud_end_gap: float | None = None
        # 打断资格（2026-12-18 zhp「只有我的话能打断」）：小满正说着话时有人开口，这句话
        # 是不是我的——边说边判（speaker_tag.SpeechProbe）。一句话一个判官，按开口起点
        # （环内字节）认是不是同一句话。
        self._speech_probe: Any = None
        self._speech_probe_bg: int | None = None
        self._standby_rec: Any = None         # 待机录音（VAD 段落盘+段边界账），见 audio_sense.standby_rec
        self._voice_batch_q: Any = None       # 别人话攒批队列（voice_batch.BatchQueue，懒建）

        self._utterance_open = False      # 本轮 utterance 进行中（首句→终断 flush）
        self._last_loud_at = 0.0  # 能量门控：最近一次过门槛人声时刻
        # Silero VAD（2026-10-30 业界标准声学层）：人声帧级判定。
        # 可用时优先于能量门控，并接管语末计时刷新与 endpointing 快路。
        from infrastructure.perception.vad import SpeechVAD
        self._vad = SpeechVAD()
        # ── 降噪剥离前端（2026-12-03 zhp「剥离为空则不投递」）──────────
        # GTCRN(sherpa-onnx 同族) 分块剥离 + 调严 VAD(0.6/0.4s) 做第二意见，
        # 只作用于睡着期的开流决策（对话中零干预）；剥离只做判据，上云内容
        # 恒为原始音频（不冒剥离伪影影响识别准确率的险）。模型缺失=自动
        # 退回原路径。模式 env NS_GATE_MODE：shadow(缺省,只记分歧)/
        # enforce(剥离空不开流)/off。
        _denoiser = ns.init_denoiser()
        self._ns_gate = ns.DenoiseGate(
            _denoiser,
            SpeechVAD(threshold=0.6, min_speech_duration=0.4) if _denoiser else None,
        )
        self._ns_ghost_flag = False
        self._last_vad_speech_at = 0.0
        self._vad_speech_started_at = 0.0  # 本轮人声起点（动态断句窗口用）
        # 假打断恢复（2026-10-30）：_recovery_at>0 = 有待检查的恢复；
        # 基线快照用于判定"停播后用户是否真的继续说话了"
        self._recovery_at = 0.0
        self._recovery_baseline_partial = ""
        self._recovery_baseline_sentences = 0
        self._recovery_baseline_activity = 0
        self._sentence_total = 0
        self._interrupted_at_seq: int | None = None  # 浏览器回报的打断段号
        # 断点残局作废闸（2026-11-09 zhp）：同通道文字输入=用户视觉已覆盖
        # 全文→关闭断点投递资格（close_breakpoint）；新打断重新武装
        self._breakpoint_closed: bool = False
        # 日常标注保留环（2026-11-09 zhp 闭环）：话语级 PCM 内存 ring，
        # event_sent 带 aid → 前端 hover 标注（标注为某人/新建声纹）。
        # 红线：只留内存不落盘，会话 stop 即清；容量 10 段
        self._annotatables: dict[int, dict] = {}   # aid → {pcm, text, speaker, quality, at}
        self._next_aid: int = 0
        self._utt_pcm_chunks: list[bytes] = []   # 本 utterance 的句切片累积（flush 消费后清）
        # 话语存档（2026-12-17）：同一批句切片另攒一份给 utterance_archive（落账后
        # 连同行号交出去）。与声纹分支的 _utt_pcm_chunks 互不相干——声纹关着也攒。
        self._archive_chunks: list[bytes] = []
        # 声纹注册模式（2026-11-06 zhp"放到系统设置入口"）：>0=注册中剩几句。
        # 注册期句子只入档不进队列——agent 零打扰（口令触发已废除）。
        # _enroll_left 为注册中哨兵（>0=在录）；完成判据=累计时长 _enroll_have
        self._enroll_left: int = 0
        self._enroll_session_embs: list = []   # 本次录制会话内已吸收嵌入（同源校验只对它——老锚失配不挡新录）
        self._enroll_reject_streak: int = 0   # 质量闸连续疑句计数（3 连疑=真混入外人→中止）
        self._enroll_offp_streak: int = 0    # 语段外连续计数（5 连=疑似 ASR 环境性失灵→降级放行）
        self._enroll_target: str | None = None
        self._enroll_label: str = ""
        self._enroll_pending_fresh: bool = False   # 重录缺省=添席不清锚（2026-11-12 zhp「没成功就不要丢」）
        self._enroll_have: float = 0.0
        self._enroll_started_at: float = 0.0
        # TTS 回声基准（2026-11-01）：最近一次推送的 TTS 音频声纹嵌入——
        # _on_sentence 先和它比，同一把声音 = 回声直接丢（文本覆盖率拦不住
        # 意译碎片，声纹门禁对未注册声音放行——两个都堵不死，这个堵得死）
        self._tts_echo_embed: Any = None
        self._tts_echo_at = 0.0
        # 声纹已匹配注册真人 → 跳过一切回声门（2026-11-01 顺序反转修复）
        self._voiceprint_matched = False
        # 轮次链路计时（2026-10-30 zhp：只算"输入→直接回话出声"，工具干活单列）
        self._turn_timing: dict[str, Any] | None = None
        self._work_s = 0.0            # 本轮工具干活累计（不计入链路）
        self._tool_busy_at: float | None = None
        self._timing_emit_at = 0.0    # 收表延迟：等"实际起播"回报最多 1.5s
        self._timing_push_lock = threading.Lock()  # 收表原子性（起播回报线程 vs flush 线程竞态防重）
        self._flush_thread: threading.Thread | None = None
        # 最近一次浏览器播放信号时间（段间合成间隙防标记闪断，见 _on_sentence）
        self._last_playback_signal_at = 0.0
        self._last_tts_sent_at = 0.0      # 最近一次 TTS 段下发时刻（壳模式回声窗）
        # 壳串播队列播完点估计（2026-11-11「打断不生效」根修）：壳把段排队
        # 串播——13 段 4s 发完、播 65s，而标记(30s)/发送窗(9s)/说话锚(20s)
        # 全按发送时刻起算，播放尾段是判定死区（21:44 实证：播到一半说话，
        # partial 门 is_tts_active 已过期、definite 停播 _echo_recent_now
        # 静默跳过=打断不生效）。每段下发时累计 max(当前,上段播完点)+时长
        # +1s，判定层用它当"播放中"真源（精确值待壳上报 playback_state）。
        self._shell_queue_end_at = 0.0
        # 播报期能量门（2026-12-12 回声专项，见 _playback_energy_frame）：当前开着的
        # 播报窗的账（None=没开窗）；窗结束留一行对账后清
        self._pb_eg: dict[str, float] | None = None
        self._pb_eg_line_off_logged = False
        self._pb_eg_broken = False   # 第二票出过错 → 本会话停用（退回只凭 Silero）
        # 实时配置（hub 注入）
        self.ambient = False
        self._mode_note_override = ""
        self.tts_rate = "+0%"
        self._sens = dict(voice_settings.SENSITIVITY_PRESETS["mid"])
        self._debug_events: list[dict[str, Any]] = []
        # 已 flush 的完整 utterance 日志（listen_more 工具的等待基准）
        self._utterance_log: list[tuple[int, str]] = []
        self._utterance_seq = 0
        # PCM 环形缓冲（声纹切片用）：RTASR 的 bg/ed 毫秒时间戳 → 环切本句音频
        self._pcm_ring = bytearray()       # 最近 ~120 秒
        # 唤醒分流门状态（2026-12-03 zhp「常听+三分流」P1：云端前声学分闸）
        self._noise_rms = 0.0              # 底噪基线（VAD 静音帧 EMA 慢适应）
        self._noise_seen = False
        self._utt_rms_sum = 0.0            # 本轮人声 RMS 累计（判定材料）
        self._utt_rms_n = 0
        self._wake_gate_blocked = False    # 本轮被判"不突出"（新轮首个人声帧复位）
        self._wake_gate_decided = False    # 本轮已出过判定（日志只记一次）
        self._quiet_run_n = 0              # 连续静音帧计数（≥60≈1s 判轮末收尾）
        self._pcm_dropped = 0              # 环首之前已丢弃的总字节数
        self._pcm_ring_start_ms = 0.0      # 环首对应的会话内毫秒偏移
        # 流连接音频零点（环绝对字节）：definite bg/ed 的零点=本连接首个喂入
        # 字节，不是采集起点——懒流重开带环账回放，零点随连接漂移，切片必须
        # 按锚对账（2026-11-14 声纹两头抖根修）
        self._stream_zero_ring_byte: int | None = None
        self._stream_zero_conn: object | None = None   # 零点归属的连接（换连接重锚）
        self._stream_zero_epoch: int | None = None     # 零点归属的连接纪元（内部重连重锚）
        # 预滚缓冲（2026-11-01 zhp ⑤：首句"喂小满"→"这张"= VAD 门开延迟导致
        # 音频前截断）。门控关闭期间攒最近 ~400ms PCM，门开瞬间先补喂——
        # ASR 从句首听到句尾，专名不再丢头字。
        self._preroll = bytearray()
        self._gate_open = False
        # 当前云流已拿到的最新环字节位（环绝对坐标，活喂/门开补喂/重开回放/
        # 就地回放都推进；摘流换流置 None）。门开瞬间用它算「门关窗被按住的
        # 跨度」起点——那段音频没进过这条流，补喂不会双送（2026-12-26 掐头根修）。
        self._stream_fed_hi_abs: int | None = None
        # 抢话抑制（2026-11-09 zhp 需求1+2 定稿）：用户说话中 agent TTS 一律
        # 不出声（文字产出不受限），被扣段文本记账、随下一条用户话提交带出。
        self._vad_is_user: bool | None = None   # 最近 VAD 人声帧的声纹判定缓存（True/False/None=判不了）
        self._vp_cluster = False                # 多人区分测试开关（apply_settings 下发）
        self._vp_tmp: dict[str, dict] = {}      # 临时聚类池：tid→{emb(list),label,n}
        self._vp_tmp_n = 0
        self._utt_matched_id = ""               # 本 utterance 命中的注册档案 id（标注自动负样用）
        self._interrupted_agent_text: list[str] = []   # 被扣段文本（有界）
        # ── 断流缝零丢失（2026-11-10 zhp 设计"人声锚+环账回放"）──────────
        # 关流只发生在 ≥10s 确认静音后；断流期录音环照录（永不丢），VAD 标出
        # 重开前首次人声的环内字节位，重开时从"人声起点-1.2s 余量"回放。
        # 隔着 10s 确认静音，回放几何上碰不到已转写内容 → 零重复零丢失。
        # （2026-12-03 实证：打断/STUCK 会在说话中拆流，上述前提不成立——
        #   14:05 一秒三气泡=回放重转写已投递音频。以下区间账本补上账。）
        self._closed_onset_ring_pos: int | None = None  # 断流期首次人声环内字节位（None=未记录）
        # ── 唤醒交棒（2026-12-10 zhp 定稿：这就是一个「换 ASR」）──────────
        # 唯一队列：本地 ASR 与云端 ASR 先后向同一个转写队列写字——绝不
        # 并行、绝不做文本过滤。时序（zhp「输入唤醒词，然后去进行断句；
        # 等他下一次投递完之后，你再切更好的 ASR」）：
        #   ① 待机期本地命中唤醒词 = 命中标记（不投递、不开云）；
        #   ② 本地解码器继续转，句尾静音收口（0.8s）= 断句——唤醒句**整句**
        #      在这一刻投进唯一队列（一次投递，不拆不裁）；
        #   ③ 投完即换 ASR：切点=环尾、探针 rearm、开云流——云端只收收口
        #      点之后的音频，唤醒句一个字节不给云（零重叠零重复），第二句
        #      起全部走云端（更好的 ASR）。待机 persist 档不换（应完继续
        #      待机，本地就是它的 ASR）。
        # 不做任何文本过滤（zhp「你不应该做任何过滤」）：重叠在结构上不
        # 存在，就不需要前缀裁剪/重转判重这类补丁。
        # waiting=命中后等收口；cut_abs=(环绝对位, 时刻)，10s 时效。
        self._handoff_waiting = False
        self._handoff_cut_abs: tuple[int, float] | None = None
        self._closed_onset_ring_pos = None
        # ── 区间账本（2026-12-03 zhp 三原则：投递即消费/只有一条线/没有补丁）──
        # 坐标=环绝对位（_pcm_dropped+环内偏移，跨流死亡连续）。已消费水位
        # _consumed_abs_hi 之前的音频=已投递或明确不入转写，三道口同查一本账：
        # 回放入口只喂水位之后（E5）；definite 区间全落水位前=已消费内容
        # 重识别，不入队（E4）；交付即推进水位（E7）。模式 env
        # ASR_LEDGER_MODE：enforce(缺省,12-10 转正)/shadow(只记不动手)/off。
        self._consumed_abs_hi = 0
        # ⚠ 12-10 漏话案定谳（zhp「ASR 总是漏话」）：E7 原实现把交付时水位
        # 推进到「ASR 已听位」——「投递上一句的那一刻，下一句已在说」的连续
        # 对话场景，下一句区间被标成已消费，definite 到达即连环判旧丢弃
        # （15:02~15:04 实账连丢 10+ 条，含「小满你听到我的话就先回答我」）。
        # 「听过」≠「投过」。修=水位只由已投递 definite 自身区间推进（在途
        # 记账，投出那一刻转正）；旧 _asr_heard_abs 听位字段随之退役（禁手
        # 窗/取证实际消费的是 _last_asr_activity_at，听位状态无人读）。
        # 在途待投 definite 的最高区间末位（通过判旧闸入队的才记；投出即
        # 转正为水位并清零——echo gate 丢的/silent-skip 的不转正，宁重复
        # 不丢失，重出仍有文本级对齐网兜底）。
        self._ledger_pending_ed = 0
        # 恢复禁手窗：STUCK 滞留 / 带锚重开时开窗——正规补转写在途期，
        # ASR停吐兜底不交半句（14:05 :56/:58 两次兜底双交实锤）；窗口过
        # 仍可兜底（半句也比丢字强）。窗 3s 且同回合一次（19:15 长独白
        # 丢字实锤：STUCK 每 3s 续窗=无限禁言=不成句内容永久丢失）。
        self._retranscribe_until = 0.0
        self._stuck_ban_used = False   # 本回合禁手已用过（definite 到/带锚重开复位）
        self._vad_true_run_ms: float = 0.0    # 连续 VAD 人声帧累计毫秒（开口武装去抖材料）
        self._held_tts: list[tuple[bytes, str, int, float, float]] = []  # 抢话扣住待放的 TTS（wav,text,seq,reply_ts,held_at；有界，停嘴补播）
        try:   # 扣住硬上限档位（TTS_HOLD_CAP_S，0=禁用；2026-12-06 见 voice_settings.TTS_HOLD_CAP_S_DEFAULT 注）
            self._tts_hold_cap_s = float(os.getenv("TTS_HOLD_CAP_S", "") or voice_settings.TTS_HOLD_CAP_S_DEFAULT)
        except ValueError:
            self._tts_hold_cap_s = voice_settings.TTS_HOLD_CAP_S_DEFAULT
        self._playback_stopped_at: tuple[int, str, float] | None = None   # 壳回报的打断位置
        self._playback_stopped_seq_seen: int | None = None   # 已入账的打断段号（同号幂等闸，2026-12-25）
        self._last_submit_ts = 0.0   # 最近一次用户话提交时刻
        # 旧回复作废水位（2026-11-09 zhp"整段未播"根修）：armed（回复开始生成）
        # 早于它的回复=旧尾巴，作废。分界=**用户本轮开口时刻**而非提交时刻——
        # 打断唤醒的新回复 armed 于提交之前（打断即唤醒、提交要等成句），按
        # 提交算会把整条新回复误当旧尾巴拦光（18:0x 实证"下一段整段未播放"）。
        self._void_reply_ts = 0.0
        # 最近一次语音提交（flush）时刻：开口观测的"提交后幽灵开口"嫌疑标记
        self._last_flush_at = 0.0
        # （下发排序已退役 2026-11-09：保序职责搬到 voice_output 发送端 outbox，
        # master 收到即有序，收货点只做判定）
        # 云端流按需开/断（2026-11-08 省计费刀）：流 None=静音断流态
        # 判定门核心（B3）：事实与发言权同一把锁，只出判决。判定门模式与关键词
        # 由 apply_settings 下发（hub 建会话后立即调）；此前缺省 = 旧门。
        self._settings: dict[str, Any] = {}
        self._core = voice_core.VoiceCore(
            voice_core.CoreParams(keywords=self._floor_keywords(),
                                  barge_in=bool(barge_in_enabled)),
        )
        self._stream_lock = threading.Lock()   # 流换血（重开赋值/断流摘除/stop 收尾）互斥
        self._stream_creating = False          # 重开/断流线程在飞（唯一在飞闸）
        self._stopped = False                  # stop() 落定（防 stop 与重开竞态复活流）
        self._cloud_lazy = False               # 云端档置 True：流生命周期跟人声走
        self._session_start = time.time()
        # 思考流缓冲（2026-10-30 zhp：执行过程要看到"他在想什么"）：
        # agent.py 的 SSE reasoning 增量逐 token 到达，攒批下行防刷屏
        self._think_buf = ""
        self._think_last_at = 0.0

        # 流式 ASR（唯一通道，实例 app.yaml perception.stream_asr.provider）：
        #   volc_sauc → 火山豆包 Seed-ASR 双向流式（凭据=TTS 同一把豆包
        #   API Key（perception.doubao.api_key；单钥匙收口 2026-12-12；
        #   2026-11-05 讯飞全线下线，zhp 拍板）
        _provider = (getattr(config, "stream_asr_provider", "") or "volc_sauc").strip().lower()
        # 纠错映射已废弃（2026-11-05 zhp：热词库是唯一增强机制，不做 A 问题
        # 改 B 的替换表）；专有名词识别走 asr_hotwords / stream_asr_hotword_id。
        self._stream_hotword_id = getattr(config, "stream_asr_hotword_id", "")
        # 节拍闸档位（voice_sense.yaml perception.stream.pace_mode）——显式
        # 配置优先于 env ASR_PACE_MODE；off/shadow/enforce 之外的空值归
        # volc_sauc._pace_mode 落缺省 enforce（见其 docstring）
        self._stream_pace_mode = str(getattr(config, "stream_asr_pace_mode", "") or "")
        if _provider not in {"", "volc", "volc_sauc", "doubao", "sensevoice"}:
            raise RuntimeError(f"未知的流式 ASR provider：{_provider}（volc_sauc / sensevoice）")
        # 打断范围三档 + 应用默认静默待机（2026-11-06 zhp 两项拍板）
        self._barge_scope = (getattr(config, "barge_in_scope", "") or "user").strip().lower()
        if self._barge_scope not in {"user", "registered", "anyone"}:
            self._barge_scope = "user"
        self._local_asr_stream = None
        self._local_finalize_inflight = False   # 转写 worker 在跑（tick 不叠发）
        # 待机本地闸（2026-12-09 zhp 拍板切流）：待机期人声不上云，攒本地
        # SenseVoice 分段转写，命中唤醒词→本地文本直接投递（文本交接）+
        # 开流接后续。懒构建见 _standby_local_active；False=已探明不可用
        # （防每帧重探）。
        self._standby_local_asr = None
        self._standby_seg = None
        # 真流式探针（热词档专用，2026-12-09 zhp「ASR 一秒都不能卡」）：
        # 帧进即解，partial 含唤醒词当下交棒；状态全在 StandbyStreamProbe
        # 内聚（与攒段档 Segmenter 同构），会话只持接线引用
        self._standby_probe = None
        # 待机本地投递与云流 reader 回调共用 _on_sentence 的互斥（毫秒级
        # 串行——两线程并发动队列/声纹状态会互踩）
        self._sentence_gate_lock = threading.Lock()
        if _provider == "sensevoice":
            # 本地 ASR（2026-11-07 三档产品，zhp"开源版免费好用"）：零凭据零外发，
            # 终断后整段转写（无 partial 草稿——说完直接出全文），下游 on_sentence
            # 零改动（队列/声纹/分段/注入全复用）。模型未下载 → 会话能开但无转写
            #（前端报错提示），不 raise 防止选了档没下模型把语音入口搞死。
            from infrastructure.perception.local_speech import get_local_asr, get_local_stream

            self._local_asr = get_local_asr()
            self._stream = get_local_stream(self)
            self._local_asr_stream = self._stream
            self._doubao_ready = False
            if not self._local_asr.available():
                logger.warning("sensevoice 模型未下载——本会话无转写，请到设置页下载")
        else:
            from infrastructure.perception.voice_output import _doubao_tts3_key

            self._doubao_ready = bool(_doubao_tts3_key(instance_id))
            # ── 按需开流（2026-11-08 zhp"静音也在烧 ASR token"拍板落地）：
            # 云端流不再常驻——豆包时长版按送入音频计费，流常驻时 volc_sauc
            # 的 4s 合成静音保活帧静默期照发=照计费（挂一天聆听 ≈24 元，其中
            # ~95% 是静音）。流生命周期跟人声走：首个 VAD 命中才 start
            # （preroll 补句头，握手期帧照攒），静默超 settings.STREAM_IDLE_CLOSE_S
            # 主动 finish。会话打开即开流改成命中即开，凭据闸保留存在性检查
            # fail fast（握手失败延到首个人声，走 asr_error 报页面）。
            self._cloud_lazy = True
            self._stream = None

    # ── ASR 日预算阀（2026-12-03 zhp「怎么避免这个大量的消耗」）─────────────
    # 懒开流（11-08）省掉的是常驻静音保活；省不掉的是"门一直开"——内置麦
    # 收办公室环境人声/会议时 VAD 频频命中，流≈全天在线照计费（12-02 事故：
    # 2524 句/4300+ VAD→当晚配额打满 403）。预算阀=当日云端流累计开分钟数
    # 上限（豆包时长版按送入音频计费：记的是真正发上云端的音频时长，见
    # _asr_budget_tick）：超限补开器拒开（当日休眠），跨日自动恢复；本地 sensevoice
    # 档零计费不设闸。已在飞的流不受影响，等自然静默关流收尾。结构层正解=
    # KWS 本地待机唤醒（零 ASR，待机档已落地）。
    # 预算值 ASR_DAILY_BUDGET_MIN（分钟，缺省 0=关闭——上限只是兜底逃生口
    # 不咬正常使用；真正的消耗控制归机制=开闸判据，见 12-03 方案）。

    def _asr_budget_path(self):
        from infrastructure.config import get_instance_data_dir

        return get_instance_data_dir() / "asr_budget.json"

    def _asr_budget_limit(self) -> float:
        # 缺省 0=关闭（2026-12-03 zhp「不要加这种限制」：上限兜底不得咬到
        # 正常使用，真正的控制归机制=开闸判据；此阀仅显式设 env 才生效）。
        try:
            return float(os.getenv("ASR_DAILY_BUDGET_MIN") or 0)
        except ValueError:
            return 0.0

    def _asr_budget_state(self) -> dict:
        import datetime as _dt

        today = _dt.date.today().isoformat()
        try:
            st = json.loads(self._asr_budget_path().read_text(encoding="utf-8"))
        except Exception:
            st = {}
        if not isinstance(st, dict) or st.get("date") != today:
            st = {"date": today, "minutes": 0.0, "notified": False}
        return st

    def _asr_budget_save(self, st: dict) -> None:
        try:
            self._asr_budget_path().write_text(
                json.dumps(st, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    def _asr_budget_add(self, minutes: float) -> None:
        st = self._asr_budget_state()
        st["minutes"] = round(float(st.get("minutes", 0.0)) + minutes, 2)
        self._asr_budget_save(st)

    def _asr_budget_exceeded(self) -> bool:
        limit = self._asr_budget_limit()
        if limit <= 0:
            return False   # ≤0=关闸
        return float(self._asr_budget_state().get("minutes", 0.0)) >= limit

    def _asr_budget_sleep_notice(self) -> None:
        """超限一次性通知（asr_error 气泡；notified 落盘防重发）。"""
        st = self._asr_budget_state()
        if st.get("notified"):
            return
        st["notified"] = True
        self._asr_budget_save(st)
        self._push({"type": "asr_error", "message": (
            f"今日语音时长预算（{int(self._asr_budget_limit())} 分钟）已用尽，"
            "云端 ASR 进入休眠，明天自动恢复；可用 ASR_DAILY_BUDGET_MIN 调整")})

    def _asr_budget_tick(self) -> None:
        """记账拍（挂 _flush_tick 30s 心跳同拍）：按**真正发上云端的音频时长**记
        （流对象自己数的 fed_seconds，32 字节=1 毫秒）——豆包时长版按送入音频计费。

        此前按「流开着」记（30s 一笔 0.5 分钟）：那时流只在说话时开，开着≈在喂。
        对话档不关流（2026-12-11）后流可以空挂十几分钟，只有 4s 一个 100ms 的
        静音保活包——再按开流时间记会多算几十倍。这个闸是兜底逃生口，口径错了
        就是正常使用被误停一天。换了流（坏流摘掉重开/闲置关后再开）从新流的
        读数起算：旧流最后一拍之后的音频不记（最多漏 30s 一小段，宁少勿多）。"""
        stream = getattr(self, "_stream", None)
        if not self._cloud_lazy or stream is None:
            return
        fed = float(getattr(stream, "fed_seconds", 0.0))
        if getattr(self, "_asr_budget_stream", None) is not stream:
            self._asr_budget_stream = stream
            self._asr_budget_fed0 = fed
        delta = max(0.0, fed - getattr(self, "_asr_budget_fed0", 0.0))
        if delta <= 0.0:
            return
        self._asr_budget_fed0 = fed
        self._asr_budget_add(delta / 60.0)

    def _new_cloud_stream(self):
        """新建云端 ASR 流（volc_sauc）——按需开流的重开路径复用同一构造。"""
        from infrastructure.perception.voice_output import _doubao_tts3_key

        from infrastructure.perception.volc_sauc import VolcSaucStream

        return VolcSaucStream(
            api_key=_doubao_tts3_key(self.instance_id),
            on_partial=self._on_partial,
            on_sentence=self._on_sentence,
            on_error=self._on_stream_error,
            hotword_id=self._stream_hotword_id,
            pace_mode=self._stream_pace_mode,
        )

    # ── 生命周期 ────────────────────────────────────────────────────────────

    def start(self, silent_intent: str | None = None) -> bool:
        if self._cloud_lazy:
            # 懒开流：会话期不 start，首个人声命中才开（见 __init__ 注释）。
            # 凭据缺失照旧 fail fast（原来靠 start 握手失败，前移为存在性检查）
            if not self._doubao_ready:
                return False
        elif not self._stream.start():
            return False
        self._last_speech_at = time.time()
        self._flush_thread = threading.Thread(
            target=self._flush_loop, name="voice-utterance-flush", daemon=True
        )
        self._flush_thread.start()
        # 后台预加载声纹模型（71MB ONNX 首次加载 ~1s；不预加载会在
        # 首句成句时阻塞 RTASR 接收线程导致超时断连）
        threading.Thread(
            target=self._prewarm_voiceprint, name="voice-vp-prewarm", daemon=True
        ).start()
        # 说话人标注开着 → 后台先把「我的声音」建好（标过的「是我」每句提一次
        # 声纹，不能等首句成句时在成句线程里做）。
        try:
            from infrastructure.perception import speaker_tag

            if not getattr(self, "_vp_force_off", False) and speaker_tag.enabled():
                threading.Thread(
                    target=speaker_tag.prewarm, args=(self.instance_id,),
                    name="voice-speaker-tag-prewarm", daemon=True,
                ).start()
        except Exception:
            logger.debug("speaker tag prewarm skipped", exc_info=True)
        # 应用打开默认静默待机（2026-11-06 zhp）：ASR+TTS（豆包单钥匙共用）
        # 已配且开关开 → 语音会话一建立即静默待机。说话只收集不插话，喊
        # 名字/关键词才唤醒；退出=agent 显式 end / 关掉设置开关。
        self._apply_startup_silent_intent(silent_intent)
        return True

    def _apply_startup_silent_intent(self, silent_intent: str | None) -> None:
        """会话建立时的闲置档意图（2026-11-09 双勾+自动待机根修，zhp 实证
        "点了对话自动变成待机"）。

        前端握手显式带 mode（/internal/voice/ws?mode=）——**用户点击是唯一
        事实源**：点"对话"绝不进待机，此前引擎无条件自动待机覆盖选择即本 bug
        根因一。意图缺省=不进闲置档（11-09 zhp 拍板："打开即聆听"是冗余配置
        已删——初始状态就是关闭的，后续由前端恢复上次状态）。
        带了意图=页面恢复的上次收音状态，即人选的闲置档（silent=聆听 /
        persist=待机）：顺势记为选定闲置档（2026-12-11），对话闲置后回它。"""
        if silent_intent in ("silent", "persist"):
            if not self._in_silent():
                self.enter_silent_period(
                    minutes=0, keywords=None, reason="人类手动设置",
                    persist=(silent_intent == "persist"),
                    rest=(silent_intent == "persist"),
                )

    @staticmethod
    def _prewarm_voiceprint() -> None:
        try:
            from infrastructure.perception.voiceprint import _get_extractor
            _get_extractor()
        except Exception:
            pass

    def _recheck_mixed(self, tag: dict) -> dict:
        """「混」的修正按这一刻她是不是在播报再判一次（预算/后台判得早一小会儿，
        真正用上的那一刻以现在的播报状态为准）。"""
        from infrastructure.perception import speaker_tag

        if (
            tag.get("who") == speaker_tag.OTHER
            and (tag.get("score") or 0) >= speaker_tag.PLAYBACK_MAYBE_ME
            and (is_tts_active(self.instance_id) or self._tts_echo_suspect())
        ):
            # 她播报的余音混在这句话里（像度到不了线但明显高于纯回声）：不冤
            # 标成「其他说话人」，按实情标「混」——zhp 手工标注的同款词
            # （2026-12-19 早实弹：他在麦前的话混着播报余音，0.538~0.549
            # 差 0.012 没过线，被冤标成了别人）。
            return {**tag, "who": "mixed", "label": speaker_tag.MIXED_SPEAKER_NAME}
        return tag

    def _log_tag(self, tag: dict, note: str = "") -> dict:
        """一条标注结论记一行（标上了才记：谁 / 像度 / 线 / 参考了几句，不带正文）。
        note 追加在行尾，说明这一刀是在哪儿判的。"""
        if not tag.get("who"):
            return tag
        if tag["who"] == "mixed":
            logger.info(
                "web-voice speaker tag: mixed (her TTS residue in this sentence)"
                " score=%s line=%s n_ref=%s%s",
                tag.get("score"), tag.get("line"), tag.get("n_ref"), note,
            )
        else:
            logger.info(
                "web-voice speaker tag: who=%s score=%s line=%s n_ref=%s%s",
                tag["who"], tag.get("score"), tag.get("line"), tag.get("n_ref"), note,
            )
        return tag

    def _tag_from_pcm(self, pcm: bytes | None, *, log: bool = True) -> dict | None:
        """判这段音频是谁说的 → 标注结论（判不了 who 为空）；出错返回 None。
        不改会话状态——主线程和后台预判线程共用同一把尺。log=False 只给后台
        预判用：一句话里每次停顿都会预判一遍，日志留到真正用上的那一刻再记。"""
        try:
            from infrastructure.perception import speaker_tag

            tag = speaker_tag.judge(self.instance_id, pcm)
        except Exception:
            logger.warning("web-voice speaker tag failed", exc_info=True)
            return None
        tag = self._recheck_mixed(tag)
        if log:
            self._log_tag(tag)
        return tag

    def _adopt_tag(self, tag: dict, *, carried: bool = False) -> None:
        """把一条标注结论记到当前这句上：标上了就把显示名从占位换成名字。

        认出是注册成员说的 → 顺手记「注册成员说话」的时刻（自动静默看门狗用）。
        carried=True 是「这句没判出来、照抄上一句的」——不是这句话的认领，不记：
        它能一路沿用下去，拿来当她不必回待机的依据不牢。"""
        from infrastructure.perception import speaker_tag

        self._current_speaker_tag = tag
        self._current_speaker_tag_at = time.time()      # 这条结论是哪一刻判的（投出时认「是不是这段话的」）
        if tag.get("who") == speaker_tag.ME and not carried:
            self._member_spoke_at = time.time()
        if tag.get("who") and tag.get("who") != "mixed":
            # 沿用基准（2026-12-23 zhp：0.5 秒内判不出来就沿用上回）。「混」不参与
            # 沿用——那是「这一句掺了播报余音」，不是说话人身份。
            self._last_confident_tag = dict(tag)
            self._last_confident_at = time.time()
        if tag.get("who"):
            self._current_speaker_label = tag["label"]
        elif tag.get("why") == "no_profile":
            if not self._tag_no_profile_logged:
                self._tag_no_profile_logged = True
                logger.info("web-voice speaker tag: no profile yet "
                            "(needs %d+ sentences labeled me in the archive)",
                            speaker_tag.MIN_REF)
        else:
            logger.debug("web-voice speaker tag: undecidable (%s)", tag.get("why"))

    def _tag_speaker(self, pcm: bytes | None) -> None:
        """说话人标注（2026-12-18 zhp：每句标上是谁，只标不拦）：结论记在
        _current_speaker_tag，标上了就把显示名从占位换成名字。只加不改——
        不碰任何门、不碰 is_user；标注出错等于没标。日志：标上了每句一行；
        「我的声音」还没建起来每个会话提醒一次；太短/提不出声纹只记 debug。"""
        tag = self._tag_from_pcm(pcm)
        if tag is not None:
            self._adopt_tag(tag)

    def _pending_utterance_pcm(self, max_bytes: int = 960000) -> bytes | None:
        """队列里在等的这段话的音频：从最早一句的开口到环尾（现在）。对不上账、
        已被环缓淘汰、不到半秒 → None（判不了）。"""
        try:
            bg = self._buf.pending_bg()
            ring = self._pcm_ring
            if bg is None or not ring:
                return None
            for _ in range(2):
                dropped = self._pcm_dropped
                start_b = bg - dropped
                end_b = len(ring)
                if start_b < 0 or end_b - start_b < 16000:
                    return None
                if end_b - start_b > max_bytes:
                    start_b = end_b - max_bytes
                pcm = bytes(ring[start_b:end_b])
                if self._pcm_dropped == dropped:   # 切的当口环没被裁：位置作数
                    return pcm                      # （预判线程和主线程同时在动环，被裁了就重切一次）
            return None
        except Exception:
            return None

    def _live_tag_tick(self) -> None:
        """说话中持续判「是谁」：开口够 2 秒判一刀，之后每 1.5 秒一刀，只听最近
        8 秒（2026-12-23 zhp「一句话里你又不是没算过，投递时用上一次的结果就好」）。

        全在后台线程，绝不占帧路径、绝不占投递：投出时只取最近一次的结论。
        认出「就是我」且像度高 → 定论停判；一直判不出/判成别人则继续（可能是
        旁人接话，也可能是播报余音，投出时 _recheck_mixed 还会再修一次）。
        """
        if not self._speaker_tag_on():
            return
        now = time.time()
        start = getattr(self, "_live_tag_utt_start", 0.0)
        if not start:
            self._live_tag_utt_start = now      # 这一段开口的时刻（帧路径进来给的）
            return
        if now - start < _LIVE_TAG_FIRST_S:
            return
        if now - getattr(self, "_live_tag_at", 0.0) < _LIVE_TAG_STEP_S:
            return
        res = getattr(self, "_live_tag_result", None) or {}
        if res.get("who") and res.get("score", 0.0) >= res.get("line", 0.55) + _LIVE_TAG_CONFIRM_GAP:
            return                               # 已经认定了：不再算
        th = getattr(self, "_live_tag_th", None)
        if th is not None and th.is_alive():
            return                               # 上一刀还没算完（提声纹一次只跑一个）
        if int(getattr(self, "_live_tag_tries", 0)) >= _LIVE_TAG_MAX_TRIES:
            return                               # 这句已经判过几刀没结论：停手
        # 必须从「这句话开口」起取音频：取不到（还不知道开口在哪 = 队列里没它的字）
        # 就不判——拿环尾那 8 秒去判，判的多半是开口前的静音，结论恒为「别人」
        # （2026-12-23 17:00 实弹：连判 15 刀全是 other）。
        pcm = self._pending_utterance_pcm(max_bytes=_TAG_PCM_MAX_BYTES) or b""
        if not pcm:
            return
        self._live_tag_at = now
        self._live_tag_tries = int(getattr(self, "_live_tag_tries", 0)) + 1

        def _run(pcm: bytes = pcm) -> None:
            t0 = time.perf_counter()
            tag = self._tag_from_pcm(pcm, log=False)
            logger.info("web-voice speaker tag bg: kind=live took=%.0fms audio=%.1fs who=%s",
                        (time.perf_counter() - t0) * 1000, len(pcm) / 32000.0,
                        (tag or {}).get("who") or "-")
            if tag and tag.get("who"):
                self._live_tag_result = dict(tag, at=time.time())

        try:
            th = threading.Thread(target=_run, name="voice-speaker-tag-live", daemon=True)
            self._live_tag_th = th
            th.start()
        except Exception:
            logger.debug("speaker tag live skipped", exc_info=True)

    def _fresh_live(self, started: float) -> dict | None:
        """说话中算好的最新结论，且算的是这段话。

        认「属于这段话」的两个参照都行（取更宽松的那个）：本段开口的时刻
        （说话中判就是这一段里做的——草稿可能比它晚到队列，拿队列时刻认会把
        它误判成上一段的）、或这段话开始等的时刻。另加一条硬线：不能早于上次
        投出——那是上一段的话。"""
        res = getattr(self, "_live_tag_result", None) or {}
        at = float(res.get("at") or 0.0)
        if not at or at < float(getattr(self, "_last_flush_at", 0.0) or 0.0):
            return None
        utt = float(getattr(self, "_live_tag_utt_start", 0.0) or 0.0)
        if at < max(utt, 0.0) and at < float(started or 0.0):
            return None
        if not res.get("who"):
            return None
        return dict(res)

    def _pre_tag_speaker(self) -> None:
        """停嘴静默满 0.25s 就在后台先把「这段话是谁说的」算出来：提一次声纹
        60~120ms，而投递最早也要静默满 0.5s——算在等待里，不占投递（2026-12-23
        zhp「语音场景几十毫秒都是优化空间」）。投出时同一句的结果在就用，不在
        才现算（_flush_pending）。后台线程只写 _tag_pre，不碰会话别的状态。"""
        try:
            if not self._speaker_tag_on() or not self._buf.pending_content():
                return
            bg = self._buf.pending_bg()
            # 只取最近 8 秒（2026-12-23 zhp「占比越长越慢」）：离线量过他标过的
            # 25 句长话，只取末尾 8/6/4 秒判定一句都没变，耗时降到 1/2~1/4。
            # 24~30 秒整段送进去正是后台刀跑到 2.7 秒的原因（机器忙时更久）。
            pcm = self._pending_utterance_pcm(max_bytes=_TAG_PCM_MAX_BYTES)
            if bg is None or not pcm:
                return
            th = getattr(self, "_tag_pre_th", None)
            if th is not None and th.is_alive():
                return
            if self._bg_tag_for_this_utterance():
                return                             # 定稿路已经在后台算这段话：不另起一刀（两刀同时算只会互相拖慢）

            def _run(pcm: bytes = pcm, bg: int = bg) -> None:
                t0 = time.perf_counter()
                tag = self._tag_from_pcm(pcm, log=False)
                logger.info("web-voice speaker tag bg: kind=pre took=%.0fms audio=%.1fs who=%s",
                            (time.perf_counter() - t0) * 1000, len(pcm) / 32000.0,
                            (tag or {}).get("who") or "-")
                if tag:
                    self._tag_pre = {"bg": bg, "tag": tag, "at": time.time()}

            th = threading.Thread(target=_run, name="voice-speaker-tag-pre", daemon=True)
            self._tag_pre_th = th
            th.start()
        except Exception:
            logger.debug("speaker tag precompute skipped", exc_info=True)

    def _fresh_pre(self, started: float) -> dict | None:
        """停嘴时预算过、且算的是这段话（判定时刻 ≥ 这段话开始等的时刻）的结果。
        按时间认、不按开口起点认：定稿到达时云端会微调句子起点，按起点认
        真机 0 次命中。没有 → None。"""
        pre = getattr(self, "_tag_pre", None) or {}
        at = float(pre.get("at") or 0)
        # 「算的是这段话」按两个参照认：这段话开始等之后，或上次投出之后
        # （2026-12-23 实弹：长句中途投过一次 → first_pending_at 重置，前面
        # 刚算好的结论被当成上一段的扔掉，投出时又现算一遍，中位 717ms）。
        since = max(float(started or 0.0), float(getattr(self, "_last_flush_at", 0.0) or 0.0))
        if not at or at < since:
            return None
        return dict(pre.get("tag") or {}) or None

    def _bg_tags_busy(self) -> bool:
        """后台还有声纹刀在算（定稿路的 / 停嘴预算的）。"""
        return any(th is not None and th.is_alive()
                   for th in (getattr(self, "_tag_def_th", None), getattr(self, "_tag_pre_th", None)))

    def _bg_tag_for_this_utterance(self) -> bool:
        """定稿路的后台那一刀是不是正在算现在队里这段话（代号对得上）且还没算完。"""
        th = getattr(self, "_tag_def_th", None)
        return bool(th is not None and th.is_alive()
                    and getattr(self, "_tag_def_gen", -1) == getattr(self, "_tag_utter_gen", 0))

    def _wait_bg_tags(self, timeout: float) -> None:
        """后台还有一刀在算（定稿路的 / 停嘴预算的）：等它出结果——它算的就是
        这段话，重算要排在它后面再花一遍。等到或到点，把结果记上。"""
        end = time.perf_counter() + timeout
        for attr in ("_tag_def_th", "_tag_pre_th"):
            th = getattr(self, attr, None)
            if th is None or not th.is_alive():
                continue
            left = end - time.perf_counter()
            if left <= 0:
                break
            th.join(timeout=left)
        self._adopt_bg_tag()

    def _adopt_bg_tag(self) -> None:
        """定稿路后台判完的声纹记到当前句和这段话上（主线程做；后台线程只写
        _tag_def_result）。结果只认最新一句的（流水号对得上）、且是这段话的（代号
        对得上：每投出一段换代），用过即清。时刻记「记上的那一刻」——不能记开算
        那一刻：定稿路的声纹开算在这句话进队列之前，比「这段话从何时开始等」还早，
        投出时会被当成上一段的结论扔掉重算。"""
        res = getattr(self, "_tag_def_result", None)
        if not res or res.get("seq") != getattr(self, "_tag_def_seq", 0):
            return
        self._tag_def_result = {}
        # 作废水位台账按句 ID 回填（2026-12-27 8ee54b1e）：先于 gen 检查——gen
        # 只挡「结论记到这段话上」（utterance 级不许飘到下一段话），句级 who 是
        # 这句自己的声纹事实，段换代挡不着它；ID 对不上/已清理由 backfill 自己丢。
        self._void_wm_backfill(res.get("sid"), res.get("tag"))
        if res.get("gen", 0) != getattr(self, "_tag_utter_gen", 0):
            return                                 # 那段话已经投出去了：结论不许飘到下一段话上
        tag = res.get("tag")
        if not tag:
            return
        tag = self._recheck_mixed(tag)
        self._adopt_tag(tag)                       # 判定时刻=记上的那一刻（_adopt_tag 里记）
        self._log_tag(tag, " (judged in background)")
        # 这句还在队里没投出、这段话还没有结论 → 它就是这段话的结论（投出时直接用）
        if tag.get("who") and self._buf.has_unflushed() \
                and not (self._pending_speaker_tag or {}).get("who"):
            self._pending_speaker_tag = dict(tag)
            self._pending_speaker_label = tag["label"]

    def _tag_definite(self, pcm: bytes | None) -> None:
        """定稿到达处取「这句是谁说的」（2026-12-23 zhp「都改」：声纹不再排在入队
        前面）。此前这里当场提一次声纹，按句子长短占 40~400ms，定稿要等它算完
        才进队列——定稿来得晚的那几句就把投出往后推了（真机实测 0.06~0.40s）。
        三级：
          ① 这段话停嘴时后台预算过（_pre_tag_speaker）→ 直接用，零成本；
          ② 这刻没人等这个结论做决定 → 后台线程判这句自己的音频，判完由主线程
             记到当前句/这段话上（_adopt_bg_tag），投出时取用；
          ③ 有人等（要判「换人了没有」；静默期哨兵马上要拼名字）→ 当场判（同以前）。"""
        try:
            # 前一句还在后台算、队里有它没投出：先把它判完的结果记上——不然判不出「换人了没有」
            th = getattr(self, "_tag_def_th", None)
            if th is not None and th.is_alive() and self._buf.has_unflushed():
                th.join(timeout=0.3)
            self._adopt_bg_tag()
            sid = getattr(self, "_void_wm_pending_sid", None)   # 本句抬水位发的句号（_void_wm_raise）
            self._void_wm_pending_sid = None                    # 一次认领：结论回来按 ID 回填，不许串到下一句
            self._tag_def_seq += 1                 # 结果只认最新一句的
            self._tag_def_result = {}
            if not pcm:
                self._tag_speaker(pcm)             # 没音频可判 = 判不了，照旧记一笔
                self._void_wm_backfill(sid, getattr(self, "_current_speaker_tag", {}))
                return
            started = float(getattr(self._buf, "first_pending_at", 0.0) or 0.0)
            pre = self._fresh_pre(started)
            if pre is not None:
                tag = self._recheck_mixed(pre)
                self._adopt_tag(tag)
                self._log_tag(tag, " (judged at speech end)")
                self._void_wm_backfill(sid, tag)
                return
            need_now = self._buf.has_unflushed() or self._in_silent()
            if need_now:
                # 队里还有上一句没投：要判「换人了没有」（前后两句标成两个人就得分开送），
                # 这个结论必须在这句进队列之前有 → 当场判（同以前）；静默期哨兵马上要拼名字，同理
                self._tag_speaker(pcm)
                self._void_wm_backfill(sid, getattr(self, "_current_speaker_tag", {}))
                return
            pre_th = getattr(self, "_tag_pre_th", None)
            if pre_th is not None and pre_th.is_alive():
                return                             # 停嘴预算正在算这段话：不另起一刀（两刀同时算只会互相拖慢）
            seq, gen = self._tag_def_seq, self._tag_utter_gen
            self._tag_def_gen = gen                # 这一刀算的是哪一段话（投出换代后它的结果作废）

            def _run(pcm: bytes = pcm, seq: int = seq, gen: int = gen,
                     sid: str | None = sid) -> None:
                t0 = time.perf_counter()
                try:
                    tag = self._tag_from_pcm(pcm, log=False)
                except Exception:
                    tag = None
                logger.info("web-voice speaker tag bg: kind=def took=%.0fms audio=%.1fs who=%s",
                            (time.perf_counter() - t0) * 1000, len(pcm) / 32000.0,
                            (tag or {}).get("who") or "-")
                if seq == self._tag_def_seq:      # 后面没来新的定稿才写：旧一句的结论不许盖掉新一句的
                    self._tag_def_result = {"seq": seq, "tag": tag, "gen": gen,
                                            "sid": sid}   # 句号随结论走：作废水位台账按 ID 回填（8ee54b1e）

            th = threading.Thread(target=_run, name="voice-speaker-tag-def", daemon=True)
            self._tag_def_th = th
            th.start()
        except Exception:
            logger.debug("speaker tag (definite) failed", exc_info=True)
            self._tag_speaker(pcm)                 # 兜底回到老路：宁可多花一次，不能没标

    def _tag_pending_for_flush(self, label: str) -> tuple[str, dict]:
        """投出前补「这句话是谁说的」（2026-12-23）：这段话还没有结论才进来
        （草稿先投；或定稿路的声纹在后台还没记上）。三级取用，前两级不花时间：
          ① 定稿路刚为这段话判过（当场判的 / 后台判完已记上）→ 用那次结论；
          ② 停嘴时后台预算过（_pre_tag_speaker）→ 用它；
          ③ 都没有才现算（提一次声纹，压在投递路上——兜底，不常见）。
        「是不是这段话的」按时间认（判定时刻 ≥ 这段话开始等的时刻）。只标不拦：
        判不出来就原样投。"""
        try:
            if label != _unknown_speaker() or not self._speaker_tag_on():
                return label, {}
            t0 = time.perf_counter()
            started = float(getattr(self._buf, "first_pending_at", 0.0) or 0.0)   # 这段话从何时开始在等

            def _current() -> dict | None:
                cur = self._current_speaker_tag
                if started and cur.get("who") and getattr(self, "_current_speaker_tag_at", 0.0) >= started:
                    return dict(cur)
                return None

            self._adopt_bg_tag()                   # 定稿路后台判完了的：先记上
            tag = _current()
            if tag is not None:
                logger.info("web-voice speaker tag at flush: source=definite took=%.0fms",
                            (time.perf_counter() - t0) * 1000)
                return str(tag["label"]), tag
            live = self._fresh_live(started)
            if live is not None:
                self._adopt_tag(live)
                logger.info("web-voice speaker tag at flush: source=live took=%.0fms",
                            (time.perf_counter() - t0) * 1000)
                return str(live["label"]), live
            pre = self._fresh_pre(started)
            if pre is None:
                # 后台还有刀在算（定稿路的 / 停嘴预算的）：只等它、不另起一刀——它算的就是这段话，
                # 再算一刀要排在它后面再花一遍（13:56:48 实弹：等 0.5s 没等到又现算，共 932ms）。
                # 分小段等：哪刀先完先用哪刀。到上限还没完 = 原样投，不现算。
                deadline = time.perf_counter() + _TAG_FLUSH_WAIT_S
                while True:
                    left = deadline - time.perf_counter()
                    if left <= 0 or not self._bg_tags_busy():
                        break
                    self._wait_bg_tags(min(0.2, left))
                    tag = _current()
                    if tag is not None:
                        logger.info("web-voice speaker tag at flush: source=definite took=%.0fms",
                                    (time.perf_counter() - t0) * 1000)
                        return str(tag["label"]), tag
                    pre = self._fresh_pre(started)
                    if pre is not None:
                        break
                if self._bg_tags_busy():
                    logger.info("web-voice speaker tag at flush: source=gave-up took=%.0fms",
                                (time.perf_counter() - t0) * 1000)
                    return label, {}             # 等到头了还在算：这段话原样投，不占投递
            if pre is not None:
                tag, src = self._recheck_mixed(pre), "speech-end"
                self._log_tag(tag, " (judged at speech end)")
            else:
                # ③ 都没有：绝不现算（2026-12-23 zhp「绝不串着它……差那么一点
                # 影响非常大」）。沿用上一句的结论——他定的口径：「0.5 秒之内
                # 没判出来就认为跟上回上一个保持一致」。实弹证据：这一支当天跑了
                # 17/17 次、中位 717ms、最大 2505ms，就是那一两秒延迟的全部来源。
                last = getattr(self, "_last_confident_tag", None) or {}
                if last.get("who"):
                    tag, src = dict(last), "carry"
                    self._log_tag(tag, " (carried from the previous sentence)")
                else:
                    tag, src = None, "none"
            if not tag:
                logger.info("web-voice speaker tag at flush: source=%s took=%.0fms", src,
                            (time.perf_counter() - t0) * 1000)
                return label, {}
            self._adopt_tag(tag, carried=(src == "carry"))
            logger.info("web-voice speaker tag at flush: source=%s took=%.0fms", src,
                        (time.perf_counter() - t0) * 1000)
            if not tag.get("who"):
                return label, {}
            return str(tag["label"]), dict(tag)
        except Exception as exc:
            logger.warning("web-voice speaker tag (flush) failed: %s", type(exc).__name__)
            return label, {}

    def _pending_text(self) -> str:
        """队列里在等的文字（剥标点）——只用来比「定稿进队前后字有没有变」。"""
        return self._buf._strip(self._buf.pending_preview()) or ""

    def _sentence_abs(self, ms: int | None) -> int | None:
        """云端时间轴上的毫秒位置 → 采集环绝对字节位（句子身份的唯一来源）。

        2026-12-23 zhp「我明显是新说的一句话，不可能会有坐标差」——此前入队
        用的是「零点 + 毫秒×32」的直换算，而云端位置与采集时间只在「这条连接
        以来没漏过帧」时才成正比：播报期/静音期门关着的帧不上云，一跳帧整条
        坐标就整体偏早，偏进旧账的已投区间里 → 新话被判成「重复」丢掉。
        切片（_slice_sentence_pcm / _utterance_pcm_now）早就按流自己的账
        （ring_abs_at）对账了，入队却还在直换算：两套坐标 = 对不上。
        现在统一走这里：流认账就按账，不认账（本地档/替身）才退回直换算；
        对不上账返回 None（宁可不带坐标，也不编一个错的去撞旧账）。"""
        if ms is None:
            return None          # 0 是合法位置（连接第一毫秒），不能当「没有」
        stream = self._stream
        mapper = (stream.ring_abs_at
                  if getattr(stream, "accepts_ring_abs", False) is True else None)
        if mapper is not None:
            try:
                return mapper(int(ms))
            except Exception:
                logger.warning("web-voice coord map failed", exc_info=True)
                return None
        zero = self._stream_zero_ring_byte
        if zero is None:
            return None
        return zero + int(ms * 32)

    def _note_cloud_end(self, ed_ms: int | None) -> None:
        """对照读数（2026-12-23 zhp「都改」）：云端认为这句话结束在哪一刻（墙上时间）。
        用来量「VAD 认定的最后一丝人声，比云端认的句子结束晚多久」——修后 9 句
        读数显示最后等的都是声学钟、云端的字早停了 0.7~1.3s，分不清是尾音被
        当成人声还是云端草稿滞后，就差这一对照。上行是挑着发的，云端的毫秒
        位置得按流自己的账（ring_abs_at）对回采集环才作数；对不上账 → 不记。"""
        try:
            stream = getattr(self, "_stream", None)
            mapper = (stream.ring_abs_at
                      if getattr(stream, "accepts_ring_abs", False) is True else None)
            end_abs = mapper(int(ed_ms)) if (mapper is not None and ed_ms) else None
            if end_abs is None:
                self._cloud_end_gap = None
                return
            ring_now = self._pcm_dropped + len(self._pcm_ring)
            gap = max(0.0, (ring_now - end_abs) / 32000.0)   # 16k × 16bit 单声道 = 每秒 32000 字节
            self._cloud_end_wall = time.time() - gap
            self._cloud_end_gap = gap
        except Exception:
            self._cloud_end_gap = None

    def _speaker_tag_on(self) -> bool:
        """说话人标注那条线在管「是谁」：旧声纹关着（系统配置关 / 环境变量）、不是客户
        匿名会话（那种会话一律不认人）、开关开着。"""
        from infrastructure.perception import speaker_tag

        return ((bool(os.getenv("DL_VOICEPRINT_OFF")) or _voiceprint_disabled_by_cfg())
                and not getattr(self, "_vp_force_off", False) and speaker_tag.enabled())

    def _batch_queue(self) -> Any:
        """攒批队列（懒建）：合条出口回到本投递口——重入闸保证直通不攒回去。

        合并文本：每条进来时已带「某说话人：」前缀，合条只留第一条的前缀，
        后续各条剥掉（一条消息里多句话，不是一串重复的抬头）。
        """
        if getattr(self, "_voice_batch_q", None) is None:
            from infrastructure.perception.voice_batch import BatchQueue

            def merge(held: list[dict]) -> dict:
                label = str(held[0].get("speaker_label") or "")
                prefix = f"{label}：" if label else ""
                parts: list[str] = []
                for h in held:
                    t = str(h.get("text") or "").strip()
                    if prefix and t.startswith(prefix):
                        t = t[len(prefix):]
                    if t:
                        parts.append(t)
                return {"text": (prefix + "\n".join(parts)) if parts else ""}

            self._voice_batch_q = BatchQueue(lambda kw: self._emit_to_instance(**kw),
                                             merge=merge)
        return self._voice_batch_q

    def _voice_batch_offer(self, text: str, speaker_tag: dict | None, **rest: Any) -> bool:
        """攒批口：True=这句已攒下（调用方别再送）。只攒「确定认不出」的话；
        说话人标注没在管「是谁」= 整条旁路（分不出类就一个都不攒）。绝不抛。"""
        from infrastructure.perception import speaker_tag as st_mod, voice_batch

        if not voice_batch.on(self.instance_id) or not self._speaker_tag_on():
            return False
        verdict = voice_batch.classify(speaker_tag)
        if verdict is None:
            verdict = voice_batch.UNKNOWN   # 判不了（太短/提不出声纹）按「认不出」兜
        named = bool(text) and bool(self._interrupt_triggered(text))
        return self._batch_queue().offer(verdict, named=named,
                                         kwargs={"text": text,
                                                 "speaker_tag": speaker_tag, **rest})

    def set_binary_push(self, fn: Callable[[bytes], None]) -> None:
        """注入二进制下行通道（routes 层提供，音频走 WS binary 帧）。"""
        self._push_binary = fn

    def _core_event(self, method: str, *args: Any, **kwargs: Any) -> Any:
        """把发生的事喂给判定门核心，返回它的判决（shadow / floor 才有核心在跑）。

        shadow 模式下判决只用来对账（旧门照常执行）；floor 模式下调用方按
        判决执行动作。核心出错：停用核心并退回旧门——返回 None，调用方按
        "没有新门意见"走旧路。新门宁可失效，不能让语音主链哑火。
        """
        if self._gates == "legacy" or self._core is None or self._core_broken:
            return None
        try:
            before = self._core.holder
            result = getattr(self._core, method)(*args, **kwargs)
            after = self._core.holder
        except Exception:
            self._core_broken = True
            logger.warning("voice core disabled after error (falling back to legacy gates)",
                           exc_info=True)
            return None
        # 发言权交接留痕（floor 模式）：谁→谁、由哪件事触发。判「她这时候为什么
        # 不说话 / 为什么被打断」时，这是时间线上唯一的依据——此前只有打断和
        # 让位两种结果有日志，交接本身没有（2026-12-06 日志清点）。
        if self._gates == "floor" and after is not before:
            logger.info("voice floor: %s -> %s (%s)", before.value, after.value, method)
        return result

    @property
    def floor_active(self) -> bool:
        """发言权模型的门正在接管判定（floor 模式且核心未出错）。"""
        return (self._gates == "floor" and self._core is not None
                and not self._core_broken)

    @property
    def gates_mode(self) -> str:
        """当前判定门模式：legacy / shadow / floor。"""
        return self._gates

    def _floor_keywords(self) -> tuple[str, ...]:
        """让对方不满字数也拿到发言权的额外关键词：叫停词表 + 实例名。
        喊停词是内建的（floor.qualifies），不在这里配。"""
        words = list(self._configured_interrupt_words()) + list(self._agent_names)
        return tuple(dict.fromkeys(w for w in words if w))

    def _other_allowed(self, text: str = "", *, bg_ms: int | None = None, ed_ms: int | None = None,
                       bg_abs: int | None = None, final: bool = False) -> bool:
        """对方这次说话有没有资格拿发言权；小满正拿着发言权时 = 能不能打断她。

        任何人可打断 → 有。旧声纹开着 → 归旧声纹（明确不是关注的人才算没有，判不了 = 有）。
        旧声纹关着（2026-12-06 起）→ 走说话人标注那条线（2026-12-18 zhp「只有我的话能
        打断」）：小满没拿着发言权时不判、有资格（谁说话她照样等）；她正说着才问「这句
        话是不是我」——边说边判：是我 / 判不了 → 有；不是我 / 还没判出来 → 没有。
        喊停、叫停词、点名不受声纹管（zhp 2026-12-18：谁说都算）。
        text = 这次转写；bg_ms/ed_ms/bg_abs = 这句话的区间（成句时 final=True、带整句区间）。"""
        if self._barge_scope == "anyone":
            return True
        if not self._speaker_tag_on():
            return self._speaker_is_user_now() is not False
        if text and self._interrupt_triggered(text):
            return True
        from infrastructure.perception.voice.floor import Holder

        if self._core is None or self._core.holder is not Holder.AGENT:
            return True
        return self._speech_is_mine(bg_ms=bg_ms, ed_ms=ed_ms, bg_abs=bg_abs, final=final) is not False

    def _speech_is_mine(self, *, bg_ms: int | None = None, ed_ms: int | None = None,
                        bg_abs: int | None = None, final: bool = False) -> bool | None:
        """这句话（从开口到现在 / 说完了的整句）是不是我说的——打断资格的事实来源
        （speaker_tag.SpeechProbe，边说边判）。True 我 / False 不是我或还没判出来 /
        None 判不了。一句话一个判官，按开口起点（环内字节）认是不是同一句话；对不上
        起点、取不到音频 = 判不了。绝不抛：判不了就放行，和没有这道门一样。"""
        try:
            from infrastructure.perception import speaker_tag

            if bg_abs is None:
                return None
            probe, start = self._speech_probe, self._speech_probe_bg
            if probe is None or start is None or abs(bg_abs - start) > 16000:   # 起点差半秒以上 = 另一句话
                probe = self._speech_probe = speaker_tag.SpeechProbe()
                self._speech_probe_bg = bg_abs
            pcm = (self._slice_sentence_pcm(bg_ms, ed_ms, max_bytes=960000) if final
                   else self._utterance_pcm_now(bg_ms))
            if pcm is None:
                logger.debug("web-voice barge gate: no audio for this utterance → allowed")
                return None
            verdict = probe.feed(self.instance_id, pcm, final=final)
            if verdict is None:
                # 判不了（还没建起「我的声音」/ 说完了还不够长 / 出错）：保守放行
                logger.log(logging.INFO if final else logging.DEBUG,
                           "web-voice barge gate: cannot judge this utterance → allowed")
            if verdict == speaker_tag.OTHER:
                score = getattr(probe, "last_score", None)
                if score is not None and score >= speaker_tag.PLAYBACK_MAYBE_ME:
                    # 她播报的余音混在话里：像度到不了 0.55 但明显高于纯回声
                    # → 算「可能是我」，放行（灰区见 speaker_tag.PLAYBACK_MAYBE_ME）。
                    logger.info("web-voice barge gate: mixed voice score=%.3f ≥ %s → maybe me, allow",
                                score, speaker_tag.PLAYBACK_MAYBE_ME)
                    return None
            return {speaker_tag.ME: True, speaker_tag.OTHER: False, speaker_tag.PENDING: False}.get(verdict)
        except Exception:
            logger.warning("web-voice barge gate failed → allowed", exc_info=True)
            return None

    def _utterance_pcm_now(self, bg_ms: int | None) -> bytes | None:
        """这句话从开口到「现在」的环内音频（边说边判用）：起点按 bg 对账（同
        _slice_sentence_pcm），终点取环尾。才开口不到半秒 → b""（还不够判，等下一份）；
        对不上账 → None（这句话判不了）。"""
        if bg_ms is None:
            return None
        stream = self._stream
        mapper = stream.ring_abs_at if getattr(stream, "accepts_ring_abs", False) is True else None
        if mapper is not None:
            start_abs = mapper(bg_ms)
        elif self._stream_zero_ring_byte is not None:
            start_abs = self._stream_zero_ring_byte + int(bg_ms * 32)
        else:
            return None
        if start_abs is None:
            return None
        start_b, end_b = start_abs - self._pcm_dropped, len(self._pcm_ring)
        if end_b - start_b < 16000:
            return b""
        return bytes(self._pcm_ring[max(start_b, end_b - 960000):end_b])

    def _speaker_allowed_cached(self) -> bool:
        """同上，但只读声纹缓存的现成结论、不触发新计算（shadow 模式用：
        新门对账不能反过来搅动旧门的声纹状态）。缓存不新鲜 = 判不了 = 有资格。"""
        if self._barge_scope == "anyone" or time.time() - self._barge_vp_at >= 0.6:
            return True
        return self._barge_vp_user is not False

    def _floor_interrupt(self, text: str, *, reason: str) -> None:
        """按打断门的判决执行：停播、清未播的段、作废这条回复。不续播。

        作废水位抬到此刻：打断唤起的新回复在这之后才 armed，不受影响；
        正在飞的那条回复的其余段（含还没合成完的）全部不出声。
        """
        try:
            from infrastructure.perception.voice_output import (
                arm_cut_signal, stop_playback,
            )

            stop_playback(instance_id=self.instance_id)
            arm_cut_signal(self.instance_id, ttl_s=voice_settings.INTERRUPT_CUT_TTL_S)
        except Exception:
            logger.debug("floor interrupt stop failed", exc_info=True)
        self._void_reply_ts = max(self._void_reply_ts, time.time())
        self._cancel_recovery()
        logger.info("web-voice floor interrupt (%s): %r", reason, text[:40])
        self.debug_log("interrupt", reason=reason, text=text[:30])
        # 线上格式与旧门一致：只有喊停指令带 stop_command 键
        event = {"type": "barge_in", "partial": text}
        if reason == "stop-command":
            event["stop_command"] = True
        self._push(event)

    def push_tts_under_floor(self, wav_bytes: bytes, text: str, seq: int,
                             reply_ts: float) -> bool | None:
        """插话失败门（发言权模型）：一段语音要起播的那一刻看发言权。

        对方拿着发言权 → 不播（YIELD）：文本记进"没播出去的话"，随对方
        下一句话提交带给小满；这条回复其余段作废。不排队、不补播。
        2026-12-11 zhp：只有「有转写、未提交」才舍弃；只听到声音、还没
        转出字 → 直接播（原 play_wait_s 起播等待已退役）。

        返回 None = 核心出错，调用方落回旧门的收货裁决。
        """
        verdict = self.speak_floor_verdict(text, seq, reply_ts)
        if verdict is None:
            return None
        if not verdict:
            return False
        return self.push_tts_audio(wav_bytes, text, seq)

    def other_holds_floor(self) -> bool | None:
        """对方此刻是否拿着发言权（=小满此刻开口会被让位）。只读。

        给发送前的裁决用（2026-12-12）：判据与播报收货门同一个来源——发言权
        模型（对方拿着发言权=这一轮有转写、还没提交），所以「发得出去却播不
        出来」在发送前就拦得住。不带让位记账/作废/切断信号那些副作用。
        None = 发言权模型没在接管（legacy/shadow 门，或核心出错）。
        """
        if not self.floor_active:
            return None
        decision = self._core_event("speak_decision")
        return None if decision is None else decision is speak_gate.Decision.YIELD

    def speak_floor_verdict(self, text: str, seq: int,
                            reply_ts: float) -> bool | None:
        """插话失败门的纯判定（B4 流式：首片裁决不带音频，整段口共用同一份）。

        返回 True=可播；False=让位/作废（让位记账、作废水位、切断信号等
        副作用在判定点发生，与 push_tts_under_floor 逐字一致）；
        None=核心出错，调用方落回旧门。
        """
        if self._core is None:
            return None
        if reply_ts and reply_ts < self._void_reply_ts:
            # 被作废的回复尾巴（打断 / 让位之后才合成完的段）。逐 seq 打出
            # reply_ts 与作废水位（2026-12-27 证据链补齐：与 voice_output 的
            # armed 行、TTS stream blocked 行、held drop 行同字段对账——此前
            # floor 出口只记 seq+text，armed 到底断没断只能靠推断）
            logger.info(
                "web tts stale-reply verdict seq=%s reply_ts=%.2f < void=%.2f",
                seq, reply_ts, self._void_reply_ts,
            )
            self._yield_tts(text, "stale reply tail", seq)
            return False
        decision = self._core_event("speak_decision")
        if decision is None:
            return None
        if decision is speak_gate.Decision.YIELD:
            self._yield_tts(text, "other holds the floor", seq)
            self._void_reply_ts = max(self._void_reply_ts, time.time())
            try:
                from infrastructure.perception.voice_output import arm_cut_signal

                arm_cut_signal(self.instance_id, ttl_s=voice_settings.INTERRUPT_CUT_TTL_S)
            except Exception:
                logger.debug("yield cut signal failed", exc_info=True)
            return False
        return True

    def _yield_tts(self, text: str, why: str, seq: int) -> None:
        """一段语音没播出去：文本记账（随对方下一句话提交带出），不丢内容。"""
        self.note_interrupted_tts(text)
        logger.info("web tts yield (%s) seq=%s: %r", why, seq, text[:24])
        self.debug_log("tts_yield", why=why, text=text[:30])

    def user_speaking_window(self) -> bool:
        """抢话窗口：VAD 门开+声纹非明确旁人（本人/判不了都算）+本轮未提交。

        生效条件=**有声音就算**（zhp 2026-11-09 拍板）：声学事实不拖累
        识别快慢——ASR 流慢/回声门拦字都不影响扣段；旁人（False）不算。
        关闭条件=**提交即关**（需求2）：本轮人声已成句提交
        （_vad_speech_started_at 被 flush 封口清零）→ 窗口立刻关，新回应
        全段放行——VAD 余晖（~8s）比提交晚关 6s+，若跟着门走，新回应
        首句撞进错位被扣、尾句漏放（17:58 实证：首句"好，那我继续说哈"
        被扣，播出的从中间开始）。
        """
        if not self._gate_open or self._vad_is_user is False:
            return False
        _start = getattr(self, "_vad_speech_started_at", 0.0)
        return bool(_start) and _start > self._last_submit_ts

    def note_interrupted_tts(self, text: str) -> None:
        """抢话期间被扣的 agent 段文本记账（需求2：随下一条用户话提交带出）。"""
        self._interrupted_agent_text.append(text)
        del self._interrupted_agent_text[:-12]   # 有界：只留最近 12 段

    def _held_release_ready(self) -> bool:
        """补播放行判据（2026-11-30 补播竞态守卫）。

        水位由首个确认句抬升，而转写非实时——静默 2s 触发补播时确认句常常
        没到，水位未抬 → 复查全放行 → 旧内容插播（zhp「不该播我输入完之前
        的对话」）。ASR 还在吐新字或缓冲有未消费定稿 = 本轮输入未收口，
        再扣一轮（迟放好过吞，语义不变）。
        """
        if time.time() - self._last_partial_new_at <= 2.0:
            return False
        return not self._buf.pending_content()

    def _held_release_due(self) -> bool:
        """补播触发判定（2026-12-06 抢话抑制环溢止损）。

        两条放行路：
        - quiet：停嘴 2s + 转写收口（原语义，正常对话主路）。
        - cap：最老扣住段时长撞硬上限 → 强制放行。扣住本来是"别盖过说话
          人"，无限扣=变成吞（界面全「未播放」）。代际仍由补播口两道水位
          闸逐段过滤，坏代际照丢。
        """
        if not self._held_tts:
            return False
        cap = getattr(self, "_tts_hold_cap_s", 0.0)
        if cap <= 0:
            return (
                time.time() - self._last_vad_speech_at > 2.0
                and self._held_release_ready()
            )
        if time.time() - self._held_tts[0][4] > cap:
            return True
        return (
            time.time() - self._last_vad_speech_at > 2.0
            and self._held_release_ready()
        )

    def hold_tts_audio(self, wav_bytes: bytes, text: str, seq: int,
                       reply_ts: float = 0.0) -> None:
        """抢话扣住待放（2026-11-10 zhp B：扣而不吞）。

        停嘴 2s 无真声即由 feed_pcm 触发 _release_held_tts 补播；有界 6 段，
        溢出丢最旧（文本已在 note_interrupted_tts 记账，不丢内容只丢音频）。
        reply_ts 随段入档：作废水位已改由确认句抬升（2026-11-11），扣住时没
        抬、补播时抬了的段=开口前 armed 的旧尾巴，补播口复查拦截。
        扣住时刻（held_at）随段入档（2026-12-05）：补播口第二道闸——扣住早于
        打断清空水位的段=打断前代际，释放即复播打架（seq=180 三次 clear 实证）。
        """
        self._held_tts.append((wav_bytes, text, seq, reply_ts, time.time()))
        while len(self._held_tts) > 6:
            self._held_tts.pop(0)

    def _release_held_tts(self) -> int:
        """窗口残烟散尽后的补播出口：按扣住顺序原样下发。

        补播前复查两道水位（2026-11-11 / 2026-12-05 根修配套）：
        ① 作废水位（确认句抬升）：扣住早于抬升时刻的段=开口前旧尾巴，丢。
        ② 打断清空水位（stop_playback 写入）：扣住早于水位的段=被打断代际，
           释放即"打断完了旧回复又响起来"，丢——补播口此前不过这道闸
           （直推绕过 hub 收货点裁决），是复播循环的漏网口。
        """
        held, self._held_tts = self._held_tts, []
        try:
            drop_until = get_web_voice_hub()._drop_until.get(self.instance_id, 0.0)
        except Exception:
            drop_until = 0.0
        skipped = 0
        for wav_bytes, text, seq, reply_ts, held_at in held:
            if reply_ts and reply_ts < self._void_reply_ts:
                skipped += 1
                logger.info(
                    "web tts held drop (stale after confirm) seq=%s "
                    "reply_ts=%.2f < void=%.2f: %r",
                    seq, reply_ts, self._void_reply_ts, text[:24],
                )
                continue
            if drop_until and held_at < drop_until:
                skipped += 1
                logger.info(
                    "web tts held drop (before barge clear) seq=%s "
                    "held_at=%.2f < drop=%.2f: %r",
                    seq, held_at, drop_until, text[:24],
                )
                continue
            try:
                self.push_tts_audio(wav_bytes, text, seq)
            except Exception:
                logger.warning("held tts release failed seq=%s", seq, exc_info=True)
        if held:
            logger.info("web tts 补播 held release n=%d skip=%d", len(held), skipped)
        return len(held) - skipped

    def drain_held_tts(self) -> int:
        """打断清空侧的扣住段清算（2026-12-05）：扣住段=被打断回复的未播
        尾巴，真人意图明确后它们全是死段——不清就会在停嘴补播口复活
        （seq=180 停-放-停循环根源）。文本已随 note_interrupted_tts 记账，
        不丢内容只丢音频。"""
        n = len(self._held_tts)
        if n:
            logger.info("web tts held drained (barge clear) n=%d", n)
        self._held_tts = []
        return n

    def drain_interrupted_tts(self) -> str:
        """取出并清空被扣段文本（提交点一次带出）。"""
        if not self._interrupted_agent_text:
            return ""
        buf, self._interrupted_agent_text = self._interrupted_agent_text, []
        return "".join(buf)

    def note_playback_stopped_at(self, seq, text: str) -> None:
        """壳回报的打断位置（正在播的段号+文本）：随下一条用户话提交带出。

        2026-11-09 zhp"打断位置事件注入"：agent 收到打断信号但不知道外面
        播到哪个字——壳在 play_interrupt 时上行 playback_stopped_at，此处
        记账，提交点（_flush_pending）附进 extra_payload。

        2026-12-25 幂等：同一段号只记一次。壳端视频背景音会连发 stop_tts
        （空打断，见壳 play_interrupt 空槽判据），旧段号被反复冒充上行——
        每条都把「他说完了」锚往后推，自动静默 90s 永远凑不满（21:44-21:51
        三十多条 seq=68 实锤）。段号全局单调递增（voice_output._next_seq，
        续播/重合成也发新段号），同号重复上行必然是壳的旧账，不是第二次真
        打断——直接丢弃，不刷日志、不推锚。
        """
        try:
            seq = int(seq)
        except (TypeError, ValueError):
            seq = -1
        if seq == getattr(self, "_playback_stopped_seq_seen", None):
            return
        self._playback_stopped_seq_seen = seq
        self._playback_stopped_at = (seq, text[:80], time.time())
        self.note_agent_voice_play_end(time.time())   # 「他说完了」真时刻=被打断（壳上行，2026-11-11 zhp）
        logger.info("打断位置入账 seq=%s %r", self._playback_stopped_at[0],
                    self._playback_stopped_at[1][:20])

    def drain_playback_stopped_at(self) -> tuple[int, str] | None:
        """取出并清空打断位置（提交点一次带出；None=无壳回报/已过期）。

        新鲜度 30s：打断后用户没说完（沉默关流、没提交）时，位置不能
        留着污染下一轮正常对话的提交。
        """
        pos = getattr(self, "_playback_stopped_at", None)
        self._playback_stopped_at = None
        if pos and time.time() - pos[2] <= 30:
            return (pos[0], pos[1])
        return None

    def note_submit(self) -> None:
        """用户话提交（打字路径）：作废水位刷新（打字没有声学开口时刻）。

        语音成句不调它——语音的作废水位=本轮开口时刻（_void_reply_ts 写点
        在 VAD 人声起点），按提交刷新会把打断唤醒的新回复误当旧尾巴。
        """
        now = time.time()
        self._last_submit_ts = now
        self._void_reply_ts = now

    def push_tts_audio(self, wav_bytes: bytes, text: str, seq: int = -1) -> bool:
        """一段 TTS 下发入口：直推（顺序已由发送端串行化保证）。

        2026-11-09 排序搬家：master 侧排序缓冲/锚定/超时强推全部退役——
        乱序交付的根因在合成端 3 线程并行直发，已改为 voice_output 发送端
        outbox 单线程按 seq 串行交付（发出去的段收不回，master 排序救不了：
        18:47 实证锚定即播+晚到的真第一句被当重复静默丢弃）。此处只下发。
        """
        return self._push_tts_send(wav_bytes, text, seq)

    def _push_tts_send(self, wav_bytes: bytes, text: str, seq: int = -1) -> bool:
        """顺序段的真实下发：先发文字标签（前端按句标状态）再发 WAV。

        前端据此把"每次回复调用"渲染成一组：哪些句子真的播了、哪些被打断
        丢弃、哪些静音未播——中断机制可观测（2026-10-28 zhp 要求）。
        ``seq``：流水线段序号——前端收到 stop_tts 时回报正在播的段号，
        假打断恢复据此算"从哪一段续播"。
        """
        push_json = self._push_client
        fn = getattr(self, "_push_binary", None)
        if fn is None:
            logger.info("TTS web push skip seq=%d（无二进制下行通道）: %r", seq, text[:20])
            return False
        try:
            logger.info("TTS web push seq=%d %dKB: %r", seq, len(wav_bytes) // 1024, text[:20])
            push_json({"type": "tts_segment", "text": text, "seq": seq})
            fn(wav_bytes)
            # 段落落 hub 历史（默认 played=True）：打断时 note_interrupted_at_seq
            # 按 seq 回写未播状态——历史里"哪些播了哪些没播"可查（zhp 2026-11-08）。
            # 推成功之后才记（2026-12-11 zhp「发送失败的应该是不播的」）：此前
            # 先记后推，推送抛错=页面没收到这一段，历史里却挂着"已播"，刷新后
            # 对话流把它当播过的段回放。
            if seq is not None and seq >= 0:
                self._record_history("agent_seg", text, seq=seq)
            # ── 壳模式播放活动窗（2026-11-05 zhp"有回声很明显"根治）──
            # TTS 播放发生在壳进程（cpal 扬声器），引擎本地播放标记和页面
            # 回报两条路都不通 → _tts_echo_suspect 恒 False → 回声覆盖率门
            # 整体静默，回声句全漏成事件。下发即置窗（每段刷新）：近似
            # "播出中"，让已有覆盖率门在壳模式复活。
            self._last_tts_sent_at = time.time()
            self._core_event("segment_sent", seq, text)   # 判定门核心（B3）：段进待播队列
            # ── 自动静默基准 / 回声比对基准 → _note_audio_played（流式口共用）
            self._note_audio_played(wav_bytes)
            # ── 回声比对窗单源化（2026-11-05 zhp 实测回声依旧穿透）──
            # 此前窗口只靠 note_agent_reply（express 全文）/ prespeak 登记——
            # 发送链任何一环漏调（实测 23:10 轮 express 未登记）→ 窗口空 →
            # coverage=0.00 → 文本闸形同虚设。改定：**声音真实下发的文本**
            # 就是要比对的原文（扬声器收回来的只会是它），在此单点登记，
            # 不依赖上游工具自觉。note_agent_reply 全文兜底保留。
            try:
                if (text or "").strip():
                    self._agent_recent_text = (
                        (self._agent_recent_text + "\n" + text)[-2400:]
                    )
            except Exception:
                logger.debug("echo window note on push failed", exc_info=True)
            # ── 链路计时锚点⑥：首块音频推达浏览器。不立即收表——留 1.5s 等
            # "实际起播"回报（锚点⑦），等不到再出（播放回报丢失的兜底）。
            t = self._turn_timing
            if t is not None and "push" not in t:
                if t.get("wake") is None:
                    t["wake"] = t.get("flush", t.get("asr"))  # prespeak 先于 agent 事件
                t["push"] = time.time()
                self._timing_emit_at = time.time() + 1.5
            return True
        except Exception:
            logger.debug("push_tts_audio failed (client gone?)", exc_info=True)
            return False

    def _note_audio_played(self, wav_bytes: bytes) -> None:
        """段级「声音真实下发」副作用：自动静默锚 + 回声比对基准 + agent 档。

        整段口（_push_tts_send）与流式口（tts_stream_end）共用——单一归属，
        两口的效果必须一致（回声窗少一边=回声拦截半套，12-05 的教训）。"""
        # ── 自动静默基准=「他说完了」锚（2026-11-11 zhp：以 TTS 播完/
        # 打断为时机，非模型吐字时刻）──每段下发时把锚刷到「现在+本段
        # 时长+1s 壳缓冲余量」。合成发送与播放大体同速（outbox 串行、
        # 壳缓冲仅数段），末段的估计≈真播完；守卫 `now-锚<阈值` 对未来
        # 值天然成立，无需定时器。打断/真人开口以真时刻覆盖（锚只前进）。
        wav = wav_bytes
        try:
            import io as _io
            import wave as _wp

            with _wp.open(_io.BytesIO(wav_bytes)) as _w:
                _dur = _w.getnframes() / float(_w.getframerate() or 1)
            # 壳串播队列累计（2026-11-11「打断不生效」根修）：段是排队
            # 串播的，播完点=上段播完点+本段时长，不是本段发送时刻——
            # 发送 4s 播 65s 的长回复，尾段几十秒内判定层必须仍认为
            # "在播"（见 _shell_queue_end_at 注释）
            self._note_shell_queue_segment(_dur)
        except Exception:
            logger.debug("voice-play-end estimate failed", exc_info=True)
        # ── TTS 回声基准（2026-11-01 zhp"回声问题非常大"根治）──
        # 扬声器模式下 mic 会收回小满自己的声音，转写回来后文本覆盖率
        # 闸门拦不住意译碎片（实测 0.36-0.50 漏网触发"白字即停"，它一直
        # 在打断它自己；声纹门禁对未注册声音也放行）。声纹是比文本硬
        # 得多的判据：这里顺手留一段刚播音频的嵌入，_on_sentence 先和
        # 它比——同一把声音 = 回声，直接丢。
        # （2026-12-12 实测更正：上面这句不成立——引擎拿到的是消回声之后的
        #   残声，音色已不像刚播的 TTS，这道比对在线上一句回声都没拦过。
        #   数据与机制见 _on_sentence_impl 里「TTS 回声硬杀」处的更正。）
        # ⚠ 采样率坑（实测）：TTS WAV 有 16k(v2)/24k(超拟人·say) 两种，
        # embed 固定按 16k 喂——24k 当 16k 喂会把基频扭曲成内容噪声
        # （同声音 cos 掉到 0.1x），必须先线性重采样。
        try:
            import io as _io
            import wave as _wave

            import numpy as _np

            with _wave.open(_io.BytesIO(wav)) as w:
                rate = w.getframerate()
                pcm = w.readframes(w.getnframes())
            x = _np.frombuffer(pcm, dtype=_np.int16).astype(_np.float32)
            if x.size >= rate:  # ≥1s 才值得提
                if rate != 16000:
                    n = int(len(x) * 16000 / rate)
                    x = _np.interp(
                        _np.linspace(0, len(x) - 1, n), _np.arange(len(x)), x
                    )
                from infrastructure.perception.voiceprint import embed as _embed

                emb = _embed(x.astype(_np.int16).tobytes())
                if emb is not None:
                    self._tts_echo_embed = emb
                    self._tts_echo_at = time.time()
                    # ── agent 回声档（2026-11-01 12:31 zhp"你的声音一定要
                    #    被拦截"）：播报即喂声纹库，回声与真人走同一条
                    #    identify 链路，命中 background 档自动拦。──
                    try:
                        from infrastructure.perception.speaker_registry import (
                            get_speaker_registry as _gsr,
                        )
                        _gsr(self.instance_id).enroll_agent(_np.asarray(emb, dtype=_np.float32))
                    except Exception:
                        logger.debug("agent enroll failed", exc_info=True)
        except Exception:
            logger.debug("tts echo embed failed", exc_info=True)

    # ── 流式下发段（B4）：一段的分片按序直推；结束标记=本段播完的唯一判据 ──

    def tts_stream_start(self, seq: int, text: str) -> bool:
        """流式段开槽：文字标签 + 流开始标记。段级「下发时」副作用（历史/待播
        队列/回声文本窗/计时锚）照旧在段粒度，与整段口逐项一致。"""
        push_json = self._push_client
        fn = getattr(self, "_push_binary", None)
        if fn is None or push_json is None:
            logger.info("TTS stream skip seq=%d（无下行通道）: %r", seq, text[:20])
            return False
        try:
            logger.info("TTS web push seq=%d (stream start): %r", seq, text[:20])
            push_json({"type": "tts_segment", "text": text, "seq": seq})
            push_json({"type": "tts_stream_start", "seq": seq, "rate": 24000})
            # 历史落账在推送成功之后（同 _push_tts_send：发送失败的不挂"已播"）
            if seq is not None and seq >= 0:
                self._record_history("agent_seg", text, seq=seq)
            self._last_tts_sent_at = time.time()
            self._core_event("segment_sent", seq, text)   # 判定门核心（B3）：段进待播队列
            try:
                if (text or "").strip():
                    self._agent_recent_text = (
                        (self._agent_recent_text + "\n" + text)[-2400:]
                    )
            except Exception:
                logger.debug("echo window note on push failed", exc_info=True)
            self._stream_seq = seq
            self._stream_buf = bytearray()
            # 链路计时锚点⑥（流式=首片到达，比整段口更接近真相）
            t = self._turn_timing
            if t is not None and "push" not in t:
                if t.get("wake") is None:
                    t["wake"] = t.get("flush", t.get("asr"))
                t["push"] = time.time()
                self._timing_emit_at = time.time() + 1.5
            return True
        except Exception:
            logger.debug("tts_stream_start failed (client gone?)", exc_info=True)
            return False

    def tts_stream_data(self, seq: int, pcm: bytes) -> bool:
        """流式段一片裸 PCM（24k/16bit/mono）直推页面。"""
        fn = getattr(self, "_push_binary", None)
        if fn is None or getattr(self, "_stream_seq", -1) != seq:
            return False
        try:
            fn(bytes(pcm))
            self._stream_buf.extend(pcm)
            return True
        except Exception:
            logger.debug("tts_stream_data failed (client gone?)", exc_info=True)
            return False

    def tts_stream_end(self, seq: int, ok: bool) -> bool:
        """流式段收尾：结束标记下行（壳据此判本段播完），段尾副作用（时长锚/
        回声基准）在此结算——与整段口同一个 _note_audio_played。"""
        push_json = self._push_client
        if push_json is None or getattr(self, "_stream_seq", -1) != seq:
            return False
        try:
            push_json({"type": "tts_stream_end", "seq": seq, "ok": bool(ok)})
        except Exception:
            logger.debug("tts_stream_end failed (client gone?)", exc_info=True)
            return False
        pcm = bytes(self._stream_buf)
        self._stream_seq = -1
        self._stream_buf = bytearray()
        try:
            import io as _io
            import wave as _wp

            buf = _io.BytesIO()
            with _wp.open(buf, "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(24000)
                w.writeframes(pcm)
            self._note_audio_played(buf.getvalue())
        except Exception:
            logger.debug("stream end side effects failed", exc_info=True)
        return True

    def _push_turn_timing(self) -> None:
        """链路七段分解下发（一轮一次，收表即清）。

        锚点链：speech_end →(ASR)→ asr →(断句聚合)→ flush →(事件写入)→ event
                →(模型消费)→ wake →(首句可解析,扣干活)→ speak →(合成推送)→ push
                →(起播)→ play
        """
        # 收表原子化：起播回报线程与 flush 兜底线程会并发到这里，裸
        # "读后置None"在 GIL 下仍可被切换（14:17 实测日志翻倍根因）
        with self._timing_push_lock:
            t = self._turn_timing
            self._turn_timing = None
            self._timing_emit_at = 0.0
            self._tool_busy_at = None
        if not t or "push" not in t:
            return

        def seg(a: str, b: str) -> float:
            if a in t and b in t and t[b] >= t[a]:
                return round(t[b] - t[a], 2)
            return 0.0

        work = self._work_s
        self._work_s = 0.0
        gen = seg("wake", "speak")
        payload = {
            "type": "turn_timing",
            "asr": seg("speech_end", "asr"),        # 语音完成→ASR确认句
            "endpoint": seg("last_asr" if "last_asr" in t else "asr", "flush"),  # 断句聚合窗（自最后确认句起）
            "event": seg("flush", "event"),          # 事件写入
            "consume": seg("event", "wake"),         # 模型消费/调度
            "gen": round(max(0.0, gen - work), 2),   # 模型输出首条可解析（扣干活）
            "synth": seg("speak", "push"),           # TTS 调用→首块推达
            "play": seg("push", "play"),             # 推达→实际起播
            "work": round(work, 2),                  # 工具干活（未计入 gen）
        }
        end = t.get("play") or t["push"]
        payload["total"] = round(max(0.0, end - t["speech_end"]), 2)
        self._push(payload)
        self.debug_log("turn_timing", **payload)
        logger.info(
            "web-voice turn timing: 说完→起播 %.2fs = ASR %.2f + 断句 %.2f + 事件 %.2f "
            "+ 消费 %.2f + 生成 %.2f + 合成 %.2f + 起播 %.2f ｜干活 %.2fs 未计",
            payload["total"], payload["asr"], payload["endpoint"], payload["event"],
            payload["consume"], payload["gen"], payload["synth"], payload["play"],
            payload["work"],
        )

    def _tts_echo_suspect(self) -> bool:
        """播报活跃窗：此刻麦克风里的"人声"可能是扬声器回声。

        与 _on_sentence 的停播判定同口径：TTS 标记活跃，或最近 2s 内还有
        推流信号（段间合成间隙、播放尾音）。窗口内 VAD 帧 / partial 新字
        都不能单独当作"用户在说话"的证据——声学层分不出回声，文本层可以
        （与刚播文案比对）。
        """
        return (
            is_tts_active(self.instance_id)
            or (
                self._last_playback_signal_at > 0
                and time.time() - self._last_playback_signal_at < 2.0
            )
            # 壳模式：播放不在引擎也不在页面（壳 cpal 扬声器），下发时刻起
            # 的窗口近似"播出中"（2026-11-05，push_tts_audio 每段刷新）
            or (
                getattr(self, "_last_tts_sent_at", 0.0) > 0
                and time.time() - self._last_tts_sent_at < voice_settings.TTS_SENT_ECHO_WINDOW_S
            )
            # 壳串播队列尾段（2026-11-11「打断不生效」根修）：排队串播的
            # 播完点估计未到=还在播——发送窗 9s 只够盖住队头，长回复尾段
            # 几十秒靠这条（精确值待壳上报 playback_state）
            or (getattr(self, "_shell_queue_end_at", 0.0) > time.time())
        )

    # ── 唤醒分流门（2026-12-03 zhp「做。优雅的做」：常听+三分流第一格）──────
    # 云端转写贵，事故根源是持续跑（12-02 配额爆→403）。本门只在"睡着期"
    # （云端流缺位）把关开流判定：这个声音要不要唤醒云端。标尺=相对底噪的
    # 突出度（人耳同构：图书馆里小声也扭头，菜市场里喊破天不理），不设绝对
    # 刻度——安静屋里隔房间说话也算突出。分寸宁松勿紧：只拦"勉强高过底噪"
    # 的糊声（电视/远处闲聊），中间地带一律放行。声纹只做放行偏向、永不参与
    # 拦载——2026-12-03 实弹教训：vp=False 连突出 26 倍的呼喊都拦了（声纹
    # 是最弱传感器，zhp 定调「给到模型的必须是配置的云端 ASR」）。
    # 流开着=对话中，门旁路全听。名字通道（KWS）永不降级，属 P3。
    # 模式 ASR_GATE_MODE=shadow（缺省，只记不拦）/enforce/off。

    @staticmethod
    def _pcm_rms(pcm: bytes) -> float:
        if len(pcm) < 2:
            return 0.0
        import array as _array

        a = _array.array("h")
        a.frombytes(pcm[: (len(pcm) // 2) * 2])
        if not a:
            return 0.0
        acc = 0
        for v in a:
            acc += v * v
        return (acc / len(a)) ** 0.5

    # ── 待机探测器（2026-12-11 zhp 四模式：待机=本地只听唤醒词）──────────────

    def _standby_detector_ready(self) -> bool:
        """待机探测器是否在位（懒构建，探明一次不再重试）。

        选型见 audio_sense.standby.standby_detector：缺省 kws（纯关键词，
        不转写不上云）；起不来降 hotword（本地流式转写，不聋）并告警；两档
        都不行 → False：待机退回「云流+句级哨兵」（宁可烧钱不能聋）。
        返回 True 后 _standby_kind 说明在位的是哪一档。"""
        if self._standby_ready is not None:
            return self._standby_ready
        from infrastructure.perception.audio_sense.standby import (
            DETECTOR_HOTWORD, standby_detector, standby_local_enabled,
        )
        if not standby_local_enabled():
            self._standby_ready = False
            return False
        with _STANDBY_BUILD_LOCK:
            if self._standby_ready is not None:   # 等锁期间别的线程已探明
                return self._standby_ready
            if standby_detector(getattr(self, "instance_id", "")) != DETECTOR_HOTWORD:
                det = None if self._kws_broken else self._build_kws()
                if det is not None:
                    self._kws, self._standby_kind = det, "kws"
                    self._standby_ready = True
                    return True
            self._standby_kind = "hotword" if self._standby_local_active() else None
            self._standby_ready = self._standby_kind is not None
            return self._standby_ready

    def _build_kws(self):
        """构建关键词探测器（模型目录/词表见 audio_sense.standby）。起不来
        → None + 告警（拦了要告出来），调用方降 hotword。"""
        from infrastructure.perception.audio_sense import standby as standby_mod
        det = standby_mod.build_kws_detector(
            getattr(self, "instance_id", ""), self._wake_keywords(),
            threshold=voice_settings.STANDBY_KWS_THRESHOLD)
        if det is None:
            _report_alert(
                "standby_kws_off",
                "待机关键词检测起不来（唤醒词模型缺失或词表无效），"
                "待机已降级为本地转写档", getattr(self, "instance_id", ""))
        return det

    def _standby_recorder(self):
        """待机录音器（懒建）：VAD 段落盘 + 记段边界，命中回放起点用它
        （zhp 2026-12-19「待机要录音，只是不转写；触发关键词就转写，
        转写按前面的 VAD 分段做分割」）。详见 audio_sense.standby_rec。"""
        if self._standby_rec is None:
            from infrastructure.perception.audio_sense.standby_rec import (
                StandbyRecorder,
            )
            self._standby_rec = StandbyRecorder(getattr(self, "instance_id", ""))
        return self._standby_rec

    def _kws_feed(self, pcm: bytes) -> None:
        """待机期的一帧：全帧喂关键词检测。

        播报期暂停（防自唤醒——TTS 念到自己的名字不该把自己叫醒）：判据与
        待机本地闸同款 is_tts_active，不能用 floor_active（那是「判定门在位」
        的全程态）。恢复时复位检测流：暂停期音频没进检测器，接缝处不喂。
        常开档（voice_settings.STANDBY_KWS_ALWAYS_ON，zhp 2026-12-12「它在待机
        模式就应该检测」）不暂停：待机档有没有耳朵只看档位，不看小满在不在
        说；自唤醒交给命中后的转写核对。"""
        if not self._kws_always_on() and (
                is_tts_active(self.instance_id) or self._tts_echo_suspect()):
            self._kws_paused = True
            return
        if self._kws_paused:
            self._kws_paused = False
            self._kws.rearm()
        try:
            keyword = self._kws.feed(pcm)
        except Exception:
            logger.warning("standby kws feed failed", exc_info=True)
            _report_alert("standby_kws_error",
                          "待机关键词检测运行出错，已降级为本地转写档",
                          self.instance_id)
            self._kws = None
            self._kws_broken = True
            self._standby_kind = None
            self._standby_ready = None   # 下一帧重新探明：降 hotword（不聋）
            return
        if keyword:
            self._kws_on_hit(keyword, len(pcm))

    @staticmethod
    def _playback_loudness_gate_on() -> bool:
        """播放响度感知门控（回声门，2026-12-25 施工单）开不开：on=能量门阈值
        跟着前端回报的实际播出电平放宽（只许更低不许更高，带下限 clamp）；
        off=原样用基础线（一键回退，浩普拍板直接启用不留 shadow 档）。env
        ASR_PLAYBACK_LOUDNESS_GATE 覆盖，非法值归缺省。"""
        v = (os.getenv("ASR_PLAYBACK_LOUDNESS_GATE")
             or voice_settings.PLAYBACK_LOUDNESS_GATE).strip().lower()
        if v not in voice_settings.PLAYBACK_LOUDNESS_GATE_MODES:
            v = voice_settings.PLAYBACK_LOUDNESS_GATE
        return v == "on"

    def _kws_on_hit(self, keyword: str, cur_len: int = 0) -> None:
        """待机关键词命中。核对档关着（旧行为）＝命中即唤醒（zhp 12-11：命中后
        不做二次确认）。

        命中即切对话态，从这一刻起按对话规则走：云端（与对话同一个流、同一
        套热词）转写，唤醒句和后面的话每句照常投递。关键词检测比名字说完晚
        0.3~0.6s，所以云端从「命中时刻往回 KWS_REPLAY_BACK_S」起补喂（环账
        回放走 _reopen_stream 的断流锚路：另叠通用余量，已消费水位由区间
        账本剪掉，不会重投）。cur_len=触发命中的这一帧的字节数（环里已含）。

        核对档开着（zhp 2026-12-12「你最好确实是能够转写出小满之后，你再进行
        切换」，见 voice_settings.STANDBY_KWS_VERIFY）：命中只当疑似——档位留在
        待机，先把云端转写开起来（回看补喂同上），转写里出现名字才进对话
        （_kws_confirm）；命中之后新说的话说完了也没出现=没被叫，不投、回
        待机（_kws_verify_reject）。回看段里的旧话没有证人资格（2026-12-12
        14:23 实锤：上一句旧话的定稿 1 秒内否决，真名字晚到一行被丢），见
        _kws_verify_pass。

        放宽（zhp 2026-12-12「放宽一些，然后看一下吧」）：刚被否决后短时间内再次
        命中=真在叫，不开核对窗、按命中放行（_kws_verify_retry_hit）——名字没被
        云端转出来那一类（转写里连近音都没有）只有这条路救得回来。"""
        if self._kws_woke or self._kws_verify_at:
            return
        now = time.time()
        # 回放起点：这句话所在段的起点优先（待机录音记的段边界；zhp 2026-12-19
        # 「转写基于前面的 VAD 分段做分割」）——整句进云端核对，不再只有名字前
        # 2s；没有段账（命中在静默里 / 记录器不在）退回固定回看。
        onset = max(self._pcm_dropped,
                    self._pcm_dropped + len(self._pcm_ring)
                    - int(voice_settings.KWS_REPLAY_BACK_S * 32000))
        try:
            _seg_onset = self._standby_rec.hit_onset() if self._standby_rec else None
        except Exception:
            _seg_onset = None
        if _seg_onset is not None and \
                self._pcm_dropped <= _seg_onset < self._pcm_dropped + len(self._pcm_ring):
            if _seg_onset != onset:
                logger.info("standby kws hit replay: from vad segment (%.1fs back; fixed replay was %.1fs)",
                            (self._pcm_dropped + len(self._pcm_ring) - _seg_onset) / 32000.0,
                            (self._pcm_dropped + len(self._pcm_ring) - onset) / 32000.0)
            onset = _seg_onset
        # 命中=真话证据：按人声帧同款刷新余晖——其后 SPEAK_HOLD_S 内的帧
        # 持续走门；开流被退避/关流在途挡下时，靠它每帧续发重开（不指望
        # VAD 恰好认出这段话）。
        self._last_vad_speech_at = now
        self._closed_onset_ring_pos = onset
        self._handoff_cut_abs = None
        if self._kws_verify_mode() and not self._kws_verify_retry_hit(keyword, now):
            self._kws_verify_at = now
            self._kws_verify_cloud = False
            # 「新音频」的起点=命中帧尾的环绝对位：回看补喂的都是这之前的旧
            # 音频（环里已含触发命中的这一帧）。
            self._kws_verify_live_from_abs = self._pcm_dropped + len(self._pcm_ring)
            logger.info("standby kws hit: %s → 疑似，先开云流转写核对名字", keyword)
            self._kws_replay_now(onset, cur_len)
            return
        self._kws_woke = True
        self._kws_woke_at = now
        logger.info("standby kws hit: %s → 切对话态，回看 %.1fs 开云流转写唤醒句",
                    keyword, voice_settings.KWS_REPLAY_BACK_S)
        self.end_silent_period(trigger="唤醒词")
        self._kws_replay_now(onset, cur_len)

    def _kws_replay_now(self, onset: int, cur_len: int) -> None:
        """命中后让云端从回看起点起接管：云流在位就地补喂，否则请求重开。"""
        if self._stream is not None and not self._stream_creating:
            # 云流还在位（进待机时关流恰好在途的情形不算——那种走下面的重
            # 开）：锁内直接补喂回看段，省一次开流握手。回看段不含触发命中
            # 的这一帧——它由本帧的活喂路径紧接着喂，避免同一帧喂两次。
            with self._stream_lock:
                if self._stream is not None:
                    end_b = len(self._pcm_ring) - cur_len
                    self._note_stream_zero(onset)
                    if end_b > onset - self._pcm_dropped:
                        _feed_replay(self._stream, bytes(
                            self._pcm_ring[onset - self._pcm_dropped:end_b]),
                            ring_abs=onset)
                    # 预滚 ⊂ 刚补喂的环账区间：清掉，否则本帧稍后「门开」
                    # 补喂预滚时同一段音频再进一遍（与 _reopen_stream 回放
                    # 路同款防双喂）。
                    self._preroll.clear()
                    self._closed_onset_ring_pos = None
                    # 就地回放喂到触发帧之前（2026-12-26）：已喂水位跟上，
                    # 门开补喂才不会把刚喂过的回看段再送一遍
                    self._stream_fed_hi_abs = self._pcm_dropped + end_b
                    return
        self._kick_reopen()

    # ── 命中后的转写核对（2026-12-12 zhp「你最好确实是能够转写出小满之后，你
    #    再进行切换」；开关 voice_settings.STANDBY_KWS_VERIFY）────────────────
    # 检测器只负责「好像有人叫」：听到就开云端转写这句。是不是真被叫，由转写
    # 说了算——名字（原字或完全同音）转写出来了才进对话。核对期里云端转回来
    # 的一切先不进对话链（不上屏、不入队、不判打断），所以入口只有两个：
    # _on_partial（草稿里出现名字=当场确认，长句不用等到句末）与 _on_sentence
    # （命中之后新说的话说完还没名字=没被叫；回看段的旧句不算证据）。到点收
    # 口在 _kws_verify_tick。

    def _kws_verify_name(self, text: str) -> str | None:
        """这句转写里有没有被叫（严格档：原字或完全同音，「小马」不算）。
        小满自己的播报被转回来了（逐字落在刚播文案里）不算。"""
        t = (text or "").strip()
        if not t:
            return None
        if echo.residue_hit(t, self._recent_echo_window(), min_len=6):
            return None
        try:
            from infrastructure.perception.voice_router import wake_hit_in_text
            return wake_hit_in_text(t, self._wake_keywords(), strict=True)
        except Exception:
            logger.debug("kws verify name check failed", exc_info=True)
            return None

    def _kws_verify_take(self) -> bool:
        """核对窗收口（幂等）：不在核对期返回 False，在则当场关窗、返回 True。
        两个线程（云端转写线程 / 音频与节拍线程）可能同时来收，只认先到的
        那次。"""
        if not self._kws_verify_at:
            return False
        self._kws_verify_at = 0.0
        self._kws_verify_live_from_abs = None
        return True

    def _kws_confirm(self, why: str) -> None:
        """核对通过（或云端始终没到过位、按命中放行）：这才进对话，与「命中即
        唤醒」同一个出口——唤醒句和后面的话按对话规则投。"""
        if not self._kws_verify_take():
            return
        self._kws_woke = True
        self._kws_woke_at = time.time()
        logger.info("standby kws verify: %s → 进对话", why)
        self.end_silent_period(trigger="唤醒词")

    def _kws_verify_pass(self, text: str, *, final: bool = False,
                         ed_abs: int | None = None) -> bool:
        """核对期里云端转回来一条：这条要不要接着走对话链。空结果（尾包/空终断
        信号）不算证据，既不确认也不否决。

        证人与位置（2026-12-12 zhp 修复单）：名字是有效证据，落在回看段里也认
        （检测器比名字说完晚 0.3~0.6s，名字本来就在命中点之前）。没名字的定稿
        只有「命中点之后的新音频说了话」才算没被叫——刚开窗时云端先转的是回看
        补喂的旧音频（上一轮的话），拿它否决=真喊的人被切聋（14:12/14:23 两次
        实锤：上一句旧话 1 秒内否决，真名字晚到一行被丢）。纯回放段：不确认、
        不否决，窗照常开着等后面的。ed_abs=这句终点的环绝对位（调用方按云流
        零点换算）；没带位置=按新音频算（位置不明时维持旧行为：可以否决）。"""
        if not (text or "").strip():
            return False
        if self._kws_verify_name(text):
            self._kws_verify_cloud = True
            self._kws_confirm("转写出名字")
            return True
        live_from = self._kws_verify_live_from_abs
        if live_from is not None and ed_abs is not None and ed_abs < live_from:
            logger.info("standby kws verify: 回放段终句不计证据（ed_abs=%d < live_from=%d）",
                        ed_abs, live_from)
            return False
        self._kws_verify_cloud = True
        if final:
            self._kws_verify_reject("这句话说完了也没转写出名字")
        return False

    def _kws_verify_reject(self, why: str) -> None:
        """没被叫：这句话不投，云流关掉，检测器复位，继续待机。"""
        if not self._kws_verify_take():
            return
        logger.info("standby kws verify: %s → 不算被叫，回待机", why)
        self._kws_verify_rejected_at = time.time()   # 短时间内再次命中按命中放行（见 _kws_on_hit）
        # 扔也记账：这段音频处理完了（不投），之后的回看不许再把它转出来
        self._consumed_abs_hi = max(self._consumed_abs_hi,
                                    self._pcm_dropped + len(self._pcm_ring))
        self._closed_onset_ring_pos = None   # 待机期断流锚不做账
        self._kws_drain_until = time.time() + voice_settings.KWS_VERIFY_DRAIN_S
        if self._kws is not None:
            self._kws.rearm()
        if self._stream is not None and not self._stream_creating:
            self._kick_idle_close()

    def _kws_stale_transcript(self) -> bool:
        """待机（kws 档）里不该有转写回来——核对否决后关流在途，旧流可能再吐
        一两条（尾包成句）。一律吞掉：不走聆听那套宽松的文字哨兵（「小马」
        在那边算命中，否决就白做了），也不进背景账。"""
        return (not self._kws_verify_at and self._in_standby()
                and self._standby_kind == "kws"
                and time.time() < self._kws_drain_until)

    def _kws_verify_tick(self) -> None:
        """核对窗到点（每帧/每拍查）：云端到过位=这句话里没听到名字，回待机；
        始终没到过位（没凭据/预算闸/握手失败）=按命中放行——不把真喊的人切聋。"""
        at = self._kws_verify_at
        if not at or time.time() < at + self._kws_verify_max_s():
            return
        if self._kws_verify_cloud:
            self._kws_verify_reject("核对窗到点，没转写出名字")
        else:
            self._kws_confirm("云端始终没到过位，按命中放行")

    def _kws_verify_retry_hit(self, keyword: str, now: float) -> bool:
        """刚被否决后短时间内再次命中：真在叫——不开核对窗，按命中放行。

        一次没转出名字可能是检测器听错（守卫照旧否决）；短时间内又命中，
        听错不会连着来两次。留痕只带隔了几秒，不带话音内容。"""
        at = self._kws_verify_rejected_at
        if not at:
            return False
        since = now - at
        if since >= self._kws_verify_retry_s():
            return False
        self._kws_verify_rejected_at = 0.0
        logger.info("standby kws hit: %s → %.1fs 前刚被否决，再次命中按命中放行",
                    keyword, since)
        return True

    def _standby_local_active(self) -> bool:
        """hotword 档探测器（本地流式转写+热词，模型缺失回退 SenseVoice）
        是否在位——懒构建。待机探测器的选型入口是 _standby_detector_ready，
        这里只管 hotword 这一档（kws 构建不起来时的回退）。"""
        from infrastructure.perception.audio_sense.standby import (
            StandbySegmenter, standby_local_enabled,
        )
        if not standby_local_enabled():
            return False
        if self._standby_local_asr is None:
            try:
                # 热词版优先（transducer+hotwords_file，2026-12-09 zhp「本地
                # 的模型肯定也需要热词表」）；模型缺失回退 SenseVoice
                # （宁降级不聋）。
                asr = None
                try:
                    from infrastructure.perception.local_speech import LocalHotwordASR
                    _hw = LocalHotwordASR(
                        wake_words=self._wake_keywords())
                    if _hw.available():
                        asr = _hw
                except Exception as _exc:
                    logger.info("hotword asr build failed, fallback: %s",
                                str(_exc)[:120])
                if asr is None:
                    from infrastructure.perception.local_speech import (
                        LocalSenseVoiceASR,
                    )
                    asr = LocalSenseVoiceASR()
                if not asr.available():
                    logger.info("standby local off: %s 不可用——待机回退云流"
                                "（宁可烧钱不能聋）", type(asr).__name__)
                    _report_alert("standby_local_asr_off",
                                  f"待机本地转写降级：{type(asr).__name__} "
                                  "模型不可用，待机期回退云流（宁可烧钱不能聋）",
                                  self.instance_id)
                    self._standby_local_asr = False
                    return False
                self._standby_local_asr = asr
                self._standby_probe = None   # 分支内可能重置；先清位防脏引用
                if getattr(asr, "streamable", False):
                    # 流式档=真流式（帧进即解，命中不等收口）；探针自愈重开
                    from infrastructure.perception.audio_sense.standby import (
                        StandbyStreamProbe,
                    )
                    from infrastructure.perception.local_speech import (
                        LocalHotwordStream,
                    )
                    st = LocalHotwordStream(asr)
                    if st.open():
                        self._standby_probe = StandbyStreamProbe(
                            st,
                            rms_fn=self._pcm_rms,
                            keywords_fn=self._wake_keywords,
                            on_hit=self._standby_handoff_hit,
                            on_background=self._standby_collect_background,
                            on_close=self._standby_handoff_close,
                        )
                        self._standby_seg = None
                        logger.info("standby local armed: engine=%s mode=streaming"
                                    " 帧进即解（命中只标记，断句收口整句投递+换云）",
                                    type(asr).__name__)
                    else:
                        self._standby_seg = StandbySegmenter()
                        logger.info("standby local armed: engine=%s mode=batch"
                                    "（流式探针开启失败，退攒段档）",
                                    type(asr).__name__)
                else:
                    self._standby_seg = StandbySegmenter()
                    logger.info("standby local armed: engine=%s 待机期人声转本地"
                                "（含唤醒词才升级云流）",
                                type(asr).__name__)
            except Exception as exc:
                logger.info("standby local off: %s", exc)
                _report_alert("standby_local_asr_off",
                              f"待机本地转写降级：SenseVoice 构建失败（{exc}），"
                              "待机期回退云流（宁可烧钱不能聋）",
                              self.instance_id)
                self._standby_local_asr = False
                return False
        return self._standby_local_asr is not False

    def _standby_local_gate(self, pcm: bytes, vad: bool) -> None:
        """待机本地道的帧级处理（双档派发）。

        热词档=真流式（StandbyStreamProbe）：帧进即解，partial 含唤醒词
        当下交棒——不等静音收口（2026-12-09 zhp「ASR 一秒都不能卡」，
        批量档说完到上屏 1.8s=收口 0.8+转写 0.3+门链 0.7）。
        回退档（SenseVoice，非流式模型）=攒段/收口/异步裁判。"""
        # 播报期弃权：TTS 在响（或刚停的回声嫌疑尾窗）不进段——防自食。
        # 判据与 ns 门同款（is_tts_active）。不能用 floor_active：那是
        # 「判定门模式在位」的全程态（floor 会话恒 True），不是播报态——
        # 曾把待机段整场弃光=零收口零裁判（2026-12-09 15:04 实弹三句聋）。
        if is_tts_active(self.instance_id) or self._tts_echo_suspect():
            return
        probe = getattr(self, "_standby_probe", None)
        if probe is not None:
            probe.feed(pcm, vad)   # 断流自愈在 probe.feed 内
            if self._handoff_waiting and not probe.active:
                # 唤醒句等到一半本地流死了又开不回来：换云不能再等（等
                # 下去=喊了唤醒词永久哑）。手里的 partial 就是唤醒句，
                # 立即按收口处理——投递+换云，剩余音频由云端从切点回放。
                logger.info("standby handoff: 本地流死且未愈，提前换云")
                self._standby_handoff_close(probe.partial or "")
            return
        if getattr(self, "_standby_seg", None) is None:
            return   # 无探针无攒段档：本帧无处安放
        out = self._standby_seg.absorb(pcm, vad, time.time())
        if not out:
            return   # 未收口 / 噪点弃
        win = self._standby_seg.last_voice_window
        threading.Thread(target=self._standby_local_judge, args=(out, win),
                         name="standby-local-judge", daemon=True).start()

    def _standby_handoff_hit(self, text: str) -> None:
        """唤醒命中＝命中标记：唤醒句继续本地转，**收口才投递、才换云**。

        命中点不投递也不开云（zhp 2026-12-10「这就是一个换 ASR」）：命中
        点切会让同一句音频同时被本地+云端转写（重复的唯一来源），命中点
        投递会把一句话拆成两笔（唤醒词一笔、尾巴一笔）。正常逻辑=待机期
        听到唤醒词，等这句话断句收口，整句投一次，再切更好的 ASR。
        """
        if self._stream is not None:
            logger.info("standby hit skip（云端流已开，转写主权在云）: %r", text[:24])
            return
        if self._handoff_waiting:
            logger.info("standby hit skip（唤醒句在收口中，同句重复命中）: %r", text[:24])
            return
        self._handoff_waiting = True
        self._handoff_cut_abs = None
        logger.info("standby hit: %r → 唤醒句本地转完整句，收口即投递+换云", text[:40])

    def _standby_handoff_close(self, text: str, cut_abs: int | None = None) -> None:
        """唤醒句断句收口＝唯一投递点＋换 ASR 切点（流式/批量两档共用）。

        切点=唤醒句音频的**终点**：流式档收口回调就在音频帧道里，环尾即
        句尾（唤醒句零重叠进云）；批量档收口后还走了转写耗时，按段尾时刻
        反推环位（cut_abs 参数）。云端从切点接过之后的一切音频（静音/
        第二句），唤醒句一个字节不给云。投递走线程（声纹/门链毫秒~百
        毫秒级，不占音频帧道）；投完才开云流——顺序即正确性：先投（唤醒
        成立、切对话态）再开云（hotword 回退档专用；kws 档不在这里换云，
        见 _kws_on_hit）。
        """
        self._handoff_waiting = False
        if cut_abs is None:
            cut_abs = self._pcm_dropped + len(self._pcm_ring)
        self._handoff_cut_abs = (cut_abs, time.time())
        logger.info("standby handoff: 唤醒句收口（%r）→ 整句投递，随后换云",
                    (text or "")[:24])
        threading.Thread(target=self._standby_handoff_close_inner, args=(text,),
                         name="standby-handoff-deliver", daemon=True).start()

    def _standby_handoff_close_inner(self, text: str) -> None:
        try:
            if text and self._stream is None:
                # 云端流已开（在飞重开恰好先到）= 这句音频云也在听：交给
                # 云端投（主权在云），本地不再投，重复结构性不可能。
                self._on_sentence(text)
        finally:
            # 唤醒已成立 → 进对话（2026-12-11 zhp：任意档喊唤醒词都进对话，
            # 闲置后回选定档——原「应完继续待机」退役）。空文本（噪声句）
            # 哨兵不会触发，这里补退，唤醒不漏。
            if self._in_silent():
                self.end_silent_period(trigger="唤醒词")
            # 非静默=对话态：换云接后续话（_reopen_stream 按交棒切点回放）。
            self._kick_reopen()

    def _standby_collect_background(self, text: str) -> None:
        """流式道未命中收口：入待机背景账（与云路 _silent_collect 同账）。

        只在待机期收集：交棒后（对话态）本地不再是 ASR，这段音频归云端
        转写，本地若照收一笔=同句两处记账（背景账 + 云事件）。"""
        if not self._in_silent():
            logger.info("standby probe flush ignore (非待机期，归云端): %r",
                        text[:30])
            return
        self._silent_buf.append((time.time(), f"{_unknown_speaker()}：{text}"))
        logger.info("standby probe flush (silent bg): %r", text[:30])

    def _standby_local_judge(self, pcm: bytes,
                             voice_window: tuple | None = None) -> None:
        """段裁判：本地转写→唤醒判定→**文本交接**（2026-12-09 zhp 定）。

        命中→走收口交棒（_standby_handoff_close：整段投递一次 + 换云）。
        投递走 _on_sentence 全链=声纹/回声闸/队列/待机哨兵复用，本地 CER
        误差不进正账的承诺由「正账只有云文本」调整为「本地 1.6% 上界够用，
        zhp 拍板直接投」。
        收口未命中→文本进 _silent_buf（待机背景收集，与云路同账）。"""
        try:
            text = self._standby_local_asr.transcribe(pcm, 16000)
        except Exception as exc:
            logger.info("standby local transcribe failed: %s", exc)
            return
        # 段取证（2026-12-09 实弹：真声段转写出 'ま。'/'그。' 级乱码=近静音
        # 幻觉签名，需验段内音频到底削没削）：字节数+RMS 恒记；空/超短文本
        # 段落盘 wav（root/var/run/voice/standby_tap/）供直接听。
        import array as _array
        import math as _math
        _a = _array.array("h")
        _a.frombytes(pcm[: len(pcm) // 2 * 2])
        _rms = _math.sqrt(sum(x * x for x in _a) / len(_a)) if len(_a) else 0
        logger.info("standby segment: bytes=%d rms=%.0f text=%r",
                    len(pcm), _rms, (text or "")[:20])
        if not text or len(text.strip()) <= 2:
            try:
                import wave as _wave
                _dir = os.path.join(os.getcwd(), "var", "run", "voice",
                                    "standby_tap")
                os.makedirs(_dir, exist_ok=True)
                _f = os.path.join(_dir, time.strftime("%H%M%S") + ".wav")
                with _wave.open(_f, "wb") as w:
                    w.setnchannels(1)
                    w.setsampwidth(2)
                    w.setframerate(16000)
                    w.writeframes(pcm)
            except Exception:
                pass
        if not text:
            return
        if voice_window and voice_window[0]:
            _vw = time.strftime("%H:%M:%S", time.localtime(voice_window[0]))
            _vc = (time.strftime("%H:%M:%S", time.localtime(voice_window[1]))
                   if voice_window[1] else "?")
            logger.info("standby local heard (voice %s→%s): %r",
                        _vw, _vc, text[:40])
        else:
            logger.info("standby local heard: %r", text[:40])
        from infrastructure.perception.audio_sense.standby import wake_hit_in
        kw = wake_hit_in(text, self._wake_keywords())
        if not kw:
            if self._in_silent():
                self._silent_buf.append((time.time(),
                                         f"{_unknown_speaker()}：{text}"))
            return
        logger.info("standby local: 唤醒命中 %s → 整段投递，随后换云", kw)
        # 批量档（SenseVoice）语义上已是「段收口后才裁判」：与流式档的
        # 句尾收口同构——整段投一次，投完换云。切点=段尾时刻反推的环位
        # （收口→裁判之间隔了转写耗时；用环尾会把这段新话也跳过=丢第二
        # 句开头）。投递走 _on_sentence 全链（wrapper 自带串行闸，裁判
        # 线程与外层锁的二次加锁死锁史见 2026-12-09 定位）。
        _cut = None
        try:
            _t_close = (voice_window[1] if voice_window and voice_window[1]
                        else time.time())
            _back_b = int(max(0.0, time.time() - _t_close) * 32000)
            _cut = max(self._pcm_dropped,
                       self._pcm_dropped + len(self._pcm_ring) - _back_b)
        except Exception:
            _cut = None   # 最小态无环账（测试桩）：退回收口时刻环尾
        self._standby_handoff_close(text, cut_abs=_cut)
    def _wake_gate_permits(self, pcm: bytes, vad_speech) -> bool:
        """睡着期开流判定（2026-12-11 所有权互斥改版）。

        所有权只由模式决定，不由「流对象在不在」推断：待机/唤醒收口中且
        本地可用 → 本地听（哪怕云流还开着也不喂帧——00:23:34 实锤待机期
        点聆听后走的是云端，唤醒因此慢 1~2s）；否则对话态 → 云听。
        """
        if getattr(self, "_local_asr_stream", None) is not None:
            return True   # 本地 ASR 档零计费，不分流
        # 待机本地闸（2026-12-09 zhp 拍板切流；12-11 四模式收窄到待机档）：
        # 待机且本地探测器在位 → 无条件走本地（先于「流在位旁路」，所有权
        # 互斥）。kws 档的检测在 feed_pcm 全帧喂（_kws_feed），这里只管「不
        # 开云」；命中即切对话态，之后不再进这个分支。hotword 档：帧进探针，
        # 命中只标记，收口整句投递+换云。
        # 聆听档不在此列：云端全程转写，含唤醒词的那句才投（句级哨兵）。
        # 命中后的核对窗（2026-12-12）也不在此列：那一刻归云端转写这句话。
        _verify = bool(self._kws_verify_at)
        if (self._in_standby() or self._handoff_waiting) \
                and self._standby_detector_ready() and not _verify:
            if self._standby_kind == "kws":
                # 待机期断流锚不做账：换云只认命中回看起点（_kws_on_hit）。
                self._closed_onset_ring_pos = None
                return False      # 待机期不转写、不上云
            if self._stream_creating:
                return True   # 开流中：帧照走 preroll，云流就绪即接管
            self._standby_local_gate(pcm, bool(vad_speech))
            # 待机期断流锚不做账：本档换云只认交棒切点（收口时刻环尾）。
            self._closed_onset_ring_pos = None
            return False      # 待机期一律不开云流
        if _verify:
            if self._stream is not None:
                self._kws_verify_cloud = True   # 云端到过位：到点还没名字=否决
            return True
        # 待机唤醒句在途（命中后余晖窗内）：关键词已经证实是在叫我，不再过
        # 下面的糊声门——远场喊名若被当成「远处微弱声」拦掉，还顺手作废断流
        # 锚，就成了叫醒了却没人应（影子模式不拦；强制模式下才会发生）。
        if self._kws_woke and \
                time.time() - self._kws_woke_at < voice_settings.SPEAK_HOLD_S:
            return True
        if self._stream is not None:
            return True   # 对话中：门旁路（醒着全听）
        if vad_speech is None:
            return True   # VAD 不可用走能量门老路，不叠加判定
        # 本地层不可用（模型缺失/构建失败）：真回退云流——帧放行走原开流
        # 链（门开即懒开流）。此前落进旧 ASR_GATE 门+关流=待机期整段聋
        # （2026-12-09 实弹：模型探明失败静默降级，说三句零转写）。
        if self._in_silent() or self._handoff_waiting:
            return True
        mode = (os.getenv("ASR_GATE_MODE") or "shadow").strip().lower()
        if mode == "off":
            return True
        rms = self._pcm_rms(pcm)
        vp = getattr(self, "_vad_is_user", None)
        if vad_speech:
            if self._quiet_run_n >= 60:
                # 静默 ≥1s 后的新人声：上一轮（含余晖窗）彻底结束，重新裁判。
                # 复位只能挂在这里——挂在静音帧上会被 8s 余晖的静音立刻冲掉，
                # 糊声轮的余晖帧照样开流=门白装（12-03 自查修）
                self._wake_gate_blocked = False
                self._wake_gate_decided = False
                self._utt_rms_sum = 0.0
                self._utt_rms_n = 0
            self._quiet_run_n = 0
            self._utt_rms_sum += rms
            self._utt_rms_n += 1
        else:
            # 底噪只由静音帧喂养（定义上不含人声），说话期间不适应
            if not self._noise_seen:
                self._noise_rms = rms
                self._noise_seen = True
            else:
                self._noise_rms = 0.9 * self._noise_rms + 0.1 * rms
            self._quiet_run_n += 1
            if self._wake_gate_blocked:
                return False   # 糊声轮的静音帧（含余晖）继续拦，流不被静默打开
            return True   # 放行轮/未判轮的静音帧放行（保握手期 preroll 与补开）
        if vp is True:
            self._wake_gate_decided = True
            return True   # 主人在说：无条件放行
        if self._wake_gate_blocked:
            # 已判糊声的本轮继续拦（含 8s 余晖帧），但每 ~1s 复查一次：
            # 声音变大变清（过突出线）或声纹翻成主人 → 当场改判放行，
            # preroll/环账回放保住话头
            if (self._utt_rms_n
                    and time.time() - getattr(self, "_wake_gate_last_check", 0.0) >= 1.0):
                self._wake_gate_last_check = time.time()
                ratio = self._utt_rms_sum / self._utt_rms_n / max(self._noise_rms, 1.0)
                avg = self._utt_rms_sum / self._utt_rms_n
                # promote 双条件：突出度之外还须过近场响度线——零底噪下幽灵
                # 人声的 ratio 巨大（分母≈0），只看 ratio 会在 1s 内自我翻案
                if vp is True or (ratio >= voice_settings.ASR_GATE_PROMINENT
                                  and avg >= voice_settings.ASR_GATE_NEAR_MIN):
                    logger.info("wake-gate promote: ratio=%.1f（糊声转真话，回放保头）", ratio)
                    self._wake_gate_blocked = False
                    self._wake_gate_decided = True
                    return True
            return False
        if not self._wake_gate_decided:
            if self._utt_rms_n < 19:   # 不足 ~300ms 人声不下判（判据未熟，宁开勿拦）
                return True
            avg = self._utt_rms_sum / self._utt_rms_n
            ratio = avg / max(self._noise_rms, 1.0)
            quiet = self._noise_rms < voice_settings.ASR_GATE_QUIET_RMS
            # vp 永不参与拦载（12-03 实弹：vp=False 连突出 26 倍的呼喊都拦）
            murky = (not quiet) and ratio < voice_settings.ASR_GATE_MURKY
            # 近场响度线（16:53 静室实测：VAD 对 RMS 0~37 的近静音每 5~15s
            # 误判"有人声"，安静屋规则+零底噪全放行=持续烧钱 4% 效率。远处
            # 声到达衰减一个量级——幽灵带 0~150，近场真声带 346~1819。）
            ghost = avg < voice_settings.ASR_GATE_NEAR_MIN
            if mode == "shadow":
                logger.info("wake-gate[shadow] %s ratio=%.1f noise=%.0f speech=%.0f vp=%s",
                            "block" if (murky or ghost) else "allow",
                            ratio, self._noise_rms, avg, vp)
                self._wake_gate_decided = True
                return True
            if murky or ghost:
                self._wake_gate_blocked = True
                self._wake_gate_last_check = time.time()
                logger.info(
                    "wake-gate block: ratio=%.1f noise=%.0f speech=%.0f vp=%s — %s（静默1s后新轮重判）",
                    ratio, self._noise_rms, avg, vp,
                    "远处/微弱声不上云" if ghost else "糊声不上云")
                # 糊声轮次的断流锚点作废：防回放起点被糊声污染
                self._closed_onset_ring_pos = None
                return False
            logger.info("wake-gate allow: ratio=%.1f noise=%.0f speech=%.0f",
                        ratio, self._noise_rms, avg)
            return True
        return True   # 本轮已判放行

    # ── 区间账本助手（2026-12-03，字段定义见 __init__ 账本块）──────────

    def _settle_ledger(self) -> None:
        """水位转正（2026-12-11 单点）：在途 definite 的最高区间末位 → 水位，
        清零。调用点=内容确实交出去的三个地方（常规 flush / 静默汇总 /
        discard），不再散在 flush 的各个分支里——此前回声闸/静默跳过等早退
        会让水位停摆，重放音频又可能被重新入队。"""
        self._consumed_abs_hi = max(self._consumed_abs_hi, self._ledger_pending_ed)
        self._ledger_pending_ed = 0

    def _ledger_mode(self) -> str:
        """区间账本模式：enforce 真剪/真丢/真禁手（缺省，2026-12-10 转正），
        shadow 只记不动手，off 全关。

        转正依据（shadow 观察一周零误报 + 实弹验收）：①12-10 上午云端迟到
        重出稿案——同一条连接同区间坐标（bg=42962 与原版一致）74s 后重吐
        8 条已投递内容，账本 would-drop 8/8 全中，文本修订网只拦住 3 条；
        ②喂入侧自证干净：sauc tap 136.2s < 墙钟 140s（零重复字节）+
        pace-guard 零告警——重复产出在云端，区间闸是唯一可靠拦截层。"""
        return os.getenv("ASR_LEDGER_MODE") or "enforce"

    def _floor_source(self) -> str:
        """打断/插话的判定吃哪份转写（2026-12-11 zhp「以落到实处的队列为唯一
        事实源」，见 voice_settings.FLOOR_SOURCE）：queue=只判转写队列写回后
        收下的内容；shadow=旧行为照跑，只记「判了但队列没收」的分歧；raw=
        旧行为。env ASR_FLOOR_SOURCE 覆盖，非法值回落缺省档。"""
        v = (os.getenv("ASR_FLOOR_SOURCE") or voice_settings.FLOOR_SOURCE).strip().lower()
        return v if v in voice_settings.FLOOR_SOURCE_MODES else voice_settings.FLOOR_SOURCE

    def _agent_voice_dialog_mode(self) -> str:
        """待机里小满开口进不进对话（见 voice_settings.AGENT_VOICE_ENTERS_DIALOG）：
        off=旧行为（待机不退）；shadow=旧行为照跑，只留痕；on=进对话。
        env ASR_AGENT_VOICE_DIALOG 覆盖，非法值回落缺省档。"""
        v = (os.getenv("ASR_AGENT_VOICE_DIALOG")
             or voice_settings.AGENT_VOICE_ENTERS_DIALOG).strip().lower()
        return v if v in voice_settings.AGENT_VOICE_ENTERS_DIALOG_MODES \
            else voice_settings.AGENT_VOICE_ENTERS_DIALOG

    @staticmethod
    def _playback_energy_gate_mode() -> str:
        """播报期人声要不要能量这第二票（见 voice_settings.PLAYBACK_ENERGY_GATE）：
        off=旧行为（只凭 Silero）；shadow=旧行为照跑，只留痕；on=过不了能量线不算人声。
        env ASR_PLAYBACK_ENERGY_GATE 覆盖，非法值回落缺省档。"""
        v = (os.getenv("ASR_PLAYBACK_ENERGY_GATE")
             or voice_settings.PLAYBACK_ENERGY_GATE).strip().lower()
        return v if v in voice_settings.PLAYBACK_ENERGY_GATE_MODES \
            else voice_settings.PLAYBACK_ENERGY_GATE

    @staticmethod
    def _kws_always_on() -> bool:
        """待机检测器小满播报期要不要继续听（见 voice_settings.STANDBY_KWS_ALWAYS_ON）：
        off=旧行为（播报期暂停）；on=常开。env ASR_STANDBY_KWS_ALWAYS_ON 覆盖，非法值
        回落缺省档。"""
        v = (os.getenv("ASR_STANDBY_KWS_ALWAYS_ON")
             or voice_settings.STANDBY_KWS_ALWAYS_ON).strip().lower()
        if v not in voice_settings.STANDBY_KWS_ALWAYS_ON_MODES:
            v = voice_settings.STANDBY_KWS_ALWAYS_ON
        return v == "on"

    @staticmethod
    def _kws_verify_mode() -> bool:
        """待机命中是「命中即唤醒」还是「先转写核对名字」（见
        voice_settings.STANDBY_KWS_VERIFY）：off=旧行为；on=核对。env
        ASR_STANDBY_KWS_VERIFY 覆盖，非法值回落缺省档。"""
        v = (os.getenv("ASR_STANDBY_KWS_VERIFY")
             or voice_settings.STANDBY_KWS_VERIFY).strip().lower()
        if v not in voice_settings.STANDBY_KWS_VERIFY_MODES:
            v = voice_settings.STANDBY_KWS_VERIFY
        return v == "on"

    @staticmethod
    def _kws_verify_max_s() -> float:
        """核对窗上限（秒），见 voice_settings.KWS_VERIFY_MAX_S。
        env ASR_KWS_VERIFY_MAX_S 覆盖（=5 回到 12-12 上午的口径），非法值回落缺省。"""
        try:
            return float(os.getenv("ASR_KWS_VERIFY_MAX_S") or voice_settings.KWS_VERIFY_MAX_S)
        except ValueError:
            return voice_settings.KWS_VERIFY_MAX_S

    @staticmethod
    def _kws_verify_retry_s() -> float:
        """刚被否决后多久内的再次命中按命中放行（秒），见
        voice_settings.KWS_VERIFY_RETRY_S。env ASR_KWS_VERIFY_RETRY_S 覆盖
        （=0 关：每次命中都重新核对），非法值回落缺省。"""
        try:
            return float(os.getenv("ASR_KWS_VERIFY_RETRY_S") or voice_settings.KWS_VERIFY_RETRY_S)
        except ValueError:
            return voice_settings.KWS_VERIFY_RETRY_S

    def _log_floor_skip(self, kind: str) -> None:
        """queue 档「队列不收、不判」的留痕。定稿每条都记（上线后对账靠它）；
        草稿同文重发很密（一秒好几条），2 秒最多记一条，免得刷屏。"""
        now = time.time()
        if kind == "partial" and now - getattr(self, "_floor_skip_logged_at", 0.0) < 2.0:
            return
        self._floor_skip_logged_at = now
        logger.info("floor-source queue: %s skipped（队列不收，没有未投递的新字）", kind)

    def _open_retranscribe_window(self, seconds: float = 0.5) -> None:
        """恢复禁手开窗：滞留/带锚重开=正规补转写在途，停吐兜底让路。

        0.5s 口径（2026-12-23 zhp 拍板「定稿最多给他 0.5 秒，来就要，不来就
        抛弃」）：禁手只为罩住"definite 马上就到"的窄竞速——窗过即按草稿投，
        迟到 definite 按已投区间对账弃/补尾差。原 3s 口径在 12-21 ledger
        enforce 生效、12-22 起开窗频发后把草稿道一禁 3 秒（=投递回退成等
        定稿，断句收尾变慢的真根子），故压到 0.5s。同回合只开一次
        （_stuck_ban_used），definite 到/带锚重开划新回合。"""
        self._retranscribe_until = time.time() + seconds
        self.debug_log("ledger_retranscribe_window", seconds=seconds)

    def feed_pcm(self, pcm: bytes) -> None:
        # 声纹切片：先写环缓再喂 RTASR
        self._pcm_ring.extend(pcm)
        excess = len(self._pcm_ring) - voice_settings.PCM_RING_MAX
        if excess > 0:
            del self._pcm_ring[:excess]
            self._pcm_dropped += excess
            self._pcm_ring_start_ms = self._pcm_dropped / 32.0  # 16000*2/1000 = 32 B/ms
        # 待机关键词检测（2026-12-11 四模式）：待机全帧喂，命中即切对话态并
        # 回看补喂云端（_kws_on_hit）。放在 VAD/门之前——它就是待机档的耳朵，
        # 不看 VAD 脸色（检测器要连续的声学上下文，只喂人声帧会截掉名字起头）。
        # 核对窗内不喂：这次命中已经在核对了，检测器复位与否决/进对话同步。
        if self._kws is not None and not self._kws_woke and not self._kws_verify_at \
                and self._in_standby():
            self._kws_feed(pcm)
        self._kws_verify_tick()
        # 扣住 TTS 补播（2026-11-10 zhp B"迟放好过吞"）：连续 2s 无真声=窗口
        # 残烟散尽，把抢话期扣住的段按序补播。VAD 缺席时 _last_vad_speech_at
        # 恒 0 → 差值巨大 → 空队列检查直过，无副作用。
        if self._held_tts and self._held_release_due():
            self._release_held_tts()
        # ── PCM 门控（2026-10-30 zhp："说完了很久不转写完成"根治）──
        # VAD 优先（业界标准声学层）：silero 帧级判人声——键盘/空调/人声频
        # 杂音都进不了 ASR；人声后 settings.SPEAK_HOLD_S 内全量放行（含句尾静音，
        # ASR 要听到静音才能断句）。VAD 不可用时降级能量门控（物理阈值）。
        vad_speech = self._vad.feed(pcm)
        # 待机录音（zhp 2026-12-19）：VAD 段落盘 + 记段边界；音频本体仍在环里，
        # 命中回放从段起点取（_kws_on_hit）。只在待机 kws 档录——核对窗归云端、
        # 对话态有转写，都不重复录。出错只少一段录音，不碰语音链路。
        if (self._in_standby() and not self._kws_verify_at
                and getattr(self, "_standby_kind", None) == "kws"):
            try:
                self._standby_recorder().feed(
                    pcm, vad_speech,
                    is_tts_active(self.instance_id) or self._tts_echo_suspect(),
                    self._pcm_dropped + len(self._pcm_ring) - len(pcm))
            except Exception:
                logger.warning("standby recorder failed", exc_info=True)
                self._standby_rec = None
        # ── 降噪剥离判据（zhp 规则：剥离为空不投递）──────────────────
        # 只在睡着期（流缺位）裁决开流；对话中零干预。shadow 只记分歧
        # （原始 VAD 说有人声、剥离后没有=幽灵）；enforce 剥离空不开流。
        # 播报中同样零干预（2026-12-05 实弹 38 连压制、真话被吞实证）：浏览器
        # AEC 把 TTS 回声与抢话一起衰减，GTCRN 对衰减残段剥成空——"剥离为空"
        # 在播报中不是幽灵证据，是双讲的常态；此时信原始 Silero。
        _ns_mode = (os.getenv("NS_GATE_MODE") or "shadow").strip().lower()
        self._ns_last_vad = None   # 本帧 ns 判据（None=ns 未裁决；供待机段器滤幽灵）
        if (
            _ns_mode != "off"
            and self._ns_gate.available
            and self._stream is None
            and not (is_tts_active(self.instance_id) or self._tts_echo_suspect())
        ):
            _ns_vad = self._ns_gate.feed(pcm)
            if _ns_vad is not None:
                self._ns_last_vad = _ns_vad
                if vad_speech and not _ns_vad:
                    if _ns_mode == "enforce":
                        vad_speech = False   # 剥离为空：不开流、不刷新话音计时
                        if not self._ns_ghost_flag:   # 每轮压制只记一次（原每帧一条→38 连刷）
                            logger.info("ns gate: 剥离为空，压制原始VAD误报")
                    elif not self._ns_ghost_flag:
                        logger.info("ns shadow: would suppress vad（原始VAD误报，剥离为空）")
                    self._ns_ghost_flag = True
                elif _ns_vad:
                    if self._ns_ghost_flag:
                        logger.info("ns gate: 剥离出真语音，恢复放行")
                    self._ns_ghost_flag = False
                elif vad_speech is not True:
                    self._ns_ghost_flag = False
        # ── 播报期的第二票：能量（2026-12-12 回声专项）────────────────
        # 上面噪声剥离门在播报期豁免，豁免之后这一段只剩 Silero 一票——小满的
        # TTS 本身就是人声，消回声没消干净的残声它照样说"有人声"。档位 off 时
        # 这一行等于不存在（旧行为）；shadow / on 见 _playback_energy_frame。
        # 旁证出错只许它自己退场：本会话停用、退回只凭 Silero，主链照走。
        if self._playback_energy_gate_mode() != "off" and not self._pb_eg_broken:
            try:
                vad_speech = self._playback_energy_frame(pcm, vad_speech)
            except Exception:
                self._pb_eg_broken = True
                self._pb_eg = None
                logger.warning("web-voice play-energy: second vote failed — disabled for"
                               " this session (Silero alone, as before)", exc_info=True)
        # ── 第二票：响不响（2026-12-23 zhp「只有背景音它还说我在说话，这不合理」）──
        # silero 只看像不像人声、不看响不响：句尾拖音/气声/房间混响残留照样报人声，
        # 「停嘴」的秒表被拖 0.05~1.04 秒（真机量到中位 0.35s），投递跟着晚。
        # 这里每帧都喂（基准要攒），结论只用于「停嘴锚要不要往回补」——上云的门口
        # （下面的 allows）仍按 silero 原判，绝不因为第二票把人声挡在转写外。
        _voiced, _voiced_at = self._level_vote(pcm, vad_speech)
        if vad_speech is not None:
            if vad_speech:
                # 刷新资格=声纹（2026-11-01 晚 zhp"背景音导致一直没有中断"：
                # Silero 对炒菜声误报人声，无条件刷新致断句计时被噪音无限拖
                # 延）。用户本人/判不了 → 刷新；明确非用户（旁人/噪音）→ 不刷
                # 新（PCM 照喂转写照常有门禁，只是不延长"等他说完"）。
                _vp = self._speaker_is_user_now()
                self._vad_is_user = _vp   # 抢话窗口判定材料（收货点读，避免每段重跑声纹）
                if _vp is not False:
                    _frame_ms = len(pcm) / 32.0   # 16k/16bit mono = 32B/ms
                    if vad_speech:
                        self._vad_true_run_ms += _frame_ms
                    # 开口武装去抖（2026-11-10 zhp B 修）：需连续 300ms 人声才算
                    # "开口"。Silero 尾帧单帧误报曾把已提交（窗口已关）的抢话
                    # 闸重新武装且永不再关——整条回复 TTS 扣死吞掉（11:23:59
                    # seq=1/2/3 实证）。回填起点=本次连续人声的起头。
                    if self._vad_speech_started_at <= 0 and self._vad_true_run_ms >= 300.0:
                        self._vad_speech_started_at = time.time() - self._vad_true_run_ms / 1000.0
                        # 作废水位不再跟开口走（2026-11-11 根修）：开口只证明
                        # "有声音在响"，幽灵噪音/回声碎片的假开口曾把 armed 晚于
                        # 开口的全新回复整条判旧尾巴（20:54 实证：seq=0-10 十一段
                        # stale 静音=「第一次没播放」；「地点」碎片开口又杀
                        # seq=13-20）。水位改由首个过闸确认句抬
                        # （_confirm_void_watermark），开口此处只留观测。
                        _post_flush = (
                            time.time() - getattr(self, "_last_flush_at", 0.0) < 15.0
                        )
                        logger.info(
                            "web-voice utterance open at %.2f (post_flush_suspect=%s)"
                            " — void watermark NOT raised",
                            self._vad_speech_started_at, _post_flush,
                        )
                        # 本地 ASR 档：本轮人声起点 → 重开转写缓冲（防跨轮混音）
                        _ls = getattr(self, "_local_asr_stream", None)
                        if _ls is not None:
                            _ls.mark_speech_start()
                    # 断流期首次人声锚（2026-11-10 zhp A 设计）：环内字节位记点。
                    # 环在 feed_pcm 顶部无条件入账（真账本），锚点只取一次，
                    # 重开回放喂完清零（喂流期间新帧不记——流活着无需回放）。
                    if self._stream is None and self._closed_onset_ring_pos is None:
                        self._closed_onset_ring_pos = max(
                            0, self._pcm_dropped + len(self._pcm_ring) - len(pcm)
                        )
                    self._last_vad_speech_at = time.time()
                    self._vad_end_logged = False   # 新人声帧：语末断点重开
                    self._last_speech_at = time.time()
                    # 锚点只跟真实人声帧（见下：余晖静音帧不刷新）
                    self._last_gate_open_at = time.time()
                    # 第二票说「不像还在说」（像人声但早没声了）：把停嘴锚退回到真正
                    # 最后一次够响的那一帧——秒表从真实的最后一声起算，尾巴在这里
                    # 被按住。退回幅度有界（≤2s：真机量到的尾巴最长 1.07s），免得
                    # 拿很久以前的锚把新一句话看成早已静默。上云门口不受影响。
                    if _voiced is True:
                        self._last_voiced_at = time.time()
                    self._no_harm("live tag", self._live_tag_tick)
                    if _voiced is False:
                        _true_at = getattr(self, "_last_voiced_at", 0.0)
                        _now2 = time.time()
                        if _true_at > 0 and 0 < _now2 - _true_at <= 2.0:
                            self._last_vad_speech_at = min(self._last_vad_speech_at, _true_at)
                            self._last_speech_at = min(self._last_speech_at, _true_at)
                            self._last_gate_open_at = min(self._last_gate_open_at, _true_at)
            else:
                self._vad_true_run_ms = 0.0   # 人声断续：连续计帧清零（武装去抖复位）
                # [vad-tl] 语末断点（2026-11-11 zhp 排障"从真实停嘴到提交"）：
                # 静默满 0.25s（与 silero min_silence 同窗）记一次语末≈时刻。
                # 停嘴锚(_last_vad_speech_at)若晚于它，差值=尾音/呼吸把 silero
                # 人声帧拖住的程度——此前这段零测量，"体感慢"只剩这里盲区。
                # 一次语末只记一条，新人声帧重开。
                _q = time.time() - self._last_vad_speech_at
                if (self._last_vad_speech_at > 0 and _q >= 0.25
                        and not getattr(self, "_vad_end_logged", False)):
                    self._vad_end_logged = True
                    logger.info(
                        "[vad-tl] speech end: quiet0.25 at %.3f true_stop=%.3f last_voice=%.3f",
                        time.time(), time.time() - 0.25, self._last_vad_speech_at)
                    # 停嘴就在后台把「这段话是谁说的」先算出来（提声纹 60~120ms，
                    # 算在 0.5s 等待里）——草稿路投出时直接用，见 _tag_pending_for_flush。
                    self._pre_tag_speaker()
            allows = (
                vad_speech
                or (time.time() - self._last_vad_speech_at < voice_settings.SPEAK_HOLD_S)
            )
            if allows:
                # 唤醒分流门（2026-12-03）：睡着期糊声不上云，见 _wake_gate_permits
                allows = self._wake_gate_permits(pcm, vad_speech)
        else:
            allows = self._energy_gate_allows(pcm)
        # 判定门核心（B3）：人声帧入账。事实=声学门的结论——有 VAD 记 VAD；
        # VAD 不可用时这会儿会话的声学门就是能量门，记它的结论（记成"没人声"
        # 会让关流门在一开流就判"安静满额"，静音期关了又补开）。
        self._core_event("frame", len(pcm), vad_speech if vad_speech is not None else allows)
        if allows:
            # 预滚补偿：门从关到开的瞬间，把攒的先补喂；云端流缺位（按需开流
            # 断流态）就地请求重开，就绪前的帧继续攒（重开线程就绪后一次性补喂）
            if not self._gate_open:
                self._gate_open = True
                self._gate_opened(pcm)
            # 声学静默计时锚点（2026-11-05 zhp 终断语义）：终断从"用户说完
            # 最后"起算——刷新权只给真实人声证据（VAD 人声帧 / 能量真过门，
            # 各自在上方与 _energy_gate_allows 内刷新）。锚点此前挂在门开
            # 上，被 8s 余晖的静音放行帧拖着刷：说完话还得等满余晖+端点窗
            # ≈8.8s 才终断（20:20 实测成句后 8~17s 才出事件的根因）。
            if self._stream is not None:
                # 双写串行化（2026-11-14）：重开线程的环账回放/排水也持锁——
                # 活帧与回放的喂入顺序即 volc 时间轴，乱序=bg/ed 整体错位
                # （声纹两头抖根因之一：回放 100-200KB 网络发送期间活帧插队）
                with self._stream_lock:
                    if self._stream is not None:   # 锁内复查：恰逢关流则转预滚
                        # 活喂锚（首个未锚连接的首批）：与回放/预滚喂入共用零点。
                        # 连接纪元变化（volc_sauc 内部重连：云端时间轴从 0 重来）
                        # → 强制重锚（2026-12-11 区间身份；旧实现只在对象换新
                        # 时锚，内部重连后 bg/ed 全错位）。
                        _ep = getattr(self._stream, "session_epoch", None)
                        if _ep is not None and _ep != getattr(self, "_stream_zero_epoch", None):
                            self._stream_zero_conn = None
                            self._stream_zero_epoch = _ep
                        # 队列也记这一代（2026-12-23）：跨代坐标不通用，旧账
                        # 的区间不再参与重叠对账——新话绝不会被上一代吞掉。
                        self._no_harm("generation", self._buf.set_generation, _ep)
                        _live_abs = self._pcm_dropped + len(self._pcm_ring) - len(pcm)
                        self._note_stream_zero(_live_abs)
                        self._stream.feed(pcm, **_ring_kw(self._stream, _live_abs))
                        self._stream_fed_hi_abs = _live_abs + len(pcm)
                    else:
                        self._preroll_extend(pcm)
            else:
                self._preroll_extend(pcm)
                # 流缺位补开（2026-11-09 zhp"偶发一整句零转写"根修）：重开请求
                # 只在门开的"沿"发一次，若恰逢关流窗口（_stream_creating=True）
                # 被吞，门持续开着却再无人补发——这句话的音频在 3s 滚动 preroll
                # 里全部流失（零 partial、气泡空白），说完停顿再来一句才恢复
                # （"偶发一段一段"的形状）。门开+流缺位是持续状态，就该持续
                # 触发：creating 期间调用零开销（守卫直接 return），creating
                # 一结束下一帧（16ms）立刻补开。失败退避见 _kick_reopen。
                if self._cloud_lazy:
                    self._kick_reopen()
        else:
            # 门关着：攒预滚（32 B/ms × 400ms = 12800 B），旧的丢；
            # 流缺位期放大到 3s（重开握手 0.3~1s 期间的句首也要保住）
            self._preroll_extend(pcm)
            self._gate_open = False
        self._maybe_idle_close_stream()   # 每帧查（余晖期帧也走 allows 分支）

    def _preroll_extend(self, pcm: bytes) -> None:
        cap = voice_stream.preroll_cap(lazy=self._cloud_lazy, stream_absent=self._stream is None)
        self._preroll.extend(pcm)
        if len(self._preroll) > cap:
            del self._preroll[: len(self._preroll) - cap]

    def _preroll_abs(self) -> int:
        """预滚首字节在采集环里的绝对字节位（补喂时带上，云端位置才能对账）。

        各补喂点都在锁内、预滚尾就是环尾（当前帧已入环、还没进预滚），与紧挨
        着的 _note_stream_zero 同一个算式。"""
        return self._pcm_dropped + len(self._pcm_ring) - len(self._preroll)

    def _gate_opened(self, pcm: bytes = b"") -> None:
        """门开瞬间：补喂预滚；云端流缺位则按需重开（异步，不堵事件循环）。

        ``pcm``=触发门开的那一帧：它此刻已入环、还没进预滚（预滚只含门关期
        的旧帧），随后走活喂——补喂跨度必须止于它之前，否则同一帧双送。
        """
        if not self._cloud_lazy:
            if self._preroll:
                with self._stream_lock:
                    if self._stream is not None:
                        self._note_stream_zero(self._pcm_dropped + len(self._pcm_ring) - len(self._preroll))
                        _feed_replay(self._stream, bytes(self._preroll), ring_abs=self._preroll_abs())
                        self.debug_log("preroll_fed", bytes=len(self._preroll))
                        self._preroll.clear()
            return
        if self._stream is None:
            self._kick_reopen()   # preroll 留存——重开线程就绪后一次性补喂
            return
        with self._stream_lock:
            if self._stream is None:
                self._kick_reopen()   # 恰逢关流：转补开（preroll 留存）
                return
            # ── 门关窗环账补喂（2026-12-26 浩普「打断光掐头」根修）────────
            # 门关窗 >400ms 预滚容量时（播报期声学门按住插话句头是常态），句头
            # 早已被预滚容量滚掉，而音频还在 120s 环里。按「当前流已拿到的最新
            # 环字节位」(_stream_fed_hi_abs) 把被按住的跨度从环账一次补喂——
            # 那段音频没进过这条流，补喂零双送。跨度以内含预滚内容，清掉不双喂。
            _end_abs = self._pcm_dropped + len(self._pcm_ring) - len(pcm)
            _start_abs = self._gate_gap_start(_end_abs)
            _fed = False
            if _start_abs is not None and _start_abs < _end_abs:
                # 切片止于 _end_abs（触发帧的环内起点）：触发帧本身随后走活喂，
                # 带上它=同一帧双送（2026-12-26 探针实锤过）
                _data = bytes(
                    self._pcm_ring[_start_abs - self._pcm_dropped:
                                   _end_abs - self._pcm_dropped]
                )
                self._note_stream_zero(_start_abs)
                _feed_replay(self._stream, _data, ring_abs=_start_abs)
                self.debug_log("gate_gap_backfilled",
                               bytes=len(_data), start_abs=_start_abs)
                _fed = True
            elif self._preroll:
                # 门关窗 ≤ 预滚容量（或补喂关）：老路，预滚补喂
                self._note_stream_zero(self._pcm_dropped + len(self._pcm_ring) - len(self._preroll))
                _feed_replay(self._stream, bytes(self._preroll), ring_abs=self._preroll_abs())
                self.debug_log("preroll_fed", bytes=len(self._preroll))
                _fed = True
            self._preroll.clear()
            if _fed:
                # 预滚尾=当前帧的环内起点（触发帧不走补喂，随后活喂）——两条
                # 路喂到的末位相同
                self._stream_fed_hi_abs = _end_abs

    def _gate_gap_start(self, end_abs: int) -> int | None:
        """门开补喂的跨度起点（环绝对位）；None=没有要补的跨度。

        起点=「当前云流已拿到的最新环字节位」(_stream_fed_hi_abs)：之后到
        end_abs 之间的帧全被门按住、没进过这条流。三重界：
          上限 GATE_BACKFILL_B（门关窗可能几分钟长，全补=静音灌回去白烧计费）；
          已消费水位（保险：跨重开的旧窗不重灌已转写内容，与回放入口同纪律）；
          环淘汰线（跨度早被 120s 环滚掉时只补环里还在的部分）。
        水位未知（None，流从未喂过）=没有已知已喂位，无从定跨度 → 不补
        （老路：预滚照喂）。
        """
        cap = self._gate_backfill_cap()
        hi = self._stream_fed_hi_abs
        if cap <= 0 or hi is None or end_abs <= hi:
            return None
        start = max(hi, end_abs - cap, self._consumed_abs_hi,
                    self._pcm_dropped)
        return start if start < end_abs else None

    def _gate_backfill_cap(self) -> int:
        """门关窗补喂上限（字节）：voice_settings.GATE_BACKFILL_B，env
        ASR_GATE_BACKFILL_B 覆盖（0=关，回旧行为）；非法值归缺省。"""
        raw = (os.getenv("ASR_GATE_BACKFILL_B") or "").strip()
        if raw:
            try:
                return max(0, int(raw))
            except ValueError:
                pass
        try:
            return max(0, int(voice_settings.GATE_BACKFILL_B))
        except (TypeError, ValueError):
            return 0

    def _keep_open_in_dialog(self) -> bool:
        """对话档要不要因静默关云流（2026-12-11 zhp 拍板：不关，见
        voice_settings.STREAM_KEEP_OPEN_IN_DIALOG）。回退口 env
        ASR_STREAM_KEEP_OPEN=0/off/false → 回到「安静满 idle 就关」。"""
        v = (os.getenv("ASR_STREAM_KEEP_OPEN") or "").strip().lower()
        if v:
            return v not in ("0", "off", "false", "no")
        return voice_settings.STREAM_KEEP_OPEN_IN_DIALOG

    def _maybe_idle_close_stream(self) -> None:
        """静默超阈值主动断云端流（省计费核心刀；本地档零计费不管）。

        锚点=真实人声（用户锚）∪ ASR 活动（任何人的 partial/成句——旁人
        说话转写照跑、只是不唤醒，不能只看用户锚把旁人句子拦腰掐断）。

        对话档不因静默关（2026-12-11 zhp 拍板）：四档逐档——对话=流开着
        不关，只在云流报错时摘掉重开（_retire_dead_stream）；聆听=下面的
        闲置规则照旧；待机=enter_silent_period 进档即关；静音=壳侧关麦，
        引擎三态保留在下面、随那一档。此前的隐性兜底「每轮关流重开」顺手
        换掉坏流，对话档不再有，所以流报错必须在这里当场认。
        """
        if not self._cloud_lazy or self._stopped:
            return
        if self._kws_verify_at:
            return   # 核对窗有自己的收口（_kws_verify_tick，最多 KWS_VERIFY_MAX_S）
        if self._stream is None or self._stream_creating:
            return
        _err = getattr(self._stream, "_error", None)
        if _err:
            # 流已报错（重连失败/服务端拒绝）：摘掉，门开着下一帧就按需重开
            self._retire_dead_stream(str(_err))
            return
        if self._keep_open_in_dialog() and not self._in_silent():
            return
        if self.floor_active:
            # 云端流开合门（B3）说了算：小满回复进行中不关流；关流要对方静默与
            # 转写收口都满 idle
            if self._core_event("stream_decision") is not stream_gate.Verdict.CLOSE:
                return
        else:
            idle_anchor = max(self._last_gate_open_at, self._last_asr_activity_at)
            if time.time() - idle_anchor <= voice_settings.STREAM_IDLE_CLOSE_S:
                return
        # 关流留痕：开流有 reopened 一行，关流此前只在 debug——「什么时候、按哪套
        # 规则关的」在正式日志里查不到（2026-12-06 日志清点）
        logger.info("voice-asr stream closing (idle, %s)",
                    "floor gate" if self.floor_active else "legacy rule")
        self._kick_idle_close()

    def _kick_reopen(self) -> None:
        if self._handoff_waiting:
            return   # 唤醒句收口中：云端从收口点接管（见 _standby_handoff_close）
        if self._in_standby() and self._standby_detector_ready() \
                and not self._kws_verify_at:
            return   # 待机期只听本地（所有权互斥）：云流不开、不补开（核对窗除外）
        if self._stream is not None:
            return   # 流已在位（重开线程抢先/对话态）：没有要补开的东西
        if self._stream_creating:
            return
        # 日预算闸（2026-12-03）：当日云端流累计超预算 → 拒开（当日休眠，
        # 跨日自动恢复）。已在飞的流不受影响，等自然静默关流收尾。
        if self._cloud_lazy and self._asr_budget_exceeded():
            self._asr_budget_sleep_notice()
            return
        # 失败退避（补开是每帧级调用，失败不能 16ms 一轮地刷）：连续失败走
        # 指数退避 2s→4s→…→封顶 600s（2026-12-03 ASR 配额 403 事故：固定
        # 2s 让握手拒绝每 2s 打一次，一天 4 万+请求继续烧配额且页面气泡
        # 狂刷；指数退避既保住凭据/网络恢复后的自动续上，又把拒绝期的
        # 请求量压到 ~144 次/天）。成功即清零回 2s 档。
        streak = getattr(self, "_reopen_fail_streak", 0)
        wait = min(2.0 * (2 ** min(streak, 6)), 600.0)
        if time.time() - getattr(self, "_last_reopen_fail_at", 0.0) < wait:
            return
        if not self._doubao_ready:
            # 同会话首开那道存在性检查（见 start）：没凭据就没有可开的流，不拿
            # 空凭据去握手——那只会换来一次 400 和一条「语音识别异常」告警。
            return
        self._stream_creating = True
        threading.Thread(target=self._reopen_stream, name="voice-asr-reopen", daemon=True).start()

    def _reopen_stream(self) -> None:
        try:
            if self._stopped:
                return
            stream = self._new_cloud_stream()
            if not stream.start():
                # 与会话首开失败同语义：报页面（asr_error 气泡）
                self._last_reopen_fail_at = time.time()
                self._reopen_fail_streak = getattr(self, "_reopen_fail_streak", 0) + 1
                self._on_stream_error(getattr(stream, "_error", "") or "云端 ASR 流启动失败")
                return
            # 成功：退避清零（下次失败从 2s 档重新起步）
            self._reopen_fail_streak = 0
            with self._stream_lock:
                if self._stopped:
                    orphan = stream        # stop 已收尾：新建的流就地 finish 防泄漏
                else:
                    orphan = None
                    # 环账回放（2026-11-10 zhp 设计"人声锚+环账回放"）：断流缝
                    # 零丢失的主通道。从"断流期首次人声-1.2s 余量"起喂环账——
                    # 余量盖 VAD 触发延迟；往前是 ≥10s 确认静音，几何上碰不到
                    # 已转写内容（零重复）。preroll 内容 ⊂ 环账回放区间，清掉
                    # 防双喂；仅当无锚点（VAD 缺席降级）才退回 preroll 旧路。
                    # （2026-11-14 时序修正：预喂在发布 self._stream 之前完成——
                    # 回放期间到达的活帧走 preroll 不抢流，否则活帧插到回放
                    # 前面，bg/ed 时间轴从第一帧起就错位）
                    onset = self._closed_onset_ring_pos
                    self._closed_onset_ring_pos = None
                    # 交棒优先（2026-12-10）：待机期 onset 早被首个人声帧占住
                    # （断流锚语义=补课断流缝，这里不适用）——交棒开流必须
                    # 从停顿切点起，否则整段已投音频重灌云端。
                    if getattr(self, "_handoff_cut_abs", None):
                        onset = None   # 交棒切点优先于陈旧断流锚
                    zero_abs: int | None = None
                    # 唤醒交棒（2026-12-10）：没有断流锚（待机期流一直缺位，
                    # _closed_onset_ring_pos 早已是几分钟前的陈旧人声）——
                    # 从"此刻环尾 - 交棒余量"回放，落点=收口静音窗内部，
                    # 已投内容一个字节不进云（零重叠），静音窗之后的音频
                    # 全部交给云（零缺口；余量之外的句尾由 preroll 补喂）。
                    _handoff_cut: int | None = None
                    _hc = getattr(self, "_handoff_cut_abs", None)
                    if onset is None and _hc and time.time() - _hc[1] < 10.0:
                        # 唤醒句收口切点（=收口时刻环尾）。10s 时效：预算/
                        # 退避挡下后重试不再补喂旧音频（直接活喂即可）。
                        self._handoff_cut_abs = None
                        _handoff_cut = max(self._pcm_dropped,
                                           min(_hc[0], self._pcm_dropped + len(self._pcm_ring)))
                    if _handoff_cut is not None:
                        start_b = max(0, _handoff_cut - self._pcm_dropped)
                        self._stuck_ban_used = False
                        self._preroll.clear()
                        if start_b < len(self._pcm_ring):
                            data = bytes(self._pcm_ring[start_b:])
                            _feed_replay(stream, data, ring_abs=self._pcm_dropped + start_b)
                            zero_abs = self._pcm_dropped + start_b
                            logger.info(
                                "voice-asr handoff replay: %.1fs（唤醒句收口切点）",
                                len(data) / 32000.0,
                            )
                        if self._preroll:
                            _feed_replay(stream, bytes(self._preroll), ring_abs=self._preroll_abs())
                            self._preroll.clear()
                    elif onset is not None:
                        start_b, _hi_b = voice_stream.replay_start(
                            onset, voice_settings.REPLAY_MARGIN_B, self._pcm_dropped,
                            self._consumed_abs_hi)
                        # 区间账本·回放入口（原则1：补录只喂未消费区间——
                        # 补录=转写前的补课，不是转写后的重考）。已消费水位
                        # 之前的字节已烧毁，剪掉；剪完为空则整段不喂。
                        if _hi_b > start_b:
                            _cut_s = (_hi_b - start_b) / 32000.0
                            if self._ledger_mode() == "enforce":
                                logger.info(
                                    "ledger replay clip: cut %.1fs consumed audio",
                                    _cut_s,
                                )
                                start_b = _hi_b
                            else:
                                logger.info(
                                    "ledger shadow: replay would clip %.1fs consumed",
                                    _cut_s,
                                )
                        # 带锚重开=断流期有人声、正规补转写在途 → 恢复禁手开窗
                        # （新回合：STUCK 禁手额度一并复位）
                        self._stuck_ban_used = False
                        self._open_retranscribe_window()
                        # 防双喂清空必须在回放喂入之前：回放网络发送期间到达的
                        # 活帧落 preroll，喂后再清会把它们误吞（时间轴缺口）
                        self._preroll.clear()
                        if start_b < len(self._pcm_ring):
                            data = bytes(self._pcm_ring[start_b:])
                            _feed_replay(stream, data, ring_abs=self._pcm_dropped + start_b)
                            zero_abs = self._pcm_dropped + start_b
                            self.debug_log("ring_replay_fed", bytes=len(data), start_b=start_b)
                        # 回放发送期间到达的帧紧接补喂消缝（时间轴不断；
                        # 发布 self._stream 后到达的由活喂自然接管）
                        if self._preroll:
                            _feed_replay(stream, bytes(self._preroll), ring_abs=self._preroll_abs())
                            self._preroll.clear()
                    elif self._preroll:
                        zero_abs = self._pcm_dropped + len(self._pcm_ring) - len(self._preroll)
                        _feed_replay(stream, bytes(self._preroll), ring_abs=self._preroll_abs())
                        self.debug_log("preroll_fed_reopen", bytes=len(self._preroll))
                        self._preroll.clear()
                    if zero_abs is not None:
                        self._note_stream_zero(zero_abs, conn=stream)
                    self._stream = stream
                    # 重开观测（2026-12-05「播报中无法转写」11:35 死窗排障）：
                    # 开流是静默动作，死窗归因缺一手信息——开流时刻+回放时长
                    # 一条到底。回放 0s=睡着期开流却没带上断流缝音频（链路病）。
                    logger.info(
                        "voice-asr stream reopened: replay=%.1fs since_fail=%.1fs",
                        (len(self._pcm_ring) - max(zero_abs - self._pcm_dropped, 0)
                         if zero_abs is not None else 0.0) / 32000.0,
                        time.time() - getattr(self, "_last_reopen_fail_at", 0.0),
                    )
                    # 发布后立即排水（仍在锁内）：回放窗口期间到达、落在
                    # preroll 里的活帧按序补喂——门开着也没人冲预滚，缺排水
                    # 这段话就从流里消失（ASR 断文）
                    if self._preroll:
                        _feed_replay(self._stream, bytes(self._preroll), ring_abs=self._preroll_abs())
                        self._preroll.clear()
                    # 已喂水位随新连接重记（2026-12-26 门关窗补喂的基准）：回放+
                    # 排水喂到环尾；什么都没喂（无锚无预滚）=流还没拿到任何环
                    # 字节，水位留 None——首个活喂帧再记
                    self._stream_fed_hi_abs = (
                        self._pcm_dropped + len(self._pcm_ring)
                        if zero_abs is not None else None
                    )
            if orphan is not None:
                orphan.finish()
        finally:
            self._stream_creating = False

    def _kick_idle_close(self) -> None:
        if self._stream_creating:
            return
        self._stream_creating = True
        threading.Thread(target=self._idle_close_stream, name="voice-asr-idle-close", daemon=True).start()

    def _idle_close_stream(self) -> None:
        try:
            with self._stream_lock:
                stream, self._stream = self._stream, None
                self._stream_fed_hi_abs = None   # 换流：旧连接的已喂水位作废
            if stream is not None:
                stream.finish()   # 主动 finish（不是饿死等 45000081），干净收尾
                self.debug_log("stream_idle_closed")
        finally:
            self._stream_creating = False

    def _retire_dead_stream(self, why: str) -> None:
        """摘掉已报错的云流（对话档不关流的配套，2026-12-11）。

        摘流=当场把 self._stream 置空：活帧转预滚，门开着下一帧按需重开
        （_kick_reopen 每帧都试）。收尾（发尾包/关连接/放留底）放后台线程
        ——坏流的 finish 可能要等到超时，不能卡音频线程，也不占
        _stream_creating（补开不等它；它只动自己那条连接，与新流无交集）。
        """
        with self._stream_lock:
            stream, self._stream = self._stream, None
            self._stream_fed_hi_abs = None   # 换流：旧连接的已喂水位作废（重开回放重记）
        if stream is None:
            return
        self._note_retire_anchor()
        logger.info("voice-asr stream retired (dead): %s", (why or "")[:120])
        threading.Thread(target=self._finish_detached, args=(stream,),
                         name="voice-asr-retire", daemon=True).start()

    def _note_retire_anchor(self) -> None:
        """摘流时补断流锚：流在位时人声起点不记锚（见 feed_pcm），这句话的
        开头已经喂进了坏流——按人声起点把锚补上，重开就从这里回放环账，
        说进坏流的那句话由区间账本剪掉已投部分后补转写。没在说话/锚已在
        就不补（交给预滚旧路）。"""
        started = float(getattr(self, "_vad_speech_started_at", 0.0) or 0.0)
        now = time.time()
        if self._closed_onset_ring_pos is not None or started <= 0.0 \
                or now - started > 15.0:
            return
        tail_abs = self._pcm_dropped + len(self._pcm_ring)
        self._closed_onset_ring_pos = max(
            self._pcm_dropped, tail_abs - int((now - started) * 32000))

    def _finish_detached(self, stream: Any) -> None:
        try:
            stream.finish()
        except Exception:
            logger.debug("dead stream finish failed", exc_info=True)

    def note_playback_level(self, rms_dbfs: float, *, playing: bool,
                            muted: bool) -> None:
        """前端遥测收口（voice_ws_routes 上行 playback_level，约 150ms 一条）：
        实际播出的数字电平入滚动窗。只攒证据不做判决——放宽量在
        _effective_gate_db 里按窗算。窗长 PLAYBACK_LEVEL_WINDOW_S，旧样本随手
        裁掉；坏值（NaN/inf，dbfs 不可能出 ±1000 外）整条丢弃不进窗。"""
        try:
            v = float(rms_dbfs)
        except (TypeError, ValueError):
            return
        if not -1000.0 < v < 1000.0:   # NaN 比较为 False，±inf 也落不进
            return
        now = time.time()
        self._pb_level.append((now, v, bool(playing), bool(muted)))
        keep = now - voice_settings.PLAYBACK_LEVEL_WINDOW_S
        while self._pb_level and self._pb_level[0][0] < keep:
            self._pb_level.popleft()

    def _effective_gate_db(self) -> float:
        """能量门当前生效阈值：基础线（sens_energy_gate_db，缺省 -45）只随播出
        响度往下放宽，永不上调。

        公式：播出比参考电平（PLAYBACK_LEVEL_REF_DBFS，env
        ASR_PLAYBACK_LEVEL_REF_DBFS）轻 X dB → 阈值降 X dB（残余回声近似等量
        变轻，压着的余量还给真人的人声），最多降 MAX_RELAX_DB，且不低于
        FLOOR_DBFS（别掉到噪声底以下）。门控开着但没有可信遥测——没收到
        playback_level / 样本过期 / 停播（playing=false）/ 静音（muted=true）
        ——原样返回基础线=老行为，绝不放开成 -inf。播出电平取窗内可样本的
        RMS 最大值：说话间隙的瞬时低电平不松门，音量真正调小才松。
        """
        base = float(self._sens.get("energy_gate_db", -45.0))
        if base <= -69.0:
            return base   # 门本来就关着，无处放宽
        if not self._playback_loudness_gate_on():
            return base
        now = time.time()
        keep = now - voice_settings.PLAYBACK_LEVEL_WINDOW_S
        while self._pb_level and self._pb_level[0][0] < keep:
            self._pb_level.popleft()
        live = [s for s in self._pb_level if s[2] and not s[3]]
        if not live:
            return base
        try:
            ref = float(os.getenv("ASR_PLAYBACK_LEVEL_REF_DBFS")
                        or voice_settings.PLAYBACK_LEVEL_REF_DBFS)
            relax = float(os.getenv("ASR_PLAYBACK_LEVEL_MAX_RELAX_DB")
                          or voice_settings.PLAYBACK_LEVEL_MAX_RELAX_DB)
            floor_db = float(os.getenv("ASR_PLAYBACK_LEVEL_FLOOR_DBFS")
                             or voice_settings.PLAYBACK_LEVEL_FLOOR_DBFS)
        except Exception:
            ref = voice_settings.PLAYBACK_LEVEL_REF_DBFS
            relax = voice_settings.PLAYBACK_LEVEL_MAX_RELAX_DB
            floor_db = voice_settings.PLAYBACK_LEVEL_FLOOR_DBFS
        delta = min(max(ref - max(s[1] for s in live), 0.0), max(0.0, relax))
        # FLOOR clamp 不得把阈值抬回基础线以上（自定义基础线本就低于 FLOOR 时
        # 只认基础线）——「只许更低，永不上调」是硬口径。
        return max(base - delta, min(floor_db, base))

    def _energy_gate_allows(self, pcm: bytes) -> bool:
        gate_db = self._effective_gate_db()
        if gate_db <= -69.0:
            return True  # 门控关闭
        db = voice_stream.frame_dbfs(pcm)
        now = time.time()
        if db >= gate_db:
            self._last_loud_at = now
            # 真声过门 → 终断静默锚点归零（余晖放行的静音帧不刷——
            # 否则说完话锚点被余晖拖着走，终断要等满 8s 余晖）
            self._last_gate_open_at = now
            return True
        # 说话态余晖：刚说过话的静音帧放行（ASR VAD 断句需要句尾静音）
        return now - self._last_loud_at < voice_settings.SPEAK_HOLD_S

    def _playback_energy_frame(self, pcm: bytes, vad_speech) -> bool | None:
        """播报期人声的第二票：这一帧算不算人声（档位 off 的帧不进这里）。

        窗外 / 能量线关着 / Silero 本来就没说有人声 → 原样返回（本门不发言）。
        播报窗内 Silero 说有人声 → 量这一窗够不够响：够=人声；不够=残声，on 档
        返回 False（按"没人声"走）。窗的口径与噪声剥离门的豁免窗同款
        （_tts_echo_suspect）——豁免到哪，第二票就投到哪。
        shadow 与 on 走同一段代码，只差返回值：影子档把结论记进账、行为不变，
        窗结束时留一行对账（_playback_energy_close）。"""
        mode = self._playback_energy_gate_mode()
        st = self._pb_eg
        # 开着的窗每帧都要看它关没关；没开窗、这一帧 Silero 又没说有人声，就不必问窗
        if st is None and not vad_speech:
            return vad_speech
        in_win = self._tts_echo_suspect()
        if st is not None and not in_win:
            self._playback_energy_close()
            st = None
        if not vad_speech or not in_win:
            return vad_speech
        gate_db = self._effective_gate_db()   # 随播出响度放宽（回声门，只降不升）
        if gate_db <= -69.0:
            # 能量线关着=第二票无从量：不拦，留一句话说明这一档为什么没动静
            self._playback_energy_close()
            if not self._pb_eg_line_off_logged:
                self._pb_eg_line_off_logged = True
                logger.info("web-voice play-energy: energy line off (sens_energy_gate_db<=-69)"
                            " — 播报期没有第二票，不拦")
            return vad_speech
        db = voice_stream.frame_dbfs(
            bytes(self._pcm_ring[-voice_settings.PLAYBACK_ENERGY_WINDOW_B:]))
        if st is None:
            st = {"at": time.time(), "loud_ms": 0.0, "quiet_ms": 0.0, "runs": 0.0,
                  "run_ms": 0.0, "run_peak": -100.0, "loud_peak": -100.0,
                  "run_peak_max": -100.0, "longest_ms": 0.0, "gate": gate_db}
            self._pb_eg = st
        frame_ms = len(pcm) / 32.0   # 16k/16bit mono = 32B/ms
        loud = db >= gate_db
        if loud:
            st["loud_ms"] += frame_ms
            st["loud_peak"] = max(st["loud_peak"], db)
            self._playback_energy_run_end(st)
        else:
            st["quiet_ms"] += frame_ms
            st["run_ms"] += frame_ms
            st["run_peak"] = max(st["run_peak"], db)
        return True if (loud or mode != "on") else False

    @staticmethod
    def _playback_energy_run_end(st: dict[str, float]) -> None:
        """一段连续的"Silero 说有人声、但不够响"到此为止：记进账。"""
        if st["run_ms"] <= 0:
            return
        st["runs"] += 1
        st["longest_ms"] = max(st["longest_ms"], st["run_ms"])
        st["run_peak_max"] = max(st["run_peak_max"], st["run_peak"])
        st["run_ms"] = 0.0
        st["run_peak"] = -100.0

    def _playback_energy_close(self) -> None:
        """播报窗结束：留一行对账后清窗（影子档拿它看线画得对不对，on 档看拦了什么）。"""
        st = self._pb_eg
        if st is None:
            return
        self._pb_eg = None
        self._playback_energy_run_end(st)
        logger.info(
            "web-voice play-energy[%s]: window=%.1fs loud=%.2fs(loud_peak=%.1fdBFS)"
            " quiet=%.2fs(runs=%d longest=%.2fs run_peak=%.1fdBFS) gate=%.1fdBFS verdict=%s",
            self._playback_energy_gate_mode(), time.time() - st["at"],
            st["loud_ms"] / 1000, st["loud_peak"], st["quiet_ms"] / 1000, int(st["runs"]),
            st["longest_ms"] / 1000, st["run_peak_max"], st["gate"],
            "would-suppress" if self._playback_energy_gate_mode() == "shadow" else "suppressed",
        )

    def _note_stream_zero(self, first_abs: int, conn: object | None = None) -> None:
        """记录当前流连接的音频零点（首个喂入批的首字节，环绝对坐标）。

        definite bg/ed 的零点=连接的音频起点，不是采集起点：懒流重开带环账
        回放，零点随连接漂移。2026-11-14 声纹两头抖根修——此前切片按采集
        坐标系算，首次重开后全部错位：错回过去抓到本人早先真声=媒体声误纳
        （sim 0.5x），抓到静音=本人误拒（0.34）。连接不变零点不变，换连接
        首批重锚。回放路径在发布 self._stream 之前喂入，须显式传 conn。"""
        if conn is None:
            conn = self._stream
        if self._stream_zero_conn is not conn:
            self._stream_zero_conn = conn
            self._stream_zero_ring_byte = first_abs
            # 纪元随零点一起记（2026-12-12）：回放/预滚路径在这里锚了零点，活喂
            # 路径却只认纪元——不记的话每个会话的第一条连接上，第一个活帧一看
            # 「纪元对不上（空≠0）」又把零点重锚到活帧起点，回放那几秒的坐标整体
            # 错位（定稿 bg/ed 偏大一段回放；区间账本、声纹切片、核对窗跟着错）。
            self._stream_zero_epoch = getattr(conn, "session_epoch", None)
            self.debug_log("stream_zero_anchored", byte=first_abs)

    def _slice_sentence_pcm(self, bg_ms: int, ed_ms: int, *,
                            max_bytes: int = 128000) -> bytes | None:
        """按 definite bg/ed 从环缓切出本句的 PCM。不在范围内返回 None。

        bg/ed 零点=流连接的音频起点（见 _note_stream_zero）——按连接锚
        对账，不按采集坐标系。max_bytes：超长裁尾的上限（声纹用缺省的尾 4s；
        话语存档要整句，另传大值）。

        2026-12-17 根修（真机实测：连接内第 2/3/4 句偏早 1.4s/10s/20s，切到
        的全是静音或别处）：上行是挑着发的——VAD 门关着的帧不进云流，所以
        云端位置和采集环位置只在「连接以来没漏过帧」时才是直线关系，越过一次
        安静/播报就整体偏早，越久越偏。流自己记着「真正发出去的每一段音频 ↔
        采集环位置」的账（ring_abs_at）时按账对账；不记账的流（本地档/别的
        provider/替身）退回直线换算。只认明确声明了的流（accepts_ring_abs is
        True）——泛用替身身上 getattr 什么都「有」，不能拿它当声明。"""
        _stream = self._stream
        mapper = (_stream.ring_abs_at
                  if getattr(_stream, "accepts_ring_abs", False) is True else None)
        if mapper is not None:
            _s, _e = mapper(bg_ms), mapper(ed_ms)
            if _s is None or _e is None:
                return None  # 对不上账（比账本还早，或离最晚发出去的音频太远）
            start_b = _s - self._pcm_dropped
            end_b = _e - self._pcm_dropped
        else:
            zero = self._stream_zero_ring_byte
            if zero is None:
                return None  # 无已锚定连接，bg/ed 无从对账（调用方尾 2s 兜底）
            start_b = zero + int(bg_ms * 32) - self._pcm_dropped
            end_b = zero + int(ed_ms * 32) - self._pcm_dropped
        if start_b < 0 or end_b > len(self._pcm_ring) or end_b - start_b < 16000:
            return None  # 已被环缓淘汰或太短
        if end_b - start_b > max_bytes:  # >4s 裁尾（火山大段 definite 稀释声纹，实测 sim 0.32 全不中）
            start_b = end_b - max_bytes
        return bytes(self._pcm_ring[start_b:end_b])

    def _archive_utterance(self, text: str, speaker_label: str, row_id: int | None,
                           *, silent: bool) -> None:
        """话语存档钩子（2026-12-17）：上一行之后攒的句切片连同行号交给
        utterance_archive，然后清空。静默期的汇总行不收（那一段的音频不是
        「这一句」的）。只加不改：不碰声纹分支的 _utt_pcm_chunks，旧 hover
        标注不会因此回来。"""
        chunks, self._archive_chunks = self._archive_chunks, []
        if silent or row_id is None or not chunks:
            return
        body = (text[len(speaker_label) + 1:]
                if speaker_label and text.startswith(speaker_label + "：") else text)
        try:
            from infrastructure.perception import utterance_archive

            utterance_archive.capture(self.instance_id, row_id, body, speaker_label,
                                      b"".join(chunks)[-960000:], at=time.time())   # 单行 30s 上限
        except Exception:
            logger.debug("utterance archive failed", exc_info=True)

    # ── 日常标注（2026-11-09 zhp 闭环：话语级 PCM 保留 + hover 标注入档）──

    _ANNOTATABLE_MAX = 10   # 保留段数（内存 ring，会话 stop 即清）

    _VP_TMP_SIM = 0.55      # 聚类归并线（注册档 0.45 之上收紧：宁拆错不并错）
    _VP_TMP_MAX = 6
    _VP_TMP_LABELS = ("甲", "乙", "丙", "丁", "戊", "己")

    def _vp_tmp_assign(self, emb) -> str:
        """未知声纹临时聚类（测试功能）：返回「未知·甲」式标签；池满返回 ""。"""
        import numpy as _np

        v = _np.asarray(emb, dtype=_np.float32).flatten()
        nv = max(1e-6, float(_np.linalg.norm(v)))
        best_tid, best_sim = "", 0.0
        for tid, rec in self._vp_tmp.items():
            a = _np.asarray(rec["emb"], dtype=_np.float32)
            sim = float(_np.dot(a, v) / (max(1e-6, float(_np.linalg.norm(a))) * nv))
            if sim > best_sim:
                best_sim, best_tid = sim, tid
        if best_tid and best_sim >= self._VP_TMP_SIM:
            rec = self._vp_tmp[best_tid]
            a = _np.asarray(rec["emb"], dtype=_np.float32)
            merged = a * rec["n"] + v          # list*int 是重复拼接，必须先转数组
            rec["emb"] = (merged / (rec["n"] + 1)).tolist()
            rec["n"] += 1
            return rec["label"]
        if len(self._vp_tmp) >= self._VP_TMP_MAX:
            return ""
        self._vp_tmp_n += 1
        tid = f"tmp_{self._vp_tmp_n}"
        self._vp_tmp[tid] = {"emb": v.tolist(),
                             "label": f"未知·{self._VP_TMP_LABELS[self._vp_tmp_n - 1]}",
                             "n": 1}
        return self._vp_tmp[tid]["label"]

    def _register_annotatable(self, text: str, speaker_label: str) -> tuple[int, str]:
        """把本 utterance 累积的句切片登记为可标注段。返回 (aid, quality)。

        无切片（bg/ed 全错位且环尾不足）→ (0, "unavailable")，前端不挂标注。
        红线：只留内存不落盘；超容量淘汰最旧；stop 即清。"""
        if not self._utt_pcm_chunks:
            return 0, "unavailable"
        pcm = b"".join(self._utt_pcm_chunks)[-960000:]   # 整段 30s 上限（留尾）
        self._utt_pcm_chunks = []
        try:
            from infrastructure.perception.voiceprint import assess_quality

            quality = assess_quality(pcm)
        except Exception:
            quality = "unavailable"
        self._next_aid += 1
        aid = self._next_aid
        self._annotatables[aid] = {
            "pcm": pcm, "text": text, "speaker": speaker_label,
            "quality": quality, "at": time.time(),
            "matched_id": self._utt_matched_id,   # 归属标注时给原误配档案自动记负样
        }
        while len(self._annotatables) > self._ANNOTATABLE_MAX:
            self._annotatables.pop(next(iter(self._annotatables)))
        return aid, quality

    def annotate_utterance(self, aid: int, speaker_id: str = "",
                           label: str = "", reject: str = "",
                           reject_matched: bool = False) -> dict:
        """标注语义唯一入口（能力层，前端/路由只传 aid+意图）。

        归属语义（2026-11-11 zhp 定稿）：标注=「这句是 Y 说的」，一次动作双侧生效——
        * Y=已有档案：好质量吸锚；嘈杂只生效标签（脏嵌入入池=污染档案，
          质心漂移同病——吸样门保留，标注门取消）
        * Y=新名字：建档；好质量立首锚；嘈杂建空档（identify 跳过空锚点，
          来一句干净的就自然开始吸样）
        * 原误配档案（entry.matched_id≠Y）自动记负样本（好质量才记——脏
          负样本抬错边界）；仅「不是 TA」同此质量门
        * reject_matched=True：「不是 TA」不指定是谁（2026-11-11 zhp：不该
          强制选档案）——对原误配档案记负样，不吸锚不建档
        """
        entry = self._annotatables.get(int(aid)) if aid else None
        if entry is None:
            return {"ok": False,
                    "reason": "这段的音频已不在保留窗内（仅保留最近 10 段）"}
        quality = entry.get("quality") or "unavailable"
        try:
            from infrastructure.perception.speaker_registry import get_speaker_registry
            from infrastructure.perception.voiceprint import embed

            registry = get_speaker_registry(self.instance_id)
            emb = embed(entry["pcm"]) if quality == "good" else None
            if quality == "good" and emb is None:
                quality = "unavailable"   # 有质量分但提不出嵌入 → 走标签档
            matched_id = str(entry.get("matched_id") or "")
            _noisy = "（音质一般，未吸样——不影响档案质量）"

            def _neg_original(target_id: str) -> str:
                """归属≠原误配 → 原档案自动吃负样本（好质量才记）。"""
                if not (matched_id and target_id
                        and matched_id != target_id and emb is not None):
                    return ""
                prof = registry.reject_for(matched_id, emb)
                return f"；原误配「{prof.label}」已记负样本" if prof else ""

            if reject_matched:
                # 「不是 TA」不指定是谁（2026-11-11 zhp：不该强制选档案）——
                # 对原误配档案记负样，不吸锚不建档。语义=「认错人了」的纠错。
                if not matched_id:
                    return {"ok": False,
                            "reason": "这段当时没被认成任何档案（说话人占位），无需记负样本"}
                if emb is None:
                    return {"ok": False, "quality": quality,
                            "reason": "这段音质一般，嵌入不可靠——负样本请挑干净的语音记"}
                prof = registry.reject_for(matched_id, emb)
                if prof is None:
                    return {"ok": False, "reason": "档案不存在"}
                return {"ok": True, "speaker_id": matched_id,
                        "label": prof.label,
                        "hint": f"已记负样本：这段不是「{prof.label}」，今后相似声音不再认成 TA"}
            if reject:
                if emb is None:
                    return {"ok": False, "quality": quality,
                            "reason": "这段音质一般，嵌入不可靠——负样本请挑干净的语音记"}
                prof = registry.reject_for(reject, emb)
                if prof is None:
                    return {"ok": False, "reason": "档案不存在"}
                return {"ok": True, "speaker_id": reject,
                        "label": prof.label,
                        "hint": f"已记负样本：这段不是「{prof.label}」，今后相似声音不再认成 TA"}
            if speaker_id:
                prof = registry.get(speaker_id)
                if prof is None:
                    return {"ok": False, "reason": "档案不存在"}
                neg = _neg_original(speaker_id)
                if emb is not None:
                    mode, prof = registry.absorb(speaker_id, emb)
                    if prof is None:
                        return {"ok": False, "reason": "档案不存在"}
                    hint = (f"已标注为「{prof.label}」"
                            + ("，新增了一条声纹模式" if mode == "new_anchor"
                               else "，融入了既有模式"))
                else:
                    mode = "labeled"   # 标签档（嘈杂未吸样）
                    hint = f"已标注为「{prof.label}」{_noisy}"
                return {"ok": True, "mode": mode, "speaker_id": prof.speaker_id,
                        "label": prof.label, "hint": hint + neg}
            if not label:
                return {"ok": False, "reason": "新建声纹需要名字"}
            if emb is not None:
                prof = registry.enroll_speaker(emb, label=label)
                hint = f"已新建声纹「{prof.label}」，要让它叫醒 TA 请去设置里设为主要"
                mode = "new_anchor"
            else:
                prof = registry.ensure_profile(label)
                hint = f"已新建声纹「{prof.label}」{_noisy}；TA 再说一句干净的语音就会开始吸样"
                mode = "labeled"
            neg = _neg_original(prof.speaker_id)
            return {"ok": True, "mode": mode, "speaker_id": prof.speaker_id,
                    "label": prof.label, "hint": hint + neg}
        except Exception as exc:
            logger.warning("annotate utterance failed", exc_info=True)
            return {"ok": False, "reason": f"标注失败：{exc}"}

    def stop(self) -> dict[str, Any]:
        self._stopped = True
        deadline = time.time() + 3.0
        while self._stream_creating and time.time() < deadline:
            time.sleep(0.05)   # 在建流收尾再摘，防 stop 与重开竞态漏 finish
        self._silent_buf = []
        self._silent_until = 0.0
        with self._stream_lock:
            stream, self._stream = self._stream, None
        if stream is not None:
            stream.finish()
        self._flush_pending(force=True)
        summary = {
            "instance_id": self.instance_id,
            "seconds": round(time.time() - self.started_at, 1),
            "sentences": self._sentences,
            "dropped_echo": self._dropped_echo,
        }
        self._flush_transcript()
        self._annotatables.clear()   # 隐私红线：标注音频只留内存，会话止即清
        self._utt_pcm_chunks = []
        self._archive_chunks = []
        return summary

    # ── RTASR 回调（接收线程）──────────────────────────────────────────────

    def _on_partial(self, text: str, key: int | None = None) -> None:
        if self._enroll_left > 0:
            return   # 注册模式：转写只入档，草稿/打断链路全部不走
        # 待机命中后的核对窗（2026-12-12）：草稿里转写出名字=当场确认进对话，
        # 这条接着往下走；还没名字=不上屏、不入队、不判打断（长句不用等到句末）。
        if self._kws_verify_at:
            if not self._kws_verify_pass(text, final=False):
                return
        elif self._kws_stale_transcript():
            return
        # ── 播报中回声残段入口闸（2026-12-05 自打断+回声明显实证）──────
        # NS 门播报豁免后 AEC 残段直达 ASR；与回声窗口**逐字包含**（或近逐
        # 字 ≥0.85 且 ≥10 字，见 _echo_residue_hit）的 partial=自己播报的转
        # 写残片，入口即弃：不显字幕、不喂断句草稿、不触发打断。句级同声
        # 纹硬杀仍作后备。
        # 11:48 实弹改制：裸 coverage（≥0.5）对虚词中文系统性虚高——真人
        # 短句「我想看一」对任意播报文本都撞 0.75 被误杀，播报中字幕开不
        # 出来（「无法正常转写」主诉）；逐字包含才是残段的无歧义签名。
        _t0 = (text or "").strip()
        _t0_is_echo = bool(_t0) and echo.residue_hit(
            _t0, self._recent_echo_window(), min_len=6
        )
        # ── 队列为准（2026-12-11 zhp「以落到实处的队列为唯一事实源」）：打断/
        # 插话只认转写队列收下的内容，不认云端返回的那一瞬间。队列的只读预演
        # 先答「这条草稿我收不收」——不收（已投区间的重识别 / 与已投内容全等 /
        # 已投前缀对不上的改写）就没有未投递的新字：不判、不刷计时、不开话轮。
        # 句子身份=音频区间（2026-12-11）：ASR 的 start_time（相对连接零点）
        # 换算成环绝对字节就是这句话的身份证。无零点（本地档/交棒期）传
        # None——那条路同一时刻唯一写者，队列退化为纯前缀续写。
        t = (text or "").strip()
        _bg_p = self._sentence_abs(key) if key is not None else None
        _src = self._floor_source()
        _queue_takes = True
        if t and _src != "raw":
            _queue_takes = self._buf.accepts_partial(t, bg=_bg_p)
            if not _queue_takes and _src == "queue":
                self._log_floor_skip("partial")
                return
        # ── 判定门核心（B3）：回声 / 发言权 / 打断一次出判决 ──────────────
        # floor 模式它说了算；shadow 模式只拿它的结论与下面的旧门对账。
        _want_floor = self.floor_active
        _v = self._core_event(
            "transcript", _t0, final=False,
            other_allowed=(self._other_allowed(_t0, bg_ms=key, bg_abs=_bg_p) if _want_floor
                           else self._speaker_allowed_cached()),
        )
        _floor = _want_floor and _v is not None   # 核心刚出错（_v=None）= 这一条退回旧门
        _legacy_drop = bool(_t0) and self._tts_echo_suspect() and _t0_is_echo
        if _floor and _v is not None:
            _drop = _v.echo          # 回声：不算发言权、不交付、不显字幕
        else:
            _drop = _legacy_drop
        if _drop:
            logger.info("partial dropped (echo residue during playback): %r", _t0[:24])
            return
        if _floor and _v is not None and _v.interrupt:
            self._floor_interrupt(_t0, reason=_v.reason)
        if (_src == "shadow" and not _queue_takes and _floor
                and (_v.took_floor or _v.interrupt)):
            logger.info(
                "floor-source shadow: partial judged on raw text but the queue takes "
                "nothing (took_floor=%s interrupt=%s)", _v.took_floor, _v.interrupt,
            )
        # 杂音空转保护（2026-10-30 zhp：停嘴很久灰字还挂着、事件迟迟不发）：
        # partial 是"当前句累积全量"——真人说话时每次 partial 都带新字；
        # 文本为空/与上次相同 = 没有新语音内容（背景杂音触发的转写抖动），
        # 不刷新语末计时，否则停嘴后杂音会把 hold 窗口无限重置。
        if t and t != self._last_partial_text:
            now_perf = time.time()
            gap = now_perf - self._last_partial_perf_at   # 与上一个带新字的 partial 的间隔（卡顿体感=此值大）
            first = self._first_partial_perf_at == 0.0
            logger.info(
                "[asr-perf] provider=%s partial#%d gap=%.2fs %s len=%d text=%s",
                getattr(self, "_perf_provider", "?"), self._partial_perf_n + 1, gap,
                "首字" if first else "", len(t), t[:20],
            )
            self._partial_perf_n += 1
            self._last_partial_perf_at = now_perf
            if first:
                self._first_partial_perf_at = now_perf
            self._last_asr_activity_at = time.time()  # ASR 流活动（技术层活性，照刷）
            self._last_partial_new_at = time.time()    # asr_active 判据（技术层）
            self._last_text_change_at = time.time()    # 字变了（「说完了」规则的字钟）
            # 断言语义层刷新资格（2026-11-02 zhp 注意力设计："还在说"
            #    的延长信号只来自关注声纹——环境声/非关注人的转写字不刷
            #    断句计时）── 两道资格：非回声 ∪ 关注声纹（实时缓存代理；
            #    degraded/判不了=放行 fail-open，误切未说完的话比迟收更伤）。
            # floor 模式回声已在入口判过（_v.echo），不再用覆盖率近似。
            if _floor and _v is not None:
                _echo_like = _v.echo
            else:
                _echo_like = (
                    self._tts_echo_suspect()
                    and echo.text_coverage(t, self._recent_echo_window())
                    >= float(self._sens.get("echo_cov", 0.6))
                )
            if not _echo_like:
                _vp = self._speaker_is_user_now()  # 实时声纹（0.6s 限频，主动保新鲜
                if _vp is not False:               # ——不能读缓存：非播报期 barge 不跑）
                    self._last_speech_at = time.time()
        if t:
            self._last_partial_text = t
        # 话轮开启（2026-11-05 终断 36s 事故根因）：partial 只走草稿链路
        # 不设 _utterance_open，"杂音短句守卫"（confirmed_off==0 且
        # live_delta 空 <4 字且非话轮中 → 不成段）会把**无句末标点的纯
        # partial 话轮**每 0.1s 全部拦下，直到 definite 到达才放行——豆包
        # 持续流 definite 憋 36s，事件就挂 36s。有草稿入队=话轮开着。
        self._utterance_open = True
        self._buf.feed_partial(t, bg=_bg_p)
        # 胶囊推队列视图而非 ASR 原始全量：已投递内容出队即从现场消失
        #（zhp 2026-11-06 "形成事件出去时，删除掉已投递的"）
        self._push({"type": "partial", "text": self._buf.pending_preview()})
        if not _floor:
            self._maybe_barge_in(text)   # 旧打断门（floor 模式由入口的判决取代）

    # 实时声纹缓存（partial 级打断判据）：同一人声段 0.6s 内复用结论
    _barge_vp_at = 0.0
    _barge_vp_user: bool | None = None
    _last_user_hit_at = 0.0     # 用户声纹最近命中时刻（连续性低门槛基准）

    # 注意力默认值（apply_settings 可覆盖）：user=只听注册用户
    attention = "user"

    # 关注声纹集合（2026-11-02 zhp 注意力机制）：None=默认"全部声纹人"
    # （注册表 user 档；多成员注册扩展后自然多人——张三李四交替=同一轮
    # 连续内容，集体沉默才截断）；listen 指定后=单人集合（以 TA 的停顿做
    # 截断，其他人说话不延长轮次）。session 级属性：页面重连重建会话
    # =天然重置回默认。
    attended_ids: set | None = None

    def _attended_ids(self) -> set:
        """当前关注声纹集合（默认全部注册声纹人）。"""
        if self.attended_ids is not None:
            return self.attended_ids
        try:
            from infrastructure.perception.speaker_registry import (
                get_speaker_registry,
            )

            p = get_speaker_registry(self.instance_id).get_user_profile()
            return {p.speaker_id} if p else set()
        except Exception:
            return set()

    def set_attention_speaker(self, name: str) -> str:
        """listen 指定关注声纹人（可覆盖；session 级，重连重置）。"""
        name = (name or "").strip()
        if not name or name.lower() in ("all", "全部", "默认"):
            self.attended_ids = None
            return "已恢复默认：听全部声纹人（集体沉默才截断）"
        try:
            from infrastructure.perception.speaker_registry import (
                get_speaker_registry,
            )

            reg = get_speaker_registry(self.instance_id)
            with reg._lock:
                for p in reg._profiles.values():
                    if name in (p.label or "", p.speaker_id):
                        self.attended_ids = {p.speaker_id}
                        return f"已只听「{p.label}」：以 TA 的停顿做截断，其他声音不延长轮次"
                names = "、".join(p.label or p.speaker_id
                                  for p in reg._profiles.values()
                                  if p.role == "user" and p.speaker_id != "agent_tts")
            return f"没有叫「{name}」的声纹人（可用：{names or '无'}）"
        except Exception:
            return f"指定失败：{name}"

    def _in_attended(self, profile: Any) -> bool:
        """说话人是否在关注集合。默认（未指定）= role user 档——与"全部
        声纹人"集合的构建规则等价（集合即注册表 user 档），且对未来多成员
        role 与测试桩天然兼容；指定模式 = 精确 id 匹配。"""
        if self.attended_ids is not None:
            return getattr(profile, "speaker_id", "") in self.attended_ids
        return getattr(profile, "role", "") == "user"

    def attention_label(self) -> str:
        """当前关注集合的可读名（快照/工具返回用）。"""
        ids = self._attended_ids()
        if not ids:
            return ""
        try:
            from infrastructure.perception.speaker_registry import (
                get_speaker_registry,
            )

            reg = get_speaker_registry(self.instance_id)
            with reg._lock:
                labels = [p.label or p.speaker_id
                          for p in reg._profiles.values() if p.speaker_id in ids]
            return "、".join(labels)
        except Exception:
            return ""

    def _vp_degraded(self) -> bool:
        """声纹档案失效带（2026-11-02 打断失灵根治）：

        距最近一次 user 命中超 10 分钟=声纹系统当前认不出用户（档案被
        污染/域差/未重录）。此带内打断/VAD 刷新退化为放行（fail-open）——
        错误代价不对称：打断误闷=用户对着空气说话失控（大），注意力门
        保持严格不退化（误放=旁人污染对话（大），他有喊名兜底）。
        """
        return self._last_user_hit_at <= 0 or time.time() - self._last_user_hit_at > 600

    def _level_vote(self, pcm: bytes, vad_speech: bool | None) -> tuple[bool | None, float]:
        """第二票：这一帧「还在说话」吗（silero 说人声 ∧ 响度还在说话电平上）。

        返回 (结论, 这一帧的时刻)。结论 None=不发言（VAD 不可用/第二票自己出错）——
        调用方照旧只用 silero；False=像人声但早没声了（停嘴锚往回补到这一刻）。
        每帧都要喂：基准取「最近 3 秒人声帧响度中位」，跟着麦克风增益/房间底噪走。
        绝不抛：出错就退回不发言（第二票坏了只许它自己退场）。"""
        if vad_speech is None:
            return None, 0.0
        try:
            from infrastructure.perception.voice import level as level_mod

            lv = getattr(self, "_voice_level", None)
            if lv is None:
                lv = self._voice_level = level_mod.for_instance(self.instance_id)
            at = time.time()
            ok = lv.feed(voice_stream.frame_dbfs(pcm), is_voice=bool(vad_speech),
                         frame_ms=len(pcm) / 32.0)
            return ok, at
        except Exception:
            logger.warning("web-voice level vote failed — Silero alone from now on",
                           exc_info=True)
            return None, 0.0

    def _speaker_is_user_now(self) -> bool | None:
        """最近 ~2s 人声音频是否注册用户本人（partial 级无句切片，用 PCM 环
        尾部实时提声纹）。None=判不了（模型/切片缺失/档案失效带）→ 调用方
        保守放行。"""
        if getattr(self, "_barge_scope", "user") == "anyone":
            return None   # 任何人可打断：声纹层不设限（None=保守放行，覆盖率回声防线仍在）
        if (os.getenv("DL_VOICEPRINT_OFF") or _voiceprint_disabled_by_cfg()
                or getattr(self, "_vp_force_off", False)):
            return None   # 声纹关（2026-12-06 zhp「全部标未知说话人」）：资格闸退场，打断只认 onset+文本闸
        # 播报期声纹弃权（2026-12-06「打断不敏感」根修）：partial 级打断资格
        # 拿最近 2s 环提声纹，播报窗内环被 TTS 回声主导 → identify 稳定命中
        # agent_tts（background，非关注集合）→ False=「不是用户」→ 打断被拒
        # （音色越响判得越死，10:36 换云端音色后 partial 级打断归零实弹）。
        # 与主识别路径同原则：污染窗识别结构性不可信，弃权=None=保守放行
        # （12-05 拍板「None 保守放行=打断放行」；旁人防线在 ≥3 字非回声
        # onset 与文本层，回声在声学层消）。
        if self._tts_echo_suspect():
            self._barge_vp_at = time.time()
            self._barge_vp_user = None
            return None
        now = time.time()
        if now - self._barge_vp_at < 0.6:
            return self._barge_vp_user
        self._barge_vp_at = now
        self._barge_vp_user = None
        try:
            seg = bytes(self._pcm_ring[-64000:])  # 最近 2s（16k/16bit）
            if len(seg) < 32000:
                return None
            from infrastructure.perception.speaker_registry import (
                get_speaker_registry,
            )
            from infrastructure.perception.voiceprint import embed

            emb = embed(seg)
            if emb is None:
                return None
            profile, sim = get_speaker_registry(self.instance_id).identify(emb)
            _reg_ok = getattr(self, "_barge_scope", "user") == "registered"
            hit = profile is not None and sim >= 0.45 and (_reg_ok or self._in_attended(profile))
            if (
                not hit and profile is not None and (_reg_ok or self._in_attended(profile))
                and sim >= 0.30
                and self._last_user_hit_at > 0
                and time.time() - self._last_user_hit_at < 60
            ):
                # 会话连续性：最近 60s 命中过同一用户档案且 sim 贴近门槛——
                # 正在说话的还是他（炒菜噪音让 sim 抖 0.2-0.6，单一 0.45 门槛
                # 把本人误判成旁人 → 事件标"未知说话人" → 模型挂机心智不理
                # 他——"不把结果给模型"的体感根源）
                hit = True
            if hit:
                self._last_user_hit_at = time.time()
                self._barge_vp_user = True
            elif self._vp_degraded():
                # 档案失效带：声纹整体认不出用户——判定层退化为"判不了"
                # （打断/VAD 刷新按 None 语义保守放行，回声防线仍在文本层）
                self._barge_vp_user = None
                self.debug_log("vp_degraded_barge_open", sim=round(sim, 2))
            else:
                self._barge_vp_user = False
        except Exception:
            logger.debug("barge voiceprint check failed", exc_info=True)
        return self._barge_vp_user

    def _interrupt_triggered(self, text: str) -> bool:
        """指令式打断资格（2026-11-01 zhp）：喊停指令 / 点名（实例名）/ 叫停词。

        旁人闲聊、环境人声不含这些 → 无打断资格——播报照常走完。
        叫停词表配置化（2026-12-05 zhp）：web_voice.interrupt_words 非空=
        完全接管（所见即所得）；空=内置缺省表。
        """
        c = (text or "").strip()
        if not c:
            return False
        if keywords.is_stop_command(c):
            return True
        if self._agent_names and any(n in c for n in self._agent_names):
            return True
        return any(w in c for w in self._configured_interrupt_words())

    def _configured_interrupt_words(self) -> tuple[str, ...]:
        """叫停词表：配置非空=接管；空=内置表。

        配置 = hub 下发的实时设置（apply_settings 存进 self._settings）。
        此前这里读的是 self.settings——会话上从来没有这个属性，读取异常被
        吞掉后恒回落内置表：voice_sense.yaml 里配了叫停词也从不生效。
        """
        configured = getattr(self, "_settings", {}).get("interrupt_words") or []
        if isinstance(configured, (list, tuple)) and len(configured):
            return tuple(str(w).strip() for w in configured if str(w).strip())
        return keywords.INTERRUPT_WORDS

    def _cut_playback_now(self, reason: str, partial: str = "") -> None:
        """播报期即时停嘴快路（显式喊停词 / 播报期 KWS 命中共用）：置打断
        闩 + 取消恢复预约 + 停播 + 收声闸 + 页面 stop_command 版 barge_in
        （页面侧同刻清队）。显式意图=绝不续播，不预约假打断恢复；停播失败
        不拦日志与推送（没在播时停也是无害 no-op）。"""
        self._user_interrupted = True
        self._cancel_recovery()  # 显式喊停 = 真人意图，绝不续播
        try:
            from infrastructure.perception.voice_output import (
                arm_cut_signal, stop_playback,
            )

            stop_playback(instance_id=self.instance_id)
            arm_cut_signal(self.instance_id)   # 收声闸：喊停后别再生成
        except Exception:
            pass
        logger.info("%s", reason)
        self._push({"type": "barge_in", "partial": partial, "stop_command": True})

    def _maybe_barge_in(self, partial: str) -> None:
        """播报中检测真人打断：partial 与正在播的文案对不上 → 停 TTS。

        为什么不用裸 VAD：扬声器模式下 TTS 回声也是"语音"，VAD 开口即触发
        会把小满自己的声音当成打断，永远说不完一句。用文本相似度判别：
        partial 能在最近播报文本里对上（子串/高相似）= 回声，忽略；
        明显对不上 = 真人在说话 → 停播 + 放行下一句。延迟 ≈ 0.4-0.6s
        （partial 出字 2 字即判定；2026-10-28 从"连续两次低覆盖+4字"收紧）。
        """
        clean = (partial or "").strip()
        # 喊停快路：显式中止指令零门槛（不要求标记活跃——没在播时停也是无害 no-op）
        if keywords.is_stop_command(clean):
            self._cut_playback_now(
                "web-voice STOP-COMMAND: %r → immediate stop" % clean[:20],
                partial=clean)
            return
        if not self.barge_in_enabled or self._user_interrupted:
            return
        # 播放中判据双源（2026-11-11「打断不生效」根修）：标记 30s 只盖队头，
        # 壳排队串播的尾段几十秒靠队列播完点估计（_tts_echo_suspect 内含）
        if not (is_tts_active(self.instance_id) or self._tts_echo_suspect()):
            return
        # partial 门槛从 4 字降到 2 字：真人开口"等一下""不对"常只有 2-3 字，
        # 旧门槛下这类打断永远进不了判定（2026-10-28 打断失灵）。2 字仍有
        # 足够的覆盖率区分度（回声碎片也能对上）。
        if len(clean) < 2:
            return
        # 声纹判据（2026-11-01 晚 zhp"回退：检测到我说话就打断；我说话
        # 打断、其他人的不打断"）：partial 级用 PCM 环最近 2s 实时提声纹——
        # 是用户本人才有打断资格；明确不是用户（未知/他人）→ 不打断；
        # 判不了（None）→ 保守放行（声纹层不可用时退回"非回声即打断"）
        _is_user = self._speaker_is_user_now()
        if _is_user is False:
            return
        # 判别见 _text_coverage（滑动窗口字符重集重叠，意译回声容忍）
        coverage = echo.text_coverage(clean, self._recent_echo_window())
        if coverage >= float(self._sens.get("echo_cov", 0.6)):
            self._low_coverage_streak = 0
            self._last_barge_candidate = ""
            return
        # ── 打断资格（2026-12-05 两档+播报总闸）──────────────────────
        # open（缺省 True）：onset=非回声开口达字数即断（声纹 False 拦截、
        #   None 保守放行；不预约假打断恢复）；command=11-01 streak 平衡+
        #   预约恢复。回声根修归壳 AEC3 换装，打断逻辑不替声学层背锅。
        # 保守档（False，逃生舱）：只认指令式——喊停词已走上方零门槛快路，
        #   这里补词表/点名。回声未修期（12-05 白天）临时让位过的档位，
        #   换装后回声若再现可临时 false 兜底。双讲转写不受影响。
        if self._tts_echo_suspect() and not getattr(self, "interrupt_playback_open", True):
            if not self._interrupt_triggered(clean):
                return
        elif getattr(self, "interrupt_mode", "onset") == "onset":
            if _is_user is False:
                return
            if len(clean) < getattr(self, "interrupt_min_chars", 3):
                return
        else:
            # 播放中短碎片不进 streak（2026-11-11 与 definite 级同源对称）：声纹
            # 判不了（None 才走到这）时，「地点」类 2 字残响两个异形 partial 即凑
            # 满 streak 误打断；真本人（True）不吃这档。
            if (
                _is_user is None
                and self._tts_echo_suspect()
                and len(clean) < int(self._sens.get("imm_len", 6))
                and coverage >= float(self._sens.get("imm_cov", 0.35))
            ):
                self._low_coverage_streak = 0
                self._last_barge_candidate = ""
                return
            if len(clean) >= int(self._sens.get("imm_len", 6)) and coverage < float(self._sens.get("imm_cov", 0.35)):
                pass  # 长且明显不同 = 真人，立即触发
            else:
                # 短(2-5字)或模糊(0.35-0.6)的 partial：回声碎片与真人开口都长这样，
                # 等下一个 partial 确认（≈+0.3s）。这档是误杀与漏打断的平衡点。
                # 递增候选去重（2026-11-05 zhp"打断过于敏感"）：同一句话的 partial
                # 是递增的（"我有点"→"我有点，就是还在"）——同一证据不能计两次
                # streak，否则一句话就被判成"两处打断"停播。
                if (
                    getattr(self, "_last_barge_candidate", "")
                    and (clean.startswith(self._last_barge_candidate[:12])
                         or self._last_barge_candidate.startswith(clean[:12]))
                ):
                    # 同一句的延续默认不叠加证据；但延续超 1.2s 还在出字=真人在
                    # 持续说话（回声碎片是瞬时 blip 不会持续增长）→ 时间升级计一
                    # 次。短插话 ~1.2s 即达 streak，不必等第二句或 definite
                    # （2026-11-11 zhp"打断不敏感"：敏感度与回声防线的平衡点）
                    if time.time() - getattr(self, "_last_barge_candidate_at", 0.0) < 1.2:
                        return
                self._last_barge_candidate = clean
                self._last_barge_candidate_at = time.time()
                self._low_coverage_streak += 1
                if self._low_coverage_streak < int(self._sens.get("streak", 2)):
                    return
        self._user_interrupted = True
        interrupted_something = False
        try:
            from infrastructure.perception.voice_output import (
                arm_cut_signal, stop_playback,
            )

            interrupted_something = stop_playback(instance_id=self.instance_id)
            # 收声闸（短时效）：partial 级存在误判（回声碎片），8s 留给假打断
            # 恢复判定窗——误判则闸自然过期，真插话则 flush 后新回答流按
            # since_ts 归属不受旧闸影响。
            arm_cut_signal(self.instance_id, ttl_s=8.0)
        except Exception:
            logger.debug("barge-in stop_playback failed", exc_info=True)
        # 覆盖率级判定可能误杀（回声碎片恰好对不上）：预约假打断恢复——
        # 2.5s 内没有后续人声文本就续播被打断的剩余段（见 _maybe_fire_recovery）。
        # onset 档不预约：开口断=真人意图明确，自动续播只会复播打架。
        if interrupted_something and getattr(self, "interrupt_mode", "onset") != "onset":
            self._schedule_recovery()
        logger.info(
            "web-voice barge-in: user speech detected during TTS "
            "(coverage=%.2f partial=%r) stopped=%s",
            coverage, clean[:30], interrupted_something,
        )
        self._push({"type": "barge_in", "partial": clean})

    # ── 假打断恢复（2026-10-30，LiveKit false_interruption 的文本层版本）──

    def _schedule_recovery(self) -> None:
        """覆盖率级 barge-in 停播后预约恢复检查。

        基线快照：当前 partial 文本 + 确认句计数 + 播放活动计数。到点时
        三者都没动 = 没有真人后续 = 误判 → 续播。动了任何一个（新字、
        白字、回复自己继续播）= 放弃恢复。
        """
        from infrastructure.perception.voice_output import push_activity

        self._recovery_at = time.time() + voice_settings.RECOVERY_GRACE_S
        self._recovery_baseline_partial = self._last_partial_text
        self._recovery_baseline_sentences = self._sentence_total
        self._recovery_baseline_activity = push_activity()

    def _cancel_recovery(self) -> None:
        self._recovery_at = 0.0

    def note_interrupted_at_seq(self, seq: int) -> None:
        """浏览器回报：stop_tts 到达时正在播的段序号（恢复续播的起点）。"""
        try:
            s = int(seq)
            self._interrupted_at_seq = s
            self._interrupted_at = time.time()   # 打断时刻锚（注入路径的时效闸）
            self.note_agent_voice_play_end(time.time())   # 「他说完了」真时刻=被打断（2026-11-11 zhp）
            self._mark_history_played(s)   # 播放状态落账：>回报段号的段=未播
            # 未播尾巴下发前端：原气泡灰色追加（zhp 11-09"原本 12345，4 打断，
            # 5678 灰色"）；假打断恢复 tts_resume 会撤
            try:
                remaining, _mx = get_web_voice_hub().collect_unplayed_tail(0)
                if remaining:
                    self._push({"type": "reply_cut_text", "text": remaining})
            except Exception:
                logger.debug("reply_cut_text push failed", exc_info=True)
        except (TypeError, ValueError):
            pass
        # 新打断重新武装断点投递（若曾被同通道文字输入关闭）
        self._breakpoint_closed = False

    def close_breakpoint(self) -> None:
        """残局作废（2026-11-09 zhp"下一事件非语音→打断带的内容没价值，
        可以清掉了"）：同通道文字输入即调——用户视觉已覆盖全文，剩余内容
        对 agent 永久失去投递价值，即时清（不等 120s 时效）。只关投递资格，
        不动 hub history 播放标记（UI 灰显是历史事实，保留）。"""
        self._breakpoint_closed = True
        self._interrupted_at_seq = None
        self._interrupted_at = 0.0
        try:
            from infrastructure.perception.voice_output import consume_breakpoint

            consume_breakpoint(self.instance_id)   # 只弃本实例桶（跨实例不清）
        except Exception:
            logger.debug("breakpoint discard failed", exc_info=True)

    def _mark_history_played(self, interrupted_seq: int) -> None:
        """打断回报 → hub 历史里 tts 段落的播放状态回写（zhp 2026-11-08：
        历史里要能看到哪些播了、哪些被打断未播）。≤回报段号=已播（至少
        播到一半），>回报段号=未播。"""
        try:
            get_web_voice_hub().mark_tts_played(interrupted_seq)
        except Exception:
            logger.debug("mark_tts_played failed", exc_info=True)

    def _maybe_fire_recovery(self) -> None:
        """恢复检查（_flush_loop 每 0.1s 兜）：到点且无人声后续 → 续播。"""
        if self._recovery_at <= 0 or time.time() < self._recovery_at:
            return
        self._recovery_at = 0.0
        if (
            self._sentence_total != self._recovery_baseline_sentences
            or self._last_partial_text != self._recovery_baseline_partial
        ):
            return  # 用户真的在说话（新白字/新 partial 字）
        from infrastructure.perception import voice_output

        try:
            if voice_output.push_activity() != self._recovery_baseline_activity:
                return  # 停播后已有新推送开始（回复自己继续了），不叠音
        except Exception:
            pass
        texts = voice_output.collect_recovery_texts(self.instance_id, self._interrupted_at_seq)
        self._interrupted_at_seq = None
        if not texts:
            return
        try:
            voice = web_tts_voice(self.instance_id)
            if not voice:
                voice = voice_output.get_tts_voice(self.instance_id)
            rate = web_tts_rate()
            spoke = sum(1 for t in texts if voice_output.speak(t, voice=voice, rate=rate, instance_id=self.instance_id))
        except Exception:
            logger.debug("recovery speak failed", exc_info=True)
            return
        logger.info(
            "web-voice false-interrupt RECOVERY: resume %d/%d segments: %s",
            spoke, len(texts), "".join(texts)[:40],
        )
        self._push({"type": "tts_resume", "count": len(texts)})

    # ── 断点续播（2026-12-01 zhp 需求3）──

    def resume_tts_playback(self, include_interrupted: bool = False) -> dict:
        """从打断点续播（模型判误打断后手动调用）。

        与 2.5s 假打断自动恢复（_maybe_recover_interrupted）同一套账本
        （_interrupted_at_seq → collect_recovery_texts 按 seq 取未播段 →
        重合成播出 → tts_resume 通知壳撤灰）。差别只在触发方：自动恢复
        限停播后 2.5s 内无新话；本方法用于打断看起来是真的（对方接着
        说了话）之后，模型结合上下文判断"那其实是误打断"再续播。
        include_interrupted=true 把被打断的半截段整段重播（对方只听到
        一半时用）；默认从下一段起续（collect 按 seq 严格大于过滤，
        seq-1 即含被打断段）。
        """
        seq = self._interrupted_at_seq
        at = self._interrupted_at
        if not seq or not at:
            return {"ok": False, "error": "当前没有被打断的播报记录"}
        if getattr(self, "_breakpoint_closed", False):
            return {"ok": False, "error": "打断断点已随对方的新输入带出作废，不再续播"}
        if time.time() - at > 300:
            return {"ok": False, "error": "打断已超过 5 分钟，续播时机已过"}
        after_seq = (seq - 1) if include_interrupted else seq
        from infrastructure.perception import voice_output

        texts = voice_output.collect_recovery_texts(self.instance_id, after_seq)
        self._interrupted_at_seq = None
        self._interrupted_at = 0.0
        self._recovery_at = 0.0   # 撤自动恢复武装，防双重续播
        if not texts:
            return {"ok": False, "error": "断点之后没有未播的段落（可能已播完或已带出）"}
        try:
            voice = web_tts_voice(self.instance_id)
            if not voice:
                voice = voice_output.get_tts_voice(self.instance_id)
            rate = web_tts_rate()
            spoke = sum(1 for t in texts
                        if voice_output.speak(t, voice=voice, rate=rate,
                                              instance_id=self.instance_id))
        except Exception:
            logger.debug("resume playback speak failed", exc_info=True)
            return {"ok": False, "error": "续播合成失败（TTS 通道异常）"}
        logger.info("web-voice resume playback: %d/%d segments from seq>%d: %s",
                    spoke, len(texts), after_seq, "".join(texts)[:40])
        self._push({"type": "tts_resume", "count": len(texts)})
        return {"ok": True, "resumed_segments": spoke, "total": len(texts),
                "preview": "".join(texts)[:80]}

    # ── listen_more 工具支撑（2026-10-29：模型"再看一眼手机"原语）──


    def latest_input_snapshot(self) -> dict[str, Any]:
        """纯查询快照（2026-11-01 终稿三态）：最新转写 / ASR 进行中 / 说完了。

        get_latest_input 工具的数据源，也是发送关卡跨进程取「对方这一轮说完没」
        的通道（字段 other_holds_floor，关卡专用、不随工具回执出）。无等待、
        无副作用——listen 与 rest 解耦；内容永远走事件通知，这里只是"看一眼"。
        """
        now = time.time()
        # utterance 年龄用 flush 时刻近似（seq 递增即新旧序）
        since = round(now - self._last_speech_at, 1) if self._last_speech_at > 0 else None
        speaking_now = since is not None and since <= 1.2
        # ASR 进行中（2026-11-01 终稿②：录音/转写活跃标识；zhp 提醒"录音
        # 可能是噪声"）——声学判据以 Silero VAD 人声帧为主（选它就是当
        # 人声/噪声判别层）；partial 新字只有在 VAD 近期也见过人声时才算数
        # （说话余晖窗内的杂音转写抖动不构成"用户还在说"）；事件滞后于真实
        # 语音，VAD/partial 是更早的信号。
        vad_recent = self._last_vad_speech_at > 0 and now - self._last_vad_speech_at <= 1.5
        partial_recent = (
            self._last_partial_new_at > 0
            and now - self._last_partial_new_at <= 1.5
            and self._last_vad_speech_at > 0
            and now - self._last_vad_speech_at <= 3.0
        )
        asr_active = bool(speaking_now or vad_recent or partial_recent)
        # "说完了"判定（2026-11-01 终稿）：客观间隔基准——从用户最后说话
        # 时刻起算，沉默 >= done_silence_s（可配，默认 3s）。与模型何时
        # 调用无关，判定者是聆听系统。
        threshold = float(getattr(self, "done_silence_s", 3.0))
        is_done = since is not None and since >= threshold
        out: dict[str, Any] = {
            "seconds_since_last_speech": since,
            "asr_active": asr_active,
            "done_threshold_s": threshold,
            "is_done": is_done,
        }
        # 发送前裁决要的另一半（2026-12-12）：对方这一轮说完没有——它和 asr_active
        # 不是一回事。asr_active 在对方停嘴后还会亮 1.5 秒，拿它拦发送会把对方
        # 刚说完那句的回复误拦掉；发言权在提交那一刻就交回，且只认转写不认杂音。
        # 实例进程里的发送关卡只能经这一个快照跨进程取它；get_latest_input 的回执
        # 不带这个字段（voice_tools._latest_input_reply），模型看到的字段不变。
        # 取不到就当不知道：它是附加项，不能连累三态本身（模型每次都问这个工具）。
        try:
            holds = self.other_holds_floor()
        except Exception:
            logger.debug("other_holds_floor unavailable in snapshot", exc_info=True)
            holds = None
        if holds is not None:
            out["other_holds_floor"] = holds
        return out

    def apply_settings(self, settings: dict[str, Any]) -> None:
        """hub 下发的实时配置（模式/提示词/灵敏度参数/判定门模式）。"""
        self._settings = dict(settings)
        self._set_gates(settings.get("gates"))
        self.ambient = bool(settings.get("ambient", False))
        self._mode_note_override = str(settings.get("mode_note") or "")
        self.tts_rate = str(settings.get("tts_rate") or "+0%")
        # 注意力（2026-11-02 zhp"listen 关注谁，影响 ASR 结果后的事件断句"）：
        # "user"（默认）= 只听注册用户——未识别句不进对话/不构成事件，喊实例
        # 名的句子放行（点名必须响应）；"anyone" = 所有人放行进对话（旧行为）。
        self.attention = str(settings.get("attention") or "user")
        self._vp_cluster = bool(settings.get("vp_cluster"))   # 多人区分（测试功能）
        # "说完"沉默阈值可配（2026-11-01 zhp）：默认 3s
        try:
            self.done_silence_s = float(settings.get("done_silence_s", 3.0))
        except (TypeError, ValueError):
            self.done_silence_s = 3.0
        # 打断资格模式（2026-12-05 zhp「开口/3字即断」定调）：onset=非回声
        # 开口达字数即断（缺省）；command=11-01 指令式（streak 平衡+预约恢复）。
        self.interrupt_mode = str(settings.get("interrupt_mode") or "onset").strip().lower()
        try:
            self.interrupt_min_chars = max(1, int(float(settings.get("interrupt_min_chars", 3))))
        except (TypeError, ValueError):
            self.interrupt_min_chars = 3
        # 播报中开放式打断总闸（缺省 True，见 DEFAULT_SETTINGS 注释；保守档
        # 是回声未修期的逃生舱）。get 兜底给缺省真值——存量配置缺键时不被
        # bool(None) 静默压回保守档
        self.interrupt_playback_open = bool(
            settings.get("interrupt_playback_open", True)
        )
        name = str(settings.get("barge_sensitivity") or "mid")
        if name == "custom":
            s = settings
            self._sens = {
                "min_chars": float(s.get("sens_min_chars", 2)),
                "imm_len": float(s.get("sens_imm_len", 6)),
                "imm_cov": float(s.get("sens_imm_cov", 0.35)),
                "echo_cov": float(s.get("sens_echo_cov", 0.60)),
                "streak": 2,
                "hold_s": float(s.get("sens_hold_s", 1.2)),
                "energy_gate_db": float(s.get("sens_energy_gate_db", -45.0)),
            }
        else:
            self._sens = voice_settings.SENSITIVITY_PRESETS.get(name, voice_settings.SENSITIVITY_PRESETS["mid"])
        self.sentence_hold_s = float(self._sens.get("hold_s", 1.2))

    def _set_gates(self, value: Any) -> None:
        """判定门模式（web_voice.gates：legacy / shadow / floor）。

        缺省与非法值都归 shadow（影子先行）；非法值留一条告警。
        shadow 模式旧门照常执行、新门同步算一遍只记账；影子跟随核心建一次，
        累计账不随设置下发清零（只在 shadow 模式被喂）。
        模式可随设置热切；切换那一刻核心没见过此前的事，对账从下一次会话
        起才完整。
        """
        raw = str(value or "").strip().lower()
        mode = voice_settings.gates_mode(raw)
        if raw and mode != raw:
            logger.warning("voice gates: unknown mode %r → %r", raw, mode)
        self._gates = mode
        if self._core is None:
            return
        self._core.configure(keywords=self._floor_keywords(),
                             barge_in=bool(self.barge_in_enabled))

    # ── 调试事件日志（前端"评估中断是否正常"的判定依据）──

    def debug_log(self, kind: str, **fields: Any) -> None:
        try:
            self._debug_events.append({"t": round(time.time() - self.started_at, 1), "kind": kind, **fields})
            if len(self._debug_events) > 60:
                self._debug_events = self._debug_events[-60:]
        except Exception:
            pass

    def recent_events(self) -> list[dict[str, Any]]:
        return list(getattr(self, "_debug_events", []))

    def note_browser_playback(self, started: bool) -> None:
        """播放器播放起止回报 → 精确维护 TTS 标记（闸门/打断的基准）。"""
        self._last_playback_signal_at = time.time()
        # 判定门核心（B3）：起播 = 小满拿到发言权；本段播完 = 看还有没有待播段
        _r = self._core_event("playback", started=started)
        if _r is not None and _r.blocked:
            # 起播那一刻发言权在对方（插话失败门的最后一道）：这一段刚出声，
            # 立即停——旧门的扣住只管"下发时"，从不看这一刻
            _other_text = self._core.floor.current_text if self._core is not None else ""
            if self.floor_active:
                self._floor_interrupt(_other_text, reason="start-blocked")
        # ── 链路计时锚点⑦：实际起播（浏览器从静到播的跳变）→ 即刻收表出分解 ──
        if started and self._turn_timing is not None and "push" in self._turn_timing \
                and "play" not in self._turn_timing:
            self._turn_timing["play"] = time.time()
            self._push_turn_timing()
        try:
            from infrastructure.perception.voice_output import note_web_playback

            note_web_playback(self.instance_id, started)
        except Exception:
            logger.debug("note_browser_playback failed", exc_info=True)
        # 放最后、单独隔离：退静默是附带的策略，它出错不能影响上面的播放记账
        if started:
            try:
                self._agent_voice_began(_r)
            except Exception:
                logger.debug("_agent_voice_began failed", exc_info=True)

    def note_turn_anchor(self, key: str) -> None:
        """链路计时通用锚点（voice_output 的 speak/synth 经 hub 打进来）。
        一轮只记第一次；表未开（轮外活动）静默忽略。"""
        t = self._turn_timing
        if t is not None and key not in t:
            t[key] = time.time()
        if key == "speak" and os.environ.get(
                "VOICE_SILENCE_ANCHOR_SPEAK", "on").strip().lower() \
                not in ("off", "0", "false"):
            # 自动静默锚补「产出」环（2026-12-15 zhp 拍板通用改）。
            # 锚原只认「声音真实下发/播完」——模型反复插话被让位/扣住/作废
            # 的段从没走到下发口，锚死掉 → 模型明明在不停说话却被 90s 判
            # 静默踢待机（zhp 实案「我说一半他断了」）。speak 入队=模型把话
            # 送进语音管线的单一咽喉（本地入队/worker→master 转交/resume
            # 全经此），在此刷新=插话失败也算「他在说话」。
            # 只前进：不覆盖播完点的未来估计值（note_agent_voice_play_end
            # 允许 est 为未来时刻）。干活循环模型不出声（无 speak）锚不动，
            # 自动静默照旧（12-14 现状不变）；发送裁决拦下的整句未入队也不
            # 刷——那句确实没产出语音，模型随后再产出自然刷新。
            now = time.time()
            if now > self._last_agent_spoke_at:
                self._last_agent_spoke_at = now

    @staticmethod
    def _brief(value: Any, limit: int = 140) -> str:
        try:
            import json as _json

            s = _json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value
            return s[:limit] + ("…" if len(s) > limit else "")
        except Exception:
            return str(value)[:limit]

    def note_agent_step(self, name: str, phase: str, args: Any = None, result: Any = None) -> None:
        """执行过程事件下发 + 调试日志 + 轮次计时锚点。

        turn_no（2026-11-01 zhp"每次输出要有跳转到执行输出的点"）：每次
        send_message 开始分配新轮次号，本轮所有步骤（思考/工具/表达）
        共享——前端据此把回复气泡与它的执行过程段互相关联（点气泡跳过程）。
        """
        if name == "send_message" and phase == "start":
            self._step_turn_no += 1
        self._push({
            "type": "agent_step",
            "name": name,
            "phase": phase,
            "args": self._brief(args) if args is not None else "",
            "result": self._brief(result) if result is not None else "",
            "turn_no": self._step_turn_no,
            "ts": round(time.time(), 3),  # 执行过程时间戳（2026-11-02 zhp：前端逐卡显示）
        })
        self.debug_log(f"step_{phase}", name=name)
        # ── 轮次计时（2026-10-30 zhp：输入→直接回话出声，干活不计）──
        # 工具段（start→end）累计为 work_s，从链路里扣除；express/思考不算活。
        t = self._turn_timing
        if t is not None:
            now = time.time()
            if t.get("wake") is None:
                t["wake"] = now  # 第一个 agent 活动即"已唤醒"信号
            if name in ("send_message", "__thinking__"):
                pass  # 直接输出/推理 = 链路的一部分，不算活
            elif phase == "start":
                if self._tool_busy_at is None:
                    self._tool_busy_at = now
            elif phase == "end" and self._tool_busy_at is not None:
                self._work_s += now - self._tool_busy_at
                self._tool_busy_at = None

    def note_thinking_delta(self, text: str) -> None:
        """LLM reasoning 流式增量 → 攒批下行（前端实时"他在想什么"）。

        SSE reasoning 逐 token/短串到达，直接逐条推会把 WS 刷成思考流瀑布；
        攒到一定字数或距上次下行超过窗口才冲一批。零思考的模型不会触发。
        """
        if not text:
            return
        if self._turn_timing is not None and self._turn_timing.get("wake") is None:
            self._turn_timing["wake"] = time.time()  # 思考首 token = 已唤醒
        self._think_buf += text
        now = time.time()
        if len(self._think_buf) >= 24 or now - self._think_last_at >= 0.6:
            chunk, self._think_buf = self._think_buf, ""
            self._think_last_at = now
            self._push({"type": "thinking_delta", "text": chunk})


    def _note_shell_queue_segment(self, dur: float) -> float:
        """壳串播队列推进一段：播完点= max(当前,上段播完点)+本段时长+1s 余量。

        壳把段排队串播（发送 4s、播 65s 的长回复实测），引擎侧所有"正在播"
        判据若只看发送时刻会在播放尾段集体失明（21:44 打断不生效根因）。
        累计值同时喂给「他说完了」锚（自动静默基准，只前进天然单调）。
        精确值待壳上报 playback_state 后替换。
        """
        est = max(time.time(), getattr(self, "_shell_queue_end_at", 0.0)) + dur + 1.0
        self._shell_queue_end_at = est
        self.note_agent_voice_play_end(est)
        return est

    def note_agent_reply(self, text: str) -> None:
        """send_message 语音回复落账（partial 比对 + 下行文字显示）。"""
        self._last_agent_spoke_at = time.time()  # 临时锚=吐字时刻；「他说完了」真锚见 note_agent_voice_play_end
        # 800→2400：800字窗口在长对话里把早前句子挤出去，回声对不上被判成
        # 真人（11-01 "三分钟的事"回环根因）。比对取最近窗见 _recent_echo_window。
        self._agent_recent_text = (self._agent_recent_text + "\n" + text)[-2400:]
        self._low_coverage_streak = 0
        self._push({"type": "agent_reply", "text": text})
        self._record_history("agent", text)

    def note_agent_voice_play_end(self, est_ts: float) -> None:
        """「他说完了」锚=自动静默基准的语音侧真源（2026-11-11 zhp：以 TTS
        播放完成/打断为时机，而非模型输出——吐字后 TTS 还会播几十秒，锚早
        了自动静默提前关门）。est_ts 允许为未来时刻（估计播完点）：守卫
        `now-锚<阈值` 对未来值天然成立，无需定时器。只前进不后退——陈旧
        估计不许覆盖更新的真信号（打断/真人开口时刻）。"""
        if est_ts > self._last_agent_spoke_at:
            self._last_agent_spoke_at = est_ts

    def _recent_echo_window(self) -> str:
        """回声比对只看最近 ~200 字：窗口过大时早期句子稀释重集，
        自身回声对不上被误判真人（zhp 11-01 指出"不能从最开始对比"）。"""
        return self._agent_recent_text[-200:]

    def _record_history(self, kind: str, text: str, *, seq: int | None = None) -> None:
        """对话落 hub 历史环形缓冲（页面刷新后对话流恢复的数据源）。"""
        item: dict[str, Any] = {"kind": kind, "text": text}
        if seq is not None:
            item["seq"] = int(seq)
            item["played"] = True   # 打断时由 note_interrupted_at_seq 回写
        try:
            get_web_voice_hub().record_history(item)
        except Exception:
            logger.debug("record_history failed", exc_info=True)
        # 通道账务已由 submit_voice_channel_message（通道统一入口）在投递时
        # 落（三本账），此处只管 hub 内存投影（页面刷新恢复），不再落库防双写。

    # ── 作废水位台账（2026-12-27 8ee54b1e「浩普一句好啦判死整条回复」案）──────
    # 水位不再是裸标量：确认句抬水位记台账条目 {sid, ts, who=None}，声纹结论
    # 回来按句 ID 回填 who；裁决读「生效水位」=floor 基线与非已确认 other 条目
    # 的最大 ts。旁人不能停播（_vp_ok 门），也不许用自己的话把别人 armed 的
    # 回复判死——已确认 other 的条目从生效水位里除名，此前本人/待定条目的
    # 水位保留（退回剩余最大，不归零）。待定/判不了/混/失效带照旧算数（维持
    # 现行策略）；who 判错=这条水位被豁免（fail-open，与停播门同一判据）。
    #
    # 句 ID 跨会话隔离（实例:纪元:序号:time_ns），回填只认本会话台账里的精确
    # ID——对不上（别句/已清理/别会话）直接丢弃。清理（过期/超限淘汰）不许
    # 把当前有效水位一起清掉：被清条目里仍算数的最大 ts 先提升进 floor 基线
    # 再淘汰条目本体，清完生效水位只升不降。
    #
    # 无人归属的抬升（打断门 _floor_interrupt / 让位 speak_floor_verdict /
    # 打字提交 note_submit / 投出停播 deliver-stop）不经台账：它们是判决时刻
    # 自己决定的抬升，没有声纹可归属，永远算数——落进 floor 基线（标量赋值
    # `self._void_reply_ts = …` 是遗留写法，setter 只升不降地收进 floor）。

    @property
    def _void_reply_ts(self) -> float:
        """生效作废水位（floor/held/legacy 三出口共用此读）：floor 基线与台账
        里非已确认 other（"other"=speaker_tag.OTHER）条目的最大 ts。"""
        eff = getattr(self, "_void_wm_floor", 0.0)
        entries = getattr(self, "_void_wm_entries", None)
        if entries:
            for e in list(entries):        # 快照：写侧在语音线程，读侧在发送线程
                if e.get("who") != "other" and e["ts"] > eff:
                    eff = e["ts"]
        return eff

    @_void_reply_ts.setter
    def _void_reply_ts(self, v: float) -> None:
        """遗留标量写法兜底：无人归属的抬升收进 floor 基线，只升不降。"""
        v = float(v)
        if v > getattr(self, "_void_wm_floor", 0.0):
            self._void_wm_floor = v

    def _void_wm_raise(self, raise_ts: float) -> str:
        """确认句抬水位：台账记一条 {sid, ts, who=None}（pending 照旧算数）。

        抬升那一刻声纹多半还没判（后台线程判 / 异步回填），不许存快照——
        句号先挂 _void_wm_pending_sid，_tag_definite 认领后随结论按 ID 回填。"""
        n = getattr(self, "_void_wm_seq", 0) + 1
        self._void_wm_seq = n
        sid = "%s:%d:%d:%d" % (self.instance_id,
                               int(getattr(self, "_voice_epoch_at", 0) or 0),
                               n, time.time_ns())
        entries = getattr(self, "_void_wm_entries", None)
        if entries is None:
            entries = self._void_wm_entries = []
        entries.append({"sid": sid, "ts": float(raise_ts), "who": None})
        self._void_wm_pending_sid = sid
        self._void_wm_prune()
        return sid

    def _void_wm_backfill(self, sid: str | None, tag: Any) -> None:
        """声纹结论按句 ID 回填台账条目（严格绑定，不串句不跨会话）。

        ID 为空或台账里没有这个 ID（别句/已清理/别会话）→ 直接丢弃；已
        回填过的条目不覆盖（一句一条结论）。who=other（已确认旁人）→ 条目
        从生效水位除名；me/判不了/混 → 照旧算数，只记档。"""
        if not sid or not isinstance(tag, dict):
            return
        entries = getattr(self, "_void_wm_entries", None)
        if not entries:
            return
        for e in entries:
            if e.get("sid") != sid:
                continue
            if e.get("who") is not None:
                return                     # 这句已认领过结论，后来的不覆盖
            e["who"] = tag.get("who") or ""
            if e["who"] == "other":
                logger.info(
                    "web-voice void watermark exclude other speaker "
                    "sid=%s ts=%.2f (void → %.2f)",
                    sid, e["ts"], self._void_reply_ts,
                )
            else:
                logger.debug("web-voice void watermark backfill sid=%s who=%s",
                             sid, e["who"])
            return
        logger.debug("web-voice void watermark backfill dropped (sid not in "
                     "ledger) sid=%s", sid)

    def _void_wm_prune(self) -> None:
        """台账清理（过期 / 超上限淘汰最老）：不许把当前有效水位一起清掉。

        被清条目里仍算数的（非已确认 other）最大 ts 先提升进 floor 基线，
        条目本体再淘汰——清完生效水位只升不降。已确认 other 的条目本来就
        不在生效水位里，淘汰它动不了水位。被清条目的迟到回填因 ID 已不在
        台账而被丢弃（_void_wm_backfill），不再影响水位。"""
        entries = getattr(self, "_void_wm_entries", None)
        if not entries:
            return
        now = time.time()
        keep = [e for e in entries if now - e["ts"] <= _VOID_WM_TTL_S]
        if len(keep) > _VOID_WM_MAX:
            keep = keep[len(keep) - _VOID_WM_MAX:]     # 超限淘汰最老的
        if len(keep) == len(entries):
            return
        keep_ids = {e["sid"] for e in keep}
        promote = 0.0
        for e in entries:
            if e["sid"] not in keep_ids and e.get("who") != "other" \
                    and e["ts"] > promote:
                promote = e["ts"]
        if promote > getattr(self, "_void_wm_floor", 0.0):
            self._void_wm_floor = promote
            logger.info("web-voice void watermark prune kept effective "
                        "ts=%.2f in floor (dropped %d entries)",
                        promote, len(entries) - len(keep))
        self._void_wm_entries = keep

    def _confirm_void_watermark(self) -> None:
        """作废水位抬升=首个过闸确认句（2026-11-11 根修）。

        旧设计在 VAD 开口即抬水位——开口只证明"有声音在响"，幽灵噪音/回声
        碎片的假开口会把 armed 晚于开口的全新回复整条判旧尾巴（20:54 实证
        「第一次没播放」）。改成文本过闸（echo gate 放行=确认是真人话）才
        抬，抬到本轮开口时刻：打断语义不丢——开口后 armed 的新回复仍放行，
        开口前 armed 的旧尾巴自过闸起全部作废，扣住段由 _release_held_tts
        复查拦截。语音 flush 仍不抬水位（封口语义，18:0x 契约）。

        2026-12-27 8ee54b1e 台账化（「浩普好啦判死整条回复」案）：抬升改记
        台账条目（_void_wm_raise），声纹结论回来按句 ID 回填 who；已确认
        other 的条目裁决时除名（旁人不能停播，也不许抬水位杀别人的回复），
        本人/待定水位保留。单调闸按「生效水位」判——other 条目除名把生效
        水位退回去之后，同刻或更晚的抬升仍可入账。
        """
        raise_ts = self._vad_speech_started_at or time.time()
        if raise_ts > self._void_reply_ts:
            prev = self._void_reply_ts
            sid = self._void_wm_raise(raise_ts)
            logger.info(
                "web-voice void watermark raised %.2f → %.2f "
                "(first confirmed text, sid=%s)",
                prev, raise_ts, sid,
            )

    def _confirm_void_watermark_on_sentence(self, text: str, *, source: str,
                                            queue_took: bool) -> None:
        """确认句抬水位的语句归属门（2026-12-27 f9c4e6a3「seq55-58 整轮误杀」）。

        已投递旧句的迟到 definite（队列预演不收：重发/迟到/已投区间重叠/
        活动句已完整投过/已投前缀改写——queue/shadow 档下不收=归属旧句）
        不抬水位：它的开口时刻早已随提交封口清零（_flush_pending），落进
        _confirm_void_watermark 的 now 回退会把水位抬到「现在」，越过其后
        armed 的新回复，整条判旧尾巴（10:37/10:38 两轮同形：armed 后 ~0.5s
        迟到 definite 到，seq 55-58 全灭）。真新句区间身份不同、队列照收，
        照旧抬；真打断仍由打断门/deliver-stop 在判决时刻自己抬，不经此路。
        raw 档（本地/交棒无队列账本）不判归属，行为同旧。

        归属只禁「再抬一次」：不碰既有水位、不改任何 reply_ts——stale 裁决
        三个出口（floor/held/legacy）读的仍是同一份 _void_reply_ts。
        """
        if source != "raw" and not queue_took:
            logger.info(
                "web-voice void watermark held back (late definite of delivered "
                "sentence, queue took nothing; void stays %.2f): %r",
                self._void_reply_ts, text[:30],
            )
            self.debug_log("void_hold", text=text[:30])
            return
        self._confirm_void_watermark()

    def _echo_recent_now(self) -> bool:
        """回声活动窗只读探测（停播判定用：窗内白字=确凿插话）。"""
        return self._tts_echo_suspect() or (
            getattr(self, "_last_agent_spoke_at", 0.0) > 0
            and time.time() - self._last_agent_spoke_at < 20.0
        )

    def _echo_gate_blocks(self, text: str) -> bool:
        """回声闸公共判据（True=此句是回声，应丢弃）。

        两个出口共用（2026-11-05 zhp"回声进静默区"根治）：①_on_sentence
        确认句；②_flush_pending 终断带出的 partial 尾巴——豆包把回声吞成
        partial 不给 definite 时，尾巴是它唯一的出口，此前完全绕闸直落
        事件/静默收集。递增熔断/覆盖率丢丢/基准更新都在这里做。
        """
        _last_fl = getattr(self, "_last_echo_gate_text", "")
        if (
            _last_fl
            and self._tts_echo_suspect()
            and (text.startswith(_last_fl[:10]) or _last_fl.startswith(text[:10]))
        ):
            keep = text if len(text) >= len(_last_fl) else _last_fl
            self._last_echo_gate_text = keep
            logger.info("web-voice incremental echo dropped: %s", text[:36])
            self.debug_log("incr_echo_drop", text=text[:30])
            return True
        if not self._echo_recent_now():
            return False
        coverage = echo.text_coverage(text, self._recent_echo_window())
        _live = self._tts_echo_suspect()
        logger.info(
            "web-voice echo gate check (coverage=%.2f live=%s): %s",
            coverage, _live, text[:30],
        )
        _tts_recent = (
            getattr(self, "_last_tts_sent_at", 0.0) > 0
            and time.time() - self._last_tts_sent_at < voice_settings.TTS_SENT_ECHO_WINDOW_S
        )
        # 播放中短碎片严格档（2026-11-11「回声比刚刚还大」根修）：回声碎片就
        # 是刚播文案的残响，与窗口重合必然非零（意译碎片实测 0.36-0.50）；真人
        # 短插话（等一下/不对/停）说的是自己的词，重合≈0。声纹失效带（20:54
        # 实测 zhp 本人 sim 0.26-0.41 全 UNKNOWN）把上游全闸退化成放行后，文本
        # 层是唯一活着的判据——「地点」coverage=0.50 钻过 0.6 线 → 停播 seq=12
        # +注入假事件（「未知说话人：地点」）双伤害。已确认本人（matched）不吃
        # 这档：重录声纹后真人短引述（"比亚迪"）不受影响。
        _imm_len = int(self._sens.get("imm_len", 6))
        # 判据改制（2026-12-05 11:48 实弹）：coverage 阈值（严格档 0.35/
        # 旧线 0.6）对虚词中文系统性虚高——真人「我想看一」撞 0.75 被杀、
        # 整句只剩「好」。两档统一换 _echo_residue_hit：逐字包含（严格档
        # min_len=1 保住「地点」类原文残段；主档 min_len=6）或近逐字兜底。
        if (
            _live
            and not getattr(self, "_voiceprint_matched", False)
            and len(text) < _imm_len
            and echo.residue_hit(text, self._recent_echo_window(), min_len=1)
        ):
            _drop = True
        else:
            _gate_on = (len(text) >= 6) or _tts_recent
            _drop = _gate_on and echo.residue_hit(
                text, self._recent_echo_window(), min_len=6
            )
        if not _drop:
            self._last_echo_gate_text = ""   # 真人句过闸：熔断基准清空
            return False
        self._dropped_echo += 1
        logger.info("web-voice echo gate dropped (coverage=%.2f): %s",
                    coverage, text[:40])
        self.debug_log("echo_drop", coverage=round(coverage, 2), text=text[:30])
        self._push({"type": "echo_dropped", "text": text})
        self._last_echo_gate_text = text
        return True

    def _on_sentence(self, text: str, bg_ms: int = 0, ed_ms: int = 0) -> None:
        """成句入口（串行闸）：待机本地投递线程与云流 reader 线程共用本口，
        加锁串行防两线程并发踩队列/声纹状态（毫秒级，无热点）。"""
        with self._sentence_gate_lock:
            self._on_sentence_impl(text, bg_ms, ed_ms)

    def _on_sentence_impl(self, text: str, bg_ms: int = 0, ed_ms: int = 0) -> None:
        """成句确认（= 前端白字出现）。处理链：声纹 → 白字上屏 → 停播判定 → 聚合注入。

        声纹门禁在最前（2026-10-29 zhp：办公环境同事说话不该到 agent 那里）：
        已注册声纹时，本句音频与注册声纹比对——不是你说的话 → 标灰丢弃全链路短路。
        """
        if self._enroll_left > 0:
            self._enroll_absorb(text, bg_ms, ed_ms)
            return   # 注册模式：句子只入档，绝不进队列/不投递（agent 零打扰）
        # 待机命中后的核对窗（2026-12-12）：这句话说完了——转写出名字才往下
        # 走（按对话规则投），没有名字=没被叫，不投、回待机。
        if self._kws_verify_at:
            # 这句终点的环绝对位（与下方区间账本同款换算：定稿坐标以云流音频
            # 起点为零点，32 B/ms）；没带坐标=位置不明。回看段的旧句不算证据。
            _verify_zero = self._stream_zero_ring_byte
            _verify_ed_abs = (_verify_zero + int(ed_ms * 32)
                              if _verify_zero is not None and ed_ms else None)
            if not self._kws_verify_pass(text, final=True, ed_abs=_verify_ed_abs):
                return
        elif self._kws_stale_transcript():
            return

        # ── 队列为准（2026-12-11 zhp「以落到实处的队列为唯一事实源」）：打断/
        # 插话只认转写队列收下的内容，不认云端返回的那一瞬间。队列的只读预演
        # 先答「这条定稿我收不收」——不收（重发/迟到/与已投区间重叠、活动句
        # 已完整投过、已投前缀被改写）就没有未投递的新话，不进判定门。判定
        # 仍在入口（打断第一时间执行）；入队在门链之后（见下方 feed_sentence），
        # 预演与真写入是队列的同一个写入函数，口径只有一份。
        # 区间身份透传（2026-12-11）：入队口按区间对账（重叠丢弃/同起点补
        # 尾差）。在途记账点必须在所有门链 return 之后——见下方 feed_sentence。
        _feed_bg, _feed_ed = None, None
        if bg_ms is not None or ed_ms is not None:
            _feed_bg = self._sentence_abs(bg_ms)
            _feed_ed = self._sentence_abs(ed_ms)
        _src = self._floor_source()
        _queue_takes = True
        if _src != "raw":
            _queue_takes = self._buf.accepts_sentence(text, bg=_feed_bg, ed=_feed_ed)
        # ── 判定门核心（B3）：回声 / 发言权 / 打断一次出判决 ──────────────
        # floor 模式它说了算（回声入口即弃、打断在入口执行）；shadow 模式只
        # 拿它的结论与下面的旧门对账。
        _want_floor = self.floor_active
        _v = (
            self._core_event(
                "transcript", text, final=True,
                other_allowed=(self._other_allowed(text, bg_ms=bg_ms, ed_ms=ed_ms, bg_abs=_feed_bg,
                                                    final=True) if _want_floor
                               else self._speaker_allowed_cached()),
            )
            if (_src != "queue" or _queue_takes) else None   # 队列不收：没有新话可判
        )
        if _src == "queue" and not _queue_takes:
            self._log_floor_skip("definite")
        _floor = _want_floor and _v is not None   # 核心刚出错（_v=None）= 这一条退回旧门
        if _floor:
            if _v.echo:
                self._dropped_echo += 1
                logger.info("web-voice echo gate dropped (floor): %s", text[:40])
                self.debug_log("echo_drop", text=text[:30])
                self._push({"type": "echo_dropped", "text": text})
                return
            if _v.interrupt:
                self._floor_interrupt(text, reason=_v.reason)
        if (_src == "shadow" and not _queue_takes and _floor
                and (_v.took_floor or _v.interrupt)):
            logger.info(
                "floor-source shadow: definite judged on raw text but the queue takes "
                "nothing (took_floor=%s interrupt=%s)", _v.took_floor, _v.interrupt,
            )

        # ── 区间账本·结果入队口（原则1：已消费区间的重识别不入队）────────
        # definite 自带 bg/ed（连接坐标，零点=_stream_zero_ring_byte，与
        # _slice_sentence_pcm 同款换算）。区间全落已消费水位之前=整段是
        # 已投递音频的重识别 → 丢弃（shadow 只记）。部分重叠只记不动手
        # （尾部含真实新内容的定稿照常走文本级对齐入队）。
        if _feed_bg is not None and _feed_ed is not None:
            # 坐标对不上账（本地档/替身/账本外）时不拿 0 去比：0 永远落在水位
            # 之下，会把每一句都判成「已消费重识别」丢掉。
            _bg_abs, _ed_abs = _feed_bg, _feed_ed
            self._stuck_ban_used = False   # definite 到=服务器成句中，禁手回合划断
            if _ed_abs <= self._consumed_abs_hi:
                if self._ledger_mode() == "enforce":
                    logger.info(
                        "ledger drop: definite fully-consumed bg=%d ed=%d hi=%d text=%r",
                        _bg_abs, _ed_abs, self._consumed_abs_hi, (text or "")[:30],
                    )
                    self._last_definite_at = time.time()
                    self._last_asr_activity_at = time.time()
                    return   # 已消费内容重识别：不入队不上屏（投递即消费）
                logger.info(
                    "ledger shadow: would-drop consumed definite bg=%d ed=%d hi=%d text=%r",
                    _bg_abs, _ed_abs, self._consumed_abs_hi, (text or "")[:30],
                )
            elif _bg_abs < self._consumed_abs_hi:
                    logger.info(
                        "ledger note: definite partially-overlaps consumed bg=%d ed=%d hi=%d",
                        _bg_abs, _ed_abs, self._consumed_abs_hi,
                    )

        # ── 话语存档（2026-12-17 zhp「我只管标注，后台自动加工」）──────────
        # 开关开着才切片：整句留给 utterance_archive（落账后连同行号交出去），
        # 不要只留尾 4 秒。队列不收的重发/重叠句不留（省得一句音频里混两句）。
        # 说话人标注（2026-12-18）开着也切同一片——判「是谁」用，不多切一遍。
        from infrastructure.perception import speaker_tag, utterance_archive

        _vp_off = bool(os.getenv("DL_VOICEPRINT_OFF")) or _voiceprint_disabled_by_cfg()
        _arch_on = utterance_archive.capturing()
        _tag_on = self._speaker_tag_on()
        _arch_pcm: bytes | None = None
        if (_arch_on or _tag_on) and (_src != "queue" or _queue_takes):
            _arch_pcm = self._slice_sentence_pcm(bg_ms, ed_ms, max_bytes=960000)
            if _arch_pcm is not None and _arch_on:
                self._archive_chunks.append(_arch_pcm)

        # ── 渐进式声纹识别（2026-10-30 zhp：自动注册，不需要提前录）──
        # 安全容器：声纹模型不可用/崩溃 → 直接跳过，绝不阻塞成句链路
        self._current_speaker_id = ""
        self._current_speaker_label = _unknown_speaker()
        self._current_speaker_tag = {}
        self._current_speaker_tag_at = 0.0
        # TTS 回声在声纹段之后的公共路径有覆盖率门（echo gate dropped，
        # :echo_cov 0.6 + ≥6 字）——单机版无声纹时同样可达，不在此重复设门。
        if (_vp_off or getattr(self, "_vp_force_off", False)):
            pass  # 声纹禁用（系统配置关 / 客户匿名会话强制关）→ 跳过
        else:
          try:
            from infrastructure.perception.speaker_registry import get_speaker_registry
            from infrastructure.perception.voiceprint import embed

            sentence_pcm = self._slice_sentence_pcm(bg_ms, ed_ms)
            if sentence_pcm is None:
                # 兜底必须在入口（2026-11-02 事故：原兜底写在 sentence_pcm
                # 非空分支内部=死代码——长时间会话 bg/ed 超 PCM 环后切片
                # 全 None → 声纹+注意力门整体静默跳过，句子全 pass-through）
                tail = bytes(self._pcm_ring[-64000:])
                if len(tail) >= 32000:
                    sentence_pcm = tail
            if sentence_pcm is not None:
                # 日常标注保留（2026-11-09）：句切片进 utterance 累积，flush
                # 时拼成整段登记 annotatable（前端 hover 标注的音频来源）
                self._utt_pcm_chunks.append(sentence_pcm[:960000])   # 单句 30s 上限
            if sentence_pcm is not None:
                emb = embed(sentence_pcm)
                if emb is not None:
                    # ── 顺序反转（2026-11-01 12:25 zhp"把我的声音当回声"）──
                    # 先 identify：已注册真人（sim≥阈值）优先放行，跳过下面
                    # 所有回声判定——真人的声音永远不该被回声门拦。
                    # 只有"库里没有的声音"才回头做 TTS 回声硬杀。
                    registry = get_speaker_registry(self.instance_id)
                    profile, sim = registry.identify(emb)  # 自动注册已关：无匹配→profile=None
                    # 播报期识别弃权（2026-12-05 zhp 声纹失准止损）：播报活跃
                    # 窗内 2s 环被 TTS+环境混音污染，identify 结果结构性不可信
                    # （背景源 sim 0.37-0.49 与真人 0.41-0.46 分布重叠骑线）
                    # ——不认身份、不打标签、不刷新命中基准（污染段冒充命中
                    # 会把失效带基准一起带偏，解说洪流标"浩普"即此路径）。
                    # TTS 回声硬杀与注意力门按未知声音照常裁决；打断资格走
                    # partial 级 onset（≥3 字非回声即断），不依赖此处。
                    if self._tts_echo_suspect():
                        logger.info(
                            "web-voice speaker check abstained (playback window): sim=%.2f",
                            sim,
                        )
                        profile = None
                    # 命中门槛 0.45（2026-11-01 交接 P2b：本人 25 样本仍不命中）：
                    # 注册表 MATCH_THRESHOLD=0.55 对"注册样本 vs 实时麦克风句"跨
                    # 通道相似度偏严。实测间隔宽阔（真人自比 ≈0.6-0.77 / TTS 对
                    # 真人 ≈0.0-0.3），0.45 仍在安全带内；判定日志带 sim 可校准。
                    # matched = 身份判定（identify 命中任何注册声纹）——只用于
                    # 说话人分流（旁人拦 other_speaker）；打断资格在 _vp_ok 按
                    # barge_scope 另算（2026-11-06 回归修复：篡改 matched 会把
                    # background 旁人从 other_speaker 拦截漏成失效带放行）
                    matched = profile is not None and sim >= 0.45
                    _short_clip = (ed_ms - bg_ms) < 2500
                    if (
                        not matched and profile is not None
                        and self._in_attended(profile)
                        and (sim >= 0.30 or _short_clip)
                        and self._last_user_hit_at > 0
                        and time.time() - self._last_user_hit_at < 60
                    ):
                        # 句级连续性（2026-11-02，与 partial 级同款的不对称补齐）：
                        # 60s 内本人命中过 + sim≥0.35 → 算本人。治"自言自语/
                        # 低声短句被拦"（实测注册后正常说话 0.55-0.94 七连命中，
                        # 含糊短句掉 0.3x——同一人多状态嵌入是一片分布，注册
                        # 只覆盖正常模式）。不全局降 0.45 线：旁人分布 0.15-0.42
                        # 会混进来；时间局部性是精准的放宽。
                        # 极短句（<2.5s，喊名字）豁免 sim（2026-11-07 zhp"说了
                        # 小满标未知"：两字切片嵌入崩坏 0.07-0.09，sim 是纯噪声
                        # ——60s 内本人命中过 = 喊名字的就是刚说话的人）。
                        matched = True
                        self.debug_log("vp_continuity", sim=round(sim, 2),
                                       short=_short_clip)
                    self._voiceprint_matched = matched
                    tts_window = (
                        self._tts_echo_embed is not None
                        and time.time() - self._tts_echo_at < 30.0
                    )

                    # ── TTS 回声硬杀（2026-11-01 zhp"你的声纹特征要过滤掉"）──
                    # 已匹配真人不受影响；未匹配声音在 TTS 播放窗口内
                    # 先与"刚播的 TTS 声音"比，cos≥0.45 = 回声，丢弃。
                    # ⚠ 实测更正（2026-12-12 回声专项）：这道闸在线上拦不住回声，
                    # 别把它当成"修通就管用"的音频防线，也别为它去修环缓——
                    #   · 留痕：它活着的那段日子（11-11→12-06，声纹开着）129 句
                    #     音频/文本双裁决里，29 句是文本闸确认的回声（覆盖率
                    #     0.9~1.0），这 29 句 cos 中位 0.12、最高 0.39，全部低于
                    #     0.45，一句没拦；同期文本闸放行的 100 句中位也是 0.12。
                    #     两个分布重叠，挪线也分不开。
                    #   · 机制：它比的是**消回声之后**的残声。消回声器的本职就是把
                    #     "像小满的那部分"消掉，剩下的在音色上已经不像小满。同一段
                    #     真实中文 TTS 回声：进消回声器之前 cos 0.71~0.91，之后
                    #     0.01~0.14（受控实验复现）。电平和底噪不是原因——干净
                    #     TTS 降到 -60dBFS 叠同档底噪，cos 仍有 0.74。
                    #   · 它只在"麦克风没经过消回声、原样直达引擎"的接法下才认得回声。
                    # 引擎这一侧真正管用的音频判据是**响度**（残声很轻），不是音色：
                    # 见 _playback_energy_frame。回声的根修在壳的消回声器。
                    if tts_window and not matched:
                        import numpy as _np

                        a = _np.asarray(self._tts_echo_embed, dtype=_np.float32).flatten()
                        b = _np.asarray(emb, dtype=_np.float32).flatten()
                        cos = float(
                            _np.dot(a, b)
                            / (max(1e-6, _np.linalg.norm(a)) * max(1e-6, _np.linalg.norm(b)))
                        )
                        if cos >= 0.45:
                            self._push({"type": "other_speaker", "text": text,
                                        "speaker": "小满(回声)", "sim": round(cos, 2)})
                            self.debug_log("tts_echo", sim=round(cos, 2), text=text[:30])
                            logger.info(
                                "web-voice TTS-ECHO gate dropped (cos=%.2f): %s",
                                cos, text[:30],
                            )
                            return
                        # 近失观测（2026-11-11）：pass 侧 cos 一次可见——「地点」
                        # 类碎片当时声学上到底像不像回声，不再只靠 coverage 反推
                        logger.info(
                            "web-voice tts-echo cos=%.2f below 0.45 (pass): %s",
                            cos, text[:20],
                        )

                    # ── 说话人分流（2026-11-01 12:31 zhp：人类都放行，
                    #    按说话人解耦标注"张三：xxx / 未知：xxx"）──
                    # 说话人判定 info 化（2026-11-01 zhp"我明明录过声音为什么
                    # 未知"）：sim 值+切片大小一次可见——切片 0B=bg/ed 时间戳
                    # 与 PCM 环错位（换 ASR 后高发）；sim 贴门槛=阈值问题；
                    # sim 极低=切片音频错位或提取问题。
                    logger.info(
                        "web-voice speaker check: %s sim=%.2f pcm=%dB",
                        profile.speaker_id if matched else "UNKNOWN",
                        sim, len(sentence_pcm),
                    )
                    if matched:
                        self._current_speaker_id = profile.speaker_id
                        self._utt_matched_id = profile.speaker_id   # 句级归属（标注自动负样用）
                        self._current_speaker_label = profile.label or profile.speaker_id
                        self._current_speaker_att = self._in_attended(profile)
                        if not self._current_speaker_att:
                            # 不在关注集合（旁人档 / 指定模式下的其他声纹人）
                            # → 拦在对话外；指定模式下李四说话不延长张三的轮次
                            self._push({"type": "other_speaker", "text": text,
                                        "speaker": profile.label, "sim": round(sim, 2)})
                            self.debug_log("unattended_speaker", speaker=profile.speaker_id, text=text[:30])
                            logger.info("web-voice SPEAKER gate: %s(%s) filtered: %s",
                                        profile.speaker_id, profile.role, text[:30])
                            return
                        # 关注集合内命中：刷新失效带基准（_vp_degraded 判据源）
                        self._last_user_hit_at = time.time()
                        registry.note_agent_interaction(profile.speaker_id)
                        self.debug_log("speaker_pass", speaker=profile.speaker_id,
                                       role=profile.role, sim=round(sim, 2))
                        # 取证（2026-11-07 标签断点：五连命中标未知）——命中后
                        # label/关注位实际值，与归属更新/flush 三点对账
                        logger.info(
                            "web-voice speaker label set: %r att=%s",
                            self._current_speaker_label, self._current_speaker_att,
                        )
                    else:
                        # 注意力门（2026-11-02 zhp"listen 关注谁，影响 ASR 结果
                        # 后的事件断句"）：attention=user（默认）时未识别句不进
                        # 对话——不构成事件、不刷新断句计时、不打断播报。
                        # 嘈杂环境旁人闲聊/电视声不再灌进 agent。喊实例名的
                        # 句子放行（点名必须响应，唯一越闸信号）；
                        # attention=anyone → 旧行为（未知放行+标注）。
                        called = bool(self._agent_names) and any(
                            n in text for n in self._agent_names
                        )
                        # 失效带放行（2026-11-02）：声纹 10 分钟没认出过
                        # 用户=判据不可信，注意力门基于不可信判据严格拦截
                        # =把真用户关在门外。degraded 带退回文本层默认
                        # （放行+标未知说话人），声纹恢复命中后带自动退出。
                        if self._vp_degraded():
                            self.debug_log("attention_degraded_pass", sim=round(sim, 2))
                        elif (not getattr(self, "_vp_force_off", False)
                              and self.attention != "anyone" and not called):
                            self._push({"type": "other_speaker", "text": text,
                                        "speaker": "注意力外", "sim": round(sim, 2)})
                            self.debug_log("attention_gate",
                                           sim=round(sim, 2), text=text[:30])
                            logger.info(
                                "web-voice ATTENTION gate dropped (sim=%.2f): %s",
                                sim, text[:40],
                            )
                            return
                        # 未知人类声音：放行（点名 or anyone 模式）。说话人标注在
                        # utterance 级（flush 时前缀一次）——句级前缀会破坏出站
                        # 精确差分。
                        self._utt_matched_id = ""
                        # 多人区分（2026-11-11 zhp 测试功能，默认关）：未知声纹临时
                        # 聚类——余弦≥0.55 归入已有 未知·甲/乙/丙…（封顶 6 人），
                        # 否则新建。几个人说话立即可见；hover 归属把临时身份转正。
                        _tmp = self._vp_tmp_assign(emb) if self._vp_cluster else ""
                        self._current_speaker_id = ""
                        self._current_speaker_label = _tmp or _unknown_speaker()
                        self._current_speaker_att = self._vp_degraded()
                        self.debug_log("speaker_unknown_pass",
                                       sim=round(sim, 2), called=called, text=text[:30])
          except Exception:
            logger.debug("speaker gate skipped", exc_info=True)
        # ↓ 以下为原有链路（白字上屏 → 停播 → 聚合注入）
        """成句确认（= 前端白字出现）。zhp 定规则：白字出现 = 用户在说话，
        播报必须停。

        - 停播判定不受 partial 级打断闩锁（``_user_interrupted``）限制：同一轮
          播放中被闩锁挡住的第二次确认句照样停（2026-10-28 "行行行那你先
          停吧"没停的根因之一）。
        - 活跃窗口含段间合成间隙：标记在两段音频之间会闪断（浏览器队列排空
          即报 end），用"最近 2s 内有播放信号"兜底——用户的话不能掉缝里。
        - 覆盖率只决定"注入 or 回声丢弃"，不再决定停不停。
        """
        if not self.floor_active:
            # 旧回声闸（floor 模式不跑：回声已在入口按播放区间判过；核心出错时
            # floor_active 自己翻回 False，照旧落到这道闸）。floor 模式下队列不收
            # 的定稿没进判定门，同样不跑——它到不了队列，照旧走到下面的入队口由
            # 队列自己丢，门链其余环节与从前一致
            _blocked = self._echo_gate_blocks(text)
            if _blocked:
                return
        # 过闸确认句=真人话实锤：此刻才抬作废水位（2026-11-11 根修，见
        # _confirm_void_watermark——开口不再抬，幽灵/回声假开口杀不掉新回复）；
        # 语句归属门（2026-12-27 seq55-58 整轮误杀案）：已投递旧句的迟到
        # definite 不再抬，见 _confirm_void_watermark_on_sentence
        self._confirm_void_watermark_on_sentence(text, source=_src, queue_took=_queue_takes)
        # 同句修订合并（2026-11-05）：definite 完整版迟到（utterance 已终结）
        # 与 10s 内已送文本高度重合 → 丢弃，不重复落账
        # 声纹门槛（2026-11-01 晚 zhp"我说话打断，其他人的不打断"）：
        # 回声窗内用户本人的句子 → 停播；未知/他人 → 不停播（照常上屏+注入，
        # 说话人标注让模型自己判断理不理）。
        # 失效带放行（2026-11-02）：声纹 10 分钟没认出过用户=档案废，
        # 确认句（白字）是比 partial 更强的真人证据——停播 fail-open
        _scope = getattr(self, "_barge_scope", "user")
        _vp_ok = (
            _scope == "anyone"
            or (
                getattr(self, "_voiceprint_matched", False)
                and (_scope == "registered" or getattr(self, "_current_speaker_att", False))
            )
            or self._vp_degraded()
        )
        _instruct = self._interrupt_triggered(text)
        if not self.floor_active and self._echo_recent_now():
            # 播报白字即停闸：缺省 open（True）=本人白字即停恢复；保守档
            # （False，逃生舱）收窄为指令式（喊停词/词表/点名）。回声未修
            # 期（12-05 白天）声纹在播报期结构性失准曾强制收窄。文字照常上屏+注入。
            if _instruct or getattr(self, "interrupt_playback_open", True):
                if _vp_ok:
                    stopped = False
                    try:
                        from infrastructure.perception.voice_output import (
                            arm_cut_signal, stop_playback,
                        )

                        stopped = stop_playback(instance_id=self.instance_id)
                        # 收声闸（长时效）：白字成句=确凿插话，在飞 turn 立刻收声，
                        # 别把整段生成完再让新句子漏出来盖过用户的话头
                        arm_cut_signal(self.instance_id, ttl_s=30.0)
                    except Exception:
                        logger.debug("interrupt stop failed", exc_info=True)
                    logger.info("web-voice sentence-stop user (stopped=%s): %s",
                                stopped, text[:40])
                    self.debug_log("interrupt", stopped=stopped, text=text[:30])
                else:
                    logger.info("web-voice sentence pass-through (non-user speaker): %s",
                                text[:40])
            else:
                logger.info("web-voice sentence pass-through (playback conservative): %s",
                            text[:40])
        # 用户本人的白字 = 确凿在插话：取消一切待恢复的续播（真人压过
        # 恢复）；他人/未知白字不动恢复流程；失效带同样放行（同上）。
        # 播报保守档：非指令白字不取消恢复（背景内容不该压过续播判定）。
        if _vp_ok and (
            not self._echo_recent_now()
            or _instruct
            or getattr(self, "interrupt_playback_open", True)
        ):
            self._cancel_recovery()
        # 定稿只更新队列里的文本版本，自己不触发任何显示/投递动作
        # （2026-12-11 zhp：不存在独立于断句判断的「定准」环节——投递的
        # 时候队列里是什么文本就投什么，定稿版已到用定稿版、没到用草稿，
        # 迟到的不补）。何时投由 voice/gates/deliver.decide 断句判断决定，
        # 通过后写通道→写事件→前端渲染一次完成（_emit_to_instance）。
        self._last_speech_at = time.time()
        self._sentence_total += 1
        # ── 链路计时锚点①：ASR 确认（说过回声/他人门禁的才是真人句）──
        t = self._turn_timing
        now = time.time()
        # 新表判定：无表 / 45s 僵尸 / 上一轮已封口派出但 8s 内没等到回声
        # （agent 哑了或被打断没出声——旧表作废，本轮重新开表）
        if (
            t is None
            or ("push" not in t and now - t.get("asr", now) > 45)
            or ("flush" in t and "push" not in t and now - t["flush"] > 8.0)
        ):
            self._turn_timing = {
                "speech_end": self._last_vad_speech_at or self._last_speech_at,
                "asr": now,
            }
            self._work_s = 0.0
            self._tool_busy_at = None
        else:
            # 同一轮的后续句：刷新"最后一帧人声"。TTS 播放中 mic 会收到小满
            # 自己的声音，VAD 时间戳被回声刷高——那不是用户语声，用句子到达
            # 时刻近似（比真实语声结束晚 ~0.5s，可接受）
            if is_tts_active(self.instance_id):
                cand = now
            else:
                cand = self._last_vad_speech_at or now
            self._turn_timing["speech_end"] = max(t.get("speech_end", 0.0), cand)
            self._turn_timing["last_asr"] = now  # 断句口径锚点：最后确认句（2026-11-02 zhp）
        self._last_asr_activity_at = time.time()  # 确认句也是 ASR 流活动
        # ── 说话人标注（2026-12-18 zhp：每句标上是谁，只标不拦）──
        # 放在「白字上屏 → 停播」之后：字幕、打断停播都不能等声纹。标上了显示名
        # 就从占位换成名字，下面的归属 / 换人隔断 / 出队前缀照常走。
        # 2026-12-23 zhp「都改」起不再当场算：停嘴时预算过的直接用，没人等这个
        # 结论就丢后台、投出时取，只有要判「换人了没有」时才当场判（_tag_definite）。
        if _tag_on:
            self._tag_definite(_arch_pcm)
        # ── 说话人切换硬隔断（2026-11-01 zhp："有明确间隔的应该硬隔断"）──
        # 多人环境（旁人连续聊天）里，句级声纹的说话人切换点就是 utterance
        # 边界：旁人接话瞬间把上一说话人的积压立即终断送出——用户的话不被
        # 旁人的持续人声拖着不终断（灰字永挂根因），旁人的话也独立成段
        # （带"未知说话人"前缀，要不要理由模型判断）。
        _speaker = self._current_speaker_id
        if (
            self._buf.has_unflushed()
            and self._pending_speaker is not None
            and _speaker != self._pending_speaker
            and not (self._pending_speaker_att and self._current_speaker_att)
        ):
            # 集合内成员间切换（张三→李四无缝接续）= 同一轮连续内容，不隔断
            # （2026-11-02 zhp：默认"从李四和张三都没有话的时候截断"）；
            # 集合外接话（旁人 / 指定模式外的人）照旧隔断——指定模式"以谁
            # 做截断"：张三停了李四在说不延长，李四句到达即张三段成事件。
            logger.info(
                "web-voice speaker switch %r→%r: flush pending utterance",
                self._pending_speaker or "未知", _speaker or "未知",
            )
            self._flush_pending(force=True)
        # ── 说话人标注的换人隔断（2026-12-18 zhp：每句标上是谁）──
        # 积压里那句和这一句标成了两个人（我 ↔ 其他说话人）→ 分开成两段，不把
        # 两个人的话并成一句。判不了的短句（who 为空）跟着积压走，不隔断。
        _tag = self._current_speaker_tag
        _ptag = self._pending_speaker_tag
        if (
            self._buf.has_unflushed()
            and _tag.get("who")
            and _ptag.get("who")
            and _tag["who"] != _ptag["who"]
        ):
            logger.info(
                "web-voice speaker tag switch %s→%s: flush pending utterance",
                _ptag["who"], _tag["who"],
            )
            self._flush_pending(force=True)
        if not self._buf.has_unflushed():
            # 归属判据只看已定稿未消费（has_unflushed）——pending_content 含
            # live，连续说话时恒真=归属更新死锁（2026-11-07 五连命中标未知根因）
            self._pending_speaker = _speaker  # 无积压：新 utterance 归属本说话人
            self._pending_speaker_label = self._current_speaker_label
            self._pending_speaker_att = self._current_speaker_att
            self._pending_speaker_tag = _tag
            # 取证（2026-11-07 标签断点）：归属更新三点对账之二
            logger.info(
                "web-voice utterance owner set: %r label=%r att=%s",
                self._pending_speaker, self._pending_speaker_label,
                self._pending_speaker_att,
            )
        # definite 定稿入队（2026-11-05 回归修复：8afc9e0 perf 重构把
        # _buf.feed_sentence(text) 挪进 feed_sentence 却漏了接线——确认句
        # 从此不进队列，定稿锁/硬隔断/终断升级/静默哨兵全链路失效，12 个
        # 存量测试红灯的根因）。开话轮判据取在入队之后（见下）。
        # 在途记账（12-10 漏话根修；12-11 移到门链之后）：只有真的会入队
        # 投递的 definite 才进 pending——被声纹/注意力门丢弃的不占水位。
        if _feed_ed is not None:
            self._ledger_pending_ed = max(self._ledger_pending_ed, _feed_ed)
        # 「字没变」钟（2026-12-23 zhp「都改」）：定稿改了队列里的字才算字变了；
        # 只是确认草稿（一个字没改）不算——「说完了」规则的字钟不归零。
        _text_before = self._pending_text()
        self.feed_sentence(text, bg=_feed_bg, ed=_feed_ed)
        if self._pending_text() != _text_before:
            self._last_text_change_at = time.time()
        self._note_cloud_end(ed_ms)
        # 空 definite 不重开话轮（2026-11-05 zhp 实测"明明有新内容却说他说
        # 完了"）：终断已把 partial 尾巴带走后，迟到的确认句只是补录定稿
        # （入队后队列仍空）——此时置 _utterance_open=True 会让空队列+话轮
        # 开在下一轮 flush 误发"他说完了"空终断，agent 收到与刚发出的内容
        # 事件相矛盾的噪声信号。只有确实带来新 pending 内容才开话轮。
        if self._buf.pending_content():
            self._utterance_open = True
            self._sentences += 1
    def _enroll_absorb(self, text: str, bg_ms: int, ed_ms: int) -> None:
        """注册模式单句入档（2026-11-07 zhp 一段话版）：质量闸+入档+时长进度。

        与对话链完全隔离——调用方在入口短路，队列/事件/打断全不经过。
        完成判据=累计有效语音时长（definite 的 bg→ed 区间），转写内容不
        参与判据——ASR 听错、拆句并句都不卡进度；用户也可随时手动点
        「完成」收口（finish_enrollment）。达标/超时/质量闸拒绝时播报一次。
        """
        # 语段外话语不入档（2026-11-12）：注册=读语段。开场白/抱怨（「哎，
        # 又要重新录一下声纹」）入锚即毒锚——正常朗读句随后被质量闸误杀。
        if not _reads_passage(text):
            self._enroll_offp_streak += 1
            if self._enroll_offp_streak >= 5:
                # ASR 持续判语段外=疑似环境性听不清：降级放行，同源性交给质量闸
                self._enroll_offp_streak = 0
                logger.info("web-voice enroll: 语段外判定×5，降级放行交质量闸")
            else:
                self.debug_log("enroll_offpassage", text=text[:30])
                self._push({"type": "enroll_progress", "left": 1,
                            "have": round(self._enroll_have, 1),
                            "need": voice_settings.ENROLL_NEED_S,
                            "hint": "这句没在语段里，没算进去——请接着读屏幕上的那段话。",
                            "text": text[:30]})
                return
        self._enroll_offp_streak = 0
        try:
            from infrastructure.perception.speaker_registry import get_speaker_registry
            from infrastructure.perception.voiceprint import embed

            sentence_pcm = self._slice_sentence_pcm(bg_ms, ed_ms)
            if sentence_pcm is None:
                tail = bytes(self._pcm_ring[-64000:])
                if len(tail) >= 32000:
                    sentence_pcm = tail
            if sentence_pcm is None:
                self._push({"type": "enroll_progress", "left": 1,
                            "have": round(self._enroll_have, 1),
                            "need": voice_settings.ENROLL_NEED_S,
                            "error": "没采到这句的音频，请继续自然读那段话。",
                            "text": text[:30]})
                return
            emb = embed(sentence_pcm)
            if emb is None:
                self._push({"type": "enroll_progress", "left": 1,
                            "have": round(self._enroll_have, 1),
                            "need": voice_settings.ENROLL_NEED_S,
                            "error": "这句太短/太轻，请再自然读几句。",
                            "text": text[:30]})
                return
            registry = get_speaker_registry(self.instance_id)
            # 质量闸（2026-11-02 污染事故）：注册句须与目标档已吸收句同源
            # （相似 ≥0.60），混入他源 → 中断注册提示重录。本次注册首句豁免
            # （_enroll_have==0）：fresh 清锚点发生在入档时，重录首句面对的
            # 还是旧锚点（2026-11-07 回归：误删豁免致重录首句对旧样本被拒）。
            # 同源校验只对本次录制会话内吸收的句（2026-11-12 zhp「不要丢之前的
            # 手动录音」）：重录=往分布添席不换血，库里老锚（哪怕是失配旧链）
            # 不参与这场比对——否则失配老锚会把新录每句都判不同源，重录永生
            # 死结。外人混入防护不弱：会话内参照随录随长，混入句必低分。
            _session_best = 0.0
            if self._enroll_session_embs:
                import numpy as _np
                _e = _np.asarray(emb, dtype=_np.float32).flatten()
                _n = max(1e-6, float(_np.linalg.norm(_e)))
                for _ref in self._enroll_session_embs:
                    _r = _np.asarray(_ref, dtype=_np.float32).flatten()
                    _session_best = max(_session_best, float(_np.dot(_e, _r) / (_n * max(1e-6, float(_np.linalg.norm(_r))))))
            if self._enroll_session_embs and _session_best < 0.60:
                self._enroll_reject_streak += 1
                if self._enroll_reject_streak >= 3:
                    # 3 连疑=声源真变了（外人混入/环境突变）→ 中止（2026-11-02
                    # 污染事故语义保留）；单句疑只跳过（2026-11-12：AEC3 链上
                    # 同人句间 sim 波动 0.34~0.41，单句低分杀整场=误杀真用户）
                    self._end_enrollment_state()
                    _msg = ("连续几句都对不上，环境可能太吵，先停了。"
                            "请换个安静点的时候，在系统设置里重新点「录制我的声纹」。")
                    self._push({"type": "enroll_progress", "left": 0,
                                "error": _msg, "text": text[:30]})
                    logger.info(
                        "web-voice enroll QUALITY gate: mixed source ABORT sim=%.3f have=%.1fs streak=3",
                        _session_best, self._enroll_have,
                    )
                    from infrastructure.perception.voice_output import speak
                    speak(_msg, instance_id=self.instance_id)
                    return
                self.debug_log("enroll_skip_suspect", sim=round(_session_best, 2), text=text[:30])
                logger.info(
                    "web-voice enroll QUALITY gate: sentence skipped (sim=%.3f have=%.1fs streak=%d)",
                    _session_best, self._enroll_have, self._enroll_reject_streak,
                )
                self._push({"type": "enroll_progress", "left": 1,
                            "have": round(self._enroll_have, 1),
                            "need": voice_settings.ENROLL_NEED_S,
                            "hint": "这句和刚才录的不太像，没算进去——请把这句再读一遍。",
                            "text": text[:30]})
                return
            self._enroll_reject_streak = 0
            p2 = registry.enroll_speaker(
                emb, speaker_id=self._enroll_target, label=self._enroll_label,
                fresh=self._enroll_pending_fresh)
            self._enroll_pending_fresh = False   # fresh 只作用首句
            self._enroll_target = p2.speaker_id  # 新建档回填 id（后续句并入同档）
            self._enroll_session_embs.append(emb)
            self._enroll_have += max(0.0, (ed_ms - bg_ms) / 1000.0)
            self._current_speaker_id = p2.speaker_id
            self.debug_log("enroll", have=round(self._enroll_have, 1), text=text[:30])
            if self._enroll_have >= voice_settings.ENROLL_NEED_S:
                self._finish_enrollment_common()
            elif time.time() - self._enroll_started_at > voice_settings.ENROLL_MAX_WAIT_S:
                # 超时兜底：一直没读够（环境吵/人离开）自动收口并如实播报
                self._end_enrollment_state()
                self._push({"type": "enroll_progress", "left": 0})
                from infrastructure.perception.voice_output import speak
                speak("录的时间有点长，先这样。识别效果可能一般，建议在安静环境重新录一次。",
                      instance_id=self.instance_id)
            else:
                self._push({"type": "enroll_progress", "left": 1, "text": text[:30],
                            "have": round(self._enroll_have, 1), "need": voice_settings.ENROLL_NEED_S,
                            "passage": _ENROLL_TEXT})
        except Exception:
            logger.exception("web-voice enroll absorb failed")
            self._enroll_left = 0

    def _finish_enrollment_common(self) -> None:
        """注册收口公共路径（自动达标 / 手动点「完成」共用）：置完成态+播报。"""
        self._end_enrollment_state()
        self._push({"type": "enroll_progress", "left": 0})
        from infrastructure.perception.voice_output import speak
        speak("好，声纹录完了，现在正常说话我就能认出你。",
              instance_id=self.instance_id)


    def feed_sentence(self, text: str, bg: int | None = None,
                      ed: int | None = None) -> None:
        """确认句后处理：定稿入队 + [asr-perf] 成句耗时日志 + 静默期句级哨兵。

        bg/ed = 环绝对字节区间（句子身份，2026-12-11）；None=无区间路径
        （本地 ASR / 待机交棒，唯一写者不需要对账）。

        2026-11-05 回归修复：8afc9e0 perf 重构把 _buf.feed_sentence(text)
        从 _on_sentence 挪进本方法做耗时统计，但漏了接线（无人调用、
        definite 不进队列）——恢复 _on_sentence 尾部调用并补回入队首行。
        """
        self._buf.feed_sentence(text, bg=bg, ed=ed)   # 写入转写队列（区间身份对账）
        self._note_utterance()   # 成句计数（聆听自动降待机的材料）
        self._last_definite_at = time.time()   # 投递延迟打点：definite 到达时刻
        self._utter_def_at = self._last_definite_at   # 这段话里有过定稿（纯草稿投出时读数记「不适用」，不借用上一句的）
        dt_total = (time.time() - self._first_partial_perf_at) if self._first_partial_perf_at else 0.0
        logger.info(
            "[asr-perf] sentence done: provider=%s partial_n=%d 首字→成句=%.2fs text=%s",
            getattr(self, "_perf_provider", "?"), self._partial_perf_n, dt_total, (text or "")[:30],
        )
        self._partial_perf_n = 0
        self._first_partial_perf_at = 0.0
        self.debug_log("sentence", text=text[:40])
        # 静默期句级哨兵（2026-11-02 zhp：每句 ASR 之后查关键词——命中立即
        # 结束静默期，全部收集汇总成一个事件触发；句级检查即时（不等断句窗））
        _kw = self._silent_keyword_hit(text)
        if _kw is not None:
            self._last_dialogue_voice_at = time.time()
            self._silent_flush(f"{self._current_speaker_label or _unknown_speaker()}：{text}")
            # 触发句已随汇总一次性投递：清空队列（zhp 模型第 3 步"投递所有
            # 消息清空队列"）——否则常规出口稍后把同一句再发一遍（双投递）。
            # discard 而非 consume：扔也记账，迟到 definite 对账弃掉（2026-12-10）
            self._discard_queue()
            self._core_event("other_done")   # 判定门核心（B3）：话轮出队
        # 静默期本人开口不退静默（2026-11-12 zhp 澄清：从未设计过「本人开口
        # 转对话」——此前注释属错误归属，分支已拔除）：静默期收集不分人，
        # 随下次唤醒词命中汇总带出。退出触发全集=①唤醒词命中（上方汇总投
        # 递）②模型开口（TTS 起播，_agent_voice_began）③人类手动切换。
        self._push_draft_state()

    def begin_enrollment(
        self, target_id: str | None = None, label: str = "", fresh: bool = False,
    ) -> None:
        """声纹注册模式入口（系统设置按钮）：清队列残句、进入注册态。

        2026-11-07 zhp 重定：一段话一次下发（不逐句）、无开始播报（TTS 占
        通道让用户干等）；完成判据=累计有效语音时长≥voice_settings.ENROLL_NEED_S，转写
        与原文有出入不卡进度，读够也可手动「完成」收口。
        2026-11-06 多声纹：target_id=None → 录制新档案；给定 → 重录该档
        （fresh 清锚点从零吸收）。期间对话链完全静止。
        """
        self._enroll_target = target_id
        self._enroll_label = label or ""
        self._enroll_pending_fresh = bool(fresh)
        self._enroll_left = 1                  # 哨兵：注册中
        self._enroll_reject_streak = 0
        self._enroll_offp_streak = 0
        self._enroll_session_embs = []
        self._vad_speech_started_at = 0.0   # 注册前开口计时作废（10:13 实证：残留开口令录制后 flush 断句账 61.42s+STUCK）
        self._enroll_have = 0.0
        self._enroll_started_at = time.time()
        self._discard_queue()                  # 入口清残句：注册期零投递（扔也记账）
        self._core_event("other_done")
        try:
            from infrastructure.perception.voice_output import stop_playback
            stop_playback(instance_id=self.instance_id)   # 录制时静音实例对话（zhp 2026-11-07）：TTS 残声混入
            # PCM 环会污染注册锚点，也让用户戴着回声读照读段
        except Exception:
            pass
        who = self._enroll_label or ("新声纹" if target_id is None else "该档案")
        self._push({"type": "enroll_progress", "left": 1, "label": who,
                    "passage": _ENROLL_TEXT, "have": 0.0, "need": voice_settings.ENROLL_NEED_S})
        logger.info("web-voice enrollment STARTED (ui entry) target=%s label=%s",
                    target_id or "NEW", self._enroll_label)

    def finish_enrollment(self) -> None:
        """用户手动点「完成」（2026-11-07 zhp）：读够了自己收口，不等判据。"""
        if self._enroll_left <= 0:
            return
        self._finish_enrollment_common()

    def _discard_queue(self) -> None:
        """清队列（扔也记账）+ 水位转正（2026-12-11）：discard 本身不碰账本，
        被清掉内容的区间必须转正，否则同一段音频的重放会再入队一次。"""
        try:
            self._buf.discard()
        finally:
            self._settle_ledger()

    def _end_enrollment_state(self) -> None:
        """注册终态清理（完成/取消/中止/超时共用）：哨兵归零，注册期残留句
        不泄漏给对话链（10:13 实证：录制一终止，注册前滞留的 utterance 连同
        agent 插话一并冲进对话）。"""
        self._enroll_left = 0
        self._core_event("other_done")
        try:
            self._discard_queue()   # 扔也记账：注册期残句不进对话且不因清理而重投
        except Exception:
            pass

    def cancel_enrollment(self) -> None:
        if self._enroll_left <= 0:
            return
        self._end_enrollment_state()
        self._push({"type": "enroll_progress", "left": 0, "cancelled": True})
        logger.info("web-voice enrollment cancelled")

    def _push_draft_state(self) -> None:
        """转写现场状态下行（2026-11-05 zhp：ASR 结果状态可视化）。

        页面 draft 暂存架数据源：pending=已成句未注入文本（_buf 消费锁之后
        的待出队部分）、silent_n=静默期已收集条数——「未注入」与「静默累计」
        分开呈现，不再让"我说了它怎么没反应"成为黑盒。

        hold（2026-12-28）：队列有待注入内容且投递闸判不投时，带上闸的
        原文原因（短句留队/等定稿/等证据…）——「我说了半句没下文」从黑盒
        变成一句事实。decide() 是纯谓词可安全预演，preview=True 不落判定
        日志（取证只归正式调用）。不显示「已听懂」——闸没放行就没有听懂。
        """
        try:
            pending = self._buf.pending_preview().strip()
            hold = ""
            if pending:
                try:
                    from infrastructure.perception.voice.gates import deliver \
                        as _deliver_gate
                    _ok, _reason = _deliver_gate.decide(self, force=False,
                                                        preview=True)
                    if not _ok:
                        hold = _reason
                except Exception:
                    logger.debug("draft hold preview failed", exc_info=True)
            in_silent = self._in_silent()
            self._push({
                "type": "draft_state",
                "pending": pending[:300],
                "hold": hold,
                "silent": in_silent,
                "silent_n": len(self._silent_buf) if in_silent else 0,
                # 唤醒词随行（zhp 2026-11-05：页面三态展示"说「xx」可叫醒"需要它）
                "silent_keywords": list(self._silent_keywords),
                "persist": self._silent_persist,
                # 收音明细（zhp：换行+时间戳）：_silent_buf 本就存了时刻，下行带上
                "silent_texts": [
                    {"ts": time.strftime("%H:%M", time.localtime(ts)), "text": t}
                    for ts, t in self._silent_buf[-12:]
                ] if in_silent else [],
            })
        except Exception:
            logger.debug("push draft_state failed", exc_info=True)

    def _maybe_local_finalize(self):
        """本地 ASR 档（2026-11-07 三档）：发音停顿超窗 → 整段转写本轮缓冲 →
        走 on_sentence 定稿链（队列/声纹/分段/注入全复用）。

        证据源与 provider 无关：静默=终断锚点（_last_gate_open_at，feed_pcm
        只给真实人声/能量过门刷新）。窗取 0.9s（比投递 pause_s 稍长——转写
        成本高不做试切，一次收整轮）。模型未下载 → available False → 转写
        返回空串，不产生事件。

        推理下沉 worker 线程（2026-11-07 机器过载实证）：SenseVoice 推理
        同步跑在聚合线程上时，过载时一次推理卡住整个 flush tick 数秒——
        断句/投递/恢复全被拖住（16:2x 断句 21.5s）。tick 只做微秒级判定，
        转写完成后 worker 直调 on_sentence（跨线程回调与豆包链同构，下游
        零改动）。返回 worker 线程供测试 join（生产无等待）；无触发返回 None。
        """
        stream = getattr(self, "_local_asr_stream", None)
        if stream is None or self._enroll_left > 0:
            return None
        if self._local_finalize_inflight:
            return None          # 上一轮转写在跑：不叠（finalize_turn 已清缓冲）
        if not stream.has_turn_audio():
            return None
        silence = (
            time.time() - self._last_gate_open_at
            if self._last_gate_open_at > 0
            else None
        )
        if silence is None or silence < 0.9:
            return None

        def _finalize_work() -> None:
            try:
                try:
                    text, bg_ms, ed_ms = stream.finalize_turn()
                except Exception:
                    logger.warning("local-asr finalize failed", exc_info=True)
                    return
                finally:
                    self._local_finalize_inflight = False
                if not text:
                    return
                logger.info("[local-asr] finalized %dms -> %r", ed_ms - bg_ms, text[:40])
                self._last_asr_activity_at = time.time()
                self._utterance_open = True   # 有内容成句 → 话轮开（与豆包 partial 同语义）
                self._on_sentence(text, bg_ms, ed_ms)
            except Exception:
                logger.warning("local-asr finalize callback failed", exc_info=True)

        worker = threading.Thread(target=_finalize_work, daemon=True,
                                  name="local-asr-finalize")
        self._local_finalize_inflight = True
        worker.start()
        return worker

    def _flush_loop(self) -> None:
        """聚合线程：说话停顿超过 hold 窗口 → 把累积句合成一条注入。"""
        while True:
            time.sleep(0.1)
            try:
                self._flush_tick()
            except Exception:
                # warning 落盘（2026-11-05 终断 36s 事故：吞 debug 导致
                # flush 循环持续异常但零痕迹，STUCK 只能证明 pending 滞留）
                logger.warning("utterance flush tick failed", exc_info=True)

    def _flush_tick(self) -> None:
        """单次聚合节拍（_flush_loop 每 0.1s 调一次；测试可直驱验证接线）。

        自动静默检查挂在这里（2026-11-10 接线修复，zhp"自动待机没生效"
        根因）：原实现只在 _silent_collect（用户说话投递时）顺带查——用户
        不开口就永不检查，自动进入形同虚设。用户闲置才是它要兜的场景。"""
        self._maybe_auto_silent()
        _now = time.time()
        if _now - getattr(self, "_tick_hb_at", 0.0) >= 30.0:   # 心跳（2026-11-11 zhp"自动静默没触发"排障）：30s 一条，证明循环活着+守卫看的基准
            self._tick_hb_at = _now
            self._asr_budget_tick()   # 日预算记账同拍（按发上云端的音频时长记，见该函数）
            self._rest_downgrade_tick()   # 聆听自动降待机检查同拍（闲置档，2026-12-11）
            logger.info(
                "flush tick alive: silent=%s since_speech=%.0fs epoch_age=%.0fs dialogue_voice=%.0fs "
                "member_voice=%.0fs",
                self._in_silent(), _now - self._last_agent_spoke_at,
                _now - self._voice_epoch_at,
                _now - self._last_dialogue_voice_at,
                # 距上一次「认出是注册成员在说」多久；-1 = 这个会话还没认出过
                (_now - _member) if (_member := getattr(self, "_member_spoke_at", 0.0)) else -1.0)
        if self._timing_emit_at and time.time() >= self._timing_emit_at:
            # 收表兜底：首块推达 1.5s 内没等到"实际起播"回报也出分解
            self._push_turn_timing()
        self._maybe_fire_recovery()
        self._maybe_local_finalize()
        self._flush_pending(force=False)

    def discard_inflight_for_mute(self) -> dict:
        """静音收口（2026-12-14 zhp 拍板：静音时在途半句直接丢弃）。

        页面点静音 → 壳采集闸停上行（源头闸），但已上行的在途音频会被云端
        按自己的断句节奏晚到滴漏（12-14 实证 1.2s/6s/18s 三条碎片走抢占
        道）。这里对转写账本打「静音丢弃水位」（arm_mute_discard）：在途
        半句立即清掉不投，窗口内晚到的静音前区间定稿/碎片也丢，静音后的
        新话不受影响。「ASR 停吐」强制收尾兜底保留不动——信号丢失（如
        ASR_MUTE_DISCARD=off）时退化回现状投出，宁可漏丢不可错丢。
        返回事实骨架，文案组装归调用方（session_control 单一来源纪律）。
        """
        if os.environ.get("ASR_MUTE_DISCARD", "on").strip().lower() \
                in ("off", "0", "false"):
            logger.info("web-voice MUTE-DISCARD skipped: ASR_MUTE_DISCARD=off")
            return {"ok": True, "skipped": True}
        try:
            window_s = float(os.environ.get("ASR_MUTE_DISCARD_WINDOW_S") or 20.0)
        except ValueError:
            window_s = 20.0
        cleared = self._buf.arm_mute_discard(window_s=window_s)
        stats = self._buf.stats()
        logger.info(
            "web-voice MUTE-DISCARD armed: cleared=%d window=%.0fs "
            "pending=%d live=%s book=%d",
            cleared, window_s, stats.get("pending", 0),
            stats.get("live"), stats.get("book", 0))
        return {"ok": True, "cleared": cleared, "window_s": window_s}

    @staticmethod
    def _fmt_s(v: float | None) -> str:
        return f"{v:.2f}" if v is not None else "N/A"

    def _stop_stale_playback_on_deliver(self) -> None:
        """投出即停（2026-12-23 zhp「我说了新的一句话之后，之前投递的内容都不该再播」）。

        此前停播只挂在「打断门判决」和「发言权让位」两处——它们要靠云端吐字对账
        （实测他开口到她真被停：中位 3.0s、最长 24s，53 次里 16 次超过 5 秒）。
        投出这一步本身从不停播，所以「一段话投出去了，她那边还在放更早的东西」
        在这两条路都没判到时就漏掉了。

        这条规则不依赖云端：**我们投出一句话的那一刻，比它更早的播报一律作废。**
        stop_playback 一次做完三件事：清页面队列（正在播的立刻停）、设清空水位
        （还在合成/排队的旧段在收货点丢弃）、清回声标记。作废水位同时抬到此刻，
        之后才 armed 的新回复照常播（它们的 reply_ts 晚于水位）。

        只在这一句真要投出去时调（回声闸/重复哨兵都过了之后），免得空转。
        """
        try:
            from infrastructure.perception.voice_output import (
                arm_cut_signal, stop_playback,
            )

            stop_playback(instance_id=self.instance_id)
            arm_cut_signal(self.instance_id, ttl_s=voice_settings.INTERRUPT_CUT_TTL_S)
            self._void_reply_ts = max(self._void_reply_ts, time.time())
            logger.info("web-voice deliver-stop: older playback revoked "
                        "(void=%.2f)", self._void_reply_ts)
        except Exception:
            logger.warning("web-voice deliver-stop failed", exc_info=True)

    def _no_harm(self, what: str, fn, *args):
        """旁枝不许伤投递（2026-12-23）：取证读数、记行、记后台结论，自己出了错只落一条
        debug——不挡出队、不丢话。记读数那步夹在「出队」和「投出」中间，往外抛
        这句就没了；出队前那步往外抛，队里的话永远投不出去。"""
        try:
            return fn(*args)
        except Exception:
            logger.debug("web-voice aside skipped: %s", what, exc_info=True)
            return None

    def _log_flush_clocks(self, clocks: dict | None, decided_at: float, waited: float | None,
                          had_def: bool = True) -> None:
        """投出取证（2026-12-23 zhp「到底是哪个判断的问题」）：utterance final 那行
        只写「最后是哪道判断放的行」，不写其余几道当时读了多少——慢在哪个判断
        上说不清。这里把判据的全部输入记成一行（只有数字，不带正文）：
        五口钟 + 草稿/定稿各多久没来 + 这句等了多久 + 闸放行到出队花了多久
        + 云端认的句子结束点对照（量 VAD 尾巴有多大）。读数没取到（取证自己出错）就不记。
        had_def：这一段话里有没有定稿——纯草稿投出时「定稿静默」和云端对照记 N/A
        （会话上的定稿时刻是上一句的，借用会把草稿投出读成「等了九秒」）。"""
        if not clocks:
            return
        now = time.time()
        vad_at = self._last_vad_speech_at if (self._vad.available and self._last_vad_speech_at > 0) else 0.0
        cloud_end = getattr(self, "_cloud_end_wall", 0.0) if had_def else 0.0
        logger.info(
            "web-voice flush clocks: at=%.3f vad静默=%s 声学门静默=%s 停嘴静默=%s 字没变=%s 云没动静=%s "
            "草稿没新字=%s 定稿静默=%s 待投=%s 闸放行→出队=%.0fms 云末距到达=%s 云末→人声末=%s",
            clocks["at"], self._fmt_s(clocks["vad"]), self._fmt_s(clocks["gate"]),
            self._fmt_s(clocks["idle"]), self._fmt_s(clocks.get("text")), self._fmt_s(clocks["asr"]),
            self._fmt_s(now - self._last_partial_new_at if getattr(self, "_last_partial_new_at", 0.0) > 0 else None),
            self._fmt_s(now - self._last_definite_at
                        if had_def and getattr(self, "_last_definite_at", 0.0) > 0 else None),
            self._fmt_s(waited),
            (now - decided_at) * 1000,
            self._fmt_s(getattr(self, "_cloud_end_gap", None) if had_def else None),
            self._fmt_s(vad_at - cloud_end if (vad_at > 0 and cloud_end > 0) else None),
        )

    def _trace_waiting(self) -> None:
        """等的时候取证（2026-12-23）：人可能已经停了却还没放行 → 每 0.5s 记一行
        五口钟读数，哪口钟没到一眼可见。只在两种真等的情形下记：声学上人已停
        （可用的声学钟都静 ≥0.6s，等的是字）、或字已停 ≥1s（等的是声学）。
        正常说话中不记。"""
        buf = self._buf
        now = time.time()
        if not buf.pending_content() or now - getattr(self, "_wait_trace_at", 0.0) < 0.5:
            return
        c = deliver.clocks(self)
        mouth_quiet = deliver.person_quiet(self, 0.6)
        text_idle = c["text"] if c["text"] is not None else c["asr"]
        text_stopped = text_idle is not None and text_idle >= 1.0
        if not (mouth_quiet or text_stopped):
            return
        self._wait_trace_at = now
        why = "人已停·等字" if mouth_quiet else "字已停·等声学"
        logger.info(
            "web-voice wait clocks: at=%.3f %s vad静默=%s 声学门静默=%s 停嘴静默=%s 字没变=%s 云没动静=%s 待投=%s",
            c["at"], why, self._fmt_s(c["vad"]), self._fmt_s(c["gate"]),
            self._fmt_s(c["idle"]), self._fmt_s(c.get("text")), self._fmt_s(c["asr"]),
            self._fmt_s(now - buf.first_pending_at if buf.first_pending_at > 0 else None),
        )

    def _flush_pending(self, *, force: bool) -> None:
        """转写队列消费（2026-11-06 zhp 终版模型；2026-12-01 判据收口）：

        投递判定的唯一决策点在 voice/gates/deliver.decide（不要分开写——zhp），
        本函数只消费结论：过闸后全部出队、清空队列、一次性投递。稳定
        转写滞后于发音，双闸与门自然吸收滞后；此模型下不可能重复投递。
        触发分支随 utterance final 日志带出，可取证。
        """
        buf = self._buf
        self._log_stuck_if_any()
        self._no_harm("bg tag", self._adopt_bg_tag)     # 定稿路后台判完的声纹先记上：这段话有结论了，投出时不必再等
        ok, reason = deliver.decide(self, force=force)
        if not ok:
            self._no_harm("wait", self._trace_waiting)
            return
        self._flush_fire_reason = reason
        _clocks = self._no_harm("clocks", deliver.clocks, self)   # 刚放行这一刻五口钟的读数（取证，见下面的 flush clocks 行）
        _decided_at = time.time()
        _waited = _decided_at - buf.first_pending_at if buf.first_pending_at > 0 else None   # 出队会清零，先取
        _had_def = getattr(self, "_utter_def_at", 0.0) > 0     # 这段话里有没有定稿（出队后清零，先取）
        _flush_speaker = self._pending_speaker  # 组装出队文本前捕获（下面清空）
        _flush_label = self._pending_speaker_label or _unknown_speaker()
        _flush_tag = dict(getattr(self, "_pending_speaker_tag", None) or {})  # 声纹标注随行（分道判主人用，槽下面清空）
        # 草稿路补声纹标注（2026-12-23）：定稿后到、草稿先投的句子在定稿处没判过
        # 「是谁」→ 投出前补上（先取停嘴时后台算好的同一句结果，没有就现算）。
        if not _flush_tag.get("who"):
            _flush_label, _flush_tag = self._tag_pending_for_flush(_flush_label)
        # 取证（2026-11-07 标签断点）：flush 投递三点对账之三
        logger.info("web-voice flush as %r (id=%r)", _flush_label, _flush_speaker)
        # 信号成立：从队首按 FIFO 全部出队（zhp：投递所有消息，清空队列）。
        # 两出口模型下 flush 只做"投出去"这一动作（drain），不漏不重不乱序
        # 由队列记账保证：投讫条目入滚动账，迟到 definite 对它精确对账。
        text = buf.consume(force=True)
        self._core_event("other_done")   # 判定门核心（B3）：对方的话出队，发言权归还
        self._tag_utter_gen = getattr(self, "_tag_utter_gen", 0) + 1   # 换了一段话：还没回来的后台声纹结论作废，不许飘到下一段话上
        self._live_tag_utt_start = 0.0        # 说话中持续判：这一段结束，下一段重新开口再起
        self._live_tag_tries = 0
        self._live_tag_result = None          # 上一段的结论不许飘到下一段
        self._utter_def_at = 0.0
        self._tag_def_result = {}
        self._pending_speaker = None
        self._pending_speaker_label = _unknown_speaker()
        self._pending_speaker_tag = {}
        if not text:
            return
        self._last_flush_at = time.time()
        # 回声闸在加说话人前缀之前跑（2026-11-11 实锤）：前缀稀释覆盖率——
        # 「地点」0.50 →「未知说话人：地点」0.12，同一碎片二次钻闸注入成假
        # 事件。闸内增量指纹/熔断基准也因此统一在裸文本域。
        # （floor 模式不跑：回声的增量字幕在入口就没进队列，出队的不会有回声）
        if not self.floor_active and self._echo_gate_blocks(text):
            logger.info("web-voice echo gate FLUSH dropped: %s", text[:40])
            return
        # 关键词哨兵并发防线（2026-11-11 22:49 同句双气泡实证）：本句刚被
        # 静默唤醒汇总投递过 → 常规 flush 跳过（对称于 _silent_flush 的
        # trigger-already-flushed 检查，两个线程谁先到谁投递）
        _t_n = silent.norm_text(text)
        _st_n, _st_t = getattr(self, "_last_silent_trigger", ("", 0.0))
        if _t_n and _t_n == _st_n and time.time() - _st_t < 3.0:
            logger.info(
                "web-voice flush skip (already delivered by silent wake): %s", text[:40]
            )
            self._last_flush_emit_norm = (_t_n, time.time())
            return
        self._last_flush_emit_norm = (_t_n, time.time())
        # 投出即停（2026-12-23 zhp）：这一句真要出去了 → 比它更早的播报一律作废。
        self._no_harm("deliver-stop", self._stop_stale_playback_on_deliver)
        # 说话人标注 utterance 级一次（句级干净，队列差分无前缀干扰）
        text = f"{_flush_label}：{text}"
        self._vad_speech_started_at = 0.0  # 本轮封口，下一轮人声重新计时
        self._utterance_open = False
        # 投递延迟三点打点（2026-11-06 zhp"卡一下"量化）：停嘴(VAD)→出队=用户
        # 体感的提交延迟；definite→出队=闸补等（差值即豆包侧判定时长）。
        _now = time.time()
        _since_mouth = (
            f"{_now - self._last_vad_speech_at:.2f}s"
            if (self._vad.available and self._last_vad_speech_at > 0) else "N/A"
        )
        _since_def = (
            f"{_now - self._last_definite_at:.2f}s"
            if _had_def and getattr(self, "_last_definite_at", 0) > 0
            else "N/A"                 # 纯草稿投出：这一段话还没有定稿，不借用上一句的时刻
        )
        logger.info(
            "web-voice utterance final (停嘴→出队 %s ｜ definite→出队 %s ｜ %s): %s",
            _since_mouth, _since_def,
            getattr(self, "_flush_fire_reason", "?"), text,
        )
        self._no_harm("flush clocks", self._log_flush_clocks, _clocks, _decided_at, _waited, _had_def)
        # ── 链路计时锚点②：事件写入（出队→emit→DB）──
        t_timing = self._turn_timing
        if t_timing is not None:
            t_timing["flush"] = time.time()
        # ── 回声闸补位已前移到加说话人前缀之前（2026-11-11 去稀释）──
        self._transcript_lines.append(text)
        self._utterance_seq += 1
        self._utterance_log.append((self._utterance_seq, text))
        if len(self._utterance_log) > 50:
            self._utterance_log = self._utterance_log[-50:]
        self.debug_log("flush", text=text[:40])
        # 打断后的注入：新回复天然越过清空水位（入队晚于水位）自动恢复出声
        self._user_interrupted = False
        self._low_coverage_streak = 0
        # 抢话抑制收口（2026-11-09 zhp 需求2）：提交时刻起正常播放；被扣段
        # 文本随本条提交带出。作废水位不在此刷新——打断唤醒的新回复 armed
        # 于提交前，按提交刷新会把它误当旧尾巴整条拦掉（用本轮开口时刻，
        # 见 _void_reply_ts 写点）
        _intr_text = self.drain_interrupted_tts()
        if _intr_text:
            logger.info("web-voice interrupted agent text attached (%d chars): %r",
                        len(_intr_text), _intr_text[:40])
        _cut_pos = self.drain_playback_stopped_at()
        if _cut_pos:
            logger.info("web-voice playback stopped-at attached seq=%d %r",
                        _cut_pos[0], _cut_pos[1][:30])
        # 静默期材料暂存（2026-11-09 zhp"打断的信息没见到"根修）：静默期里
        # 事件会被 _silent_collect 拦截收进待机摘要——材料若在此消费即白丢
        # （20:09:07 实锤：attached 后被静默吞，agent 永远没收到）。暂存到
        # 唤醒触发（_silent_flush）时随汇总事件带出；非静默照常直带。
        if self._in_silent() and (_intr_text or _cut_pos):
            prev = getattr(self, "_silent_intr_pending", None) or ("", None, 0.0)
            self._silent_intr_pending = (
                (prev[0] or "") + _intr_text,
                _cut_pos or prev[1],
                time.time(),
            )
            logger.info("web-voice 打断材料暂存（静默期），待唤醒随汇总事件带出")
            _intr_text, _cut_pos = "", None
        if not self._in_silent():
            self._last_dialogue_voice_at = time.time()   # 对话提交=活动（自动静默基准）
        # 回声自食闸（2026-12-08 zhp 回声问题优先；12-09 拍板 enforce 放上去）：
        # definite 与刚播文本高度吻合=自己的 TTS 被 ASR 转回来了（23:18 实锤）。
        # 档位 echo_gate_mode()：enforce 拦截不投递 / shadow 只记日志 / off 放行。
        # 真插话文本不同，永远放行。
        try:
            from infrastructure.perception.voice_output import (
                echo_gate_mode, echo_gate_shadow_verdict,
            )
            _echo_v = echo_gate_shadow_verdict(text)
            if _echo_v:
                if echo_gate_mode() == "enforce":
                    logger.info("echo gate[enforce] dropped: %s", _echo_v)
                    return
                logger.info("echo gate[shadow]: %s", _echo_v)
        except Exception:
            pass
        self._emit_to_instance(text, in_progress=False,
                               speaker_label=_flush_label,
                               speaker_is_user=_flush_speaker not in ("", None),
                               speaker_tag=_flush_tag,
                               interrupted_agent_text=_intr_text or None,
                               playback_stopped_at=_cut_pos)
        # emit 返回 = 事件已落库（锚点②完成）
        self._last_emit_at = time.time()
        # 区间账本（原则1）：交付即消费——水位推进到已投递内容自身的区间
        # 末位（在途 definite 的 pending_ed），投出即转正清零。12-10 漏话
        # 根修：旧实现推到 heard（听位）——「投递上一句时下一句已在说」的
        # 连续对话把下一句区间标死成已消费，definite 到达即连环判旧丢弃。
        self._settle_ledger()
        if self._turn_timing is not None and "flush" in self._turn_timing:
            self._turn_timing["event"] = time.time()
        # 投出后收音明细即刷新（2026-12-28）：待注入面板随消费清空、hold 随之
        # 消失——「说完了怎么还挂着」不再靠下一次喂字才修正。
        self._push_draft_state()

    def _log_stuck_if_any(self) -> None:
        """滞留取证（2026-11-01 zhp"说完了还挂灰字，偶发"）：队列有内容但
        >3s 未出队 → WARNING 打全部判定输入（3s 限频）。偶发问题先抓现场，
        复现一次日志即自动定位是哪条判据卡住。"""
        buf = self._buf
        now = time.time()
        if (
            not buf.pending_content()
            or buf.first_pending_at <= 0
            or now - buf.first_pending_at < 3.0
            or (self._last_emit_at > 0 and now - self._last_emit_at < 3.0)
        ):
            return
        # 人停了才算滞留（2026-12-23 zhp「都改」）：说话中在等是正常的——长句说到
        # 一半就响过（当天 13:02:24 实弹，他还在说），还会开 0.5s 禁手窗，赶在句尾
        # 就把投出往后推。人静满 1s 才算「说完了还挂着」；说话中既不告警也不开窗。
        if not deliver.person_quiet(self, 1.0):
            return
        if now - self._stuck_warned_at < 3.0:
            return
        self._stuck_warned_at = now
        # 区间账本：滞留=转写在途异常，恢复禁手开窗——半句兜底让路给
        # 正规补转写（14:05 :56 兜底交坏半句实锤）。同回合只禁一次：
        # 连续 STUCK 每 3s 续窗会把长独白的不成句内容永久禁言（19:15
        # 丢字实锤），回合由 definite 到/带锚重开划断。
        if not self._stuck_ban_used:
            self._stuck_ban_used = True
            self._open_retranscribe_window()
        silence = (
            now - self._last_vad_speech_at
            if (self._vad.available and self._last_vad_speech_at > 0)
            else None
        )
        _st = buf.stats()
        logger.warning(
            "web-voice STUCK %.1fs: pending=%r tail=%r book=%d conf=%d age=%.1f "
            "silence=%s window=%.2f last_speech=%.1fs_ago hold=%.1f "
            "partial_new=%.1fs_ago vad=%s tts_suspect=%s "
            "gate_silence=%.1f gate_open=%.1f",
            now - buf.first_pending_at,
            buf.pending_content(),
            buf.pending_preview()[-60:],
            _st["book"], _st["confirmed"],
            now - buf.first_pending_at if buf.first_pending_at else 0,
            f"{silence:.2f}" if silence is not None else "N/A",
            voice_settings.DELIVERY_PAUSE_S,
            now - self._last_speech_at if self._last_speech_at else -1,
            self.sentence_hold_s,
            now - self._last_partial_new_at if self._last_partial_new_at else -1,
            self._vad.available,
            self._tts_echo_suspect(),
            (now - self._last_gate_open_at) if self._last_gate_open_at > 0 else -1,
            self._gate_open,
        )

    def _on_stream_error(self, message: str) -> None:
        # 空音频错误（45000002）：静默待机/无人说话时豆包持续流的正常现象，不打扰用户
        if "45000002" in message or "No audio was received" in message:
            logger.debug("web-voice asr empty-audio (suppressed): %s", message[:80])
            return
        # 引擎自己留一份：此前只推给页面，正式日志里只有页面回传的副本——页面不在
        # 就查无此事（2026-12-06 23:16 云端 55000000 内部错误，判案时才发现）
        logger.warning("voice-asr error: %s", message[:300])
        _report_alert("asr_broken", f"语音识别异常：{message[:200]}",
                      getattr(self, "instance_id", "") or "")
        self._push({"type": "asr_error", "message": message})

    # ── 内部 ────────────────────────────────────────────────────────────────

    def _push(self, msg: dict[str, Any]) -> None:
        try:
            self._push_client(msg)
        except Exception:
            logger.debug("push_client failed (client gone?)", exc_info=True)

    def _current_mode_note(self) -> str:
        """当前模式提示文案（纯投递：一次性去重语义在注入层会话域账本统一
        收口——heartbeat._resolve_event_prompt，2026-12-02 zhp 源头化拍板）。"""
        if self._mode_note_override.strip():
            return self._mode_note_override
        note = self.MODE_NOTE_AMBIENT if self.ambient else self.MODE_NOTE_DIALOG
        # 回应动词点名 + 通道实值（2026-12-03 事故根修：旁听道提示不点名工具，
        # send_message 改名/参数统一后模型纯文本应答——纯文本不合成=静默；
        # 通道给实值，消除"提示没给窗口值不敢调工具"的犹豫）
        ch = (self.channel_id or "").strip()
        return note

    # ── 静默期（2026-11-02 zhp 设计：ASR/队列/截断照常，事件出口熔断，
    #    关键词哨兵汇总触发；模型主动进入 or 模型没说话自动进入——阈值
    #    2026-11-10 zhp 拍板 10min→60s；2026-11-29 zhp 调为 180s）──
    # 2026-12-11 zhp 四模式：「静默期」= 两个闲置档（聆听/待机）的共名，
    # 对话是临时态——闲置 SILENT_AUTO_S 后回选定的闲置档，任意档喊唤醒词
    # 都进对话。模式层只管「什么情况下投递事件」；投出去走快道还是慢道归
    # 分道（voice_lane），两层不耦合。

    def _in_standby(self) -> bool:
        """待机档（闲置档之一）：静默期 + persist。聆听档=静默期且非 persist。"""
        return self._in_silent() and bool(self._silent_persist)

    def _in_silent(self) -> bool:
        if self._silent_until == float("inf"):
            return True
        if time.time() < self._silent_until:
            return True
        if self._silent_until > 0:
            # 有限时长静默的自然过期（2026-11-05 排查辅助：过期无痕曾让
            # "duration 设短已过期"类问题只能靠猜）
            logger.info("web-voice silent period expired naturally (set until %.0f)",
                        self._silent_until)
            self._silent_until = 0.0
            self._push({"type": "silent_exit", "trigger": "expired"})
        return False

    def _dialog_warm(self) -> bool:
        """对话惯性事实（voice_lane 判定输入，2026-12-03 语音 lane）：快速
        通道最近活动在余温窗 voice_settings.DIALOG_WARM_S 内。

        锚=max(模型出声锚 ``_last_agent_spoke_at``——TTS 播放中/刚播完恒在
        窗内, 最近快速道投递 ``_last_fast_lane_at``——我方还在处理上一句时
        紧跟着的补充句也保住快道)。静默期恒冷（只听不应答，唤醒词哨兵另有
        出口）。这是「事实」不是策略：判据（keyword/llm/kws）在 voice_lane。
        """
        if self._in_silent():
            return False
        return silent.dialog_warm(
            now=time.time(),
            last_agent_spoke_at=getattr(self, "_last_agent_spoke_at", 0.0),
            last_fast_lane_at=getattr(self, "_last_fast_lane_at", 0.0),
            warm_s=voice_settings.DIALOG_WARM_S,
        )

    def _maybe_auto_silent(self) -> None:
        """模型超阈值没说话 → 自动进入静默期（挂机收音的零打扰态）。

        计时基准=max(_last_agent_spoke_at, _voice_epoch_at, _dialogue_entered_at)
        ——模型开口锚 + 零活动纪元兜底 + 本轮对话起点。看门狗只回答一个问题：
        「当前这轮对话里，模型是不是已超阈值没出声」。

        与「怎么变为对话」解耦（2026-11-14 zhp 模块化纠偏）：_dialogue_entered_at
        由状态机在唯一转移点 end_silent_period 刷新（开局=纪元），看门狗只
        消费"本轮对话何时开始"——唤醒词/模型开口/手动哪条路进的对都天然
        获得新的开口窗（阈值 voice_settings.SILENT_AUTO_S）（11-11"唤醒即被拉回静默"由此根治），唤醒侧
        代码不需要知道计时器存在。

        （2026-11-14 zhp 澄清触发条件：就是"模型 60s 未说话"，本人说话
        不续窗——原"对话活动锚"退役。实案：媒体解说声过声纹门被当人说话，
        对话锚被连续刷新令静默永不触发。）
        （2026-12-24 zhp「之前是因为识别不出我还是背景音，所以才这样了。但如果
        能识别出来的人，等于已注册声纹人，那就没问题了」）：说话人标注在管
        「是谁」时，认出是注册成员说的那句话也续窗（_adopt_tag 记的
        _member_spoke_at 进基准）。只认判出来的认领，不认沿用上一句的；认成
        别人 / 判不了 / 声纹没开，照 11-14 的规矩不续窗。
        （2026-11-11 zhp 实锤"之前他没进入"）：原守卫"模型从未说话则不计时"
        让模型没落过账的会话永不自动静默（典型=零凭据黑洞：LLM 调用失败
        静默无回复），改为纪元兜底=开麦后阈值内必有人开口，否则即静默；
        阈值 voice_settings.SILENT_AUTO_S（2026-11-10 zhp 拍板 60s；2026-11-29 zhp 调为 180s）。
        由 _flush_tick 周期驱动 + _silent_collect 兜底双路检查。
        回哪一档（2026-12-11 zhp）：选定的闲置档（_rest_persist，缺省待机；
        此前一律回聆听档）。自动回档不是「选」——不改记住的那一档。"""
        if self._in_silent():
            return
        # 声纹开没开读不出来 = 当没开（判据回到 11-14）；看门狗排在节拍头上的第一句，
        # 往外抛会把这一拍后面的投递一起带掉
        _tag_on = bool(self._no_harm("member window", self._speaker_tag_on))
        if not silent.auto_silence_due(
            now=time.time(),
            last_agent_spoke_at=self._last_agent_spoke_at,
            voice_epoch_at=self._voice_epoch_at,
            dialogue_entered_at=getattr(self, "_dialogue_entered_at", 0.0),
            threshold_s=voice_settings.SILENT_AUTO_S,
            member_spoke_at=getattr(self, "_member_spoke_at", 0.0) if _tag_on else None,
        ):
            return
        self.enter_silent_period(
            minutes=0,  # 无限期，直到唤醒词/工具结束
            keywords=None,
            reason=(f"自动静默：模型 {int(voice_settings.SILENT_AUTO_S)}s 未说话"
                    + ("、期间没听到注册成员" if _tag_on else "")),
            persist=self._rest_persist_now(),
        )

    # ── 闲置档：聆听 / 待机（2026-12-11 zhp 四模式）────────────────────────

    def _rest_mode_path(self):
        """选定闲置档的落盘位置（实例数据目录 voice_rest.json，仿 asr_budget.json）。"""
        from infrastructure.config import get_instance_data_dir

        return get_instance_data_dir(self.instance_id) / "voice_rest.json"

    def _rest_persist_now(self) -> bool:
        """选定的闲置档（True=待机 / False=聆听）。首次用到时读盘，缺省待机。"""
        if self._rest_persist is None:
            self._rest_persist = rest_mode.load(self._rest_mode_path())
        return self._rest_persist

    def _select_rest(self, persist: bool) -> None:
        """人选/模型选闲置档：记住并落盘（待机→聆听只能走这里；聆听→待机
        另有自动降档 _rest_downgrade_tick）。重新选聆听=降档计时从这一刻起。"""
        persist = bool(persist)
        if persist == self._rest_persist_now():
            return
        self._rest_persist = persist
        self._rest_selected_at = time.time()
        rest_mode.save(self._rest_mode_path(), persist)
        logger.info("web-voice rest mode selected: %s", "待机" if persist else "聆听")

    def _note_utterance(self) -> None:
        """记一句转写（聆听自动降待机的计数材料；只留最近一个窗口）。"""
        now = time.time()
        if self._utt_times is None:
            self._utt_times = deque()
        self._utt_times.append(now)
        cut = now - voice_settings.LISTEN_DOWNGRADE_WINDOW_S
        while self._utt_times and self._utt_times[0] < cut:
            self._utt_times.popleft()

    def _rest_downgrade_tick(self) -> None:
        """聆听自动降待机（zhp 12-11：一小时之内对话信息只有 20 以内）。

        计时起点=聆听被选定的时刻；选定状态跨会话记住，但句子数只有本会
        话看得见——所以窗口至少要覆盖本会话的整个观测期（纪元），重启不
        算「重新选过」。正在聆听时就地切待机，页面上给提示。"""
        if self._rest_persist_now():
            return
        n = rest_mode.listen_downgrade_due(
            now=time.time(),
            selected_at=max(self._rest_selected_at, getattr(self, "_voice_epoch_at", 0.0)),
            utt_times=self._utt_times or (),
            window_s=voice_settings.LISTEN_DOWNGRADE_WINDOW_S,
            max_utts=voice_settings.LISTEN_DOWNGRADE_MAX_UTTS)
        if n is None:
            return
        logger.info("web-voice listen downgraded to standby: 窗口内只有 %d 句", n)
        self._select_rest(True)
        if self._in_silent() and not self._silent_persist:
            self.enter_silent_period(
                minutes=0, keywords=None, persist=True,
                reason=f"聆听自动降待机：近一小时只有 {n} 句话", downgraded=True)

    # ── 未回复连击（2026-12-26 zhp：连续 N 条没回 → 提醒她自判降档）──────────
    # 判据与到线判定在 voice/unanswered（纯逻辑）；这里只接线，三个点：
    #   投递口 _emit_to_instance 记一条 / 出站回流 note_outbound_message 归零 /
    #   enter_silent_period 归零。提醒走标准事件（voice_unanswered），不另开通道。

    def _unanswered_reminder_n(self) -> int:
        """提醒线 N：实例 app.yaml perception.unanswered_reminder_n → env
        DL_VOICE_UNANSWERED_REMINDER_N → settings 缺省。读不出来、写错了都落
        缺省；0=关。"""
        default = int(voice_settings.UNANSWERED_REMINDER_N)
        raw = os.environ.get("DL_VOICE_UNANSWERED_REMINDER_N")
        if raw is not None and raw.strip():
            try:
                default = max(0, int(raw))
            except ValueError:
                pass
        try:
            from infrastructure.perception.voice_router import (
                read_instance_perception_config,
            )

            return unanswered.reminder_n(
                read_instance_perception_config(self.instance_id).get("perception"),
                default)
        except Exception:
            return default

    def _note_voice_delivered(self, lane: str | None = None) -> None:
        """一条语音事件送达了实例 → 未回复连击 +1，到线发提醒事件。

        挂在投递口（_emit_to_instance）事件落库之后：数的是「真进了实例队列」
        的语音事件——被订阅闸拦下、落账失败的不算。静默期汇总（唤醒词叫醒那
        一投）同样记一条：投出即已回对话档，从它起数。绝不抛：提醒是附加
        动作，不许反过来拖累语音投递。

        客户语音会话（customer_id 非空，外部业务语音）不在此列：对面是冲本端
        来的客户，没有「这几句可能不是说我」这回事，也谈不上降档——提醒在那
        里是错的引导。按会话类型划界，不读人格。"""
        st = self._unanswered
        if st is None or getattr(self, "customer_id", ""):
            return
        try:
            n = self._unanswered_reminder_n()
            with self._unanswered_lock:
                st.note_delivered(time.time())
                # 到线判定连带排好下一次（指数退避，封顶在 settings）
                if not st.take_due(n, voice_settings.UNANSWERED_REMINDER_MAX_GAP_UTTS):
                    return
                count, first_at = st.count, st.first_at
                from infrastructure.perception.voice_router import (
                    emit_unanswered_reminder,
                )

                # 同一连击在途的提醒至多一条：上一条还没被看走就被这条取代
                # （她忙了很久，5/15/35 堆成三句不如一句「已 35 条」）。发射
                # 放在锁里——归零要靠 reminder_event_id 找回在途那条，中间不
                # 许有「已发出、还没记账」的空档。
                superseded = st.reminder_event_id
                new_id = emit_unanswered_reminder(self.instance_id, unanswered=count,
                                                  first_at=first_at, lane=lane)
                if new_id:
                    st.reminder_event_id = int(new_id)   # 发射失败：接着盯原来那条
                to_withdraw = superseded if new_id and superseded != new_id else 0
            if to_withdraw:
                self._withdraw_reminder(to_withdraw, "被新的提醒取代")
        except Exception:
            logger.warning("web-voice unanswered reminder seam failed",
                           exc_info=True)

    def note_outbound_message(self) -> None:
        """本端发出了一条消息（send_message 成功；hub.notify_agent_outbound
        转来，master/worker 两种摆法都走这里）→ 未回复连击归零。"""
        self._reset_unanswered("本端已发出消息")

    def _reset_unanswered(self, why: str) -> None:
        st = self._unanswered
        if st is None:
            return
        with self._unanswered_lock:
            was = st.count
            pending = st.reset()
        if pending:
            # 在途的提醒一起收回：它说的「一条都没回」从这一刻起不成立了，
            # 留着会自己再把她叫醒一次（刚回完话看到「5 条未回复」）
            self._withdraw_reminder(pending, why)
        if was:
            logger.info("web-voice unanswered streak reset (%s): was %d", why, was)

    def _withdraw_reminder(self, event_id: int, why: str) -> None:
        """收回一条在途的提醒事件（voice_router.withdraw_unanswered_reminder）。
        纯附加动作：收回失败只记一笔——最坏结果是模型多看到一条已经过时的
        提醒，不许反过来影响归零和语音投递。"""
        try:
            from infrastructure.perception.voice_router import (
                withdraw_unanswered_reminder,
            )

            withdraw_unanswered_reminder(self.instance_id, event_id, reason=why)
        except Exception:
            logger.debug("web-voice unanswered reminder withdraw failed",
                         exc_info=True)

    def _load_silent_wake_keywords(self) -> list[str]:
        """静默唤醒词（2026-11-10 zhp 二次裁决：与实例「唤醒词」合体，同一词表）。

        唤醒词唯一词表 = perception.wake_words（实例配置面板维护），已被
        _persona_names 第三源吸收进 _agent_names——静默哨兵直接沿用
        _agent_names，不再读独立字段 perception.silent_wake_keywords
        （概念已删）。模型不得自定义（set_silent_period 不再收 keywords）。
        「注册」化石已清（2026-11-11 zhp"这个注册很难理解是啥"）：它原是
        声纹注册的口令触发，11-06 口令流程废除（改系统设置入口）后这个词
        只剩"莫名多一个唤醒词"的噪音。"""
        return list(self._agent_names)

    def enter_silent_period(self, *, minutes: float, keywords: list | None = None,
                            reason: str = "", persist: bool = False,
                            rest: bool | None = None,
                            downgraded: bool = False) -> None:
        """进入闲置档：persist=True 待机 / False 聆听（2026-12-11 zhp 四模式）。

        两档的共同点=含唤醒词的那句才投递、投出即进对话。区别在「平时谁在
        听」：待机=本地只做关键词检测，不转写不上云，命中才回看补喂云端
        （探测器不可用时退回「云流+句级哨兵」，不聋）；聆听=云端转写照常
        记录，没喊名字的进背景账（get_silent_log 可查）。

        rest：人选/模型选闲置档时传（True 待机 / False 聆听）——记住它，之后
        每轮对话闲置都回这一档；自动回档（_maybe_auto_silent）不传，沿用已
        选定的。minutes>0=有限时长，到期自然退出。
        keywords 形参已废弃（2026-11-10 zhp：唤醒词归系统设置配置，模型不得
        自定义）——保留形参仅为旧调用方兼容，传入值一律忽略。"""
        # 进闲置档=这一轮对话收摊：未回复连击归零（回对话后从零数，2026-12-26）
        self._reset_unanswered("进入闲置档")
        self._silent_persist = bool(persist)
        if rest is not None:
            self._select_rest(rest)
        self._silent_until = (time.time() + minutes * 60) if minutes > 0 else float("inf")
        self._silent_buf = []
        _probe = getattr(self, "_standby_probe", None)
        if _probe is not None:
            _probe.rearm()   # 流式探针复位（上一轮状态全作废）
        self._handoff_cut_abs = None
        self._handoff_waiting = False
        self._closed_onset_ring_pos = None   # 待机期断流锚不做账（见门）
        self._kws_verify_at = 0.0            # 换档=核对作废（上一次命中的核对窗不跨档）
        self._kws_verify_rejected_at = 0.0   # 「刚被否决」也不跨档：换了档就不算连着喊
        if self._silent_persist:
            # 待机：关键词检测器复位、命中标记清零
            self._kws_woke = False
            self._kws_paused = False
            if self._kws is not None:
                self._kws.rearm()
        # 所有权移交（2026-12-11）：进待机=本地听，云流异步关掉（不阻塞事件
        # 循环）；探测器不在位（模型缺失）时待机退回云流+句级哨兵，流留着。
        if self._silent_persist and self._standby_detector_ready() \
                and self._stream is not None and not self._stream_creating:
            self._kick_idle_close()
        _kw = "、".join(self._silent_keywords) or "无"
        note = (f"🔕 待机开始（{reason or '模型设置'}；本地待机不上云，喊「{_kw}」才进对话）"
                if self._silent_persist else
                f"🔇 聆听开始（{reason or '模型设置'}；照常转写记录，喊「{_kw}」才进对话）")
        self._push({"type": "silent_enter", "note": note,
                    "keywords": self._silent_keywords, "persist": self._silent_persist,
                    "downgraded": bool(downgraded)})
        # persist 是两档的分界（待机 / 聆听）：判「当时在哪一档」全靠这一行
        # （2026-12-06 取证时翻了页面本地存储才查实）。行文不动——取证习惯
        # 与既有断言都认这个格式。
        logger.info("web-voice silent period enter: %s (persist=%s)",
                    reason or "by tool", self._silent_persist)

    def end_silent_period(self, *, trigger: str = "") -> None:
        """结束静默期并（若有收集）汇总成一个事件触发。"""
        if not self._in_silent():
            return
        self._silent_persist = False
        self._silent_until = 0.0
        self._kws_verify_at = 0.0   # 已经在对话了，核对窗不必再收口（云流留着照用）
        # 静默→对话的转移点：新对话轮开始。自动静默看门狗在此获得新的
        # 60s 开口窗（11-11"唤醒即被拉回"的根），唤醒词/模型开口/手动
        # 哪条路进的对都走这里——转移侧不需要知道计时器存在
        self._dialogue_entered_at = time.time()
        self._push({"type": "silent_exit", "trigger": trigger})
        logger.info("web-voice silent period end: %s", trigger or "by tool")

    def _agent_voice_began(self, playback: voice_core.PlayResult | None) -> None:
        """小满起播（壳上报）→ 闲置档（聆听/待机）里即切回对话态。

        zhp 2026-11-11：模型开口说话，对方大概率马上接话（回复或喊停），
        都得在对话模式才接得住——不必等人先开口。
        待机同规矩（zhp 2026-12-12：「他一说话别人就可能回，那不进对话模式
        进啥」）：起播即进对话，说完闲置后由 _maybe_auto_silent 回人选的闲置
        档。此前待机（persist）不退——11-11 首版留下的，结果是待机里小满说话
        的整段时间没有耳朵（本地检测器防自唤醒暂停、云端转写进档即关）。
        档位开关 voice_settings.AGENT_VOICE_ENTERS_DIALOG（缺省 shadow=旧行为
        +留痕）；待机被唤醒词叫醒仍走 _kws_on_hit。
        对自动静默锚的影响：_last_dialogue_voice_at 刷新为开口
        时刻，长队列的播放尾段由 _last_agent_spoke_at（未来播完点）兜住，
        不会播着播着中途入静默。

        「开口」= 这一下小满**新拿到**发言权。同一条发言里后面的段接着播
        ——发言权本来就在小满手里——不算：模型在回复中途调了静默工具，
        不能被自己这条回复的尾巴顶出静默（2026-12-07 01:08 实证：进静默
        3 秒后，下一句「你去看视频吧。」起播即退）。发言权模型没在接管
        （legacy / 核心出错）时无从判断，每次起播都算开口。
        """
        if not self._in_silent():
            return
        if self.floor_active and not (playback is not None and playback.handover is not None
                                      and playback.handover.changed):
            return
        if self._silent_persist:
            mode = self._agent_voice_dialog_mode()
            if mode != "on":
                if mode == "shadow":
                    logger.info("web-voice agent voice in standby [shadow]: 新规矩这里进对话")
                return
        self.end_silent_period(trigger="模型开口")
        self._last_dialogue_voice_at = time.time()
        self.debug_log("silent_exit_by_agent_voice")

    def _silent_collect(self, text: str, speaker_label: str) -> bool:
        """静默期收集一条转写（emit 出口拦截）。返回 True=已拦截。

        关键词哨兵在句级（_on_sentence 已查）——此处只收集；turn_done 空信号
        不收集（无内容）。
        """
        self._maybe_auto_silent()
        if not self._in_silent():
            return False
        if not text or text.startswith("（他说完了"):
            return True  # 空终断也不发
        # text 已带说话人前缀（_flush_pending 拼好才进 _emit_to_instance）——
        # 直接存，勿再拼 speaker_label（2026-11-05 zhp 截图实锤双重前缀
        # "未知说话人：未知说话人："）
        self._silent_buf.append((time.time(), text))
        self.debug_log("silent_collect", n=len(self._silent_buf), text=text[:30])
        self._push_draft_state()
        return True

    def _silent_flush(self, trigger_sentence: str,
                      trigger_label: str = "关键词命中") -> None:
        """关键词命中 → 收集汇总成一个事件触发，并进对话。

        两档同一出口（2026-12-11 zhp：任意档喊唤醒词都进对话；原「应完
        继续待机」退役，闲置后由 _maybe_auto_silent 回选定档）。聆听档的
        唤醒句与探测器不可用时待机档的回退路径都从这里出；待机（kws 档）
        正常命中不经过这里——命中即切对话态，唤醒句按对话规则投（_kws_on_hit）。

        上下文组织（2026-11-07 zhp 四分规格）：①太早省略的背景（只在头部
        标记条数）②没省略的背景（引用块展示）③近期背景（间隔 ≤3s 连着
        触发句，跟唤醒句一起出现）④触发句。省略只作用于背景；提示语只
        描述当前情况，不再指导"开口时交代"（每次交代都怪怪的，zhp 原话）。
        """
        entries = list(self._silent_buf)
        self._silent_buf = []
        # 投递水位登记（2026-12-03 zhp：流水不含当前——本批收集随事件整块
        # 送达，chat_stream 不再重复携带同批行）。按过滤前整批的最早行登记：
        # 下面时效闸丢弃的过期行同样归本 flush 独占，不再回流水。
        if entries:
            try:
                from domain.lifecycle.voice_channel import mark_stream_delivered
                mark_stream_delivered(self.channel_id, min(ts for ts, _ in entries))
            except Exception:
                logger.debug("mark_stream_delivered failed", exc_info=True)
        # 时效闸（2026-12-07 zhp）：超 SILENT_ENTRY_TTL_S 的收集入口丢弃——
        # Mac 睡眠很久后唤醒，睡前的收集不该以「背景」身份进场（模型会把
        # 旧账当刚发生的事接话）。过滤在剔重之前：剔重/汇总吃同一份视图。
        if entries:
            _stale_cut = time.time() - voice_settings.SILENT_ENTRY_TTL_S
            _fresh = [e for e in entries if e[0] >= _stale_cut]
            if len(_fresh) != len(entries):
                logger.info(
                    "web-voice silent flush dropped %d expired entries (>%ds old)",
                    len(entries) - len(_fresh), int(voice_settings.SILENT_ENTRY_TTL_S),
                )
            entries = _fresh
        # 触发句自身剔重（2026-11-07 zhp 真机：它先随 in_progress 进了收集
        # 队列（说话人=未知），flush 又以识别后前缀单独成行→"最后两条一样"）
        while entries and silent.is_trigger_dup(entries[-1][1], trigger_sentence):
            entries.pop()
        self.end_silent_period(trigger=trigger_label)
        wake = silent.compose_wake_summary(
            entries, trigger_sentence, time.time(),
            recent_gap_s=voice_settings.SILENT_RECENT_GAP_S,
            summary_max=voice_settings.SILENT_SUMMARY_MAX,
        )
        bg_lines, recent_lines = wake.background, wake.recent
        head, summary = wake.head, wake.text
        # 并发双投递防线（2026-11-11 22:49 实证）：关键词哨兵（ASR 线程）与
        # 常规 flush 线程（delivery-pause 闸）同句竞态——事件层 debounce-merge
        # 收敛成一条事件（agent 只收到一条），但两条 event_sent 推送都到页面
        # =同句两个气泡。触发句刚被常规管线投递过 → 汇总不再重复发：关键词
        # 使命=唤醒，触发句已送达即达成（10ms 级竞态窗口内背景必为空）。
        _trig_n = silent.norm_text(trigger_sentence)
        _last_n, _last_t = getattr(self, "_last_flush_emit_norm", ("", 0.0))
        if _trig_n and _trig_n == _last_n and time.time() - _last_t < 3.0:
            logger.info(
                "web-voice silent flush skip (trigger already flushed by normal path): %s",
                trigger_sentence[:30],
            )
            return   # end_silent_period 已在上方执行
        self._last_silent_trigger = (_trig_n, time.time())
        # 汇总走正常事件链路（打断断点等 extra 照常；ack 为条件式引导
        # ——2026-11-03 zhp 定调："先应一声还是要的，但前提是叫他做事或
        # 问题完整了；只是提到关键词不应"）。
        # silent_meta（2026-11-07 zhp：前端引用块+唤醒气泡）——background/
        # recent 均为带说话人前缀与 [HH:MM] 的行，前端剥前缀与时间戳。
        # speaker_label 取触发句的真实说话人前缀（此前写死固定人名——前端
        # 剥前缀对不上会整句带前缀上气泡）
        if trigger_sentence:
            _fl = trigger_sentence.split("：", 1)[0] if "：" in trigger_sentence else _unknown_speaker()
        else:
            _fl = ""   # 无触发句（手动结束静默期）：不冒充某个说话人
        # 静默期暂存的打断材料随唤醒汇总事件带出（新鲜度 120s：暂存太久
        # 的位置/文本已失语境，丢弃防污染——与断点注入时效同参）
        pend = getattr(self, "_silent_intr_pending", None)
        self._silent_intr_pending = None
        pend_text, pend_cut = "", None
        if pend and time.time() - pend[2] <= 120:
            pend_text, pend_cut = pend[0], pend[1]
            logger.info("web-voice 打断材料随唤醒汇总带出 (%d chars, cut=%s)",
                        len(pend_text), bool(pend_cut))
        elif pend:
            logger.info("web-voice 静默暂存打断材料过期丢弃 (%.0fs)",
                        time.time() - pend[2])
        self._emit_to_instance(summary, in_progress=False, silent_ack=True,
                               speaker_label=_fl, speaker_is_user=True,
                               silent_meta={"background": bg_lines,
                                            "omitted": bool(head),
                                            "head": head,
                                            "recent": recent_lines,
                                            "trigger": trigger_sentence},
                               interrupted_agent_text=pend_text or None,
                               playback_stopped_at=pend_cut,
                               from_silent_flush=True)
        # 静默汇总投出同样消费在途区间（对称于常规 flush 的水位转正：
        # 12-10 漏话根修——水位只由已投递 definite 自身区间推进）
        self._settle_ledger()

    def _wake_keywords(self) -> list[str]:
        """唤醒词（自愈版）：出生快照可能为空——重启窗恰是实例 app.yaml 被
        壳同步重写的高发时刻（display_name 短暂缺失→_agent_names 空→
        整个会话唤不醒，20:29 实弹终身聋且零告警）。空则现场重读实例
        配置回填；仍空则一次性告警（拦了要告出来）。"""
        if self._silent_keywords:
            return self._silent_keywords
        from infrastructure.perception.audio_sense.standby import (
            resolve_wake_words,
        )
        healed = resolve_wake_words(self.instance_id)
        if healed:
            self._silent_keywords = healed
            logger.info("wake words healed: %s（出生快照为空，现场重读）",
                        healed)
            return healed
        if not getattr(self, "_wake_empty_alerted", False):
            self._wake_empty_alerted = True
            logger.warning("wake words EMPTY: 实例配置读不到唤醒词/名字"
                           "——静默期唤醒判定失效")
            try:
                _report_alert("standby_wake_words_empty",
                              "唤醒词表为空：读不到实例 display_name/"
                              "wake_words——静默期喊破喉咙也不会醒"
                              "（重建会话自愈）",
                              self.instance_id)
            except Exception:
                pass
        return []

    def _silent_keyword_hit(self, text: str) -> str | None:
        """句级关键词哨兵：返回命中的关键词（无则 None）。"""
        if not self._in_silent() or not text:
            return None
        try:
            from infrastructure.perception.voice_router import wake_hit_in_text
            return wake_hit_in_text(text, self._wake_keywords())
        except Exception:
            for kw in self._wake_keywords():
                if kw and kw in text:
                    return kw
            return None

    def _emit_to_instance(self, text: str, *, in_progress: bool = False,
                          speaker_label: str = "",
                          speaker_is_user: bool = False,
                          speaker_tag: dict | None = None,
                          silent_ack: bool = False,
                          silent_meta: dict | None = None,
                          from_silent_flush: bool = False,
                          interrupted_agent_text: str | None = None,
                          playback_stopped_at: tuple[int, str] | None = None) -> None:
        """成句 → perception_signal 事件（复用热键语音链路 + 首轮速答标记）。

        打断断点投递（2026-11-01 方案增补 10:26）：若这次 utterance 打断了
        播报（stop_playback 捕获过未播内容、假打断恢复又被真人句取消），
        把"上一段播到哪里、没播的是什么"随事件 payload 发给 agent——它
        先接插话，再自己判断要不要补讲。投递即消费；拉取侧
        （get_latest_input 的 interrupted_tts）只兜未投递的。

        分段投递（2026-11-01）：in_progress=true = 用户还在说，这段是目前
        听到的部分——agent 可预思考但别急着回复；说完了的信号 = 后续事件
        不再带此标记，或 get_latest_input 查到 is_done。turn_done=true =
        空终断（分段后停说、无新增内容，纯"说完了"信号）。
        """
        # 静默期出口熔断（2026-11-02 zhp）：ASR/队列/截断照常，事件不发——
        # 收集（带时间戳）；关键词哨兵在 _on_sentence 句级已查（更即时）。
        # 待机 flush 旁路（2026-11-05 bug：persist 不退静默 → 自己构造的
        # summary 又被本闸拦截回存 → 触发句永不投递，拖到手动解除才批量
        # 发出——zhp 实测"待机叫小满没反应"根因）：flush 是投递语义，直达。
        if not from_silent_flush and self._silent_collect(text, speaker_label):
            return
        # 别人的话攒批（2026-12-21 zhp「多句话能说在一起，避免形成多个事件」）：
        # 只攒「确定认不出」的话；他/混/灰区/点名秒到且顺手把积压冲出去。半截句
        # （in_progress）和待机 flush 不归它管；说话人标注没在管「是谁」= 整条旁路。
        if not in_progress and not from_silent_flush:
            try:
                if self._voice_batch_offer(text, speaker_tag,
                                           speaker_label=speaker_label,
                                           speaker_is_user=speaker_is_user,
                                           silent_ack=silent_ack,
                                           silent_meta=silent_meta,
                                           interrupted_agent_text=interrupted_agent_text,
                                           playback_stopped_at=playback_stopped_at):
                    return                    # 已攒下：不进下面的投递
            except Exception:
                logger.warning("web-voice voice batch seam failed", exc_info=True)
        breakpoint_info = None
        try:
            from infrastructure.perception.voice_output import consume_breakpoint

            breakpoint_info = consume_breakpoint(self.instance_id)   # 只取本实例桶
        except Exception:
            logger.debug("breakpoint consume failed", exc_info=True)
        if not breakpoint_info:
            # web 会话兜底（2026-11-07 zhp 实证：打断的剩余段从不进注入——原
            # 捕获只看本地队列，web 段的账在 _web_segment_log+浏览器回报的
            # 停播位置，注入路径从不读它们）。一次性消费+时效闸：只在刚发生
            # 打断（≤120s）的第一条成句上带出，防后续轮次把新回复段当"剩余"。
            # 双进程补源（2026-11-09 zhp"要告诉 agent 话没说完"）：_web_segment_log
            # 在壳模式恒空（worker 经 HTTP 推段不落此账）→ 改读 hub 段账本
            # （agent_seg+played 回写，master 侧完整事实源）。
            _ia = getattr(self, "_interrupted_at", 0.0) or 0.0
            # 残局作废闸（2026-11-09 zhp）：同通道文字输入后不再投递（close_breakpoint）
            if not getattr(self, "_breakpoint_closed", False) and time.time() - _ia <= 120:
                try:
                    from infrastructure.perception.voice_output import collect_web_remaining

                    breakpoint_info = collect_web_remaining(
                        self.instance_id, getattr(self, "_interrupted_at_seq", None))
                except Exception:
                    logger.debug("web remaining collect failed", exc_info=True)
                if not breakpoint_info:
                    try:
                        _delivered = int(getattr(self, "_breakpoint_delivered_seq", 0) or 0)
                        remaining, max_seq = get_web_voice_hub().collect_unplayed_tail(_delivered)
                        if remaining:
                            breakpoint_info = {
                                "remaining_text": remaining,
                                "segments": None,
                                "age_s": round(time.time() - _ia, 1),
                                "source": "hub_ledger",
                            }
                            self._breakpoint_delivered_seq = max_seq   # 一次性：下次 flush 不重带
                    except Exception:
                        logger.debug("hub ledger remaining collect failed", exc_info=True)
                if breakpoint_info:
                    self._interrupted_at_seq = None
                    self._interrupted_at = 0.0
                    logger.info(
                        "web-voice interrupted remaining attached to utterance: "
                        "src=%s %s segments, %d chars",
                        breakpoint_info.get("source", "local"),
                        breakpoint_info.get("segments"),
                        len(breakpoint_info.get("remaining_text") or ""))
        try:
            # 提示层数据（2026-12-03 zhp 事件注入/提示注入双通道）：模块随事件
            # 投递的临时语境统一装 payload["notes"]——事件层（落历史的渲染体）
            # 绝不引用本键；heartbeat 提示层渲染经 {notes_block} 拼入，只进本轮
            # 注入不落历史，同类型下次出现旧提示自然消失（原「模式文案会话域
            # 一次性」账本语义随之消亡——提示不落历史就无需去重）。
            notes: dict[str, str] = {}
            _mode_note = str(self._current_mode_note() or "").strip()
            if _mode_note:
                notes["mode"] = _mode_note
            # 动态进度（2026-11-02 zhp 措辞终版）：只在"还在转写"的抑制态提醒
            # （默认态=说完了可回，无需提醒——回应判断权在 ack 条，不越权）。
            if in_progress:
                notes["progress"] = "还有新的声音在转写，暂时不需要回复。"
            # 点名即应（2026-11-01 zhp："人在叫你一定要先回一声，不能直接
            # 干活"）：普通点名=直接应；静默期唤醒=条件式（2026-11-03 zhp
            # "要叫他做事或问题完整了才应；只是提到关键词不应"）。
            # 与 quick_first_reply 速答档配合（第一声 <2s）。
            _ack = (
                ("📣 他在叫我。"
                 if (text and self._interrupt_triggered(text))
                 else "")
                if not silent_ack
                else ("📣 关键词把我叫醒了——看看汇总记录，是在叫我做事"
                      "就直接答；只是顺带提到我就不出声。")
            )
            if _ack:
                notes["ack"] = _ack
            extra = {
                "quick_first_reply": True,
                "ambient": self.ambient,
                "voice_in_progress": in_progress,
                "speaker_label": speaker_label,
                "notes": notes,
            }
            if breakpoint_info:
                extra["interrupted_tts"] = breakpoint_info
                # 补充上下文（2026-11-02 zhp"所有未播放的内容要补进上下文"）：
                # 提示层数据——被打断时还有这些没播出去。
                _rem = (breakpoint_info.get("remaining_text") or "").strip()
                if _rem:
                    notes["interrupted_tts"] = (
                        f"🔊 补充上下文：我上一轮的话被对方打断了，下面这段"
                        f"已生成但**还没播出去**：『{_rem[:600]}』——"
                        f"这段话对方很可能**没有听到**；等对方说完、下一个"
                        f"轮到我开口的时机，把它重新讲一遍（除非对方明说"
                        f"已经听到了或不需要了）。"
                    )
                logger.info(
                    "web-voice breakpoint delivered with utterance: %d segments, age %.1fs",
                    breakpoint_info.get("segments", 0), breakpoint_info.get("age_s", 0.0),
                )
            if interrupted_agent_text:
                # 抢话抑制记账（2026-11-09 zhp 需求2）：用户说话期间我产出的
                # 段全部不出声、标记为被打断，随这条提交带出——agent 知道
                # 自己说到哪被打断、前端/审计可查。
                extra["interrupted_agent_text"] = interrupted_agent_text
                notes["interrupted_agent_text"] = (
                    f"🔊 补充上下文：对方抢话期间我说了这些（都**没有播出去**，"
                    f"不用当说过）：『{interrupted_agent_text[:600]}』——"
                    f"这些内容对方**没有听到**；等对方说完、下一个轮到我开口"
                    f"的时机，把它重新表达一遍（除非对方明说不需要了）。"
                )
            if playback_stopped_at and playback_stopped_at[0] >= 0:
                # 打断位置（2026-11-09 zhp"打断位置事件注入"）：壳回报的被
                # 掐断时刻正在播的段号+文本——agent 此前只知道"哪些没播"，
                # 不知道"声停在哪个字"。
                _cut_seq, _cut_text = playback_stopped_at
                extra["playback_stopped_at"] = {"seq": _cut_seq, "text": _cut_text}
                notes["playback_stopped_at"] = (
                    f"🔊 补充上下文：我上一轮播报被对方打断时，正在说的这一句是"
                    f"『{_cut_text}』（第 {_cut_seq} 段，播到一半被掐断）——"
                    f"对方听到的大概截止到这里，后续回应按这个位置衔接。"
                )
            # 通道统一入口（2026-11-05 zhp 通道抽象终态：感知层（VAD/ASR/
            # 声纹/终断）在入通道之前完成，成句即交通道——落入通道、由通道
            # 触发事件，本模块不再直接 emit_event。audio_sense 的非通道感知
            # 注入仍走 emit_segment_to_instance，不在此列。）
            from domain.lifecycle.voice_channel import submit_voice_channel_message
            # 投递分级（2026-12-03 zhp 语音 lane）：判定在会话层做——对话
            # 惯性事实只有本会话知道；判据策略归 voice_lane 模块。
            from infrastructure.perception.voice_lane import Lane, judge_lane

            _lane = judge_lane(self.instance_id, text,
                               dialog_active=self._dialog_warm(),
                               speaker_tag=speaker_tag)
            _res = submit_voice_channel_message(
                instance_id=self.instance_id, text=text, media="voice",
                channel_id=self.channel_id,
                # 落账用形参（_flush_pending 捕获的声纹判定名）——不能读
                # self._pending_speaker_label：flush 已把槽清空回占位名，
                # 读槽恒占位名 → 联系人自动建档全是占位名（21:0x 实锤：
                # 同一条消息文本前缀是具体人名、落账名却是未知说话人）。
                # 客户语音会话：声纹门强制关=判定名恒空 → 兜底握手带的客户名
                # （消息流显示真名，不是占位名）
                speaker_label=speaker_label or (self.customer_name or _unknown_speaker()),
                extra_payload=extra,
                # 静默注入 meta 随落账存档（回放时前端才能还原折叠结构；
                # 此前只随 event_sent 下发，历史回放退化为整段旧式气泡）
                meta_json=(json.dumps(silent_meta, ensure_ascii=False)
                           if silent_meta else ""),
                lane=_lane,
            )
            event_id = _res["event_id"] if _res["inserted"] else None
            if event_id:
                # 事件真进了实例队列才算「进来一条」——未回复连击记一笔（到线发提醒）
                self._note_voice_delivered(_res.get("lane"))
            if event_id is not None:
                self._core_event("note_submission", text)   # 判定门核心（B3）：对方的话落库
            if _res.get("inserted") and _res.get("lane") == Lane.FAST.value:
                # 快速道活动刷新余温锚（zhp 12-03 定则：快道结束后几秒内的
                # 投递保持快道；明显断了就不保）
                self._last_fast_lane_at = time.time()
            if event_id is not None:
                # 日常标注投影（2026-11-09）：aid=可标注段引用（前端 hover
                # 标注用），quality=质量档（前端警示低质量段）。aid=0=无音频
                _aid, _quality = self._register_annotatable(text, speaker_label)
                # 话语存档（2026-12-17）：这一行对应的音频交给存档；静默期汇总行不收
                self._archive_utterance(text, speaker_label, _res.get("row_id"),
                                        silent=bool(silent_ack or silent_meta))
                # text 随下行（2026-10-30 zhp：前端把这段 utterance 落成用户消息气泡）
                # row_id 随下行（12-08 丢行挂账根修）：账本行 id 贯穿 ws 帧——
                # 前端 tickHist 会话中分支以「id > 已见」判 ws 漏发的语音行并
                # 补渲染，不再盲跳整个语音行段（断连/半开 ws 期的行此前永久丢）
                _down = {"type": "event_sent", "event_id": event_id,
                         "text": text, "in_progress": in_progress,
                         "speaker": speaker_label,
                         "is_user": speaker_is_user,
                         "aid": _aid, "quality": _quality,
                         "row_id": _res.get("row_id"),
                         "ts": round(time.time(), 3)}
                if silent_meta:
                    # 静默唤醒折叠渲染（2026-11-05 zhp）：明细+触发句结构化下行，
                    # 前端触发句独立成气泡、收集明细收起可展开
                    _down["silent_meta"] = silent_meta
                # 投递成功才收草稿（2026-12-11 zhp）：此前这条消息在云端
                # 定稿到达时就发——定稿自己成了一道更前置的断句：草稿清了、
                # 旧调试页把定稿句当确认句预览上了屏，而队列还在等停顿判断
                # （10:58 定稿→出队 6s，"已渲染却没进事件"观感）。现在它
                # 只在断句判断通过、通道行与事件都写入之后下发——页面上
                # 看到的字一定在通道里。必须先于 event_sent 到：voice-
                # console/voice-panel 收到它时把"正在说"预览泡摆好，紧接着
                # 由 event_sent 转正成同一条；反序会多出一个孤儿预览泡。
                # text=去说话人前缀的正文（与前端 event_sent 取 body 同规则）。
                self._push({
                    "type": "sentence",
                    "text": (text[len(speaker_label) + 1:]
                             if speaker_label
                             and text.startswith(speaker_label + "：")
                             else text),
                })
                self._push(_down)
                # turn_done 空信号不落对话历史（2026-11-05 zhp"不能单独出现"）：
                # 它只承担"分段后收尾唤醒"职责，落历史会以用户消息气泡回放
                # 出现（"他说完了…"刷屏根源）；有内容的正常投递照常落。
                if text.strip():
                    self._record_history("user", text)
        except Exception:
            logger.exception("web-voice emit failed: %s", text[:40])

    def utterance_in_progress(self) -> bool:
        """本轮 utterance 是否还在进行（用户连续说话中，可能已分段送出）。

        agent 侧 prespeak 缴械依据：用户还在说时不提前播报（会撞上说话的
        用户）。终断 flush 置 False；分段送出不影响。
        """
        return self._utterance_open

    def _flush_transcript(self) -> None:
        """会话转写落盘（对齐 voice_session 的 perception 落盘惯例）。"""
        if not self._transcript_lines or self._transcript_path is None:
            return
        try:
            self._transcript_path.parent.mkdir(parents=True, exist_ok=True)
            with self._transcript_path.open("a", encoding="utf-8") as f:
                f.write("\n".join(self._transcript_lines) + "\n")
        except Exception:
            logger.debug("flush transcript failed", exc_info=True)

    @property
    def summary_brief(self) -> dict[str, Any]:
        return {
            "instance_id": self.instance_id,
            "sentences": self._sentences,
            "dropped_echo": self._dropped_echo,
        }



_persona_name_cache: dict[str, tuple[str, ...]] = {}


def _persona_names(instance_id: str) -> tuple[str, ...]:
    """实例的名字集合——点名打断判据。

    名字解耦（2026-11-06 zhp）：display_name（app.yaml 结构化字段）是第一
    事实源；人设文本「名字：/别名：」行仍兼容收集（存量实例）。解析失败/
    无 persona → 空元组（点名判据退化为只剩指令词，功能不残废）。
    模块级缓存：文件只在会话启动时读一次。
    """
    if instance_id in _persona_name_cache:
        return _persona_name_cache[instance_id]
    names: list[str] = []
    try:
        import yaml

        from infrastructure.config import get_project_root

        # 第一事实源：app.yaml display_name（结构化，改名即时生效）
        _p = get_project_root() / "apps" / instance_id / "config" / "app.yaml"
        if _p.is_file():
            _dn = str((yaml.safe_load(_p.read_text(encoding="utf-8")) or {}).get("display_name") or "").strip()
            if _dn:
                names.append(_dn)
    except Exception:
        logger.debug("display_name read failed", exc_info=True)
    try:
        import re

        from infrastructure.config import get_project_root

        p = get_project_root() / "apps" / instance_id / "persona" / "LIFE_PERSONA.md"
        if p.exists():
            for line in p.read_text(encoding="utf-8").splitlines()[:20]:
                m = re.match(r"\s*[-*]?\s*\**(名字|别名)\**\s*[：:]\s*(\S+)", line)
                if m:
                    n = m.group(2).strip()
                    if n:
                        names.append(n)
                    if m.group(1) == "名字":
                        continue  # 别名行可继续收集
                    break
    except Exception:
        logger.debug("persona name parse failed", exc_info=True)
    # 唤醒词配置第三源（2026-11-07 zhp"说了小马没唤醒"：perception.wake_words
    # 是孤儿字段——实例设置写进 app.yaml 但没人读，待机哨兵/点名判据漏掉它）
    try:
        import yaml as _yaml

        from infrastructure.config import get_project_root

        _wp = get_project_root() / "apps" / instance_id / "config" / "app.yaml"
        if _wp.is_file():
            _per = (_yaml.safe_load(_wp.read_text(encoding="utf-8")) or {}).get("perception") or {}
            for _n in _per.get("wake_words") or []:
                _n = str(_n).strip()
                if _n and _n not in names:
                    names.append(_n)
    except Exception:
        logger.debug("wake_words read failed", exc_info=True)
    result = tuple(dict.fromkeys(names))
    _persona_name_cache[instance_id] = result
    return result



def _transcript_file(instance_id: str) -> Path:
    from infrastructure.perception.config import media_dir

    stamp = time.strftime("%Y%m%d_%H%M%S")
    return media_dir(instance_id) / f"web_session_{stamp}.txt"


class WebVoiceHub:
    """网页语音会话注册表（单槽位）。master 进程持有一个实例。"""

    def __init__(self, barge_in_enabled: bool = True) -> None:
        self._session: WebVoiceSession | None = None
        # 清空水位（2026-11-09 播报收口）：统一清空动作记录时刻，收货点据此
        # 丢弃水位前开始合成的旧段（iid → ts）。判定单点在 master 收货，
        # worker 无需实时知晓——观察迟到无害。
        self._drop_until: dict[str, float] = {}
        self._lock = threading.Lock()
        # 生命周期串行锁（2026-11-07 死锁修复）：start/stop 全程在此锁内串行，
        # 可长持（含旧会话 flush / ASR 连接）；_lock 收窄为纯指针/历史短临界区。
        # 铁律：持 _lock 期间绝不可调用任何可能再取 _lock 的方法（会话方法、
        # record_history 等）——原 start_session 持 _lock 调 old.stop()，逐旧
        # flush 的 _record_history 同线程重入同一把非重入锁=自死锁，整个事件
        # 循环冻结（15:16:39 事故：点状态切换/重连即卡死引擎，采样栈实证）。
        self._lifecycle_lock = threading.Lock()
        self.barge_in_enabled = barge_in_enabled
        # 实时配置（前端面板）：启动读 voice_sense.yaml，运行期可改+落盘
        self.settings: dict[str, Any] = dict(voice_settings.DEFAULT_SETTINGS)
        self._load_settings()
        # 对话历史环形缓冲（2026-10-30 zhp：页面刷新后对话流要能恢复）。
        # hub 级而非 session 级：session 在页面刷新/重连时会被逐旧重建，
        # 历史必须跨会话存活。kind: user / agent / interrupt。
        self._history: list[dict[str, Any]] = []

    # ── 配置 ──

    def _settings_path(self) -> Path:
        # voice_sense.yaml 落点（数据根），支持 DIGITAL_LIFE_ROOT 重定向；
        # 函数内 import 以便测试 monkeypatch infrastructure.config 能生效。
        from infrastructure.config import get_project_root

        return get_project_root() / "config" / "voice_sense.yaml"

    def _load_settings(self) -> None:
        try:
            import yaml

            cfg = yaml.safe_load(self._settings_path().read_text(encoding="utf-8")) or {}
            wv = cfg.get("web_voice") or {}
            for k in voice_settings.DEFAULT_SETTINGS:
                if k in wv:
                    self.settings[k] = wv[k]
        except Exception:
            logger.debug("load web_voice settings failed", exc_info=True)

    def _resolve_asr_config(self, instance_id: str) -> "PerceptionConfig":
        """实例 perception 配置 + 热词兜底（凭据走 perception.doubao，ASR/TTS 同源）。"""
        from dataclasses import replace as _dc_replace

        from infrastructure.perception.config import load_config

        cfg = load_config(instance_id)
        updates: dict[str, Any] = {}
        # 热词兜底（2026-11-09）：实例未配时读 voice_sense.yaml web_voice.stream_asr，
        # 面板改一次即全局生效，不必逐实例写 app.yaml
        try:
            import yaml as _yaml

            _sa = (_yaml.safe_load(self._settings_path().read_text(encoding="utf-8"))
                   or {}).get("web_voice") or {}
            _sa = _sa.get("stream_asr") or {}
            if not cfg.stream_asr_hotword_id and _sa.get("hotword_id"):
                updates["stream_asr_hotword_id"] = str(_sa["hotword_id"]).strip()
        except Exception:
            logger.debug("resolve hotword fallback failed", exc_info=True)
        return _dc_replace(cfg, **updates) if updates else cfg

    def _persist_instance_tts_voice(self, voice: str) -> None:
        """音色单一真源落地：控制台改音色 → 直写实例 app.yaml perception.tts_voice。
        写失败时回退旧覆盖语义（内存生效，重启丢失），保证可用性。"""
        try:
            from infrastructure.config import get_app_instance_id, get_project_root
            import yaml

            iid = get_app_instance_id() or ""
            if not iid:
                raise RuntimeError("no instance id")
            path = get_project_root() / "apps" / iid / "config" / "app.yaml"
            cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            perc = cfg.get("perception") or {}
            perc["tts_voice"] = str(voice or "")
            cfg["perception"] = perc
            path.write_text(yaml.dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")
            logger.info("tts_voice persisted to instance app.yaml: %r", voice)
        except Exception:
            logger.warning("persist tts_voice to app.yaml failed; fallback to session override", exc_info=True)
            self.settings["tts_voice"] = str(voice or "")

    def apply_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        """应用并持久化配置（未知键忽略；voice_sense.yaml web_voice 段回写）。

        tts_voice 例外（2026-11-01 锁死）：转写实例 app.yaml（单一真源），
        hub 内存不保留覆盖值。"""
        with self._lock:
            patch = dict(patch or {})
            tv = patch.pop("tts_voice", None)
            if tv is not None and str(tv).strip():
                self._persist_instance_tts_voice(str(tv).strip())
                self.settings["tts_voice"] = ""
            for k, v in patch.items():
                if k in voice_settings.DEFAULT_SETTINGS and v is not None:
                    self.settings[k] = v
            try:
                import yaml

                path = self._settings_path()
                try:
                    cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
                except FileNotFoundError:
                    cfg = {}   # 首次落盘：文件不存在从空配置起
                if not isinstance(cfg, dict):
                    cfg = {}
                wv = cfg.get("web_voice") or {}
                wv.update({k: self.settings[k] for k in voice_settings.DEFAULT_SETTINGS})
                cfg["web_voice"] = wv
                path.write_text(yaml.dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")
            except Exception:
                logger.warning("persist web_voice settings failed", exc_info=True)
            # 会话级参数实时生效
            session = self._session
            if session is not None:
                session.apply_settings(self.settings)
            return dict(self.settings)

    def sens(self) -> dict[str, float]:
        """当前灵敏度参数：档位 or 自定义数值。"""
        name = str(self.settings.get("barge_sensitivity") or "mid")
        if name == "custom":
            s = self.settings
            return {
                "min_chars": float(s.get("sens_min_chars", 2)),
                "imm_len": float(s.get("sens_imm_len", 6)),
                "imm_cov": float(s.get("sens_imm_cov", 0.35)),
                "echo_cov": float(s.get("sens_echo_cov", 0.60)),
                "streak": 2,
                "hold_s": float(s.get("sens_hold_s", 1.2)),
                "energy_gate_db": float(s.get("sens_energy_gate_db", -45.0)),
            }
        return voice_settings.SENSITIVITY_PRESETS.get(name, voice_settings.SENSITIVITY_PRESETS["mid"])

    def tts_voice_for(self, instance_id: str) -> str:
        """音色单一真源（2026-11-01 zhp"锁死"）：恒空 → speak 一律读实例
        app.yaml 的 perception.tts_voice。控制台改音色也已改为直写 app.yaml
        （见 _persist_instance_tts_voice），两处配置不再各改各的。"""
        return ""

    # ── 对话历史（环形缓冲，跨会话存活）────────────────────────────────────

    def record_history(self, item: dict[str, Any]) -> None:
        """记一条对话项（user/agent/interrupt），带时间戳，环形裁剪。"""
        with self._lock:
            self._history.append({**item, "ts": round(time.time(), 1)})
            if len(self._history) > voice_settings.HISTORY_MAX_ITEMS:
                del self._history[: len(self._history) - voice_settings.HISTORY_MAX_ITEMS]

    def history(self) -> list[dict[str, Any]]:
        """最近对话项（旧→新）。GET /internal/voice/events 的前端消费。"""
        with self._lock:
            return list(self._history)

    def mark_tts_played(self, interrupted_seq: int) -> None:
        """打断回报回写：历史里 tts 段落播放状态（≤打断段号=已播，>未播）。

        zhp 2026-11-08："被打断未播放的内容要在界面显示有差异、历史应能
        看到"——播放状态唯一权威=浏览器回报的打断段号，回写到段落账。
        """
        with self._lock:
            for item in self._history:
                if item.get("kind") != "agent_seg":
                    continue
                seq = item.get("seq")
                if not isinstance(seq, int):
                    continue
                item["played"] = seq <= interrupted_seq

    def collect_unplayed_tail(self, after_seq: int = 0) -> tuple[str, int]:
        """未播尾巴（打断断点投递用）：账本里 seq>after_seq 且 played=False 的段。

        双进程架构下 master 管道的 stop_playback 捕获是空的（段在 worker，
        11-09 实证断点投递全程空转、agent 永远不知道自己话没说完）——本
        账本（agent_seg 落账+played 回写）是 master 侧完整事实源。返回
        (拼接文本, 最大已投递 seq)；无尾巴返回 ("", 0)。
        """
        texts: list[tuple[int, str]] = []
        with self._lock:
            for item in self._history:
                if item.get("kind") != "agent_seg" or item.get("played") is not False:
                    continue
                seq = item.get("seq")
                if isinstance(seq, int) and seq > after_seq:
                    texts.append((seq, item.get("text") or ""))
        if not texts:
            return "", 0
        texts.sort()
        return "".join(t for _, t in texts), texts[-1][0]

    # ── TTS 浏览器播放（2026-10-28）────────────────────────────────────────
    # 声音从浏览器出（AudioContext + AEC）：扬声器回声从源头消失、打断变成
    # 浏览器毫秒级停播、部署远端也能听到。voice_output 合成完 WAV 后经这里
    # 下发；本地 afplay 在会话期间静默。

    def push_tts_audio(self, instance_id: str, wav_bytes: bytes, text: str, seq: int = -1,
                       t0: float = 0.0, reply_ts: float = 0.0):
        """收货裁决点（唯一出声判定处，2026-11-09 播报体系收口）。

        返回三态（调用方 _send_web_tts 据此决定丢弃还是走 HTTP 兜底）：
        - True：判定通过且已推给页面
        - False：判定拒绝（关着/水位前旧段/抢话扣住/旧回复尾巴）→ 丢弃
        - None：本进程无该实例会话（worker 场景）→ 调用方走 HTTP 交 master

        判定序（2026-11-10 B 修：尾巴判前置 + 抢话扣住带迟放）：
        ① 扬声器开关（perception.tts_enabled 运行时读）：关 → 丢弃；
        ② 清空水位：合成开始早于水位的段（t0 < drop_until）→ 丢弃——那是
           "清空"前排队的旧段；
        ③ 旧回复尾巴作废（需求2）：段所属回复开始早于最近一次用户提交
           （reply_ts ≤ last_submit_ts）→ 丢弃——流式合成尾巴 t0 晚于打断
           拦不住（17:08 实证"就没插话"打断后 1s 继续播），回复起点才是
           归属依据；提交后 armed 的新回复 reply_ts > 水位 → 放行。
        ④ 抢话抑制（需求1 + 2026-11-10 迟放）：用户真在说话（近 1.5s 有人声）
           → 扣住待放（停嘴 2s 补播），文本进打断记账随提交带出；窗口残烟
           （误报后无真声）→ 放行。判前置的尾巴段不会经释放路径漏播。
        进程内直推与 worker HTTP 转发两路都汇到这里，一处覆盖。

        判定门模式（2026-12-06 语音栈重构 B3）：③④ 是旧门。floor 模式下
        换成插话失败门（session.push_tts_under_floor：发言权在对方=不播、
        不排队、不补播，这条回复其余段作废）；shadow 模式旧门照常执行，
        新门的结论同步算一遍记进分歧账。
        """
        verdict, session = self._tts_admit(instance_id, text, seq, t0, reply_ts)
        if verdict == "ok":
            return bool(session.push_tts_audio(wav_bytes, text, seq))
        if verdict == "hold":
            # 判定为扣住：整段就地入 hold 队（打断记账随判定走，这里补记账）
            if time.time() - getattr(session, "_last_vad_speech_at", 0.0) < 1.5:
                session.note_interrupted_tts(text)
            session.hold_tts_audio(wav_bytes, text, seq, reply_ts)
            return False
        return False if verdict == "drop" else None

    def _tts_admit(self, instance_id: str, text: str, seq: int,
                   t0: float, reply_ts: float) -> "tuple[str, Any]":
        """收货裁决（判定一次裁定一段；整段口与 B4 流式首片共用同一判定序）。

        返回 (verdict, session)：verdict ∈ "ok"/"hold"/"drop"/None。
        None=本进程无该实例会话（调用方走跨进程兜底）；"hold"=应扣住
        （出口冻结/用户在说话）——调用方负责入队（整段就地入队；流式攒满
        经 hold_tts_stream 入队）。副作用（floor 让位记账/shadow 对账）与
        旧收货点逐字一致；打断记账（note_interrupted_tts）归调用方，
        避免流式口判定+收尾各记一遍。
        """
        session = self._session
        has_session = session is not None and session.instance_id == instance_id
        try:
            from infrastructure.perception.voice_output import is_tts_enabled

            if not is_tts_enabled(instance_id):
                logger.info("web tts drop (speaker off) seq=%s: %r", seq, text[:24])
                return "drop", session
        except Exception:
            logger.debug("push speaker gate check failed", exc_info=True)
        if t0 and t0 < self._drop_until.get(instance_id, 0.0):
            logger.info("web tts drop (superseded by clear) seq=%s: %r", seq, text[:24])
            return "drop", session
        if not has_session:
            return None, session
        if session.floor_active:
            ok = session.speak_floor_verdict(text, seq, reply_ts)
            if ok is not None:
                return ("ok" if ok else "drop"), session
            # None = 核心出错：落回下面的旧门裁决
        # 旧回复尾巴判前置（2026-11-10 B 修配套）：扣住释放走 session 直推，
        # 不再过本点——作废段必须在扣住前拦掉，否则释放时会漏网播出。
        if reply_ts and reply_ts < getattr(session, "_void_reply_ts", 0.0):
            logger.info(
                "web tts drop (stale reply tail) seq=%s reply_ts=%.2f < void=%.2f: %r",
                seq, reply_ts, getattr(session, "_void_reply_ts", 0.0), text[:24],
            )
            return "drop", session
        if session._held_tts:
            # 保序铁律（22:49:44 实锤 seq=6 插队已押的 3/4/5 → 先播后说的）：
            # 押有段=出口冻结，后到段一律排队尾（队头阻塞=正确的保序形态），
            # 换气残烟不再构成插队通道；停嘴 2s 释放按扣住顺序补播。
            logger.info("web tts hold (ordering freeze) seq=%s: %r", seq, text[:24])
            return "hold", session
        if session.user_speaking_window():
            # 迟放好过吞（2026-11-10 zhp B 修）：真在说话（近 1.5s 有人声）才
            # 扣住待放；窗口残烟（单帧误报后无真声）直接放行。旧逻辑扣住即
            # 永久吞且无释放机制——11:23:59 一条误报扣死整条回复（seq=1/2/3）。
            if time.time() - getattr(session, "_last_vad_speech_at", 0.0) < 1.5:
                logger.info("web tts hold (user speaking) seq=%s: %r", seq, text[:24])
                return "hold", session   # 扣住待放（2s 无真声由 feed_pcm 补播）
            logger.info("web tts 放行（窗口残烟已散）seq=%s: %r", seq, text[:24])
        return "ok", session

    def push_tts_stream_start(self, instance_id: str, seq: int, text: str,
                              t0: float = 0.0, reply_ts: float = 0.0) -> "str | None":
        """流式段首片裁决（B4）：判定一次裁定整段（见 ports.PlaybackPort）。"""
        verdict, session = self._tts_admit(instance_id, text, seq, t0, reply_ts)
        if verdict == "ok":
            return "ok" if session.tts_stream_start(seq, text) else "drop"
        return verdict   # "hold"（攒整段，收尾走 hold_tts_stream）/"drop"/None

    def push_tts_stream_data(self, instance_id: str, seq: int, pcm: bytes) -> bool:
        """已过裁决的流式段：一片裸 PCM 直推页面。"""
        session = self._session
        if session is None or session.instance_id != instance_id:
            return False
        return session.tts_stream_data(seq, pcm)

    def push_tts_stream_end(self, instance_id: str, seq: int, ok: bool) -> bool:
        """流式段收尾：结束标记下行 + 段尾副作用结算。"""
        session = self._session
        if session is None or session.instance_id != instance_id:
            return False
        return session.tts_stream_end(seq, ok)

    def hold_tts_stream(self, instance_id: str, wav_bytes: bytes, text: str,
                        seq: int = -1, t0: float = 0.0, reply_ts: float = 0.0) -> bool:
        """扣住的流式段收尾：攒成的整段 WAV 按旧扣住路入 hold 队（语义不变）。
        打断记账与旧口同款：判定时不记、入队时记一次（近 1.5s 有真声才记）。"""
        session = self._session
        if session is None or session.instance_id != instance_id:
            return False
        if time.time() - getattr(session, "_last_vad_speech_at", 0.0) < 1.5:
            session.note_interrupted_tts(text)
        session.hold_tts_audio(wav_bytes, text, seq, reply_ts)
        return True

    def drop_tts_from(self, instance_id: str, ts: float) -> float:
        """设清空水位（统一清空动作 stop_playback 的裁决材料写入点）。

        返回生效水位值——stop_playback 的「排队即撤」用同一条线过滤
        _tts_queue（打断决定当下生效，不等合成回来再丢）。"""
        if instance_id:
            self._drop_until[instance_id] = ts
        return ts if instance_id else 0.0

    def note_user_submit(self, instance_id: str) -> None:
        """用户话提交（打字路径；语音成句走 session.note_submit）。

        刷新旧回复尾巴作废水位：提交后 armed 的新回复放行，提交前开始
        的回复（含还在流式吐字的尾巴）全部作废不出声（zhp 需求2）。
        """
        session = self._session
        if session is not None and session.instance_id == instance_id:
            session.note_submit()

    def close_breakpoint(self, instance_id: str) -> None:
        """同通道文字输入到达 → 打断残局作废（2026-11-09 zhp 拍板：下一
        事件非语音时打断带的内容没价值，即时清）。管道捕获账非实例键控，
        无论会话是否匹配都弃；会话侧闸仅在该实例会话上关。"""
        try:
            from infrastructure.perception.voice_output import consume_breakpoint

            consume_breakpoint(instance_id)   # 只清本实例桶（跨实例不动）
        except Exception:
            logger.debug("breakpoint discard failed", exc_info=True)
        session = self._session
        if session is not None and session.instance_id == instance_id:
            session.close_breakpoint()

    def annotate_utterance(self, instance_id: str, aid: int,
                           speaker_id: str = "", label: str = "",
                           reject: str = "", reject_matched: bool = False) -> dict:
        """日常标注（2026-11-09 zhp 闭环）：路由到活跃会话的能力入口。"""
        session = self._session
        if session is None or session.instance_id != instance_id:
            return {"ok": False, "reason": "无活跃语音会话（标注仅对最近说的话语段有效）"}
        return session.annotate_utterance(aid, speaker_id=speaker_id, label=label,
                                          reject=reject, reject_matched=reject_matched)

    def stop_web_tts(self, instance_id: str = "") -> bool:
        """通知浏览器停播（barge-in）。无活跃会话返回 False。

        同时清算扣住段（2026-12-05）：stop=真人打断意图明确（或右上角关闭），
        扣住的未播尾巴全是被打断代际的死段——此前只停页面不清扣住队列，
        段在停嘴补播口复活，构成"打断完了旧回复又响起来"的循环
        （seq=180 三次 clear 实证）。文本已随 note_interrupted_tts 记账。"""
        session = self._session
        if session is None:
            return False
        if instance_id and session.instance_id != instance_id:
            return False
        session._core_event("agent_voided")   # 判定门核心（B3）：未播的段作废，小满的发言权收回
        session.drain_held_tts()
        session._push({"type": "stop_tts"})
        return True

    def note_tts_timing(self, instance_id: str, key: str, seq: int = -1) -> None:
        """voice_output 的 speak/synth 时刻 → 活跃会话的链路计时锚点。

        004 进程拆分后合成在 worker、会话在 master——进程内无匹配会话时
        经 HTTP 转发（与 notify_tool_event 同一架构位，2026-12-05）。此前
        worker 侧锚点静默丢弃，turn timing 的生成/合成两段恒为 0.00
        （说完→起播 31.19s 但分解合计 0.56s 实证，观测面在说谎）。
        """
        session = self._session
        if session is not None and session.instance_id == instance_id:
            try:
                session.note_turn_anchor(key)
            except Exception:
                pass
            return
        self._notify_session_or_forward(
            instance_id, {"type": "turn_anchor", "key": str(key)}
        )

    def push_json_event(self, instance_id: str, msg: dict[str, Any]) -> None:
        """向该实例的活跃会话下发自定义 JSON 事件（如 tts_fallback 引擎回退提示）。"""
        session = self._session
        if session is None or session.instance_id != instance_id:
            return
        try:
            session._push(msg)
        except Exception:
            pass

    def notify_tool_event(self, instance_id: str, name: str, phase: str,
                          args: Any = None, result: Any = None) -> None:
        """agent 执行过程事件（思考/工具调用起止）→ 活跃会话前端实时显示。

        phase: start / end。instance 不匹配 → 跨进程兜底（004 拆分后
        agent 在 worker、ws 会话在 master，进程内 hub 必空——事件经
        HTTP 推给 master 转发，否则前端执行明细全哑）。
        """
        payload = self._step_event_payload(name, phase, args, result)
        if not self._notify_session_or_forward(instance_id, payload):
            logger.debug("notify_tool_event dropped (no session, not worker)")

    def notify_thinking_delta(self, instance_id: str, text: str) -> None:
        """LLM reasoning 流式增量 → 活跃会话（前端实时思考流）。零思考的模型不会触发。"""
        if not text:
            return
        self._notify_session_or_forward(
            instance_id, {"type": "thinking_delta", "text": text}
        )

    def notify_thinking_end(self, instance_id: str, text: str = "") -> None:
        """一轮 LLM 思考结束 → 活跃会话（思考卡收尾 + 全文）。"""
        self._notify_session_or_forward(
            instance_id, {"type": "thinking_end", "text": (text or "")[:4000]}
        )

    def notify_agent_voice_reply(
        self, instance_id: str, text: str,
        format: str = "text",
        attachments: list[dict] | None = None,
    ) -> None:
        """send_message 语音回复 → 活跃会话（文字下发 + 打断比对基准）。

        供 action_tools._send_voice_local 回调；进程内无会话 → 跨进程兜底。
        007 切片A：事件可携带 format 与结构化附件视图（活窗直出附件卡的
        载体——此前 shell 事件只有 text，附件要重开窗口才从历史投影出现）。
        缺省值不带键：旧前端/旧壳按纯文本处理，互不影响。
        """
        ev: dict[str, Any] = {"type": "agent_reply", "text": text}
        if format and format != "text":
            ev["format"] = format
        if attachments:
            ev["attachments"] = attachments
        self._notify_session_or_forward(instance_id, ev)

    def notify_agent_outbound(self, instance_id: str) -> None:
        """本端发出了一条消息（send_message 成功）→ 活跃会话的未回复连击归零
        （2026-12-26）。供 action_tools._handle_send_message 回调；进程内无会话
        → 跨进程兜底（与 notify_agent_voice_reply 同一架构位，master 在
        push_event 里折回 note_outbound_message，不进 WS 下行）。"""
        session = self._session
        if session is not None and session.instance_id == instance_id:
            session.note_outbound_message()
            return
        self._notify_session_or_forward(instance_id, {"type": "agent_outbound"})

    # ── 跨进程事件桥（2026-11-04 E2E 实证：worker 里 notify_* 全静默丢——
    #    ws 会话在 master，agent_reply/执行明细/思考流到不了前端）──────────

    def _step_event_payload(self, name: str, phase: str,
                            args: Any, result: Any) -> dict[str, Any]:
        """与 WebVoiceSession.note_agent_step 同构的 agent_step 事件体。"""
        import time as _time
        brief_args = WebVoiceSession._brief(args) if args is not None else ""
        brief_result = WebVoiceSession._brief(result) if result is not None else ""
        return {
            "type": "agent_step",
            "name": name,
            "phase": phase,
            "args": brief_args,
            "result": brief_result,
            "ts": round(_time.time(), 3),
        }

    def _notify_session_or_forward(self, instance_id: str, event: dict[str, Any]) -> bool:
        """进程内有匹配会话 → 直接下发；否则 worker 场景经 HTTP 推给 master。"""
        session = self._session
        if session is not None and session.instance_id == instance_id:
            try:
                session._push(event)
                return True
            except Exception:
                logger.debug("notify push failed", exc_info=True)
                return False
        return push_event_cross_process(instance_id, event)

    def push_event(self, instance_id: str, event: dict[str, Any]) -> bool:
        """HTTP 路由入口：把 worker 推来的事件下发给本进程的活跃会话（master 侧）。

        turn_anchor 是内部计时锚点不是前端事件——在此折回 note_turn_anchor，
        不进 WS 下行（2026-12-05：合成侧锚点自 worker 跨进程回流的真实通道）。
        agent_outbound 同理：折回 note_outbound_message（未回复连击归零）。
        """
        session = self._session
        if session is None or session.instance_id != instance_id:
            return False
        try:
            if event.get("type") == "turn_anchor":
                session.note_turn_anchor(str(event.get("key") or ""))
            elif event.get("type") == "agent_outbound":
                # 内部信号不是前端事件：折回会话（未回复连击归零），不进 WS 下行
                session.note_outbound_message()
            else:
                session._push(event)
            return True
        except Exception:
            logger.debug("push_event failed", exc_info=True)
            return False

    def note_agent_speaking_text(self, instance_id: str, text: str) -> None:
        """提前播报（prespeak）的句子 → 即时进回声比对基准（2026-11-01）。

        prespeak 在流式阶段就把话说出去了，而 note_agent_reply 要等 express
        调用完成才登记全文——这个窗口里 mic 收回的回声对着"旧文本"比对，
        coverage 必然低（实测 0.36-0.50 漏网触发白字即停）。这里只补比对
        基准，不下发前端、不记历史（那是 note_agent_reply 的事，全文登记
        时天然包含这些前缀句子，重复无害）。
        """
        session = self._session
        if session is None or session.instance_id != instance_id:
            return
        try:
            session._agent_recent_text = (
                (session._agent_recent_text + "\n" + text)[-800:]
            )
        except Exception:
            logger.debug("note_agent_speaking_text failed", exc_info=True)

    def start_session(
        self,
        instance_id: str,
        push_client: Callable[[dict[str, Any]], None],
        silent_intent: str | None = None,
        customer: str = "",
        customer_name: str = "",
        channel: str = "",
    ) -> tuple[bool, str, int]:
        """开一个会话；返回 ``(ok, message, token)``。

        逐旧接管（2026-10-28）：已有会话时**新连接赢**——停掉旧会话再接入。
        单人产品里"最新一次点击麦克风"就是用户当前意图；刷新页面/换标签页
        不该被 "already active" 卡死。旧连接随后断开时凭 token 对账，不会
        误杀新会话。

        customer（2026-11-16 外部业务语音）：非空=客户页语音会话——通道挂
        customer:{cid} 既有窗口、声纹/注意力门强制关（匿名客户）。
        """
        with self._lifecycle_lock:   # start/stop 全程串行（可长持；锁序 _lifecycle_lock→_lock 单向）
            with self._lock:
                old = self._session
                self._session = None   # 锁内只做指针摘除（stop_session 同款）
            if old is not None:
                # 锁外拆旧：stop→force flush→_record_history 会再取 _lock，
                # 持 _lock 调它=同线程自死锁（2026-11-07 采样栈实证）
                logger.info(
                    "web voice session evicted by new connection: old_token=%s "
                    "(started %.0fs ago, sentences=%d)",
                    old.token, time.time() - old.started_at, old._sentences,
                )
                try:
                    # 踢人必通知（2026-11-07 互踢事故）：被踢端收到即收手
                    # （页面 wantSession=false / 壳原生停循环），否则被踢端 UI
                    # 仍显示"运行中"，后续操作全部落空报"设置失败"，还可能与
                    # 新端连环互踢（单槽位双人抢=乒乓）。
                    old._push({"type": "evicted"})
                except Exception:
                    logger.debug("evicted notice push failed", exc_info=True)
                try:
                    old.stop()
                except Exception:
                    logger.debug("evict old session stop failed", exc_info=True)
            cfg = self._resolve_asr_config(instance_id)
            # 凭据闸跟 provider 走（2026-11-07 三档产品，zhp"TTS/ASR 两卡独立"）：
            # 仅云端 ASR 档要求豆包单钥匙（perception.doubao.api_key；讯飞已下线）；
            # 本地 sensevoice 档零凭据零外发，没配豆包 key 也必须能开会话——
            # 无条件拦=选了开源档的用户被不相关凭据卡死语音入口。
            _provider = (getattr(cfg, "stream_asr_provider", "") or "volc_sauc").strip().lower()
            if _provider != "sensevoice":
                from infrastructure.perception.voice_output import _doubao_tts3_key

                if not _doubao_tts3_key(instance_id):
                    return False, (
                        "doubao ASR not configured: set perception.doubao.api_key "
                        "in config/local.yaml (system settings voice tab)"
                    ), 0
            session = WebVoiceSession(
                instance_id, config=cfg, push_client=push_client,
                barge_in_enabled=self.barge_in_enabled,
                customer=customer,
                channel=channel,
            )
            session.customer_name = (customer_name or "").strip()
            session.apply_settings(self.settings)
            if not session.start(silent_intent=silent_intent):
                return False, "doubao ASR connect failed (see master logs)", 0
            with self._lock:
                self._session = session
            logger.info("web voice session started: instance=%s token=%s",
                        instance_id[:8], session.token)
            return True, "ok", session.token

    def feed_pcm(self, pcm: bytes) -> None:
        session = self._session
        if session is not None:
            session.feed_pcm(pcm)

    def stop_session(self, token: int | None = None) -> dict[str, Any]:
        """停当前会话。带 ``token`` 时只停属于该令牌的会话（被逐旧的连接
        断开时调这里，对不上即 no-op，避免误杀接管者）。"""
        with self._lifecycle_lock:   # 与 start_session 串行（防拆旧与接入交错）
            with self._lock:
                session = self._session
                if session is None:
                    return {"ok": False, "error": "no active session"}
                if token is not None and session.token != token:
                    return {"ok": True, "evicted": True, "note": "session already taken over"}
                self._session = None
            summary = session.stop()   # 锁外拆会话（同 start_session 逐旧路径）
        summary["ok"] = True
        logger.info("web voice session stopped: %s", summary)
        return summary

    @property
    def active_instance(self) -> str:
        session = self._session
        return session.instance_id if session else ""


def web_tts_rate() -> str:
    """会话语速覆盖（前端设置）。"""
    try:
        return str(get_web_voice_hub().settings.get("tts_rate") or "+0%")
    except Exception:
        return "+0%"


def web_tts_voice(instance_id: str) -> str:
    """会话音色覆盖（前端设置）；空 = 用实例 app.yaml 配置。发声点统一走这里。"""
    try:
        return get_web_voice_hub().tts_voice_for(instance_id)
    except Exception:
        return ""


_hub: WebVoiceHub | None = None
_hub_lock = threading.Lock()


def push_event_cross_process(instance_id: str, event: dict) -> bool:
    """worker 进程兜底：ws 会话在 master，JSON 事件（agent_reply/思考流/
    执行明细）经 HTTP 推给 master hub 转发（004 进程拆分后进程内 hub 必空，
    2026-11-04 E2E 实证修复；与 push_tts 的跨进程音频兜底同一架构位）。

    仅在 worker 进程（带 L4_INSTANCE_ID/DIGITAL_LIFE_INSTANCE_ID）生效；
    master 进程里无会话返回 False（无会话本就该丢，不误投）。
    """
    import os as _os
    if not (_os.getenv("L4_INSTANCE_ID") or _os.getenv("DIGITAL_LIFE_INSTANCE_ID")):
        return False
    try:
        import httpx as _httpx
        port = _os.getenv("API_SERVER_PORT") or "8642"
        r = _httpx.post(
            f"http://127.0.0.1:{port}/internal/voice/push_event",
            json={"instance": instance_id, "event": event},
            timeout=5.0,
        )
        return r.status_code == 200 and bool(r.json().get("ok"))
    except Exception:
        logger.debug("cross-process event push failed", exc_info=True)
        return False


def voice_session_control_cross_process(instance_id: str, action: str,
                                        params: dict | None = None, *,
                                        timeout: float = 5.0) -> dict | None:
    """worker 进程兜底：语音工具在 worker 进程执行、WebVoiceSession 挂在
    master 的 HTTP server 进程内（004 进程拆分后 worker 进程内 hub._session
    必空）→ 经 HTTP 回环调 master 的 POST /internal/voice/session_control
    （与 push_event_cross_process / push_tts 跨进程兜底同一架构位）。

    返回 master 的 JSON dict（含 ok=False + error 的"无会话"语义）；非
    worker 进程或传输失败返回 None，调用方回落进程内"无会话"原语义。
    timeout：出声前的裁决每一句都问，等不起 5 秒——调用方按需给短超时。
    """
    import os as _os
    if not (_os.getenv("L4_INSTANCE_ID") or _os.getenv("DIGITAL_LIFE_INSTANCE_ID")):
        return None
    try:
        import httpx as _httpx
        port = _os.getenv("API_SERVER_PORT") or "8642"
        r = _httpx.post(
            f"http://127.0.0.1:{port}/internal/voice/session_control",
            json={"instance": instance_id, "action": action, "params": params or {}},
            timeout=timeout,
        )
        return r.json()
    except Exception:
        logger.debug("cross-process voice session control failed", exc_info=True)
        return None


def voice_session_snapshot(instance_id: str) -> "dict[str, Any] | None":
    """语音会话输入侧的即时快照（发送前裁决用，2026-12-12）。

    会话在本进程直接问；agent 跑在实例进程、会话在 master（worker 拓扑，
    进程内 hub._session 必空）→ 经会话控制口的 get_latest_input 跨进程取。
    None = 没有活跃会话 / 问不到——调用方自行放行（关卡故障不拦发送）。
    """
    session = get_web_voice_hub()._session
    if session is not None and session.instance_id == instance_id:
        return session.latest_input_snapshot()
    resp = voice_session_control_cross_process(
        instance_id, "get_latest_input", {}, timeout=1.5,
    )
    snapshot = resp.get("snapshot") if resp else None
    return snapshot if isinstance(snapshot, dict) else None


def voice_stop_playback(instance_id: str) -> bool:
    """停掉某实例在播 + 排队的语音，跨进程可用。返回是否执行了。

    会话与合成队列在本进程 → 直接停；从实例进程发起 → 经会话控制口让
    master 停（本进程的 stop_playback 够不着 master 的队列与清空水位）。
    """
    session = get_web_voice_hub()._session
    if session is not None and session.instance_id == instance_id:
        from infrastructure.perception import voice_output

        voice_output.stop_playback(instance_id=instance_id)
        return True
    resp = voice_session_control_cross_process(instance_id, "stop_playback", {})
    return bool(resp and resp.get("ok"))


def notify_reply_discard(instance_id: str, heard: str = "") -> None:
    """发送被拦的语音回复 → 活跃会话：这条没发出去，草稿气泡收掉。

    回复文字是随模型输出流式上屏的（草稿气泡），早于发送裁决；裁决=拦截时
    由发送关卡调这里（2026-12-12）。heard 非空=这条回复已经念出了开头这么
    多字（窄口）：气泡只留已念的部分，随后的停播事件补截断标记。
    进程内无会话（agent 跑在实例进程）→ 跨进程推给 master，与 agent_reply 同路。
    """
    ev: dict[str, Any] = {"type": "reply_discard"}
    if heard:
        ev["text"] = heard
    get_web_voice_hub()._notify_session_or_forward(instance_id, ev)


def get_web_voice_hub() -> WebVoiceHub:
    """master 进程的全局 hub（routes 层用）。配置启动时读 voice_sense.yaml。"""
    global _hub
    with _hub_lock:
        if _hub is None:
            _hub = WebVoiceHub()
        return _hub


def _voiceprint_disabled_by_cfg() -> bool:
    """voice_sense.yaml: web_voice.voiceprint_enabled: false → 关声纹（env 之外的第二开关）。"""
    global _VP_DISABLED_CACHE
    try:
        if _VP_DISABLED_CACHE is None:
            import yaml as _yaml

            from infrastructure.config import get_project_root

            cfg = _yaml.safe_load(
                (get_project_root() / "config" / "voice_sense.yaml").read_text(encoding="utf-8")
            ) or {}
            enabled = (cfg.get("web_voice") or {}).get("voiceprint_enabled")
            _VP_DISABLED_CACHE = (enabled is False)
    except Exception:
        _VP_DISABLED_CACHE = False
    return _VP_DISABLED_CACHE


_VP_DISABLED_CACHE = None




def playback_provider() -> WebVoiceHub:
    """播放端口（voice/ports）的提供方：发声线经它找到会话侧。"""
    return get_web_voice_hub()


# 发声线（voice_output）只认播放端口（voice/ports），不 import 本模块。本模块导入即自绑；
# 网关进程入口会再显式绑一次（gateway/main.py::_bind_playback_port），不靠"恰好第一次导入"。
bind_playback_port(playback_provider)
