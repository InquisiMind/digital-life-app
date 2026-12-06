"""语音核心（2026-12-06 语音栈重构）。

旧实现在 `web_voice.py`（一个 4000 行的会话类，所有判定与状态揉在一起）。
本包按"事实层 + 判定门"重建：

  facts.py    事实层——只记不判：采集时间轴上的人声区间、播放区间、转写、提交
  shadow.py   B1 影子对账（临时）——壳上报的播放区间 vs 现行"在播"近似

B2 从 `../web_voice.py` 搬进来的"不改逻辑"部分（判定仍在会话类，零行为变化）：
  settings.py        调参常量与前端设置表的唯一家（原散在模块常量 / 类常量）
  transcript.py      转写队列 UtteranceBuffer（原样迁入）
  ns.py              降噪剥离判据 DenoiseGate（原内联在会话类）
  stream.py          云端流的纯算术：预滚容量、帧能量、回放起点
  silent.py          静默期策略：条目分段、触发句归一、唤醒汇总、自动静默判据
  gates/deliver.py   成句交付门（原样迁入，读会话上的时间锚）
  ports.py           播放端口——发声线与会话侧之间唯一的接缝

后续批次在此落地：发言权（floor）、打断门、插话失败门、回声、云端流开合，
以及发声线（分段/合成/发送/播放）。引擎适配器不搬家：
`../volc_sauc.py`（ASR）、`../vad.py`、`../local_speech.py`、
`../voiceprint.py`、`../speaker_registry.py`。

方向约束：本包运行时不 import `web_voice` / `voice_output` / domain 层
（`gates/deliver.py` 的会话类型只在 TYPE_CHECKING 下引用）。
"""
