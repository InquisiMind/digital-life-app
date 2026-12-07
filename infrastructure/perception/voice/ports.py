"""发声线 ↔ 会话侧的接缝：播放端口（2026-12-06 语音栈重构 B2）。

发声线（voice_output）只认这个接口，不再 import 会话模块（web_voice）——
此前两边互相在函数里延迟 import 对方，约二十处，谁依赖谁说不清。

谁负责绑定：会话模块（web_voice）导入时把自己绑为端口提供方；会承载会话
或会发声的进程（master、实例 worker）在入口处再显式绑一次
（gateway/main.py::_bind_playback_port），不依赖"恰好第一次导入"。

未绑定 = 本进程没加载会话侧（不经网关入口的一次性进程）。此时端口是
_NoSession，结果与旧代码里"拿到一个没有会话的空 hub"相同：合成产物拿到
None，转而走跨进程投递交给 master 裁决。唯一差别在路径——空 hub 会先在
本进程查扬声器开关（关着就地丢），_NoSession 不查、一律交 master，关着时
同样会丢，只是多一跳。
"""
from __future__ import annotations

from typing import Any, Callable, Protocol


class PlaybackPort(Protocol):
    """会话侧向发声线提供的服务。"""

    def push_tts_audio(self, instance_id: str, wav_bytes: bytes, text: str,
                       seq: int = -1, t0: float = 0.0, reply_ts: float = 0.0) -> bool | None:
        """收货裁决点。True=已推页面；False=判定拒绝（丢弃）；None=本进程无该
        实例会话（调用方走跨进程兜底）。"""

    def push_tts_stream_start(self, instance_id: str, seq: int, text: str,
                              t0: float = 0.0, reply_ts: float = 0.0) -> "str | None":
        """流式段首片裁决（B4）。判定一次裁定整段，返回：
        "ok"=判定通过，后续分片逐片直发；"hold"=扣住（攒整段走旧扣住路，
        hold_tts_stream 收尾）；"drop"=判定拒绝（丢弃剩余分片）；
        None=本进程无该实例会话（调用方攒整段走跨进程兜底）。"""

    def push_tts_stream_data(self, instance_id: str, seq: int, pcm: bytes) -> bool:
        """已通过裁决的流式段：一片裸 PCM（24k/16bit/mono）直推页面。"""

    def push_tts_stream_end(self, instance_id: str, seq: int, ok: bool) -> bool:
        """流式段收尾：发结束标记（壳据此判定本段播完）。ok=False=合成中断，
        页面把半截段按失败收尾。"""

    def hold_tts_stream(self, instance_id: str, wav_bytes: bytes, text: str,
                        seq: int = -1, t0: float = 0.0, reply_ts: float = 0.0) -> bool:
        """扣住的流式段收尾：攒成的整段 WAV 按旧扣住路进 hold 队（语义不变）。"""

    def drop_tts_from(self, instance_id: str, ts: float) -> float:
        """设清空水位；返回生效水位。"""

    def stop_web_tts(self, instance_id: str = "") -> bool: ...

    def note_tts_timing(self, instance_id: str, key: str, seq: int = -1) -> None: ...

    def push_json_event(self, instance_id: str, msg: dict[str, Any]) -> None: ...


_provider: Callable[[], PlaybackPort] | None = None


def bind_playback_port(provider: Callable[[], PlaybackPort]) -> None:
    """由组装点调用：绑定"如何拿到播放端口"（每次调用时取，便于替换与测试）。"""
    global _provider
    _provider = provider


class _NoSession:
    """本进程没有会话侧时的端口。

    除 push_tts_audio 外与"一个没有会话的空 hub"逐项相同；push_tts_audio
    恒返回 None（空 hub 在扬声器关着时会就地返回 False，这里交给 master 去丢）。
    """

    def push_tts_audio(self, instance_id: str, wav_bytes: bytes, text: str,
                       seq: int = -1, t0: float = 0.0, reply_ts: float = 0.0) -> bool | None:
        return None                      # None=本进程无该实例会话 → 调用方走跨进程投递

    def push_tts_stream_start(self, instance_id: str, seq: int, text: str,
                              t0: float = 0.0, reply_ts: float = 0.0) -> str | None:
        return None                      # 无会话 → 调用方攒整段走跨进程兜底

    def push_tts_stream_data(self, instance_id: str, seq: int, pcm: bytes) -> bool:
        return False

    def push_tts_stream_end(self, instance_id: str, seq: int, ok: bool) -> bool:
        return False

    def hold_tts_stream(self, instance_id: str, wav_bytes: bytes, text: str,
                        seq: int = -1, t0: float = 0.0, reply_ts: float = 0.0) -> bool:
        return False

    def drop_tts_from(self, instance_id: str, ts: float) -> float:
        return ts if instance_id else 0.0

    def stop_web_tts(self, instance_id: str = "") -> bool:
        return False

    def note_tts_timing(self, instance_id: str, key: str, seq: int = -1) -> None:
        return None

    def push_json_event(self, instance_id: str, msg: dict[str, Any]) -> None:
        return None


_NO_SESSION = _NoSession()


def playback_port() -> PlaybackPort:
    """当前播放端口；未绑定时返回无会话端口。"""
    return _NO_SESSION if _provider is None else _provider()


def playback_port_bound() -> bool:
    """是否已绑定（自检与测试用）。"""
    return _provider is not None
