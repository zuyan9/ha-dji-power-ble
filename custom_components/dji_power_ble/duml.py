"""DJI Power BLE protocol codec.

This module intentionally has no Home Assistant or Bleak dependencies.  It is the
testable protocol boundary used by both the integration and the research tools.
"""

from __future__ import annotations

import contextlib
import dataclasses
import re
import struct
import time
from collections.abc import Iterable
from decimal import Decimal, InvalidOperation

SERVICE_UUID = "0000a002-0000-1000-8000-00805f9b34fb"
WRITE_UUID = "0000c304-0000-1000-8000-00805f9b34fb"
NOTIFY_UUID = "0000c305-0000-1000-8000-00805f9b34fb"

# Service, notify, write; prefer the original layout when both are available.
GATT_LAYOUTS = (
    (SERVICE_UUID, NOTIFY_UUID, WRITE_UUID),
    (
        "0000fff0-0000-1000-8000-00805f9b34fb",
        "0000fff4-0000-1000-8000-00805f9b34fb",
        "0000fff5-0000-1000-8000-00805f9b34fb",
    ),
)

APP_SOURCE = 0x02
POWER_DESTINATION = 0xAB
POWER_COMMAND_SET = 0x5A

DUML_ENCRYPTION_MASK = 0x0F
POWER_1000_ENCRYPTION_TYPE = 0x06

# Fixed original Power 1000 transport parameters, independent of the pair key.
_POWER_1000_TRANSPORT_KEY = bytes.fromhex(
    "c2ffbc72909d78a160082c3c256e28365899c3d374fc3e6078ea7fbf533fdf29"
)
_POWER_1000_TRANSPORT_IV = bytes.fromhex("bf85b37e2b370a4ab754768d04e6e3d6")

REPORT_COMMAND = 0x61
GET_COMMAND = 0x60
TELEMETRY_COMMAND = 0x62
SET_COMMAND = 0x63
HMS_COMMAND = 0x66
AUTH_COMMAND = 0x6A

START_BIND = 0x00
CHECK_SECRET_KEY = 0x01

EXPANSION_BATTERIES_KEY = 0x01
ACCESSORIES_KEY = 0x04
CHARGE_LIMIT_KEY = 0x05
ENERGY_STORAGE_KEY = 0x06
CAR_CHARGERS_KEY = 0x0A
CAR_POWER_OUTLET_CABLE = 1
CAR_CHARGER_TYPES = frozenset({3, 4})
DISPLAY_SETTINGS_KEY = 0x0C
POWER_SWITCH_KEY = 0x0D
RULES_KEY = 0x0E
TIME_PERIODS_KEY = 0x16
ECO_MODE_KEY = 0x18
LIGHT_KEY = 0x1B
RECHARGE_MODE_KEY = 0x1E
LOW_BATTERY_ALARM_KEY = 0x21

# DJI Home requests these optional configuration keys on every station model.
APP_DISCOVERY_KEYS = (
    0x00, 0x02, 0x03, 0x05, 0x06, 0x07, 0x08, 0x09, 0x0A, 0x0B,
    0x0C, 0x0D, 0x0E, 0x15, 0x16, 0x18, 0x19, 0x1B, 0x1C, 0x1D,
    0x1E, 0x20, 0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28,
)

# Station rule with which DJI Home offers per-port SDC and USB switches.
PORT_SWITCH_RULE = 11
FULL_LIST_PORT_WRITE_RULE = 21

# Station rules with which DJI Home offers its Energy Saver page, the grid-tied
# modes on that page, and Auto Resume.
ENERGY_SAVER_RULE = 5
GRID_TIED_RULE = 6
AUTO_RESUME_RULE = 17
RECHARGE_MODE_RULE = 8
# Station rule with which DJI Home offers its Emergency Lighting card.
LIGHT_RULE = 7

# Eco `mode` 1 and 2, then `mode` 3 with `grid_mode` 2 or 3.
ENERGY_SAVER_MODES = ("disabled", "scheduled", "self_consumption", "time_of_use")
GRID_TIED_MODES = ("self_consumption", "time_of_use")

# DJI Home's labels for the meter-phase bitmask.
METER_PHASES = {1: "a", 2: "b", 3: "ab", 4: "c", 7: "abc"}

TIME_PERIOD_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
# Type, repetition, weekday mask and start/end times. A DJI Home 1.6.9 row ends
# here; DJI Home 1.7.5 appends a u32 price, and a station can report more.
TIME_PERIOD_ROW_SIZE = 10
# One frame carries the whole list: the DUML length field holds 1023 bytes, of
# which the frame takes 13 and the Power 1000 cipher's padding up to 16.
_TIME_PERIODS_MAX_PAYLOAD = 0x03FF - 13 - 16

# DJI Home keeps the backup reserve this far above the discharge limit.
ENERGY_RESERVE_MARGIN = 5

# The client rules record DJI Home 1.6.9 sends with each SET.
_SET_STATE_RULES = (RULES_KEY, bytes.fromhex("0c00") + b"1e00efffff3f")
# The client rules record captured with DJI Home 1.7.1.
_SET_STATE_RULES_1_7_1 = (RULES_KEY, bytes.fromhex("0c00") + b"1f00efffff7f")


# Options observed on the Power 1000 V2.
_POWER_TIMEOUT_OPTIONS = {
    "30 min": 1800, "1 h": 3600, "3 h": 10800, "5 h": 18000,
    "12 h": 43200, "Never": 0,
}
DISPLAY_SETTING_OPTIONS = {
    "device_timeout": _POWER_TIMEOUT_OPTIONS,
    "screen_timeout": {
        "10 s": 10, "30 s": 30, "1 min": 60, "5 min": 300, "30 min": 1800,
        "Never": 0,
    },
    "ac_timeout": _POWER_TIMEOUT_OPTIONS,
}
_DISPLAY_TIMEOUT_FIELDS = ("device_timeout", "screen_timeout", "ac_timeout")
_DISPLAY_TIMEOUTS = struct.Struct("<III")
_DISPLAY_SETTINGS_SIZE = _DISPLAY_TIMEOUTS.size + 1


class ProtocolError(ValueError):
    """A DJI Power payload or DUML frame is malformed."""


def encrypt_power_1000_payload(payload: bytes) -> bytes:
    """Wrap an original Power 1000 payload with AES-256-CBC and PKCS7."""
    if not payload:
        raise ProtocolError("cannot encrypt an empty payload")

    # Keep raw frame decoding available without the optional runtime dependency.
    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    padder = padding.PKCS7(algorithms.AES.block_size).padder()
    padded = padder.update(payload) + padder.finalize()
    encryptor = Cipher(
        algorithms.AES(_POWER_1000_TRANSPORT_KEY), modes.CBC(_POWER_1000_TRANSPORT_IV)
    ).encryptor()
    return encryptor.update(padded) + encryptor.finalize()


def decrypt_power_1000_payload(payload: bytes) -> bytes:
    """Unwrap an original Power 1000 payload, validating every padding byte."""
    if not payload or len(payload) % 16:
        raise ProtocolError("encrypted payload must contain complete AES blocks")

    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    decryptor = Cipher(
        algorithms.AES(_POWER_1000_TRANSPORT_KEY), modes.CBC(_POWER_1000_TRANSPORT_IV)
    ).decryptor()
    padded = decryptor.update(payload) + decryptor.finalize()
    unpadder = padding.PKCS7(algorithms.AES.block_size).unpadder()
    try:
        return unpadder.update(padded) + unpadder.finalize()
    except ValueError as error:
        raise ProtocolError("invalid encrypted payload padding") from error


def crc8(data: bytes, initial: int = 0x77) -> int:
    """Return the DUML header CRC8."""
    value = initial
    for byte in data:
        value ^= byte
        for _ in range(8):
            value = (value >> 1) ^ 0x8C if value & 1 else value >> 1
    return value


def crc16(data: bytes, initial: int = 0x3692) -> int:
    """Return the DUML frame CRC16."""
    value = initial
    for byte in data:
        value ^= byte
        for _ in range(8):
            value = (value >> 1) ^ 0x8408 if value & 1 else value >> 1
    return value


@dataclasses.dataclass(frozen=True, slots=True)
class DumlPacket:
    """One DUML v1 frame."""

    source: int
    destination: int
    sequence: int
    flags: int
    command_set: int
    command_id: int
    payload: bytes = b""
    version: int = 1

    @property
    def encryption_type(self) -> int:
        """Return the payload encryption type without modifying the wire frame."""
        return self.flags & DUML_ENCRYPTION_MASK

    @property
    def is_response(self) -> bool:
        """Return whether the response-handler bit is set."""
        return bool(self.flags & 0x80)

    def encode(self) -> bytes:
        """Encode and checksum this frame."""
        for name in ("source", "destination", "flags", "command_set", "command_id"):
            if not 0 <= getattr(self, name) <= 0xFF:
                raise ProtocolError(f"{name} must fit in 8 bits")
        if not 0 <= self.sequence <= 0xFFFF:
            raise ProtocolError("sequence must fit in 16 bits")
        if not 0 <= self.version <= 0x3F:
            raise ProtocolError("version must fit in 6 bits")

        body = bytes((self.source, self.destination))
        body += self.sequence.to_bytes(2, "little")
        body += bytes((self.flags, self.command_set, self.command_id))
        body += self.payload
        length = len(body) + 6
        if length > 0x03FF:
            raise ProtocolError("packet exceeds the DUML 10-bit length field")
        prefix = bytes((0x55, length & 0xFF, (self.version << 2) | (length >> 8)))
        packet = prefix + bytes((crc8(prefix),)) + body
        return packet + crc16(packet).to_bytes(2, "little")

    @classmethod
    def decode(cls, packet: bytes) -> DumlPacket:
        """Validate and decode one complete frame."""
        if len(packet) < 13:
            raise ProtocolError("packet is too short")
        if packet[0] != 0x55:
            raise ProtocolError("invalid DUML magic byte")
        declared_length = packet[1] | ((packet[2] & 0x03) << 8)
        if declared_length != len(packet):
            raise ProtocolError("declared length mismatch")
        if packet[3] != crc8(packet[:3]):
            raise ProtocolError("bad header CRC8")
        if packet[-2:] != crc16(packet[:-2]).to_bytes(2, "little"):
            raise ProtocolError("bad packet CRC16")
        return cls(
            source=packet[4],
            destination=packet[5],
            sequence=int.from_bytes(packet[6:8], "little"),
            flags=packet[8],
            command_set=packet[9],
            command_id=packet[10],
            payload=packet[11:-2],
            version=packet[2] >> 2,
        )


