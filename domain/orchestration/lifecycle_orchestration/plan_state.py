"""Plan state policy for lifecycle orchestration."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Mapping


PlanState = Literal["DRAFT", "READY", "BLOCKED", "COMPLETED"]


@dataclass(frozen=True)
class PlanStateSnapshot:
    plan_id: str
    state: PlanState
    reason: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)


class PlanStatePolicy:
    """Derive a lifecycle-visible plan state from orchestration output."""


__all__ = ["PlanState", "PlanStatePolicy", "PlanStateSnapshot"]
