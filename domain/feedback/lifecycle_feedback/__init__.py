"""Lifecycle feedback_layer migration manifest.

Owns result, error, audit, recovery, and state-signal feedback migrated from
the legacy lifecycle modules.
"""

from __future__ import annotations

from domain.core.models import LifecycleLayer, LifecycleSourceSlice
from .event_audit import feedback_from_event_audit
from .run_results import (
    feedback_from_blocked_execution,
    feedback_from_runtime_failure,
    feedback_from_runtime_result,
)
from .session_feedback import (
    feedback_from_proactive_report,
    feedback_from_session_summary,
)


LIFECYCLE_FEEDBACK_SLICES: tuple[LifecycleSourceSlice, ...] = (
    LifecycleSourceSlice(
        source_module="scheduler",
        layer=LifecycleLayer.FEEDBACK,
        target_package="domain.feedback.lifecycle_feedback.run_results",
        responsibility="Wake run timeout, empty response, rollback, auto-rest, and completion feedback.",
        adapter_boundary="Runtime runner returns outcomes; domain feedback decides recovery feedback.",
    ),
    LifecycleSourceSlice(
        source_module="memory_consolidation",
        layer=LifecycleLayer.FEEDBACK,
        target_package="domain.feedback.lifecycle_feedback.session_feedback",
        responsibility="Convert completed sessions and tool traces into feedback for memory consolidation.",
        adapter_boundary="Session DB is read through adapters, feedback is emitted to memory_layer services.",
    ),
    LifecycleSourceSlice(
        source_module="events",
        layer=LifecycleLayer.FEEDBACK,
        target_package="domain.feedback.lifecycle_feedback.event_audit",
        responsibility="Event consumption acknowledgement, dead-letter decisions, and audit trail.",
        adapter_boundary="Runtime event rows are acknowledged through package event feedback.",
    ),
)


__all__ = [
    "LIFECYCLE_FEEDBACK_SLICES",
    "feedback_from_blocked_execution",
    "feedback_from_event_audit",
    "feedback_from_proactive_report",
    "feedback_from_runtime_failure",
    "feedback_from_runtime_result",
    "feedback_from_session_summary",
]