class DumlStream:
    """Incrementally reassemble DUML frames from fragmented notifications."""

    def __init__(self) -> None:
        self._buffer = bytearray()

    def clear(self) -> None:
        """Discard buffered partial data."""
        self._buffer.clear()

    def feed(self, data: bytes | bytearray) -> list[DumlPacket]:
        """Append one GATT chunk and return all newly completed valid frames."""
        self._buffer.extend(data)
        return extract_packets(self._buffer)


def extract_packets(buffer: bytearray) -> list[DumlPacket]:
    """Pull complete valid frames from a mutable reassembly buffer."""
    packets: list[DumlPacket] = []
    while buffer:
        start = buffer.find(0x55)
        if start < 0:
            buffer.clear()
            break
        if start:
            del buffer[:start]
        if len(buffer) < 4:
            break

        length = buffer[1] | ((buffer[2] & 0x03) << 8)
        if length < 13 or length > 0x03FF:
            del buffer[0]
            continue
        if len(buffer) < length:
            break

        frame = bytes(buffer[:length])
        try:
            packet = DumlPacket.decode(frame)
        except ProtocolError:
            # A false 0x55 inside corrupt data must not consume a potentially valid
            # frame following it.
            del buffer[0]
            continue
        del buffer[:length]
        packets.append(packet)
    return packets


def normalize_pair_key(value: str | bytes) -> bytes:
    """Validate the 32-character ASCII-hex local credential."""
    try:
        key = value.strip().encode("ascii") if isinstance(value, str) else value.strip()
        if len(key) != 32:
            raise ValueError
        int(key, 16)
    except (UnicodeEncodeError, ValueError) as error:
        raise ProtocolError("pair key must be exactly 32 hex characters") from error
    return key.lower()


@dataclasses.dataclass(frozen=True, slots=True)
class Tlv:
    """One nested 16-bit-tag DJI record."""

    tag: int
    value: bytes


def parse_tlvs(data: bytes, *, strict: bool = False) -> list[Tlv]:
    """Parse sequential ``tag:u16, length:u16, value`` records."""
    records: list[Tlv] = []
    offset = 0
    while offset + 4 <= len(data):
        tag = int.from_bytes(data[offset : offset + 2], "little")
        length = int.from_bytes(data[offset + 2 : offset + 4], "little")
        end = offset + 4 + length
        if end > len(data):
            if strict:
                raise ProtocolError(f"TLV 0x{tag:04x} exceeds its container")
            break
        records.append(Tlv(tag, data[offset + 4 : end]))
        offset = end
    if strict and offset != len(data):
        raise ProtocolError("trailing bytes in TLV container")
    return records


def _records(records: Iterable[Tlv], tag: int) -> list[bytes]:
    return [record.value for record in records if record.tag == tag]


INTERFACE_TYPE_NAMES = {
    0: "unknown",
    1: "power",
    2: "ac",
    3: "usb_a",
    4: "usb_c",
    5: "sdc",
    6: "sdc_lite",
    7: "cigarette",
    8: "xt60",
}

GROUP_TYPE_NAMES = {
    0: "unknown",
    1: "power",
    2: "ac",
    3: "usb",
    4: "sdc",
    5: "cigarette",
    6: "xt60",
}


def _report_records(payload: bytes) -> list[Tlv]:
    # Report pushes have a 16-byte keyed header. Accept a bare TLV tree as well,
    # which keeps the parser useful in capture tooling and focused tests.
    body = (
        payload[16:] if len(payload) >= 20 and payload[2:4] == b"\x10\x00" else payload
    )
    return parse_tlvs(body)


def _parse_consumer_info(port: bytes) -> list[str]:
    """Return a port's 0x3035 -> 0x3036 consumer rows as raw hex.

    DJI Home shows each row as a device charging from the port, such as a drone
    battery. The rows stay raw until a station sample confirms their layout.
    """
    if len(port) < 8:
        return []
    return [
        row.hex()
        for container in _records(parse_tlvs(port[8:]), 0x3035)
        for row in _records(parse_tlvs(container), 0x3036)
    ]


ACCESSORY_INPUT_FORMS = {1: "solar", 2: "car", 3: "grid"}


def _parse_accessory_inputs(port: bytes) -> tuple[int, list[dict[str, object]]] | None:
    """Decode an attached accessory's type and per-input rows.

    The 17-byte 0x3038 head starts with the accessory serial number, which is
    discarded. Row voltages are hundredths of a volt.
    """
    if len(port) < 8:
        return None
    for container in _records(parse_tlvs(port[8:]), 0x3038):
        if len(container) < 17:
            continue
        inputs: list[dict[str, object]] = []
        for rows in _records(parse_tlvs(container[17:]), 0x3039):
            for row in _records(parse_tlvs(rows), 0x303A):
                if len(row) < 13:
                    continue
                inputs.append(
                    {
                        "form": row[0],
                        "form_name": ACCESSORY_INPUT_FORMS.get(row[0], "unknown"),
                        "output_w": int.from_bytes(row[1:3], "little"),
                        "input_w": int.from_bytes(row[3:5], "little"),
                        "output_voltage_v": int.from_bytes(row[5:9], "little")
                        / 100,
                        "input_voltage_v": int.from_bytes(row[9:13], "little") / 100,
                    }
                )
        return container[16], inputs
    return None


def parse_report(payload: bytes) -> dict[str, object]:
    """Decode a ``0x5a/0x61`` battery and power push."""
    data: dict[str, object] = {}
    top = _report_records(payload)

    battery_values = _records(top, 0x3020)
    if battery_values:
        battery = battery_values[0]
        if len(battery) >= 9:
            time_type = battery[4]
            data.update(
                battery_percent=int.from_bytes(battery[0:2], "little") / 100,
                runtime_min=int.from_bytes(battery[2:4], "little"),
                battery_time_type=time_type,
                primary_battery_percent=int.from_bytes(battery[5:7], "little") / 100,
                primary_runtime_min=int.from_bytes(battery[7:9], "little"),
            )
        # dy301 emits only 9 bytes. Extended records need both temperature and
        # status: 0 is unknown; 1, 2 and 3 mean normal, high and low.
        data["temperature"] = None
        if len(battery) >= 12 and battery[11] in (1, 2, 3):
            data["temperature"] = (
                int.from_bytes(battery[9:11], "little", signed=True) / 100
            )
        # Primary pack direction is independent of the aggregate time type.
        # Short records must clear a previously reported primary status.
        primary_io_status = battery[12] if len(battery) >= 13 else None
        data["primary_io_status"] = primary_io_status
        data["primary_battery_status"] = {1: "recharging", 2: "discharging"}.get(
            primary_io_status
        )

    power_values = _records(top, 0x3030)
    if not power_values or len(power_values[0]) < 4:
        return data

    power = power_values[0]
    data["output_w"] = int.from_bytes(power[0:2], "little")
    data["input_w"] = int.from_bytes(power[2:4], "little")

    interfaces: list[dict[str, object]] = []
    group_output: dict[int, int] = {}
    group_input: dict[int, int] = {}
    interface_output: dict[str, int] = {}
    interface_input: dict[str, int] = {}

    for interfaces_container in _records(parse_tlvs(power[4:]), 0x3031):
        for group in _records(parse_tlvs(interfaces_container), 0x3032):
            if not group:
                continue
            group_type = group[0]
            wrappers = _records(parse_tlvs(group[1:]), 0x3033)
            for wrapper in wrappers:
                for port in _records(parse_tlvs(wrapper), 0x3034):
                    if len(port) < 7:
                        continue
                    interface_type = port[1]
                    type_name = INTERFACE_TYPE_NAMES.get(interface_type, "unknown")
                    output_w = int.from_bytes(port[3:5], "little")
                    input_w = int.from_bytes(port[5:7], "little")
                    item: dict[str, object] = {
                        "group_type": group_type,
                        "group_name": GROUP_TYPE_NAMES.get(group_type, "unknown"),
                        "seq": port[0],
                        "type": interface_type,
                        "type_name": type_name,
                        "switch_state": port[2],
                        "enabled": port[2] == 1 if port[2] in (1, 2) else None,
                        "output_w": output_w,
                        "input_w": input_w,
                    }
                    if consumer_info := _parse_consumer_info(port):
                        item["consumer_info"] = consumer_info
                    if (accessory := _parse_accessory_inputs(port)) is not None:
                        item["accessory_type"], item["accessory_inputs"] = accessory
                    interfaces.append(item)
                    group_output[group_type] = (
                        group_output.get(group_type, 0) + output_w
                    )
                    group_input[group_type] = group_input.get(group_type, 0) + input_w
                    interface_output[type_name] = (
                        interface_output.get(type_name, 0) + output_w
                    )
                    interface_input[type_name] = (
                        interface_input.get(type_name, 0) + input_w
                    )
                    data[f"{type_name}_{port[0]}_output_w"] = output_w
                    data[f"{type_name}_{port[0]}_input_w"] = input_w

    data["interfaces"] = interfaces
    data["ac_output_w"] = group_output.get(2, 0)
    data["dc_output_w"] = group_output.get(3, 0)
    data["charge_input_w"] = group_input.get(1, 0)
    # A grid-tied station feeds the grid through its AC input port. Reports omit
    # an idle port, so read the group total rather than the per-port value.
    data["grid_output_w"] = group_output.get(1, 0)
    for name in ("usb_a", "usb_c", "sdc", "sdc_lite", "cigarette", "xt60"):
        data[f"{name}_output_w"] = interface_output.get(name, 0)
        data[f"{name}_input_w"] = interface_input.get(name, 0)
    for name in ("usb_a", "usb_c", "sdc", "sdc_lite"):
        for sequence in (1, 2):
            data.setdefault(f"{name}_{sequence}_output_w", 0)
            data.setdefault(f"{name}_{sequence}_input_w", 0)
    return data


def _keyed_body(payload: bytes) -> bytes:
    """Return the TLV portion of a 0x60/0x62/0x63 payload."""
    # Check the shared header first: its timestamp can contain the GET marker.
    if len(payload) >= 16 and payload[2:4] == b"\x10\x00":
        return payload[16:]
    if len(payload) >= 20 and payload[6:8] == b"\x10\x00":
        return payload[20:]  # 0x60 response: status + shared 16-byte header
    return payload


