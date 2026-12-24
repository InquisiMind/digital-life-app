"""Structured configuration workflow for the employee console."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from application.contracts import UseCaseResult
from infrastructure.config import (
    get_app_persona_path,
    get_app_skills_dir,
    get_instance_config_path,
    get_instance_env_path,
    get_project_root,
    get_runtime_home,
    get_runtime_memories_dir,
    get_runtime_state_db_path,
    get_system_config_path,
)


@dataclass(frozen=True)
class ConfigField:
    key: str
    label: str
    section: str
    source: str
    value_type: str = "string"
    path: str | None = None
    default: Any = ""
    secret: bool = False
    restart_required: bool = True
    readonly: bool = False
    options: tuple[str, ...] = ()
    # select 选项的展示文案（值 → 标签）；缺省时前端直接显示值
    option_labels: tuple[tuple[str, str], ...] = ()
    description: str = ""


SECTION_META: dict[str, dict[str, str]] = {
    "appearance": {"label": "外观", "description": "全局配色方案：气泡/选中态/氛围动效统一派生。"},
    "employee":  {"label": "实例身份", "description": "数字员工身份。"},
    "computer":  {"label": "电脑控制", "description": "TA 控制这台电脑的系统能力：总闸 + 权限状态。"},
    "model":     {"label": "模型配置", "description": "主模型 + Provider + API Key。"},
    "feishu":    {"label": "飞书通道", "description": "飞书凭证。改动后需重启网关。"},
    "wechat":    {"label": "微信通道", "description": "ClawBot 凭证。仅私聊。点扫码登录自动获取 Token。"},
    "behavior":  {"label": "群聊行为", "description": "注意关键词 / Owner——与通道无关，是数字生命的行为策略。"},
    "runtime":   {"label": "运行节律", "description": "心跳、token 上限。"},
    "tasks":     {"label": "任务执行策略", "description": "最大轮数、思考深度。"},
    "perception": {"label": "感知系统", "description": "快捷键触发录屏录音，视觉模型理解后注入事件。需授予辅助功能/屏幕录制/麦克风权限。改动后需重启网关。"},
    "voice":     {"label": "语音对话", "description": "网页全双工语音控制台（/voice）的豆包（火山）凭据：流式听写(ASR)与语音合成(TTS)共用同一应用授权。保存后下一次语音会话生效，无需重启。"},
    "security":  {"label": "安全", "description": "工具授权与越权防护：助手默认只能写自己的工作区，出地盘需要你授权。"},
    "social":    {"label": "社交接管范围", "description": "飞书全接管的群聊白名单/黑名单。控制数字生命以你的身份拉取哪些群的消息（隐私边界）。改动后下一轮拉取生效。"},
}


FIELDS: tuple[ConfigField, ...] = (
    # ════════════ 实例身份 ════════════
    ConfigField("display_name", "显示名称", "employee", "yaml", path="display_name", description="实例身份名（chat_stream「我自己」/ 前端实例标签 / 日志前缀）。"),

    # ════════════ 模型配置 ════════════
    # 主模型五件（name/provider/api_mode/base_url/LLM_API_KEY）的 FIELDS 条目已删
    # （2026-11-10 zhp 合体改造：系统注册供应商+模型走 app_config_routes 专用路由
    # 写 local.yaml custom_providers/default_*；实例只做「跟随默认/显式选用」，
    # 不再经 employee config 管线——双入口必漂移）
    ConfigField(
        "model.vision", "Vision 模型", "model", "yaml", path="model.vision",
        default="glm-5.3-flash",
        description="sense_image 工具使用的视觉模型。glm-5.3-flash 本身具备视觉能力"
                    "（与对话模型同端点同 Key）；也可换 glm-4.6v / glm-5v-turbo 等专用视觉模型。",
    ),
    ConfigField(
        "model.summary", "摘要模型", "model", "yaml", path="model.summary",
        description="记忆固化等辅助调用的模型名（只换名字，同端点同 Key）。留空 = 与主模型一致。",
    ),
    # 向量三件=记忆引擎的系统能力（2026-11-10 zhp 收口）：落 config/local.yaml
    # model 段，引擎 load_runtime_config 的机器层自动读到；实例 secrets.env 残留
    # 旧 EMBEDDING_API_KEY 行优先级更高（env>yaml），迁移时已清
    ConfigField(
        "model.embeddings", "向量模型", "model", "sysyaml", path="model.embeddings",
        default="embedding-3",
        description="记忆语义召回的 embedding 模型（独立计费）。切换后需删实例 memories/memory_vectors.db 重新索引。",
    ),
    ConfigField(
        "model.embeddings_base_url", "向量端点", "model", "sysyaml", path="model.embeddings_base_url",
        default="https://open.bigmodel.cn/api/paas/v4/embeddings",
        description="embedding API endpoint（开放平台独立计费）。",
    ),
    ConfigField(
        "EMBEDDING_API_KEY", "向量 API Key", "model", "sysyaml", path="model.embeddings_api_key", secret=True,
        description="embedding 专用 Key（独立计费账户，不沿用主 Key）。留空保存 = 保留当前值。",
    ),

    # ════════════ 飞书通道（固定展示，不依赖动态检测）════════════
    # ConfigField.key 是前端逻辑标识符（保持稳定便于 baseline 比对），
    # field.path 才是 yaml 落盘的真实路径。所有通道字段统一收敛到
    # channels.<type>.<field>，与 registry/adapter 读取侧一致。
    ConfigField(
        "messenger.app_id", "飞书 App ID", "feishu", "yaml", path="channels.feishu.app_id",
        description="飞书自建应用 App ID（cli_xxx）。",
    ),
    ConfigField(
        "FEISHU_APP_SECRET", "飞书 App Secret", "feishu", "env", secret=True,
        description="飞书 App Secret（敏感）。留空保存 = 保留当前值。",
    ),
    ConfigField(
        "messenger.feishu_domain", "飞书域名", "feishu", "yaml", path="channels.feishu.feishu_domain",
        default="https://open.feishu.cn",
        description="国内 open.feishu.cn / 国际 open.larksuite.com。",
    ),

    # ════════════ 微信通道（固定展示）════════════
    ConfigField(
        "messenger.wechat_domain", "微信 API 域名", "wechat", "yaml", path="channels.wechat.domain",
        default="https://ilinkai.weixin.qq.com",
        description="ClawBot iLink API 域名。",
    ),
    ConfigField(
        "WECHAT_BOT_TOKEN", "ClawBot Token", "wechat", "env", secret=True,
        description="ClawBot 扫码登录后自动写入。留空 = 未开通微信。",
    ),

    # ════════════ 群聊行为（与通道无关，是实例行为）════════════
    ConfigField(
        "group_chat.attention_keywords", "群聊关键词（立即响应）", "behavior", "yaml", "array",
        path="group_chat.attention_keywords",
        description="含这些词的群消息立即响应。其余群消息走 30s 累积窗口。",
    ),
    ConfigField(
        "group_chat.owner_names", "群聊 Owner（立即响应）", "behavior", "yaml", "array",
        path="group_chat.owner_names",
        description="这些人发言立即响应。",
    ),

    # ════════════ 运行时 ════════════
    ConfigField("L4_TICK_INTERVAL", "心跳间隔（秒）", "runtime", "env", "number", default=60),
    ConfigField(
        "DIGITAL_LIFE_STALE_RUNNING_SECONDS", "Stale RUNNING 判定阈值（秒）", "runtime", "env", "number",
        default=1800,
        description="cron 判定 wake 是否还活着的时间窗。仅在 wake 既无进程内标志、又无近期 turn 心跳时回退 BLOCKED。",
    ),
    ConfigField(
        "DIGITAL_LIFE_WAKE_ZOMBIE_SECONDS", "僵尸 wake 抢占阈值（秒）", "runtime", "env", "number",
        default=600,
        description="wake 占用 instance lock 超过此值视为僵尸，允许新 wake 抢占。必须小于 Stale RUNNING 阈值。",
    ),
    ConfigField("DIGITAL_LIFE_TOKEN_HOURLY_LIMIT", "Token 小时上限", "runtime", "env", "number", default=50000000),
    ConfigField("DIGITAL_LIFE_TOKEN_DAILY_LIMIT", "Token 日上限", "runtime", "env", "number", default=50000000),

    # ════════════ LLM 超时 / 重试 ════════════
    ConfigField(
        "DIGITAL_LIFE_API_READ_TIMEOUT", "LLM read 超时（秒）", "runtime", "env", "number", default=180,
        description="单次 LLM 调用等待响应的最长时间。GLM 长推理调高可减少无谓重试。",
    ),
    ConfigField(
        "DIGITAL_LIFE_LLM_CALL_MAX_DURATION", "单次 LLM 调用总时长上限（秒）", "runtime", "env", "number", default=240,
        description="含全部重试的 wall-clock 预算。耗尽即抛出，让事件级退避接管。必须低于 Stale 阈值 / 僵尸阈值。",
    ),
    ConfigField(
        "DIGITAL_LIFE_LLM_MAX_NET_RETRIES", "网络错误重试上限", "runtime", "env", "number", default=3,
        description="timeout/conn reset 等网络错误的指数退避重试次数（10/20/40s）。",
    ),
    ConfigField(
        "DIGITAL_LIFE_LLM_MAX_429_RETRIES", "429 限流重试上限", "runtime", "env", "number", default=3,
        description="429 限流的指数退避重试次数（5/10/20s，优先尊重 Retry-After）。",
    ),

    # ════════════ 任务策略 ════════════
    ConfigField("agent.max_turns", "最大执行轮数", "tasks", "yaml", "number", path="agent.max_turns", default=90),
    ConfigField(
        "agent.reasoning_depth", "思考深度", "tasks", "yaml", "select",
        path="agent.reasoning_depth", default="standard",
        options=("quick", "standard", "deep"),
        option_labels=(("quick", "快答"), ("standard", "标准"), ("deep", "深思")),
        restart_required=False,
        description=(
            "这个人的基本思考深度，每次模型调用都按它（快答 / 标准 / 深思）。"
            "厂商档位由模型家族声明：GLM 直连 low / high / xhigh。改完下次唤醒生效。"
        ),
    ),
    # 慢工具让路（spec 008 第二步的设置页开关）：只管开不开；宽限、上限这些仍走配置文件。
    ConfigField(
        "response_policy.tool_yield", "慢工具让路", "tasks", "yaml", "boolean",
        path="response_policy.tool_yield.enabled", default=True, restart_required=False,
        description=(
            "TA 在等一个慢工具（比如一条长命令）时你开口，工具转到后台继续跑、先回应你，"
            "跑完把结果带回来。还需要这个实例配了「有人叫」的事件清单"
            "（response_policy.preempt_kinds）才生效。改完下次唤醒生效。"
        ),
    ),

    # ════════════ 感知系统（feature 003-perception）════════════
    ConfigField(
        "perception.enabled", "启用感知", "perception", "yaml", "boolean",
        path="perception.enabled", default=False,
        description="开启后，本实例启动时自动拉起快捷键 daemon。首次需在 macOS 授予辅助功能/屏幕录制/麦克风权限。",
    ),
    # perception.hotkey 快捷键字段已删（2026-11-10 zhp："删除这个东西"）——
    # 管理面不再暴露；运行时走 perception/config.py 默认值兜底，功能链路未动
    ConfigField(
        "perception.vision_model", "视觉模型", "perception", "yaml",
        path="perception.vision_model", default="glm-4.6v",
        description="理解录屏画面的视觉模型。glm-4.6v / glm-5v-turbo。",
    ),
    ConfigField(
        "perception.frame_fps", "抽帧帧率", "perception", "yaml", "number",
        path="perception.frame_fps", default=2.0,
        description="录屏抽帧频率（帧/秒）。2 即每秒 2 帧，录屏画面变化慢，够用且省体积。",
    ),
    ConfigField(
        "perception.max_capture_seconds", "最大录制时长（秒）", "perception", "yaml", "number",
        path="perception.max_capture_seconds", default=120,
        description="单次录制最长秒数。超时自动结束并处理。",
    ),
    ConfigField(
        "perception.context_recent_turns", "视觉上下文轮数", "perception", "yaml", "number",
        path="perception.context_recent_turns", default=5,
        description="视觉模型带的主意识最近对话轮数（背景）。0 = 无背景纯看画面。",
    ),
    ConfigField(
        "perception.tts_enabled", "语音回复", "perception", "yaml", "boolean",
        path="perception.tts_enabled", default=True,
        description="语音回复总闸（右上角喇叭同源）。键缺失=开（2026-12-01 zhp 拍板，与运行时 is_tts_enabled 同口径）。",
    ),
    ConfigField(
        "perception.tts_voice", "TTS 语音", "perception", "yaml",
        path="perception.tts_voice", default="Reed",
        description="按 agent 覆盖保留位（实例 app.yaml；当前无 UI 写入面）。日常配置走系统级 voice.tts_voice（设置语音 tab）——实例未配置音色时全局生效。",
    ),
    ConfigField(
        "perception.tts_rate", "TTS 语速", "perception", "yaml",
        path="perception.tts_rate", default="+0%",
        description="语速调整，如 +10% 稍快 / -10% 稍慢（仅 edge-tts 声生效，macOS 声暂不支持）。",
    ),
    ConfigField(
        "perception.tts_pitch", "TTS 音调", "perception", "yaml",
        path="perception.tts_pitch", default="+0Hz",
        description="音调调整，如 +15Hz 略尖 / -10Hz 略沉（仅 edge-tts 声生效，macOS 声暂不支持）。",
    ),
    ConfigField(
        "perception.wake_words", "唤醒词", "perception", "yaml", "array",
        path="perception.wake_words", default=[],
        description="语音唤醒词列表（持续监听模式用）。填入实例名及 ASR 变体，如 zero/Zero/塞罗/吉洛。系统自动识别并路由到本实例。",
    ),

    # ════════════ 语音对话（网页全双工控制台 /voice）════════════
    # 三档框架（2026-11-07 zhp 定案）：最简（系统合成 0 下载）/ 开源版（免费
    # 好用）/ API 版（豆包=推荐极致）。TTS 与 ASR 两卡独立选档不耦合；选豆包
    # API 档的两卡共用同一把单钥匙（perception.doubao.api_key，2026-12-12
    # zhp 单钥匙收口：两件套 app_id/access_token 退役）。运行时由
    # voice_output._doubao_tts3_key（TTS3/ASR/热词同一解析口）读取。
    ConfigField(
        "voice.asr_provider", "ASR 引擎", "voice", "sysyaml",
        path="perception.stream_asr.provider", default="volc_sauc",
        restart_required=False,
        options=("volc_sauc", "sensevoice"),
        option_labels=(("volc_sauc", "API 版 · 豆包（推荐 · 极致）"),
                       ("sensevoice", "开源版 · 本地 SenseVoice（免费）")),
        description="声音转写引擎：豆包 API（实时流式，需凭据）或本地开源 SenseVoice（免费，说完整段转写，需下载 229MB 模型）。",
    ),
    ConfigField(
        "voice.doubao_api_key", "豆包 API Key", "voice", "sysyaml", secret=True,
        path="perception.doubao.api_key",
        restart_required=False,
        description="豆包（火山）单串 API Key（敏感，X-Api-Key 一把通吃 TTS 3.0 / 云端听写 / 热词——2026-12-12 单钥匙收口，两件套退役）。留空保存 = 保留当前值。系统级凭据（config/local.yaml，唯一归属：语音凭据不按实例配），换号后保存即对新语音会话生效。",
    ),
    ConfigField(
        "voice.tts_voice", "TTS 音色", "voice", "sysyaml",
        path="perception.tts_voice", default="",
        description="TTS 音色（系统级：实例未配置音色时全局生效——2026-11-11 zhp 拍板，实例前端无音色配置面）。doubao:音色ID（豆包2.0 云端，如 doubao:zh_female_vv_uranus_bigtts）、macOS 声（say:Tingting，本地稳定快）或 vits:2（开源本地）。实例 app.yaml 的 perception.tts_voice 仍可按 agent 覆盖（保留位，当前无 UI 写入面）。",
    ),
    ConfigField(
        "voice.barge_in_scope", "打断范围", "voice", "sysyaml",
        path="perception.barge_in_scope", default="user",
        restart_required=False,
        options=("user", "registered", "anyone"),
        option_labels=(("user", "仅我"), ("registered", "已注册声纹"), ("anyone", "任何人")),
        description="谁的话能打断小满正在播报的声音。仅我 / 已注册声纹（旧叫法，现在同「仅我」）= 靠声音认：用「说话人标注（声纹）」里标过「是我」的句子建的「我的声音」，小满正说话时有人开口就边说边判，是我（或判不了）才停，别人不停、但照常记录和转交；要先开着「说话人标注」并标够 4 句「是我」，否则和「任何人」一样。喊停词、叫停词、叫她的名字不受这道门管，谁说都停。任何人=不判声纹（回声防线仍在文本层）。",
    ),
    # 上行留底（asr_tap.py 读同一片叶子）：此前是排障期手工建的临时开关文件
    # + 6 小时滚动清理——2026-12-16 zhp 定为系统设置里的常驻开关；2026-12-24
    # zhp 补定保留期：留底只留 2 天，过期由 retention_gc 定时删。
    ConfigField(
        "voice.asr_tap", "上行音频留底", "voice", "sysyaml", "boolean",
        path="perception.stream_asr.tap", default=False,
        restart_required=False,
        description="把送去云端识别的音频（回声消除之后、真正发上网络的那一路）原样录成 WAV，落在数据根 var/run/voice/asr_tap/，用来事后回放「当时听到的是什么」。系统级，对所有实例生效；对下一条云端流生效，无需重启。录下的文件保留 2 天，过期的自动删（2026-12-24 定）；云端流开着时每小时约 110MB，不用时请关掉。",
    ),
    # 话语存档（utterance_archive.py 读同一片叶子）：一句话一份音频 + 文字，接
    # 主窗口里的「是我 / 混 / 不是我」标注，后台每天出一张成绩单——只出数字，
    # 不改线上任何判断（2026-12-17 zhp「我只管标注，后台自动加工」）。
    # 保留期 2026-12-24 zhp 定：标过的音频永留（说话人标注拿它们当参考样本），
    # 没标的音频 1 天后删；文字和标注记录永不自动删。
    ConfigField(
        "voice.utterance_archive", "话语存档（标注用）", "voice", "sysyaml", "boolean",
        path="perception.stream_asr.archive", default=False,
        restart_required=False,
        description="把对话里听到的每一句话单独存成一份音频，配上文字，落在各实例的 data/perception/utterance_archive/，用来配合主窗口里的「是我 / 混 / 不是我」标注，后台每天算一张「按声音分不分得开」的成绩单。存的是麦克风里所有人的话，所以默认关。关着时标注照样能存，只是没有音频可算；对下一句话生效，无需重启。没标注的音频保留 1 天，标过的（说话人标注的参考样本）一直留着；文字和标注记录不会自动删。成绩单只给人看、不改线上的任何判断。",
    ),
    # 说话人标注（speaker_tag.py 读同一片叶子）：声纹关着时每句话自动标上是谁——
    # 是我标名字、不是标「其他说话人」，只标不拦（2026-12-18 zhp）。参考声音
    # 来自话语存档里标了「是我」的句子。
    ConfigField(
        "voice.speaker_tag", "说话人标注（声纹）", "voice", "sysyaml", "boolean",
        path="perception.stream_asr.speaker_tag", default=False,
        restart_required=False,
        description="对话记录里每句话自动标上是谁：是你说的标你的名字，不是你说的标「其他说话人」。只标是谁，不拦话——别人的话照常送给 TA。靠的是「话语存档」里你标过「是我」的句子：攒够 4 句才开始标，标 8 句左右更稳，离远说的也请标几句；新标一句，后面的话就用上，不用重启。判不了的句子（不到 1 秒，或还没攒够）仍显示「说话人」。对所有实例生效，从下一句话开始。",
    ),
    # 别人的话攒批（voice_batch.py 读同一片叶子）：「确定认不出」的旁人话先攒着，
    # 安静几秒 / 点名 / 换成认得出的人说话，再合成一个事件（2026-12-21 zhp
    # 「多句话能说在一起，避免形成多个事件」）。他、混、灰区、点名的话永不攒。
    ConfigField(
        "voice.batch_unknown", "别人的话攒批", "voice", "sysyaml", "boolean",
        path="perception.stream_asr.batch_unknown", default=False,
        restart_required=False,
        description="旁边的人连着聊天时，把「认不出是谁」的话先攒着，安静几秒或换成认识的人说话，再合成一条消息送出——不再一句一个事件。你自己的话、混着的话、像你的灰区话、点她名的话都不攒、照旧秒到。要开着「说话人标注（声纹）」才有判断依据，它关着时这项不起作用。对所有实例生效，从下一句话开始。",
    ),
    ConfigField(
        "computer.enabled", "电脑控制总闸", "computer", "sysyaml", "boolean",
        path="computer.enabled", default=True, restart_required=False,
        description="TA 控制这台电脑的系统能力总闸（config/local.yaml）。关 = 所有实例的电脑控制工具集整体下线（订了也不跑）。实例侧在场景工具集中按实例授予；执行类动作（点击/输入/按键/滚动）始终过安全闸（ask/strict 档弹授权卡）。",
    ),
    ConfigField(
        "appearance.theme_accent", "界面主题色", "appearance", "sysyaml",
        path="appearance.theme_accent", default="blue",
        options=["blue", "violet", "green", "amber", "graph", "sys"],
        option_labels=[("blue", "星野蓝"), ("violet", "暮紫"), ("green", "苔青"), ("amber", "暖橙"), ("graph", "石墨"), ("sys", "跟随系统")],
        description="全局配色方案：气泡/选中态/底色韵律/录音氛围统一派生；在线、异常等语义状态色恒定不随主题。跟随系统=读 macOS 强调色（壳侧接线前回退星野蓝）。",
    ),
    ConfigField(
        "appearance.theme", "界面深浅", "appearance", "sysyaml",
        path="appearance.theme", default="",
        options=["", "light", "dark"],
        option_labels=[("", "跟随系统"), ("light", "浅色"), ("dark", "深色")],
        description="深浅主题：跟随系统=按系统外观自动切换（默认）；浅色/深色=固定。与界面主题色同走配置持久化，壳重开不丢。",
    ),
    ConfigField(
        "security.policy", "安全策略", "security", "sysyaml",
        path="security.policy", default="loose",
        options=["loose", "ask", "strict"],
        option_labels=[("loose", "自主"), ("ask", "询问"), ("strict", "锁紧")],
        description="工具授权档位：自主=工作区内全自动（默认）；询问=执行/外发/元能力每次弹卡确认；锁紧=所有写入都确认。工作区外写入在任何档位都需要授权。",
    ),
    ConfigField(
        "security.allowed_paths", "已授权目录", "security", "yaml", "array",
        path="security.allowed_paths", default=[],
        description="助手可写入的工作区外目录（绝对路径）。对话内授权卡「永久允许该目录」会追加到这里，可随时删除撤销。",
    ),
    ConfigField(
        "social.takeover.mode", "接管范围模式", "social", "yaml",
        path="social.takeover.mode", default="all",
        options=["all", "allowlist", "blocklist"],
        description="飞书全接管的群聊范围：all=拉全部群（默认）；allowlist=只拉白名单里的群；blocklist=排除黑名单里的群。",
    ),
    ConfigField(
        "social.takeover.allowlist", "接管白名单", "social", "yaml", "array",
        path="social.takeover.allowlist", default=[],
        description="mode=allowlist 时生效。填群名或 chat_id（oc_ 开头），如：数字生命讨论群。只拉这些群的消息。",
    ),
    ConfigField(
        "social.takeover.blocklist", "接管黑名单", "social", "yaml", "array",
        path="social.takeover.blocklist", default=[],
        description="mode=blocklist 时生效。填群名或 chat_id。不拉这些群的消息（隐私排除，如家人群）。",
    ),
)


class ConfigCenterWorkflow:
    """Expose a product-level configuration registry instead of raw env files."""

    def config(self, employee_id: str | None = None) -> UseCaseResult:
        try:
            env_path = get_instance_env_path(employee_id)
            yaml_path = get_instance_config_path(employee_id)
            env = self._load_env(env_path)
            yaml_config = self._load_yaml(yaml_path)
            sys_config = self._load_yaml(get_system_config_path())
            sections = self._sections(env, yaml_config, employee_id, sys_config)
            return UseCaseResult({
                "sections": sections,
                "schema": [self._field_schema(field) for field in FIELDS],
                "paths": self._paths(employee_id),
                "config": self._legacy_runtime_policy(env, yaml_config),
            })
        except Exception as exc:
            return UseCaseResult({"error": str(exc)}, 500)

    def update_config(self, body: dict[str, Any], employee_id: str | None = None) -> UseCaseResult:
        try:
            if not isinstance(body, dict):
                return UseCaseResult({"error": "Invalid JSON body"}, 400)
            values = body.get("values") if isinstance(body.get("values"), dict) else body
            fields_by_key = {field.key: field for field in FIELDS}
            env_updates: dict[str, str | None] = {}
            yaml_updates: dict[str, Any] = {}
            sysyaml_updates: dict[str, Any] = {}

            for key, raw_value in values.items():
                field = fields_by_key.get(key)
                if not field or field.readonly:
                    continue
                if field.secret and (raw_value is None or str(raw_value).strip() == ""):
                    continue
                value = self._coerce_value(raw_value, field)
                if field.source == "env":
                    env_updates[field.key] = self._env_text(value, field)
                elif field.source == "yaml" and field.path:
                    yaml_updates[field.path] = value
                elif field.source == "sysyaml" and field.path:
                    # 系统级字段（2026-11-10 zhp 拍板：系统设置独立于实例）落
                    # config/local.yaml——与实例无关，切实例不影响
                    sysyaml_updates[field.path] = value

            # 显式用 employee_id 定位实例文件,避免依赖 ContextVar(middleware 可能未覆盖
            # 的内部调用方直调时会读到错实例)。
            env_path = get_instance_env_path(employee_id)
            yaml_path = get_instance_config_path(employee_id)
            if env_updates:
                self._write_env_updates(env_updates, env_path)
            if yaml_updates:
                self._write_yaml_updates(yaml_updates, yaml_path)
            if sysyaml_updates:
                self._write_sysyaml_updates(sysyaml_updates, get_system_config_path())
            return self.config(employee_id)
        except ValueError as exc:
            return UseCaseResult({"error": str(exc)}, 400)
        except Exception as exc:
            return UseCaseResult({"error": str(exc)}, 500)

    def _sections(self, env: dict[str, str], yaml_config: dict[str, Any], employee_id: str | None,
                  sys_config: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        grouped: dict[str, list[dict[str, Any]]] = {key: [] for key in SECTION_META}
        for field in FIELDS:
            if field.section not in grouped:
                grouped[field.section] = []
        for field in FIELDS:
            grouped[field.section].append(self._field_payload(field, env, yaml_config, sys_config or {}))
        return [
            {
                "key": key,
                "label": meta["label"],
                "description": meta.get("description", ""),
                "fields": grouped.get(key, []),
            }
            for key, meta in SECTION_META.items()
            if grouped.get(key)  # 只返回有字段的 section
        ]

    def _field_payload(self, field: ConfigField, env: dict[str, str], yaml_config: dict[str, Any],
                       sys_config: dict[str, Any] | None = None) -> dict[str, Any]:
        value, origin = self._field_value(field, env, yaml_config, sys_config or {})
        configured = self._is_configured(value)
        if field.secret:
            value = ""
        return {
            **self._field_schema(field),
            "value": value,
            "configured": configured,
            "origin": origin,
        }

    @staticmethod
    def _field_schema(field: ConfigField) -> dict[str, Any]:
        return {
            "key": field.key,
            "label": field.label,
            "section": field.section,
            "source": field.source,
            "type": field.value_type,
            "secret": field.secret,
            "restart_required": field.restart_required,
            "readonly": field.readonly,
            "options": list(field.options),
            "option_labels": dict(field.option_labels),
            "description": field.description,
        }

    def _field_value(self, field: ConfigField, env: dict[str, str], yaml_config: dict[str, Any],
                     sys_config: dict[str, Any] | None = None) -> tuple[Any, str]:
        # env 字段别名映射：新名 → 旧名（向后兼容旧 secrets.env 里的字段名）
        ENV_ALIASES = {
            "LLM_API_KEY": ["GLM_API_KEY"],   # 新名 LLM_API_KEY 兼容旧名 GLM_API_KEY
        }
        env_keys_to_try = [field.key] + ENV_ALIASES.get(field.key, [])

        if field.source == "env":
            for ek in env_keys_to_try:
                if ek in env:
                    return self._coerce_value(env[ek], field), "secrets.env"
            for ek in env_keys_to_try:
                if ek in os.environ:
                    return self._coerce_value(os.environ[ek], field), "process.env"
            return self._coerce_value(field.default, field), "default"
        if field.source == "yaml" and field.path:
            value = self._get_nested(yaml_config, field.path)
            if value is not None:
                return self._coerce_value(value, field), "app.yaml"
        if field.source == "sysyaml" and field.path:
            # 系统级字段读 config/local.yaml（2026-11-10 独立存储定案）
            value = self._get_nested(sys_config or {}, field.path)
            if value is not None:
                return self._coerce_value(value, field), "config/local.yaml"
        return self._coerce_value(field.default, field), "default"

    @staticmethod
    def _is_configured(value: Any) -> bool:
        if isinstance(value, bool):
            return True
        if isinstance(value, list):
            return len(value) > 0
        return value is not None and str(value).strip() != ""

    @staticmethod
    def _legacy_runtime_policy(env: dict[str, str], yaml_config: dict[str, Any]) -> dict[str, Any]:
        """Snapshot summary used by the status page. Mirrors fields that are
        actually consumed by the runtime (token gate, tick interval) so the
        displayed numbers reflect real behavior.
        历史快照里曾包含 VITALS_/DEBUG_ENERGY_RECOVERY_AMOUNT/L4_HEARTBEAT_HOURS
        等环境变量，但代码并不读它们——已于精简中一并删除（避免让用户以为改了会生效）。
        """
        def number(key: str, default: float) -> float:
            try:
                return float(env.get(key, default))
            except (TypeError, ValueError):
                return default

        return {
            "runtime": {
                "tick_interval": number("L4_TICK_INTERVAL", 60),
                "token_hourly_limit": number("DIGITAL_LIFE_TOKEN_HOURLY_LIMIT", 50_000_000),
                "token_daily_limit": number("DIGITAL_LIFE_TOKEN_DAILY_LIMIT", 50_000_000),
            },
            "agent": {
                "runtime_provider": env.get("DIGITAL_LIFE_RUNTIME_PROVIDER", "l4"),
                "max_turns": ConfigCenterWorkflow._get_nested(yaml_config, "agent.max_turns") or 90,
                "reasoning_depth": ConfigCenterWorkflow._get_nested(yaml_config, "agent.reasoning_depth") or "standard",
            },
        }

    @staticmethod
    def _load_env(path: Path) -> dict[str, str]:
        if not path.exists():
            return {}
        values: dict[str, str] = {}
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
        return values

    @staticmethod
    def _write_env_updates(updates: dict[str, str | None], path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        # 反向别名：新字段写入时也保留老 key（向后兼容已有 secrets.env）。
        # 如 LLM_API_KEY 写入时如果文件已有 GLM_API_KEY 行 → 替换它（不新增一列）。
        ENV_WRITE_ALIASES = {
            "LLM_API_KEY": "GLM_API_KEY",
        }
        pending = dict(updates)
        written: list[str] = []
        consumed_keys: set[str] = set()
        for raw in lines:
            stripped = raw.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                written.append(raw)
                continue
            key = stripped.split("=", 1)[0].strip()
            # 精确匹配
            if key in pending:
                value = pending.pop(key)
                consumed_keys.add(key)
                if value not in (None, ""):
                    written.append(f"{key}={value}")
                continue
            # 别名匹配：旧 key 在文件里，新字段在 pending
            for new_key, old_key in ENV_WRITE_ALIASES.items():
                if key == old_key and new_key in pending:
                    value = pending.pop(new_key)
                    consumed_keys.add(new_key)
                    if value not in (None, ""):
                        written.append(f"{old_key}={value}")  # 保留旧 key 名
                    break
            else:
                written.append(raw)
        for key, value in pending.items():
            if key in consumed_keys:
                continue
            if value not in (None, ""):
                written.append(f"{key}={value}")
        path.write_text("\n".join(written).rstrip() + "\n", encoding="utf-8")

    @staticmethod
    def _load_yaml(path: Path) -> dict[str, Any]:
        if not path.exists():
            return {}
        return yaml.safe_load(path.read_text(encoding="utf-8")) or {}

    @staticmethod
    def _write_yaml_updates(updates: dict[str, Any], path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = ConfigCenterWorkflow._load_yaml(path)
        for dotted, value in updates.items():
            ConfigCenterWorkflow._set_nested(raw, dotted, value)
        path.write_text(yaml.safe_dump(raw, sort_keys=False, allow_unicode=True), encoding="utf-8")

    @staticmethod
    def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
        """逐叶合并：override 的叶值胜，base 补齐 override 缺的子键。

        sysyaml 更新是稀疏的（一次只写几个叶子，如 perception.doubao.app_id），
        浅合并会把同级兄弟（如已存的 access_token）整块冲掉——2026-11-11 实锤
        的丢 token 事故第二根因。dict 递归，list/标量后者胜。"""
        merged = dict(base)
        for key, value in override.items():
            if (
                isinstance(value, dict)
                and isinstance(merged.get(key), dict)
            ):
                merged[key] = ConfigCenterWorkflow._deep_merge(merged[key], value)
            else:
                merged[key] = value
        return merged

    @staticmethod
    def _merge_named_lists(old: Any, new: Any) -> Any:
        """列表段逐项合并：按 item["name"] 同名胜、前段补缺、后段胜。

        custom_providers 是列表值段（2026-11-11 实锤）：整体替换会丢前段卡
        （老写入器年代残留的重复段里，前段可能是唯一有完整卡清单的副本）。"""
        if not (isinstance(old, list) and isinstance(new, list)):
            return new if new is not None else old
        out = list(old)
        idx: dict[str, int] = {}
        for k, item in enumerate(out):
            if isinstance(item, dict) and item.get("name"):
                idx.setdefault(str(item["name"]), k)
        for item in new:
            if isinstance(item, dict) and item.get("name") and str(item["name"]) in idx:
                out[idx[str(item["name"])]] = item
            else:
                out.append(item)
        return out

    @staticmethod
    def _write_sysyaml_updates(updates: dict[str, Any], path: Path) -> None:
        """系统级字段写 config/local.yaml——文本级顶层段替换，保注释。

        local.yaml 是人工注释+机器生成的混合文件（custom_providers 段头有
        说明注释），整文件 safe_dump 会抹光注释（2026-11-10 实锤）。按顶层
        键分段：段起于顶层键行（无缩进、非注释），止于下一个顶层键行或
        EOF（段间注释/空行属前段正文，未涉及段原文逐字保留）；涉及段
        load→改→dump 回填（段内注释随之丢失，与原实现一致）；新顶层键
        追加尾部；文件头注释恒置顶。

        涉及段与更新的合并走 _deep_merge（叶子级），否则稀疏更新会冲掉
        同级已存凭据（「留空保存=保留当前值」失真）。

        顶层键重复时收敛为一段（2026-11-11 实锤：旧实现段边界误记为
        [start, len(lines)]，除首个顶层键外全是空区间——每次保存把更新段
        整块追加到尾部，local.yaml 现场堆到 16 个 perception 段；且涉及段
        从空内容合并，已存 access_token 被静默抹掉，系统级豆包凭据残废、
        ASR 403）。收敛按 _deep_merge 折叠所有重复段（后段叶子胜、前段补
        缺=自愈旧写入器的丢键），段位置取首次出现。"""
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        key_line_idxs = [
            i for i, ln in enumerate(lines)
            if ln and not ln[0].isspace() and not ln.lstrip().startswith("#")
            and not ln.startswith(("- ", "-\t"))
        ]   # 顶格 `- ` 是块列表项不是键行（2026-11-11 实锤：custom_providers
        #     卡清单顶格书写时被当键行切碎段，一次无关保存即丢卡）
        # 一遍式分段+重复合并；file_head=首个键行前的注释/空行（无键行时为全文）
        file_head = lines[:key_line_idxs[0]] if key_line_idxs else list(lines)
        slots: list[dict[str, Any]] = []      # 保序：{key, content, raw_body}
        slot_by_key: dict[str, dict[str, Any]] = {}
        for si, start in enumerate(key_line_idxs):
            end = key_line_idxs[si + 1] if si + 1 < len(key_line_idxs) else len(lines)
            key = lines[start].split(":", 1)[0].strip()
            body = lines[start:end]
            # 段正文=键行之下的体（键行本身不进 safe_load，否则多套一层）。
            # 映射段与列表段都要认（custom_providers 的值是顶层列表，顶格
            # `- ` 书写——2026-11-11 实锤：只认 dict 会把它解析成空表丢卡）
            try:
                seg_yaml = yaml.safe_load("\n".join(lines[start + 1:end]))
            except Exception:
                seg_yaml = None
            seg_yaml = seg_yaml if isinstance(seg_yaml, (dict, list)) else {}
            slot = slot_by_key.get(key)
            if slot is None:
                slot = {"key": key, "content": seg_yaml, "raw_body": body, "dups": 1}
                slots.append(slot)
                slot_by_key[key] = slot
            else:
                # 重复顶层键：折叠内容（后段叶子胜、前段补缺）。未触碰段若
                # 有重复，回写改用折叠结果而非首段原文——否则后段叶子静默
                # 丢失（2026-11-11 实锤：供应商卡在后段，一次无关保存即丢）
                slot["dups"] += 1
                if isinstance(slot["content"], list) or isinstance(seg_yaml, list):
                    slot["content"] = ConfigCenterWorkflow._merge_named_lists(slot["content"], seg_yaml)
                else:
                    slot["content"] = ConfigCenterWorkflow._deep_merge(slot["content"], seg_yaml)
        touched: dict[str, dict[str, Any]] = {}
        for dotted, value in updates.items():
            top, rest = dotted.split(".", 1)
            touched.setdefault(top, {})
            ConfigCenterWorkflow._set_nested(touched[top], rest, value)
        out: list[str] = list(file_head)
        for slot in slots:
            top = slot["key"]
            if top in touched:
                if isinstance(slot["content"], dict):
                    merged = ConfigCenterWorkflow._deep_merge(slot["content"], touched[top])
                else:
                    merged = touched[top]
                out.extend(yaml.safe_dump({top: merged}, sort_keys=False, allow_unicode=True)
                           .rstrip("\n").splitlines())
            elif slot.get("dups", 1) > 1:
                # 有重复段的未触碰键：回写折叠结果（自愈语义对未触碰键同样成立）
                out.extend(yaml.safe_dump({top: slot["content"]}, sort_keys=False, allow_unicode=True)
                           .rstrip("\n").splitlines())
            else:
                out.extend(slot["raw_body"])
        for top in touched:   # 新顶层键追加尾部
            if top not in slot_by_key:
                if out and out[-1].strip():
                    out.append("")
                out.extend(yaml.safe_dump({top: touched[top]}, sort_keys=False, allow_unicode=True)
                           .rstrip("\n").splitlines())
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(out).rstrip("\n") + "\n", encoding="utf-8")

    @staticmethod
    def _get_nested(data: dict[str, Any], dotted: str) -> Any:
        current: Any = data
        for part in dotted.split("."):
            if not isinstance(current, dict) or part not in current:
                return None
            current = current[part]
        return current

    @staticmethod
    def _set_nested(data: dict[str, Any], dotted: str, value: Any) -> None:
        current = data
        parts = dotted.split(".")
        for part in parts[:-1]:
            next_value = current.get(part)
            if not isinstance(next_value, dict):
                next_value = {}
                current[part] = next_value
            current = next_value
        current[parts[-1]] = value

    @staticmethod
    def _coerce_value(value: Any, field: ConfigField) -> Any:
        if field.value_type == "array":
            if value is None or value == "":
                return []
            if isinstance(value, list):
                return [str(v).strip() for v in value if str(v).strip()]
            text = str(value)
            try:
                parsed = yaml.safe_load(text)
            except yaml.YAMLError as exc:
                raise ValueError(f"{field.label} must be a YAML array: {exc}") from exc
            if parsed is None:
                return []
            if not isinstance(parsed, list):
                raise ValueError(f"{field.label} must be a list")
            return [str(v).strip() for v in parsed if str(v).strip()]
        if field.value_type == "boolean":
            if isinstance(value, bool):
                return value
            text = str(value).strip().lower()
            if text in {"1", "true", "yes", "on"}:
                return True
            if text in {"0", "false", "no", "off"}:
                return False
            raise ValueError(f"{field.label} must be boolean")
        if field.value_type == "number":
            if value in (None, ""):
                return field.default
            number = float(value)
            return int(number) if number.is_integer() else number
        return "" if value is None else str(value).strip()

    @staticmethod
    def _env_text(value: Any, field: ConfigField) -> str:
        if field.value_type == "boolean":
            return "true" if bool(value) else "false"
        return str(value).strip()

    @staticmethod
    def _paths(employee_id: str | None) -> dict[str, str]:
        return {
            "project_root": str(get_project_root()),
            "runtime_home": str(get_runtime_home()),
            "config_path": str(get_instance_config_path(employee_id)),
            "env_path": str(get_instance_env_path(employee_id)),
            "system_config_path": str(get_system_config_path()),
            "state_db": str(get_runtime_state_db_path()),
            "memories_dir": str(get_runtime_memories_dir()),
            "persona_path": str(get_app_persona_path(employee_id)),
            "skills_dir": str(get_app_skills_dir(employee_id)),
        }


__all__ = ["ConfigCenterWorkflow"]
