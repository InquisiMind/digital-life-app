"""cli_index — 本机已装 CLI 的发现与索引。

元理（2026-12-01 zhp 定调）：CLI 的信息面进上下文、执行面留外界，terminal 是
唯一循环门。本模块只负责元理①「知道有什么」——收录词典 × PATH 探测，产出
一行索引让模型跳过「不知道本机有什么」；语法面（--help）永远按需现场发现，
不预注入（标准用法不受影响）。

收录标准：高频 + 通用 + 模型大概率用得上。漏掉的 CLI 不影响能力——模型
仍可 `ls /opt/homebrew/bin` 或 `which <名字>` 自发现，索引只是省一轮。

配置链（2026-12-02 zhp：接 CLI 走配置不写码）：config/local.yaml `clis:` 段
声明长尾/业务 CLI（command/desc/install/setup），与内置词典合并探测——同名
条目配置升格内置。加 CLI = 加一段配置，零代码。
"""

from __future__ import annotations

import logging
import os
import shutil
from typing import Any

logger = logging.getLogger(__name__)

# 常用 CLI 词典：名字 → 一行用途（给模型的读法）。环境差异（Windows/Linux）
# 由 which() 探测天然过滤——探测不到就不出现，词典不必分平台。
KNOWN_CLIS: dict[str, str] = {
    # 版本与代码
    "git": "版本管理",
    "gh": "GitHub 操作（PR/issue/release）",
    # 语言与包管理
    "python3": "跑 Python",
    "node": "跑 Node",
    "npm": "Node 包管理",
    "pip3": "Python 包管理",
    "brew": "macOS 包管理",
    # 文件与数据处理
    "sqlite3": "SQLite 数据库读写",
    "jq": "JSON 加工",
    "ffmpeg": "音视频转码/剪辑",
    "yt-dlp": "视频下载",
    "imagemagick": "图片处理",
    "convert": "图片处理(ImageMagick)",
    # 系统与自动化（macOS 电脑操作的 CLI 面）
    "osascript": "AppleScript——macOS 自动化(应用/窗口/日程)",
    "screencapture": "macOS 系统截屏",
    "cliclick": "命令行模拟点击/键入",
    # 传输与远程
    "curl": "HTTP 请求",
    "wget": "文件下载",
    "ssh": "远程登录",
    "rsync": "文件同步",
    # 容器
    "docker": "容器管理",
    # 引擎自带 CLI（2026-12-23 工具面 CLI 化 batch：常驻工具的 terminal 门面，
    # wrapper 随数据根装在 ~/.local/bin；详细分工见数据根 local.yaml clis: 段）
    "web-search": "联网搜索+网页抓取（search/fetch，必应中国站零 key）",
    "dl-cap": "注册我的工具/技能+看能力清单（tool-register/skill-register/skills 等）",
    "dl-sense": "环境感知读（conversation/my-projects/media/audio）",
    # 模块 CLI（2026-12-25 开箱审计收口：命令由引擎垫片 var/bin 出厂布好，
    # 不再依赖构建机 ~/.local/bin 手工 wrapper——见 infrastructure/cli_shims.py）
    "desktopctl": "电脑操作原子命令（截图/点击/打字/按键/滚轮/窗口枚举激活，任何 app）",
    "desktop-wechat": "微信专线 RPA（点名会话：看会话/读消息/发文字发文件，带台账审计配额急停）",
}

# 索引行容量上限：一行说清，超出的靠自发现（宁缺勿噪）
_INDEX_CAP = 10


