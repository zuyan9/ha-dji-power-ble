"""Low-battery alarm record (0x21) captured from a Power 1000 Mini."""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

MODULE_PATH = (
    Path(__file__).parents[1] / "custom_components" / "dji_power_ble" / "duml.py"
)
SPEC = importlib.util.spec_from_file_location("dji_power_test_alarm", MODULE_PATH)
assert SPEC and SPEC.loader
duml = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = duml
SPEC.loader.exec_module(duml)


def written(current: str, enabled: bool) -> dict[int, bytes]:
    payload = duml.build_low_battery_alarm_set_payload(current, enabled)
    return duml.parse_keyed_values(payload)


class LowBatteryAlarmTests(unittest.TestCase):
    def test_parse(self) -> None:
        self.assertIs(duml.parse_low_battery_alarm("010105"), True)
        self.assertIs(duml.parse_low_battery_alarm("010205"), False)
        self.assertIs(duml.parse_low_battery_alarm(bytes.fromhex("010205")), False)
        for bad in (None, "", "zz", "0103", "010305", "01010500"):
            self.assertIsNone(duml.parse_low_battery_alarm(bad), bad)

    def test_record_marked_unavailable_is_not_offered(self) -> None:
        # Byte 0 is the record's `available` flag; DJI Home hides the setting
        # unless it is 1. Stations report records for features they lack this way.
        for unavailable in ("000105", "000205", "020105", "ff0205"):
            with self.subTest(record=unavailable):
                self.assertIsNone(duml.parse_low_battery_alarm(unavailable))
                with self.assertRaisesRegex(duml.ProtocolError, "does not offer"):
                    duml.build_low_battery_alarm_set_payload(unavailable, True)

    def test_build(self) -> None:
        key = duml.LOW_BATTERY_ALARM_KEY
        self.assertEqual(written("010105", False)[key].hex(), "010205")
        self.assertEqual(written("010205", True)[key].hex(), "010105")
        # Only the switch changes; the margin is kept as reported.
        self.assertEqual(written("010109", False)[key].hex(), "010209")
        # The client rules record follows the setting, as in DJI Home's writes.
        self.assertEqual(
            list(written("010105", False)), [key, duml.RULES_KEY]
        )
        for missing in ("", None, "0101"):
            with self.assertRaises(duml.ProtocolError):
                duml.build_low_battery_alarm_set_payload(missing, True)


if __name__ == "__main__":
    unittest.main()
