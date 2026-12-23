"""Uvicorn h11 protocol extension for a deliberate post-commit socket abort."""

from __future__ import annotations

from typing import Any

from uvicorn.protocols.http.h11_impl import H11Protocol


class ProcessorH11Protocol(H11Protocol):
    """Expose a narrow transport-abort hook to the local simulator ASGI app."""

    def handle_events(self) -> None:
        super().handle_events()
        if self.scope is not None and self.scope.get("type") == "http":
            extensions: dict[str, Any] = self.scope.setdefault("extensions", {})
            extensions["processor.abort"] = self.transport.abort
