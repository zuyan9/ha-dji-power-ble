"""Tests for response routing and push publication in the device layer."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, call, patch

from tests.test_duml import (
    CAPTURED_KEYED_CONFIG,
    CAPTURED_V2_BASE_INFO,
    expansion_battery,
    group,
    interface,
    record,
)
from tests.test_duml import (
    SYNTHETIC_ECO_MODE as UNAVAILABLE_ECO_MODE,
)

SYNTHETIC_ECO_MODE = b"\x01" + UNAVAILABLE_ECO_MODE[1:]
ECO_RULES = b"\x06\x001e0060"  # Station rules 5 and 6.
ECO_WRITE_COMMANDS = [0x60, 0x60, 0x63, 0x60]  # Eco, rules, SET, fresh Eco.


def charge_watts(record: bytes, watts: int) -> bytes:
    """Return an eco record with another manual recharge-power setting."""
    return record[:26] + watts.to_bytes(4, "little") + record[30:]


def station_midpoint(record: bytes) -> bytes:
    """Like a Power 2000, keep the 100-1200 W midpoint for a value below 100 W."""
    if int.from_bytes(record[26:30], "little") < 100:
        return charge_watts(record, 650)
    return record

ROOT = Path(__file__).parents[1]
COMPONENT = ROOT / "custom_components" / "dji_power_ble"
# Connect-time GET: base info, network, limits, reserve, display, switches,
# rules, and timezone.
INITIAL_CONFIG_GET = bytes.fromhex(
    "00 00 10 02 10 05 10 06 10 0c 10 0d 10 0e 10 15 10"
)


def _package(name: str, path: Path | None = None) -> types.ModuleType:
    module = types.ModuleType(name)
    if path is not None:
        module.__path__ = [str(path)]
    sys.modules[name] = module
    return module


_package("custom_components", ROOT / "custom_components")
_package("custom_components.dji_power_ble", COMPONENT)

bleak = _package("bleak")
bleak.BleakClient = object
backends = _package("bleak.backends")
backend_device = _package("bleak.backends.device")
backend_device.BLEDevice = object
backends.device = backend_device
bleak.backends = backends
bleak_exc = _package("bleak.exc")


class BleakError(Exception):
    """Test replacement for BleakError."""


bleak_exc.BleakError = BleakError
bleak.exc = bleak_exc
connector = _package("bleak_retry_connector")
connector.BleakClientWithServiceCache = object


async def _unused_establish(*args, **kwargs):  # noqa: ARG001
    raise AssertionError("connection establishment is not used in these unit tests")


connector.establish_connection = _unused_establish


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


duml = _load("custom_components.dji_power_ble.duml", COMPONENT / "duml.py")
device_module = _load("custom_components.dji_power_ble.device", COMPONENT / "device.py")


class FakeBleDevice:
    address = "AA:BB:CC:DD:EE:FF"


DEFAULT_GATT_LAYOUT = (
    "0000a002-0000-1000-8000-00805f9b34fb",
    "0000c305-0000-1000-8000-00805f9b34fb",
    "0000c304-0000-1000-8000-00805f9b34fb",
)
ALTERNATE_GATT_LAYOUT = (
    "0000fff0-0000-1000-8000-00805f9b34fb",
    "0000fff4-0000-1000-8000-00805f9b34fb",
    "0000fff5-0000-1000-8000-00805f9b34fb",
)


class FakeGattService:
    """Keep characteristic lookup scoped to one discovered service."""

    def __init__(self, uuid, *characteristic_uuids, handle=1):
        self.uuid = uuid
        self.characteristics = [
            types.SimpleNamespace(uuid=value, handle=handle + offset)
            for offset, value in enumerate(characteristic_uuids)
        ]

    def get_characteristic(self, uuid):
        return next((c for c in self.characteristics if c.uuid == uuid), None)


class FakeGattServices:
    """Expose the service lookup used by Bleak's service collection."""

    def __init__(self, *services):
        self.services = services

    def get_service(self, uuid):
        return next((s for s in self.services if s.uuid == uuid), None)


class RespondingClient:
    """Return one wrong-sequence push before the matching response."""

    is_connected = True

    def __init__(self, device) -> None:
        self.device = device

    async def write_gatt_char(self, uuid, value, *, response):  # noqa: ARG002
        request = duml.DumlPacket.decode(value)
        unrelated = duml.DumlPacket(
            0xAB,
            0x02,
            request.sequence,
            0x00,
            request.command_set,
            request.command_id,
            b"wrong",
        )
        self.device._handle_packet(unrelated)
        reply = duml.DumlPacket(
            0xAB,
            0x02,
            request.sequence,
            0x80,
            request.command_set,
            request.command_id,
            b"right",
        )
        self.device._handle_packet(reply)


def requested_config_keys(payload: bytes) -> list[int]:
    """Decode the GET key list without returning unrequested fixture records."""
    assert len(payload) >= 3 and len(payload) % 2 == 1 and payload[0] == 0
    assert all(marker == 0x10 for marker in payload[2::2])
    return list(payload[1::2])


class StationClient:
    """Exercise full wire framing with fragmented station replies."""

    is_connected = True

    def __init__(
        self, device, *, encrypted=True, challenge=None, result=b"\x00" * 5,
        auth_responses=None,
    ):
        self.device = device
        self.encrypted = encrypted
        self.challenge = challenge if challenge is not None else b"\x00\x11\x22\x33\x44"
        self.result = result
        self.auth_responses = (
            iter(auth_responses) if auth_responses is not None else None
        )
        self.requests = []
        self.wire_requests = []
        self.config_values = {0x15: (60).to_bytes(2, "little")}

    def send(self, command, payload, *, sequence=0, flags=0):
        if self.encrypted:
            payload = duml.encrypt_power_1000_payload(payload)
            flags |= duml.POWER_1000_ENCRYPTION_TYPE
        wire = duml.DumlPacket(
            0xAB, 0x02, sequence, flags, duml.POWER_COMMAND_SET, command, payload
        ).encode()
        for offset in range(0, len(wire), 7):
            self.device._on_notify(None, bytearray(wire[offset : offset + 7]))

    async def write_gatt_char(self, uuid, value, *, response):  # noqa: ARG002
        request = duml.DumlPacket.decode(value)
        self.wire_requests.append(request)
        assert request.flags == (0x26 if self.encrypted else 0x20)
        payload = (
            duml.decrypt_power_1000_payload(request.payload)
            if self.encrypted
            else request.payload
        )
        self.requests.append((request.command_id, payload))
        if request.command_id == duml.AUTH_COMMAND:
            if self.auth_responses is not None:
                reply = next(self.auth_responses)
            elif payload == b"\x00":
                reply = self.challenge
            else:
                assert payload == b"\x01\x11\x22\x33\x44" + b"ab" * 16 + b"\x00"
                reply = self.result
        elif request.command_id == duml.GET_COMMAND:
            keys = requested_config_keys(payload)
            reply = (2 if len(keys) > 1 else 0).to_bytes(4, "little")
            reply += duml.build_keyed_set_payload(
                [
                    (key, self.config_values[key])
                    for key in keys
                    if key in self.config_values
                ],
                timestamp_ms=1,
            )
        elif request.command_id == duml.SET_COMMAND:
            reply = duml.build_keyed_set_payload(
                [(key, b"\x00" * 4) for key in duml.parse_keyed_values(payload)],
                timestamp_ms=1,
            )
        else:
            raise AssertionError(f"unexpected command {request.command_id}")
        self.send(request.command_id, reply, sequence=request.sequence, flags=0x80)


class DischargePowerClient(StationClient):
    """Emulate app-schema configuration, never physical output or real firmware."""

    def __init__(self, device, value=SYNTHETIC_ECO_MODE):
        super().__init__(device, encrypted=device.model == "DJI Power 1000")
        self.value = value
        self.rules = ECO_RULES
        self.rules_ack_value = bytes(4)
        self.apply_set = True
        self.ack_value = bytes(4)
        self.omit_after_set = False
        # Station-side change to an applied record, such as a value it resets.
        self.after_set = None

    async def write_gatt_char(self, uuid, value, *, response):  # noqa: ARG002
        request = duml.DumlPacket.decode(value)
        payload = self.device._decode_payload(request)
        self.requests.append((request.command_id, payload))
        if request.command_id == duml.GET_COMMAND:
            entries = []
            if (
                0x18 in requested_config_keys(payload)
                and self.value is not None
            ):
                entries = [(0x18, self.value)]
            if 0x0E in requested_config_keys(payload) and self.rules is not None:
                entries.append((0x0E, self.rules))
            reply = bytes(4) + duml.build_keyed_set_payload(entries, timestamp_ms=1)
        elif request.command_id == duml.SET_COMMAND:
            entries = [] if self.ack_value is None else [(0x18, self.ack_value)]
            if self.rules_ack_value is not None:
                entries.append((0x0E, self.rules_ack_value))
            reply = duml.build_keyed_set_payload(entries, timestamp_ms=1)
            requested = duml.parse_keyed_values(payload)
            assert set(requested) == {0x18, 0x0E}
            if (
                self.apply_set and self.ack_value == bytes(4)
                and self.rules_ack_value == bytes(4)
            ):
                self.value = requested[0x18]
                if self.after_set is not None:
                    self.value = self.after_set(self.value)
            if self.omit_after_set:
                self.value = None
        else:
            raise AssertionError(f"unexpected command {request.command_id}")
        self.send(request.command_id, reply, sequence=request.sequence, flags=0x80)


class ConfigControlClient(StationClient):
    """Emulate targeted config reads on plaintext and encrypted transports."""

    def __init__(self, device, *, encrypted=False):
        super().__init__(device, encrypted=encrypted)
        self.values = {
            duml.CHARGE_LIMIT_KEY: b"".join(
                value.to_bytes(4, "little") for value in (100, 70, 100, 15, 0, 0)
            ),
            duml.POWER_SWITCH_KEY: bytes.fromhex("0d000300020102"),
            duml.RULES_KEY: b"\x04\x000000",  # Authoritative empty station rules.
        }
        self.ack_value = bytes(4)
        self.ack_values = {}
        self.apply_set = True
        self.did_set = False
        self.omit_after_set = False
        self.readback_values = {}
        self.get_status = bytes(4)
        self.get_shared_header = None

    async def write_gatt_char(self, uuid, value, *, response):  # noqa: ARG002
        request = duml.DumlPacket.decode(value)
        payload = (
            duml.decrypt_power_1000_payload(request.payload)
            if self.encrypted else request.payload
        )
        self.requests.append((request.command_id, payload))
        if request.command_id == duml.GET_COMMAND:
            keys = requested_config_keys(payload)
            assert set(keys) <= {0x05, 0x06, 0x0D, 0x0E}
            entries = []
            for key in keys:
                current = self.values.get(key)
                if self.did_set:
                    current = self.readback_values.get(key, current)
                    if self.omit_after_set:
                        current = None
                if current is not None:
                    entries.append((key, current))
            body = duml.build_keyed_set_payload(entries, timestamp_ms=1)
            header = (
                body[:16] if self.get_shared_header is None
                else self.get_shared_header
            )
            reply = self.get_status + header + body[16:]
        elif request.command_id == duml.SET_COMMAND:
            requested = duml.parse_keyed_values(payload)
            entries = [
                (key, ack) for key in requested
                if (ack := self.ack_values.get(key, self.ack_value)) is not None
            ]
            reply = duml.build_keyed_set_payload(entries, timestamp_ms=1)
            if self.apply_set and all(
                self.ack_values.get(key, self.ack_value) == bytes(4)
                for key in requested
            ):
                self.values.update({
                    key: value for key, value in requested.items() if key != 0x0E
                })
            self.did_set = True
        else:
            raise AssertionError(f"unexpected command {request.command_id}")
        self.send(request.command_id, reply, sequence=request.sequence, flags=0x80)


class ConfigControlTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.device, self.client = self.make_station()
        self.sleep = patch.object(
            device_module.asyncio, "sleep", new_callable=AsyncMock
        )
        self.sleep_mock = self.sleep.start()
        self.addCleanup(self.sleep.stop)

    @staticmethod
    def make_station(*, encrypted=False):
        device = device_module.DjiPowerDevice(
            FakeBleDevice(), "ab" * 16, name="Synthetic station",
            model="DJI Power 1000" if encrypted else "DJI Power 2000",
        )
        client = ConfigControlClient(device, encrypted=encrypted)
        device._client = client
        device._write_characteristic = object()
        device.data.update(duml.parse_telemetry(
            duml.build_keyed_set_payload(list(client.values.items()), timestamp_ms=1)
        ))
        return device, client

    def assert_charge_limits_unavailable(self, device):
        for key in ("key_05", "recharge_limit", "discharge_limit"):
            self.assertIsNone(device.data[key], key)

    async def test_all_standard_controls_confirm_immediately_with_targeted_reads(self):
        for encrypted in (False, True):
            for method, kwargs, key, expected in (
                ("set_ac", {"enabled": True}, 0x0D, {"ac_enabled": True}),
                ("set_charge_limits", {"discharge_limit": 5}, 0x05,
                 {"discharge_limit": 5, "recharge_limit": 100}),
                ("set_charge_limits", {"recharge_limit": 80}, 0x05,
                 {"discharge_limit": 0, "recharge_limit": 80}),
            ):
                with self.subTest(encrypted=encrypted, control=kwargs):
                    device, client = self.make_station(encrypted=encrypted)
                    await getattr(device, method)(**kwargs)

                    self.sleep_mock.assert_not_awaited()
                    for field, value in expected.items():
                        self.assertEqual(device.data[field], value)
                    get = (duml.GET_COMMAND, bytes((0, key, 0x10)))
                    reads = [item for item in client.requests
                             if item[0] == duml.GET_COMMAND]
                    first = (
                        (duml.GET_COMMAND, b"\x00\x05\x10\x06\x10")
                        if key == 0x05 else get
                    )
                    rules = [(duml.GET_COMMAND, b"\x00\x0e\x10")] if key == 0x0D else []
                    self.assertEqual(reads, [first, *rules, get])
                    self.assertEqual(client.requests[-1], get)

    async def test_charge_limit_write_preserves_fresh_other_fields(self):
        fresh = b"".join(
            value.to_bytes(4, "little") for value in (99, 71, 90, 14, 1, 3)
        )
        self.client.values[0x05] = fresh

        await self.device.set_charge_limits(discharge_limit=5)

        self.assertEqual(self.client.values[0x05][:20], fresh[:20])
        self.assertEqual(self.device.data["recharge_limit"], 90)
        self.assertEqual(self.device.data["discharge_limit"], 5)

    async def test_charge_limits_use_fresh_reported_bounds(self):
        for encrypted in (False, True):
            for discharge, recharge, accepted in (
                (25, 60, True), (31, 60, False), (25, 49, False),
            ):
                with self.subTest(
                    encrypted=encrypted, discharge=discharge, recharge=recharge,
                ):
                    device, client = self.make_station(encrypted=encrypted)
                    fresh = b"".join(
                        value.to_bytes(4, "little")
                        for value in (95, 50, 90, 30, 10, 20)
                    )
                    client.values[0x05] = fresh
                    if accepted:
                        await device.set_charge_limits(
                            discharge_limit=discharge, recharge_limit=recharge,
                        )
                        self.assertEqual(device.data["discharge_limit"], discharge)
                        self.assertEqual(device.data["recharge_limit"], recharge)
                        written = duml.parse_keyed_values(client.requests[1][1])
                        self.assertEqual(set(written), {0x05, 0x0E})
                        self.assertEqual(written[0x0E], b"\x0c\x001e00efffff3f")
                        self.assertEqual(written[0x05][:8], fresh[:8])
                        self.assertEqual(written[0x05][12:20], fresh[12:20])
                    else:
                        with self.assertRaises(device_module.DjiPowerError):
                            await device.set_charge_limits(
                                discharge_limit=discharge, recharge_limit=recharge,
                            )
                        self.assertFalse(client.did_set)
                    self.assertEqual(device.data["discharge_limit_min"], 10)
                    self.assertEqual(device.data["discharge_limit_max"], 30)
                    self.assertEqual(device.data["recharge_limit_min"], 50)
                    self.assertEqual(device.data["recharge_limit_max"], 95)

    async def test_inconsistent_fresh_bounds_never_write_cached_limits(self):
        for values in (
            (70, 70, 70, 15, 0, 0),
            (100, 70, 60, 15, 0, 0),
            (100, 70, 100, 0, 0, 0),
            (100, 70, 100, 15, 0, 16),
        ):
            with self.subTest(values=values):
                device, client = self.make_station()
                client.values[0x05] = b"".join(
                    value.to_bytes(4, "little") for value in values
                )
                with self.assertRaisesRegex(device_module.DjiPowerError, "unavailable"):
                    await device.set_charge_limits(recharge_limit=80)
                self.assertFalse(client.did_set)
                self.assert_charge_limits_unavailable(device)

    async def test_charge_limit_write_reclamps_present_reserve_atomically(self):
        for encrypted in (False, True):
            for reserve, kwargs, expected in (
                (bytes.fromhex("01025a00"), {"recharge_limit": 80}, 80),
                (bytes.fromhex("01010200"), {"discharge_limit": 15}, 20),
                (bytes.fromhex("00035000cafe"), {"recharge_limit": 80}, 80),
                (bytes.fromhex("0002ffffcafe"), {"recharge_limit": 80}, 80),
            ):
                with self.subTest(encrypted=encrypted, reserve=reserve, kwargs=kwargs):
                    device, client = self.make_station(encrypted=encrypted)
                    device.data.update(duml.parse_telemetry(
                        duml.build_keyed_set_payload(
                            [(0x06, bytes.fromhex("01013200"))], timestamp_ms=1,
                        )
                    ))
                    client.values[0x06] = reserve
                    await device.set_charge_limits(**kwargs)

                    written = duml.parse_keyed_values(client.requests[1][1])
                    self.assertEqual(list(written), [0x05, 0x06, 0x0E])
                    self.assertEqual(
                        written[0x06],
                        reserve[:2] + expected.to_bytes(2, "little") + reserve[4:],
                    )
                    self.assertEqual(written[0x0E], b"\x0c\x001e00efffff3f")
                    self.assertEqual(device.data["key_06"], written[0x06].hex())
                    reads = [item for item in client.requests
                             if item[0] == duml.GET_COMMAND]
                    self.assertEqual(
                        reads, [(duml.GET_COMMAND, b"\x00\x05\x10\x06\x10")] * 2,
                    )
                    self.assertFalse(device._operation_lock.locked())
                    self.assertEqual(device._pending, {})

    async def test_fresh_reserve_absence_never_reuses_cached_record(self):
        self.device.data.update(duml.parse_telemetry(duml.build_keyed_set_payload(
            [(0x06, bytes.fromhex("01015a00"))], timestamp_ms=1,
        )))
        await self.device.set_charge_limits(recharge_limit=80)

        written = duml.parse_keyed_values(self.client.requests[1][1])
        self.assertEqual(set(written), {0x05, 0x0E})
        self.assertIsNone(self.device.data["key_06"])
        self.assertIsNone(self.device.data["energy_reserve"])
        self.assertEqual(
            self.client.requests[-1], (duml.GET_COMMAND, b"\x00\x05\x10"),
        )

    async def test_malformed_present_reserve_prevents_any_write(self):
        for reserve in (b"", b"\x01", bytes(3)):
            with self.subTest(reserve=reserve):
                device, client = self.make_station()
                client.values[0x06] = reserve
                with self.assertRaisesRegex(device_module.DjiPowerError, "reserve"):
                    await device.set_charge_limits(recharge_limit=80)
                self.assertFalse(client.did_set)
                self.assertEqual(device.data["recharge_limit"], 100)
                self.assertIsNone(device.data["key_06"])

    async def test_partial_or_headerless_charge_limit_response_never_writes(self):
        for status in (
            b"", bytes(2), (1).to_bytes(4, "little"),
            (3).to_bytes(4, "little"), (4).to_bytes(4, "little"),
        ):
            with self.subTest(status=status):
                device, client = self.make_station()
                client.get_status = status
                with self.assertRaisesRegex(device_module.DjiPowerError, "complete"):
                    await device.set_charge_limits(recharge_limit=80)
                self.assertFalse(client.did_set)
                self.assert_charge_limits_unavailable(device)
                self.assertFalse(device._operation_lock.locked())
                self.assertEqual(device._pending, {})

    async def test_complete_success_or_missing_status_allows_limit_transaction(self):
        for encrypted in (False, True):
            for status in (0, 2):
                for reserve_present in (False, True):
                    with self.subTest(
                        encrypted=encrypted, status=status, reserve=reserve_present,
                    ):
                        device, client = self.make_station(encrypted=encrypted)
                        client.get_status = status.to_bytes(4, "little")
                        if reserve_present:
                            client.values[0x06] = bytes.fromhex("01015a00")
                        await device.set_charge_limits(recharge_limit=80)
                        self.assertEqual(device.data["recharge_limit"], 80)
                        written = duml.parse_keyed_values(client.requests[1][1])
                        self.assertEqual(0x06 in written, reserve_present)
                        self.assertEqual(len(client.requests), 3)
                        if reserve_present:
                            self.assertEqual(device.data["energy_reserve"], 80)
                        else:
                            self.assertIsNone(device.data.get("key_06"))

    async def test_captured_missing_status_envelope_allows_fresh_limit_write(self):
        captured = duml.parse_keyed_values(CAPTURED_KEYED_CONFIG)
        self.assertEqual(CAPTURED_KEYED_CONFIG[:4], b"\x02\x00\x00\x00")
        self.client.get_status = CAPTURED_KEYED_CONFIG[:4]
        self.client.get_shared_header = CAPTURED_KEYED_CONFIG[4:20]
        self.client.values.update({key: captured[key] for key in (0x05, 0x06)})

        await self.device.set_charge_limits(recharge_limit=70)

        written = duml.parse_keyed_values(self.client.requests[1][1])
        self.assertEqual(list(written), [0x05, 0x06, 0x0E])
        self.assertEqual(written[0x06], captured[0x06][:2] + b"\x46\x00")
        self.assertEqual(self.device.data["recharge_limit"], 70)
        self.assertEqual(self.device.data["key_06"], written[0x06].hex())

    async def test_every_written_charge_limit_key_needs_successful_ack(self):
        for key in (0x05, 0x06, 0x0E):
            for ack in (None, b"\x01\x00\x00\x00"):
                with self.subTest(key=key, ack=ack):
                    device, client = self.make_station()
                    client.values[0x06] = bytes.fromhex("01015a00")
                    client.ack_values[key] = ack
                    with self.assertRaises(device_module.DjiPowerError):
                        await device.set_charge_limits(recharge_limit=80)
                    self.assertEqual(len(client.requests), 2)
                    self.assertEqual(client.requests[-1][0], duml.SET_COMMAND)
                    self.assertEqual(device.data["recharge_limit"], 100)
                    self.assertEqual(device.data["energy_reserve"], 90)
                    self.assertFalse(device._operation_lock.locked())
                    self.assertEqual(device._pending, {})

    async def test_bad_reserve_readback_cannot_confirm_matching_cached_record(self):
        for reserve in (None, bytes(3), bytes.fromhex("01015a00")):
            with self.subTest(reserve=reserve):
                device, client = self.make_station()
                client.values[0x06] = bytes.fromhex("01015000")
                client.readback_values[0x06] = reserve
                self.sleep_mock.reset_mock()
                with self.assertRaisesRegex(
                    device_module.DjiPowerError, "did not report"
                ):
                    await device.set_charge_limits(recharge_limit=80)
                self.assertEqual(device.data["recharge_limit"], 80)
                self.assertEqual(self.sleep_mock.await_args_list, [call(2)] * 8)
                if reserve is None or len(reserve) < 4:
                    self.assertIsNone(device.data["key_06"])
                    self.assertIsNone(device.data["energy_reserve"])
                else:
                    self.assertEqual(device.data["energy_reserve"], 90)
                self.assertFalse(device._operation_lock.locked())
                self.assertEqual(device._pending, {})

    async def test_missing_fresh_limits_never_writes_cached_record(self):
        for encrypted in (False, True):
            for value in (None, b"", bytes(23)):
                with self.subTest(encrypted=encrypted, value=value):
                    device, client = self.make_station(encrypted=encrypted)
                    client.values[0x05] = value

                    with self.assertRaisesRegex(
                        device_module.DjiPowerError, "unavailable"
                    ):
                        await device.set_charge_limits(recharge_limit=80)

                    self.assert_charge_limits_unavailable(device)
                    self.assertFalse(device.data["ac_enabled"])
                    self.assertEqual(
                        client.requests,
                        [(duml.GET_COMMAND, b"\x00\x05\x10\x06\x10")],
                    )

    async def test_missing_readback_cannot_confirm_matching_cached_values(self):
        for method, kwargs in (
            ("set_ac", {"enabled": False}),
            ("set_charge_limits", {"recharge_limit": 100}),
        ):
            with self.subTest(control=method):
                device, client = self.make_station()
                client.omit_after_set = True
                self.sleep_mock.reset_mock()
                with self.assertRaisesRegex(
                    device_module.DjiPowerError,
                    "cannot read" if method == "set_ac" else "did not report",
                ):
                    await getattr(device, method)(**kwargs)
                self.assertEqual(
                    self.sleep_mock.await_args_list,
                    [] if method == "set_ac" else [call(2)] * 8,
                )
                if method == "set_ac":
                    self.assertIsNone(device.data["power_switches"])
                    self.assertIsNone(device.data["ac_enabled"])
                else:
                    self.assert_charge_limits_unavailable(device)

    async def test_invalid_limit_readback_clears_state_then_retries(self):
        for encrypted in (False, True):
            for invalid in (None, bytes(23)):
                with self.subTest(encrypted=encrypted, invalid=invalid):
                    device, client = self.make_station(encrypted=encrypted)
                    send = client.write_gatt_char
                    readbacks = 0

                    async def delayed_record(
                        uuid, value, *, response,
                        client=client, send=send, invalid=invalid,
                    ):
                        nonlocal readbacks
                        packet = duml.DumlPacket.decode(value)
                        current = client.values[0x05]
                        if client.did_set and packet.command_id == duml.GET_COMMAND:
                            readbacks += 1
                            if readbacks == 1:
                                client.values[0x05] = invalid
                        try:
                            await send(uuid, value, response=response)
                        finally:
                            if readbacks == 1:
                                client.values[0x05] = current

                    self.sleep_mock.reset_mock()
                    self.sleep_mock.side_effect = (
                        lambda _delay, device=device:
                            self.assert_charge_limits_unavailable(device)
                    )
                    client.write_gatt_char = delayed_record

                    await device.set_charge_limits(recharge_limit=80)

                    self.assertEqual(readbacks, 2)
                    self.sleep_mock.assert_awaited_once_with(2)
                    self.assertEqual(device.data["recharge_limit"], 80)
                    self.assertEqual(device.data["discharge_limit"], 0)
                    self.assertFalse(device._operation_lock.locked())
                    self.assertEqual(device._pending, {})

    async def test_failed_limit_reads_invalidate_stale_values(self):
        for encrypted in (False, True):
            for confirmation in (False, True):
                for error_type in (BleakError, EOFError, TimeoutError):
                    with self.subTest(
                        encrypted=encrypted, confirmation=confirmation,
                        error=error_type.__name__,
                    ):
                        device, client = self.make_station(encrypted=encrypted)
                        client.values[0x06] = bytes.fromhex("01015a00")
                        device.data.update(duml.parse_telemetry(
                            duml.build_keyed_set_payload(
                                [(0x06, client.values[0x06])], timestamp_ms=1,
                            )
                        ))
                        send = client.write_gatt_char

                        async def fail_read(
                            uuid, value, *, response, client=client, send=send,
                            confirmation=confirmation, error_type=error_type,
                        ):
                            packet = duml.DumlPacket.decode(value)
                            if packet.command_id == duml.GET_COMMAND and (
                                not confirmation or client.did_set
                            ):
                                raise error_type("read failed")
                            await send(uuid, value, response=response)

                        client.write_gatt_char = fail_read
                        with self.assertRaises(device_module.DjiPowerError):
                            await device.set_charge_limits(recharge_limit=80)

                        self.assert_charge_limits_unavailable(device)
                        self.assertIsNone(device.data["key_06"])
                        self.assertIsNone(device.data["energy_reserve"])
                        self.assertFalse(device.data["ac_enabled"])
                        self.assertEqual(
                            int.from_bytes(client.values[0x05][8:12], "little"),
                            80 if confirmation else 100,
                        )
                        self.assertTrue(device.is_connected)
                        self.assertFalse(device._operation_lock.locked())
                        self.assertEqual(device._pending, {})

    async def test_limit_read_disconnect_never_publishes_invalidated_state(self):
        for encrypted in (False, True):
            for confirmation in (False, True):
                for error_type in (BleakError, EOFError):
                    with self.subTest(
                        encrypted=encrypted, confirmation=confirmation,
                        error=error_type.__name__,
                    ):
                        device, client = self.make_station(encrypted=encrypted)
                        send = client.write_gatt_char
                        updates = []
                        device.add_state_listener(updates.append)

                        async def disconnect_read(
                            uuid, value, *, response, device=device, client=client,
                            send=send, confirmation=confirmation, error_type=error_type,
                        ):
                            packet = duml.DumlPacket.decode(value)
                            if packet.command_id == duml.GET_COMMAND and (
                                not confirmation or client.did_set
                            ):
                                device._on_disconnect(client)
                                raise error_type("read failed")
                            await send(uuid, value, response=response)

                        client.write_gatt_char = disconnect_read
                        with self.assertRaises(device_module.DjiPowerDisconnectedError):
                            await device.set_charge_limits(recharge_limit=80)

                        self.assertEqual(updates, [])
                        self.assertFalse(device.is_connected)
                        self.assertFalse(device._operation_lock.locked())
                        self.assertEqual(device._pending, {})

    async def test_stale_readback_retries_then_confirms(self):
        self.client.apply_set = False

        async def apply_after_delay(_delay):
            self.assertEqual(len(self.client.requests), 4)
            self.client.values.update(
                duml.parse_keyed_values(self.client.requests[2][1])
            )

        self.sleep_mock.side_effect = apply_after_delay
        await self.device.set_ac(True)

        self.assertTrue(self.device.data["ac_enabled"])
        self.sleep_mock.assert_awaited_once_with(2)

    async def test_unapplied_write_exhausts_retries_without_confirming(self):
        self.client.apply_set = False

        with self.assertRaisesRegex(device_module.DjiPowerError, "did not report"):
            await self.device.set_ac(True)

        self.assertFalse(self.device.data["ac_enabled"])
        self.assertEqual(len(self.client.requests), 12)
        self.assertEqual(self.sleep_mock.await_args_list, [call(2)] * 8)

    async def test_valid_mismatching_limits_remain_available_during_retries(self):
        for eventually_matches in (False, True):
            with self.subTest(eventually_matches=eventually_matches):
                device, client = self.make_station()
                client.apply_set = False
                limits = bytearray(client.values[0x05])
                limits[8:12] = (90).to_bytes(4, "little")
                client.values[0x05] = bytes(limits)

                async def later_readback(
                    _delay, device=device, client=client, limits=limits,
                    eventually_matches=eventually_matches,
                ):
                    self.assertEqual(device.data["recharge_limit"], 90)
                    self.assertIsInstance(device.data["key_05"], str)
                    if eventually_matches:
                        limits[8:12] = (80).to_bytes(4, "little")
                        client.values[0x05] = bytes(limits)

                self.sleep_mock.reset_mock()
                self.sleep_mock.side_effect = later_readback
                if eventually_matches:
                    await device.set_charge_limits(recharge_limit=80)
                    self.assertEqual(device.data["recharge_limit"], 80)
                    self.sleep_mock.assert_awaited_once_with(2)
                else:
                    with self.assertRaisesRegex(
                        device_module.DjiPowerError, "did not report"
                    ):
                        await device.set_charge_limits(recharge_limit=80)
                    self.assertEqual(device.data["recharge_limit"], 90)
                    self.assertEqual(self.sleep_mock.await_args_list, [call(2)] * 8)

    async def test_set_transport_errors_are_normalized_without_exposing_payloads(self):
        for encrypted in (False, True):
            for disconnected in (False, True):
                for error_type in (BleakError, EOFError):
                    with self.subTest(
                        encrypted=encrypted, disconnected=disconnected,
                        error=error_type.__name__,
                    ):
                        device, client = self.make_station(encrypted=encrypted)
                        send = client.write_gatt_char
                        attempted = False
                        updates = []
                        device.add_state_listener(updates.append)

                        async def fail_set(
                            uuid, value, *, response, device=device, client=client,
                            send=send, disconnected=disconnected, error_type=error_type,
                        ):
                            nonlocal attempted
                            packet = duml.DumlPacket.decode(value)
                            if packet.command_id == duml.SET_COMMAND:
                                attempted = True
                                if disconnected:
                                    device._on_disconnect(client)
                                raise error_type("private detail " + "ab" * 16)
                            await send(uuid, value, response=response)

                        client.write_gatt_char = fail_set
                        expected = (
                            device_module.DjiPowerDisconnectedError if disconnected
                            else device_module.DjiPowerError
                        )
                        with self.assertRaises(expected) as raised:
                            await device.set_ac(True)

                        self.assertTrue(attempted)
                        self.assertEqual(
                            str(raised.exception),
                            "Bluetooth connection lost" if disconnected
                            else "Bluetooth transport failed during 0x63 request",
                        )
                        self.assertEqual(updates, [])
                        self.assertFalse(device.data["ac_enabled"])
                        self.assertEqual(
                            client.requests, [
                                (duml.GET_COMMAND, b"\x00\x0d\x10"),
                                (duml.GET_COMMAND, b"\x00\x0e\x10"),
                            ]
                        )
                        self.assertFalse(device._operation_lock.locked())
                        self.assertEqual(device._pending, {})

    async def test_rejected_ack_never_starts_readback(self):
        for method, kwargs in (
            ("set_ac", {"enabled": True}),
            ("set_charge_limits", {"recharge_limit": 80}),
        ):
            for ack in (None, bytes.fromhex("01000000")):
                with self.subTest(control=method, ack=ack):
                    device, client = self.make_station()
                    client.ack_value = ack
                    with self.assertRaises(device_module.DjiPowerError):
                        await getattr(device, method)(**kwargs)
                    self.assertEqual(client.requests[-1][0], duml.SET_COMMAND)
                    self.sleep_mock.assert_not_awaited()
                    self.assertFalse(device.data["ac_enabled"])
                    self.assertEqual(device.data["recharge_limit"], 100)

    async def test_cancelled_confirmation_releases_lock_and_pending_request(self):
        reading = asyncio.Event()
        send = self.client.write_gatt_char

        async def stall_readback(*args, **kwargs):
            if self.client.did_set:
                reading.set()
                await asyncio.Event().wait()
            await send(*args, **kwargs)

        self.client.write_gatt_char = stall_readback
        task = asyncio.create_task(self.device.set_ac(True))
        await reading.wait()
        self.assertTrue(self.device._operation_lock.locked())
        self.assertTrue(self.device._pending)
        self.assertFalse(self.device.data["ac_enabled"])

        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        self.assertFalse(self.device._operation_lock.locked())
        self.assertEqual(self.device._pending, {})
        self.client.write_gatt_char = send
        await self.device.set_ac(False)
        self.assertFalse(self.device.data["ac_enabled"])

    async def test_cancelled_combined_limit_confirmation_releases_lock(self):
        self.client.values[0x06] = bytes.fromhex("01015a00")
        reading = asyncio.Event()
        send = self.client.write_gatt_char

        async def stall_readback(*args, **kwargs):
            if self.client.did_set:
                reading.set()
                await asyncio.Event().wait()
            await send(*args, **kwargs)

        self.client.write_gatt_char = stall_readback
        task = asyncio.create_task(self.device.set_charge_limits(recharge_limit=80))
        await reading.wait()
        self.assertTrue(self.device._operation_lock.locked())
        self.assertTrue(self.device._pending)
        self.assertEqual(self.device.data["recharge_limit"], 100)
        self.assertEqual(self.device.data["energy_reserve"], 90)

        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        self.assertFalse(self.device._operation_lock.locked())
        self.assertEqual(self.device._pending, {})
        self.client.write_gatt_char = send
        await self.device.set_charge_limits(recharge_limit=90)
        self.assertEqual(self.device.data["recharge_limit"], 90)
        self.assertEqual(self.device.data["energy_reserve"], 80)


class EcoModeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.device = device_module.DjiPowerDevice(
            FakeBleDevice(), "ab" * 16, name="Test station", model="DJI Power 2000"
        )
        self.client = DischargePowerClient(self.device)
        self.device._client = self.client
        self.device._write_characteristic = object()
        self.sleep = patch.object(
            device_module.asyncio, "sleep", new_callable=AsyncMock
        )
        self.sleep_mock = self.sleep.start()
        self.addCleanup(self.sleep.stop)

    def assert_eco_mode_unavailable(self):
        self.assertFalse(self.device.data["charge_power_available"])
        self.assertFalse(self.device.data["discharge_power_available"])
        for key in (
            "key_18", "power_adjustment", "charge_power_w", "charge_power_min_w",
            "charge_power_max_w", "discharge_power_w", "discharge_power_min_w",
            "discharge_power_max_w",
        ):
            self.assertIsNone(self.device.data[key], key)

    def assert_eco_reads_without_write(self):
        expected = [(duml.GET_COMMAND, b"\x00\x18\x10")]
        if self.client.value is not None:
            expected.append((duml.GET_COMMAND, b"\x00\x0e\x10"))
        self.assertEqual(self.client.requests, expected)

    def sent_records(self) -> list[bytes]:
        return [
            duml.parse_keyed_values(payload)[0x18]
            for command, payload in self.client.requests
            if command == duml.SET_COMMAND
        ]

    async def test_confirmed_eco_controls_do_not_wait_before_first_readback(self):
        for method, value in (
            (self.device.set_discharge_power, 422),
            (self.device.set_charge_power, 700),
            (self.device.set_power_adjustment, "Automatic"),
        ):
            with self.subTest(control=method.__name__):
                await method(value)
                self.sleep_mock.assert_not_awaited()

    async def test_auro_sends_the_power_2000_eco_writes(self):
        self.device.model = "DJI Power Auro 2000 Elite"
        await self.device.set_discharge_power(422)
        await self.device.set_charge_power(700)
        self.assertEqual(self.device.data["discharge_power_w"], 422)
        self.assertEqual(self.device.data["charge_power_w"], 700)
        await self.device.set_power_adjustment("Automatic")
        self.assertEqual(self.device.data["power_adjustment"], "Automatic")
        self.assertEqual(
            [command for command, _ in self.client.requests],
            ECO_WRITE_COMMANDS * 3,
        )

    async def test_stale_first_readback_retries_until_station_applies_write(self):
        self.client.apply_set = False

        async def apply_after_delay(delay):
            self.assertEqual(delay, 2)
            # SET was followed by a fresh GET before any retry delay.
            self.assertEqual(
                [command for command, _ in self.client.requests],
                ECO_WRITE_COMMANDS,
            )
            requested = duml.parse_keyed_values(self.client.requests[2][1])
            self.client.value = requested[0x18]

        self.sleep_mock.side_effect = apply_after_delay
        await self.device.set_discharge_power(422)

        self.sleep_mock.assert_awaited_once_with(2)
        self.assertEqual(self.device.data["discharge_power_w"], 422)

    async def test_last_retry_retains_sixteen_seconds_of_settling_time(self):
        self.client.apply_set = False

        async def apply_on_last_retry(_delay):
            if self.sleep_mock.await_count == 8:
                requested = duml.parse_keyed_values(self.client.requests[2][1])
                self.client.value = requested[0x18]

        self.sleep_mock.side_effect = apply_on_last_retry
        await self.device.set_discharge_power(422)

        self.assertEqual(self.sleep_mock.await_args_list, [call(2)] * 8)
        self.assertEqual(len(self.client.requests), 12)

    async def test_rapid_watt_changes_confirm_in_order_without_fixed_delays(self):
        await asyncio.gather(
            *(self.device.set_discharge_power(watts) for watts in (94, 95, 96))
        )

        self.sleep_mock.assert_not_awaited()
        self.assertEqual(self.device.data["discharge_power_w"], 96)
        self.assertEqual(
            [command for command, _ in self.client.requests],
            ECO_WRITE_COMMANDS * 3,
        )

    async def test_queued_mode_change_waits_for_watt_confirmation(self):
        reading = asyncio.Event()
        release = asyncio.Event()
        queued = asyncio.Event()
        send = self.client.write_gatt_char

        async def hold_first_readback(*args, **kwargs):
            if len(self.client.requests) == 3:
                reading.set()
                await release.wait()
            await send(*args, **kwargs)

        async def change_mode():
            queued.set()
            await self.device.set_power_adjustment("Automatic")

        self.client.write_gatt_char = hold_first_readback
        first = asyncio.create_task(self.device.set_discharge_power(422))
        await reading.wait()
        second = asyncio.create_task(change_mode())
        await queued.wait()

        self.assertFalse(first.done())
        self.assertFalse(second.done())
        self.assertEqual(len(self.client.requests), 3)
        self.assertEqual(self.device.data["discharge_power_w"], 93)
        release.set()
        await asyncio.gather(first, second)

        self.sleep_mock.assert_not_awaited()
        self.assertEqual(self.device.data["power_adjustment"], "Automatic")
        self.assertEqual(int.from_bytes(self.client.value[38:42], "little"), 422)
        self.assertEqual(
            [command for command, _ in self.client.requests],
            ECO_WRITE_COMMANDS * 2,
        )

    async def test_queued_charge_and_discharge_writes_preserve_both_setpoints(self):
        reading = asyncio.Event()
        release = asyncio.Event()
        queued = asyncio.Event()
        send = self.client.write_gatt_char

        async def hold_first_readback(*args, **kwargs):
            if len(self.client.requests) == 3:
                reading.set()
                await release.wait()
            await send(*args, **kwargs)

        async def discharge():
            queued.set()
            await self.device.set_discharge_power(422)

        self.client.write_gatt_char = hold_first_readback
        first = asyncio.create_task(self.device.set_charge_power(700))
        await reading.wait()
        second = asyncio.create_task(discharge())
        await queued.wait()
        self.assertFalse(second.done())
        self.assertEqual(len(self.client.requests), 3)
        self.assertEqual(self.device.data["charge_power_w"], 500)

        release.set()
        await asyncio.gather(first, second)

        self.assertEqual(self.device.data["charge_power_w"], 700)
        self.assertEqual(self.device.data["discharge_power_w"], 422)
        self.sleep_mock.assert_not_awaited()
        self.assertEqual(
            [command for command, _ in self.client.requests],
            ECO_WRITE_COMMANDS * 2,
        )

    async def test_initial_config_defers_optional_eco_and_schedule_reads(self):
        await self.device.refresh_config()
        self.assertEqual(self.client.requests, [
            (duml.GET_COMMAND, bytes.fromhex("00 01 10")),
            (duml.GET_COMMAND, INITIAL_CONFIG_GET),
        ])
        self.assertNotIn("key_18", self.device.data)

    async def test_missing_optional_config_does_not_break_discovery(self):
        await self.device._discover_capabilities()
        self.assertEqual(self.device.data["charge_power_w"], 500)
        self.client.value = None
        await self.device._discover_capabilities()
        self.assert_eco_mode_unavailable()

    async def test_optional_read_failure_is_tolerated_but_disconnect_propagates(self):
        read_config = self.device._read_config
        for error in (
            device_module.DjiPowerError("timeout waiting for 0x60 response"),
            device_module.DjiPowerError("station returned malformed config data"),
            device_module.DjiPowerDisconnectedError("disconnected"),
        ):
            async def fail_eco_mode(*keys, error=error, **kwargs):
                if 0x18 in keys:
                    raise error
                return await read_config(*keys, **kwargs)

            with self.subTest(error=str(error)), patch.object(
                self.device, "_read_config", side_effect=fail_eco_mode
            ):
                if isinstance(error, device_module.DjiPowerDisconnectedError):
                    with self.assertRaises(device_module.DjiPowerDisconnectedError):
                        await self.device._discover_capabilities()
                else:
                    await self.device._discover_capabilities()
                    self.assert_eco_mode_unavailable()

    async def test_optional_eco_transport_failures_clear_state_and_allow_recovery(self):
        send = self.client.write_gatt_char
        for error_type in (BleakError, EOFError):
            with self.subTest(error=error_type.__name__):
                await self.device._read_eco_mode()
                self.assertEqual(self.device.data["charge_power_w"], 500)
                self.device.data["battery_percent"] = 80

                async def fail_eco(uuid, value, *, response, error_type=error_type):
                    if duml.DumlPacket.decode(value).payload == b"\x00\x18\x10":
                        raise error_type("read failed")
                    return await send(uuid, value, response=response)

                with (
                    patch.object(self.client, "write_gatt_char", fail_eco),
                    self.assertRaises(device_module.DjiPowerError),
                ):
                    await self.device._read_eco_mode()

                self.assert_eco_mode_unavailable()
                self.assertEqual(self.device.data["battery_percent"], 80)
                self.assertTrue(self.device.is_connected)
                self.assertEqual(self.device._pending, {})
                await self.device._read_eco_mode()
                self.assertEqual(self.device.data["charge_power_w"], 500)

    async def test_eco_transport_loss_does_not_publish_after_disconnect(self):
        for error_type in (BleakError, EOFError):
            with self.subTest(error=error_type.__name__):
                self.device._client = self.client
                self.device._write_characteristic = object()
                await self.device._read_eco_mode()
                updates = []
                unsubscribe = self.device.add_state_listener(updates.append)

                async def lose_link(*_args, error_type=error_type, **_kwargs):
                    self.device._on_disconnect(self.client)
                    raise error_type("read failed")

                with (
                    patch.object(self.client, "write_gatt_char", lose_link),
                    self.assertRaises(device_module.DjiPowerDisconnectedError),
                ):
                    await self.device._read_eco_mode()

                unsubscribe()
                self.assertEqual(updates, [])
                self.assertFalse(self.device.is_connected)
                self.assertEqual(self.device._pending, {})

    async def test_charge_write_uses_fresh_config_and_preserves_other_fields(self):
        await self.device._read_eco_mode()
        fresh = bytearray(SYNTHETIC_ECO_MODE + b"future-extension")
        fresh[38:42] = (211).to_bytes(4, "little")
        fresh[2:4] = b"\x01\x01"
        self.client.value = bytes(fresh)
        self.client.requests.clear()

        await self.device.set_charge_power(700)

        self.assertEqual(
            [command for command, _ in self.client.requests],
            ECO_WRITE_COMMANDS,
        )
        sent = duml.parse_keyed_values(self.client.requests[2][1])[0x18]
        self.assertEqual(sent[:26], fresh[:26])
        self.assertEqual(sent[26:30], (700).to_bytes(4, "little"))
        self.assertEqual(sent[30:], fresh[30:])
        self.assertEqual(self.device.data["charge_power_w"], 700)
        self.assertEqual(self.device.data["discharge_power_w"], 211)
        self.sleep_mock.assert_not_awaited()

    async def test_charge_write_rechecks_mode_and_bounds_before_sending(self):
        await self.device._read_eco_mode()
        automatic = bytearray(SYNTHETIC_ECO_MODE)
        automatic[17] = 1
        lower_max = bytearray(SYNTHETIC_ECO_MODE)
        lower_max[18:22] = (600).to_bytes(4, "little")
        for state, watts in (
            (None, 700),
            (SYNTHETIC_ECO_MODE[:85], 700),
            (bytes(automatic), 700),
            (bytes(lower_max), 700),
            (SYNTHETIC_ECO_MODE, 99),
            (SYNTHETIC_ECO_MODE, 1201),
            (SYNTHETIC_ECO_MODE, 700.5),
        ):
            with self.subTest(state_length=len(state or b""), watts=watts):
                self.client.value = state
                self.client.requests.clear()
                with self.assertRaises(device_module.DjiPowerError):
                    await self.device.set_charge_power(watts)
                self.assert_eco_reads_without_write()

    async def test_charge_write_requires_ack_and_matching_fresh_readback(self):
        for failure in ("missing_ack", "rejected_ack", "malformed_ack", "unapplied"):
            with self.subTest(failure=failure):
                self.client = DischargePowerClient(self.device)
                self.device._client = self.client
                self.device._write_characteristic = object()
                if failure == "missing_ack":
                    self.client.ack_value = None
                elif failure == "rejected_ack":
                    self.client.ack_value = bytes.fromhex("01000000")
                elif failure == "malformed_ack":
                    self.client.ack_value = b"\x00"
                else:
                    self.client.apply_set = False

                with self.assertRaises(device_module.DjiPowerError):
                    await self.device.set_charge_power(700)

                self.assertEqual(self.device.data["charge_power_w"], 500)
                self.assertEqual(self.device.data["discharge_power_w"], 93)
                self.assertEqual(
                    len(self.client.requests), 12 if failure == "unapplied" else 3
                )

    async def test_missing_charge_readback_clears_the_setpoint(self):
        self.client.omit_after_set = True

        with self.assertRaisesRegex(device_module.DjiPowerError, "omitted"):
            await self.device.set_charge_power(700)

        self.assertFalse(self.device.data["charge_power_available"])
        self.assertIsNone(self.device.data["charge_power_w"])
        self.assertFalse(self.device.data["discharge_power_available"])

    async def test_charge_below_station_minimum_needs_configured_minimum(self):
        with self.assertRaisesRegex(
            device_module.DjiPowerError, "between 100 and 1200"
        ):
            await self.device.set_charge_power(80)
        self.assert_eco_reads_without_write()

        self.client.requests.clear()
        self.device.set_charge_power_minimum(50)
        await self.device.set_charge_power(80)

        self.assertEqual(
            [command for command, _ in self.client.requests], ECO_WRITE_COMMANDS
        )
        sent = duml.parse_keyed_values(self.client.requests[2][1])[0x18]
        self.assertEqual(sent, charge_watts(SYNTHETIC_ECO_MODE, 80))
        self.assertTrue(self.device.data["charge_power_available"])
        self.assertEqual(self.device.data["charge_power_min_w"], 50)
        self.assertEqual(self.device.data["charge_power_w"], 80)
        with self.assertRaisesRegex(
            device_module.DjiPowerError, "between 50 and 1200"
        ):
            await self.device.set_charge_power(49)

    async def test_charge_below_station_minimum_accepts_reported_midpoint(self):
        self.device.set_charge_power_minimum(50)
        self.client.after_set = station_midpoint

        await self.device.set_charge_power(80)

        sent = duml.parse_keyed_values(self.client.requests[2][1])[0x18]
        self.assertEqual(sent[26:30], (80).to_bytes(4, "little"))
        # The written value is shown; diagnostics keep the station's record.
        self.assertEqual(self.device.data["charge_power_w"], 80)
        self.assertEqual(
            bytes.fromhex(self.device.data["key_18"])[26:30],
            (650).to_bytes(4, "little"),
        )
        self.sleep_mock.assert_not_awaited()

    async def test_midpoint_confirms_only_writes_below_station_minimum(self):
        self.device.set_charge_power_minimum(50)
        for watts, reported in ((80, 700), (700, 650)):
            with self.subTest(watts=watts, reported=reported):
                self.client.value = SYNTHETIC_ECO_MODE
                self.client.after_set = (
                    lambda value, reported=reported: charge_watts(value, reported)
                )
                with self.assertRaisesRegex(
                    device_module.DjiPowerError, "did not report"
                ):
                    await self.device.set_charge_power(watts)
                self.assertEqual(self.device.data["charge_power_w"], reported)

    async def test_below_minimum_charge_power_is_shown_and_kept(self):
        self.device.set_charge_power_minimum(50)
        self.client.after_set = station_midpoint
        await self.device.set_charge_power(80)

        await self.device.set_discharge_power(422)

        # Other edits keep the written value instead of sending the midpoint.
        sent = self.sent_records()[-1]
        self.assertEqual(sent[26:30], (80).to_bytes(4, "little"))
        self.assertEqual(sent[38:42], (422).to_bytes(4, "little"))
        self.assertEqual(self.device.data["charge_power_w"], 80)
        self.assertEqual(self.device.data["discharge_power_w"], 422)

        # Leaving manual adjustment drops it; the station's value is used again.
        await self.device.set_power_adjustment("Automatic")
        self.assertEqual(self.sent_records()[-1][26:30], (80).to_bytes(4, "little"))
        self.assertFalse(self.device.data["charge_power_available"])
        await self.device.set_power_adjustment("Manual")
        self.assertEqual(self.sent_records()[-1][26:30], (650).to_bytes(4, "little"))
        self.assertEqual(self.device.data["charge_power_w"], 650)

    async def test_reported_change_replaces_below_minimum_charge_power(self):
        self.device.set_charge_power_minimum(50)
        self.client.after_set = station_midpoint
        await self.device.set_charge_power(80)

        for reported in (700, 650):
            self.client.value = charge_watts(self.client.value, reported)
            self.client.send(
                duml.TELEMETRY_COMMAND,
                duml.build_keyed_set_payload([(0x18, self.client.value)]),
            )
            self.assertEqual(self.device.data["charge_power_w"], reported)

        await self.device.set_discharge_power(422)
        self.assertEqual(self.sent_records()[-1][26:30], (650).to_bytes(4, "little"))

    async def test_minimum_change_forgets_a_below_minimum_value_it_disallows(self):
        self.device.set_charge_power_minimum(50)
        self.client.after_set = station_midpoint
        await self.device.set_charge_power(80)

        for minimum, shown in ((60, 80), (90, 650), (50, 650)):
            with self.subTest(minimum=minimum):
                self.device.set_charge_power_minimum(minimum)
                self.assertEqual(self.device.data["charge_power_w"], shown)

        await self.device.set_charge_power(80)
        self.assertEqual(self.device.data["charge_power_w"], 80)
        self.device.set_charge_power_minimum(None)
        self.assertEqual(self.device.data["charge_power_w"], 650)

    async def test_unchanged_eco_settings_are_not_rewritten(self):
        for method, value in (
            (self.device.set_charge_power, 500),
            (self.device.set_discharge_power, 93),
            (self.device.set_power_adjustment, "Manual"),
        ):
            with self.subTest(method=method.__name__):
                self.client.requests.clear()
                await method(value)
                self.assert_eco_reads_without_write()
        self.sleep_mock.assert_not_awaited()

    async def test_unchanged_below_minimum_charge_power_waits_to_resend(self):
        self.device.set_charge_power_minimum(50)
        self.client.after_set = station_midpoint
        clock = Mock(return_value=1000.0)

        with patch.object(
            device_module, "time", types.SimpleNamespace(monotonic=clock)
        ):
            for now, watts, written in (
                (1000.0, 80, 1),
                (1030.0, 80, 1),
                (1059.9, 80, 1),
                (1060.0, 80, 2),
                (1061.0, 70, 3),
                (1062.0, 70, 3),
            ):
                with self.subTest(now=now, watts=watts):
                    clock.return_value = now
                    await self.device.set_charge_power(watts)
                    self.assertEqual(len(self.sent_records()), written)
                    self.assertEqual(self.device.data["charge_power_w"], watts)

    async def test_changing_minimum_decodes_cached_and_pushed_records(self):
        below = charge_watts(SYNTHETIC_ECO_MODE, 80)
        self.client.value = below
        await self.device._read_eco_mode()
        self.assertFalse(self.device.data["charge_power_available"])
        requests = list(self.client.requests)
        updates = []
        self.device.add_state_listener(updates.append)

        self.device.set_charge_power_minimum(50)

        self.assertTrue(self.device.data["charge_power_available"])
        self.assertEqual(self.device.data["charge_power_min_w"], 50)
        self.assertEqual(self.device.data["charge_power_w"], 80)
        self.assertEqual(len(updates), 1)
        self.device.set_charge_power_minimum(50)
        self.assertEqual(len(updates), 1)

        self.device.set_charge_power_minimum(None)

        self.assertFalse(self.device.data["charge_power_available"])
        self.assertIsNone(self.device.data["charge_power_w"])
        self.assertEqual(len(updates), 2)
        self.assertEqual(self.client.requests, requests)

        self.device.set_charge_power_minimum(50)
        self.client.send(
            duml.TELEMETRY_COMMAND,
            duml.build_keyed_set_payload([(0x18, charge_watts(below, 70))]),
        )
        self.assertEqual(self.device.data["charge_power_w"], 70)
        self.assertEqual(self.device.data["charge_power_min_w"], 50)

    async def test_set_uses_fresh_config_preserves_other_fields_and_reads_back(self):
        await self.device._read_eco_mode()
        # Simulate another controller changing unrelated settings after our cache.
        fresh = bytearray(SYNTHETIC_ECO_MODE + b"future-extension")
        fresh[2:4] = b"\x01\x01"
        fresh[42:79] = b"x" * 37
        self.client.value = bytes(fresh)
        self.client.requests.clear()
        updates = []
        self.device.add_state_listener(updates.append)

        await self.device.set_discharge_power(422)

        self.assertEqual(
            [command for command, _ in self.client.requests],
            ECO_WRITE_COMMANDS,
        )
        self.assertEqual(self.client.requests[0][1], b"\x00\x18\x10")
        self.assertEqual(self.client.requests[-1][1], b"\x00\x18\x10")
        sent = duml.parse_keyed_values(self.client.requests[2][1])[0x18]
        self.assertEqual(sent[:38], fresh[:38])
        self.assertEqual(sent[38:42], bytes.fromhex("a6010000"))
        self.assertEqual(sent[42:], fresh[42:])
        self.assertEqual(self.device.data["discharge_power_w"], 422)
        self.assertEqual(
            [update["discharge_power_w"] for update in updates], [93, 93, 422]
        )

    async def test_disconnect_during_read_does_not_publish_after_disconnect(self):
        await self.device._read_eco_mode()
        events = []
        self.device.add_state_listener(lambda _: events.append("state"))
        self.device.add_disconnect_listener(lambda _: events.append("disconnected"))

        async def disconnect(_key, **_kwargs):
            self.device._on_disconnect(self.client)
            raise device_module.DjiPowerDisconnectedError("disconnected")

        with (
            patch.object(self.device, "_read_config", side_effect=disconnect),
            self.assertRaises(device_module.DjiPowerDisconnectedError),
        ):
            await self.device.set_discharge_power(422)
        self.assertEqual(events, ["disconnected"])
        self.assertFalse(self.device.is_connected)

    async def test_invalid_fresh_config_or_value_never_sends_set(self) -> None:
        disabled = bytearray(SYNTHETIC_ECO_MODE)
        disabled[17] = 1
        for state, watts in (
            (None, 422),
            (SYNTHETIC_ECO_MODE[:42], 422),
            (bytes(disabled), 422),
            (SYNTHETIC_ECO_MODE, 801),
            (SYNTHETIC_ECO_MODE, 422.5),
        ):
            with self.subTest(state_length=len(state or b""), watts=watts):
                self.client.value = state
                self.client.requests.clear()
                with self.assertRaises(device_module.DjiPowerError):
                    await self.device.set_discharge_power(watts)
                self.assert_eco_reads_without_write()

    async def test_all_known_models_use_reported_eco_capability(self):
        for model in duml.MODEL_NAMES.values():
            with self.subTest(model=model):
                self.device = device_module.DjiPowerDevice(
                    FakeBleDevice(), "ab" * 16, name="Test station", model=model
                )
                self.client = DischargePowerClient(self.device)
                self.device._client = self.client
                self.device._write_characteristic = object()
                await self.device.set_discharge_power(422)
                await self.device.set_charge_power(700)
                await self.device.set_power_adjustment("Automatic")
                self.assertEqual(self.device.data["power_adjustment"], "Automatic")
                self.assertEqual(
                    int.from_bytes(self.client.value[38:42], "little"), 422
                )
                self.assertEqual(
                    int.from_bytes(self.client.value[26:30], "little"), 700
                )

    async def test_unknown_model_cannot_send_eco_controls(self):
        self.device.model = "DJI Power"
        for method, value in (
            (self.device.set_discharge_power, 422),
            (self.device.set_charge_power, 700),
            (self.device.set_power_adjustment, "Automatic"),
        ):
            with self.subTest(control=method.__name__), self.assertRaisesRegex(
                device_module.DjiPowerError, "not supported on this model"
            ):
                await method(value)
        self.assertEqual(self.client.requests, [])

    async def test_rules_missing_from_get_replies_keep_the_latest_rules(self):
        for method, value in (
            (self.device.set_discharge_power, 422),
            (self.device.set_charge_power, 700),
            (self.device.set_power_adjustment, "Automatic"),
        ):
            with self.subTest(control=method.__name__):
                self.client.value = SYNTHETIC_ECO_MODE
                self.client.rules = ECO_RULES
                await self.device._read_eco_mode()
                await self.device._read_station_rules()
                # The Power 1000 V2 omits its rules from every GET reply.
                self.client.rules = None
                await method(value)
                self.assertEqual(self.device.data["station_rules"], [5, 6])
        self.device.data.pop("station_rules")
        self.client.requests.clear()
        with self.assertRaisesRegex(device_module.DjiPowerError, "does not offer"):
            await self.device.set_charge_power(700)
        self.assert_eco_reads_without_write()

    async def test_fresh_rules_override_cached_capability_and_allow_recovery(self):
        for rules in (
            b"bad", b"\x04\x000000", b"\x06\x001e0020", b"\x06\x001e0040",
        ):
            for method, value in (
                (self.device.set_discharge_power, 422),
                (self.device.set_charge_power, 700),
                (self.device.set_power_adjustment, "Automatic"),
            ):
                with self.subTest(rules=rules, control=method.__name__):
                    self.client.value = SYNTHETIC_ECO_MODE
                    self.client.rules = ECO_RULES
                    await self.device._read_eco_mode()
                    await self.device._read_station_rules()
                    self.assertEqual(self.device.data["station_rules"], [5, 6])
                    self.client.rules = rules
                    self.client.requests.clear()
                    with self.assertRaises(device_module.DjiPowerError):
                        await method(value)
                    self.assert_eco_reads_without_write()
                    self.client.rules = ECO_RULES
                    await method(value)
                    self.assertEqual(self.device.data["station_rules"], [5, 6])

    async def test_fresh_available_flag_blocks_controls_until_station_offers_them(self):
        for method, value in (
            (self.device.set_discharge_power, 422),
            (self.device.set_charge_power, 700),
            (self.device.set_power_adjustment, "Automatic"),
        ):
            with self.subTest(control=method.__name__):
                self.client.value = SYNTHETIC_ECO_MODE
                await self.device._read_eco_mode()
                self.assertTrue(self.device.data["eco_available"])
                self.client.value = UNAVAILABLE_ECO_MODE
                self.client.requests.clear()
                with self.assertRaises(device_module.DjiPowerError):
                    await method(value)
                self.assertFalse(self.device.data["eco_available"])
                self.assert_eco_reads_without_write()
                self.client.value = SYNTHETIC_ECO_MODE
                await method(value)
                self.assertTrue(self.device.data["eco_available"])

    async def test_queued_eco_write_checks_rules_after_acquiring_operation_lock(self):
        await self.device._read_eco_mode()
        await self.device._read_station_rules()
        queued = asyncio.Event()

        async def change():
            queued.set()
            await self.device.set_charge_power(700)

        async with self.device._operation_lock:
            task = asyncio.create_task(change())
            await queued.wait()
            self.client.rules = b"\x06\x001e0020"  # Grid controls withdrawn.
            self.client.requests.clear()
        with self.assertRaises(device_module.DjiPowerError):
            await task
        self.assert_eco_reads_without_write()
        self.assertEqual(self.device.data["charge_power_w"], 500)

    async def test_eco_set_requires_successful_rules_ack_as_well_as_eco_ack(self):
        for ack in (None, b"\x01\x00\x00\x00", b"\x00"):
            with self.subTest(rules_ack=ack):
                self.client.rules_ack_value = ack
                self.client.requests.clear()
                with self.assertRaises(device_module.DjiPowerError):
                    await self.device.set_charge_power(700)
                self.assertEqual(self.device.data["charge_power_w"], 500)
                self.assertEqual(len(self.client.requests), 3)

    async def test_failed_or_missing_ack_never_confirms_requested_value(self) -> None:
        for ack, message in (
            (b"\x01\x00\x00\x00", "failed with status 1"),
            (None, "omitted key 0x18"),
            (b"\x00", "malformed"),
        ):
            with self.subTest(ack=ack):
                self.client.ack_value = ack
                self.client.requests.clear()
                with self.assertRaisesRegex(device_module.DjiPowerError, message):
                    await self.device.set_discharge_power(422)
                self.assertEqual(self.device.data["discharge_power_w"], 93)
                self.assertEqual(len(self.client.requests), 3)

    async def test_ack_without_matching_readback_times_out(self) -> None:
        self.client.apply_set = False
        with self.assertRaisesRegex(device_module.DjiPowerError, "did not report"):
            await self.device.set_discharge_power(422)
        self.assertEqual(self.device.data["discharge_power_w"], 93)
        self.assertEqual(len(self.client.requests), 12)

    async def test_missing_readback_cannot_confirm_a_setpoint(self):
        self.client.omit_after_set = True
        with self.assertRaisesRegex(device_module.DjiPowerError, "omitted"):
            await self.device.set_discharge_power(422)
        self.assertFalse(self.device.data["discharge_power_available"])
        self.assertIsNone(self.device.data["discharge_power_w"])

    async def test_eco_transport_failure_after_ack_invalidates_stale_values(self):
        send = self.client.write_gatt_char
        for error_type in (BleakError, EOFError):
            with self.subTest(error=error_type.__name__):
                self.client.value = SYNTHETIC_ECO_MODE
                await self.device._read_eco_mode()
                self.client.requests.clear()
                acknowledged = False

                async def fail_readback(
                    uuid, value, *, response, error_type=error_type
                ):
                    nonlocal acknowledged
                    request = duml.DumlPacket.decode(value)
                    if acknowledged and request.command_id == duml.GET_COMMAND:
                        raise error_type("readback failed")
                    await send(uuid, value, response=response)
                    if request.command_id == duml.SET_COMMAND:
                        acknowledged = True

                with (
                    patch.object(self.client, "write_gatt_char", fail_readback),
                    self.assertRaisesRegex(
                        device_module.DjiPowerError, "transport failed.*0x60"
                    ),
                ):
                    await self.device.set_charge_power(700)

                self.assertTrue(acknowledged)
                self.assertEqual(
                    int.from_bytes(self.client.value[26:30], "little"), 700
                )
                self.assert_eco_mode_unavailable()
                self.assertTrue(self.device.is_connected)
                self.assertFalse(self.device._operation_lock.locked())
                self.assertEqual(self.device._pending, {})

    async def test_adjustment_mode_readback_enables_and_disables_watt_control(self):
        # Start in Automatic; Manual should restore the saved 93 W setpoint.
        initial = bytearray(SYNTHETIC_ECO_MODE + b"extension")
        initial[17] = 1
        self.client.value = bytes(initial)
        await self.device._read_eco_mode()
        self.assertEqual(self.device.data["power_adjustment"], "Automatic")
        self.assertFalse(self.device.data["discharge_power_available"])
        self.assertFalse(self.device.data["charge_power_available"])

        for mode, encoded in (("Manual", 2), ("Automatic", 1)):
            with self.subTest(mode=mode):
                self.client.requests.clear()
                await self.device.set_power_adjustment(mode)
                self.assertEqual(
                    [command for command, _ in self.client.requests],
                    ECO_WRITE_COMMANDS,
                )
                self.assertEqual(self.client.requests[0][1], b"\x00\x18\x10")
                self.assertEqual(self.client.requests[-1][1], b"\x00\x18\x10")
                sent = duml.parse_keyed_values(self.client.requests[2][1])[0x18]
                self.assertEqual(sent[:17], initial[:17])
                self.assertEqual(sent[17], encoded)
                self.assertEqual(sent[18:], initial[18:])
                self.assertEqual(self.device.data["power_adjustment"], mode)
                self.assertEqual(
                    self.device.data["discharge_power_available"], mode == "Manual"
                )
                self.assertEqual(
                    self.device.data["discharge_power_w"],
                    93 if mode == "Manual" else None,
                )
                self.assertEqual(
                    self.device.data["charge_power_available"], mode == "Manual"
                )
                self.assertEqual(
                    self.device.data["charge_power_w"],
                    500 if mode == "Manual" else None,
                )

    async def test_automatic_rechecks_meter_in_fresh_config(self) -> None:
        await self.device._read_eco_mode()
        unlinked = bytearray(SYNTHETIC_ECO_MODE)
        unlinked[42:79] = bytes(37)
        self.client.value = bytes(unlinked)
        self.client.requests.clear()

        with self.assertRaisesRegex(device_module.DjiPowerError, "link a smart meter"):
            await self.device.set_power_adjustment("Automatic")

        self.assert_eco_reads_without_write()
        self.assertEqual(self.device.data["power_adjustment"], "Manual")
        await self.device.set_power_adjustment("Manual")
        self.assertEqual(self.client.value, unlinked)

    async def test_invalid_adjustment_config_or_option_never_sends_set(self) -> None:
        wrong_mode = bytearray(SYNTHETIC_ECO_MODE)
        wrong_mode[16] = 2
        for current, option in (
            (None, "Manual"),
            (SYNTHETIC_ECO_MODE[:42], "Manual"),
            (bytes(wrong_mode), "Manual"),
            (SYNTHETIC_ECO_MODE, "Off"),
        ):
            with self.subTest(option=option, length=len(current or b"")):
                self.client.value = current
                self.client.requests.clear()
                with self.assertRaises(device_module.DjiPowerError):
                    await self.device.set_power_adjustment(option)
                self.assert_eco_reads_without_write()

    async def test_adjustment_ack_failure_does_not_change_reported_mode(self) -> None:
        for ack in (None, bytes.fromhex("01000000")):
            with self.subTest(ack=ack):
                self.client.ack_value = ack
                self.client.requests.clear()
                with self.assertRaises(device_module.DjiPowerError):
                    await self.device.set_power_adjustment("Automatic")
                self.assertEqual(self.device.data["power_adjustment"], "Manual")
                self.assertTrue(self.device.data["discharge_power_available"])
                self.assertEqual(len(self.client.requests), 3)

    async def test_adjustment_ack_without_changed_readback_times_out(self) -> None:
        self.client.apply_set = False
        with self.assertRaisesRegex(device_module.DjiPowerError, "did not report"):
            await self.device.set_power_adjustment("Automatic")
        self.assertEqual(self.device.data["power_adjustment"], "Manual")
        self.assertTrue(self.device.data["discharge_power_available"])
        self.assertEqual(len(self.client.requests), 12)

    async def test_missing_adjustment_readback_clears_both_controls(self) -> None:
        self.client.omit_after_set = True
        with self.assertRaisesRegex(device_module.DjiPowerError, "omitted"):
            await self.device.set_power_adjustment("Automatic")
        self.assertIsNone(self.device.data["power_adjustment"])
        self.assertFalse(self.device.data["discharge_power_available"])
        self.assertFalse(self.device.data["charge_power_available"])


class DeviceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.device = device_module.DjiPowerDevice(
            FakeBleDevice(), "ab" * 16, name="Test station"
        )

    @staticmethod
    def _auth_response(payload: bytes) -> duml.DumlPacket:
        return duml.DumlPacket(
            0xAB, 0x02, 1, 0x80, duml.POWER_COMMAND_SET, duml.AUTH_COMMAND, payload
        )

    def _station(self, model="DJI Power 1000", **kwargs):
        device = device_module.DjiPowerDevice(
            FakeBleDevice(), "ab" * 16, name="Test station", model=model
        )
        client = StationClient(device, **kwargs)
        device._client = client
        device._write_characteristic = object()
        return device, client

    def _connecting_station(self, *args, **kwargs):
        device, client = self._station(*args, **kwargs)
        device._client = None
        device._write_characteristic = None
        client.services = FakeGattServices(FakeGattService(*DEFAULT_GATT_LAYOUT))
        client.start_notify = AsyncMock()
        client.disconnect = AsyncMock()
        device._establish = AsyncMock(return_value=client)
        device.refresh_config = AsyncMock()
        return device, client

    async def test_power_1000_auth_config_set_and_fragmented_pushes(self):
        device, client = self._station()
        with self.assertLogs(device_module.__name__, level="DEBUG") as logs:
            await device._authenticate()
        self.assertEqual([len(p.payload) for p in client.wire_requests], [16, 48])
        self.assertIn("stage=start_bind status=00 payload_length=16", logs.output[0])
        self.assertIn("flags=0x86", logs.output[0])
        self.assertIn("decoded_payload_length=5", logs.output[0])
        self.assertNotIn("11223344", "\n".join(logs.output))
        self.assertNotIn("ab" * 16, "\n".join(logs.output))

        await device.refresh_config()
        self.assertEqual(device.data["timezone_offset_min"], 60)
        await device._set(duml.build_ac_set_payload(True), (0x0D, 0x0E))
        self.assertEqual(
            [p.command_id for p in client.wire_requests],
            [
                duml.AUTH_COMMAND,
                duml.AUTH_COMMAND,
                duml.GET_COMMAND,
                duml.GET_COMMAND,
                duml.SET_COMMAND,
            ],
        )

        battery = (5000).to_bytes(2, "little") + b"\x00" * 7
        report = duml.build_keyed_header(1) + b"\x20\x30\x09\x00" + battery
        client.send(duml.REPORT_COMMAND, report)
        self.assertEqual(device.data["battery_percent"], 50)
        self.assertTrue(device._report_event.is_set())
        client.send(
            duml.TELEMETRY_COMMAND,
            duml.build_keyed_set_payload(
                [(0x15, (120).to_bytes(2, "little"))], timestamp_ms=1
            ),
        )
        self.assertEqual(device.data["timezone_offset_min"], 120)
        client.send(duml.HMS_COMMAND, b"\x00" * 4)
        self.assertEqual(device.data["hms_raw"], "00000000")

    async def test_plaintext_models_keep_plaintext_wire_authentication(self):
        for model in (
            "DJI Power 1000 V2", "DJI Power 1000 Mini", "DJI Power 2000",
            "DJI Power Auro 2000 Elite",
        ):
            with self.subTest(model=model):
                device, client = self._station(model, encrypted=False)
                await device._authenticate()
                self.assertEqual(
                    [len(p.payload) for p in client.wire_requests], [1, 38]
                )
                self.assertEqual(client.requests[0], (duml.AUTH_COMMAND, b"\x00"))

    async def test_encrypted_rejected_challenge_does_not_send_pair_key(self):
        device, client = self._station(challenge=b"\x01" + b"\x00" * 4)
        with (
            self.assertLogs(device_module.__name__, level="DEBUG") as logs,
            self.assertRaisesRegex(
                device_module.DjiPowerAuthenticationError, "invalid auth challenge"
            ),
        ):
            await device._authenticate()
        self.assertEqual(len(client.requests), 1)
        self.assertIn("status=01 payload_length=16", logs.output[0])

    async def test_encrypted_key_rejection_remains_an_authentication_error(self):
        device, client = self._station(result=b"\x02" + b"\x00" * 4)
        with self.assertRaisesRegex(
            device_module.DjiPowerAuthenticationError,
            r"station rejected authentication \(status=02\)",
        ):
            await device._authenticate()
        self.assertEqual(len(client.requests), 2)

    async def test_status_03_restarts_handshake_with_fresh_nonce_and_sequence(self):
        old_nonce, new_nonce = bytes.fromhex("11223344"), bytes.fromhex("55667788")
        for model in (
            "DJI Power 1000", "DJI Power 1000 V2", "DJI Power 1000 Mini",
            "DJI Power 2000", "DJI Power Auro 2000 Elite",
        ):
            with self.subTest(model=model):
                device, client = self._station(
                    model, encrypted=model == "DJI Power 1000",
                    auth_responses=[
                        b"\x00" + old_nonce, b"\x03" + bytes(4) + b"extension",
                        b"\x00" + new_nonce, bytes(5),
                    ],
                )
                send = client.send

                def send_with_stale_reply(
                    command, payload, *, sequence=0, flags=0, send=send, client=client,
                ):
                    if len(client.wire_requests) == 3:
                        send(
                            duml.AUTH_COMMAND, bytes(5),
                            sequence=client.wire_requests[1].sequence, flags=0x80,
                        )
                    send(command, payload, sequence=sequence, flags=flags)

                client.send = send_with_stale_reply
                with self.assertLogs(device_module.__name__, level="DEBUG") as logs:
                    await device._authenticate()

                self.assertEqual(
                    client.requests,
                    [
                        (duml.AUTH_COMMAND, b"\x00"),
                        (duml.AUTH_COMMAND, b"\x01" + old_nonce + b"ab" * 16 + b"\x00"),
                        (duml.AUTH_COMMAND, b"\x00"),
                        (duml.AUTH_COMMAND, b"\x01" + new_nonce + b"ab" * 16 + b"\x00"),
                    ],
                )
                self.assertEqual(len({p.sequence for p in client.wire_requests}), 4)
                self.assertIs(device._client, client)
                self.assertEqual(device._pending, {})
                output = "\n".join(logs.output)
                for secret in (old_nonce.hex(), new_nonce.hex(), "ab" * 16):
                    self.assertNotIn(secret, output)

    async def test_persistent_status_03_stops_after_one_fresh_handshake(self):
        for encrypted in (False, True):
            with self.subTest(encrypted=encrypted):
                device, client = self._connecting_station(
                    "DJI Power 1000" if encrypted else "DJI Power 2000",
                    encrypted=encrypted, result=b"\x03" + bytes(4),
                )
                with self.assertRaisesRegex(
                    device_module.DjiPowerAuthenticationError,
                    r"station rejected authentication \(status=03\)",
                ):
                    await device.connect()
                self.assertEqual(len(client.requests), 4)
                self.assertIsNone(device._client)
                self.assertEqual(device._pending, {})
                client.disconnect.assert_awaited_once()
                device._establish.assert_awaited_once()
                device.refresh_config.assert_not_awaited()

    async def test_other_or_incomplete_check_status_does_not_retry(self):
        for result in (
            b"", b"\x01" + bytes(4), b"\x02" + bytes(4), b"\xff" + bytes(4),
            *(b"\x03" + bytes(length) for length in range(4)),
        ):
            with self.subTest(result=result):
                device, client = self._station(
                    "DJI Power 2000", encrypted=False, result=result
                )
                status = result[:1].hex() or "missing"
                with self.assertRaisesRegex(
                    device_module.DjiPowerAuthenticationError,
                    rf"station rejected authentication \(status={status}\)",
                ):
                    await device._authenticate()
                self.assertEqual(len(client.requests), 2)

    async def test_retry_rejects_invalid_new_challenge_before_sending_key(self):
        for challenge in (b"", b"\x00" * 4, b"\x03" + bytes(4)):
            with self.subTest(challenge=challenge):
                device, client = self._station(
                    "DJI Power 2000", encrypted=False, auth_responses=[
                        b"\x00\x11\x22\x33\x44", b"\x03" + bytes(4), challenge,
                    ],
                )
                with self.assertRaisesRegex(
                    device_module.DjiPowerAuthenticationError, "invalid auth challenge"
                ):
                    await device._authenticate()
                self.assertEqual(len(client.requests), 3)
                self.assertEqual(client.requests[-1], (duml.AUTH_COMMAND, b"\x00"))

    async def test_undecodable_key_check_does_not_retry(self):
        self.device._request = AsyncMock(side_effect=[
            self._auth_response(b"\x00\x11\x22\x33\x44"),
            duml.DumlPacket(
                0xAB, 0x02, 2, 0x86, duml.POWER_COMMAND_SET, duml.AUTH_COMMAND,
                b"\x03" + bytes(15),
            ),
        ])
        with self.assertRaisesRegex(device_module.DjiPowerError, "cannot decode"):
            await self.device._authenticate()
        self.assertEqual(self.device._request.await_count, 2)

    async def test_short_successful_key_check_remains_accepted(self):
        device, client = self._station(result=b"\x00")
        await device._authenticate()
        self.assertEqual(len(client.requests), 2)

    async def test_interrupted_handshake_retry_cleans_up_connection(self):
        for request_number in (3, 4):
            for failure in ("cancel", "deadline", "disconnect"):
                with self.subTest(request_number=request_number, failure=failure):
                    device, client = self._connecting_station(auth_responses=[
                        b"\x00\x11\x22\x33\x44", b"\x03" + bytes(4),
                        b"\x00\x55\x66\x77\x88", bytes(5),
                    ])
                    started = asyncio.Event()
                    write = client.write_gatt_char
                    requests = []

                    async def interrupt(
                        uuid, value, *, response, requests=requests,
                        request_number=request_number, started=started,
                        failure=failure, device=device, client=client, write=write,
                    ):
                        requests.append(duml.DumlPacket.decode(value))
                        if len(requests) == request_number:
                            started.set()
                            if failure == "disconnect":
                                device._on_disconnect(client)
                                return
                            await asyncio.Event().wait()
                        await write(uuid, value, response=response)

                    client.write_gatt_char = interrupt
                    with patch.object(
                        device_module, "DEFAULT_CONNECT_TIMEOUT",
                        0.05 if failure == "deadline" else 1,
                    ):
                        task = asyncio.create_task(device.connect())
                        await asyncio.wait_for(started.wait(), 1)
                        if failure == "cancel":
                            task.cancel()
                        error = (
                            asyncio.CancelledError if failure == "cancel"
                            else device_module.DjiPowerError
                        )
                        with self.assertRaises(error):
                            await task

                    self.assertEqual(len(requests), request_number)
                    self.assertIsNone(device._client)
                    self.assertIsNone(device._write_characteristic)
                    self.assertEqual(device._pending, {})
                    self.assertIsNone(device._expansion_refresh_task)
                    device.refresh_config.assert_not_awaited()
                    device._establish.assert_awaited_once()
                    if failure != "disconnect":
                        client.disconnect.assert_awaited_once()

    async def test_undecodable_auth_is_not_interpreted_as_status(self):
        challenge = duml.encrypt_power_1000_payload(b"\x00\x11\x22\x33\x44")
        for model, flags, payload in (
            ("DJI Power 1000", 0x86, b"\x00"),
            ("DJI Power 1000", 0x86, b"\x00" * 16),
            ("DJI Power 1000", 0x8E, challenge),
            ("DJI Power 1000 Mini", 0x86, challenge),
        ):
            with self.subTest(model=model, flags=flags, length=len(payload)):
                device, _client = self._station(model)
                device._request = AsyncMock(
                    return_value=duml.DumlPacket(
                        0xAB,
                        0x02,
                        1,
                        flags,
                        duml.POWER_COMMAND_SET,
                        duml.AUTH_COMMAND,
                        payload,
                    )
                )
                with (
                    self.assertLogs(device_module.__name__, level="DEBUG") as logs,
                    self.assertRaisesRegex(
                        device_module.DjiPowerError, "cannot decode"
                    ),
                ):
                    await device._authenticate()
                device._request.assert_awaited_once()
                self.assertIn("status=encrypted", logs.output[0])

    async def test_unresolved_model_promotes_on_encrypted_start_bind(self):
        class PlainStartBindPower1000Client(StationClient):
            async def write_gatt_char(self, uuid, value, *, response):
                request = duml.DumlPacket.decode(value)
                if request.flags == 0x20:
                    self.wire_requests.append(request)
                    self.requests.append((request.command_id, request.payload))
                    self.send(
                        request.command_id, self.challenge,
                        sequence=request.sequence, flags=0x80,
                    )
                    return
                await super().write_gatt_char(uuid, value, response=response)

        device = device_module.DjiPowerDevice(
            FakeBleDevice(), "ab" * 16, name="Test station", model="DJI Power"
        )
        client = PlainStartBindPower1000Client(device, encrypted=True)
        device._client = client
        device._write_characteristic = object()

        await device._authenticate()

        self.assertEqual(device.model, "DJI Power 1000")
        self.assertTrue(device._encrypted_transport)
        self.assertEqual([p.flags for p in client.wire_requests], [0x20, 0x26])
        self.assertEqual([len(p.payload) for p in client.wire_requests], [1, 48])

    async def test_rejected_or_invalid_encrypted_start_bind_does_not_promote(
        self,
    ):
        for challenge in (b"\x01" + b"\x00" * 4, b"\x00\x11\x22", b"\x02"):
            with self.subTest(challenge=challenge):
                device, _client = self._station("DJI Power", encrypted=False)
                device._request = AsyncMock(
                    return_value=duml.DumlPacket(
                        0xAB, 0x02, 1, 0x86, duml.POWER_COMMAND_SET,
                        duml.AUTH_COMMAND,
                        duml.encrypt_power_1000_payload(challenge),
                    )
                )
                with self.assertRaisesRegex(
                    device_module.DjiPowerAuthenticationError, "invalid auth challenge"
                ):
                    await device._authenticate()
                self.assertEqual(device.model, "DJI Power")
                self.assertFalse(device._encrypted_transport)

        device, _client = self._station("DJI Power", encrypted=False)
        device._request = AsyncMock(
            return_value=duml.DumlPacket(
                0xAB, 0x02, 1, 0x86, duml.POWER_COMMAND_SET,
                duml.AUTH_COMMAND, b"\x00" * 16,
            )
        )
        with self.assertRaisesRegex(device_module.DjiPowerError, "cannot decode"):
            await device._authenticate()
        self.assertEqual(device.model, "DJI Power")
        self.assertFalse(device._encrypted_transport)

    async def test_resume_session_promotes_unresolved_model_only_on_valid_type_6_get(
        self,
    ):
        limits = b"".join(
            value.to_bytes(4, "little") for value in (100, 70, 80, 15, 0, 10)
        )
        valid_payload = bytes(4) + duml.build_keyed_set_payload(
            [(duml.CHARGE_LIMIT_KEY, limits)], timestamp_ms=1
        )
        device, _client = self._station("DJI Power", encrypted=False)
        device._request = AsyncMock(
            return_value=duml.DumlPacket(
                duml.POWER_DESTINATION, duml.APP_SOURCE, 1, 0x86,
                duml.POWER_COMMAND_SET, duml.GET_COMMAND,
                duml.encrypt_power_1000_payload(valid_payload),
            )
        )
        self.assertTrue(await device._resume_session())
        self.assertEqual(device.model, "DJI Power 1000")
        self.assertTrue(device._encrypted_transport)
        self.assertEqual(device.data["recharge_limit"], 80)

        short_limits = bytes(4) + duml.build_keyed_set_payload(
            [(duml.CHARGE_LIMIT_KEY, limits[:-1])], timestamp_ms=1
        )
        invalid_packets = (
            duml.DumlPacket(
                duml.POWER_DESTINATION, duml.APP_SOURCE, 1, 0x86,
                duml.POWER_COMMAND_SET, duml.GET_COMMAND,
                duml.encrypt_power_1000_payload(b"\x01" + valid_payload[1:]),
            ),
            duml.DumlPacket(
                duml.POWER_DESTINATION, duml.APP_SOURCE, 1, 0x86,
                duml.POWER_COMMAND_SET, duml.GET_COMMAND,
                duml.encrypt_power_1000_payload(short_limits),
            ),
            duml.DumlPacket(
                0x05, duml.APP_SOURCE, 1, 0x86,
                duml.POWER_COMMAND_SET, duml.GET_COMMAND,
                duml.encrypt_power_1000_payload(valid_payload),
            ),
            duml.DumlPacket(
                duml.POWER_DESTINATION, duml.APP_SOURCE, 1, 0x86,
                duml.POWER_COMMAND_SET, duml.GET_COMMAND,
                b"\x00" * 16,
            ),
        )
        for index, packet in enumerate(invalid_packets):
            with self.subTest(index=index):
                bad_device, _bad_client = self._station("DJI Power", encrypted=False)
                bad_device._request = AsyncMock(return_value=packet)
                self.assertFalse(await bad_device._resume_session())
                self.assertEqual(bad_device.model, "DJI Power")
                self.assertFalse(bad_device._encrypted_transport)

    async def test_malformed_encrypted_push_does_not_publish_state(self):
        device, _client = self._station()
        changes = []
        device.add_state_listener(changes.append)
        device._handle_packet(
            duml.DumlPacket(
                0xAB,
                0x02,
                1,
                6,
                duml.POWER_COMMAND_SET,
                duml.REPORT_COMMAND,
                b"\x00" * 16,
            )
        )
        self.assertEqual(changes, [])
        self.assertEqual(device.data, {})

    async def test_interrupted_connection_closes_established_client(self):
        for stage in ("subscribe", "authenticate"):
            for failure in ("cancel", "timeout"):
                with self.subTest(stage=stage, failure=failure):
                    started = asyncio.Event()

                    async def interrupt(*args, started=started, failure=failure):
                        started.set()
                        if failure == "timeout":
                            raise TimeoutError
                        await asyncio.Event().wait()

                    client = types.SimpleNamespace(
                        is_connected=True, start_notify=AsyncMock(),
                        services=FakeGattServices(FakeGattService(*DEFAULT_GATT_LAYOUT)),
                        disconnect=AsyncMock(),
                    )
                    self.device._establish = AsyncMock(return_value=client)
                    self.device._authenticate = AsyncMock()
                    if stage == "subscribe":
                        client.start_notify = interrupt
                    else:
                        self.device._authenticate = interrupt
                    task = asyncio.create_task(self.device.connect())
                    await started.wait()
                    if failure == "cancel":
                        task.cancel()
                    error = (
                        asyncio.CancelledError if failure == "cancel"
                        else device_module.DjiPowerError
                    )
                    with self.assertRaises(error):
                        await task
                    client.disconnect.assert_awaited_once()
                    self.assertIsNone(self.device._client)
                    self.assertIsNone(self.device._write_characteristic)

    async def test_cache_retry_closes_failed_clients(self):
        for retry_fails in (False, True):
            with self.subTest(retry_fails=retry_fails):
                first = types.SimpleNamespace(
                    is_connected=True,
                    services=FakeGattServices(FakeGattService(*DEFAULT_GATT_LAYOUT)),
                    start_notify=AsyncMock(side_effect=BleakError("bad cache")),
                    clear_cache=AsyncMock(), disconnect=AsyncMock(),
                )

                async def subscribe(*args, retry_fails=retry_fails):
                    if retry_fails:
                        raise BleakError("retry failed")
                    self.device._report_event.set()

                second = types.SimpleNamespace(
                    is_connected=True, start_notify=subscribe, disconnect=AsyncMock(),
                    services=FakeGattServices(FakeGattService(*ALTERNATE_GATT_LAYOUT)),
                )
                self.device._establish = AsyncMock(side_effect=[first, second])
                self.device._authenticate = AsyncMock()
                self.device.refresh_config = AsyncMock()
                if retry_fails:
                    with self.assertRaisesRegex(BleakError, "retry failed"):
                        await self.device.connect()
                    self.assertIsNone(self.device._client)
                    self.assertIsNone(self.device._write_characteristic)
                    self.device._authenticate.assert_not_awaited()
                else:
                    await self.device.connect()
                    self.assertIs(self.device._client, second)
                    self.assertIs(
                        self.device._write_characteristic,
                        second.services.get_service(ALTERNATE_GATT_LAYOUT[0])
                        .get_characteristic(ALTERNATE_GATT_LAYOUT[2]),
                    )
                    second.disconnect.assert_not_awaited()
                    self.device._authenticate.assert_awaited_once()
                    await self.device.disconnect()
                first.clear_cache.assert_awaited_once()
                first.disconnect.assert_awaited_once()
                second.disconnect.assert_awaited_once()

    async def test_request_timeout_includes_stalled_gatt_write(self):
        async def stalled_write(*args, **kwargs):
            await asyncio.Event().wait()

        self.device._client = types.SimpleNamespace(
            is_connected=True, write_gatt_char=stalled_write
        )
        self.device._write_characteristic = object()
        with self.assertRaisesRegex(device_module.DjiPowerError, "timeout waiting"):
            await asyncio.wait_for(
                self.device._request(duml.AUTH_COMMAND, b"\x00", timeout=0.01), 1
            )
        self.assertEqual(self.device._pending, {})

    async def test_authentication_logs_both_stages_and_sends_existing_credential(
        self,
    ) -> None:
        nonce = b"\x12\x34\x56\x78"
        self.device._request = AsyncMock(
            side_effect=[
                self._auth_response(b"\x00" + nonce),
                self._auth_response(b"\x00" * 5),
            ]
        )

        with self.assertLogs(device_module.__name__, level="DEBUG") as logs:
            await self.device._authenticate()

        self.assertEqual(
            self.device._request.await_args_list,
            [
                call(duml.AUTH_COMMAND, b"\x00"),
                call(duml.AUTH_COMMAND, b"\x01" + nonce + b"ab" * 16 + b"\x00"),
            ],
        )
        self.assertEqual(len(logs.output), 2)
        self.assertIn("stage=start_bind status=00 payload_length=5", logs.output[0])
        self.assertIn("source=0xab destination=0x02 flags=0x80", logs.output[0])
        self.assertIn("stage=check_secret_key status=00", logs.output[1])
        self.assertNotIn(nonce.hex(), "\n".join(logs.output))
        self.assertNotIn("ab" * 16, "\n".join(logs.output))

    async def test_failed_challenges_log_metadata_without_sending_pair_key(
        self,
    ) -> None:
        for payload in (b"", b"\x00", b"\x00" * 4, b"\x01" + b"\x00" * 4, b"\xff"):
            with self.subTest(payload=payload):
                self.device._request = AsyncMock(
                    return_value=self._auth_response(payload)
                )
                with (
                    self.assertLogs(device_module.__name__, level="DEBUG") as logs,
                    self.assertRaisesRegex(
                        device_module.DjiPowerAuthenticationError,
                        "invalid auth challenge",
                    ),
                ):
                    await self.device._authenticate()

                self.device._request.assert_awaited_once_with(
                    duml.AUTH_COMMAND, b"\x00"
                )
                self.assertEqual(len(logs.output), 1)
                self.assertIn(
                    f"status={payload[:1].hex() or 'missing'}", logs.output[0]
                )
                self.assertIn(f"payload_length={len(payload)}", logs.output[0])

    async def test_auth_failure_log_omits_unknown_payload_and_device_identifiers(
        self,
    ) -> None:
        self.device.serial_number = "TEST-SERIAL"
        private_data = b"ab" * 16 + b"-private-response"
        self.device._request = AsyncMock(
            return_value=self._auth_response(b"\xff" + private_data)
        )

        with (
            self.assertLogs(device_module.__name__, level="DEBUG") as logs,
            self.assertRaises(device_module.DjiPowerAuthenticationError),
        ):
            await self.device._authenticate()

        output = "\n".join(logs.output)
        for value in (
            "ab" * 16,
            private_data.decode(),
            private_data.hex(),
            FakeBleDevice.address,
            "Test station",
            self.device.serial_number,
        ):
            self.assertNotIn(value, output)

    async def test_key_check_failure_is_logged_and_still_rejected(self) -> None:
        self.device._request = AsyncMock(
            side_effect=[
                self._auth_response(b"\x00\x12\x34\x56\x78"),
                self._auth_response(b"\x02" + b"\x00" * 4),
            ]
        )

        with (
            self.assertLogs(device_module.__name__, level="DEBUG") as logs,
            self.assertRaises(device_module.DjiPowerAuthenticationError),
        ):
            await self.device._authenticate()

        self.assertEqual(self.device._request.await_count, 2)
        self.assertIn("stage=check_secret_key status=02", logs.output[1])

    async def test_requests_are_matched_by_sequence(self) -> None:
        self.device._client = RespondingClient(self.device)
        self.device._write_characteristic = object()

        response = await self.device._request(duml.AUTH_COMMAND, b"\x00")

        self.assertEqual(response.payload, b"right")
        self.assertEqual(self.device._pending, {})

    async def test_initial_refresh_reads_basic_settings_without_config_pushes(self):
        for model, encrypted in (
            ("DJI Power 1000", True),
            ("DJI Power 1000 V2", False),
            ("DJI Power 1000 Mini", False),
            ("DJI Power 2000", False),
            ("DJI Power Auro 2000 Elite", False),
        ):
            with self.subTest(model=model):
                device, client = self._station(model, encrypted=encrypted)
                client.config_values = duml.parse_keyed_values(CAPTURED_KEYED_CONFIG)
                client.config_values[0x01] = expansion_battery()

                await device.refresh_config()

                requests = [
                    (duml.GET_COMMAND, bytes.fromhex("00 01 10")),
                    (duml.GET_COMMAND, INITIAL_CONFIG_GET),
                ]
                if model == "DJI Power 1000 Mini":
                    requests.pop(0)
                self.assertEqual(client.requests, requests)
                self.assertEqual(device.data["firmware"], "01.00.1100")
                self.assertEqual(device.data["firmware_secondary"], "03.03.0000")
                self.assertEqual(device.data["battery_cycle_count"], 0)
                self.assertIsNone(device.data["maintenance_charging"])
                self.assertTrue(device.data["cloud_connected"])
                self.assertEqual(device.data["recharge_limit"], 100)
                self.assertEqual(device.data["discharge_limit"], 0)
                self.assertEqual(device.data["energy_reserve"], 80)
                self.assertEqual(device.data["display_timeout_s"], 0)
                self.assertEqual(device.data["timezone_offset_min"], -420)
                self.assertFalse(device.data["ac_enabled"])
                if model == "DJI Power 1000 Mini":
                    self.assertNotIn("expansion_batteries", device.data)
                else:
                    self.assertEqual(len(device.data["expansion_batteries"]), 1)
                self.assertNotIn("key_04", device.data)
                self.assertNotIn("key_07", device.data)
                self.assertFalse(device._report_event.is_set())

    async def test_report_push_merges_state_and_notifies_listener(self) -> None:
        updates = []
        self.device.add_state_listener(updates.append)
        battery = bytes.fromhex("c819990b02c8190000bc0c00")
        payload = (
            duml.build_keyed_header(1)
            + (0x3020).to_bytes(2, "little")
            + len(battery).to_bytes(2, "little")
            + battery
            + (0x3030).to_bytes(2, "little")
            + (4).to_bytes(2, "little")
            + bytes.fromhex("00007c01")
        )
        packet = duml.DumlPacket(
            0xAB, 0x02, 1, 0, duml.POWER_COMMAND_SET, duml.REPORT_COMMAND, payload
        )

        self.device._handle_packet(packet)

        self.assertEqual(self.device.data["battery_percent"], 66)
        self.assertFalse(self.device.data["charging"])
        self.assertEqual(len(updates), 1)

    async def test_grid_output_clears_when_the_station_omits_the_idle_port(
        self,
    ) -> None:
        def push(total: int, *groups: bytes) -> None:
            power = total.to_bytes(2, "little") + bytes(2)
            payload = record(0x3030, power + record(0x3031, b"".join(groups)))
            self.device._handle_packet(
                duml.DumlPacket(
                    0xAB, 0x02, 1, 0, duml.POWER_COMMAND_SET,
                    duml.REPORT_COMMAND, payload,
                )
            )

        sockets = group(2, interface(1, 2, 19, 0))
        push(156, group(1, interface(1, 1, 137, 0)), sockets)
        self.assertEqual(self.device.data["grid_output_w"], 137)

        push(19, sockets)
        self.assertEqual(self.device.data["grid_output_w"], 0)
        # The per-port value keeps its last reading, so the sensor avoids it.
        self.assertEqual(self.device.data["power_1_output_w"], 137)

    async def test_temperature_updates_clear_stale_values_and_preserve_partial_state(
        self,
    ) -> None:
        updates = []
        self.device.add_state_listener(updates.append)
        battery = bytes.fromhex("c819990b02c8190000ce0901")

        def push(payload: bytes) -> None:
            self.device._handle_packet(
                duml.DumlPacket(
                    0xAB, 0x02, 1, 0, duml.POWER_COMMAND_SET,
                    duml.REPORT_COMMAND, payload,
                )
            )

        for invalid in (
            battery[:-1] + b"\x00",
            battery[:-1] + b"\xff",
            *(battery[:length] for length in (0, 8, 9, 10, 11)),
        ):
            with self.subTest(battery=invalid.hex()):
                push(record(0x3020, battery))
                self.assertEqual(updates[-1]["temperature"], 25.1)

                push(record(0x3030, bytes.fromhex("01000200")))
                self.assertEqual(self.device.data["temperature"], 25.1)

                push(record(0x3020, invalid))
                self.assertIsNone(self.device.data["temperature"])
                self.assertIsNone(updates[-1]["temperature"])
                self.assertEqual(updates[-1]["battery_percent"], 66)
                self.assertEqual(updates[-1]["runtime_min"], 2969)
                self.assertFalse(updates[-1]["charging"])

    async def test_report_transitions_keep_battery_state_across_partial_pushes(
        self,
    ) -> None:
        updates = []
        self.device.add_state_listener(updates.append)
        cases = (
            (None, None, 516, None, None, None),
            (1, 120, None, 1, 120, True),
            (2, 5940, 516, 2, 5940, False),
            (None, None, 0, 2, 5940, False),
            (0, 0, None, 0, 0, False),
            (1, 15, None, 1, 15, False),
            (None, None, 1, 1, 15, True),
            (None, None, 0, 1, 15, False),
            (255, 12, None, 255, 12, None),
            (None, None, 600, 255, 12, None),
        )
        for sequence, case in enumerate(cases, start=1):
            time_type, duration, input_w, expected_type, expected_time, charging = case
            with self.subTest(sequence=sequence, time_type=time_type):
                payload = duml.build_keyed_header(sequence)
                if time_type is not None:
                    battery = bytearray.fromhex("c819000000c8190000")
                    battery[2:4] = duration.to_bytes(2, "little")
                    battery[4] = time_type
                    payload += record(0x3020, battery)
                if input_w is not None:
                    power = (500).to_bytes(2, "little") + input_w.to_bytes(2, "little")
                    payload += record(0x3030, power)
                wire = duml.DumlPacket(
                    0xAB,
                    0x02,
                    sequence,
                    0,
                    duml.POWER_COMMAND_SET,
                    duml.REPORT_COMMAND,
                    payload,
                ).encode()

                for offset in range(0, len(wire), 7):
                    self.device._on_notify(None, bytearray(wire[offset : offset + 7]))

                self.assertEqual(len(updates), sequence)
                self.assertEqual(updates[-1].get("battery_time_type"), expected_type)
                self.assertEqual(updates[-1].get("runtime_min"), expected_time)
                self.assertIs(updates[-1].get("charging"), charging)
                self.assertIn("charging", updates[-1])

        self.assertEqual(updates[1]["runtime_min"], 120)
        self.assertTrue(updates[1]["charging"])

    async def test_charging_requires_time_type_one_and_positive_input(self) -> None:
        for time_type in (0, 1, 2, 3, 255):
            for input_w in (None, 0, 1, 516):
                for output_w in (0, 500):
                    with self.subTest(
                        time_type=time_type, input_w=input_w, output_w=output_w
                    ):
                        device = device_module.DjiPowerDevice(
                            FakeBleDevice(), "ab" * 16, name="Test station"
                        )
                        battery = bytearray.fromhex("c819780001c819c801ce090102")
                        battery[4] = time_type
                        payload = record(0x3020, battery)
                        if input_w is not None:
                            power = output_w.to_bytes(2, "little") + input_w.to_bytes(
                                2, "little"
                            )
                            payload += record(0x3030, power)

                        device._handle_packet(
                            duml.DumlPacket(
                                0xAB, 0x02, 1, 0, duml.POWER_COMMAND_SET,
                                duml.REPORT_COMMAND, payload,
                            )
                        )

                        expected = None
                        if time_type in (0, 2):
                            expected = False
                        elif time_type == 1 and input_w is not None:
                            expected = input_w > 0
                        self.assertIs(device.data["charging"], expected)
                        self.assertEqual(device.data["battery_time_type"], time_type)
                        self.assertEqual(device.data["runtime_min"], 120)
                        self.assertEqual(device.data["primary_runtime_min"], 456)
                        self.assertEqual(device.data["primary_io_status"], 2)
                        self.assertEqual(
                            device.data["primary_battery_status"], "discharging"
                        )

    async def test_charging_partial_push_order_and_duplicate_notifications(
        self,
    ) -> None:
        for battery_first in (False, True):
            for input_w in (0, 1):
                with self.subTest(battery_first=battery_first, input_w=input_w):
                    device = device_module.DjiPowerDevice(
                        FakeBleDevice(), "ab" * 16, name="Test station"
                    )
                    updates = []
                    device.add_state_listener(updates.append)
                    battery = record(
                        0x3020, bytes.fromhex("c819780001c819c801ce090102")
                    )
                    power = record(
                        0x3030, (500).to_bytes(2, "little")
                        + input_w.to_bytes(2, "little"),
                    )
                    payloads = (battery, power) if battery_first else (power, battery)

                    def push(command: int, payload: bytes, device=device) -> None:
                        device._handle_packet(
                            duml.DumlPacket(
                                0xAB, 0x02, 1, 0, duml.POWER_COMMAND_SET,
                                command, payload,
                            )
                        )

                    push(duml.REPORT_COMMAND, payloads[0])
                    self.assertIsNone(updates[-1]["charging"])
                    push(duml.REPORT_COMMAND, payloads[1])
                    self.assertIs(updates[-1]["charging"], input_w > 0)
                    self.assertEqual(len(updates), 2)

                    push(duml.REPORT_COMMAND, battery + power)
                    self.assertEqual(len(updates), 2)

                    push(
                        duml.TELEMETRY_COMMAND,
                        duml.build_keyed_set_payload(
                            [(0x15, b"\x3c\x00")], timestamp_ms=1
                        ),
                    )
                    self.assertEqual(len(updates), 3)
                    self.assertIs(updates[-1]["charging"], input_w > 0)
                    push(duml.HMS_COMMAND, b"\x00" * 4)
                    self.assertEqual(len(updates), 4)
                    self.assertIs(updates[-1]["charging"], input_w > 0)
                    self.assertEqual(updates[-1]["runtime_min"], 120)
                    self.assertEqual(updates[-1]["primary_runtime_min"], 456)
                    self.assertEqual(
                        updates[-1]["primary_battery_status"], "discharging"
                    )
                    self.assertIsNone(updates[0]["charging"])

    async def test_fragmented_primary_status_updates_preserve_unrelated_pushes(
        self,
    ) -> None:
        updates = []
        self.device.add_state_listener(updates.append)
        recharging = bytes.fromhex("c819341702c819c801ce090101")
        discharging = bytes.fromhex("c819780001c819c801ce090102")
        cases = (
            (duml.REPORT_COMMAND, record(0x3020, recharging), 1, "recharging", False),
            (
                duml.REPORT_COMMAND, record(0x3030, bytes.fromhex("f4010402")),
                1, "recharging", False,
            ),
            (
                duml.TELEMETRY_COMMAND,
                duml.build_keyed_set_payload([(0x15, b"\x3c\x00")], timestamp_ms=1),
                1, "recharging", False,
            ),
            (duml.REPORT_COMMAND, record(0x3020, discharging), 2, "discharging", True),
            (
                duml.REPORT_COMMAND, record(0x3030, bytes.fromhex("0000f401")),
                2, "discharging", True,
            ),
        )
        for sequence, case in enumerate(cases, start=1):
            command, payload, io_status, status, charging = case
            with self.subTest(sequence=sequence):
                wire = duml.DumlPacket(
                    0xAB, 0x02, sequence, 0, duml.POWER_COMMAND_SET, command, payload
                ).encode()

                for offset in range(0, len(wire), 7):
                    self.device._on_notify(None, bytearray(wire[offset : offset + 7]))

                self.assertEqual(len(updates), sequence)
                self.assertEqual(updates[-1]["primary_io_status"], io_status)
                self.assertEqual(updates[-1]["primary_battery_status"], status)
                self.assertIs(updates[-1]["charging"], charging)
                self.assertEqual(updates[-1]["primary_runtime_min"], 456)

        self.assertEqual(self.device.data["timezone_offset_min"], 60)
        self.assertEqual(updates[0]["runtime_min"], 5940)
        self.assertEqual(updates[0]["primary_battery_status"], "recharging")
        self.assertEqual(updates[-1]["runtime_min"], 120)

    async def test_primary_status_unknown_or_missing_clears_stale_state(self) -> None:
        updates = []
        self.device.add_state_listener(updates.append)
        battery = bytes.fromhex("c819341702c819c801ce090101")

        def push(value: bytes) -> None:
            self.device._handle_packet(
                duml.DumlPacket(
                    0xAB, 0x02, 1, 0, duml.POWER_COMMAND_SET,
                    duml.REPORT_COMMAND, record(0x3020, value),
                )
            )

        invalid_records = (
            *((battery[:-1] + bytes((status,)), status) for status in (0, 3, 255)),
            *((battery[:length], None) for length in range(13)),
        )
        for invalid, expected_raw in invalid_records:
            with self.subTest(battery=invalid.hex()):
                push(battery)
                self.assertEqual(updates[-1]["primary_battery_status"], "recharging")

                push(invalid)

                self.assertEqual(self.device.data["primary_io_status"], expected_raw)
                self.assertEqual(updates[-1]["primary_io_status"], expected_raw)
                self.assertIsNone(self.device.data["primary_battery_status"])
                self.assertIsNone(updates[-1]["primary_battery_status"])
                self.assertEqual(updates[-1]["battery_percent"], 66)
                self.assertEqual(updates[-1]["primary_battery_percent"], 66)
                self.assertEqual(updates[-1]["runtime_min"], 5940)
                self.assertEqual(updates[-1]["primary_runtime_min"], 456)
                self.assertFalse(updates[-1]["charging"])


