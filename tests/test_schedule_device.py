"""Offline schedule transactions; these do not emulate Power 2000 firmware."""

from __future__ import annotations

import asyncio
import struct
import unittest
from unittest.mock import AsyncMock, call, patch

from tests.test_device import (
    FakeBleDevice,
    StationClient,
    device_module,
    duml,
    requested_config_keys,
)
from tests.test_duml import SYNTHETIC_ECO_MODE

AVAILABLE_ECO = b"\x01" + SYNTHETIC_ECO_MODE[1:]
STATION_RULES = b"\x08\x00" + b"08002000"

PEAK = {"type": "peak", "start": "17:00", "end": "20:00"}
OFF_PEAK = {"type": "off_peak", "start": "00:30", "end": "05:30"}
# Independent synthetic readback fixture. The app reads rows by their enclosing
# schema, without depending on each child's tag value.
PEAK_VALUE = struct.pack("<HHBBIBBBB", 0x1017, 10, 1, 1, 127, 17, 0, 20, 0)
OVERLAPPING_PERIODS = [
    {"type": "peak", "days": ["mon"], "start": "01:00", "end": "03:00"},
    {"type": "off_peak", "days": ["sun"], "start": "22:00", "end": "02:00"},
]
OVERLAPPING_VALUE = struct.pack("<HHBBIBBBB", 0x1017, 10, 2, 2, 64, 22, 0, 2, 0)
OVERLAPPING_VALUE += struct.pack("<HHBBIBBBB", 0x1017, 10, 1, 2, 1, 1, 0, 3, 0)


class TimePeriodsClient(StationClient):
    """Reply to actual encoded GET/SET packets with synthetic keyed data."""

    def __init__(self, device):
        super().__init__(device, encrypted=False)
        self.values = {0x16: PEAK_VALUE, 0x18: AVAILABLE_ECO, 0x0E: STATION_RULES}
        self.ack = {0x16: bytes(4), 0x0E: bytes(4)}
        self.apply_set = True
        self.did_set = False
        self.omit_after_set = False
        self.invalid_after_set = False
        # How the station stores a written list; by default as it was sent.
        self.store = bytes
        # The client rules record that must accompany the written rows.
        self.rules = b"1e00efffff3f"

    async def write_gatt_char(self, uuid, value, *, response):  # noqa: ARG002
        request = duml.DumlPacket.decode(value)
        self.requests.append((request.command_id, request.payload))
        if request.command_id == duml.GET_COMMAND:
            entries = []
            for key in requested_config_keys(request.payload):
                if key in self.values and not (self.did_set and self.omit_after_set):
                    current = self.values[key]
                    if key == 0x16 and self.did_set and self.invalid_after_set:
                        current = b"\x16\x00\x0a\x00\x01"
                    entries.append((key, current))
            reply = bytes(4) + duml.build_keyed_set_payload(entries, timestamp_ms=1)
        elif request.command_id == duml.SET_COMMAND:
            requested = duml.parse_keyed_values(request.payload)
            assert set(requested) == {0x16, 0x0E}
            assert requested[0x0E] == b"\x0c\x00" + self.rules
            self.did_set = True
            if self.apply_set and self.ack == {0x16: bytes(4), 0x0E: bytes(4)}:
                self.values[0x16] = self.store(requested[0x16])
            reply = duml.build_keyed_set_payload(self.ack.items(), timestamp_ms=1)
        else:
            raise AssertionError(f"unexpected command {request.command_id}")
        self.send(request.command_id, reply, sequence=request.sequence, flags=0x80)


class TimePeriodsDeviceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.device = device_module.DjiPowerDevice(
            FakeBleDevice(), "ab" * 16, name="Station", model="DJI Power 2000"
        )
        self.client = TimePeriodsClient(self.device)
        self.device._client = self.client
        self.device._write_characteristic = object()
        sleeper = patch.object(device_module.asyncio, "sleep", new_callable=AsyncMock)
        self.sleep = sleeper.start()
        self.addCleanup(sleeper.stop)

    def set_mode(self, mode):
        eco = bytearray(AVAILABLE_ECO)
        eco[1] = mode
        self.client.values[0x18] = bytes(eco)

    async def test_other_models_reject_writes_before_any_ble_request(self):
        for model in (
            "DJI Power",
            "DJI Power (0xFF)",
        ):
            with self.subTest(model=model):
                self.device.model = model
                with self.assertRaisesRegex(
                    device_module.DjiPowerError, "not supported on this model"
                ):
                    await self.device.set_time_periods([OFF_PEAK])
                self.assertEqual(self.client.requests, [])

    async def test_known_models_discover_optional_schedule_after_initialization(self):
        for model in ("DJI Power 2000", "DJI Power Auro 2000 Elite",
                      "DJI Power 1000 V2", "DJI Power 1000 Mini"):
            with self.subTest(model=model):
                self.device.model = model
                self.client.requests.clear()
                await self.device.refresh_config()
                self.assertNotIn((duml.GET_COMMAND, b"\x00\x16\x10"),
                                 self.client.requests)
                await self.device._discover_capabilities()
                self.assertEqual(self.device.data["time_periods"],
                                 duml.normalize_time_periods([PEAK]))

    async def test_mini_schedule_uses_reported_capability(self):
        self.device.model = "DJI Power 1000 Mini"
        await self.device.set_time_periods([OFF_PEAK])
        self.assertTrue(self.client.did_set)

    async def test_fresh_rules_and_availability_override_cached_capability(self):
        for rules, available in ((b"\x04\x00" + b"0000", 1), (STATION_RULES, 0)):
            with self.subTest(rules=rules, available=available):
                self.device.data.update(station_rules=[5], eco_available=True)
                self.client.values[0x0E] = rules
                self.client.values[0x18] = bytes([available]) + AVAILABLE_ECO[1:]
                with self.assertRaisesRegex(
                    device_module.DjiPowerError, "does not offer"
                ):
                    await self.device.set_time_periods([OFF_PEAK])
                self.assertFalse(self.client.did_set)

    async def test_auro_replaces_and_confirms_the_schedule(self):
        self.device.model = "DJI Power Auro 2000 Elite"
        await self.device.set_time_periods([OFF_PEAK])
        self.assertEqual(
            [command for command, _ in self.client.requests],
            [duml.GET_COMMAND, duml.GET_COMMAND, duml.GET_COMMAND,
             duml.SET_COMMAND, duml.GET_COMMAND],
        )
        self.assertEqual(
            self.device.data["time_periods"], duml.normalize_time_periods([OFF_PEAK])
        )

    async def test_editor_read_returns_fresh_independent_schedule(self):
        self.device.data["time_periods"] = duml.normalize_time_periods([OFF_PEAK])

        periods = await self.device.get_time_periods()

        self.assertEqual(periods, duml.normalize_time_periods([PEAK]))
        self.assertEqual(
            self.client.requests, [(duml.GET_COMMAND, body) for body in
                                   (b"\x00\x16\x10", b"\x00\x18\x10", b"\x00\x0e\x10")]
        )
        periods[0]["days"].clear()
        periods[0]["start"] = "01:00"
        self.assertEqual(
            self.device.data["time_periods"], duml.normalize_time_periods([PEAK])
        )

    async def test_editor_read_accepts_explicit_empty_schedule(self):
        self.client.values[0x16] = b""
        self.assertEqual(await self.device.get_time_periods(), [])

    async def test_overlapping_station_schedule_can_be_read_and_repaired(self):
        self.client.values[0x16] = OVERLAPPING_VALUE

        original = await self.device.get_time_periods()

        self.assertEqual(original, OVERLAPPING_PERIODS)
        self.assertEqual(self.device.data["time_periods"], OVERLAPPING_PERIODS)
        original[0]["days"].append("tue")
        self.assertEqual(self.device.data["time_periods"], OVERLAPPING_PERIODS)
        repaired = [
            {**OVERLAPPING_PERIODS[0], "start": "02:00"}, OVERLAPPING_PERIODS[1]
        ]

        await self.device.set_time_periods(
            repaired, expected_periods=list(reversed(OVERLAPPING_PERIODS))
        )

        self.assertTrue(self.client.did_set)
        self.assertEqual(self.device.data["time_periods"], repaired)

    async def test_stale_overlapping_baseline_still_rejects_writes(self):
        with self.assertRaises(device_module.DjiPowerScheduleChangedError):
            await self.device.set_time_periods(
                [OFF_PEAK], expected_periods=OVERLAPPING_PERIODS
            )
        self.assertFalse(self.client.did_set)

    async def test_overlapping_request_is_rejected_before_reading(self):
        with self.assertRaisesRegex(device_module.DjiPowerError, "overlap"):
            await self.device.set_time_periods(OVERLAPPING_PERIODS)
        self.assertEqual(self.client.requests, [])

    async def test_editor_read_rejects_unsupported_model_before_io(self):
        self.device.model = "DJI Power"
        with self.assertRaisesRegex(
            device_module.DjiPowerError, "not supported on this model"
        ):
            await self.device.get_time_periods()
        self.assertEqual(self.client.requests, [])

    async def test_editor_read_does_not_reuse_missing_or_invalid_schedule(self):
        for value in (None, b"bad"):
            with self.subTest(value=value):
                self.device.data["time_periods"] = duml.normalize_time_periods([PEAK])
                if value is None:
                    self.client.values.pop(0x16, None)
                else:
                    self.client.values[0x16] = value
                with self.assertRaises(device_module.DjiPowerError):
                    await self.device.get_time_periods()
                self.assertIsNone(self.device.data["time_periods"])
                self.assertFalse(self.device._operation_lock.locked())

    async def test_unreadable_record_is_kept_for_diagnostics_until_omitted(self):
        # Rows of an unknown type and of nine bytes: read, but not understood.
        for unreadable in (
            PEAK_VALUE[:4] + b"\x03" + PEAK_VALUE[5:],
            struct.pack("<HH", 0x1017, 9) + PEAK_VALUE[4:13],
        ):
            for write in (False, True):
                with self.subTest(unreadable=unreadable, write=write):
                    self.client.values[0x16] = unreadable
                    with self.assertRaisesRegex(
                        device_module.DjiPowerError, "omitted or returned invalid"
                    ):
                        if write:
                            await self.device.set_time_periods([OFF_PEAK])
                        else:
                            await self.device.get_time_periods()
                    self.assertIsNone(self.device.data["time_periods"])
                    self.assertEqual(self.device.data["key_16"], unreadable.hex())
                    self.assertFalse(self.client.did_set)

        self.client.values.pop(0x16)
        with self.assertRaises(device_module.DjiPowerError):
            await self.device.get_time_periods()
        self.assertIsNone(self.device.data["key_16"])

    async def test_unreadable_readback_after_a_write_is_kept_for_diagnostics(self):
        self.client.invalid_after_set = True
        with self.assertRaises(device_module.DjiPowerError):
            await self.device.set_time_periods([OFF_PEAK])
        self.assertTrue(self.client.did_set)
        self.assertIsNone(self.device.data["time_periods"])
        self.assertEqual(self.device.data["key_16"], "16000a0001")

    async def test_stale_editor_snapshot_rejects_write_without_set(self):
        self.device.data["time_periods"] = []
        with self.assertRaises(device_module.DjiPowerScheduleChangedError):
            await self.device.set_time_periods([OFF_PEAK], expected_periods=[])
        self.assertEqual(
            [cmd for cmd, _ in self.client.requests],
            [duml.GET_COMMAND, duml.GET_COMMAND, duml.GET_COMMAND],
        )
        self.assertFalse(self.client.did_set)
        self.assertEqual(
            self.device.data["time_periods"], duml.normalize_time_periods([PEAK])
        )

    async def test_stale_snapshot_can_retry_already_applied_schedule(self):
        await self.device.set_time_periods([PEAK], expected_periods=[OFF_PEAK])
        self.assertFalse(self.client.did_set)
        self.assertEqual(
            [cmd for cmd, _ in self.client.requests],
            [duml.GET_COMMAND, duml.GET_COMMAND, duml.GET_COMMAND],
        )

    async def test_stale_snapshot_noop_still_checks_empty_schedule_mode(self):
        self.client.values[0x16] = b""
        self.set_mode(2)
        with self.assertRaises(device_module.DjiPowerError):
            await self.device.set_time_periods([], expected_periods=[PEAK])
        self.assertFalse(self.client.did_set)

    async def test_expected_snapshot_normalizes_period_and_day_order(self):
        schedule = [PEAK, OFF_PEAK]
        payload = duml.build_time_periods_set_payload(schedule)
        self.client.values[0x16] = duml.parse_keyed_values(payload)[0x16]
        expected = [
            {**OFF_PEAK, "days": list(reversed(duml.TIME_PERIOD_DAYS))}, PEAK
        ]

        await self.device.set_time_periods([OFF_PEAK], expected_periods=expected)

        self.assertTrue(self.client.did_set)
        self.assertEqual(
            self.device.data["time_periods"], duml.normalize_time_periods([OFF_PEAK])
        )

    async def test_invalid_expected_snapshot_is_rejected_before_reading(self):
        with self.assertRaises(device_module.DjiPowerError):
            await self.device.set_time_periods([OFF_PEAK], expected_periods="invalid")
        self.assertEqual(self.client.requests, [])

    async def test_fresh_state_write_ack_and_immediate_matching_readback(self):
        self.device.data["time_periods"] = duml.normalize_time_periods([OFF_PEAK])
        original_eco = self.client.values[0x18]
        self.device.data["timezone_offset_min"] = 60
        await self.device.set_time_periods([OFF_PEAK])

        self.assertEqual(
            [cmd for cmd, _ in self.client.requests],
            [duml.GET_COMMAND, duml.GET_COMMAND, duml.GET_COMMAND,
             duml.SET_COMMAND, duml.GET_COMMAND],
        )
        self.assertEqual(
            [body for cmd, body in self.client.requests if cmd == duml.GET_COMMAND],
            [b"\x00\x16\x10", b"\x00\x18\x10", b"\x00\x0e\x10",
             b"\x00\x16\x10"],
        )
        self.assertEqual(
            self.device.data["time_periods"], duml.normalize_time_periods([OFF_PEAK])
        )
        self.assertEqual(self.client.values[0x18], original_eco)
        self.assertEqual(self.device.data["timezone_offset_min"], 60)
        self.sleep.assert_not_awaited()

    async def test_identical_schedule_skips_set_after_fresh_reads(self):
        await self.device.set_time_periods([PEAK])
        self.assertEqual(
            [cmd for cmd, _ in self.client.requests],
            [duml.GET_COMMAND, duml.GET_COMMAND, duml.GET_COMMAND],
        )
        self.assertFalse(self.client.did_set)

    async def test_invalid_request_is_rejected_before_reading(self):
        with self.assertRaises(device_module.DjiPowerError):
            await self.device.set_time_periods([{**OFF_PEAK, "end": "00:30"}])
        self.assertEqual(self.client.requests, [])

    async def test_nonempty_schedule_does_not_require_manual_tou(self):
        for mode in (0, 1, 2, 3):
            with self.subTest(mode=mode):
                self.set_mode(mode)
                self.client.values[0x16] = PEAK_VALUE
                await self.device.set_time_periods([OFF_PEAK])
                self.assertEqual(self.client.values[0x18][1], mode)

    async def test_clearing_requires_fresh_inactive_mode(self):
        self.device.data["key_18"] = bytes(86).hex()
        for mode in (2, 3):
            with self.subTest(mode=mode):
                self.set_mode(mode)
                self.client.requests.clear()
                with self.assertRaises(device_module.DjiPowerError):
                    await self.device.set_time_periods([])
                self.assertEqual(
                    [cmd for cmd, _ in self.client.requests],
                    [duml.GET_COMMAND, duml.GET_COMMAND, duml.GET_COMMAND],
                )
        for mode in (0, 1):
            with self.subTest(mode=mode):
                self.set_mode(mode)
                self.client.values[0x16] = PEAK_VALUE
                await self.device.set_time_periods([])
                self.assertEqual(self.device.data["time_periods"], [])
                self.assertEqual(self.client.values[0x16], b"")

    async def test_missing_or_invalid_fresh_settings_prevent_set(self):
        for key, value in (
            (0x16, None),
            (0x16, b"bad"),
            (0x18, None),
            (0x18, b"\x01\x02"),
            (0x18, bytes([1, 9]) + bytes(84)),
        ):
            with self.subTest(key=key, value=value):
                self.client.values = {0x16: PEAK_VALUE, 0x18: AVAILABLE_ECO,
                                      0x0E: STATION_RULES}
                if value is None:
                    self.client.values.pop(key)
                else:
                    self.client.values[key] = value
                self.client.requests.clear()
                with self.assertRaises(device_module.DjiPowerError):
                    await self.device.set_time_periods([OFF_PEAK])
                self.assertNotIn(
                    duml.SET_COMMAND, [cmd for cmd, _ in self.client.requests]
                )

    async def test_optional_failures_clear_stale_schedule_without_breaking_refresh(
        self,
    ):
        await self.device._discover_capabilities()
        self.assertIsInstance(self.device.data["time_periods"], list)
        self.client.values.pop(0x16)
        await self.device._discover_capabilities()
        self.assertIsNone(self.device.data["time_periods"])
        self.assertIsNone(self.device.data["key_16"])
        self.assertTrue(self.device.data["discharge_power_available"])

    async def test_optional_timeout_is_tolerated_and_disconnect_propagates(self):
        original = self.device._read_config
        for error in (
            device_module.DjiPowerError("timeout"),
            device_module.DjiPowerDisconnectedError("disconnected"),
        ):

            async def read(*keys, error=error, **kwargs):
                if 0x16 in keys:
                    raise error
                return await original(*keys, **kwargs)

            with (
                self.subTest(error=error),
                patch.object(self.device, "_read_config", side_effect=read),
            ):
                if isinstance(error, device_module.DjiPowerDisconnectedError):
                    with self.assertRaises(type(error)):
                        await self.device._discover_capabilities()
                else:
                    await self.device._discover_capabilities()
                    self.assertIsNone(self.device.data.get("time_periods"))

    async def test_ack_must_include_success_for_schedule_and_rules_keys(self):
        for ack in (
            {},
            {0x18: bytes(4)},
            {0x16: bytes(4)},
            {0x0E: bytes(4)},
            {0x16: b"\x01\x00\x00\x00", 0x0E: bytes(4)},
            {0x16: bytes(4), 0x0E: b"\x01\x00\x00\x00"},
            {0x16: b"\x00", 0x0E: bytes(4)},
        ):
            with self.subTest(ack=ack):
                self.client.ack = ack
                self.client.requests.clear()
                with self.assertRaises(device_module.DjiPowerError):
                    await self.device.set_time_periods([OFF_PEAK])
                self.assertEqual(len(self.client.requests), 4)
                self.assertEqual(
                    self.device.data["time_periods"],
                    duml.normalize_time_periods([PEAK]),
                )

    async def test_missing_or_malformed_readback_cannot_confirm_cached_value(self):
        for field in ("omit_after_set", "invalid_after_set"):
            with self.subTest(field=field):
                self.client.did_set = False
                self.client.omit_after_set = False
                self.client.invalid_after_set = False
                setattr(self.client, field, True)
                self.client.values[0x16] = PEAK_VALUE
                with self.assertRaises(device_module.DjiPowerError):
                    await self.device.set_time_periods([OFF_PEAK])
                self.assertIsNone(self.device.data["time_periods"])

    async def test_stale_readback_retries_then_confirms(self):
        self.client.apply_set = False

        async def settle(delay):
            self.assertEqual(delay, 2)
            self.assertEqual(len(self.client.requests), 5)
            requested = duml.parse_keyed_values(self.client.requests[3][1])
            self.client.values.update(requested)

        self.sleep.side_effect = settle
        await self.device.set_time_periods([OFF_PEAK])
        self.sleep.assert_awaited_once_with(2)
        self.assertEqual(
            self.device.data["time_periods"], duml.normalize_time_periods([OFF_PEAK])
        )

    async def test_ack_without_matching_readback_does_not_publish_requested_state(self):
        self.client.apply_set = False
        with self.assertRaisesRegex(device_module.DjiPowerError, "did not report"):
            await self.device.set_time_periods([OFF_PEAK])
        self.assertEqual(self.sleep.await_args_list, [call(2)] * 8)
        self.assertEqual(
            self.device.data["time_periods"], duml.normalize_time_periods([PEAK])
        )

    async def test_cancelled_write_releases_operation_lock_and_pending_request(self):
        reading = asyncio.Event()
        original = self.client.write_gatt_char

        async def hold(*args, **kwargs):
            if self.client.did_set:
                reading.set()
                await asyncio.Event().wait()
            await original(*args, **kwargs)

        self.client.write_gatt_char = hold
        task = asyncio.create_task(self.device.set_time_periods([OFF_PEAK]))
        await reading.wait()
        self.assertTrue(self.device._operation_lock.locked())
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.device._operation_lock.locked())
        self.assertEqual(self.device._pending, {})

    async def test_queued_schedule_waits_for_first_confirmation(self):
        reading = asyncio.Event()
        release = asyncio.Event()
        queued = asyncio.Event()
        original = self.client.write_gatt_char

        async def hold_first_readback(*args, **kwargs):
            if len(self.client.requests) == 4:
                reading.set()
                await release.wait()
            await original(*args, **kwargs)

        async def replace_again():
            queued.set()
            await self.device.set_time_periods([PEAK])

        self.client.write_gatt_char = hold_first_readback
        first = asyncio.create_task(self.device.set_time_periods([OFF_PEAK]))
        await reading.wait()
        second = asyncio.create_task(replace_again())
        await queued.wait()
        self.assertFalse(first.done())
        self.assertFalse(second.done())
        self.assertEqual(len(self.client.requests), 4)
        release.set()
        await asyncio.gather(first, second)
        self.assertEqual(
            [cmd for cmd, _ in self.client.requests],
            [duml.GET_COMMAND, duml.GET_COMMAND, duml.GET_COMMAND,
             duml.SET_COMMAND, duml.GET_COMMAND]
            * 2,
        )
        self.assertEqual(
            self.device.data["time_periods"], duml.normalize_time_periods([PEAK])
        )
        self.sleep.assert_not_awaited()

    async def test_editor_read_waits_for_pending_write_confirmation(self):
        reading = asyncio.Event()
        release = asyncio.Event()
        queued = asyncio.Event()
        original = self.client.write_gatt_char

        async def hold_first_readback(*args, **kwargs):
            if len(self.client.requests) == 4:
                reading.set()
                await release.wait()
            await original(*args, **kwargs)

        async def read_for_editor():
            queued.set()
            return await self.device.get_time_periods()

        self.client.write_gatt_char = hold_first_readback
        writer = asyncio.create_task(self.device.set_time_periods([OFF_PEAK]))
        await reading.wait()
        reader = asyncio.create_task(read_for_editor())
        await queued.wait()
        self.assertFalse(reader.done())
        self.assertEqual(len(self.client.requests), 4)
        release.set()
        await writer
        self.assertEqual(await reader, duml.normalize_time_periods([OFF_PEAK]))
        self.assertEqual(len(self.client.requests), 8)

    async def test_queued_editor_write_cannot_overwrite_first_write(self):
        reading = asyncio.Event()
        release = asyncio.Event()
        queued = asyncio.Event()
        original = self.client.write_gatt_char

        async def hold_first_readback(*args, **kwargs):
            if len(self.client.requests) == 4:
                reading.set()
                await release.wait()
            await original(*args, **kwargs)

        async def stale_replace():
            queued.set()
            await self.device.set_time_periods([PEAK], expected_periods=[PEAK])

        self.client.write_gatt_char = hold_first_readback
        first = asyncio.create_task(self.device.set_time_periods([OFF_PEAK]))
        await reading.wait()
        second = asyncio.create_task(stale_replace())
        await queued.wait()
        self.assertFalse(second.done())
        release.set()
        await first
        with self.assertRaises(device_module.DjiPowerScheduleChangedError):
            await second
        self.assertEqual(
            sum(cmd == duml.SET_COMMAND for cmd, _ in self.client.requests), 1
        )
        self.assertEqual(
            self.device.data["time_periods"], duml.normalize_time_periods([OFF_PEAK])
        )

    async def test_expected_snapshot_is_copied_before_waiting_for_lock(self):
        expected = [dict(PEAK)]
        queued = asyncio.Event()

        async def replace():
            queued.set()
            await self.device.set_time_periods([OFF_PEAK], expected_periods=expected)

        async with self.device._operation_lock:
            task = asyncio.create_task(replace())
            await queued.wait()
            expected.clear()
        await task
        self.assertTrue(self.client.did_set)

    async def test_push_absence_preserves_schedule_but_invalid_data_clears_it(self):
        await self.device._discover_capabilities()
        self.client.send(
            duml.TELEMETRY_COMMAND, duml.build_keyed_set_payload([(0x15, bytes(2))])
        )
        self.assertIsInstance(self.device.data["time_periods"], list)
        for value in (b"bad", b""):
            self.client.send(
                duml.TELEMETRY_COMMAND, duml.build_keyed_set_payload([(0x16, value)])
            )
            self.assertEqual(self.device.data["time_periods"], None if value else [])
        self.client.send(duml.TELEMETRY_COMMAND, b"\x16\x10\x0a\x00\x01")
        self.assertIsNone(self.device.data["time_periods"])


