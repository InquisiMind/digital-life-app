"""语音调参常量的唯一家（2026-12-06 语音栈重构 B2）。

此前同一个参数散在三处：web_voice 的模块常量、WebVoiceSession 的类常量、
环境变量读取口——每个补丁各加各的，换音色/语速后"谁在用哪份"说不清。
这里只放数值、表，以及只依赖这些表的取数函数；读取时机与判定逻辑不在这
（判定门读这里，不再自己养锚）。

按用途分段：时间窗 / 缓冲容量 / 唤醒分流门阈值 / 前端设置表。
"""
from __future__ import annotations

import sys
from typing import Any

# ── 时间窗（秒）──────────────────────────────────────────────────────────
# 下同 5 套"在播"近似与若干判定窗共用；发言权模型落地后（B3/B4）逐项清偿。

# TTS 标记视为新鲜的窗口（秒）：超过即当作残留（worker 崩溃没清）
TTS_MARKER_MAX_AGE_S = 30.0

# 能量门控的说话态余晖（秒）：人声过门槛后这么久内的静音帧照常喂 ASR
# （断句需要句尾静音），持续安静超时才回拦截态挡杂音
SPEAK_HOLD_S = 8.0
# 云端流静默断流阈值（2026-11-08 zhp"静音也烧 ASR token"）：豆包时长版按
# 送入音频计费——真说话 1~2h/天仅 1~2 元，挂一天聆听的 24 元里 ~95% 是
# 静音烧的（门控已挡帧，但流常驻+4s 合成保活帧照发=照计费）。静默超此值
# 主动 finish；下个人声命中再重开（preroll 补句头）。10s>句间自然停顿
# （3~5s 不断流免重开握手），也 >说完落句（definite ~1s 到）的安全线。
STREAM_IDLE_CLOSE_S = 10.0
# 抢话扣住硬上限（2026-12-06 zhp「未播放」实弹落地）：扣住超此时长强制
# 补播。背景源（游戏解说）持续人声把 hold 判定灌满——23:58 实测扣 43s
# 才等来换气，10:33 起 release_ready 也永难满足=段无限滞留界面全「未播
# 放」。宁可限量盖、不可无限哑。TTS_HOLD_CAP_S 环境变量可调，0=禁用上限。
TTS_HOLD_CAP_S_DEFAULT = 8.0
REPLAY_MARGIN_B = 38400   # 重开回放往人声锚前多喂的字节（1.2s×32B/ms，盖 VAD 触发延迟）

# TTS 下发→播完的回声活动窗（2026-11-05 壳模式播放回报缺失的近似）：
# 段播放典型 2-8s，取 9s；每段下发刷新，误拒由 coverage≥0.6+≥6 字双条件兜底
TTS_SENT_ECHO_WINDOW_S = 9.0

# 假打断恢复宽限（秒）：覆盖率级 barge-in 停播后，这么长时间内没有
# 后续人声文本（新 partial 字 / 新确认句）= 误判 → 续播被打断的剩余段。
# 停止指令（"停"）和白字即停不进入恢复——真人意图明确，续播是灾难。
RECOVERY_GRACE_S = 2.5

# 非本终断端点窗（2026-11-05 zhp 定稿语义）：声学静默（能量门最后开启
# 时刻起算）达到此窗且稳定转写已落 → 立即提交。业界 endpoint 的 min 侧
# 量级（0.8s）；与豆包 definite 回传并行，不再串行等待。
# 投递信号的发音停顿阈值（2026-11-06 zhp 终版公式）：全部不稳定转写
# 变成稳定后，且发音停顿累计 1s → 立即投递。固定值——稳定转写滞后于
# 发音，双条件与门自然吸收滞后，无需随语长伸缩。（zhp 实测零重复后
# 从 1.5s 下调——响应更快）
DELIVERY_PAUSE_S = 1.0            # 投递静默闸（无 definite 兜底档，2026-11-05 定稿）
DELIVERY_PAUSE_CONFIRMED_S = 0.5  # 全定稿档（2026-11-06 zhp：definite=豆包已判停顿，重复等待减半）
# ASR 停吐新字的投递触发线（2026-12-01 zhp 从 2.5s 下调 1.75s）：声学层被
# 杂音钉死时，字停即话完——这是停顿闸与稳定闸共用的兜底证据。正常 definite
# 延迟几百 ms，1.75s 仍有 2 倍余量；代价=噪音中句内停顿 1.75s 会提前拆段
# （分段投递本就支持，可恢复）。
ASR_IDLE_FLUSH_S = 1.75
UNCONFIRMED_STALL_S = 10.0        # 未确认内容（partial）的停吐档（2026-12-10）：
#                                  definite 迟到时 1.75s 兜底会腰斩成句——12-10
#                                  16:53 实弹：服务器 8s 不出 definite，兜底把
#                                  天气句腰斩交付（5605），definite 到后尾巴
#                                  入队粘到下一句=「重复转写」。分层后未确认
#                                  内容只认定稿、深静默（DEEP_VOICE_QUIET_S，
#                                  说话人明确停嘴=11-02 终断链路）或长兜底
#                                  （真死 36s 事故形态的 backstop，2026-11-05）；
#                                  观察到的 definite 迟到极值 8~9.4s，10s 留余量。
DEEP_VOICE_QUIET_S = 2.8          # 说话人深静默档（终断窗 1.6 + 未定稿宽限 1.2 同参，
#                                  2026-11-02 深静默分层）：未确认内容在说话人
#                                  停嘴这么久后可交付（吵闹环境确认句缺席，
#                                  宁交尾巴不丢话轮）——definite 迟到期间的句内
#                                  换气（0.25~2s）不够这条线，不腰斩。

