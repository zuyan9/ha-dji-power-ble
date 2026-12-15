"""Reconnect pacing after the station's Bluetooth link drops."""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

COMPONENT = Path(__file__).parents[1] / "custom_components" / "dji_power_ble"
SPEC = importlib.util.spec_from_file_location(
    "_dji_power_reconnect_tests", COMPONENT / "reconnect.py"
)
assert SPEC and SPEC.loader
reconnect = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(reconnect)


class ReconnectPacerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.pacer = reconnect.ReconnectPacer()

    def test_first_drop_waits_five_seconds(self) -> None:
        self.pacer.link_up(1000.0)

        self.assertEqual(self.pacer.link_lost(1004.0), 5.0)

    def test_links_that_keep_dropping_wait_longer_up_to_two_minutes(self) -> None:
        now = 1000.0
        waits = []
        for _ in range(8):
            self.pacer.link_up(now)
            now += 4.0  # Dropped again four seconds after connecting.
            waits.append(self.pacer.link_lost(now))
            now += waits[-1]

        self.assertEqual(waits, [5.0, 10.0, 20.0, 40.0, 80.0, 120.0, 120.0, 120.0])

    def test_drop_before_the_link_was_up_counts_as_quick(self) -> None:
        self.pacer.link_lost(1000.0)

        self.assertEqual(self.pacer.link_lost(1010.0), 10.0)

    def test_link_that_stayed_up_a_minute_starts_again_at_five_seconds(self) -> None:
        for now in (1000.0, 1010.0, 1030.0):
            self.pacer.link_lost(now)
        self.assertEqual(self.pacer.delay, 20.0)

        self.pacer.link_up(1100.0)
        self.assertEqual(self.pacer.link_lost(1159.0), 40.0)
        self.pacer.link_up(1200.0)
        self.assertEqual(self.pacer.link_lost(1260.0), 5.0)


if __name__ == "__main__":
    unittest.main()