# The two schedules above as a station may report them: the ten schedule bytes,
# the u32 price DJI Home 1.7.5 reads after them, and one more byte. Rows of
# fifteen bytes were reported for one station (issue #61); every byte after the
# schedule is synthetic.
PEAK_ROW = struct.pack("<BBIBBBB", 1, 1, 127, 17, 0, 20, 0)
OFF_PEAK_ROW = struct.pack("<BBIBBBB", 2, 1, 127, 0, 30, 5, 30)
PEAK_TAIL = bytes.fromhex("350c000001")
OFF_PEAK_TAIL = bytes.fromhex("d204000001")
LATER_OFF_PEAK = {**OFF_PEAK, "end": "06:00"}
LATER_OFF_PEAK_ROW = struct.pack("<BBIBBBB", 2, 1, 127, 0, 30, 6, 0)
# The client rules record that goes with rows longer than ten bytes.
LONG_ROW_RULES = b"1f00efffff7f"


def reported(size: int, *rows: tuple[bytes, bytes]) -> bytes:
    """Return a station list whose rows are cut or padded to ``size`` bytes."""
    rows = rows or ((OFF_PEAK_ROW, OFF_PEAK_TAIL), (PEAK_ROW, PEAK_TAIL))
    return b"".join(
        struct.pack("<HH", 0x1017, size) + (row + tail).ljust(size, b"\x00")[:size]
        for row, tail in rows
    )