SILENT_AUTO_S = 90.0         # 模型多久没说话自动进入静默期（11-10 zhp 60s；11-29 zhp 180s；12-07 zhp 调回 90s）
SILENT_SUMMARY_MAX = 1000    # 背景正文上限，超出省略前序（省略只作用于背景）
SILENT_RECENT_GAP_S = 3.0    # 2026-11-07 zhp：相邻间隔 >3s 的归「背景」，
                                  # ≤3s 连着触发句的归「当前情况」（进唤醒气泡）
SILENT_ENTRY_TTL_S = 7200.0  # 静默收集条目时效（12-07 zhp）：超 2 小时直接丢弃——
                                  # Mac 睡眠很久后唤醒，睡前的收集不该以「背景」
                                  # 身份进场（模型会把旧账当刚发生的事接话）
# 对话惯性余温窗（2026-12-03 zhp 语音 lane）：快速通道活动后 8s 内的投递
# 保持快速道——TTS 播放中/刚播完、紧跟着的补充句都算「对话中」；窗一过=
# 明显断了，交唤醒词判定。锚=max(模型出声锚, 最近快速道投递)
DIALOG_WARM_S = 8.0

ENROLL_NEED_S = 12.0   # 完成所需有效语音时长（秒）：全段读完约 25s，阈值留冗余
ENROLL_MAX_WAIT_S = 180.0   # 单次注册最长挂起（秒）：超时自动收口防占坑

# ── 发言权模型（2026-12-06 语音栈重构 B3）──────────────────────────────────
# 行为定义（zhp 拍板）：同一时刻最多一方有发言权——无人 / 对方 / 小满。
# 对方拿到的唯一定义=转写得出字；小满拿到=壳上报起播。判定门只读 voice/core
# 这一份事实，参数只在这里，不另养锚、不另开窗。

FLOOR_MIN_CHARS = 3     # 对方的转写满几字算拿到发言权；不满字数时看关键词
# 回声文本判据的长度资格（字）：出声中用严格档——短到 1 字的原文残段也算
# （「地点」类残响实锤）；只在播完后的尾巴窗里用主档——刚播完时的短字更
# 可能是真人在附和，≥6 字才够格当残段。
ECHO_PLAYING_MIN_CHARS = 1
ECHO_TAIL_MIN_CHARS = 6
# 播完之后回声残片还会迟到多久（秒）：窗内与已播文案逐字重合的转写=回声。
# 初值取保守档——B1 影子的 echo_tail 分布出来后按数据定稿。
ECHO_TAIL_S = 2.5
# 起播等待：小满要开口那一瞬听到声音但还没转出字，最多等这么久再判——
# 等到字按规则判，等不到就播。0=关（关掉后刚开口的半秒内小满会先冒一个
# 字再被打断）。
PLAY_WAIT_S = 1.0
# 「听到声音」的余量（秒）：人声刚停这么久内，转写可能还在路上。
HEARD_GRACE_S = 0.5
# 对方的话轮迟迟没有出队（异常路径）时，静默这么久后收回发言权。正常路径
# 出队即收回（停顿闸 0.5~1.75s），走不到这里。
FLOOR_STALE_S = 8.0
# 打断后收声闸的时效（秒）：发言权模型没有"假打断自动续播"，打断即确凿，
# 取现行句子级/喊停档（partial 级旧值 8s 是留给恢复判定窗的，此处不存在）。
INTERRUPT_CUT_TTL_S = 30.0

