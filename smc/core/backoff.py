"""Failure accounting for the main loop: keep running, back off, never spin or die silently."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class FailureBackoff:
    """Exponential back-off per loop stage.

    A stage that keeps failing (MT5 disconnected, terminal restarting, journal locked) must not
    kill the process - open positions would be left without the 23:00 flatten, break-even and
    trailing - and must not hammer MT5 either. ``failed`` returns the extra seconds to wait.
    """

    base_seconds: float = 2.0
    max_seconds: float = 60.0
    counts: dict[str, int] = field(default_factory=dict)

    def failed(self, stage: str) -> float:
        n = self.counts.get(stage, 0) + 1
        self.counts[stage] = n
        return min(self.max_seconds, self.base_seconds * (2 ** (n - 1)))

    def succeeded(self, stage: str) -> int:
        """Reset the stage; return how many consecutive failures it had (0 if none)."""
        return self.counts.pop(stage, 0)

    def failures(self, stage: str) -> int:
        return self.counts.get(stage, 0)