def parse_keyed_values(payload: bytes) -> dict[int, bytes]:
    """Parse keyed ``key:u8, marker=0x10, length:u16, value`` records."""
    values: dict[int, bytes] = {}
    body = _keyed_body(payload)
    offset = 0
    while offset + 4 <= len(body):
        key = body[offset]
        marker = body[offset + 1]
        length = int.from_bytes(body[offset + 2 : offset + 4], "little")
        end = offset + 4 + length
        if marker != 0x10 or end > len(body):
            raise ProtocolError("malformed keyed-config TLV")
        values[key] = body[offset + 4 : end]
        offset = end
    if offset != len(body):
        raise ProtocolError("trailing bytes in keyed-config payload")
    return values


def _ascii_field(value: bytes) -> str | None:
    try:
        decoded = value.split(b"\x00", 1)[0].decode("ascii")
    except UnicodeDecodeError:
        return None
    return decoded or None


def _parse_expansion_batteries(value: bytes) -> list[dict[str, object]]:
    """Decode an authoritative expansion-pack list, rejecting ambiguous identity."""
    records = parse_tlvs(value, strict=True)
    rows = _records(records, 0x100F)
    if records and not rows:
        raise ProtocolError("expansion-pack list has no recognized records")

    packs: list[dict[str, object]] = []
    serials: set[str] = set()
    sequences: set[int] = set()
    for row in rows:
        if len(row) < 31:
            raise ProtocolError("expansion-pack record is too short")
        capacity = int.from_bytes(row[7:11], "little")
        if not capacity:
            # The station can include inactive slots with no rated capacity.
            continue
        serial = _ascii_field(row[15:31])
        if serial is None or not serial.strip() or not serial.isprintable():
            raise ProtocolError("expansion-pack record has no valid serial number")
        sequence = row[0]
        if serial in serials or sequence in sequences:
            raise ProtocolError("expansion-pack list has duplicate identities")
        serials.add(serial)
        sequences.add(sequence)

        percentage = int.from_bytes(row[1:3], "little") / 100
        temperature = None
        # Extended app records carry a signed temperature and a validity status:
        # 0 is unknown; 1, 2 and 3 indicate normal, high and low temperature.
        if len(row) >= 34 and row[33] in (1, 2, 3):
            temperature = int.from_bytes(row[31:33], "little", signed=True) / 100
        firmware = _ascii_field(row[34:50]) if len(row) >= 50 else None
        if firmware is not None and (
            not firmware.strip() or not firmware.isprintable()
        ):
            firmware = None
        packs.append(
            {
                "seq": sequence,
                "serial_number": serial,
                "battery_percent": percentage if percentage <= 100 else None,
                "cycle_count": int.from_bytes(row[11:15], "little"),
                "rated_capacity_wh": capacity,
                "temperature": temperature,
                "firmware": firmware,
            }
        )
    return packs


def _parse_power_adjustment(value: bytes | bytearray) -> str:
    """Read power adjustment within an existing grid-tied Time of Use setup."""
    if len(value) < 86:
        raise ProtocolError("eco-mode state must contain at least 86 bytes")
    if value[1] != 3 or value[16] != 3:
        raise ProtocolError("station is not in grid-tied Time of Use mode")
    if value[17] not in (1, 2):
        raise ProtocolError("station reported an unknown power-adjustment mode")
    return "Automatic" if value[17] == 1 else "Manual"


def _parse_manual_discharge_power(value: bytes | bytearray) -> tuple[int, int, int]:
    """Read discharge watts when Time of Use power adjustment is manual."""
    if _parse_power_adjustment(value) != "Manual":
        raise ProtocolError("station is not using manual power adjustment")
    maximum = int.from_bytes(value[30:34], "little")
    minimum = int.from_bytes(value[34:38], "little")
    watts = int.from_bytes(value[38:42], "little")
    if not minimum <= watts <= maximum:
        raise ProtocolError("station reported invalid discharge-power bounds or value")
    return minimum, maximum, watts


def _parse_manual_charge_power(
    value: bytes | bytearray, minimum: int | None = None
) -> tuple[int, int, int]:
    """Read charge watts when Time of Use power adjustment is manual.

    ``minimum`` is a user-chosen lower limit. It only lowers the station's
    minimum; the station's maximum always applies.
    """
    if _parse_power_adjustment(value) != "Manual":
        raise ProtocolError("station is not using manual power adjustment")
    maximum = int.from_bytes(value[18:22], "little")
    station_minimum = int.from_bytes(value[22:26], "little")
    watts = int.from_bytes(value[26:30], "little")
    lowest = station_minimum if minimum is None else min(minimum, station_minimum)
    if station_minimum > maximum or not lowest <= watts <= maximum:
        raise ProtocolError("station reported invalid charge-power bounds or value")
    return lowest, maximum, watts


def _energy_saver_mode(value: bytes | bytearray) -> str | None:
    """Return the Energy Saver mode DJI Home shows, or None for other values."""
    if len(value) < 86:
        return None
    if value[1] in (1, 2):
        return ENERGY_SAVER_MODES[value[1] - 1]
    if value[1] == 3 and value[16] in (2, 3):
        return GRID_TIED_MODES[value[16] - 2]
    return None


def _eco_meter_linked(value: bytes | bytearray) -> bool:
    """Return whether the 37-byte meter ID (bytes 42-78) is set.

    Like DJI Home, drop every NUL byte and require non-empty UTF-8.
    """
    try:
        return bool(value[42:79].replace(b"\x00", b"").decode("utf-8"))
    except UnicodeDecodeError:
        return False


def eco_tail_offset(value: bytes | bytearray) -> int | None:
    """Locate meter phase, a u32 the app only copies, and Auto Resume.

    DJI Home 1.6.0 reads an 86-byte record with them after the meter ID.
    1.6.9 inserts a 17-byte meter brand first and reads the first 103 bytes of
    longer records the same way. Other lengths are not interpreted.
    """
    if len(value) == 86:
        return 79
    return 96 if len(value) >= 103 else None


def _parse_off_peak_charge_power(value: bytes | bytearray) -> tuple[int, int, int]:
    """Read Scheduled Periods off-peak charging watts and their bounds."""
    if len(value) < 86:
        raise ProtocolError("eco-mode state must contain at least 86 bytes")
    maximum = int.from_bytes(value[4:8], "little")
    minimum = int.from_bytes(value[8:12], "little")
    watts = int.from_bytes(value[12:16], "little")
    if not minimum <= watts <= maximum:
        raise ProtocolError(
            "station reported invalid off-peak charging bounds or value"
        )
    return minimum, maximum, watts


def _time_period_minutes(value: object) -> int:
    """Validate a wall-clock time with minute precision."""
    if (
        not isinstance(value, str)
        or len(value) != 5
        or not value.isascii()
        or value[2] != ":"
        or not value[:2].isdigit()
        or not value[3:].isdigit()
    ):
        raise ProtocolError("period times must use HH:MM")
    hour, minute = int(value[:2]), int(value[3:])
    if hour > 23 or minute > 59:
        raise ProtocolError("period times must be between 00:00 and 23:59")
    return hour * 60 + minute


def normalize_time_periods(
    periods: object, *, allow_overlap: bool = False
) -> list[dict[str, object]]:
    """Validate and canonically order recurring peak and off-peak periods.

    Days refer to each period's start day. An end earlier than its start extends
    into the following day, including the Sunday-to-Monday boundary.
    Station snapshots may overlap; only outgoing schedules must be disjoint.
    """
    if not isinstance(periods, list):
        raise ProtocolError("periods must be a list")

    canonical: list[tuple[tuple[int, int, int, int], dict[str, object]]] = []
    counts = {"peak": 0, "off_peak": 0}
    intervals: list[tuple[int, int]] = []
    week_minutes = 7 * 24 * 60
    for period in periods:
        if not isinstance(period, dict):
            raise ProtocolError("each period must be an object")
        if set(period) - {"type", "days", "start", "end"}:
            raise ProtocolError("period contains unknown fields")
        kind = period.get("type")
        if kind not in ("peak", "off_peak"):
            raise ProtocolError("period type must be peak or off_peak")
        counts[kind] += 1
        if counts[kind] > 8:
            raise ProtocolError("at most eight periods of each type are allowed")
        days = period.get("days", list(TIME_PERIOD_DAYS))
        if not isinstance(days, list) or not days:
            raise ProtocolError("period days must be a nonempty list")
        if any(day not in TIME_PERIOD_DAYS for day in days):
            raise ProtocolError(
                "period days must use mon, tue, wed, thu, fri, sat, sun"
            )
        if len(set(days)) != len(days):
            raise ProtocolError("period days must not contain duplicates")
        start = _time_period_minutes(period.get("start"))
        end = _time_period_minutes(period.get("end"))
        if start == end:
            raise ProtocolError("period start and end must differ")
        canonical_days = [day for day in TIME_PERIOD_DAYS if day in days]
        mask = sum(1 << TIME_PERIOD_DAYS.index(day) for day in canonical_days)
        canonical.append(
            (
                (1 if kind == "peak" else 2, start, end, mask),
                {
                    "type": kind,
                    "days": canonical_days,
                    "start": period["start"],
                    "end": period["end"],
                },
            )
        )
        for day in canonical_days:
            base = TIME_PERIOD_DAYS.index(day) * 24 * 60
            stop = base + end + (24 * 60 if end < start else 0)
            if stop > week_minutes:
                intervals.append((base + start, week_minutes))
                intervals.append((0, stop - week_minutes))
            else:
                intervals.append((base + start, stop))

    if not allow_overlap:
        intervals.sort()
        for previous, current in zip(intervals, intervals[1:], strict=False):
            if current[0] < previous[1]:
                raise ProtocolError("periods must not overlap")
    return [period for _, period in sorted(canonical, key=lambda item: item[0])]


def _parse_time_period_row(row: bytes) -> dict[str, object]:
    """Decode the ten schedule bytes of a row, ignoring any bytes after them."""
    if len(row) < TIME_PERIOD_ROW_SIZE:
        raise ProtocolError("time-period records must contain at least ten bytes")
    if row[0] not in (1, 2) or row[1] not in (1, 2):
        raise ProtocolError("time-period record has an unknown type or repetition")
    mask = int.from_bytes(row[2:6], "little")
    if row[1] == 1:
        # Everyday repetition does not consult the weekday mask in the app.
        days = list(TIME_PERIOD_DAYS)
    else:
        if not 1 <= mask <= 0x7F:
            raise ProtocolError("time-period record has an invalid weekday mask")
        days = [day for index, day in enumerate(TIME_PERIOD_DAYS) if mask >> index & 1]
    return {
        "type": "peak" if row[0] == 1 else "off_peak",
        "days": days,
        "start": f"{row[6]:02d}:{row[7]:02d}",
        "end": f"{row[8]:02d}:{row[9]:02d}",
    }


