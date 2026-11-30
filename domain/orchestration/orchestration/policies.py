"""MVP orchestration policies."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SpecKitPolicyDecision:
    use_speckit: bool
    reason: str


class MvpOrchestrationPolicy:
    """Small deterministic policies used by the MVP planners."""


__all__ = ["MvpOrchestrationPolicy", "SpecKitPolicyDecision"]
