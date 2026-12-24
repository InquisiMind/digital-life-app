"""感知系统配置读取。

复用主意识的凭据体系（同平台、同 key），读取顺序：
  1. 实例 ``apps/<id>/config/app.yaml`` 的 ``perception`` 段（最高优先级）
  2. 实例 ``app.yaml`` 的 ``model`` 段（vision/base_url/api_key，与 vision_tool 同源）
  3. 环境变量兜底

这样做的好处：感知系统不引入新的凭据来源，开箱即用主意识已有的 GLM key。
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# ── 默认值（与 vision_tool.py 对齐）─────────────────────────────────────────
DEFAULT_VISION_MODEL = "glm-5.3-flash"
DEFAULT_ASR_MODEL = "glm-asr-2512"
DEFAULT_BASE_URL = "https://open.bigmodel.cn/api/paas/v4"
# 录屏抽帧：画面变化慢，1-2fps 足够还原操作流
DEFAULT_FRAME_FPS = 1.5
# 空间降采样（800 宽够看屏幕内容，base64 体积小 3x → 视觉调用快）
DEFAULT_FRAME_MAX_WIDTH = 800
# 单次视觉调用只发 1 帧（最新画面）。GLM-4.6V 多图极慢（4图63s vs 1图3s），
# 人类呼唤只需要"看一眼当前屏幕"，不需要看操作流。
DEFAULT_MAX_FRAMES = 1
# ASR 单次硬限 30s（glm-asr-2512 官方约束）
ASR_SEGMENT_SECONDS = 30
# 最大录制时长（秒）—— 超时自动结束（spec US1-AC5 / FR-002）
DEFAULT_MAX_CAPTURE_SECONDS = 120
# 全局快捷键已删（2026-11-10 zhp："不需要快捷键触发了"）——热键路由守护
# 与 perception.hotkey 字段一并下线，无替代配置。


@dataclass(frozen=True)
class PerceptionConfig:
    """感知系统运行配置（只读快照）。"""

    # 开关（每实例独立，由 config_center / app.yaml 管理）；快捷键字段已删
    enabled: bool = False
    vision_model: str = DEFAULT_VISION_MODEL
    asr_model: str = DEFAULT_ASR_MODEL
    base_url: str = DEFAULT_BASE_URL
    api_key: str = ""
    frame_fps: float = DEFAULT_FRAME_FPS
    frame_max_width: int = DEFAULT_FRAME_MAX_WIDTH
    max_frames: int = DEFAULT_MAX_FRAMES
    max_capture_seconds: int = DEFAULT_MAX_CAPTURE_SECONDS
    # 视觉上下文：取最近几轮主对话（spec FR-007）
    context_recent_turns: int = 5
    # ASR 领域热词（提升专有名词识别率）
    asr_hotwords: tuple[str, ...] = field(default_factory=tuple)
    # 热词表 ID（火山豆包 boosting table，流式握手注入；空=不传）
    stream_asr_hotword_id: str = ""
    # 额外传递给视觉模型的 task 提示（可选）
    vision_task_hint: str = ""
    # ASR 提供商：glm（默认，智谱 glm-asr HTTP API）
    asr_provider: str = "glm"
    # 实时流式转写（网页语音会话用）：volc_sauc → 火山豆包 Seed-ASR 双向
    # 流式（volc_sauc.py），凭据=perception.doubao.api_key 单钥匙（与 TTS 共用，X-Api-Key）。
    stream_asr_provider: str = "volc_sauc"
    # 应用打开默认静默待机（2026-11-06 zhp）：豆包凭据已配的实例，语音会话
    # 一建立即进静默待机——说话只收集，喊名字才唤醒；文字对话不受影响。
    silent_open: bool = True
    # 文件转写（材料管道：客户上传的音频文件→文本旁车）provider：
    # glm=智谱 GLM ASR（HTTP，OpenAI 兼容，复用 asr_model/base_url/api_key）｜
    # doubao=火山豆包（perception.doubao 单钥匙，流式协议文件模式）｜
    # custom=自定义远程 ASR 端点（OpenAI 兼容形状：custom_url+custom_token）。
    # 空=随 asr_provider。
    file_asr_provider: str = ""
    # GLM ASR 只在标准平台 /api/paas/v4；服务实例主模型走 coding 端点时，
    # 文件 ASR 用这个覆盖指回标准平台（空=随 model base_url）。
    file_asr_base_url: str = ""
    file_asr_custom_url: str = ""
    file_asr_custom_token: str = ""
    file_asr_custom_model: str = ""
    # 流式 ASR 节拍闸档位（voice_sense.yaml perception.stream.pace_mode）：
    # off/shadow/enforce；空=归 volc_sauc._pace_mode 落缺省 enforce
    # （正常实时进料物理上不可能超速，真超速=壳侧泵异常垃圾帧，丢弃无损）。
    stream_asr_pace_mode: str = ""
    # 打断范围三档（2026-11-06 zhp）：user=仅本人 / registered=已注册声纹 /
    # anyone=任何人。回声防线在文本层，不受此档影响。
    barge_in_scope: str = "user"


def _project_root() -> Path:
    """返回数据根（apps/ 实例配置与 perception 数据落点）。

    经 get_project_root() 解析，支持 DIGITAL_LIFE_ROOT 重定向（全本地架构
    M1）；函数内 import 以便测试 monkeypatch infrastructure.config 能生效。
    """
    from infrastructure.config import get_project_root

    return get_project_root()


def _read_app_yaml(iid: str) -> dict[str, Any]:
    """读实例 app.yaml；不存在/解析失败返回空 dict。"""
    if not iid:
        return {}
    cfg_path = _project_root() / "apps" / iid / "config" / "app.yaml"
    if not cfg_path.exists():
        return {}
    try:
        import yaml

        return yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    except Exception as exc:
        logger.debug("read app.yaml failed for %s: %s", iid, exc)
        return {}


def _read_api_key(iid: str) -> str:
    """读视觉 API key——主模型链优先，与 base_url 同源（修 sense_media 401）。

    2026-11-10 实测：base_url 经 merged_model 从主模型链拿到 newapi 网关，
    key 却只读 secrets/env——服务型实例无 secrets.env → 空 key 打 newapi
    → 401。现在与主模型解析链真正同源（sense_image 侧 2026-12-24 起由
    infrastructure/ai/vision_backend.py 统一解析；本函数保留感知自己的链，
    端点/Key 对齐主力），secrets/env 退为显式覆盖。
    """
    try:
        from infrastructure.ai.config import load_runtime_config, resolve_runtime_provider

        rt = resolve_runtime_provider(config=load_runtime_config())
        if rt.get("api_key"):
            return str(rt["api_key"])
    except Exception:
        pass
    if iid:
        secrets_path = _project_root() / "apps" / iid / "config" / "secrets.env"
        if secrets_path.exists():
            try:
                for line in secrets_path.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if line.startswith("LLM_API_KEY=") or line.startswith("GLM_API_KEY="):
                        return line.split("=", 1)[1].strip().strip('"').strip("'")
            except Exception:
                pass
    return os.getenv("LLM_API_KEY", "") or os.getenv("GLM_API_KEY", "")


def _merge_deep(base: dict, over: dict) -> dict:
    """两级来源的递归合并：over 单键优先，dict 值逐层下沉不整体替换。"""
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge_deep(out[k], v)
        else:
            out[k] = v
    return out


def load_config(instance_id: str | None = None) -> PerceptionConfig:
    """加载感知配置。

    优先级：实例 ``app.yaml`` 的 ``perception`` 段 > ``model`` 段 > 环境变量 > 默认。
    传入 ``instance_id`` 为空时，尝试从 ContextVar/env 解析当前实例。
    """
    iid = instance_id or ""
    if not iid:
        try:
            from infrastructure.config import get_app_instance_id

            iid = get_app_instance_id() or ""
        except Exception:
            iid = ""

    app_cfg = _read_app_yaml(iid)
    # 模型段三层合并（全局 default.yaml → local.yaml → 实例 app.yaml）：
    # 全局模型配置页的 model.vision / model.base_url 由此生效，实例段可覆盖
    try:
        from infrastructure.ai.config import load_runtime_config

        merged_model = load_runtime_config().get("model") or {}
    except Exception:
        merged_model = {}
    model_cfg = {**merged_model, **(app_cfg.get("model") or {})}
    # perception 段机器层合并（2026-11-10 zhp 拍板：系统设置独立于实例）——
    # config/local.yaml 的 perception 段（豆包凭据/打断范围/ASR 引擎等系统级
    # 字段）先落底，实例 app.yaml 同键覆盖（实例级字段如 tts_voice 不受影响）。
    # 直读 local.yaml 而非 load_runtime_config()：后者实例解析走 ContextVar，
    # master 代指定位实例时会拿错（与 iid 显式路径不一致）。
    try:
        import yaml as _yaml

        from infrastructure.config import get_system_config_path

        _sp = get_system_config_path()
        sys_perc = (_yaml.safe_load(_sp.read_text(encoding="utf-8")) or {}).get("perception") or {} if _sp.exists() else {}
    except Exception:
        logger.debug("read system perception failed", exc_info=True)
        sys_perc = {}
    # 实例 app.yaml perception 覆盖系统级段——但按**深合并**而非整体替换：
    # 浅合并会把系统段（local.yaml perception.stream_asr.pace_mode/
    # hotword_id 等）被实例只声明 provider 就整体吞掉（12-05 节拍闸配置
    # 空转实锤）。实例级键仍单键优先，系统级字段自然下沉兜底。
    perc_cfg = _merge_deep(
        sys_perc if isinstance(sys_perc, dict) else {},
        app_cfg.get("perception") or {},
    )

    base_url = (
        (perc_cfg.get("base_url") or "").strip()
        or (model_cfg.get("base_url") or "").strip()
        or DEFAULT_BASE_URL
    ).rstrip("/")

    api_key = _read_api_key(iid)

    vision_model = (perc_cfg.get("vision_model") or model_cfg.get("vision") or "").strip()
    asr_model = (perc_cfg.get("asr_model") or "").strip()

    hotwords = perc_cfg.get("asr_hotwords") or []
    if not isinstance(hotwords, (list, tuple)):
        hotwords = []
    hotwords = [str(w).strip() for w in hotwords if str(w).strip()]
    # 热词库合并（2026-11-05 zhp 定稿：认知实体自动收录、模型自维护；
    # 库词置顶，静态配置兜底在后）
    try:
        from infrastructure.perception.hotwords import get_hotwords

        for w in get_hotwords(iid):
            if w not in hotwords:
                hotwords.append(w)
    except Exception:
        pass

    # 流式 ASR（豆包）配置
    asr_provider = (perc_cfg.get("asr_provider") or "glm").strip()
    stream_cfg = perc_cfg.get("stream_asr") or {}
    file_asr = perc_cfg.get("file_asr") or {}

    return PerceptionConfig(
        enabled=bool(perc_cfg.get("enabled", False)),
        vision_model=vision_model or DEFAULT_VISION_MODEL,
        asr_model=asr_model or DEFAULT_ASR_MODEL,
        base_url=base_url,
        api_key=api_key,
        frame_fps=float(perc_cfg.get("frame_fps", DEFAULT_FRAME_FPS)),
        frame_max_width=int(perc_cfg.get("frame_max_width", DEFAULT_FRAME_MAX_WIDTH)),
        max_frames=int(perc_cfg.get("max_frames", DEFAULT_MAX_FRAMES)),
        max_capture_seconds=int(perc_cfg.get("max_capture_seconds", DEFAULT_MAX_CAPTURE_SECONDS)),
        context_recent_turns=int(perc_cfg.get("context_recent_turns", 5)),
        asr_hotwords=tuple(str(h) for h in hotwords),
        stream_asr_hotword_id=str(stream_cfg.get("hotword_id") or "").strip(),
        vision_task_hint=str(perc_cfg.get("vision_task_hint") or ""),
        asr_provider=asr_provider,
        stream_asr_provider=(str(stream_cfg.get("provider") or "").strip() or "volc_sauc"),
        stream_asr_pace_mode=str(stream_cfg.get("pace_mode") or "").strip().lower(),
        file_asr_provider=str(file_asr.get("provider") or "").strip().lower(),
        file_asr_base_url=str(file_asr.get("base_url") or "").strip().rstrip("/"),
        file_asr_custom_url=str(file_asr.get("custom_url") or "").strip(),
        file_asr_custom_token=str(file_asr.get("custom_token") or "").strip(),
        file_asr_custom_model=str(file_asr.get("custom_model") or "").strip(),
        silent_open=bool(perc_cfg.get("silent_open", True)),
        barge_in_scope=(str(perc_cfg.get("barge_in_scope") or "user").strip().lower()),
    )


def media_dir(instance_id: str | None = None) -> Path:
    """返回实例的感知媒体落盘目录 ``apps/<id>/data/perception/``。

    原始录屏/录音文件保留在这里，供主意识事后回看（spec FR-003 / FR-013 media_path）。
    """
    iid = instance_id or ""
    if not iid:
        try:
            from infrastructure.config import get_app_instance_id

            iid = get_app_instance_id() or "zero"
        except Exception:
            iid = "zero"
    d = _project_root() / "apps" / iid / "data" / "perception"
    d.mkdir(parents=True, exist_ok=True)
    return d
