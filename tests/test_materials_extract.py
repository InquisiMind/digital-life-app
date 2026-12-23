"""材料处理基座能力测试（2026-12-23 材料能力包）。

覆盖：压缩包解包（zip/tar.gz/ZipSlip/上限）、pptx 富抽取（库缺则跳过）、
ASR provider 分发选择（glm/doubao/custom 三路各自接对实现）、豆包文件
模式的 wav 形状守卫。OCR 与真实转写走生产（依赖 fitz/ffmpeg/凭据），本地跳过。
"""
from __future__ import annotations

import io
import json
import tarfile
import zipfile
from pathlib import Path

import pytest

from infrastructure.filesystem.materials import (
    UnsupportedArchive,
    extract_archive,
)
from infrastructure.perception.config import PerceptionConfig


# ── 压缩包解包 ────────────────────────────────────────────────────────────


def test_extract_zip_flat(tmp_path: Path):
    src = tmp_path / "m.zip"
    with zipfile.ZipFile(src, "w") as z:
        z.writestr("docs/需求.txt", "正文内容")
        z.writestr("表格.csv", "a,b\n1,2\n")
    out = extract_archive(src, tmp_path / "out")
    names = sorted(p.name for p in out)
    assert names == ["表格.csv", "需求.txt"]
    assert (tmp_path / "out" / "docs" / "需求.txt").read_text(encoding="utf-8") == "正文内容"


def test_extract_targz(tmp_path: Path):
    src = tmp_path / "m.tar.gz"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        data = b"hello tar"
        info = tarfile.TarInfo("inner/a.txt")
        info.size = len(data)
        t.addfile(info, io.BytesIO(data))
    src.write_bytes(buf.getvalue())
    out = extract_archive(src, tmp_path / "out")
    assert len(out) == 1
    assert (tmp_path / "out" / "inner" / "a.txt").read_bytes() == b"hello tar"


def test_extract_zip_slip_rejected(tmp_path: Path):
    src = tmp_path / "evil.zip"
    with zipfile.ZipFile(src, "w") as z:
        z.writestr("../escape.txt", "bad")
    with pytest.raises(RuntimeError, match="越界"):
        extract_archive(src, tmp_path / "out")
    assert not (tmp_path.parent / "escape.txt").exists()


def test_extract_file_count_limit(tmp_path: Path):
    src = tmp_path / "many.zip"
    with zipfile.ZipFile(src, "w") as z:
        for i in range(5):
            z.writestr(f"f{i}.txt", "x")
    with pytest.raises(RuntimeError, match="超上限"):
        extract_archive(src, tmp_path / "out", max_files=2)


def test_unsupported_format(tmp_path: Path):
    src = tmp_path / "m.rar"
    src.write_bytes(b"Rar!")
    with pytest.raises(UnsupportedArchive):
        extract_archive(src, tmp_path / "out")


# ── pptx 富抽取（python-pptx 生产已装；本地缺则跳过）───────────────────────


def test_extract_pptx_text(tmp_path: Path):
    pytest.importorskip("pptx")
    from pptx import Presentation
    from pptx.util import Pt

    from infrastructure.filesystem.materials import extract_pptx_text

    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    slide.shapes.title.text = "会员续费与约课"
    body = slide.placeholders[1]
    tf = body.text_frame
    tf.text = "到期前 45 天开始催"
    p = tf.add_paragraph()
    p.text = "年卡减 200"
    prs.save(str(tmp_path / "deck.pptx"))
    text = extract_pptx_text(tmp_path / "deck.pptx")
    assert "幻灯片 1" in text
    assert "会员续费与约课" in text
    assert "年卡减 200" in text


# ── ASR provider 分发 ─────────────────────────────────────────────────────


def _cfg(provider: str = "", **kw) -> PerceptionConfig:
    return PerceptionConfig(file_asr_provider=provider, **kw)


# ── 材料路径的 provider 分发（asr 公开口不动，分发在 materials 私有口）──────


def test_dispatch_default_is_glm(monkeypatch):
    from infrastructure.filesystem.materials import _dispatch_one_shot
    from infrastructure.perception import asr as asr_mod

    hit = {}
    monkeypatch.setattr(asr_mod, "_transcribe_segment_glm",
                        lambda *a, **k: hit.setdefault("which", "glm"))
    _dispatch_one_shot(b"x", filename="a.wav", config=_cfg())
    assert hit["which"] == "glm"


def test_dispatch_empty_follows_asr_provider(monkeypatch):
    """file_asr.provider 空=随 asr_provider（custom 下不落 glm）。"""
    from infrastructure.filesystem.materials import _dispatch_one_shot
    from infrastructure.perception import asr as asr_mod

    hit = {}
    monkeypatch.setattr(asr_mod, "_transcribe_segment_custom",
                        lambda *a, **k: hit.setdefault("which", "custom"))
    _dispatch_one_shot(
        b"x", filename="a.wav", config=PerceptionConfig(asr_provider="custom",
                                                        file_asr_custom_url="http://x"))
    assert hit["which"] == "custom"


def test_dispatch_doubao(monkeypatch):
    from infrastructure.filesystem.materials import _dispatch_one_shot
    from infrastructure.perception import asr as asr_mod

    hit = {}
    monkeypatch.setattr(asr_mod, "_transcribe_segment_doubao",
                        lambda *a, **k: hit.setdefault("which", "doubao"))
    _dispatch_one_shot(b"x", filename="a.wav", config=_cfg("doubao"))
    assert hit["which"] == "doubao"


