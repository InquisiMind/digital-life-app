"""Tool selection service."""

from __future__ import annotations

from domain.core.contracts import ToolRegistry
from domain.core.models import EventTypeDefinition, ToolDefinition


class ToolSelectionService:
    """Select the tools allowed by an event type definition."""

    def __init__(self, registry: ToolRegistry) -> None:
        self._registry = registry

