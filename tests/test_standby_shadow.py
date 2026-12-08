"""值守 KWS 影子测试（2026-12-09 ASR 降级第一步：shadow 只记日志零行为改变）。

覆盖：keywords 文件生成（拼音 token/声韵切分/零声母/token 校验剔除/
去重/单字剔除/空表 None）、模型目录解析（env 覆盖/缺失降级/子目录发现）、
StandbyShadow 降级（无模型 no-op 不炸）、喂流命中（fake 检测器 + 日志
断言）、env 开关闸、唤醒词单一来源解析。

keywords 格式对照官方：小爱同学 → `x iǎo ài t óng x ué @小爱同学`
（ài 零声母整节一个 token）。
"""
from __future__ import annotations

import numpy as np
import pytest
import yaml

# 仿真模型 token 表：含 小满/小白/小爱同学 全部所需 token
_TOKENS = """<blk> 0
<sos/eos> 1
<unk> 2
b 3
g 4
m 5
t 6
x 7
u 8
uai 9
an 10
iao 11
ong 12
ue 13
ài 14
ǎn 15
ái 16
iǎo 17
ó 18
ǔé 19
"""


def _tokens_file(tmp_path):
    p = tmp_path / "tokens.txt"
    p.write_text(_TOKENS, encoding="utf-8")
    return p


# ── keywords 文件生成 ─────────────────────────────────────────────────────

def test_keywords_file_pinyin_tokens(tmp_path):
    """小满/小白 → 声母+带调韵母 token 序（对照官方 keywords.txt 同构）。"""
    from infrastructure.perception.audio_sense.standby import keywords_file_for
    p = keywords_file_for(["小满", "小白"], tmp_path / "kw.txt",
                          tokens_file=_tokens_file(tmp_path))
    assert p.read_text(encoding="utf-8").strip().splitlines() == [
        "x iǎo m ǎn @小满",
        "x iǎo b ái @小白",
    ]


def test_keywords_file_zero_initial_syllable(tmp_path):
    """零声母（爱 ài）整节一个 token——与官方 小爱同学 行同构。"""
    from infrastructure.perception.audio_sense.standby import keywords_file_for
    p = keywords_file_for(["小爱"], tmp_path / "kw.txt",
                          tokens_file=_tokens_file(tmp_path))
    assert p.read_text(encoding="utf-8").strip().splitlines() == [
        "x iǎo ài @小爱"]


def test_keywords_file_dedupe_and_single_char(tmp_path):
    from infrastructure.perception.audio_sense.standby import keywords_file_for
    p = keywords_file_for(["小满", "小满", "喂"], tmp_path / "kw.txt",
                          tokens_file=_tokens_file(tmp_path))
    assert p.read_text(encoding="utf-8").strip().splitlines() == ["x iǎo m ǎn @小满"]


def test_keywords_file_token_missing_dropped(tmp_path):
    """token 不在模型表 → 该词剔除（宁缺毋滥，坏行会让 KWS 起不来）。"""
    from infrastructure.perception.audio_sense.standby import keywords_file_for
    p = keywords_file_for(["小满", "小朦"], tmp_path / "kw.txt",
                          tokens_file=_tokens_file(tmp_path))
    assert p is not None
    text = p.read_text(encoding="utf-8")
    assert "@小满" in text and "@小朦" not in text   # 朦 m+ěng 缺 token


def test_keywords_file_empty_or_unreadable_tokens(tmp_path):
    from infrastructure.perception.audio_sense.standby import keywords_file_for
    assert keywords_file_for([], tmp_path / "kw.txt",
                             tokens_file=_tokens_file(tmp_path)) is None
    assert keywords_file_for(["小满"], tmp_path / "kw.txt",
                             tokens_file=tmp_path / "nope.txt") is None


# ── 模型目录解析 ──────────────────────────────────────────────────────────

def test_model_dir_env_override(tmp_path, monkeypatch):
    from infrastructure.perception.audio_sense import standby
    model = tmp_path / "kws-model"
    model.mkdir()
    (model / "tokens.txt").write_text("x", encoding="utf-8")
    monkeypatch.setenv("DIGITAL_LIFE_KWS_MODEL_DIR", str(model))
    assert standby.default_model_dir() == model


def test_model_dir_missing_none(tmp_path, monkeypatch):
    from infrastructure.perception.audio_sense import standby
    monkeypatch.setenv("DIGITAL_LIFE_KWS_MODEL_DIR", str(tmp_path / "nope"))
    assert standby.default_model_dir() is None


def test_model_dir_discover_subdir(tmp_path, monkeypatch):
    """models/kws/<模型子目录> 惯例：首个含 tokens.txt 的子目录。"""
    from infrastructure.perception.audio_sense import standby
    import infrastructure.config as cfg
    monkeypatch.delenv("DIGITAL_LIFE_KWS_MODEL_DIR", raising=False)
    m = tmp_path / "models" / "kws" / "sherpa-onnx-kws-zipformer-wenetspeech"
    m.mkdir(parents=True)
    (m / "tokens.txt").write_text("x", encoding="utf-8")
    monkeypatch.setattr(cfg, "get_project_root", lambda: tmp_path)
    assert standby.default_model_dir() == m


