"""Offline station capability predicates shared by discovery and writes."""

from __future__ import annotations

import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.test_duml import SYNTHETIC_ECO_MODE, duml

PACKAGE = "_dji_power_capability_tests"
COMPONENT = Path(__file__).parents[1] / "custom_components" / "dji_power_ble"
spec = importlib.util.spec_from_file_location(
    f"{PACKAGE}.features", COMPONENT / "features.py"
)
assert spec and spec.loader
features = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules, {
    PACKAGE: types.ModuleType(PACKAGE),
    f"{PACKAGE}.duml": duml,
}):
    spec.loader.exec_module(features)


class PortCapabilityTests(unittest.TestCase):
    def test_ac_and_car_rows_do_not_require_station_rule_11(self):
        rows = [{"type": kind, "seq": 0, "sw": 2} for kind in range(2, 8)]
        for rules in (None, [], [21], [11], [11, 21]):
            with self.subTest(rules=rules):
                expected = range(2, 8) if rules and 11 in rules else (2, 7)
                self.assertEqual(
                    set(features.eligible_port_switches({
                        "power_switches": rows, "station_rules": rules,
                    })),
                    {(kind, 0) for kind in expected},
                )

    def test_derived_cached_flag_cannot_override_missing_rules(self):
        data = {
            "power_switches": [{"type": 5, "seq": 1, "sw": 1}],
            "port_switches_offered": True,
        }
        self.assertEqual(features.eligible_port_switches(data), {})
        data["station_rules"] = [11]
        data["port_switches_offered"] = False
        self.assertEqual(set(features.eligible_port_switches(data)), {(5, 1)})

    def test_unknown_invalid_and_ambiguous_rows_are_never_offered(self):
        valid = {"type": 5, "seq": 1, "sw": 1}
        for invalid in (
            None, {}, {"type": 99, "seq": 1, "sw": 1},
            {"type": 5, "seq": True, "sw": 1},
            {"type": 5, "seq": 256, "sw": 1},
            {"type": 5, "seq": 1, "sw": True},
            {"type": 5, "seq": 1, "sw": 0},
        ):
            with self.subTest(row=invalid):
                self.assertEqual(features.eligible_port_switches({
                    "station_rules": [11], "power_switches": [invalid],
                }), {})
        for other in (valid, valid | {"sw": 0}):
            self.assertEqual(features.eligible_port_switches({
                "station_rules": [11], "power_switches": [valid, other],
            }), {})

    def test_missing_or_malformed_rules_never_offer_gated_ports(self):
        for rules in (None, "11", [True], [11, "21"], [-1, 11]):
            with self.subTest(rules=rules):
                self.assertFalse(features.station_rule_enabled({
                    "station_rules": rules,
                }, 11))


class FeatureCapabilityTests(unittest.TestCase):
    def test_feature_support_by_model(self):
        for feature in features.ModelFeature:
            for model in duml.MODEL_NAMES.values():
                expected = (
                    feature != features.ModelFeature.DISPLAY_SETTINGS
                    or model == "DJI Power 1000 V2"
                )
                self.assertEqual(features.supports_feature(model, feature), expected)
            self.assertFalse(features.supports_feature("DJI Power", feature))

    def test_schedule_requires_reported_list_available_eco_and_rule_5(self):
        data = {"time_periods": [], "eco_available": True, "station_rules": [5]}
        feature = features.ModelFeature.TARIFF_SCHEDULE
        self.assertTrue(features.feature_available(data, feature))
        for change in (
            {"time_periods": None}, {"eco_available": False}, {"station_rules": []},
        ):
            with self.subTest(change=change):
                self.assertFalse(features.feature_available(data | change, feature))

    def test_tou_requires_active_record_and_both_rules(self):
        data = {
            "eco_available": True, "station_rules": [5, 6],
            "power_adjustment": "Manual",
        }
        feature = features.ModelFeature.TOU_POWER_CONTROL
        self.assertTrue(features.feature_available(data, feature))
        self.assertTrue(features.feature_available(data | {
            "power_adjustment": "Automatic",
        }, feature))
        for change in (
            {"eco_available": False}, {"station_rules": [5]},
            {"station_rules": [6]}, {"power_adjustment": None},
        ):
            with self.subTest(change=change):
                self.assertFalse(features.feature_available(data | change, feature))

    def test_recharge_mode_requires_rule_8_and_one_selected_speed(self):
        # 500 W selected and 1000 W, as a Power 1000 Mini reports them.
        speeds = "1f10060001f4010000011f10060002e803000002"
        data = {"key_1e": speeds, "station_rules": [8]}
        feature = features.ModelFeature.RECHARGE_MODE
        self.assertTrue(features.feature_available(data, feature))
        for change in (
            {"station_rules": [7]}, {"station_rules": None}, {"key_1e": None},
            {"key_1e": speeds[:20]},  # One speed.
            {"key_1e": speeds[:18] + "02" + speeds[20:]},  # None selected.
            {"key_1e": speeds[:-2] + "01"},  # Two selected.
        ):
            with self.subTest(change=change):
                self.assertFalse(features.feature_available(data | change, feature))

    def test_light_requires_rule_7_and_a_valid_record(self):
        # Off at full brightness, and the rules, as a Power 1000 Mini reports them.
        data = {
            "key_1b": "01640a64",
            "station_rules": [
                0, 1, 2, 3, 7, 8, 9, 11, 12, 13, 14, 16, 19, 20, 21, 22, 23,
            ],
        }
        feature = features.ModelFeature.LIGHT_CONTROLS
        self.assertTrue(features.feature_available(data, feature))
        for change in (
            {"station_rules": [8]}, {"station_rules": None}, {"key_1b": None},
            {"key_1b": "01640a"},  # Three bytes.
            {"key_1b": "04640a64"},  # Unknown mode.
            {"key_1b": "01640a09"},  # Brightness below its minimum.
        ):
            with self.subTest(change=change):
                self.assertFalse(features.feature_available(data | change, feature))

    def test_low_battery_alarm_requires_an_available_record_and_no_rule(self):
        feature = features.ModelFeature.LOW_BATTERY_ALARM
        # Available with the alarm on or off, as a Power 1000 Mini reports it.
        for record in ("010105", "010205"):
            for rules in (None, [], [8, 11]):
                with self.subTest(record=record, rules=rules):
                    self.assertTrue(features.feature_available(
                        {"key_21": record, "station_rules": rules}, feature
                    ))
        for record in (
            None, "", "0101", "01010500",
            "000205",  # Reported, but marked unavailable.
            "010005", "010305",  # Unknown switch values.
        ):
            with self.subTest(record=record):
                self.assertFalse(
                    features.feature_available({"key_21": record}, feature)
                )
        self.assertFalse(features.feature_available({}, feature))

    def test_eco_availability_clears_on_short_record_and_survives_unrelated_data(self):
        for value, expected in (
            (b"\x01" + SYNTHETIC_ECO_MODE[1:], True),
            (b"\x00" + SYNTHETIC_ECO_MODE[1:], False),
            (b"", None), (b"\x01", None),
        ):
            with self.subTest(length=len(value), expected=expected):
                self.assertIs(duml.parse_telemetry(
                    duml.build_keyed_set_payload([(0x18, value)])
                )["eco_available"], expected)
        self.assertNotIn("eco_available", duml.parse_telemetry(
            duml.build_keyed_set_payload([(0x02, b"\x00")])
        ))