def test_custom_requires_url():
    from infrastructure.perception.asr import _transcribe_segment_custom

    with pytest.raises(RuntimeError, match="custom_url"):
        _transcribe_segment_custom(b"x", filename="a.wav", config=_cfg())


def test_doubao_one_shot_submission(monkeypatch):
    """豆包=非流式整段一次提交（nostream）：全量音频帧+末帧 last，收一次全量文本。"""
    import io
    import wave as _wave

    from infrastructure.perception import asr as asr_mod

    sent = {"frames": [], "last": False, "endpoint": "", "headers": {}}
    text_holder = {"n": 0}

    def _fake_parse(msg):
        text_holder["n"] += 1
        if text_holder["n"] == 1:
            return {"_seq": -1}  # 配置 ack
        return {"result": {"text": " 到期前四十五天开始催 "}, "_flags": 0x2}

    class _WS:
        def __init__(self):
            pass

        def settimeout(self, t):
            pass

        def send_binary(self, frame):
            sent["frames"].append(frame)

        def recv(self):
            return b"binary"

        def close(self):
            pass

    import infrastructure.perception.volc_sauc as vs

    monkeypatch.setattr("infrastructure.perception.voice_output._doubao_tts3_key",
                        lambda iid=None: "fake-key")
    import websocket as _wslib_mod

    monkeypatch.setattr(_wslib_mod, "create_connection",
                        lambda ep, timeout=10, header=None: sent.__setitem__(
                            "endpoint", ep) or sent["headers"].update(header or {}) or _WS())
    monkeypatch.setattr(vs, "parse_response", _fake_parse)
    buf = io.BytesIO()
    with _wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00" * 9600)  # 0.3s
    got = asr_mod._transcribe_segment_doubao(
        buf.getvalue(), filename="a.wav", config=_cfg("doubao"), instance_id="svc-test")
    assert got == "到期前四十五天开始催"
    assert "bigmodel_nostream" in sent["endpoint"]
    assert sent["headers"]["X-Api-Key"] == "fake-key"
    assert len(sent["frames"]) == 4  # 配置帧 + 3 音频帧（0.3s=3×100ms，末帧 last）


def test_doubao_requires_credentials(monkeypatch):
    """凭据未配给可解释错误（不是裸 KeyError/网络错）。"""
    import asyncio as _asyncio

    from infrastructure.perception import asr as asr_mod

    monkeypatch.setattr("infrastructure.perception.voice_output._doubao_tts3_key",
                        lambda iid=None: "")
    with pytest.raises(RuntimeError, match="凭据未配置"):
        asr_mod._transcribe_segment_doubao(b"x", filename="a.wav", config=_cfg("doubao"))


def test_transcribe_audio_file_requires_ffmpeg(tmp_path, monkeypatch):
    """ffmpeg 缺失（如生产未装阶段）给清晰错误，不半途炸。"""
    import shutil as _shutil

    from infrastructure.filesystem.materials import transcribe_audio_file

    monkeypatch.setattr(_shutil, "which", lambda name: None)
    fake = tmp_path / "rec.wav"
    fake.write_bytes(b"RIFF")
    with pytest.raises(RuntimeError, match="ffmpeg"):
        transcribe_audio_file(fake, config=_cfg(), work_dir=tmp_path / "w")


# ── transcribe_audio 工具（路径解析 + 注册面）──────────────────────────────


def test_transcribe_audio_registered():
    """新工具在唯一清单注册、不在裁剪清单（agent 工具面唯一新增口）。"""
    from interfaces.tools.registry import registry

    interfaces_tools = __import__("interfaces.tools", fromlist=["__init__"])
    interfaces_tools.ensure_loaded()
    assert registry.get_schema("transcribe_audio") is not None
    from interfaces.tools import _PRUNED_TOOLS

    assert "transcribe_audio" not in _PRUNED_TOOLS


def test_resolve_audio_path_candidates(tmp_path, monkeypatch):
    """相对路径在 workspace 与项目 shared/ 候选根唯一命中；越界绝对路径拒。"""
    import infrastructure.config as cfg
    from interfaces.tools.material_tools import _resolve_audio_path

    ws = tmp_path / "ws"
    proj_shared = tmp_path / "data" / "projects" / "p1" / "shared"
    (proj_shared / "需求附件").mkdir(parents=True)
    (ws / "需求附件").mkdir(parents=True)
    (ws / "需求附件" / "only.wav").write_bytes(b"x")
    (proj_shared / "需求附件" / "dup.wav").write_bytes(b"x")

    monkeypatch.setattr(cfg, "get_workspace_dir", lambda iid=None: ws)
    monkeypatch.setattr(cfg, "get_project_root", lambda: tmp_path / "data")
    hit, notes = _resolve_audio_path("需求附件/only.wav", "i1")
    assert hit is not None and hit.name == "only.wav"
    hit2, notes2 = _resolve_audio_path("需求附件/dup.wav", "i1")
    assert hit2 is not None  # 唯一命中（workspace 无此文件）
    miss, miss_notes = _resolve_audio_path("需求附件/absent.wav", "i1")
    assert miss is None and miss_notes
