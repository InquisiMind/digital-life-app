"""audio_sense：仅保留 kws.py（KWS 待机唤醒设计预留，见 wake-word-kws-standby）。

capture/router/service/voice_session 管线已随 B6 终清删除（12-06 重构计划）：
master 级持续感知 DORMANT 且被 12-03 架构塌缩（一个常听静默层）取代；
恢复 KWS 唤醒时按新设计从 kws.py 重建，不复活本管线。
"""
