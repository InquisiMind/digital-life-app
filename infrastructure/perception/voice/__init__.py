"""语音核心（2026-12-06 语音栈重构）。

旧实现在 `web_voice.py`（一个 4000 行的会话类，所有判定与状态揉在一起）。
本包按"事实层 + 判定门"重建：

  facts.py    事实层——只记不判：采集时间轴上的人声区间、播放区间、转写、提交

B2 从 `../web_voice.py` 搬进来的"不改逻辑"部分（判定仍在会话类，零行为变化）：
  settings.py        调参常量与前端设置表的唯一家（原散在模块常量 / 类常量）
  transcript.py      转写队列 UtteranceBuffer（原样迁入）
  ns.py              降噪剥离判据 DenoiseGate（原内联在会话类）
  stream.py          云端流的纯算术：预滚容量、帧能量、回放起点
  silent.py          静默期策略：条目分段、触发句归一、唤醒汇总、自动静默判据
  gates/deliver.py   成句交付门（原样迁入，读会话上的时间锚）
  ports.py           播放端口——发声线与会话侧之间唯一的接缝

B3 判定门（三档开关 web_voice.gates：legacy 纯旧行为 / shadow 旧门执行+新门记账 /
floor 新门接管；核心只出判决，动作由会话适配器执行）：
  floor.py            发言权——"现在轮到谁说话"的唯一定义（无人 / 对方 / 小满）
  core.py             判定核心：事实 + 发言权同一把锁；一个会话一个
  keywords.py         喊停词（内建、零门槛）与叫停指令词表
  gates/interrupt.py  打断门：对方从小满手里拿到发言权 → 停；喊停零门槛；一个话轮一次
  gates/speak.py      插话失败门：小满要开口那一刻，发言权在对方 → 不播；听到声音没出字 → 等一会
  gates/echo.py       回声：与在播 / 刚播完的文案逐字重合 = 既不算发言权也不交付
  gates/stream.py     云端流开合门：回复进行中不关流；关流 = 无待播无在播 + 对方静默 + 转写收口
  shadow.py           影子对账（临时）——B1 播放区间对账 + B3 新旧门分歧账

后续批次在此落地：发声线（分段/合成/发送/播放）。引擎适配器不搬家：
`../volc_sauc.py`（ASR）、`../vad.py`、`../local_speech.py`、
`../voiceprint.py`、`../speaker_registry.py`。

方向约束：本包运行时不 import `web_voice` / `voice_output` / domain 层
（`gates/deliver.py` 的会话类型只在 TYPE_CHECKING 下引用）。
"""