class BaseInfoPushTests(unittest.IsolatedAsyncioTestCase):
    """Station base-info pushes carry the battery maintenance state."""

    def setUp(self) -> None:
        self.device = device_module.DjiPowerDevice(
            FakeBleDevice(), "ab" * 16, name="Test station", model="DJI Power 2000"
        )
        self.published: list[dict] = []
        self.device.add_state_listener(self.published.append)

    def push(self, *records: tuple[int, bytes]) -> None:
        self.device._handle_packet(
            duml.DumlPacket(
                0xAB, 2, 1, 0, duml.POWER_COMMAND_SET, duml.TELEMETRY_COMMAND,
                duml.build_keyed_set_payload(list(records), timestamp_ms=1),
            )
        )

    async def test_charge_type_pushes_update_and_unrelated_pushes_preserve(self):
        base = bytearray(CAPTURED_V2_BASE_INFO)
        base[52] = 2
        self.push((0x00, bytes(base)))
        self.assertIs(self.device.data["maintenance_charging"], True)
        self.assertEqual(self.device.data["battery_cycle_count"], 19)
        self.assertIs(self.published[-1]["maintenance_charging"], True)

        self.push((0x15, b"\x3c\x00"))
        self.assertIs(self.device.data["maintenance_charging"], True)

        base[52], base[44] = 1, 20
        self.push((0x00, bytes(base)))
        self.assertIs(self.device.data["maintenance_charging"], False)
        self.assertEqual(self.device.data["battery_cycle_count"], 20)
        self.assertIs(self.published[-1]["maintenance_charging"], False)


