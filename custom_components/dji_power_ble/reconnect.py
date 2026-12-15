"""Pace reconnects after the station's Bluetooth link drops."""

from __future__ import annotations

# The station starts advertising again right after a link drops. Waiting before
# the next connection lets it finish, and a link that keeps dropping soon after
# connecting is retried less and less often.
RECONNECT_DELAY = 5.0
MAX_RECONNECT_DELAY = 120.0
# A link that stayed up this long starts the next wait at RECONNECT_DELAY again.
STABLE_LINK_DURATION = 60.0


class ReconnectPacer:
    """Choose the wait before reconnecting, for one config entry."""

    def __init__(self) -> None:
        self.delay = 0.0
        self._connected_at: float | None = None

    def link_up(self, now: float) -> None:
        """Note when a working link was established."""
        self._connected_at = now

    def link_lost(self, now: float) -> float:
        """Return the wait before reconnecting after a dropped link."""
        connected_at, self._connected_at = self._connected_at, None
        if connected_at is not None and now - connected_at >= STABLE_LINK_DURATION:
            self.delay = RECONNECT_DELAY
        else:
            self.delay = min(max(2 * self.delay, RECONNECT_DELAY), MAX_RECONNECT_DELAY)
        return self.delay