def _time_period_identity(period: dict[str, object]) -> tuple[object, ...]:
    """Return the decoded schedule fields that tell one period from another."""
    return period["type"], tuple(period["days"]), period["start"], period["end"]


def parse_time_periods(value: bytes) -> list[dict[str, object]]:
    """Decode the tariff list with the app's nested-record framing.

    The app binds the row schema through the outer key and ignores the nested
    tag on reads. Writes use 0x0016; readback tags can differ. Like the app,
    read the schedule fields of a longer row and ignore the bytes after them.
    """
    periods = [
        _parse_time_period_row(record.value)
        for record in parse_tlvs(value, strict=True)
    ]
    return normalize_time_periods(periods, allow_overlap=True)


def time_period_rows(value: str | bytes) -> list[tuple[tuple[object, ...], bytes]]:
    """Return the rows of a readable tariff list with their decoded schedules.

    Rows keep the station's order and every byte it reported. A list that
    ``parse_time_periods`` rejects is rejected here as well.
    """
    try:
        raw = bytes.fromhex(value) if isinstance(value, str) else value
    except ValueError as error:
        raise ProtocolError("time-period state is not valid hex") from error
    rows = [record.value for record in parse_tlvs(raw, strict=True)]
    periods = [_parse_time_period_row(row) for row in rows]
    normalize_time_periods(periods, allow_overlap=True)
    return [
        (_time_period_identity(period), row)
        for period, row in zip(periods, rows, strict=True)
    ]


def altered_time_period_rows(
    written: str | bytes, before: str | bytes, after: str | bytes
) -> list[tuple[bytes, bytes]]:
    """Return rows written back as reported that the station now reports otherwise.

    Each pair holds a row of the list read before the write and the row the
    station reports for the same period after it. A write is confirmed by the
    decoded schedule, which says nothing about the bytes after the schedule.
    Ten-byte rows hold nothing after the schedule and are not compared.
    """
    reported = set(time_period_rows(before))
    stored = dict(time_period_rows(after))
    return [
        (row, stored[identity])
        for identity, row in time_period_rows(written)
        if len(row) > TIME_PERIOD_ROW_SIZE
        and (identity, row) in reported
        and stored.get(identity, row) != row
    ]


_CAR_CHARGER_FIELDS = (
    "p_from_car",
    "p_to_car",
    "v_from_car",
    "v_to_car",
    "v_auto",
)
# Keyword, row field, and raw units per unit of each editable car-charger number.
CAR_CHARGER_NUMBERS = {
    "recharge_power_w": ("p_from_car", 1),
    "charge_power_w": ("p_to_car", 1),
    "minimum_voltage_v": ("v_from_car", 100),
    "charge_voltage_v": ("v_to_car", 100),
    "auto_voltage_v": ("v_auto", 100),
}
# Numbers DJI Home shows in modes 1 Auto, 2 Recharge, and 3 Charge.
_CAR_MODE_NUMBERS = {
    1: ("p_from_car", "p_to_car"),
    2: ("p_from_car", "v_from_car"),
    3: ("p_to_car", "v_to_car"),
}


def car_charger_numbers(mode: object, auto_threshold: object) -> tuple[str, ...]:
    """Return the row fields DJI Home lets the user edit in a charger mode.

    In Auto, station rule 0 selects one switching voltage; without it, DJI Home
    shows the voltage of each direction. Unknown rules leave only the powers.
    """
    if type(mode) is not int:
        return ()
    numbers = _CAR_MODE_NUMBERS.get(mode, ())
    if mode == 1 and type(auto_threshold) is bool:
        numbers += ("v_auto",) if auto_threshold else ("v_from_car", "v_to_car")
    return numbers


def parse_accessories(value: bytes) -> list[dict[str, object]]:
    """Decode attached accessory types and firmware, discarding serial numbers."""
    accessories: list[dict[str, object]] = []
    for record in parse_tlvs(value, strict=True):
        row = record.value
        if len(row) < 33:
            raise ProtocolError("accessory records must contain at least 33 bytes")
        if row[16]:
            accessories.append({"type": row[16], "firmware": _ascii_field(row[17:33])})
    return accessories


def parse_car_chargers(value: bytes) -> list[dict[str, int]]:
    """Decode complete accessory rows, retaining unknown enum values."""
    chargers: list[dict[str, int]] = []
    identities: set[tuple[int, int]] = set()
    for record in parse_tlvs(value, strict=True):
        row = record.value
        if len(row) < 65:
            raise ProtocolError("car-charger records must contain at least 65 bytes")
        identity = (row[0], row[1])
        if identity in identities:
            raise ProtocolError("duplicate car-charger interface and sequence")
        identities.add(identity)
        charger = dict(
            zip(("interface_type", "seq", "type", "sw", "mode"), row[:5], strict=True)
        )
        for index, field in enumerate(_CAR_CHARGER_FIELDS):
            for part_index, part in enumerate(("up", "low", "v")):
                offset = 5 + index * 12 + part_index * 4
                charger[f"{field}_{part}"] = int.from_bytes(
                    row[offset : offset + 4], "little"
                )
        chargers.append(charger)
    return chargers


def parse_power_switches(value: bytes) -> list[dict[str, int]]:
    """Decode the reported port switches without assuming their row order."""
    switches: list[dict[str, int]] = []
    identities: set[tuple[int, int]] = set()
    for record in parse_tlvs(value, strict=True):
        row = record.value
        if len(row) < 3:
            raise ProtocolError("power-switch record must contain at least three bytes")
        identity = (row[0], row[1])
        if identity in identities:
            raise ProtocolError("duplicate power-switch type and sequence")
        identities.add(identity)
        switches.append({"type": row[0], "seq": row[1], "sw": row[2]})
    return switches


def parse_station_rules(value: bytes) -> tuple[int, int]:
    """Decode the station's rule count and little-endian rule mask.

    The value is a u16 LE text length and ASCII hex, which can end with NUL. The
    hex holds a u16 LE rule count, then the mask. Like DJI Home, text shorter
    than a count means no rules.
    """
    if len(value) < 2 or len(value) != 2 + int.from_bytes(value[:2], "little"):
        raise ProtocolError("rules record length does not match its text")
    text = value[2:].split(b"\x00", 1)[0]
    if len(text) < 4:
        return 0, 0
    try:
        rules = bytes.fromhex(text.decode("ascii"))
    except (UnicodeDecodeError, ValueError) as error:
        raise ProtocolError("rules record is not hexadecimal text") from error
    return int.from_bytes(rules[:2], "little"), int.from_bytes(rules[2:], "little")


def parse_charge_limits(value: bytes) -> dict[str, int]:
    """Decode consistent station-reported percentage limits and their bounds."""
    if len(value) != 24:
        raise ProtocolError("charge-limit state must contain six u32 values")
    values = [int.from_bytes(value[i : i + 4], "little") for i in range(0, 24, 4)]
    result = {}
    for key, (maximum, minimum, current) in zip(
        ("recharge_limit", "discharge_limit"),
        (values[:3], values[3:]),
        strict=True,
    ):
        if not 0 <= minimum < maximum <= 100 or not minimum <= current <= maximum:
            raise ProtocolError("station reported invalid charge-limit bounds or value")
        result.update({key: current, f"{key}_min": minimum, f"{key}_max": maximum})
    if result["discharge_limit"] >= result["recharge_limit"]:
        raise ProtocolError("discharge limit must be lower than recharge limit")
    return result


