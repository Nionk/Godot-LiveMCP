from __future__ import annotations

from typing import Any


class PauseGate:
    """Tracks human Soft Pause / Take-Over state independently from Camera Peek."""

    def __init__(self) -> None:
        self._paused = False
        self._peek_active = False

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def peek_active(self) -> bool:
        return self._peek_active

    def pause(self) -> None:
        self._paused = True

    def resume(self) -> None:
        self._paused = False

    def set_peek(self, active: bool) -> None:
        self._peek_active = bool(active)

    def check_mutating_allowed(self, tool_name: str) -> dict[str, Any] | None:
        """Return a structured block payload when paused, else None."""
        if not self._paused:
            return None
        return {
            "status": "paused_by_user",
            "paused": True,
            "message": (
                f"Tool '{tool_name}' is blocked because the user paused the agent "
                "in the Live Web Viewer. Read-only inspection tools remain available "
                "until the user clicks Resume Agent."
            ),
        }
