"""Offline checks for the light entity and its coordinator bridge."""

from __future__ import annotations

import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from tests.test_number import (
    _DjiPowerError,
    _Entity,
    _HomeAssistantError,
    _module,
    _ServiceValidationError,
    coordinator_module,
)

COMPONENT = Path(__file__).parents[1] / "custom_components" / "dji_power_ble"
PACKAGE = "_dji_power_light_tests"
# A Power 1000 Mini's records: mode, brightness maximum, minimum, brightness.
OFF, ON, DIM, SOS = "01640a64", "02640a64", "02640a35", "03640a64"
# The station rules a Power 1000 Mini reported.
MINI_RULES = [0, 1, 2, 3, 7, 8, 9, 11, 12, 13, 14, 16, 19, 20, 21, 22, 23]


def _scale(source: tuple[int, int], target: tuple[int, int], value: float) -> float:
    """Scale between inclusive ranges as Home Assistant's light helpers do."""
    return (value - source[0] + 1) * (target[1] - target[0] + 1) / (
        source[1] - source[0] + 1
    ) + target[0] - 1


def _load_light() -> types.ModuleType:
    """Load the real light platform with isolated Home Assistant interfaces."""
    modules = {
        PACKAGE: _module(PACKAGE, __path__=[str(COMPONENT)]),
        f"{PACKAGE}.entity": _module(f"{PACKAGE}.entity", DjiPowerEntity=_Entity),
        "homeassistant": _module("homeassistant"),
        "homeassistant.components": _module("homeassistant.components"),
        "homeassistant.components.light": _module(
            "homeassistant.components.light",
            ATTR_BRIGHTNESS="brightness",
            ATTR_EFFECT="effect",
            ColorMode=types.SimpleNamespace(BRIGHTNESS="brightness"),
            LightEntity=type("LightEntity", (), {}),
            LightEntityFeature=types.SimpleNamespace(EFFECT=4),
        ),
        "homeassistant.config_entries": _module(
            "homeassistant.config_entries", ConfigEntry=object
        ),
        "homeassistant.const": _module("homeassistant.const", CONF_ADDRESS="address"),
        "homeassistant.core": _module(
            "homeassistant.core", HomeAssistant=object, callback=lambda method: method
        ),
        "homeassistant.exceptions": _module(
            "homeassistant.exceptions", ServiceValidationError=_ServiceValidationError
        ),
        "homeassistant.helpers": _module("homeassistant.helpers"),
        "homeassistant.helpers.entity_platform": _module(
            "homeassistant.helpers.entity_platform", AddEntitiesCallback=object
        ),
        "homeassistant.util": _module("homeassistant.util"),
        "homeassistant.util.color": _module(
            "homeassistant.util.color",
            brightness_to_value=lambda scale, value: _scale((1, 255), scale, value),
            value_to_brightness=lambda scale, value: min(
                255, max(1, round(_scale(scale, (1, 255), value)))
            ),
        ),
    }
    with patch.dict(sys.modules, modules):
        spec = importlib.util.spec_from_file_location(
            f"{PACKAGE}.light", COMPONENT / "light.py"
        )
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    return module


light = _load_light()


class LightEntityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await self.setup_model("DJI Power 1000 Mini")

    async def setup_model(self, model: str) -> None:
        self.listeners = []
        self.entities = []
        self.coordinator = types.SimpleNamespace(
            entry=types.SimpleNamespace(data={"address": "AA:BB:CC:DD:EE:FF"}),
            device=types.SimpleNamespace(model=model),
            last_update_success=True,
            data={},
            async_add_listener=(
                lambda listener: self.listeners.append(listener) or Mock()
            ),
            async_set_light=AsyncMock(),
        )
        entry = types.SimpleNamespace(entry_id="station", async_on_unload=Mock())
        hass = types.SimpleNamespace(
            data={"dji_power_ble": {"station": self.coordinator}}
        )
        await light.async_setup_entry(hass, entry, self.entities.extend)

    def publish(self, record: str | None = None, rules: object = MINI_RULES) -> None:
        self.coordinator.data = {"key_1b": record, "station_rules": rules}
        for listener in self.listeners:
            listener()

    def test_light_appears_once_rule_7_and_a_record_are_reported(self) -> None:
        for record, rules in ((OFF, None), (OFF, [8, 11]), (None, [7])):
            with self.subTest(record=record, rules=rules):
                self.publish(record, rules)
                self.assertEqual(self.entities, [])
        self.publish(OFF)
        self.assertEqual(
            [type(entity) for entity in self.entities], [light.DjiPowerLight]
        )
        entity = self.entities[0]
        self.assertEqual(entity._attr_unique_id, "AA:BB:CC:DD:EE:FF_light")
        self.assertTrue(entity.available)
        self.assertIs(entity.is_on, False)
        self.publish(ON)
        self.assertIs(entity.is_on, True)
        self.assertEqual(len(self.entities), 1)

    async def test_station_data_offers_the_light_on_every_known_model(self) -> None:
        for model in ("DJI Power 1000 V2", "DJI Power 2000"):
            with self.subTest(model=model):
                await self.setup_model(model)
                self.publish(ON, [7])
                self.assertEqual(len(self.entities), 1)
        await self.setup_model("DJI Power")
        self.assertEqual(self.listeners, [])
        self.publish(ON, [7])
        self.assertEqual(self.entities, [])

    def test_missing_rule_record_or_connection_is_unavailable(self) -> None:
        self.publish(ON)
        entity = self.entities[0]
        for record, rules in (
            (ON, None), (ON, [8]), (None, MINI_RULES), ("02640a", MINI_RULES),
        ):
            with self.subTest(record=record, rules=rules):
                self.publish(record, rules)
                self.assertFalse(entity.available)
        self.publish(ON)
        self.assertTrue(entity.available)
        self.coordinator.last_update_success = False
        self.assertFalse(entity.available)

    def test_reported_mode_brightness_and_effect(self) -> None:
        self.publish(OFF)
        entity = self.entities[0]
        for record, is_on, brightness, effect in (
            (OFF, False, 255, None),
            (ON, True, 255, None),
            (DIM, True, 123, None),
            ("02640a0a", True, 3, None),
            (SOS, True, 255, "SOS"),
        ):
            with self.subTest(record=record):
                self.publish(record)
                self.assertIs(entity.is_on, is_on)
                self.assertEqual(entity.brightness, brightness)
                self.assertEqual(entity.effect, effect)
        self.publish(None)
        self.assertIsNone(entity.is_on)
        self.assertIsNone(entity.brightness)
        self.assertIsNone(entity.effect)

    async def test_turn_on_forwards_the_mode_and_station_brightness(self) -> None:
        self.publish(OFF)
        entity = self.entities[0]
        for record, service_data, mode, brightness in (
            (OFF, {}, 2, None),
            (OFF, {"brightness": 255}, 2, 100),
            (ON, {"brightness": 128}, 2, 55),
            (ON, {"brightness": 3}, 2, 10),
            # Home Assistant's lowest brightness scales to 9, under the minimum.
            (ON, {"brightness": 1}, 2, 10),
            (ON, {"effect": "SOS"}, 3, None),
            (OFF, {"effect": "SOS", "brightness": 128}, 3, 55),
        ):
            with self.subTest(record=record, service_data=service_data):
                self.publish(record)
                self.coordinator.async_set_light.reset_mock()
                await entity.async_turn_on(**service_data)
                self.coordinator.async_set_light.assert_awaited_once_with(
                    mode=mode, brightness=brightness
                )
                # The state follows the station, never the request.
                self.assertIs(entity.is_on, record != OFF)

    async def test_every_reported_brightness_is_written_back_unchanged(self) -> None:
        self.publish(ON)
        entity = self.entities[0]
        for minimum, maximum in ((10, 100), (0, 100), (1, 50)):
            for value in range(minimum, maximum + 1):
                self.publish(bytes((2, maximum, minimum, value)).hex())
                self.coordinator.async_set_light.reset_mock()
                await entity.async_turn_on(brightness=entity.brightness)
                self.coordinator.async_set_light.assert_awaited_once_with(
                    mode=2, brightness=value
                )
            for brightness in (1, 255):
                await entity.async_turn_on(brightness=brightness)
                self.assertIn(
                    self.coordinator.async_set_light.await_args.kwargs["brightness"],
                    range(minimum, maximum + 1),
                )

    async def test_turn_on_without_the_effect_leaves_sos(self) -> None:
        # Without the effect, a turn-on or brightness change writes mode 2 (on).
        self.publish(SOS)
        entity = self.entities[0]
        for service_data, brightness in (({}, None), ({"brightness": 128}, 55)):
            with self.subTest(service_data=service_data):
                self.coordinator.async_set_light.reset_mock()
                await entity.async_turn_on(**service_data)
                self.coordinator.async_set_light.assert_awaited_once_with(
                    mode=2, brightness=brightness
                )

    async def test_turn_off_forwards_mode_off(self) -> None:
        for record in (ON, SOS, OFF):
            with self.subTest(record=record):
                self.publish(record)
                self.coordinator.async_set_light.reset_mock()
                await self.entities[0].async_turn_off()
                self.coordinator.async_set_light.assert_awaited_once_with(mode=1)

    async def test_unknown_effect_or_missing_record_is_not_forwarded(self) -> None:
        self.publish(ON)
        entity = self.entities[0]
        for effect in ("sos", "rainbow", ""):
            with (
                self.subTest(effect=effect),
                self.assertRaisesRegex(_ServiceValidationError, "SOS effect"),
            ):
                await entity.async_turn_on(effect=effect)
        self.publish(None)
        with self.assertRaisesRegex(_ServiceValidationError, "did not report"):
            await entity.async_turn_on()
        self.coordinator.async_set_light.assert_not_awaited()


class LightCoordinatorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.device = types.SimpleNamespace(
            data={"key_1b": OFF}, set_light=AsyncMock()
        )
        self.coordinator = coordinator_module.DjiPowerCoordinator.__new__(
            coordinator_module.DjiPowerCoordinator
        )
        self.coordinator.device = self.device
        self.coordinator._publish = Mock()

    async def test_publishes_device_state_only_after_confirmed_write(self) -> None:
        async def confirmed_write(**changes: int | None) -> None:
            self.coordinator._publish.assert_not_called()
            self.device.data["key_1b"] = DIM

        self.device.set_light.side_effect = confirmed_write
        await self.coordinator.async_set_light(mode=2, brightness=53)
        self.device.set_light.assert_awaited_once_with(mode=2, brightness=53)
        self.coordinator._publish.assert_called_once_with({"key_1b": DIM})
        self.assertIsNot(self.coordinator._publish.call_args.args[0], self.device.data)

    async def test_write_error_is_service_error_without_publishing(self) -> None:
        self.device.set_light.side_effect = _DjiPowerError(
            "timeout waiting for 0x60 response"
        )
        with self.assertRaisesRegex(_HomeAssistantError, "timeout waiting"):
            await self.coordinator.async_set_light(mode=1)
        self.coordinator._publish.assert_not_called()


if __name__ == "__main__":
    unittest.main()