def stored_as(size: int):
    """Return how a station keeps a written list in rows of ``size`` bytes."""

    def store(value: bytes) -> bytes:
        rows = [row.value for row in duml.parse_tlvs(value, strict=True)]
        return reported(size, *((row[:10], row[10:]) for row in rows)) if rows else b""

    return store


class LongRowDeviceTests(unittest.IsolatedAsyncioTestCase):
    """Schedules of stations that report ten, fourteen or fifteen bytes per row."""

    def setUp(self):
        self.device = device_module.DjiPowerDevice(
            FakeBleDevice(), "ab" * 16, name="Station",
            model="DJI Power Auro 2000 Elite",
        )
        self.client = TimePeriodsClient(self.device)
        self.device._client = self.client
        self.device._write_characteristic = object()
        sleeper = patch.object(device_module.asyncio, "sleep", new_callable=AsyncMock)
        self.sleep = sleeper.start()
        self.addCleanup(sleeper.stop)

    def station(self, size: int, *rows: tuple[bytes, bytes]) -> None:
        """Make the station report and keep rows of ``size`` bytes."""
        self.client.values[0x16] = reported(size, *rows)
        self.client.store = stored_as(size)
        self.client.rules = LONG_ROW_RULES if size > 10 else b"1e00efffff3f"
        self.client.requests.clear()
        self.client.did_set = False

    def sent_rows(self) -> list[bytes]:
        """Return the rows of the only schedule SET."""
        payloads = [
            payload for command, payload in self.client.requests
            if command == duml.SET_COMMAND
        ]
        self.assertEqual(len(payloads), 1)
        value = duml.parse_keyed_values(payloads[0])[0x16]
        return [row.value for row in duml.parse_tlvs(value, strict=True)]

    async def test_rows_of_any_length_offer_the_schedule_and_its_editor(self):
        for size in (10, 14, 15):
            with self.subTest(size=size):
                self.station(size)
                await self.device._discover_capabilities()
                self.assertTrue(
                    device_module.feature_available(
                        self.device.data, device_module.ModelFeature.TARIFF_SCHEDULE
                    )
                )
                self.assertEqual(
                    await self.device.get_time_periods(),
                    duml.normalize_time_periods([PEAK, OFF_PEAK]),
                )
                self.assertEqual(self.device.data["key_16"], reported(size).hex())
                self.assertFalse(self.client.did_set)

    async def test_edit_writes_the_other_rows_back_as_reported(self):
        for size in (10, 14, 15):
            with self.subTest(size=size):
                self.station(size)

                await self.device.set_time_periods(
                    [PEAK, LATER_OFF_PEAK], expected_periods=[OFF_PEAK, PEAK]
                )

                tail = PEAK_TAIL[: size - 10]
                self.assertEqual(
                    self.sent_rows(),
                    [PEAK_ROW + tail, LATER_OFF_PEAK_ROW + bytes(size - 10)],
                )
                self.assertEqual(
                    self.client.values[0x16],
                    reported(size, (PEAK_ROW, tail), (LATER_OFF_PEAK_ROW, b"")),
                )
                self.assertEqual(
                    self.device.data["time_periods"],
                    duml.normalize_time_periods([PEAK, LATER_OFF_PEAK]),
                )
                self.sleep.assert_not_awaited()

    async def test_added_and_removed_periods_leave_the_other_rows_as_reported(self):
        saturday = {**OFF_PEAK, "days": ["sat"], "start": "12:00", "end": "13:00"}
        saturday_row = struct.pack("<BBIBBBB", 2, 2, 32, 12, 0, 13, 0)
        for size in (10, 14, 15):
            with self.subTest(size=size):
                peak, off_peak = PEAK_TAIL[: size - 10], OFF_PEAK_TAIL[: size - 10]
                self.station(size)
                await self.device.set_time_periods([saturday, OFF_PEAK, PEAK])
                self.assertEqual(
                    self.sent_rows(),
                    [
                        PEAK_ROW + peak,
                        OFF_PEAK_ROW + off_peak,
                        saturday_row + bytes(size - 10),
                    ],
                )

                self.client.requests.clear()
                await self.device.set_time_periods([OFF_PEAK])
                self.assertEqual(self.sent_rows(), [OFF_PEAK_ROW + off_peak])
                self.assertEqual(
                    self.client.values[0x16], reported(size, (OFF_PEAK_ROW, off_peak))
                )

    async def test_unchanged_schedule_is_not_written(self):
        for size in (10, 14, 15):
            with self.subTest(size=size):
                self.station(size)
                await self.device.set_time_periods([OFF_PEAK, PEAK])
                self.assertFalse(self.client.did_set)

    async def test_ten_byte_station_is_written_as_before(self):
        self.device.model = "DJI Power 2000"
        self.station(10)
        await self.device.set_time_periods([PEAK, LATER_OFF_PEAK])
        payload = self.client.requests[3][1]
        self.assertEqual(self.client.requests[3][0], duml.SET_COMMAND)
        self.assertEqual(
            payload[16:].hex(),
            "16101c00"
            "16000a0001017f00000011001400"
            "16000a0002017f000000001e0600"
            "0e100e000c00316530306566666666663366",
        )

    async def test_empty_list_is_written_in_the_row_length_last_seen(self):
        self.station(15)
        self.client.values[0x16] = b""
        # Nothing has shown this station's row length yet: ten-byte rows.
        self.client.rules = b"1e00efffff3f"
        await self.device.set_time_periods([OFF_PEAK])
        self.assertEqual(self.sent_rows(), [OFF_PEAK_ROW])
        self.assertEqual(self.client.values[0x16], reported(15, (OFF_PEAK_ROW, b"")))
        self.assertEqual(
            self.device.data["time_periods"], duml.normalize_time_periods([OFF_PEAK])
        )

        # Its readback showed fifteen-byte rows, which also holds once the
        # list is empty again. Clearing needs the scheduled modes turned off.
        self.client.rules = LONG_ROW_RULES
        self.client.values[0x18] = AVAILABLE_ECO[:1] + b"\x01" + AVAILABLE_ECO[2:]
        self.client.requests.clear()
        await self.device.set_time_periods([])
        self.assertEqual(self.sent_rows(), [])
        self.client.requests.clear()
        await self.device.set_time_periods([OFF_PEAK, PEAK])
        self.assertEqual(
            self.sent_rows(), [PEAK_ROW + bytes(5), OFF_PEAK_ROW + bytes(5)]
        )

    async def test_row_length_is_remembered_from_discovery_and_reports(self):
        for learn in ("discovery", "report"):
            with self.subTest(learn=learn):
                self.device._time_period_row_size = None
                self.station(15)
                if learn == "discovery":
                    await self.device._discover_capabilities()
                else:
                    self.client.send(
                        duml.TELEMETRY_COMMAND,
                        duml.build_keyed_set_payload([(0x16, reported(15))]),
                    )
                # The list is cleared elsewhere before a period is added here.
                self.client.values[0x16] = b""
                self.client.requests.clear()
                await self.device.set_time_periods([PEAK])
                self.assertEqual(self.sent_rows(), [PEAK_ROW + bytes(5)])

    async def test_longest_row_of_a_mixed_list_is_remembered(self):
        self.station(15)
        self.client.values[0x16] = reported(10, (OFF_PEAK_ROW, b"")) + reported(
            15, (PEAK_ROW, PEAK_TAIL)
        )
        await self.device.get_time_periods()
        self.client.values[0x16] = b""
        self.client.requests.clear()
        await self.device.set_time_periods([PEAK])
        self.assertEqual(self.sent_rows(), [PEAK_ROW + bytes(5)])

    async def test_rows_come_from_the_fresh_read_and_not_from_a_later_report(self):
        self.station(15)
        answer = self.client.write_gatt_char
        other = duml.build_keyed_set_payload(
            [(0x16, reported(15, (OFF_PEAK_ROW, b"\x09" * 5), (PEAK_ROW, b"\x09" * 5)))]
        )

        async def write(uuid, value, *, response):
            await answer(uuid, value, response=response)
            if duml.DumlPacket.decode(value).payload == b"\x00\x18\x10":
                # A settings report with other bytes arrives between the reads.
                self.client.send(duml.TELEMETRY_COMMAND, other)

        self.client.write_gatt_char = write
        await self.device.set_time_periods([PEAK, LATER_OFF_PEAK])
        self.assertEqual(
            self.sent_rows(), [PEAK_ROW + PEAK_TAIL, LATER_OFF_PEAK_ROW + bytes(5)]
        )

    async def test_unreadable_list_does_not_change_the_remembered_row_length(self):
        self.station(15)
        await self.device.get_time_periods()
        self.client.send(
            duml.TELEMETRY_COMMAND, duml.build_keyed_set_payload([(0x16, b"bad")])
        )
        self.assertIsNone(self.device.data["time_periods"])
        self.assertEqual(self.device._time_period_row_size, 15)

    async def test_rejected_rows_report_the_status_and_keep_the_schedule(self):
        for size in (10, 14, 15):
            with self.subTest(size=size):
                self.station(size)
                self.client.ack = {0x16: b"\x03\x00\x00\x00", 0x0E: bytes(4)}

                with self.assertRaisesRegex(
                    device_module.DjiPowerError, "SET key 0x16 failed with status 3"
                ):
                    await self.device.set_time_periods([PEAK, LATER_OFF_PEAK])

                self.assertEqual(self.client.values[0x16], reported(size))
                self.assertEqual(
                    self.device.data["time_periods"],
                    duml.normalize_time_periods([PEAK, OFF_PEAK]),
                )

    async def test_differently_stored_schedule_is_reported_as_a_failure(self):
        for size in (10, 14, 15):
            with self.subTest(size=size):
                # A station that acknowledges the rows but keeps the first only.
                self.station(size)
                self.client.store = lambda value, size=size: stored_as(size)(value)[
                    : 4 + size
                ]
                self.sleep.reset_mock()

                with self.assertRaisesRegex(
                    device_module.DjiPowerError, "did not report"
                ):
                    await self.device.set_time_periods([PEAK, LATER_OFF_PEAK])

                self.assertEqual(self.sleep.await_args_list, [call(2)] * 8)
                # The entities show what the station holds, not the request.
                self.assertEqual(
                    self.device.data["time_periods"],
                    duml.normalize_time_periods([PEAK]),
                )

    async def test_altered_row_of_an_unchanged_period_is_logged_without_failing(
        self,
    ):
        # Stations that keep the schedule but clear what they held after it, or
        # only its last byte, in every row that is written.
        for size, keep in ((14, 10), (15, 10), (15, 14)):
            with self.subTest(size=size, keep=keep):
                self.station(size)
                self.client.store = lambda value, size=size, keep=keep: reported(
                    size,
                    *(
                        (row.value[:10], row.value[10:keep])
                        for row in duml.parse_tlvs(value, strict=True)
                    ),
                )

                with self.assertLogs(device_module.__name__, level="WARNING") as logs:
                    await self.device.set_time_periods([PEAK, LATER_OFF_PEAK])

                before = PEAK_ROW + PEAK_TAIL[: size - 10]
                after = (PEAK_ROW + PEAK_TAIL[: keep - 10]).ljust(size, b"\x00")
                self.assertEqual(len(logs.output), 1)
                self.assertIn("1 unchanged period(s)", logs.output[0])
                self.assertIn(f"{before.hex()} is now {after.hex()}", logs.output[0])
                # The changed period is not part of the comparison.
                self.assertNotIn(LATER_OFF_PEAK_ROW.hex(), logs.output[0])
                # The schedule is saved, confirmed and published all the same.
                self.assertEqual(
                    self.device.data["time_periods"],
                    duml.normalize_time_periods([PEAK, LATER_OFF_PEAK]),
                )
                self.assertEqual(
                    self.device.data["key_16"], self.client.values[0x16].hex()
                )
                self.sleep.assert_not_awaited()
                self.assertFalse(self.device._operation_lock.locked())

    async def test_rows_reported_back_as_written_are_not_logged(self):
        def fills_empty_tails(size: int):
            """Return a station that stores bytes of its own with a new period."""

            def store(value: bytes) -> bytes:
                rows = [row.value for row in duml.parse_tlvs(value, strict=True)]
                return reported(
                    size,
                    *(
                        (row[:10], row[10:] if any(row[10:]) else b"\x07" * 5)
                        for row in rows
                    ),
                )

            return store

        for size in (10, 14, 15):
            with (
                self.subTest(size=size),
                self.assertNoLogs(device_module.__name__, level="WARNING"),
            ):
                self.station(size)
                await self.device.set_time_periods([PEAK, LATER_OFF_PEAK])

                # What a station keeps with a changed period is not compared.
                self.station(size)
                self.client.store = fills_empty_tails(size)
                await self.device.set_time_periods([PEAK, LATER_OFF_PEAK])
                self.assertEqual(
                    self.client.values[0x16],
                    reported(
                        size,
                        (PEAK_ROW, PEAK_TAIL[: size - 10]),
                        (LATER_OFF_PEAK_ROW, b"\x07" * 5),
                    ),
                )

    async def test_ten_byte_station_is_never_compared_row_by_row(self):
        # A row that decodes alike but is encoded otherwise: weekly on all days.
        weekly = OFF_PEAK_ROW[:1] + b"\x02" + OFF_PEAK_ROW[2:]
        self.station(10, (weekly, b""), (PEAK_ROW, b""))
        self.client.store = bytes
        with self.assertNoLogs(device_module.__name__, level="WARNING"):
            await self.device.set_time_periods([OFF_PEAK, {**PEAK, "end": "21:00"}])
        self.assertEqual(self.sent_rows()[1], OFF_PEAK_ROW)

    async def test_ten_byte_station_that_stores_rows_otherwise_is_not_logged(self):
        # The station keeps the schedule but stores every row as weekly on all
        # seven days. Ten-byte rows are never compared byte for byte.
        def weekly(value: bytes) -> bytes:
            return b"".join(
                struct.pack("<HH", 0x1017, 10) + row.value[:1] + b"\x02" + row.value[2:]
                for row in duml.parse_tlvs(value, strict=True)
            )

        self.station(10)
        self.client.store = weekly
        with self.assertNoLogs(device_module.__name__, level="WARNING"):
            await self.device.set_time_periods([PEAK, LATER_OFF_PEAK])
        self.assertEqual(self.sent_rows(), [PEAK_ROW, LATER_OFF_PEAK_ROW])
        self.assertEqual(
            self.device.data["time_periods"],
            duml.normalize_time_periods([PEAK, LATER_OFF_PEAK]),
        )

    async def test_row_format_of_a_write_is_logged_before_the_set(self):
        for size in (10, 14, 15):
            with self.subTest(size=size):
                self.station(size)
                self.client.ack = {0x16: b"\x03\x00\x00\x00", 0x0E: bytes(4)}
                # The line is there to explain a write the station refuses.
                with (
                    self.assertLogs(device_module.__name__, level="DEBUG") as logs,
                    self.assertRaises(device_module.DjiPowerError),
                ):
                    await self.device.set_time_periods(
                        [PEAK, OFF_PEAK, {**OFF_PEAK, "start": "12:00", "end": "13:00"}]
                    )
                rules = "1e00efffff3f" if size == 10 else "1f00efffff7f"
                self.assertEqual(
                    [line for line in logs.output if "Writing time periods" in line],
                    [
                        f"DEBUG:{device_module.__name__}:Writing time periods: "
                        f"station rows of [{size}, {size}] bytes, written rows of "
                        f"[{size}, {size}, {size}] bytes, client rules {rules}"
                    ],
                )

    async def test_logged_row_format_shows_an_empty_station_list(self):
        self.station(15)
        await self.device.get_time_periods()
        self.client.values[0x16] = b""
        with self.assertLogs(device_module.__name__, level="DEBUG") as logs:
            await self.device.set_time_periods([PEAK])
        self.assertIn(
            "station rows of [] bytes, written rows of [15] bytes, "
            "client rules 1f00efffff7f",
            logs.output[0],
        )

    async def test_unchanged_schedule_logs_no_row_format(self):
        self.station(15)
        with self.assertNoLogs(device_module.__name__, level="DEBUG"):
            await self.device.set_time_periods([OFF_PEAK, PEAK])
        self.assertFalse(self.client.did_set)

    async def test_rows_too_long_for_one_frame_are_refused_before_any_write(self):
        self.station(60)
        full = [
            {"type": kind, "start": f"{hour:02d}:00", "end": f"{hour:02d}:30"}
            for kind, hours in (("peak", range(8)), ("off_peak", range(8, 16)))
            for hour in hours
        ]
        with self.assertRaisesRegex(device_module.DjiPowerError, "do not fit"):
            await self.device.set_time_periods(full)
        self.assertFalse(self.client.did_set)
        self.assertFalse(self.device._operation_lock.locked())