# ── 唤醒词单一来源解析 ────────────────────────────────────────────────────

def test_resolve_wake_words_single_source(tmp_path, monkeypatch):
    """走 voice_router.instance_keywords_from_config（display_name+wake_words）。"""
    from infrastructure.perception.audio_sense import standby
    import infrastructure.config as cfg

    cfg_file = tmp_path / "app.yaml"
    cfg_file.write_text(yaml.safe_dump({
        "display_name": "小满",
        "perception": {"wake_words": ["小白"]},
    }), encoding="utf-8")
    monkeypatch.setattr(cfg, "get_instance_app_config_path", lambda iid: cfg_file)
    assert standby.resolve_wake_words("iid-x") == ["小满", "小白"]


# ── StandbyShadow 降级与喂流 ──────────────────────────────────────────────

def test_shadow_degrades_without_model(tmp_path, monkeypatch):
    from infrastructure.perception.audio_sense.standby import StandbyShadow
    monkeypatch.setenv("DIGITAL_LIFE_KWS_MODEL_DIR", str(tmp_path / "nope"))
    sb = StandbyShadow("iid-abcdef00")
    assert sb.available is False
    sb.feed(b"\x00\x00" * 160)   # no-op 不炸
    assert sb.hits == 0


class _FakeKWS:
    instances = []

    def __init__(self, model_dir, keywords_file, **kw):
        self.model_dir = model_dir
        self.keywords_file = keywords_file
        self.fed = []
        self.next_hit = None
        _FakeKWS.instances.append(self)

    def feed(self, pcm):
        self.fed.append(pcm)
        hit = self.next_hit
        self.next_hit = None
        return hit


@pytest.fixture
def fake_kws(tmp_path, monkeypatch):
    """可用的假模型环境：KWS 实现换成 _FakeKWS，tokens/app.yaml 指向临时件。"""
    import infrastructure.perception.audio_sense.kws as kws_mod
    import infrastructure.config as cfg

    model = tmp_path / "m"
    model.mkdir()
    _tokens_file(model.parent)  # 生成 tmp_path/tokens.txt
    (model / "tokens.txt").write_text(_TOKENS, encoding="utf-8")
    monkeypatch.setenv("DIGITAL_LIFE_KWS_MODEL_DIR", str(model))
    monkeypatch.setattr(kws_mod, "SherpaOnnxKWS", _FakeKWS)
    cfg_file = tmp_path / "app.yaml"
    cfg_file.write_text(yaml.safe_dump({
        "display_name": "小满",
        "perception": {"wake_words": ["小白"]},
    }), encoding="utf-8")
    monkeypatch.setattr(cfg, "get_instance_app_config_path", lambda iid: cfg_file)
    yield


def test_shadow_feeds_and_logs_hit(fake_kws, caplog):
    from infrastructure.perception.audio_sense.standby import StandbyShadow
    caplog.set_level("INFO", logger="infrastructure.perception.audio_sense.standby")
    _FakeKWS.instances.clear()

    sb = StandbyShadow("iid-abcdef00")
    assert sb.available is True
    pcm = (np.ones(1600, dtype=np.int16) * 100).tobytes()
    sb.feed(pcm)
    fake = _FakeKWS.instances[-1]
    assert len(fake.fed) == 1
    assert fake.keywords_file.read_text(encoding="utf-8").strip().splitlines() == [
        "x iǎo m ǎn @小满", "x iǎo b ái @小白"]

    fake.next_hit = type("H", (), {"keyword": "小满"})()
    sb.feed(pcm)
    assert sb.hits == 1
    assert any("kws shadow: hit" in r.message for r in caplog.records)


def test_shadow_feed_error_suppressed_once(fake_kws, caplog):
    """喂流异常只记一次、绝不外抛（影子绝不炸主链）。"""
    from infrastructure.perception.audio_sense.standby import StandbyShadow
    caplog.set_level("INFO", logger="infrastructure.perception.audio_sense.standby")
    _FakeKWS.instances.clear()

    sb = StandbyShadow("iid-abcdef00")
    fake = _FakeKWS.instances[-1]

    def boom(_pcm):
        raise RuntimeError("onnx exploded")
    fake.feed = boom
    sb.feed(b"\x00\x00" * 160)
    sb.feed(b"\x00\x00" * 160)   # 第二次不再刷日志
    errs = [r for r in caplog.records if "feed error" in r.message]
    assert len(errs) == 1


def test_env_gate_off(monkeypatch, tmp_path):
    from infrastructure.perception.audio_sense.standby import build_standby_shadow
    monkeypatch.setenv("DIGITAL_LIFE_KWS_SHADOW", "0")
    assert build_standby_shadow("iid-x") is None
    monkeypatch.setenv("DIGITAL_LIFE_KWS_SHADOW", "1")
    monkeypatch.setenv("DIGITAL_LIFE_KWS_MODEL_DIR", str(tmp_path / "nope"))
    sb = build_standby_shadow("iid-x")
    assert sb is not None and sb.available is False   # 开了但没模型=降级实体