def parse_telemetry(
    payload: bytes, *, charge_power_minimum: int | None = None
) -> dict[str, object]:
    """Decode the known fields of a keyed config snapshot/readback.

    ``charge_power_minimum`` lowers the manual recharge-power minimum, as
    configured by the user; see ``_parse_manual_charge_power``.
    """
    keyed = parse_keyed_values(payload)
    data: dict[str, object] = {
        f"key_{key:02x}": value.hex() for key, value in keyed.items()
    }

    if EXPANSION_BATTERIES_KEY in keyed:
        # A missing key preserves the previous snapshot. An explicit malformed
        # list clears availability without suppressing unrelated station data.
        data["expansion_batteries"] = None
        with contextlib.suppress(ProtocolError):
            data["expansion_batteries"] = _parse_expansion_batteries(
                keyed[EXPANSION_BATTERIES_KEY]
            )

    if len(base := keyed.get(0x00, b"")) >= 40:
        firmware = _ascii_field(base[7:23])
        # DJI Home shows the wireless module's firmware as Dongle Version.
        wireless_firmware = _ascii_field(base[24:40])
        if firmware:
            data["firmware"] = firmware
        if wireless_firmware:
            data["firmware_secondary"] = wireless_firmware
    if len(base) >= 46:
        data["battery_cycle_count"] = int.from_bytes(base[44:46], "little")
    if len(base) >= 53:
        # DJI Home: 1 normal, 2 maintenance charge to 100% despite the charge
        # limit. The original Power 1000 sends a shorter record without it.
        data["maintenance_charging"] = {1: False, 2: True}.get(base[52])

    if network := keyed.get(0x02):
        data["cloud_connected"] = bool(network[0])

    if CHARGE_LIMIT_KEY in keyed:
        data.update({
            f"{key}{suffix}": None
            for key in ("recharge_limit", "discharge_limit")
            for suffix in ("", "_min", "_max")
        })
        with contextlib.suppress(ProtocolError):
            data.update(parse_charge_limits(keyed[CHARGE_LIMIT_KEY]))

    if len(storage := keyed.get(ENERGY_STORAGE_KEY, b"")) >= 3:
        data["energy_reserve"] = int.from_bytes(storage[2:4], "little")
    if ENERGY_STORAGE_KEY in keyed:
        # The station reports availability first, then 1 for an enabled reserve.
        data.update(energy_reserve_available=None, energy_reserve_enabled=None)
        if len(storage) >= 4:
            data["energy_reserve_available"] = {0: False, 1: True}.get(storage[0])
            data["energy_reserve_enabled"] = {1: True, 2: False}.get(storage[1])

    if ACCESSORIES_KEY in keyed:
        data["accessories"] = None
        with contextlib.suppress(ProtocolError):
            data["accessories"] = parse_accessories(keyed[ACCESSORIES_KEY])

    if DISPLAY_SETTINGS_KEY in keyed:
        display = keyed[DISPLAY_SETTINGS_KEY]
        data["display_settings"] = (
            _parse_display_settings(display)
            if len(display) == _DISPLAY_SETTINGS_SIZE else None
        )
    if len(display := keyed.get(DISPLAY_SETTINGS_KEY, b"")) >= 8:
        # Device, screen, then AC output timeouts in u32 seconds; 0 means never.
        data["display_timeout_s"] = int.from_bytes(display[4:8], "little")

    if CAR_CHARGERS_KEY in keyed:
        data["car_chargers"] = None
        with contextlib.suppress(ProtocolError):
            data["car_chargers"] = parse_car_chargers(keyed[CAR_CHARGERS_KEY])

    if POWER_SWITCH_KEY in keyed:
        data.update(power_switches=None, ac_enabled=None)
        with contextlib.suppress(ProtocolError):
            switches = parse_power_switches(keyed[POWER_SWITCH_KEY])
            data["power_switches"] = switches
            for switch in switches:
                if (
                    switch["type"] == 2
                    and switch["seq"] == 1
                    and switch["sw"] in (1, 2)
                ):
                    data["ac_enabled"] = switch["sw"] == 1

    if RULES_KEY in keyed:
        # DJI Home offers features by which station rules are set. Rule 0
        # selects its Auto car-charger layout with one threshold.
        data.update(
            station_rules=None, car_auto_threshold=None, port_switches_offered=None
        )
        with contextlib.suppress(ProtocolError):
            count, mask = parse_station_rules(keyed[RULES_KEY])
            rules = [n for n in range(min(count, mask.bit_length())) if mask >> n & 1]
            data.update(
                station_rules=rules,
                car_auto_threshold=0 in rules,
                port_switches_offered=PORT_SWITCH_RULE in rules,
            )

    if len(timezone := keyed.get(0x15, b"")) == 2:
        data["timezone_offset_min"] = int.from_bytes(timezone, "little", signed=True)

    if TIME_PERIODS_KEY in keyed:
        data["time_periods"] = None
        with contextlib.suppress(ProtocolError):
            data["time_periods"] = parse_time_periods(keyed[TIME_PERIODS_KEY])

    if ECO_MODE_KEY in keyed:
        eco = keyed[ECO_MODE_KEY]
        complete = len(eco) >= 86
        # An explicit invalid/disabled record must clear previously usable state.
        # Other module snapshots can omit this key and must not clear it.
        data.update(
            eco_available=eco[0] == 1 if complete else None,
            energy_saver_mode=_energy_saver_mode(eco),
            eco_grid_mode=eco[16] if complete else None,
            eco_meter_linked=_eco_meter_linked(eco) if complete else None,
            # DJI Home shows these switches, and Auto Resume, on only for 1.
            peak_discharge_enabled=eco[2] == 1 if complete else None,
            off_peak_charge_enabled=eco[3] == 1 if complete else None,
            off_peak_charge_power_available=False,
            off_peak_charge_power_w=None,
            off_peak_charge_power_min_w=None,
            off_peak_charge_power_max_w=None,
            meter_phase=None,
            auto_resume_enabled=None,
            power_adjustment=None,
            charge_power_available=False,
            charge_power_min_w=None,
            charge_power_max_w=None,
            charge_power_w=None,
            discharge_power_available=False,
            discharge_power_min_w=None,
            discharge_power_max_w=None,
            discharge_power_w=None,
        )
        with contextlib.suppress(ProtocolError):
            minimum, maximum, watts = _parse_off_peak_charge_power(eco)
            data.update(
                off_peak_charge_power_available=True,
                off_peak_charge_power_min_w=minimum,
                off_peak_charge_power_max_w=maximum,
                off_peak_charge_power_w=watts,
            )
        if (offset := eco_tail_offset(eco)) is not None:
            data["meter_phase"] = METER_PHASES.get(
                int.from_bytes(eco[offset : offset + 2], "little")
            )
            data["auto_resume_enabled"] = eco[offset + 6] == 1
        with contextlib.suppress(ProtocolError):
            data["power_adjustment"] = _parse_power_adjustment(keyed[ECO_MODE_KEY])
        try:
            minimum, maximum, watts = _parse_manual_charge_power(
                keyed[ECO_MODE_KEY], charge_power_minimum
            )
        except ProtocolError:
            pass
        else:
            data.update(
                charge_power_available=True,
                charge_power_min_w=minimum,
                charge_power_max_w=maximum,
                charge_power_w=watts,
            )
        try:
            minimum, maximum, watts = _parse_manual_discharge_power(keyed[ECO_MODE_KEY])
        except ProtocolError:
            pass
        else:
            data.update(
                discharge_power_available=True,
                discharge_power_min_w=minimum,
                discharge_power_max_w=maximum,
                discharge_power_w=watts,
            )
    return data


def build_keyed_header(timestamp_ms: int | None = None) -> bytes:
    """Build the shared 16-byte keyed-config header."""
    if timestamp_ms is None:
        timestamp_ms = int(time.time() * 1000)
    if not 0 <= timestamp_ms <= 0xFFFFFFFFFFFFFFFF:
        raise ProtocolError("timestamp must fit in 64 bits")
    return b"\x00\x00\x10\x00" + timestamp_ms.to_bytes(8, "little") + b"\x00" * 4


def build_keyed_set_payload(
    entries: Iterable[tuple[int, bytes]], *, timestamp_ms: int | None = None
) -> bytes:
    """Build a keyed ``0x63`` SET body."""
    payload = build_keyed_header(timestamp_ms)
    for key, value in entries:
        if not 0 <= key <= 0xFF:
            raise ProtocolError("key id must fit in 8 bits")
        if len(value) > 0xFFFF:
            raise ProtocolError("keyed value is too long")
        payload += bytes((key, 0x10)) + len(value).to_bytes(2, "little") + value
    return payload


def parse_recharge_modes(value: str | bytes | None) -> dict[int, int] | None:
    """Return {watts: switch} from the 0x1E AC recharge-speed record.

    Each entry is a nested ``0x1F 0x10 len=6`` TLV holding index, watts (u32 LE)
    and a switch: 1 for the selected speed, 2 for the others. Observed on the
    Power 1000 Mini as 500 W and 1000 W.
    """
    try:
        raw = bytes.fromhex(value) if isinstance(value, str) else value
    except ValueError:
        return None
    if not raw or len(raw) % 10:
        return None
    modes: dict[int, int] = {}
    for offset in range(0, len(raw), 10):
        entry = raw[offset : offset + 10]
        if entry[:4] != b"\x1f\x10\x06\x00" or entry[9] not in (1, 2):
            return None
        watts = int.from_bytes(entry[5:9], "little")
        if watts == 0 or watts in modes:
            return None
        modes[watts] = entry[9]
    return modes if len(modes) >= 2 and list(modes.values()).count(1) == 1 else None


def build_recharge_mode_set_payload(
    current: str | bytes, watts: int, *, timestamp_ms: int | None = None
) -> bytes:
    """Select ``watts`` (switch 1) and mark every other speed 2."""
    modes = parse_recharge_modes(current)
    if modes is None or watts not in modes:
        raise ProtocolError("recharge speed is not offered by the station")
    raw = bytearray(bytes.fromhex(current) if isinstance(current, str) else current)
    for offset in range(0, len(raw), 10):
        chosen = int.from_bytes(raw[offset + 5 : offset + 9], "little") == watts
        raw[offset + 9] = 1 if chosen else 2
    return build_keyed_set_payload(
        [(RECHARGE_MODE_KEY, bytes(raw)), _SET_STATE_RULES], timestamp_ms=timestamp_ms
    )


def build_time_periods_set_payload(
    periods: object,
    *,
    current_value: str | bytes | None = None,
    row_size: int | None = None,
    timestamp_ms: int | None = None,
) -> bytes:
    """Replace the complete tariff list using the station's own row length.

    ``current_value`` is the station's fresh list. When its rows all have ten
    bytes, rows are written as DJI Home 1.6.9 writes them.

    A station can report longer rows. DJI Home 1.7.5 keeps a price after the
    ten schedule bytes; what else a station stores there is not known, so
    those bytes are carried and never interpreted:

    - A period the station already reports is written back as the row it
      reported, byte for byte. Periods are matched by their decoded type, days
      and times, because editors and automations pass whole schedules without
      row positions. Of a period the station reports more than once, the first
      row is used.
    - Any other period is new or changed. It is written as the ten schedule
      bytes followed by zero bytes, up to the longest row the station reports.
    - On a station whose rows all have ten bytes there is nothing to carry:
      rows are encoded from their fields, as before.

    ``row_size`` is the row length to use when the fresh list has no row to
    take it from. Without it, such a station gets ten-byte rows.
    """
    rows = time_period_rows(current_value) if current_value is not None else []
    size = max(
        (len(row) for _, row in rows), default=row_size or TIME_PERIOD_ROW_SIZE
    )
    reported: dict[tuple[object, ...], bytes] = {}
    for identity, row in rows:
        reported.setdefault(identity, row)
    value = bytearray()
    for period in normalize_time_periods(periods):
        days = period["days"]
        mask = sum(
            1 << index for index, day in enumerate(TIME_PERIOD_DAYS) if day in days
        )
        start = _time_period_minutes(period["start"])
        end = _time_period_minutes(period["end"])
        row = bytes((1 if period["type"] == "peak" else 2, 1 if mask == 0x7F else 2))
        row += mask.to_bytes(4, "little")
        row += bytes((*divmod(start, 60), *divmod(end, 60)))
        kept = reported.get(_time_period_identity(period))
        if kept is None:
            row = row.ljust(size, b"\x00")
        elif size > TIME_PERIOD_ROW_SIZE:
            row = kept
        value += TIME_PERIODS_KEY.to_bytes(2, "little")
        value += len(row).to_bytes(2, "little") + row
    # Ten-byte rows go with the client rules record of DJI Home 1.6.9, which
    # writes them. Longer rows go with the record captured with DJI Home 1.7.1:
    # 1.7.5 sends it with its fourteen-byte rows, which hold a price. No DJI Home
    # version is known to write rows longer than that. The station's row length
    # decides, also when no row or only ten-byte rows are written.
    rules = _SET_STATE_RULES_1_7_1 if size > TIME_PERIOD_ROW_SIZE else _SET_STATE_RULES
    payload = build_keyed_set_payload(
        [(TIME_PERIODS_KEY, bytes(value)), rules], timestamp_ms=timestamp_ms
    )
    if len(payload) > _TIME_PERIODS_MAX_PAYLOAD:
        raise ProtocolError("time periods do not fit in one write to the station")
    return payload


