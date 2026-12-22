"""通用响应策略（``response_policy``）的读取：思考抢占清单 + 工具让路策略。

zhp 2026-11-16 定的通用响应策略按「有人叫」对会话循环施策：LLM 节点取消
在飞调用、重拼重请求。2026-12-17（spec 008 工具节点抢占）把同一份清单延伸
到工具节点——等工具期间有人叫，宽限内没完就让路。两处共用 ``preempt_kinds``。

配置在 agent 定义 / 实例的 ``app.yaml``（服务走 def 目录，普通实例走实例目录）。
读取永不抛异常：读不出、类型不对、越界，一律回缺省并记一条 warning——
策略读取失败不能打断唤醒。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# 宽限缺省 1 秒（2026-12-21 zhp：3 秒太久）；当日再定「时效性最重要」——
# 免宽限线（no_grace_after_s）缺省拧到 0：有人叫、工具没返回，直接转后台，
# 刚起步的也不例外。要给某实例恢复宽限，配 tool_yield.no_grace_after_s。
DEFAULT_GRACE_S = 1.0
# 事件到达时工具已跑过这个秒数 → 宽限跳过、立即转后台；缺省 0 = 一叫就让。
DEFAULT_NO_GRACE_AFTER_S = 0.0
DEFAULT_MAX_RUNTIME_S = 1800.0
# 上限只是刹车不是目标（zhp 2026-12-21「我觉得不会有这么多，事件是零散的」）：
# 一叫就让之后，每轮让路上限 6→20（12-17 定 6 时宽限还在、转后台的是真慢工具）；
# 后台同时 6→8——真机历史峰值才 2，但一叫就让后并发会涨，8 留足余量；再多的
# 排队（先来先上，排队不占响应时间）。占满后：让路照常在前台等，后台排队等空位。
DEFAULT_MAX_YIELDS = 20
DEFAULT_MAX_BACKGROUND = 8

# tool_yield 键 → (下界, 上界)。 grace_s / no_grace_after_s / max_runtime_s 收数值，
# max_yields / max_background 只收整数。
_TOOL_YIELD_LIMITS: dict[str, tuple[float, float]] = {
    "grace_s": (0.5, 60.0),
    "no_grace_after_s": (0.0, 60.0),
    "max_runtime_s": (30.0, 86400.0),
    "max_yields": (0, 20),
    "max_background": (1, 16),
}


@dataclass(frozen=True)
class ToolYieldPolicy:
    """工具让路策略（spec 008）。

    ``kinds`` 就是「有人叫」清单（与 LLM 节点抢占同一份）；清单为空或开关
    关闭时整个功能不生效，派发路径与改造前逐字一致。
    """

    kinds: tuple[str, ...] = ()
    enabled: bool = True
    grace_s: float = DEFAULT_GRACE_S
    no_grace_after_s: float = DEFAULT_NO_GRACE_AFTER_S
    max_runtime_s: float = DEFAULT_MAX_RUNTIME_S
    max_yields: int = DEFAULT_MAX_YIELDS
    max_background: int = DEFAULT_MAX_BACKGROUND

    @property
    def active(self) -> bool:
        """生效 = 开关打开且「有人叫」清单非空。"""
        return bool(self.enabled and self.kinds)


def _policy_files(instance_id: str) -> list[Path]:
    """按优先级列出可能承载 ``response_policy`` 的 app.yaml（服务定义目录在前）。"""
    candidates: list[Path] = []
    try:
        from infrastructure.config import get_project_root
        from infrastructure.persistence.services_registry import resolve_service_def

        root = get_project_root()
        def_id = resolve_service_def(instance_id or "")
        if def_id:
            candidates.append(root / "apps" / def_id / "config" / "app.yaml")
        if instance_id:
            candidates.append(root / "apps" / instance_id / "config" / "app.yaml")
    except Exception:
        logger.debug("response policy roots unavailable", exc_info=True)
    return candidates


def _read_policy(path: Path) -> dict[str, Any]:
    """读一个 app.yaml 里的 ``response_policy`` 段；读不出或不是字典返回空字典。"""
    try:
        import yaml

        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        logger.debug("response policy file unreadable: %s", path, exc_info=True)
        return {}
    if not isinstance(data, dict):
        return {}
    pol = data.get("response_policy")
    return pol if isinstance(pol, dict) else {}


def load_preempt_kinds(instance_id: str) -> list[str]:
    """读 ``response_policy.preempt_kinds``：首个带清单的文件生效，缺省空。

    kind 在清单内的新事件到达时：agent 在 LLM 调用中 → 取消在飞调用重拼
    重请求；agent 在等工具 → 宽限内没完就让路（spec 008）。不在清单 → 软注入。
    """
    for path in _policy_files(instance_id):
        if not path.exists():
            continue
        kinds = _read_policy(path).get("preempt_kinds")
        if isinstance(kinds, list):
            return [str(k).strip() for k in kinds if str(k).strip()]
    return []


def load_tool_yield_policy(instance_id: str) -> ToolYieldPolicy:
    """读 ``response_policy.tool_yield`` 段并校验成策略；没写按缺省值并启用。"""
    kinds = tuple(load_preempt_kinds(instance_id))
    raw: dict[str, Any] = {}
    for path in _policy_files(instance_id):
        if not path.exists():
            continue
        cfg = _read_policy(path).get("tool_yield")
        if isinstance(cfg, dict):
            raw = cfg
            break
    return build_tool_yield_policy(kinds, raw)


def build_tool_yield_policy(kinds: tuple[str, ...], raw: dict[str, Any]) -> ToolYieldPolicy:
    """把 ``tool_yield`` 配置段校验成策略；类型不对或越界的键回缺省。"""
    int_keys = {"max_yields", "max_background"}

    def _number(key: str, default: float) -> float:
        val = raw.get(key, default)
        lo, hi = _TOOL_YIELD_LIMITS[key]
        valid = (
            not isinstance(val, bool)
            and isinstance(val, (int, float))
            and lo <= val <= hi
            and (key not in int_keys or int(val) == val)
        )
        if not valid:
            if key in raw:
                logger.warning(
                    "RESPONSE_POLICY_INVALID tool_yield.%s=%r 不在 %s~%s → 回缺省 %s",
                    key, val, lo, hi, default,
                )
            return default
        return float(int(val)) if key in int_keys else float(val)

    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        if "enabled" in raw:
            logger.warning(
                "RESPONSE_POLICY_INVALID tool_yield.enabled=%r 不是布尔 → 回缺省 True", enabled,
            )
        enabled = True
    return ToolYieldPolicy(
        kinds=kinds,
        enabled=enabled,
        grace_s=_number("grace_s", DEFAULT_GRACE_S),
        no_grace_after_s=_number("no_grace_after_s", DEFAULT_NO_GRACE_AFTER_S),
        max_runtime_s=_number("max_runtime_s", DEFAULT_MAX_RUNTIME_S),
        max_yields=int(_number("max_yields", DEFAULT_MAX_YIELDS)),
        max_background=int(_number("max_background", DEFAULT_MAX_BACKGROUND)),
    )
