"""Synthetic light transactions; no hardware acceptance is implied.

The records are the ones a Power 1000 Mini reported: mode, brightness maximum,
brightness minimum, brightness.
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from tests.test_accessory_device import AccessoryClient
from tests.test_device import FakeBleDevice, device_module, duml

OFF = bytes.fromhex("01640a64")
ON = bytes.fromhex("02640a64")
READ = (duml.GET_COMMAND, bytes.fromhex("001b10"))
CLIENT_RULES = bytes.fromhex("0c00") + b"1e00efffff3f"


class SilentClient(AccessoryClient):
    """Accept every request and never answer it."""

    async def write_gatt_char(self, uuid, value, *, response):  # noqa: ARG002
        packet = duml.DumlPacket.decode(value)
        self.requests.append(
            (packet.command_id, self.device._decode_payload(packet))
        )


class LightDeviceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.device = device_module.DjiPowerDevice(
            FakeBleDevice(), "ab" * 16, name="Station", model="DJI Power 1000 Mini"
        )
        self.client = AccessoryClient(self.device)
        self.client.values = {0x1B: OFF}
        self.device._client = self.client
        self.device._write_characteristic = object()
        retry = patch.object(device_module, "READBACK_RETRY_INTERVAL", 0)
        retry.start()
        self.addCleanup(retry.stop)

    def commands(self):
        return [command for command, _ in self.client.requests]

    async def test_change_uses_fresh_get_set_ack_and_targeted_readback(self):
        for change, expected in (
            ({"mode": 2}, "02640a64"),
            ({"brightness": 53}, "02640a35"),
            ({"mode": 3}, "03640a35"),
            ({"mode": 2, "brightness": 10}, "02640a0a"),
            ({"mode": 1}, "01640a0a"),
        ):
            with self.subTest(change=change):
                self.client.requests.clear()
                await self.device.set_light(**change)
                read, write, verify = self.client.requests
                self.assertEqual(read, READ)
                self.assertEqual(verify, READ)
                self.assertEqual(write[0], duml.SET_COMMAND)
                self.assertEqual(
                    duml.parse_keyed_values(write[1]),
                    {0x1B: bytes.fromhex(expected), 0x0E: CLIENT_RULES},
                )
                self.assertEqual(self.device.data["key_1b"], expected)

    async def test_reported_setting_is_not_written_again(self):
        for change in ({"mode": 1}, {"brightness": 100}, {}):
            with self.subTest(change=change):
                self.client.requests.clear()
                await self.device.set_light(**change)
                self.assertEqual(self.client.requests, [READ])

    async def test_value_outside_the_reported_range_is_refused_before_writing(self):
        for change, message in (
            ({"brightness": 9}, "10-100"),
            ({"brightness": 101}, "10-100"),
            ({"mode": 4}, "off, on or SOS"),
        ):
            with self.subTest(change=change):
                self.client.requests.clear()
                with self.assertRaisesRegex(device_module.DjiPowerError, message):
                    await self.device.set_light(**change)
                self.assertEqual(self.client.requests, [READ])

    async def test_missing_or_unknown_record_is_refused_before_writing(self):
        for name, value, status in (
            ("no such key", None, 2),
            ("three bytes", OFF[:3], 0),
            ("unknown mode", b"\x04" + OFF[1:], 0),
            ("brightness above its maximum", OFF[:3] + b"\x65", 0),
            ("minimum above maximum", bytes.fromhex("010a640a"), 0),
        ):
            with self.subTest(name):
                self.client.requests.clear()
                self.client.values = {} if value is None else {0x1B: value}
                self.client.get_status = status.to_bytes(4, "little")
                with self.assertRaisesRegex(
                    device_module.DjiPowerError, "did not report a light"
                ):
                    await self.device.set_light(mode=2)
                self.assertEqual(self.client.requests, [READ])

    async def test_incomplete_first_read_is_refused_before_writing(self):
        for status in (1, 3):
            with self.subTest(status=status):
                self.client.requests.clear()
                self.client.get_status = status.to_bytes(4, "little")
                with self.assertRaisesRegex(
                    device_module.DjiPowerError, "complete config"
                ):
                    await self.device.set_light(mode=2)
                self.assertEqual(self.client.requests, [READ])

    async def test_rejected_write_fails_without_readback(self):
        for ack in (
            {0x1B: (1).to_bytes(4, "little"), 0x0E: bytes(4)},
            {0x1B: bytes(4), 0x0E: (1).to_bytes(4, "little")},
            {0x1B: bytes(4)},
        ):
            with self.subTest(ack=ack):
                self.client.requests.clear()
                self.client.ack_override = ack
                with self.assertRaises(device_module.DjiPowerError):
                    await self.device.set_light(mode=2)
                self.assertEqual(
                    self.commands(), [duml.GET_COMMAND, duml.SET_COMMAND]
                )
                self.assertEqual(self.device.data["key_1b"], OFF.hex())

    async def test_unconfirmed_write_fails_after_bounded_readback(self):
        self.client.apply_set = False
        with self.assertRaisesRegex(device_module.DjiPowerError, "did not report"):
            await self.device.set_light(mode=2)
        self.assertEqual(
            self.commands(),
            [duml.GET_COMMAND, duml.SET_COMMAND]
            + [duml.GET_COMMAND] * (device_module.READBACK_RETRIES + 1),
        )
        self.assertEqual(self.device.data["key_1b"], OFF.hex())

    async def test_readback_waits_for_every_requested_field(self):
        # The station reports the new mode before the new brightness.
        replies = iter((ON, bytes.fromhex("02640a35")))
        self.client.readback = lambda key, current: next(replies)
        await self.device.set_light(mode=2, brightness=53)
        self.assertEqual(
            self.commands(),
            [duml.GET_COMMAND, duml.SET_COMMAND, duml.GET_COMMAND, duml.GET_COMMAND],
        )
        self.assertEqual(self.device.data["key_1b"], "02640a35")

    async def test_unanswered_first_read_is_a_device_error(self):
        self.client = self.device._client = SilentClient(self.device)
        # Shorten the request's own timeout and the constant a deadline around
        # the read would use: that one expires first and is a bare TimeoutError.
        with (
            patch.object(device_module, "DEFAULT_REQUEST_TIMEOUT", 0.01),
            patch.dict(
                device_module.DjiPowerDevice._request.__kwdefaults__, timeout=0.01
            ),
            self.assertRaisesRegex(
                device_module.DjiPowerError, "timeout waiting for 0x60"
            ),
        ):
            await self.device.set_light(mode=2)
        self.assertEqual(self.client.requests, [READ])
        self.assertFalse(self.device._operation_lock.locked())


if __name__ == "__main__":
    unittest.main()
