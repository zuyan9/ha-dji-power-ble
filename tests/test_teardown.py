"""A failed close or background refresh must not fail an unload or a setup."""

from __future__ import annotations

import asyncio
import types
import unittest
from unittest.mock import AsyncMock

from tests import test_setup as setup_tests
from tests.test_device import BleakError, FakeBleDevice, device_module

integration = setup_tests.integration


def _device() -> device_module.DjiPowerDevice:
    return device_module.DjiPowerDevice(
        FakeBleDevice(), "ab" * 16, name="Mini", model="DJI Power 1000 Mini"
    )


class DeviceTeardownTests(unittest.IsolatedAsyncioTestCase):
    async def test_refresh_error_is_logged_and_the_link_still_closes(self):
        device = _device()

        async def write(*_args, **_kwargs):
            raise BrokenPipeError(32, "Broken pipe")

        client = types.SimpleNamespace(
            is_connected=True, write_gatt_char=write, disconnect=AsyncMock()
        )
        device._client = client
        device._write_characteristic = object()
        with self.assertLogs(device_module._LOGGER, "ERROR") as logs:
            device._start_expansion_refresh()
            task = device._expansion_refresh_task
            await asyncio.wait([task], timeout=1)
        self.assertIsNone(task.exception())
        self.assertIn("background refresh stopped", logs.output[0])

        await device.disconnect()

        client.disconnect.assert_awaited_once_with()
        self.assertFalse(device._disconnecting)

    async def test_close_errors_are_logged_and_the_slot_released(self):
        errors = (
            TimeoutError(),
            EOFError(),
            BrokenPipeError(32, "Broken pipe"),
            AssertionError(),
        )
        for error in errors:
            with self.subTest(error=type(error).__name__):
                device = _device()
                released = []
                device._slot_allocated = True
                device._release_slot_callback = released.append
                client = types.SimpleNamespace(
                    is_connected=True, disconnect=AsyncMock(side_effect=error)
                )
                device._client = client

                with self.assertLogs(device_module._LOGGER, "WARNING") as logs:
                    await device.disconnect()

                client.disconnect.assert_awaited_once_with()
                self.assertFalse(device._disconnecting)
                self.assertEqual(len(released), 1)
                self.assertIn("closing the Bluetooth connection failed", logs.output[0])

    async def test_bleak_close_error_stays_quiet(self):
        device = _device()
        client = types.SimpleNamespace(
            is_connected=True, disconnect=AsyncMock(side_effect=BleakError("gone"))
        )
        device._client = client

        with self.assertNoLogs(device_module._LOGGER, "WARNING"):
            await device.disconnect()

        client.disconnect.assert_awaited_once_with()

    async def test_cancelling_the_close_is_not_swallowed(self):
        device = _device()
        started = asyncio.Event()

        async def close():
            started.set()
            await asyncio.sleep(60)

        device._client = types.SimpleNamespace(is_connected=True, disconnect=close)
        task = asyncio.create_task(device.disconnect())
        await started.wait()
        task.cancel()

        with self.assertRaises(asyncio.CancelledError):
            await task

        self.assertFalse(device._disconnecting)


class EntryTeardownTests(unittest.IsolatedAsyncioTestCase):
    setUp = setup_tests.SetupTests.setUp
    asyncTearDown = setup_tests.SetupTests.asyncTearDown

    async def test_retained_session_that_fails_to_close_does_not_fail_setup(self):
        # A session kept over a reload that the next setup cannot reuse.
        retained = _device()
        client = types.SimpleNamespace(
            is_connected=True, disconnect=AsyncMock(side_effect=TimeoutError())
        )
        retained._client = client
        self.hass.data[integration._RETAINED_CONNECTIONS_KEY] = {
            "entry-1": integration._RetainedConnection(retained)
        }

        with self.assertLogs(device_module._LOGGER, "WARNING"):
            self.assertTrue(await integration.async_setup_entry(self.hass, self.entry))

        client.disconnect.assert_awaited_once_with()
        self.assertFalse(self.hass.data[integration._RETAINED_CONNECTIONS_KEY])


if __name__ == "__main__":
    unittest.main()