class ExpansionBatteryTests(unittest.IsolatedAsyncioTestCase):
    """Synthetic pack traffic and background-task lifecycle, without hardware."""

    def setUp(self) -> None:
        self.device = device_module.DjiPowerDevice(
            FakeBleDevice(), "ab" * 16, name="Test station", model="DJI Power 2000"
        )
        self.client = types.SimpleNamespace(
            is_connected=True,
            stop_notify=AsyncMock(),
            disconnect=AsyncMock(),
        )
        self.device._client = self.client
        self.device._write_characteristic = object()
        self.payload = duml.build_keyed_set_payload(
            [(0x01, expansion_battery(temperature=2512))], timestamp_ms=1
        )
        self.device.data = {
            "battery_percent": 80,
            "expansion_batteries": [{"serial_number": "PREVIOUS-PACK"}],
        }

    async def asyncTearDown(self) -> None:
        await self.device.disconnect()

    def push(self, payload: bytes) -> None:
        self.device._handle_packet(
            duml.DumlPacket(
                0xAB, 2, 1, 0, duml.POWER_COMMAND_SET,
                duml.TELEMETRY_COMMAND, payload,
            )
        )

    async def test_keyed_get_decodes_packs_through_each_model_transport(self):
        for model in sorted(device_module.EXPANSION_MODELS):
            with self.subTest(model=model):
                device = device_module.DjiPowerDevice(
                    FakeBleDevice(), "ab" * 16, name="Test station", model=model
                )
                requests = []

                async def write(
                    _uuid, value, *, response,
                    device=device, model=model, requests=requests,
                ):
                    self.assertTrue(response)
                    packet = duml.DumlPacket.decode(value)
                    requests.append(packet)
                    self.assertEqual(device._decode_payload(packet), b"\x00\x01\x10")
                    payload = self.payload
                    flags = 0x80
                    if model == "DJI Power 1000":
                        payload = duml.encrypt_power_1000_payload(payload)
                        flags |= 6
                    reply = duml.DumlPacket(
                        0xAB, 2, packet.sequence, flags, duml.POWER_COMMAND_SET,
                        duml.GET_COMMAND, payload,
                    ).encode()
                    for offset in range(0, len(reply), 7):
                        device._on_notify(None, bytearray(reply[offset : offset + 7]))

                device._client = types.SimpleNamespace(
                    is_connected=True, write_gatt_char=write
                )
                device._write_characteristic = object()
                await device._read_expansion_batteries()

                self.assertEqual(requests[0].command_id, duml.GET_COMMAND)
                self.assertEqual(
                    requests[0].flags, 0x26 if model == "DJI Power 1000" else 0x20
                )
                self.assertEqual(
                    device.data["expansion_batteries"][0]["battery_percent"], 62.5
                )
                self.assertEqual(
                    device.data["expansion_batteries"][0]["temperature"], 25.12
                )
                self.assertEqual(device._pending, {})

    async def test_push_preserves_missing_list_and_clears_explicit_empty(self):
        self.push(self.payload)
        packs = self.device.data["expansion_batteries"]
        self.push(duml.build_keyed_set_payload([(0x15, b"\x3c\x00")], timestamp_ms=1))
        self.assertEqual(self.device.data["expansion_batteries"], packs)
        self.push(duml.build_keyed_set_payload([(0x01, b"")], timestamp_ms=1))
        self.assertEqual(self.device.data["expansion_batteries"], [])
        self.assertEqual(self.device.data["battery_percent"], 80)

    async def test_malformed_keyed_push_invalidates_pack_state(self):
        self.push(self.payload[:-1])
        self.assertIsNone(self.device.data["expansion_batteries"])
        self.assertEqual(self.device.data["battery_percent"], 80)

    async def test_targeted_get_omission_invalidates_previous_pack_state(self):
        with patch.object(self.device, "_read_config", AsyncMock(return_value={})):
            await self.device._read_expansion_batteries()
        self.assertIsNone(self.device.data["expansion_batteries"])
        self.assertEqual(self.device.data["battery_percent"], 80)

    async def test_optional_read_failure_invalidates_only_pack_state(self):
        for error in (
            device_module.DjiPowerError("timeout"), BleakError("read failed")
        ):
            with self.subTest(error=type(error).__name__):
                self.device.data["expansion_batteries"] = [{}]
                with patch.object(
                    self.device, "_read_config", AsyncMock(side_effect=error)
                ):
                    await self.device._read_expansion_batteries()
                self.assertIsNone(self.device.data["expansion_batteries"])
                self.assertEqual(self.device.data["battery_percent"], 80)

    async def test_disconnect_during_read_never_publishes_a_successful_update(self):
        updates = []
        self.device.add_state_listener(updates.append)

        async def read(_key):
            self.device._on_disconnect(self.client)
            raise device_module.DjiPowerDisconnectedError("disconnected")

        with (
            patch.object(self.device, "_read_config", read),
            self.assertRaises(device_module.DjiPowerDisconnectedError),
        ):
            await self.device._read_expansion_batteries()
        self.assertEqual(updates, [])

    async def test_stalled_gatt_write_times_out_and_releases_request(self):
        async def stalled_write(*_args, **_kwargs):
            await asyncio.Event().wait()

        self.client.write_gatt_char = stalled_write
        with patch.object(device_module, "DEFAULT_REQUEST_TIMEOUT", 0.01):
            await asyncio.wait_for(self.device._read_expansion_batteries(), timeout=1)
        self.assertIsNone(self.device.data["expansion_batteries"])
        self.assertEqual(self.device.data["battery_percent"], 80)
        self.assertEqual(self.device._pending, {})

    async def test_connect_starts_one_worker_and_disconnect_cancels_it(self):
        self.device._client = None

        async def initialize():
            self.device._client = self.client
            self.device._write_characteristic = object()

        with patch.object(self.device, "_connect_and_initialize", initialize):
            await self.device.connect()
            task = self.device._expansion_refresh_task
            self.assertIsNotNone(task)
            await self.device.connect()
            self.assertIs(self.device._expansion_refresh_task, task)
            await self.device.disconnect()
        self.assertTrue(task.cancelled())
        self.assertIsNone(self.device._expansion_refresh_task)
        self.client.disconnect.assert_awaited_once()

    async def test_unsupported_model_does_not_start_worker(self):
        self.device.model = "DJI Power"
        self.device._start_expansion_refresh()
        self.assertIsNone(self.device._expansion_refresh_task)

    async def test_connect_runs_optional_discovery_after_initialization(self):
        self.device._client = None
        events = []
        completed = asyncio.Event()

        async def initialize():
            events.append("initialize")
            self.device._client = self.client
            self.device._write_characteristic = object()

        async def discover():
            self.assertTrue(self.device._operation_lock.locked())
            events.append("discover")

        async def accessories():
            events.append("accessories")
            self.client.is_connected = False
            completed.set()

        with (
            patch.object(self.device, "_connect_and_initialize", initialize),
            patch.object(self.device, "_discover_capabilities", discover),
            patch.object(self.device, "_refresh_accessory_config", accessories),
        ):
            await self.device.connect()
            await asyncio.wait_for(completed.wait(), timeout=1)
            await self.device.disconnect()
        self.assertEqual(events, ["initialize", "discover", "accessories"])

    async def test_usb_model_worker_refreshes_switches_without_pack_reads(self):
        self.device.model = "DJI Power 1000 Mini"

        async def accessories():
            self.assertTrue(self.device._operation_lock.locked())
            if accessory.await_count == 2:
                self.client.is_connected = False

        with (
            patch.object(device_module.asyncio, "sleep", AsyncMock()) as sleep,
            patch.object(self.device, "_discover_capabilities", AsyncMock()),
            patch.object(
                self.device, "_refresh_accessory_config",
                AsyncMock(side_effect=accessories),
            ) as accessory,
            patch.object(
                self.device, "_read_expansion_batteries", AsyncMock()
            ) as packs,
        ):
            await self.device._refresh_expansion_loop()
        sleep.assert_awaited_once_with(30.0)
        self.assertEqual(accessory.await_count, 2)
        packs.assert_not_awaited()

    async def test_worker_refreshes_even_empty_snapshot_under_operation_lock(self):
        self.device.data["expansion_batteries"] = []

        async def read():
            self.assertTrue(self.device._operation_lock.locked())
            self.client.is_connected = False

        with (
            patch.object(device_module.asyncio, "sleep", AsyncMock()) as sleep,
            patch.object(self.device, "_discover_capabilities", AsyncMock()),
            patch.object(self.device, "_refresh_accessory_config", AsyncMock()),
            patch.object(
                self.device, "_read_expansion_batteries", AsyncMock(side_effect=read)
            ) as refresh,
        ):
            await self.device._refresh_expansion_loop()
        sleep.assert_awaited_once_with(30.0)
        refresh.assert_awaited_once()

    async def test_disconnect_cancels_worker_and_pending_request(self):
        for unexpected in (False, True):
            with self.subTest(unexpected=unexpected):
                self.device._client = self.client
                self.device._write_characteristic = object()
                started = asyncio.Event()

                async def write(*_args, started=started, **_kwargs):
                    started.set()

                self.client.write_gatt_char = write
                with patch.object(device_module, "EXPANSION_REFRESH_INTERVAL", 0):
                    self.device._start_expansion_refresh()
                    task = self.device._expansion_refresh_task
                    await asyncio.wait_for(started.wait(), timeout=1)
                    self.assertEqual(len(self.device._pending), 1)
                    if unexpected:
                        self.device._on_disconnect(self.client)
                    await self.device.disconnect()
                self.assertTrue(task.cancelled())
                self.assertEqual(self.device._pending, {})
                self.assertIsNone(self.device._expansion_refresh_task)


if __name__ == "__main__":
    unittest.main()