def build_ac_set_payload(
    enabled: bool,
    *,
    current_value: str | bytes | None = None,
    full_list: bool = True,
    timestamp_ms: int | None = None,
) -> bytes:
    """Build the AC SET, preserving other reported switches when supplied."""
    if type(enabled) is not bool:
        raise ProtocolError("AC enabled state must be a boolean")
    state = 0x01 if enabled else 0x02
    if current_value is None:
        value = bytes((0x0D, 0x00, 0x03, 0x00, 0x02, 0x01, state))
    else:
        value = _accessory_snapshot(current_value)
        rows = parse_power_switches(value)
        index = next(
            (
                index
                for index, row in enumerate(rows)
                if (row["type"], row["seq"]) == (2, 1)
            ),
            None,
        )
        if index is None or rows[index]["sw"] not in (1, 2):
            raise ProtocolError("current snapshot has no valid AC main-output switch")
        value = _replace_accessory_row(
            value, POWER_SWITCH_KEY, index, 2, bytes((state,))
        )
        if not full_list:
            value = _single_port_switch_row(value, index)
    return build_keyed_set_payload(
        [(POWER_SWITCH_KEY, value), _SET_STATE_RULES], timestamp_ms=timestamp_ms
    )


def _parse_display_settings(value: bytes) -> dict[str, int]:
    values = _DISPLAY_TIMEOUTS.unpack_from(value)
    return dict(zip(_DISPLAY_TIMEOUT_FIELDS, values, strict=True))


def build_display_setting_payload(
    snapshot: str, field: str, option: str, *, timestamp_ms: int | None = None
) -> bytes:
    """Change one field in an exact 13-byte Power 1000 V2 settings snapshot."""
    options = DISPLAY_SETTING_OPTIONS.get(field, {})
    if option not in options:
        raise ProtocolError("unsupported display or timeout setting")
    try:
        current = bytes.fromhex(snapshot)
    except ValueError as error:
        raise ProtocolError("invalid display settings snapshot") from error
    if len(current) != _DISPLAY_SETTINGS_SIZE:
        raise ProtocolError("station omitted complete display settings")
    values = _parse_display_settings(current)
    values[field] = options[option]
    record = _DISPLAY_TIMEOUTS.pack(*(values[name] for name in _DISPLAY_TIMEOUT_FIELDS))
    record += current[_DISPLAY_TIMEOUTS.size:]
    return build_keyed_set_payload(
        [
            (DISPLAY_SETTINGS_KEY, record),
            _SET_STATE_RULES_1_7_1,
        ],
        timestamp_ms=timestamp_ms,
    )


def _accessory_snapshot(current_value: str | bytes) -> bytes:
    """Read a complete snapshot without replacing unavailable state with defaults."""
    try:
        if isinstance(current_value, str):
            return bytes.fromhex(current_value)
        if isinstance(current_value, bytes):
            return current_value
    except ValueError as error:
        raise ProtocolError("accessory state is not valid hex") from error
    raise ProtocolError("accessory state must be bytes or a hex string")


def _validate_sdc_identity(interface_type: int, seq: int) -> None:
    if type(interface_type) is not int or interface_type not in (5, 6):
        raise ProtocolError("accessory controls require an SDC or SDC Lite interface")
    if type(seq) is not int or not 0 <= seq <= 255:
        raise ProtocolError("accessory sequence must be a reported byte")


def _replace_accessory_row(
    value: bytes, key: int, index: int, offset: int, replacement: bytes
) -> bytes:
    """Use app SET tags while preserving every row body and its extended tail."""
    output = bytearray()
    for row_index, record in enumerate(parse_tlvs(value, strict=True)):
        row = bytearray(record.value)
        if row_index == index:
            row[offset : offset + len(replacement)] = replacement
        output += key.to_bytes(2, "little") + len(row).to_bytes(2, "little") + row
    return bytes(output)


def _car_charger_raw(value: object, scale: int) -> int:
    """Convert whole watts, or volts to the station's 0.01 V units."""
    if scale == 1:
        if type(value) is not int:
            raise ProtocolError("car-charger power must be a whole number of watts")
        return value
    if type(value) not in (int, float):
        raise ProtocolError("car-charger voltage must be a finite number")
    try:
        scaled = Decimal(str(value)) * scale
        if not scaled.is_finite() or scaled != scaled.to_integral_value():
            raise ProtocolError("car-charger voltage must use 0.01 V increments")
        return int(scaled)
    except InvalidOperation as error:
        raise ProtocolError("car-charger voltage is invalid") from error


def _car_charger_number(
    row: dict[str, int], field: str, value: int, auto_threshold: bool | None
) -> None:
    if row["sw"] != 1:
        raise ProtocolError("enable the car charger before editing its settings")
    if field not in car_charger_numbers(row["mode"], auto_threshold):
        raise ProtocolError("the car charger's current mode does not use this setting")
    minimum, maximum, current = (row[f"{field}_{part}"] for part in ("low", "up", "v"))
    if maximum == 0 or not minimum <= current <= maximum:
        raise ProtocolError("car charger reported invalid control bounds or setpoint")
    if not minimum <= value <= maximum:
        raise ProtocolError("value is outside the car charger's reported bounds")


def build_car_charger_set_payload(
    current_value: str | bytes,
    interface_type: int,
    seq: int,
    accessory_type: int,
    *,
    enabled: bool | None = None,
    mode: int | None = None,
    auto_threshold: bool | None = None,
    timestamp_ms: int | None = None,
    **numbers: float | None,
) -> bytes:
    """Edit one reported car-charger setting and preserve the complete list.

    ``numbers`` takes a ``CAR_CHARGER_NUMBERS`` keyword. ``auto_threshold`` is
    the station's Auto layout rule, which decides the voltages Auto mode uses.
    """
    _validate_sdc_identity(interface_type, seq)
    if (
        type(accessory_type) is not int
        or accessory_type not in CAR_CHARGER_TYPES | {CAR_POWER_OUTLET_CABLE}
    ):
        raise ProtocolError("car-charger controls require a supported accessory")
    if unknown := sorted(numbers.keys() - CAR_CHARGER_NUMBERS.keys()):
        raise ProtocolError(f"unknown car-charger setting {unknown[0]}")
    numbers = {name: value for name, value in numbers.items() if value is not None}
    if sum(setting is not None for setting in (enabled, mode)) + len(numbers) != 1:
        raise ProtocolError("change exactly one car-charger setting at a time")
    cable = accessory_type == CAR_POWER_OUTLET_CABLE
    if cable and numbers.keys() != {"recharge_power_w"}:
        raise ProtocolError("the car power outlet cable only supports recharge power")
    value = _accessory_snapshot(current_value)
    rows = parse_car_chargers(value)
    index = next(
        (
            index
            for index, row in enumerate(rows)
            if (row["interface_type"], row["seq"], row["type"])
            == (interface_type, seq, accessory_type)
        ),
        None,
    )
    if index is None:
        raise ProtocolError("car charger is absent from the current snapshot")
    row = rows[index]
    if row["sw"] not in (1, 2) or row["mode"] not in (1, 2, 3):
        raise ProtocolError("car charger reported an unknown switch state or mode")
    if enabled is not None:
        if type(enabled) is not bool:
            raise ProtocolError("car-charger enabled state must be a boolean")
        offset, replacement = 3, bytes((1 if enabled else 2,))
    elif mode is not None:
        if type(mode) is not int or mode not in (1, 2, 3):
            raise ProtocolError("car-charger mode must be Auto, Recharge, or Charge")
        if row["sw"] != 1:
            raise ProtocolError("enable the car charger before changing its mode")
        offset, replacement = 4, bytes((mode,))
    else:
        ((name, number),) = numbers.items()
        field, scale = CAR_CHARGER_NUMBERS[name]
        raw = _car_charger_raw(number, scale)
        _car_charger_number(row, field, raw, auto_threshold)
        # Each field's setting follows its maximum and minimum.
        offset = 5 + _CAR_CHARGER_FIELDS.index(field) * 12 + 8
        replacement = raw.to_bytes(4, "little")
    updated = _replace_accessory_row(
        value, CAR_CHARGERS_KEY, index, offset, replacement
    )
    rules = _SET_STATE_RULES_1_7_1 if cable else _SET_STATE_RULES
    return build_keyed_set_payload(
        [(CAR_CHARGERS_KEY, updated), rules],
        timestamp_ms=timestamp_ms,
    )


def _build_port_switch_set_payload(
    current_value: str | bytes,
    interface_type: int,
    seq: int,
    enabled: bool,
    label: str,
    timestamp_ms: int | None,
    full_list: bool = True,
) -> bytes:
    """Edit one explicitly reported port switch without inventing a row."""
    if type(enabled) is not bool:
        raise ProtocolError(f"{label} enabled state must be a boolean")
    value = _accessory_snapshot(current_value)
    rows = parse_power_switches(value)
    index = next(
        (
            index
            for index, row in enumerate(rows)
            if (row["type"], row["seq"]) == (interface_type, seq)
        ),
        None,
    )
    if index is None:
        raise ProtocolError(f"{label} switch is absent from the current snapshot")
    if rows[index]["sw"] not in (1, 2):
        raise ProtocolError(f"{label} port reported an unknown switch state")
    updated = _replace_accessory_row(
        value, POWER_SWITCH_KEY, index, 2, bytes((1 if enabled else 2,))
    )
    if not full_list:
        updated = _single_port_switch_row(updated, index)
    return build_keyed_set_payload(
        [(POWER_SWITCH_KEY, updated), _SET_STATE_RULES], timestamp_ms=timestamp_ms
    )


def _single_port_switch_row(value: bytes, index: int) -> bytes:
    """Keep the edited row and its extension tail using the app's SET tag."""
    row = parse_tlvs(value, strict=True)[index].value
    return POWER_SWITCH_KEY.to_bytes(2, "little") + len(row).to_bytes(2, "little") + row


