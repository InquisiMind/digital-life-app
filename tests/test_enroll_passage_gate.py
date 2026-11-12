"""注册语段外话语不入档（2026-11-12 根修锁定）。

注册=读 _ENROLL_TEXT。开场白/抱怨混进锚点会成为毒锚：10:13 实证
「哎，又要重新录一下声纹」入为首锚后，用户正常朗读句 sim=0.405 被
0.60 质量闸整场误杀（体感=声纹录制 BUG）。_reads_passage 是判定口。
"""
from infrastructure.perception.web_voice import _reads_passage


def test_offpassage_remark_rejected():
    """开场白（点按钮后的随口话）不算读语段。"""
    assert not _reads_passage("哎，又要重新录一下声纹。嗯。")


def test_offpassage_grumble_rejected():
    """与语段无关的抱怨不算读语段。"""
    assert not _reads_passage("妈的，怎么又不行了。")


def test_passage_line_accepted():
    """语段原句（含夹杂感叹）算读语段——「说话比打字更轻松」是原文第三行。"""
    assert _reads_passage("说话比打字更轻松，妈的，不行。")
    assert _reads_passage("今天天气不错，适合出门走一走。")


def test_asr_noise_tolerated():
    """ASR 听错个别字/数字变体不卡进度（宽松阈值的设计意图）。"""
    assert _reads_passage("今天天气不错，适合出门走一走嘛。")
    assert _reads_passage("我每天早上九点起床，先喝一杯温水。")


def test_short_interjection_rejected():
    """超短语气词不参与判定。"""
    assert not _reads_passage("嗯")
    assert not _reads_passage("")
    assert not _reads_passage(None)
