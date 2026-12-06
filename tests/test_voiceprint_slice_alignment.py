"""声纹切片与 definite bg/ed 坐标对齐单测（2026-11-14 两头抖根修）。

根因：definite bg/ed 的零点=流连接的音频起点，不是采集起点——懒流重开带
环账回放，零点随连接漂移；此前 _slice_sentence_pcm 按采集坐标系算（只减
环淘汰量），首次重开后全部句子错位：错回过去抓到本人早先真声=媒体声误纳
（sim 0.5x），抓到静音=本人误拒（0.34）。修法=每连接锚定零点（环绝对字
节）+所有喂入路径串行化（回放/预滚/活喂同锁，喂入顺序即时间轴）。
"""
from __future__ import annotations

from unittest.mock import patch

from infrastructure.perception.config import PerceptionConfig
from infrastructure.perception.voice import settings as voice_settings
from infrastructure.perception.web_voice import WebVoiceSession


class _FakeStream:
    def __init__(self):
        self.fed: list[bytes] = []
        self.started = False
        self.finished = False

    def start(self) -> bool:
        self.started = True
        return True

    def feed(self, data: bytes) -> None:
        self.fed.append(bytes(data))

    def finish(self) -> None:
        self.finished = True


def _session():
    cfg = PerceptionConfig()
    with patch.object(WebVoiceSession, "start", return_value=True):
        return WebVoiceSession("iid-slice-align", config=cfg,
                               push_client=lambda p: None)


def _pattern_ring(sess, total: int = 192000, dropped: int = 0) -> None:
    """确定性花纹环（byte i = i%251），便于按内容断言切片位置。"""
    sess._pcm_ring = bytearray(bytes([i % 251 for i in range(total)]))
    sess._pcm_dropped = dropped


def test_anchor_once_per_connection():
    """同连接多次喂入不重锚；换连接首批重锚。"""
    sess = _session()
    a, b = _FakeStream(), _FakeStream()
    sess._stream = a
    sess._note_stream_zero(100)
    sess._note_stream_zero(200)          # 同连接：不重锚
    assert sess._stream_zero_ring_byte == 100
    sess._stream = b
    sess._note_stream_zero(300)          # 换连接：重锚
    assert sess._stream_zero_ring_byte == 300


def test_slice_uses_stream_zero_not_capture_zero():
    """锚点≠0 时切片按连接零点对账（旧公式=按采集零点，正是两头抖根因）。"""
    sess = _session()
    _pattern_ring(sess)                  # 6s 环，dropped=0
    sess._stream = _FakeStream()
    sess._note_stream_zero(96000)        # 连接零点=环内 3s 处（回放起点）
    got = sess._slice_sentence_pcm(0, 2000)      # 流内 0~2s
    assert got == bytes(sess._pcm_ring[96000:160000])
    # 旧公式会切 ring[0:64000]——两者必须不同（锁定不回退旧坐标系）
    assert got != bytes(sess._pcm_ring[0:64000])


def test_slice_with_ring_eviction():
    """环已淘汰头部时：锚点（绝对字节）与淘汰量对冲，切片仍准。"""
    sess = _session()
    _pattern_ring(sess, total=192000, dropped=32000)   # 头部 1s 已淘汰
    sess._stream = _FakeStream()
    zero_abs = 32000 + 96000            # 连接零点在绝对字节 128000
    sess._note_stream_zero(zero_abs)
    got = sess._slice_sentence_pcm(0, 2000)            # 流内 0~2s = 绝对 128000~192000
    assert got == bytes(sess._pcm_ring[96000:160000])


def test_slice_none_without_anchor():
    """无已锚定连接 → None（调用方尾 2s 兜底；不再按采集坐标系瞎切）。"""
    sess = _session()
    _pattern_ring(sess)
    sess._stream_zero_ring_byte = None
    assert sess._slice_sentence_pcm(0, 2000) is None


def test_slice_evicted_returns_none():
    """句起点已被环淘汰（切片起点 <0）→ None，不越界。"""
    sess = _session()
    _pattern_ring(sess, total=192000, dropped=32000)
    sess._stream = _FakeStream()
    sess._note_stream_zero(32000)        # 零点在绝对 32000=环首
    got = sess._slice_sentence_pcm(0, 2000)   # 流内 0~2s = 绝对 32000~96000 → 相对 0~64000 ✓
    assert got == bytes(sess._pcm_ring[0:64000])
    # 零点挪到已淘汰区之前 → 负偏移 → None
    sess._stream = _FakeStream()
    sess._note_stream_zero(1000)         # 绝对 1000 < dropped 32000
    assert sess._slice_sentence_pcm(0, 2000) is None


def test_reopen_replay_anchors_connection_zero():
    """懒流重开走环账回放：回放起点=连接零点（真实 _reopen_stream 路径）。"""
    sess = _session()
    sess._cloud_lazy = True
    fake = _FakeStream()
    sess._new_cloud_stream = lambda: fake
    _pattern_ring(sess)                  # 6s 环
    sess._closed_onset_ring_pos = 108000  # 断流期人声锚（环内 3.375s）
    sess._preroll = bytearray()
    sess._reopen_stream()
    assert fake.started and sess._stream is fake
    start_b = 108000 - voice_settings.REPLAY_MARGIN_B   # 108000-38400=69600
    assert fake.fed and fake.fed[0] == bytes(sess._pcm_ring[start_b:])
    assert sess._stream_zero_ring_byte == start_b
    # 此连接的 definite 按锚切片
    got = sess._slice_sentence_pcm(0, 2000)
    assert got == bytes(sess._pcm_ring[start_b:start_b + 64000])


def test_reopen_prefeed_clears_stale_preroll():
    """防双喂：回放前清空既有 preroll（其内容视为回放区间重叠，不喂）。"""
    sess = _session()
    sess._cloud_lazy = True
    fake = _FakeStream()
    sess._new_cloud_stream = lambda: fake
    _pattern_ring(sess)
    sess._closed_onset_ring_pos = 108000
    sess._preroll = bytearray(b"\x07" * 16000)   # 回放前的旧 preroll
    sess._reopen_stream()
    assert sess._preroll == bytearray()          # 已清空
    assert len(fake.fed) == 1                    # 只有回放一批，旧 preroll 未喂
    start_b = 108000 - voice_settings.REPLAY_MARGIN_B
    assert fake.fed[0] == bytes(sess._pcm_ring[start_b:])


def test_reopen_drains_arrivals_during_replay():
    """回放网络发送期间到达的活帧：落 preroll → 紧接排水补喂（时间轴不断）。"""
    sess = _session()
    sess._cloud_lazy = True
    fake = _FakeStream()
    sess._new_cloud_stream = lambda: fake
    _pattern_ring(sess)
    sess._closed_onset_ring_pos = 108000
    sess._preroll = bytearray()
    orig_feed = fake.feed

    def feed_hook(data: bytes) -> None:
        orig_feed(data)
        if len(fake.fed) == 1:   # 回放喂入（网络发送）期间到达一帧
            sess._preroll.extend(b"\x07" * 16000)

    fake.feed = feed_hook
    sess._reopen_stream()
    # 排水发生在发布前、锁内：preroll 不残留，紧随回放喂入
    assert sess._preroll == bytearray()
    assert len(fake.fed) == 2
    assert fake.fed[1] == b"\x07" * 16000