def build_port_switch_set_payload(
    current_value: str | bytes,
    interface_type: int,
    seq: int,
    enabled: bool,
    *,
    station_rules: list[int],
    timestamp_ms: int | None = None,
) -> bytes:
    """Edit an offered output using the station's rule-selected list scope.

    Callers must supply fresh switch and rules snapshots. An authoritative
    empty rules list permits AC and car outlets and selects a one-row SET.
    """
    if type(interface_type) is not int or interface_type not in (2, 3, 4, 5, 6, 7):
        raise ProtocolError("output controls require a supported port type")
    if type(seq) is not int or not 0 <= seq <= 255:
        raise ProtocolError("output port sequence must be a reported byte")
    if not isinstance(station_rules, list) or any(
        type(rule) is not int or rule < 0 for rule in station_rules
    ):
        raise ProtocolError("output controls require a valid station rules snapshot")
    if interface_type in (3, 4, 5, 6) and PORT_SWITCH_RULE not in station_rules:
        raise ProtocolError("the station does not offer USB or SDC output controls")
    return _build_port_switch_set_payload(
        current_value, interface_type, seq, enabled, "Output", timestamp_ms,
        full_list=FULL_LIST_PORT_WRITE_RULE in station_rules,
    )


def build_sdc_switch_set_payload(
    current_value: str | bytes,
    interface_type: int,
    seq: int,
    enabled: bool,
    *,
    full_list: bool = True,
    timestamp_ms: int | None = None,
) -> bytes:
    """Edit an explicitly reported SDC switch without inventing a port row."""
    _validate_sdc_identity(interface_type, seq)
    return _build_port_switch_set_payload(
        current_value, interface_type, seq, enabled, "SDC", timestamp_ms, full_list
    )


def build_usb_switch_set_payload(
    current_value: str | bytes,
    interface_type: int,
    seq: int,
    enabled: bool,
    *,
    full_list: bool = True,
    timestamp_ms: int | None = None,
) -> bytes:
    """Edit an explicitly reported USB-A or USB-C output switch."""
    if type(interface_type) is not int or interface_type not in (3, 4):
        raise ProtocolError("USB controls require a USB-A or USB-C interface")
    if type(seq) is not int or not 0 <= seq <= 255:
        raise ProtocolError("USB port sequence must be a reported byte")
    return _build_port_switch_set_payload(
        current_value, interface_type, seq, enabled, "USB", timestamp_ms, full_list
    )


def build_charge_limits_set_payload(
    current_value: str | bytes,
    discharge_limit: int,
    recharge_limit: int,
    *,
    reserve_value: str | bytes | None = None,
    timestamp_ms: int | None = None,
) -> bytes:
    """Set reported limits and re-clamp a present reserve, preserving other fields."""
    try:
        value = bytearray(
            bytes.fromhex(current_value)
            if isinstance(current_value, str)
            else current_value
        )
    except ValueError as error:
        raise ProtocolError("charge-limit state is not valid hex") from error
    limits = parse_charge_limits(value)
    for key, requested in (
        ("discharge_limit", discharge_limit), ("recharge_limit", recharge_limit)
    ):
        minimum, maximum = limits[f"{key}_min"], limits[f"{key}_max"]
        if type(requested) is not int or not minimum <= requested <= maximum:
            raise ProtocolError(
                f"{key.replace('_', ' ')} must be a whole percentage "
                f"between {minimum} and {maximum}"
            )
    if discharge_limit >= recharge_limit:
        raise ProtocolError("discharge limit must be lower than recharge limit")
    value[8:12] = recharge_limit.to_bytes(4, "little")
    value[20:24] = discharge_limit.to_bytes(4, "little")
    entries = [(CHARGE_LIMIT_KEY, bytes(value))]
    if reserve_value is not None:
        try:
            reserve = bytearray(
                bytes.fromhex(reserve_value)
                if isinstance(reserve_value, str) else reserve_value
            )
        except ValueError as error:
            raise ProtocolError("backup reserve state is not valid hex") from error
        if len(reserve) < 4:
            raise ProtocolError("backup reserve state must contain four bytes")
        percent = min(
            max(int.from_bytes(reserve[2:4], "little"),
                discharge_limit + ENERGY_RESERVE_MARGIN),
            recharge_limit,
        )
        reserve[2:4] = percent.to_bytes(2, "little")
        entries.append((ENERGY_STORAGE_KEY, bytes(reserve)))
    entries.append(_SET_STATE_RULES)
    return build_keyed_set_payload(
        entries, timestamp_ms=timestamp_ms
    )


def energy_reserve_bounds(
    discharge_limit: object, recharge_limit: object
) -> tuple[int, int] | None:
    """Return DJI Home's backup reserve range for the station's charge limits."""
    if type(discharge_limit) is not int or type(recharge_limit) is not int:
        return None
    minimum = discharge_limit + ENERGY_RESERVE_MARGIN
    if not 0 <= minimum <= recharge_limit <= 100:
        return None
    return minimum, recharge_limit


def build_energy_reserve_set_payload(
    current_value: str | bytes,
    *,
    enabled: bool | None = None,
    percent: int | None = None,
    bounds: tuple[int, int] | None = None,
    timestamp_ms: int | None = None,
) -> bytes:
    """Build a custom backup reserve SET, preserving availability and any tail.

    A level change requires the range derived from fresh charge limits, because
    the station stores any byte without checking it.
    """
    try:
        value = bytearray(
            bytes.fromhex(current_value)
            if isinstance(current_value, str)
            else current_value
        )
    except ValueError as error:
        raise ProtocolError("backup reserve state is not valid hex") from error
    if len(value) < 4:
        raise ProtocolError("backup reserve state must contain four bytes")
    if value[0] != 1:
        raise ProtocolError("the station does not offer a custom backup reserve")
    if enabled is None and percent is None:
        raise ProtocolError("no backup reserve change was requested")
    if enabled is None and value[1] not in (1, 2):
        raise ProtocolError("the station reported an unknown backup reserve state")
    if enabled is not None:
        value[1] = 1 if enabled else 2
    if percent is not None:
        if bounds is None:
            raise ProtocolError("the backup reserve range is unavailable")
        minimum, maximum = bounds
        if type(percent) is not int or not minimum <= percent <= maximum:
            raise ProtocolError(
                f"backup reserve must be a whole percentage from {minimum} to "
                f"{maximum}, above the discharge limit and within the recharge limit"
            )
        value[2:4] = percent.to_bytes(2, "little")
    return build_keyed_set_payload(
        [(ENERGY_STORAGE_KEY, bytes(value)), _SET_STATE_RULES],
        timestamp_ms=timestamp_ms,
    )


def _eco_mode_bytes(current_value: str | bytes) -> bytearray:
    """Copy the complete readback for a single-field eco-mode edit."""
    try:
        return bytearray(
            bytes.fromhex(current_value)
            if isinstance(current_value, str)
            else current_value
        )
    except ValueError as error:
        raise ProtocolError("eco-mode state is not valid hex") from error


def validate_time_periods_mode(
    current_value: str | bytes, *, clearing: bool = False
) -> None:
    """Require known Eco settings and retain periods while scheduling is active."""
    value = _eco_mode_bytes(current_value)
    if len(value) < 86:
        raise ProtocolError("eco-mode state must contain at least 86 bytes")
    if value[1] not in (0, 1, 2, 3):
        raise ProtocolError("station reported an unknown energy-optimization mode")
    if clearing and value[1] not in (0, 1):
        raise ProtocolError(
            "turn off Scheduled Periods or grid-tied operation in DJI Home "
            "before clearing all periods"
        )


def build_discharge_power_set_payload(
    current_value: str | bytes,
    watts: int,
    *,
    timestamp_ms: int | None = None,
) -> bytes:
    """Change only manual discharge watts in the complete eco-mode readback."""
    if type(watts) is not int:
        raise ProtocolError("discharge power must be a whole number of watts")
    value = _eco_mode_bytes(current_value)
    minimum, maximum, _ = _parse_manual_discharge_power(value)
    if not minimum <= watts <= maximum:
        raise ProtocolError(
            f"discharge power must be between {minimum} and {maximum} watts"
        )
    value[38:42] = watts.to_bytes(4, "little")
    return build_keyed_set_payload(
        [(ECO_MODE_KEY, bytes(value)), _SET_STATE_RULES], timestamp_ms=timestamp_ms
    )


def build_charge_power_set_payload(
    current_value: str | bytes,
    watts: int,
    *,
    minimum: int | None = None,
    timestamp_ms: int | None = None,
) -> bytes:
    """Change only manual charge watts in the complete eco-mode readback.

    ``minimum`` lowers the station's minimum; see ``_parse_manual_charge_power``.
    """
    if type(watts) is not int:
        raise ProtocolError("charge power must be a whole number of watts")
    value = _eco_mode_bytes(current_value)
    lowest, maximum, _ = _parse_manual_charge_power(value, minimum)
    if not lowest <= watts <= maximum:
        raise ProtocolError(
            f"charge power must be between {lowest} and {maximum} watts"
        )
    value[26:30] = watts.to_bytes(4, "little")
    return build_keyed_set_payload(
        [(ECO_MODE_KEY, bytes(value)), _SET_STATE_RULES], timestamp_ms=timestamp_ms
    )


