"""语音核心（2026-12-06 语音栈重构）。

旧实现在 `web_voice.py`（一个 4000 行的会话类，所有判定与状态揉在一起）。
本包按"事实层 + 判定门"重建：

  facts.py    事实层——只记不判：采集时间轴上的人声区间、播放区间、转写、提交
  shadow.py   B1 影子对账（临时）——壳上报的播放区间 vs 现行"在播"近似

后续批次在此落地：发言权（floor）、打断门、插话失败门、回声、云端流开合、
成句交付门，以及发声线（分段/合成/发送/播放）。引擎适配器不搬家：
`../volc_sauc.py`（ASR）、`../vad.py`、`../local_speech.py`、
`../voiceprint.py`、`../speaker_registry.py`。

方向约束：本包不 import `web_voice` / `voice_output` / domain 层。
"""
