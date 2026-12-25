"""引擎自布模块 CLI 垫片（var/bin）——agent 终端里裸命令可达的唯一正门。

2026-12-25 开箱审计实锤：技能书教的是裸命令（``desktopctl`` / ``desktop-wechat``），
但这两个名字此前只靠构建机 ~/.local/bin 的手工 wrapper 才能解析——包装版新机
CLI 探测（cli_index 的 ``shutil.which``）和 agent 终端执行都会静默落空。

做法：master 起来时把 ``{root}/var/bin`` 写上两个垫片脚本，并把该目录前插进
``os.environ["PATH"]``。同一处改动喂饱两个消费方：

1. ``domain/capability/cli_index.detect_installed_clis`` 的 PATH 探测（同进程）；
2. terminal 工具的子进程（继承引擎环境）——agent 照技能书敲裸命令即可达。

垫片脚本三原则：
- **根自寻址**：从自身位置（``var/bin/../../``）反推数据根，不嵌任何构建机
  路径（出机清洗安检也过得了）；
- **解释器按序找**：``DL_PYTHON``（引擎给的，依赖都在 deps/）→ 系统 python3，
  与 modules/*/ctl 的既有约定同款；模块源码走 ``PYTHONPATH + python -m``，
  与 modules/desktopctl/ctl 自身的摆法一字不差；
- **幂等**：内容没变不重写，重复启动零开销。

实例环境映射照 12-24 的 wrapper：worker 环境带的是 ``L4_INSTANCE_ID``，CLI
自报收据读 ``DIGITAL_LIFE_INSTANCE_ID``——不映射就全落 fallback 实例的库。
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# 垫片只布产品自己的两条 CLI（命令名与技能书一致）。通用模块机制将来要扩
# 别的名字时加到这里——「布什么命令」是引擎的出厂决定，不做成配置。
_SHIM_BODY = """#!/usr/bin/env bash
# 引擎自布垫片（cli_shims.py 生成）：模块不装进环境，解释器按序找
# DL_PYTHON（引擎给的）→ 系统 python3；数据根从自身位置反推。
set -euo pipefail
DIR="$(cd "$(dirname "${{BASH_SOURCE[0]}}")" && pwd)"
ROOT="$(cd "$DIR/../.." && pwd)"
export DIGITAL_LIFE_ROOT="${{DIGITAL_LIFE_ROOT:-$ROOT}}"
export DIGITAL_LIFE_INSTANCE_ID="${{DIGITAL_LIFE_INSTANCE_ID:-${{L4_INSTANCE_ID:-}}}}"
PY="${{DL_PYTHON:-}}"
if [[ -z "$PY" ]]; then
  PY="$(command -v python3 || true)"
fi
if [[ -z "$PY" ]]; then
  echo "找不到解释器（DL_PYTHON 未设且系统无 python3）" >&2
  exit 2
fi
# -P（不把 cwd 塞进 sys.path）只有 3.11+ 认；老解释器退 -s 单旗
FLAGS="-s"
if "$PY" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
  FLAGS="-s -P"
fi
export PYTHONPATH="$ROOT/{src_rel}${{PYTHONPATH:+:$PYTHONPATH}}"
exec "$PY" $FLAGS -m {mod} "$@"
"""

SHIMS: dict[str, str] = {
    "desktopctl": _SHIM_BODY.format(src_rel="modules/desktopctl/src", mod="desktopctl"),
    "desktop-wechat": _SHIM_BODY.format(
        src_rel="modules/desktop-operator/src", mod="desktop_operator"
    ),
}

_done = False


def _shim_root() -> Optional[Path]:
    try:
        from infrastructure.config import get_project_root

        return Path(get_project_root())
    except Exception:  # noqa: BLE001 — 根解析不了就当没有（调用方按降级记日志）
        return None


def ensure_cli_shims() -> Optional[Path]:
    """布 ``{root}/var/bin`` 垫片并前插 PATH；返回 bin 目录（失败回 None）。

    幂等：内容不变不重写。失败只记日志不抛——垫片是增强，不能挡引擎起。
    """
    global _done
    root = _shim_root()
    if root is None:
        return None
    bin_dir = root / "var" / "bin"
    try:
        # DL_PYTHON 注入自身环境：垫片与模块脚本按「引擎给的解释器」解析
        # （依赖都在 deps/，引擎进程的 PYTHONPATH 已带）。connector_supervisor/
        # mcp_client 给子进程传的是同一个值，setdefault 不改变既有行为。
        os.environ.setdefault("DL_PYTHON", sys.executable)
        bin_dir.mkdir(parents=True, exist_ok=True)
        for name, body in SHIMS.items():
            target = bin_dir / name
            if not (target.is_file() and target.read_text(encoding="utf-8") == body):
                target.write_text(body, encoding="utf-8")
                target.chmod(0o755)
        path = os.environ.get("PATH", "")
        parts = [p for p in path.split(os.pathsep) if p]
        s = str(bin_dir)
        if s not in parts:
            os.environ["PATH"] = os.pathsep.join([s] + parts)
        if not _done:
            logger.info("cli shims ready: %s (%s)", bin_dir, ", ".join(SHIMS))
            _done = True
        return bin_dir
    except Exception:  # noqa: BLE001 — 垫片失败不挡启动
        logger.warning("cli shims unavailable: %s", bin_dir, exc_info=True)
        return None
