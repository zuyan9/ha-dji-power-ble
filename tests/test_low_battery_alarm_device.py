"""Synthetic low-battery alarm transactions; no hardware acceptance is implied.

The record is the one a Power 1000 Mini reported: available, alarm on, margin 5.
"""

from __future__ import annotations

import asyncio
import types
import unittest
from unittest.mock import AsyncMock, Mock, call, patch

from tests.test_accessory_device import AccessoryClient
from tests.test_accessory_entities import ADDRESS, _Coordinator, switch
from tests.test_device import FakeBleDevice, device_module, duml
from tests.test_number import _DjiPowerError, _HomeAssistantError, coordinator_module

ON = bytes.fromhex("010105")
OFF = bytes.fromhex("010205")
READ = (duml.GET_COMMAND, bytes.fromhex("002110"))
CLIENT_RULES = bytes.fromhex("0c00") + b"1e00efffff3f"


class LowBatteryAlarmDeviceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.device = device_module.DjiPowerDevice(
            FakeBleDevice(), "ab" * 16, name="Station", model="DJI Power 1000 Mini"
        )
        self.client = AccessoryClient(self.device)
        self.client.values = {0x21: ON}
        self.device._client = self.client
        self.device._write_characteristic = object()
        retry = patch.object(device_module, "READBACK_RETRY_INTERVAL", 0)
        retry.start()
        self.addCleanup(retry.stop)

    def commands(self):
        return [command for command, _ in self.client.requests]

    async def test_switch_uses_fresh_get_set_ack_and_targeted_readback(self):
        for enabled, expected in ((False, OFF), (True, ON)):
            with self.subTest(enabled=enabled):
                self.client.requests.clear()
                await self.device.set_low_battery_alarm(enabled)
                read, write, verify = self.client.requests
                self.assertEqual(read, READ)
                self.assertEqual(verify, READ)
                self.assertEqual(write[0], duml.SET_COMMAND)
                self.assertEqual(
                    duml.parse_keyed_values(write[1]),
                    {0x21: expected, 0x0E: CLIENT_RULES},
                )
                self.assertEqual(self.device.data["key_21"], expected.hex())

    async def test_current_state_is_not_written_again(self):
        await self.device.set_low_battery_alarm(True)
        self.assertEqual(self.client.requests, [READ])

    async def test_missing_or_unavailable_record_is_refused_before_writing(self):
        for name, value, status in (
            ("no such key", None, 2),
            ("marked unavailable", bytes.fromhex("000205"), 0),
            ("unknown switch value", bytes.fromhex("010305"), 0),
            ("no margin", bytes.fromhex("0102"), 0),
            ("longer record", bytes.fromhex("01020500"), 0),
        ):
            with self.subTest(name):
                self.client.requests.clear()
                self.client.values = {} if value is None else {0x21: value}
                self.client.get_status = status.to_bytes(4, "little")
                with self.assertRaisesRegex(
                    device_module.DjiPowerError, "does not offer"
                ):
                    await self.device.set_low_battery_alarm(True)
                self.assertEqual(self.client.requests, [READ])

    async def test_rejected_write_fails_without_readback(self):
        for ack in (
            {0x21: (1).to_bytes(4, "little"), 0x0E: bytes(4)},
            {0x21: bytes(4), 0x0E: (1).to_bytes(4, "little")},
            {0x21: bytes(4)},
        ):
            with self.subTest(ack=ack):
                self.client.requests.clear()
                self.client.ack_override = ack
                with self.assertRaises(device_module.DjiPowerError):
                    await self.device.set_low_battery_alarm(False)
                self.assertEqual(
                    self.commands(), [duml.GET_COMMAND, duml.SET_COMMAND]
                )
                self.assertEqual(self.device.data["key_21"], ON.hex())

    async def test_unconfirmed_switch_fails_after_bounded_readback(self):
        self.client.apply_set = False
        with self.assertRaisesRegex(device_module.DjiPowerError, "did not report"):
            await self.device.set_low_battery_alarm(False)
        self.assertEqual(
            self.commands(),
            [duml.GET_COMMAND, duml.SET_COMMAND]
            + [duml.GET_COMMAND] * (device_module.READBACK_RETRIES + 1),
        )
        self.assertEqual(self.device.data["key_21"], ON.hex())

    async def test_unanswered_first_read_is_a_device_error(self):
        async def swallow(*_args, **_kwargs):
            return None

        self.client.write_gatt_char = swallow
        # Give the request the same short timeout as any timeout around it.
        with (
            patch.object(device_module, "DEFAULT_REQUEST_TIMEOUT", 0.01),
            patch.dict(
                device_module.DjiPowerDevice._request.__kwdefaults__,
                {"timeout": 0.01},
            ),
            self.assertRaisesRegex(device_module.DjiPowerError, "timeout waiting"),
        ):
            await asyncio.wait_for(self.device.set_low_battery_alarm(False), 1)
        self.assertFalse(self.device._operation_lock.locked())
        self.assertEqual(self.device._pending, {})


class LowBatteryAlarmSwitchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.coordinator = _Coordinator("DJI Power 1000 Mini")
        self.coordinator.async_set_low_battery_alarm = AsyncMock()
        self.entities = []
        await self.setup_switches(self.coordinator)

    async def setup_switches(self, coordinator) -> None:
        entry = types.SimpleNamespace(entry_id="station", async_on_unload=Mock())
        hass = types.SimpleNamespace(data={"dji_power_ble": {"station": coordinator}})
        await switch.async_setup_entry(hass, entry, self.entities.extend)

    def alarms(self) -> list:
        return [
            entity for entity in self.entities
            if isinstance(entity, switch.DjiPowerLowBatteryAlarmSwitch)
        ]

    def test_switch_appears_once_an_available_record_is_reported(self) -> None:
        for data in (
            {}, {"key_21": None}, {"key_21": "0101"},
            {"key_21": "000205"},  # Reported, but marked unavailable.
        ):
            with self.subTest(data=data):
                self.coordinator.publish(data)
                self.assertEqual(self.alarms(), [])
        self.coordinator.publish({"key_21": ON.hex()})
        (entity,) = self.alarms()
        self.assertEqual(entity._attr_unique_id, f"{ADDRESS}_low_battery_alarm")
        self.assertEqual(entity._attr_name, "Low battery alarm")
        self.assertEqual(entity._attr_entity_category, "config")
        self.assertTrue(entity.available)
        self.assertIs(entity.is_on, True)
        self.coordinator.publish({"key_21": OFF.hex()})
        self.assertIs(entity.is_on, False)
        self.assertEqual(len(self.alarms()), 1)

    def test_unoffered_record_or_lost_connection_is_unavailable(self) -> None:
        self.coordinator.publish({"key_21": ON.hex()})
        (entity,) = self.alarms()
        for data in ({}, {"key_21": None}, {"key_21": "000105"}, {"key_21": "010305"}):
            with self.subTest(data=data):
                self.coordinator.publish(data)
                self.assertFalse(entity.available)
                self.assertIsNone(entity.is_on)
        self.coordinator.publish({"key_21": ON.hex()})
        self.assertTrue(entity.available)
        self.coordinator.last_update_success = False
        self.assertFalse(entity.available)

    async def test_switching_forwards_without_optimistic_change(self) -> None:
        self.coordinator.publish({"key_21": ON.hex()})
        (entity,) = self.alarms()
        await entity.async_turn_off()
        await entity.async_turn_on()
        self.assertEqual(
            self.coordinator.async_set_low_battery_alarm.await_args_list,
            [call(False), call(True)],
        )
        self.assertIs(entity.is_on, True)

    async def test_unidentified_model_gets_no_switch(self) -> None:
        coordinator = _Coordinator("DJI Power")
        self.entities.clear()
        await self.setup_switches(coordinator)
        coordinator.publish({"key_21": ON.hex()})
        self.assertEqual(self.alarms(), [])
        self.assertEqual(coordinator.listeners, [])


class LowBatteryAlarmCoordinatorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.device = types.SimpleNamespace(
            data={"key_21": ON.hex()}, set_low_battery_alarm=AsyncMock()
        )
        self.coordinator = coordinator_module.DjiPowerCoordinator.__new__(
            coordinator_module.DjiPowerCoordinator
        )
        self.coordinator.device = self.device
        self.coordinator._publish = Mock()

    async def test_publishes_device_state_only_after_confirmed_write(self) -> None:
        async def confirmed_write(enabled: bool) -> None:
            self.coordinator._publish.assert_not_called()
            self.device.data["key_21"] = OFF.hex()

        self.device.set_low_battery_alarm.side_effect = confirmed_write
        await self.coordinator.async_set_low_battery_alarm(False)
        self.device.set_low_battery_alarm.assert_awaited_once_with(False)
        self.coordinator._publish.assert_called_once_with({"key_21": OFF.hex()})
        self.assertIsNot(self.coordinator._publish.call_args.args[0], self.device.data)

    async def test_device_error_is_service_error_without_publishing(self) -> None:
        self.device.set_low_battery_alarm.side_effect = _DjiPowerError(
            "station did not report the requested setting"
        )
        with self.assertRaisesRegex(_HomeAssistantError, "did not report"):
            await self.coordinator.async_set_low_battery_alarm(True)
        self.coordinator._publish.assert_not_called()


if __name__ == "__main__":
    unittest.main()