# 判定门模式：legacy=只用旧门（纯旧行为）；shadow=旧门照常执行、新门同步算
# 一遍只记账；floor=发言权模型的门接管判定。
GATES_MODES = ("legacy", "floor")   # shadow（影子先行）随 B6 终清退役：账本 FactsShadow 已删


def gates_mode(value: Any) -> str:
    """判定门模式归一；缺省/非法归 floor（floor 已实证上机，影子过渡已终）。

    由调用方对非法值告警。"""
    v = str(value or "").strip().lower()
    return v if v in GATES_MODES else "floor"

# ── 缓冲容量（字节 / 条）───────────────────────────────────────────────────

# 对话历史环形缓冲容量（hub 级，跨会话存活：页面刷新后对话流可恢复）
HISTORY_MAX_ITEMS = 200
PCM_RING_MAX = 16000 * 2 * 120  # 120 秒 16k/16bit/mono（声纹切片用录音环）

# ── 唤醒分流门阈值（睡着期「这个声音要不要唤醒云端」的标尺，判定在 _wake_gate_permits）──

ASR_GATE_PROMINENT = 2.0    # 突出：人声≥底噪×2 即开
ASR_GATE_MURKY = 1.4        # 糊声线：<×1.4 不开；之间放行（宁松勿紧）
ASR_GATE_QUIET_RMS = 300.0  # 底噪低于此≈安静屋：任何人声都算突出
# 近场响度线（12-03 静室实测）：低于此=远处/微弱声，不上云。幽灵带
# 0~150 / 近场真声带 346~1819（真机喊话校准前为初值，校准后调）。
ASR_GATE_NEAR_MIN = 250.0

# ── 前端设置表（候选、缺省档位）──────────────────────────────────────────
# 前端实时配置（2026-10-29 zhp：办公环境吵，敏感度/音色/模式要能随时调）──
# 档位化敏感度：low=办公吵（少误触发，容忍多等半句）/ mid=默认 / high=安静房间
# hold_s = 语末聚合窗口（成事件的停顿判定）：partial/确认句都会刷新计时，
# 停嘴超过窗口才封口成事件。2026-10-30 zhp："一句话还没说完就形成事件"——
# 旧值（0.6-1.2s）挡不住人说长句时的换气/想措辞停顿（1-2s 很常见），
# 全线加长：宁可晚 1 秒成事件，不要把半句话切出去。
SENSITIVITY_PRESETS: dict[str, dict[str, float]] = {
    "low":  dict(min_chars=5, imm_len=8, imm_cov=0.25, echo_cov=0.65, streak=2, hold_s=1.5),
    "mid":  dict(min_chars=2, imm_len=6, imm_cov=0.35, echo_cov=0.60, streak=2, hold_s=1.2),
    "high": dict(min_chars=2, imm_len=4, imm_cov=0.50, echo_cov=0.55, streak=2, hold_s=1.2),
}

# 音色候选（前端下拉框）：kokoro 神经声 / macOS 系统声。
# say 系声名仅 darwin 存在（2026-11-16 服务端化：Linux 部署上不露不可用项）
_SAY_ONLY_VOICES = {"Reed", "Tingting"}


_TTS_VOICE_CANDIDATES_FULL = [
    # 豆包（火山）2.0（2026-11-01 接入：doubao: 前缀路由，凭据在「语音对话」段）。
    # 注意资源↔音色同代：seed-tts-2.0 只配 *_uranus_bigtts；实测首包 ~0.4s
    {"value": "doubao:zh_female_vv_uranus_bigtts", "label": "Vivi·豆包2.0 女声（快·自然）"},
    {"value": "doubao:zh_female_xiaohe_uranus_bigtts", "label": "小何·豆包2.0 女声"},
    {"value": "doubao:zh_male_taocheng_uranus_bigtts", "label": "小天·豆包2.0 男声"},
    {"value": "zm_030", "label": "沉稳男声（Kokoro 本地）"},
    {"value": "zm_014", "label": "清朗男声（Kokoro 本地）"},
    {"value": "zf_001", "label": "自然女声（Kokoro 本地）"},
    {"value": "zf_017", "label": "温柔女声（Kokoro 本地）"},
    {"value": "vox:cs_lora_refmix", "label": "Yoolee 参考混声（VoxCPM2 内网 48k）"},
    {"value": "zh-CN-YunxiNeural", "label": "云希（edge 云端 · 当前 403 不可用）"},
    {"value": "Reed", "label": "系统男声（say）"},
    {"value": "Tingting", "label": "系统女声（say）"},
]


