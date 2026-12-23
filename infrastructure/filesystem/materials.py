"""材料处理基座能力（2026-12-23 zhp 立项「给压缩包/录音/PDF，工具够不够」收口）。

解耦契约：本模块只提供纯能力函数，不认识任何业务（咨询/SRS/客户）；
业务上传路径（business 层）是薄消费方。四个能力：

  - extract_pptx_text(path)              pptx → 幻灯片文本+表格+演讲者备注
  - extract_archive(path, dest_dir)      zip/tar 解包（ZipSlip 防护+体积上限）
  - transcribe_audio_file(path, ...)     音频文件 → 文本（ffmpeg 切 30s → provider 分发）
  - ocr_pdf_via_vision(path, ...)        扫描件 PDF → fitz 渲染位图 → 视觉模型逐页转写

ASR provider 与凭据走 perception 配置体系（file_asr 段；glm=智谱 GLM ASR
HTTP｜doubao=火山豆包单钥匙·录音文件识别批式 HTTP｜custom=自定义远程端
点），本模块不藏凭据。OCR 走注入的 vision 回调（复用 sense_image 同一条
视觉链）。全部调用形态为**非实时**：一次性提交、等结果，不做流式回放
（2026-12-23 zhp 定调）。
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
from pathlib import Path

from infrastructure.platform_compat import hidden_console_kwargs

logger = logging.getLogger("digital_life.infrastructure.materials")

AUDIO_EXTS = (".mp3", ".wav", ".m4a", ".aac", ".amr", ".ogg", ".wma")
ARCHIVE_EXTS = (".zip", ".tar", ".tar.gz", ".tgz")

OCR_PAGE_PROMPT = (
    "这是一页扫描文档的图片。请完整转写页面上的全部文字内容，"
    "保持原有段落顺序；表格用竖线分隔单元格；没有文字则只回复（空白页）。"
)


class UnsupportedArchive(RuntimeError):
    """压缩格式暂不支持（rar/7z 等缺解压器）。"""


# ── pptx ──────────────────────────────────────────────────────────────────


def extract_pptx_text(path: str | Path) -> str:
    """pptx → 纯文本：每页文本框段落+表格行+演讲者备注。"""
    from pptx import Presentation

    prs = Presentation(str(path))
    parts: list[str] = []
    for idx, slide in enumerate(prs.slides, 1):
        chunks = [f"## 幻灯片 {idx}"]
        for shape in slide.shapes:
            if shape.has_text_frame:
                t = "\n".join(p.text for p in shape.text_frame.paragraphs
                              if p.text.strip())
                if t.strip():
                    chunks.append(t)
            if getattr(shape, "has_table", False):
                for row in shape.table.rows:
                    cells = [c.text.strip() for c in row.cells]
                    if any(cells):
                        chunks.append(" | ".join(cells))
        if slide.has_notes_slide:
            notes = slide.notes_slide.notes_text_frame.text or ""
            if notes.strip():
                chunks.append("（演讲者备注）" + notes.strip())
        if len(chunks) > 1:
            parts.append("\n".join(chunks))
    return "\n\n".join(parts)


# ── 压缩包 ────────────────────────────────────────────────────────────────


def extract_archive(path: str | Path, dest_dir: str | Path, *,
                    max_files: int = 200,
                    max_total_bytes: int = 512 * 1024 * 1024) -> list[Path]:
    """zip/tar 解包到 dest_dir，返回解出的常规文件列表（相对 dest_dir）。

    安全与体量：压缩包内路径越界（ZipSlip）拒收；文件数/总解压体积超上限
    拒绝（抛 RuntimeError）。rar/7z 缺解压器 → UnsupportedArchive。
    """
    name = Path(path).name.lower()
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    dest_resolved = str(dest.resolve()) + os.sep
    files: list[Path] = []
    total = 0

    def _safe(rel: str) -> Path:
        p = (dest / rel).resolve()
        if not (str(p) + os.sep).startswith(dest_resolved):
            raise RuntimeError(f"压缩包内路径越界: {rel}")
        return p

    if name.endswith(".zip"):
        import zipfile

        with zipfile.ZipFile(path) as z:
            infos = [i for i in z.infolist() if not i.is_dir()]
            if len(infos) > max_files:
                raise RuntimeError(f"压缩包内文件数 {len(infos)} 超上限 {max_files}")
            for info in infos:
                total += info.file_size
                if total > max_total_bytes:
                    raise RuntimeError("压缩包解压总体积超上限")
                target = _safe(info.filename)
                target.parent.mkdir(parents=True, exist_ok=True)
                with z.open(info) as src, open(target, "wb") as out:
                    shutil.copyfileobj(src, out)
                files.append(target)
    elif name.endswith((".tar", ".tar.gz", ".tgz")):
        import tarfile

        mode = "r:gz" if name.endswith((".tar.gz", ".tgz")) else "r:"
        with tarfile.open(path, mode) as t:
            members = [m for m in t.getmembers() if m.isfile()]
            if len(members) > max_files:
                raise RuntimeError(f"压缩包内文件数 {len(members)} 超上限 {max_files}")
            for m in members:
                total += m.size
                if total > max_total_bytes:
                    raise RuntimeError("压缩包解压总体积超上限")
                target = _safe(m.name)
                target.parent.mkdir(parents=True, exist_ok=True)
                src = t.extractfile(m)
                if src is None:
                    continue
                with src, open(target, "wb") as out:
                    shutil.copyfileobj(src, out)
                files.append(target)
    else:
        raise UnsupportedArchive(f"暂不支持的压缩格式: {name}（支持 zip/tar.gz）")
    return files


# ── 音频转写 ──────────────────────────────────────────────────────────────


def _dispatch_one_shot(audio_bytes: bytes, *, filename: str, config,
                       prompt: str = "", instance_id: str | None = None) -> str:
    """材料 ASR 的 provider 分发（材料路径私有，不动既有 live 转写口）。

    glm=智谱 GLM ASR（复用 asr._transcribe_segment_glm）｜doubao=火山录音
    文件识别批式｜custom=自定义远程端点。失败抛异常。
    file_asr.base_url 覆盖：GLM ASR 只在标准平台 /api/paas/v4，服务实例
    主模型走 coding 端点时用它指回（不动 live 路径的 base_url 语义）。"""
    provider = (config.file_asr_provider or config.asr_provider or "glm").lower()
    from infrastructure.perception import asr as _asr

    if getattr(config, "file_asr_base_url", "") and provider in ("glm", ""):
        import dataclasses

        config = dataclasses.replace(config, base_url=config.file_asr_base_url)
    if provider == "doubao":
        return _asr._transcribe_segment_doubao(
            audio_bytes, filename=filename, config=config, instance_id=instance_id)
    if provider == "custom":
        return _asr._transcribe_segment_custom(
            audio_bytes, filename=filename, config=config, prompt=prompt)
    return _asr._transcribe_segment_glm(
        audio_bytes, filename=filename, config=config, prompt=prompt)


def transcribe_audio_file(path: str | Path, *, config,
                          instance_id: str | None = None,
                          work_dir: str | Path | None = None,
                          segment_seconds: float = 30.0) -> str:
    """音频文件 → 转写文本（**非实时**：一次性提交、等结果，2026-12-23 zhp 定调）。

    provider 走 perception.file_asr：
      doubao=火山大模型录音文件识别·整文件一次提交（批式 HTTP；超 90MB 的
      超长录音才切 10 分钟大块逐块批式提交，仍非流式）；
      glm/custom=单次 HTTP 有 30s 上限 → ffmpeg 切 30s 段逐段提交，段间把
      上一段结尾作为 prompt 保持连贯。
    缺 ffmpeg / 无切分输出 / 全部段失败 → RuntimeError（调用方兜底提示）。
    """
    import tempfile

    ff = shutil.which("ffmpeg")
    if not ff:
        raise RuntimeError("ffmpeg 不可用，音频转写需要（服务端未安装）")
    provider = (config.file_asr_provider or config.asr_provider or "glm").lower()
    work = Path(work_dir) if work_dir else Path(tempfile.mkdtemp(prefix="mat_asr_"))
    work.mkdir(parents=True, exist_ok=True)
    texts: list[str] = []
    try:
        if provider == "doubao":
            # 整文件一次性转码后批式提交；90MB ≈ 16k/16bit 45 分钟，超出切大块
            big_dir = work / (Path(path).stem[:40] + "_big")
            big_dir.mkdir(parents=True, exist_ok=True)
            subprocess.check_call(
                [ff, "-y", "-i", str(path), "-f", "segment",
                 "-segment_time", "600",
                 "-ac", "1", "-ar", "16000", "-vn",
                 str(big_dir / "chunk_%03d.wav")],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1800,
                **hidden_console_kwargs())
            chunks = sorted(big_dir.glob("chunk_*.wav"))
            if not chunks:
                raise RuntimeError("音频转码无输出（格式不支持或文件损坏）")
            for chunk in chunks:
                data = chunk.read_bytes()
                if len(data) <= 90 * 1024 * 1024 or len(chunks) == 1:
                    texts.append(_dispatch_one_shot(
                        data, filename=chunk.name, config=config,
                        instance_id=instance_id).strip())
                else:  # 单块仍超限（罕见），退 30s 段循环
                    texts.append(_segment_loop(
                        ff, chunk, work, segment_seconds, config, instance_id).strip())
            joined = "\n".join(t for t in texts if t)
            if not joined.strip():
                raise RuntimeError("转写结果为空（静音音频或全部段失败）")
            return joined
        return _segment_loop(ff, path, work, segment_seconds, config, instance_id)
    finally:
        if not work_dir:
            shutil.rmtree(work, ignore_errors=True)


def _segment_loop(ff: str, path: str | Path, work: Path, segment_seconds: float,
                  config, instance_id: str | None) -> str:
    """30s 段切分循环（glm/custom：单次提交有 30s/25MB 硬限）。"""
    seg_dir = work / (Path(path).stem[:40] + "_segs")
    seg_dir.mkdir(parents=True, exist_ok=True)
    subprocess.check_call(
        [ff, "-y", "-i", str(path), "-f", "segment",
         "-segment_time", str(int(segment_seconds)),
         "-ac", "1", "-ar", "16000", "-vn",
         str(seg_dir / "seg_%03d.wav")],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=900,
        **hidden_console_kwargs())
    seg_files = sorted(seg_dir.glob("seg_*.wav"))
    if not seg_files:
        raise RuntimeError("音频切分无输出（格式不支持或文件损坏）")
    texts: list[str] = []
    prompt = ""
    for seg in seg_files:
        text = _dispatch_one_shot(
            seg.read_bytes(), filename=seg.name, config=config,
            prompt=prompt, instance_id=instance_id)
        texts.append(text.strip())
        prompt = text.strip()[-200:]
    joined = "\n".join(t for t in texts if t)
    if not joined.strip():
        raise RuntimeError("转写结果为空（静音音频或全部段失败）")
    return joined


# ── 扫描件 OCR ────────────────────────────────────────────────────────────


def ocr_pdf_via_vision(path: str | Path, *, vision_fn,
                       max_pages: int = 30, first_page: int = 1,
                       dpi_scale: float = 2.0) -> str:
    """扫描件 PDF → 逐页渲染位图 → vision_fn 转写 → markdown。

    vision_fn(image_data_uris: list[str], question_prompt: str) -> dict|str
    （业务侧绑定 call_vision + instance_id；本模块不感知视觉配置）。
    页数受 max_pages 约束，超出部分在调用方提示「未 OCR 完整」。
    """
    import base64

    import fitz  # PyMuPDF

    doc = fitz.open(str(path))
    parts: list[str] = []
    try:
        end = min(len(doc), first_page - 1 + max_pages)
        for i in range(first_page - 1, end):
            pix = doc[i].get_pixmap(matrix=fitz.Matrix(dpi_scale, dpi_scale))
            uri = "data:image/png;base64," + base64.b64encode(pix.tobytes("png")).decode()
            r = vision_fn([uri], question_prompt=OCR_PAGE_PROMPT)
            text = ""
            if isinstance(r, dict):
                text = (r.get("raw") or "").strip()
            elif r:
                text = str(r).strip()
            if text:
                parts.append(f"## 第 {i + 1} 页\n{text}")
    finally:
        doc.close()
    return "\n\n".join(parts)
