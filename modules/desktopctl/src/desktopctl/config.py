"""desktopctl 配置——模块状态目录里的 config.json + 缺省密钥解析。

解耦规矩（zhp 2026-12-21「整个逻辑都解耦」）：
  - 本模块不 import 引擎任何代码；引擎给的只有环境变量（DL_MODULE_DIR 等）。
  - 密钥解析顺序：模块 config.json 的 grounding.api_key →
    引擎数据根 local.yaml 里 zhipu-coding provider 的 api_key（复用小满现成的，
    2026-12-21 实测该钥匙可调 glm-4.5v）→ 环境变量 DESKTOPCTL_API_KEY。
    都没有时定位类工具返回人类能懂的引导文案，不瞎调。
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_HOME = Path.home() / "Library" / "Application Support" / "desktopctl"


def module_dir() -> Path:
    """模块自身目录（ctl 启动器会 cwd 到这里；兜底按源码位置推）。"""
    env = os.environ.get("DESKTOPCTL_MODULE_DIR")
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[2]


def state_home() -> Path:
    """模块状态目录（截图/配置落这里，不进仓库）。"""
    env = os.environ.get("DESKTOPCTL_HOME")
    if env:
        return Path(env)
    # 引擎托管时 DL_MODULE_DIR=<数据根>/modules → 数据根 = 上两级；状态目录
    # 落数据根旁边自己的名字下，与 desktop-operator 平级（互不混居）。
    dl_mod = os.environ.get("DL_MODULE_DIR")
    if dl_mod:
        root = Path(dl_mod).resolve().parent.parent
        return root / "desktopctl"
    return DEFAULT_HOME


@dataclass
class GroundingCfg:
    base_url: str = "https://open.bigmodel.cn/api/paas/v4"
    model: str = "glm-4.5v"
    api_key: str = ""
    domain: str = ""            # 空=按 MODEL_DOMAINS 表自动；显式值优先
    timeout_s: float = 30.0
    max_width: int = 1024       # 定位帧降采样宽（对齐对照实验条件）


@dataclass
class ScreenshotCfg:
    max_width: int = 1024
    jpeg_quality: int = 85
    keep: int = 20              # shots/ 只留最近 N 张


@dataclass
class Config:
    grounding: GroundingCfg = field(default_factory=GroundingCfg)
    screenshot: ScreenshotCfg = field(default_factory=ScreenshotCfg)
    revalidate: bool = True     # 点击前第二帧复验（本地零模型调用，~0.2s）

    @classmethod
    def load(cls) -> "Config":
        cfg = cls()
        path = state_home() / "config.json"
        try:
            raw = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        except Exception:
            raw = {}
        g = raw.get("grounding") or {}
        s = raw.get("screenshot") or {}
        if g.get("base_url"):
            cfg.grounding.base_url = str(g["base_url"])
        if g.get("model"):
            cfg.grounding.model = str(g["model"])
        if g.get("domain"):
            cfg.grounding.domain = str(g["domain"])
        if g.get("api_key"):
            cfg.grounding.api_key = str(g["api_key"])
        if g.get("timeout_s"):
            cfg.grounding.timeout_s = float(g["timeout_s"])
        if g.get("max_width"):
            cfg.grounding.max_width = int(g["max_width"])
        if s.get("max_width"):
            cfg.screenshot.max_width = int(s["max_width"])
        if s.get("jpeg_quality"):
            cfg.screenshot.jpeg_quality = int(s["jpeg_quality"])
        if s.get("keep") is not None:
            cfg.screenshot.keep = int(s["keep"])
        if "revalidate" in raw:
            cfg.revalidate = bool(raw["revalidate"])
        if not cfg.grounding.api_key:
            cfg.grounding.api_key = _resolve_default_key()
        return cfg


def _resolve_default_key() -> str:
    """缺省密钥：环境变量 → 引擎数据根 local.yaml 的 zhipu-coding provider。"""
    env = os.environ.get("DESKTOPCTL_API_KEY", "").strip()
    if env:
        return env
    dl_mod = os.environ.get("DL_MODULE_DIR")
    candidates = []
    if dl_mod:
        candidates.append(Path(dl_mod).resolve().parent.parent / "config" / "local.yaml")
    candidates.append(Path.home() / "Library" / "Application Support" / "DigitalLife" / "root" / "config" / "local.yaml")
    candidates.append(module_dir().parents[1] / "config" / "local.yaml")
    for p in candidates:
        try:
            if not p.is_file():
                continue
            txt = p.read_text(encoding="utf-8")
            m = re.search(r"- name:\s*zhipu-coding.*?api_key:\s*[\"']?([A-Za-z0-9_.\-]{16,})", txt, re.S)
            if m:
                return m.group(1)
        except Exception:
            continue
    return ""