def voice_candidates_for(platform: str) -> list[dict[str, str]]:
    """按平台过滤音色候选：say 系声名只在 darwin 存在，别处不露不可用项。"""
    return [
        v for v in _TTS_VOICE_CANDIDATES_FULL
        if platform == "darwin" or v["value"] not in _SAY_ONLY_VOICES
    ]


TTS_VOICE_CANDIDATES = voice_candidates_for(sys.platform)

TTS_RATE_CANDIDATES = ["+0%", "+15%", "+25%", "-15%", "-30%"]

DEFAULT_SETTINGS: dict[str, Any] = {
    "ambient": True,            # 挂机收音（回复是判断题）
    "tts_voice": "",            # 空=用实例 app.yaml 的配置
    "tts_rate": "+0%",          # 语速（edge/kokoro 生效）
    "barge_sensitivity": "mid", # low/mid/high/custom
    "mode_note": "",            # 空=内置模式提示词
    # 自定义灵敏度（barge_sensitivity=custom 时生效）
    "sens_min_chars": 2,        # partial 参与判定的最小字数
    "sens_imm_len": 6,          # 立即停播的最小字数
    "sens_imm_cov": 0.35,       # 立即停播的覆盖率上限（低于它=明显不是回声）
    "sens_echo_cov": 0.60,      # 回声判定阈值（高于它=当回声丢）
    "sens_hold_s": 2.0,         # 断句聚合窗口（秒）：停嘴超过它才成事件（2026-10-30 0.8→2.0，挡换气/想措辞停顿）
    "sens_energy_gate_db": -45.0,  # 能量门控（dBFS）：低于它的帧不喂 ASR（挡杂音）；-69=关闭。余晖 SPEAK_HOLD_S=8s 内静音照放行保断句
    # "说完"判定阈值（2026-11-01 定稿）：沉默 ≥ 它 → is_done。快节奏一问一答 2s、
    # 松散场景 4-5s；与断句窗正交（断句管成事件快慢，这个管 agent 敢不敢接话）
    "done_silence_s": 3.0,
    # 注意力（2026-11-02 zhp"listen 关注谁"）：user=只听注册用户（未识别句
    # 不进对话，喊实例名放行）；anyone=所有人放行（旧行为）
    "attention": "user",
    # 多人区分（2026-11-11 zhp 测试功能，默认关）：未知声纹临时聚类，陌生人
    # 各自标「未知·甲/乙/丙」——几个人说话一目了然
    "vp_cluster": False,
    # 打断资格（2026-12-05 zhp「开口/3字即断」定调收敛）：
    # interrupt_mode: onset（缺省）=非回声开口达 interrupt_min_chars 字即断，
    #   断得坚决不预约自动续播；command=11-01 指令式（仅指令词/点名，
    #   streak 平衡+假打断自动恢复），配置可回退。
    # interrupt_words: 叫停词表（含即触发，definite 级哨兵共用）。非空=完全
    #   接管（所见即所得）；空=内置表（等一下/稍等/慢着/打断一下…）。喊停
    #   快路（停/闭嘴/别说了…）独立于本表，零门槛恒开。注意含即触发语义：
    #   配「好」会把「你好」也判成打断——要裸字自己权衡。
    "interrupt_mode": "onset",
    "interrupt_min_chars": 3,
    "interrupt_words": [],
    # 播报中开放式打断总闸：缺省 True=转写 ≥3 字非回声即断（zhp 2026-12-05
    # 晚拍板「保留转写几个字打断，核心是回声消除」——打断逻辑不替声学层
    # 背锅，回声根修归壳 AEC3 参考链修复换装）。白天保守档（False）是回声
    # 未修期的临时让位，现为逃生舱：换装后回声若再现可临时 false 兜底。
    # 回声防线仍三道恒在：partial 入口残段闸（coverage≥0.5 丢）+资格闸回声
    # 窗口+白字即停的回声窗判定。双讲转写不受此闸影响（照常进对话）。
    "interrupt_playback_open": True,
    # 判定门模式（2026-12-06 语音栈重构 B3）：legacy / floor，见 GATES_MODES。
    # shadow（影子先行）随 B6 终清退役。旧门相关键（interrupt_mode 等）在
    # floor 模式下不再参与判定。
    "gates": "floor",
}