def charge_power_readbacks(current_value: str | bytes, watts: int) -> frozenset[int]:
    """Return the recharge-power readbacks that confirm writing ``watts``.

    Below its own minimum, a Power 2000 kept charging at the written power but
    reported the midpoint of its range within seconds (1450 W for 600–2300 W).
    The rounding of an odd sum is unknown, so both neighbours are accepted.
    """
    value = _eco_mode_bytes(current_value)
    maximum = int.from_bytes(value[18:22], "little")
    minimum = int.from_bytes(value[22:26], "little")
    if watts >= minimum:
        return frozenset({watts})
    total = minimum + maximum
    return frozenset({watts, total // 2, (total + 1) // 2})


def with_charge_power(current_value: str | bytes, watts: int) -> str:
    """Return the eco-mode record with another manual recharge-power setting."""
    value = _eco_mode_bytes(current_value)
    value[26:30] = watts.to_bytes(4, "little")
    return value.hex()


def build_power_adjustment_set_payload(
    current_value: str | bytes,
    mode: str,
    *,
    timestamp_ms: int | None = None,
) -> bytes:
    """Change only Automatic/Manual adjustment in an existing Time of Use setup."""
    if mode not in ("Manual", "Automatic"):
        raise ProtocolError("power adjustment must be Manual or Automatic")
    value = _eco_mode_bytes(current_value)
    _parse_power_adjustment(value)
    if mode == "Automatic" and not _eco_meter_linked(value):
        raise ProtocolError(
            "link a smart meter in DJI Home before selecting Automatic"
        )
    value[17] = 1 if mode == "Automatic" else 2
    return build_keyed_set_payload(
        [(ECO_MODE_KEY, bytes(value)), _SET_STATE_RULES], timestamp_ms=timestamp_ms
    )


def build_energy_saver_mode_set_payload(
    current_value: str | bytes,
    mode: str,
    *,
    timestamp_ms: int | None = None,
) -> bytes:
    """Select an Energy Saver mode, changing only `mode` and `grid_mode`.

    As in DJI Home, any current mode can be replaced and leaving a grid-tied
    mode keeps `grid_mode`. A grid-tied mode needs a `grid_mode` that only DJI
    Home's grid-tied setup writes (2 or 3); Max Self-Consumption also needs a
    linked meter.
    """
    if mode not in ENERGY_SAVER_MODES:
        raise ProtocolError(
            "energy saver mode must be one of " + ", ".join(ENERGY_SAVER_MODES)
        )
    value = _eco_mode_bytes(current_value)
    if len(value) < 86:
        raise ProtocolError("eco-mode state must contain at least 86 bytes")
    if mode in GRID_TIED_MODES:
        if value[16] not in (2, 3):
            raise ProtocolError(
                "set up a grid-tied mode in DJI Home before selecting it here"
            )
        if mode == "self_consumption" and not _eco_meter_linked(value):
            raise ProtocolError(
                "link a smart meter in DJI Home before selecting "
                "Max Self-Consumption"
            )
        value[1] = 3
        value[16] = GRID_TIED_MODES.index(mode) + 2
    else:
        value[1] = ENERGY_SAVER_MODES.index(mode) + 1
    return build_keyed_set_payload(
        [(ECO_MODE_KEY, bytes(value)), _SET_STATE_RULES], timestamp_ms=timestamp_ms
    )


def build_auto_resume_set_payload(
    current_value: str | bytes,
    enabled: bool,
    *,
    timestamp_ms: int | None = None,
) -> bytes:
    """Change only Auto Resume in a record whose layout is known."""
    value = _eco_mode_bytes(current_value)
    offset = eco_tail_offset(value)
    if offset is None:
        raise ProtocolError("station reported an eco-mode record of unknown length")
    value[offset + 6] = 1 if enabled else 2
    return build_keyed_set_payload(
        [(ECO_MODE_KEY, bytes(value)), _SET_STATE_RULES], timestamp_ms=timestamp_ms
    )


# Scheduled Periods switches: Discharge During Peak, Charge During Off-Peak.
SCHEDULED_SWITCH_OFFSETS = {"peak_discharge": 2, "off_peak_charge": 3}


def build_scheduled_switch_set_payload(
    current_value: str | bytes,
    switch: str,
    enabled: bool,
    *,
    timestamp_ms: int | None = None,
) -> bytes:
    """Change only one Scheduled Periods switch, preserving the mode."""
    offset = SCHEDULED_SWITCH_OFFSETS.get(switch)
    if offset is None:
        raise ProtocolError("unknown Scheduled Periods switch")
    value = _eco_mode_bytes(current_value)
    if len(value) < 86:
        raise ProtocolError("eco-mode state must contain at least 86 bytes")
    value[offset] = 1 if enabled else 2
    return build_keyed_set_payload(
        [(ECO_MODE_KEY, bytes(value)), _SET_STATE_RULES], timestamp_ms=timestamp_ms
    )


def build_off_peak_charge_power_set_payload(
    current_value: str | bytes,
    watts: int,
    *,
    timestamp_ms: int | None = None,
) -> bytes:
    """Change only off-peak charging watts within the reported bounds."""
    if type(watts) is not int:
        raise ProtocolError("off-peak charging power must be a whole number of watts")
    value = _eco_mode_bytes(current_value)
    minimum, maximum, _ = _parse_off_peak_charge_power(value)
    if not minimum <= watts <= maximum:
        raise ProtocolError(
            f"off-peak charging power must be between {minimum} and {maximum} watts"
        )
    value[12:16] = watts.to_bytes(4, "little")
    return build_keyed_set_payload(
        [(ECO_MODE_KEY, bytes(value)), _SET_STATE_RULES], timestamp_ms=timestamp_ms
    )


def parse_set_ack(payload: bytes, expected_keys: Iterable[int]) -> None:
    """Validate every per-key status in a ``0x63`` response."""
    statuses = parse_keyed_values(payload)
    for key in expected_keys:
        value = statuses.get(key)
        if value is None:
            raise ProtocolError(f"SET acknowledgement omitted key 0x{key:02x}")
        if len(value) != 4:
            raise ProtocolError(f"SET acknowledgement for key 0x{key:02x} is malformed")
        status = int.from_bytes(value, "little")
        if status:
            raise ProtocolError(f"SET key 0x{key:02x} failed with status {status}")


MODEL_NAMES = {
    0x91: "DJI Power 1000",
    0x97: "DJI Power 1000 V2",
    0x98: "DJI Power 1000 Mini",
    0x94: "DJI Power 2000",
    0x9E: "DJI Power Auro 2000 Elite",
}
# Other DJI products, such as Romo vacuums, share the manufacturer ID.
POWER_MODEL_CODES = frozenset(MODEL_NAMES)
_UNMODELED_NAME = re.compile(r"DJI Power \(0x([0-9A-F]{2})\)")


# Advertised BLE name prefixes, for scanners (e.g. ESPHome proxies) that drop the
# manufacturer data. Only names seen on hardware are listed.
_NAME_PREFIXES = {
    "Power1000Mini-": "DJI Power 1000 Mini",
    "Power1000-": "DJI Power 1000",
}


def model_from_name(name: str | None) -> str | None:
    """Return the model for a known advertised BLE name, else None."""
    if not name:
        return None
    lowered = name.lower()
    for prefix, model in _NAME_PREFIXES.items():
        if lowered.startswith(prefix.lower()):
            return model
    return None


def resolve_model(model: str) -> str:
    """Rename a stored placeholder whose model code has since been named."""
    if match := _UNMODELED_NAME.fullmatch(model):
        return MODEL_NAMES.get(int(match[1], 16), model)
    return model


@dataclasses.dataclass(frozen=True, slots=True)
class AdvertisementInfo:
    """Decoded DJI manufacturer-specific scan-response data."""

    model_code: int
    model: str
    bound: bool
    mac: str | None


def parse_manufacturer_data(value: bytes) -> AdvertisementInfo:
    """Decode manufacturer data with or without the leading company id."""
    if value[:2] == b"\xaa\x08":
        value = value[2:]
    if len(value) < 2:
        raise ProtocolError("DJI manufacturer data is too short")
    model_code = value[0]
    mac = None
    if len(value) >= 9:
        mac = ":".join(f"{byte:02X}" for byte in value[3:9])
    return AdvertisementInfo(
        model_code=model_code,
        model=MODEL_NAMES.get(model_code, f"DJI Power (0x{model_code:02X})"),
        bound=bool(value[1] & 0x10),
        mac=mac,
    )


LIGHT_MODES = {1: "Off", 2: "On", 3: "SOS"}


def _record_bytes(value: str | bytes | None) -> bytes | None:
    try:
        return bytes.fromhex(value) if isinstance(value, str) else value
    except ValueError:
        return None


def parse_light(value: str | bytes | None) -> dict[str, int] | None:
    """Decode the 0x1B light record: mode, brightness maximum, minimum, brightness.

    Observed on the Power 1000 Mini: mode 1 off, 2 on, 3 SOS; bounds 100 and 10.
    """
    raw = _record_bytes(value)
    if raw is None or len(raw) != 4:
        return None
    mode, maximum, minimum, brightness = raw
    if (
        mode not in LIGHT_MODES
        or not 0 <= minimum < maximum <= 100
        or not minimum <= brightness <= maximum
    ):
        return None
    return {
        "mode": mode, "maximum": maximum, "minimum": minimum, "brightness": brightness,
    }


def build_light_set_payload(
    current: str | bytes | None,
    *,
    mode: int | None = None,
    brightness: int | None = None,
    timestamp_ms: int | None = None,
) -> bytes:
    """Change the light mode and/or brightness, keeping the other bytes."""
    light = parse_light(current)
    if light is None:
        raise ProtocolError("the station did not report a light setting")
    if mode is not None and mode not in LIGHT_MODES:
        raise ProtocolError("light mode must be off, on or SOS")
    if brightness is not None and not (
        light["minimum"] <= brightness <= light["maximum"]
    ):
        raise ProtocolError(
            f"light brightness must be {light['minimum']}-{light['maximum']}"
        )
    raw = bytearray(_record_bytes(current))
    if mode is not None:
        raw[0] = mode
    if brightness is not None:
        raw[3] = brightness
    return build_keyed_set_payload(
        [(LIGHT_KEY, bytes(raw)), _SET_STATE_RULES], timestamp_ms=timestamp_ms
    )


def parse_low_battery_alarm(value: str | bytes | None) -> bool | None:
    """Return whether the low-battery alarm is on, from the 0x21 record.

    Its three bytes are `available`, the switch (1 on, 2 off) and the margin: the
    alarm sounds at the discharge limit plus that many percent (5 on the Power
    1000 Mini). DJI Home offers the setting only while `available` is 1, so any
    other record is not offered here either. The margin is kept as reported.
    """
    raw = _record_bytes(value)
    if raw is None or len(raw) != 3 or raw[0] != 1 or raw[1] not in (1, 2):
        return None
    return raw[1] == 1


def build_low_battery_alarm_set_payload(
    current: str | bytes | None, enabled: bool, *, timestamp_ms: int | None = None
) -> bytes:
    """Switch the low-battery alarm, keeping the other two bytes."""
    if parse_low_battery_alarm(current) is None:
        raise ProtocolError("the station does not offer a low-battery alarm setting")
    raw = bytearray(_record_bytes(current))
    raw[1] = 1 if enabled else 2
    return build_keyed_set_payload(
        [(LOW_BATTERY_ALARM_KEY, bytes(raw)), _SET_STATE_RULES],
        timestamp_ms=timestamp_ms,
    )