def configured_clis() -> dict[str, dict[str, Any]]:
    """读 config/local.yaml 的 `clis:` 段（机器级；缺段/损坏返回空）。

    条目形态：{<key>: {command, desc, install?, setup?}}——command 是 PATH
    探测与模型终端调用的真实可执行名（可不同于 key）。与 mcp.servers 同一
    读取姿势（机器级唯一地址，配置缺失不致命）。
    """
    try:
        import yaml

        from infrastructure.config import get_project_root

        path = get_project_root() / "config" / "local.yaml"
        if not path.exists():
            return {}
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        clis = data.get("clis") or {}
        return {
            str(k): v
            for k, v in clis.items()
            if isinstance(v, dict) and v.get("command")
        }
    except Exception:  # noqa: BLE001 — 配置缺失/损坏不致命，等同无配置条目
        return {}


def known_clis() -> dict[str, str]:
    """配置条目 ∪ 内置词典。返回 command → 用途。

    配置在前：显式订阅的 CLI 优先保证进索引行（cap 截断不吃掉它们）；
    同名时配置升格内置。
    """
    merged: dict[str, str] = {}
    for key, cfg in configured_clis().items():
        merged[str(cfg.get("command") or key)] = str(cfg.get("desc") or key)
    for name, desc in KNOWN_CLIS.items():
        merged.setdefault(name, desc)
    return merged


def detect_installed_clis(limit: int = _INDEX_CAP) -> list[tuple[str, str]]:
    """探测本机已装且在（内置∪配置）词典内的 CLI，返回 [(命令名, 用途)]。

    which() 是纯 PATH 查找，无副作用；探测不到的条目静默跳过。
    """
    out: list[tuple[str, str]] = []
    for name, desc in known_clis().items():
        try:
            if shutil.which(name):
                out.append((name, desc))
        except Exception:
            continue
        if len(out) >= limit:
            break
    return out


def render_cli_index_line(limit: int = _INDEX_CAP) -> str:
    """渲染一行索引：「本机 CLI（terminal 直接可用）：git(版本管理) · …」。

    一个都没探测到（极端环境）→ 返回空串，不输出空壳。
    """
    found = detect_installed_clis(limit)
    if not found:
        return ""
    body = " · ".join(f"{name}({desc})" for name, desc in found)
    return f"本机 CLI（terminal 直接可用）：{body}"

# 进程环境差异兜底：app 直 spawn 的 master 无用户 PATH（2026-12-02 实锤
# FileNotFoundError: 'lark-cli'），which() 之外再扫常见安装位。
_CLI_EXTRA_BIN_DIRS: list[str] = [
    "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin",
]


def extra_bin_dirs() -> list[str]:
    """常见用户级 bin 目录（含 node 版本目录 glob）。"""
    from pathlib import Path as _Path

    import glob as _glob

    dirs = list(_CLI_EXTRA_BIN_DIRS)
    dirs.extend(sorted(_glob.glob(str(_Path.home() / ".local" / "node-v*" / "bin"))))
    dirs.append(str(_Path.home() / ".local" / "bin"))
    return dirs


def resolve_cli_path(name: str) -> str | None:
    """跨进程环境解析 CLI 绝对路径：which() → 常见 bin 目录扫描。

    管理面端点（master）/LLM 工具（worker）/终端（用户 shell）三者 PATH
    不一致时，仍能找到用户级安装的 CLI；找不到返回 None。
    """
    from pathlib import Path as _Path

    hit = shutil.which(name)
    if hit:
        return hit
    for d in extra_bin_dirs():
        cand = _Path(d) / name
        try:
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
        except Exception:
            continue
    return None


def cli_env() -> dict[str, str]:
    """子进程增强环境：PATH 追加常见 bin 目录。

    npm shim 类可执行（如 lark-cli）内部按裸名调 node——宿主进程没有用户
    PATH 时（app 直 spawn 的 master），光给绝对路径也跑不起来，必须带上
    工具链目录。管理面对用户 CLI 的所有子进程调用统一走这里。
    """
    env = dict(os.environ)
    prev = env.get("PATH", "")
    tail = [d for d in extra_bin_dirs() if d not in prev.split(":")]
    env["PATH"] = ":".join([prev, *tail]) if prev else ":".join(tail)
    return env
