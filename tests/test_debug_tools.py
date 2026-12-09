"""Offline tests for public capture tooling and its sharing boundary."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import struct
import subprocess
import sys
import tempfile
import types
import unittest
import zipfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / "scripts" / "dji_power_debug.py"
SPEC = importlib.util.spec_from_file_location("dji_debug_test", SCRIPT)
assert SPEC and SPEC.loader
debug = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(debug)


def packet(payload=b"\x01\x00\x00\x00\x00", *, command=0x6A, response=True, sequence=7):
    return debug.duml.DumlPacket(
        0xAB if response else 2,
        2 if response else 0xAB,
        sequence,
        0x80 if response else 0x20,
        0x5A,
        command,
        payload,
    )


def gatt(data, *, direction="rx", connection=1, channel=0x38):
    return {
        "event": "gatt",
        "t": 1.0,
        "direction": direction,
        "connection": connection,
        "channel": channel,
        "data": data.hex(),
    }


def acl(data, *, handle=1, boundary=2):
    return b"\x02" + struct.pack("<HH", handle | (boundary << 12), len(data)) + data


def l2cap(data, *, cid=4, channel=0x38, opcode=0x1B):
    att = bytes((opcode,)) + struct.pack("<H", channel) + data
    return struct.pack("<HH", len(att), cid) + att


def snoop(*records):
    data = b"btsnoop\x00" + struct.pack(">II", 1, 1002)
    for index, (flags, body) in enumerate(records):
        data += struct.pack(">IIIIQ", len(body), len(body), flags, 0, 1000000 + index)
        data += body
    return io.BytesIO(data)


class DebugDecodeTests(unittest.TestCase):
    def test_summary_omits_identifiers_and_arbitrary_payloads(self):
        key = b"ab" * 16
        nonce = b"\x12\x34\x56\x78"
        address = "AA:BB:CC:DD:EE:FF"
        events = [
            {
                "event": "advertisement",
                "t": 0.0,
                "address": address,
                "name": "PRIVATE-STATION",
                "rssi": -60,
                "manufacturer_data": "971110aabbccddeeff",
            },
            gatt(packet(b"\x00", response=False).encode(), direction="tx"),
            gatt(packet(b"\x00" + nonce).encode()),
            gatt(
                packet(b"\x01" + nonce + key + b"\x00", response=False).encode(),
                direction="tx",
            ),
            gatt(packet(key + b"SERIAL", command=0x62).encode()),
        ]
        rows = list(debug.decode(iter(events)))
        self.assertEqual(rows[0]["station"], "station_1")
        self.assertEqual(rows[0]["model"], "DJI Power 1000 V2")
        self.assertTrue(rows[0]["bound"])
        self.assertEqual(rows[2]["stage"], "start_bind")
        self.assertEqual(rows[2]["status"], "00")
        self.assertTrue(rows[3]["payload_redacted"])
        output = json.dumps(rows)
        for sensitive in (
            address,
            "aabbccddeeff",
            "PRIVATE-STATION",
            key.decode(),
            key.hex(),
            nonce.hex(),
            "SERIAL",
        ):
            self.assertNotIn(sensitive, output)
        self.assertFalse(any("payload" in row for row in rows))

    def test_unknown_models_and_short_advertisements_remain_inspectable(self):
        for data, expected in (
            ("fe11", {"model": "DJI Power (0xFE)", "bound": True}),
            ("fe", {"malformed_advertisement": True}),
        ):
            with self.subTest(data=data):
                event = {
                    "event": "advertisement",
                    "t": 0.0,
                    "address": "AA:BB:CC:DD:EE:FF",
                    "rssi": -60,
                    "manufacturer_data": data,
                }
                summary = list(debug.decode(iter([event])))[0]
                for field, value in expected.items():
                    self.assertEqual(summary[field], value)
                self.assertNotIn("manufacturer_data", summary)
                raw = list(debug.decode(iter([event]), raw=True))[0]
                self.assertEqual(raw["manufacturer_data"], data)

    def test_unknown_commands_are_reported_without_a_payload_schema(self):
        frame = debug.duml.DumlPacket(0x30, 2, 7, 0x80, 0x7F, 0xFE, b"new-format")
        events = [gatt(frame.encode())]
        summary = list(debug.decode(iter(events)))[0]
        self.assertEqual(summary["command_set"], 0x7F)
        self.assertEqual(summary["command_id"], 0xFE)
        self.assertEqual(summary["payload_length"], len(frame.payload))
        self.assertNotIn("payload", summary)
        raw = list(debug.decode(iter(events), raw=True, command=0xFE))[0]
        self.assertEqual(raw["payload"], frame.payload.hex())

    def test_raw_mode_exposes_responses_but_suppresses_auth_credentials(self):
        request = packet(b"\x01" + b"\x12" * 4 + b"ab" * 16 + b"\x00", response=False)
        reply = packet()
        rows = list(
            debug.decode(
                iter([gatt(request.encode(), direction="tx"), gatt(reply.encode())]),
                raw=True,
            )
        )
        self.assertNotIn("payload", rows[0])
        self.assertTrue(rows[0]["payload_redacted"])
        self.assertEqual(rows[1]["payload"], "0100000000")

    def test_encrypted_auth_is_not_interpreted_as_plaintext(self):
        request = replace(packet(b"\x01" * 16, response=False), flags=0x26)
        reply = replace(packet(b"\xa9" * 16), flags=0x86)
        rows = list(
            debug.decode(
                iter([gatt(request.encode(), direction="tx"), gatt(reply.encode())]),
                raw=True,
            )
        )
        self.assertEqual(rows[0]["stage"], "encrypted")
        self.assertTrue(rows[0]["payload_redacted"])
        self.assertNotIn("payload", rows[0])
        self.assertEqual(rows[1]["stage"], "encrypted")
        self.assertEqual(rows[1]["status"], "encrypted")
        self.assertEqual(rows[1]["payload_length"], 16)

    def test_fragmented_gatt_values_and_command_filter(self):
        first = packet(command=0x61).encode()
        second = packet(b"alarm", command=0x66).encode()
        events = [gatt(first[:8]), gatt(first[8:] + second)]
        rows = list(debug.decode(iter(events), raw=True, command=0x66))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["payload"], b"alarm".hex())

    def test_streams_are_separate_per_connection_direction_and_characteristic(self):
        value = packet().encode()
        events = [
            gatt(value[:8]),
            gatt(value[8:], connection=2),
            gatt(value[8:], channel=0x99),
            gatt(value[8:], direction="tx"),
            gatt(value[8:]),
        ]
        rows = list(debug.decode(iter(events)))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["direction"], "rx")
        self.assertEqual(rows[0]["status"], "01")

    def test_handle_reuse_discards_partial_frames_and_request_history(self):
        value = packet().encode()
        events = [
            gatt(packet(b"\x00", response=False).encode(), direction="tx"),
            gatt(value[:8]),
            {"event": "reset", "t": 2.0, "connection": 1},
            gatt(value[8:]),
            gatt(value),
        ]
        rows = list(debug.decode(iter(events)))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["stage"], "unknown")
        self.assertNotEqual(rows[0]["link"], rows[1]["link"])

    def test_btsnoop_reassembles_interleaved_acl_fragments_and_att_values(self):
        value = packet().encode()
        first = l2cap(value[:8])
        source = snoop(
            (1, acl(first[:6])),
            (1, acl(l2cap(value), handle=2)),
            (1, acl(first[6:], boundary=1)),
            (1, acl(l2cap(value[8:]))),
        )
        rows = list(debug.decode(debug.read_btsnoop(source)))
        self.assertEqual(len(rows), 2)
        self.assertNotEqual(rows[0]["link"], rows[1]["link"])
        self.assertTrue(all(row["status"] == "01" for row in rows))

    def test_btsnoop_ignores_other_channels_and_bad_crc(self):
        value = packet().encode()
        bad = value[:-1] + bytes((value[-1] ^ 1,))
        source = snoop(
            (1, acl(l2cap(value, cid=5))),
            (1, acl(l2cap(bad + value))),
        )
        self.assertEqual(len(list(debug.decode(debug.read_btsnoop(source)))), 1)

    def test_btsnoop_disconnect_clears_partial_acl(self):
        value = l2cap(packet().encode())
        source = snoop(
            (1, acl(value[:8])),
            (1, b"\x04\x05\x04\x00\x01\x00\x13"),
            (1, acl(value[8:], boundary=1)),
            (1, acl(value)),
        )
        self.assertEqual(len(list(debug.decode(debug.read_btsnoop(source)))), 1)

    def test_invalid_and_truncated_snoop_fail_explicitly(self):
        valid = snoop((1, acl(l2cap(packet().encode())))).getvalue()
        for value in (b"invalid", valid[:20], valid[:-1]):
            with self.subTest(length=len(value)), self.assertRaises(ValueError):
                list(debug.read_btsnoop(io.BytesIO(value)))

    def test_recorder_retains_raw_notification_chunks_but_not_sent_key(self):
        stream = io.StringIO()
        recorder = debug.Recorder(stream, "capture")
        recorder.gatt("tx", packet(b"\x00", response=False).encode())
        recorder.gatt("rx", packet().encode())
        recorder.gatt(
            "tx",
            packet(
                b"\x01" + b"\x12" * 4 + b"ab" * 16 + b"\x00", response=False
            ).encode(),
        )
        text = stream.getvalue()
        self.assertNotIn((b"ab" * 16).hex(), text)
        events = [json.loads(line) for line in text.splitlines()]
        self.assertEqual(events[2]["data"], packet().encode().hex())
        rows = list(debug.decode(iter(events), raw=True))
        self.assertEqual(rows[2]["payload_length"], 38)
        self.assertTrue(rows[2]["payload_redacted"])

    def test_output_is_private_and_existing_files_are_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "capture.jsonl"
            with debug.private_output(path) as stream:
                stream.write("existing evidence")
            with self.assertRaises(FileExistsError):
                debug.private_output(path)
            self.assertEqual(path.read_text(), "existing evidence")
            if os.name == "posix":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_decode_cli_works_offline_outside_repository(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "capture.jsonl"
            with path.open("w") as stream:
                debug.Recorder(stream, "capture").gatt("rx", packet().encode())
            result = subprocess.run(
                [sys.executable, "-I", str(SCRIPT), "decode", str(path)],
                cwd=directory,
                text=True,
                capture_output=True,
                check=True,
            )
        row = json.loads(result.stdout)
        self.assertEqual(row["status"], "01")
        self.assertNotIn("payload", row)


class DebugPairKeyTests(unittest.TestCase):
    KEY = b"ab" * 16
    KEY_TWO = b"cd" * 16
    NONCE = b"\x12\x34\x56\x78"

    def op1(self, *, key=None, encrypted=False, sequence=7):
        payload = b"\x01" + self.NONCE + (key or self.KEY) + b"\x00"
        flags = 0x20
        if encrypted:
            payload = debug.duml.encrypt_power_1000_payload(payload)
            flags = 0x26
        return debug.duml.DumlPacket(2, 0xAB, sequence, flags, 0x5A, 0x6A, payload)

    @staticmethod
    def auth_reply(*, status=0, encrypted=False, sequence=7):
        payload = bytes((status, 0, 0, 0, 0))
        flags = 0x80
        if encrypted:
            payload = debug.duml.encrypt_power_1000_payload(payload)
            flags = 0x86
        return debug.duml.DumlPacket(0xAB, 2, sequence, flags, 0x5A, 0x6A, payload)

    @staticmethod
    def le_connect(address, *, handle=1, subevent=0x0A, status=0):
        raw_addr = bytes(reversed(bytes.fromhex(address.replace(":", ""))))
        body = (
            bytes((subevent, status))
            + struct.pack("<H", handle)
            + bytes((0, 0))
            + raw_addr
            + b"\x00" * 12
        )
        return bytes((0x04, 0x3E, len(body))) + body

    @staticmethod
    def write_record(frame, *, handle=1, channel=0x38, opcode=0x52):
        att = bytes((opcode,)) + struct.pack("<H", channel) + frame
        return 0, acl(struct.pack("<HH", len(att), 4) + att, handle=handle)

    @staticmethod
    def notify_record(frame, *, handle=1, channel=0x38):
        return 1, acl(l2cap(frame, channel=channel), handle=handle)

    def test_recovers_plaintext_key_from_app_reconnect(self):
        events = [gatt(self.op1().encode(), direction="tx")]
        self.assertEqual(debug.find_pair_key(iter(events)), self.KEY.decode())

    def test_recovers_encrypted_original_power_1000_key(self):
        events = [
            gatt(self.op1(encrypted=True).encode(), direction="tx"),
            gatt(self.auth_reply(encrypted=True).encode(), direction="rx"),
        ]
        found = debug.find_pair_keys(iter(events))
        self.assertEqual(found, [debug.RecoveredPairKey(self.KEY.decode(), None, True)])

    def test_reassembles_fragmented_request_and_ignores_responses(self):
        value = self.op1().encode()
        events = [
            gatt(packet(self.KEY, command=0x62).encode()),
            gatt(value[:9], direction="tx"),
            gatt(value[9:], direction="tx"),
        ]
        self.assertEqual(debug.find_pair_key(iter(events)), self.KEY.decode())

    def test_recovers_key_and_address_from_btsnoop_write(self):
        for subevent in (0x01, 0x0A, 0x29):
            with self.subTest(subevent=subevent):
                conn = self.le_connect("AA:BB:CC:DD:EE:FF", handle=4, subevent=subevent)
                source = snoop(
                    (1, self.le_connect("00:00:00:00:00:00", handle=0, status=2)),
                    (1, conn),
                    self.write_record(self.op1().encode(), handle=4),
                    self.notify_record(self.auth_reply().encode(), handle=4),
                )
                found = debug.find_pair_keys(debug.read_btsnoop(source))
                self.assertEqual(
                    found,
                    [
                        debug.RecoveredPairKey(
                            self.KEY.decode(), "AA:BB:CC:DD:EE:FF", True
                        )
                    ],
                )
                # Default decode summary still omits peer addresses.
                source.seek(0)
                output = json.dumps(list(debug.decode(debug.read_btsnoop(source))))
                self.assertNotIn("AA:BB:CC:DD:EE:FF", output)

    def test_prefers_latest_accepted_key_when_station_is_repaired(self):
        source = snoop(
            (1, self.le_connect("AA:BB:CC:DD:EE:FF", handle=2)),
            self.write_record(self.op1(key=self.KEY, sequence=1).encode(), handle=2),
            self.notify_record(self.auth_reply(sequence=1).encode(), handle=2),
            (1, self.le_connect("AA:BB:CC:DD:EE:FF", handle=4)),
            self.write_record(
                self.op1(key=self.KEY_TWO, sequence=2).encode(), handle=4
            ),
            self.notify_record(self.auth_reply(sequence=2).encode(), handle=4),
        )
        found = debug.find_pair_keys(debug.read_btsnoop(source))
        self.assertEqual(
            found,
            [
                debug.RecoveredPairKey(
                    self.KEY_TWO.decode(), "AA:BB:CC:DD:EE:FF", True
                )
            ],
        )

    def test_prefers_accepted_key_over_rejected_attempt(self):
        reset = {
            "event": "reset",
            "connection": 1,
            "t": 0.0,
            "address": "AA:BB:CC:DD:EE:FF",
        }
        events = [
            reset,
            gatt(self.op1(key=self.KEY, sequence=1).encode(), direction="tx"),
            gatt(self.auth_reply(status=2, sequence=1).encode(), direction="rx"),
            gatt(self.op1(key=self.KEY_TWO, sequence=2).encode(), direction="tx"),
            gatt(self.auth_reply(status=0, sequence=2).encode(), direction="rx"),
        ]
        found = debug.find_pair_keys(iter(events))
        self.assertEqual(
            found,
            [
                debug.RecoveredPairKey(
                    self.KEY_TWO.decode(), "AA:BB:CC:DD:EE:FF", True
                )
            ],
        )

    def test_recovers_multiple_stations_with_addresses(self):
        source = snoop(
            (1, self.le_connect("AA:BB:CC:DD:EE:01", handle=2)),
            self.write_record(self.op1(key=self.KEY, sequence=1).encode(), handle=2),
            self.notify_record(self.auth_reply(sequence=1).encode(), handle=2),
            (1, self.le_connect("AA:BB:CC:DD:EE:02", handle=3)),
            self.write_record(
                self.op1(key=self.KEY_TWO, sequence=2).encode(), handle=3
            ),
            self.notify_record(self.auth_reply(sequence=2).encode(), handle=3),
        )
        found = debug.find_pair_keys(debug.read_btsnoop(source))
        self.assertEqual(
            found,
            [
                debug.RecoveredPairKey(self.KEY.decode(), "AA:BB:CC:DD:EE:01", True),
                debug.RecoveredPairKey(
                    self.KEY_TWO.decode(), "AA:BB:CC:DD:EE:02", True
                ),
            ],
        )

    def test_rejects_shifted_hex_inside_nonce_and_unknown_encryption(self):
        # ASCII-hex nonce plus bad key tail must not return a shifted slice.
        malformed = b"\x01" + b"1234" + b"a" * 31 + b"Z" + b"\x00"
        self.assertIsNone(debug._pair_key_in_payload(malformed))
        unknown_enc = debug.duml.DumlPacket(
            2, 0xAB, 7, 0x21, 0x5A, 0x6A, b"\x01" * 38
        )
        self.assertEqual(
            debug.find_pair_keys(iter([gatt(unknown_enc.encode(), direction="tx")])), []
        )

    def test_missing_cryptography_reports_clear_error_for_power_1000(self):
        events = [gatt(self.op1(encrypted=True).encode(), direction="tx")]
        with (
            patch.object(
                debug.duml,
                "decrypt_power_1000_payload",
                side_effect=ModuleNotFoundError("No module named 'cryptography'"),
            ),
            self.assertRaisesRegex(RuntimeError, "Power 1000.*cryptography"),
        ):
            debug.find_pair_keys(iter(events))

    def test_reads_android_bugreport_zip_with_rotated_logs(self):
        older = snoop(
            (1, self.le_connect("AA:BB:CC:DD:EE:FF", handle=2)),
            self.write_record(self.op1(key=self.KEY, sequence=1).encode(), handle=2),
            self.notify_record(self.auth_reply(sequence=1).encode(), handle=2),
        ).getvalue()
        newer = snoop(
            (1, self.le_connect("AA:BB:CC:DD:EE:FF", handle=2)),
            self.write_record(
                self.op1(key=self.KEY_TWO, sequence=2).encode(), handle=2
            ),
            self.notify_record(self.auth_reply(sequence=2).encode(), handle=2),
        ).getvalue()
        with tempfile.TemporaryDirectory() as directory:
            zip_path = Path(directory) / "bugreport-test.zip"
            with zipfile.ZipFile(zip_path, "w") as archive:
                # Write current before .last to verify order ignores zip order.
                archive.writestr("FS/data/misc/bluetooth/logs/btsnoop_hci.log", newer)
                archive.writestr(
                    "FS/data/misc/bluetooth/logs/btsnoop_hci.log.last", older
                )
            found = debug.find_pair_keys(debug.read_capture(zip_path))
            self.assertEqual(
                found,
                [
                    debug.RecoveredPairKey(
                        self.KEY_TWO.decode(), "AA:BB:CC:DD:EE:FF", True
                    )
                ],
            )

            empty_zip = Path(directory) / "bugreport-empty.zip"
            with zipfile.ZipFile(empty_zip, "w") as archive:
                archive.writestr("bugreport.txt", "no btsnoop here")
            with self.assertRaisesRegex(ValueError, "No Bluetooth HCI snoop log"):
                list(debug.read_capture(empty_zip))

    def test_reads_vendor_named_snoop_logs_in_bugreport_zip(self):
        # Some phones also write snoop logs as BT_HCI_*.cfa beside btsnoop_hci.log;
        # selection must follow the btsnoop header, not the file name.
        keyed = snoop(
            (1, self.le_connect("AA:BB:CC:DD:EE:FF", handle=2)),
            self.write_record(self.op1(sequence=1).encode(), handle=2),
            self.notify_record(self.auth_reply(sequence=1).encode(), handle=2),
        ).getvalue()
        logs = "FS/data/misc/bluetooth/logs/"
        with tempfile.TemporaryDirectory() as directory:
            zip_path = Path(directory) / "bugreport-vendor.zip"
            with zipfile.ZipFile(zip_path, "w") as archive:
                archive.writestr(logs + "btsnoop_hci.log", snoop().getvalue())
                archive.writestr(logs + "BT_HCI_2026_0530_011425.cfa", keyed)
                archive.writestr(
                    logs + "BT_HCI_2026_0530_120236.cfa.curf", snoop().getvalue()
                )
                archive.writestr(logs + "BT_HCI_notes.cfa", b"not a btsnoop log file")
            found = debug.find_pair_keys(debug.read_capture(zip_path))
        self.assertEqual(
            found,
            [debug.RecoveredPairKey(self.KEY.decode(), "AA:BB:CC:DD:EE:FF", True)],
        )

    def test_bugreport_zip_orders_by_mtime_before_last_suffix(self):
        older = snoop(
            (1, self.le_connect("AA:BB:CC:DD:EE:FF", handle=2)),
            self.write_record(self.op1(key=self.KEY, sequence=1).encode(), handle=2),
            self.notify_record(self.auth_reply(sequence=1).encode(), handle=2),
        ).getvalue()
        newer = snoop(
            (1, self.le_connect("AA:BB:CC:DD:EE:FF", handle=2)),
            self.write_record(
                self.op1(key=self.KEY_TWO, sequence=2).encode(), handle=2
            ),
            self.notify_record(self.auth_reply(sequence=2).encode(), handle=2),
        ).getvalue()
        logs = "FS/data/misc/bluetooth/logs/"
        with tempfile.TemporaryDirectory() as directory:
            zip_path = Path(directory) / "bugreport-mtime.zip"
            with zipfile.ZipFile(zip_path, "w") as archive:
                old_info = zipfile.ZipInfo(
                    logs + "BT_HCI_2026_0529_010000.cfa", (2026, 5, 29, 1, 0, 0)
                )
                new_info = zipfile.ZipInfo(
                    logs + "btsnoop_hci.log.last", (2026, 5, 30, 12, 0, 0)
                )
                archive.writestr(new_info, newer)
                archive.writestr(old_info, older)
            found = debug.find_pair_keys(debug.read_capture(zip_path))
        self.assertEqual(
            found,
            [debug.RecoveredPairKey(self.KEY_TWO.decode(), "AA:BB:CC:DD:EE:FF", True)],
        )

    def test_capture_made_by_this_tool_never_contains_the_key(self):
        stream = io.StringIO()
        recorder = debug.Recorder(stream, "capture")
        recorder.gatt("tx", self.op1().encode())
        events = [json.loads(line) for line in stream.getvalue().splitlines()]
        self.assertIsNone(debug.find_pair_key(iter(events)))

    def test_absent_key_returns_none(self):
        events = [
            gatt(packet().encode()),
            gatt(self.op1().encode()),  # a station response, not the app's write
        ]
        self.assertIsNone(debug.find_pair_key(iter(events)))

    def test_cli_prints_key_address_and_warning_offline(self):
        data = snoop(
            (1, self.le_connect("AA:BB:CC:DD:EE:FF", handle=2)),
            self.write_record(self.op1().encode(), handle=2),
            self.notify_record(self.auth_reply(status=0).encode(), handle=2),
        ).getvalue()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bugreport-device.zip"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("FS/data/misc/bluetooth/logs/btsnoop_hci.log", data)
            result = subprocess.run(
                [sys.executable, "-I", str(SCRIPT), "pair-key", str(path)],
                cwd=directory,
                text=True,
                capture_output=True,
                check=True,
            )
        self.assertEqual(result.stdout.strip(), self.KEY.decode())
        self.assertIn("AA:BB:CC:DD:EE:FF", result.stderr)
        self.assertIn("password", result.stderr)

    def test_cli_lists_multiple_stations_and_warns_on_rejection(self):
        multi = snoop(
            (1, self.le_connect("AA:BB:CC:DD:EE:01", handle=2)),
            self.write_record(self.op1(key=self.KEY, sequence=1).encode(), handle=2),
            self.notify_record(self.auth_reply(sequence=1).encode(), handle=2),
            (1, self.le_connect("AA:BB:CC:DD:EE:02", handle=3)),
            self.write_record(
                self.op1(key=self.KEY_TWO, sequence=2).encode(), handle=3
            ),
            self.notify_record(
                self.auth_reply(status=2, sequence=2).encode(), handle=3
            ),
        ).getvalue()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "btsnoop_hci.log"
            path.write_bytes(multi)
            result = subprocess.run(
                [sys.executable, "-I", str(SCRIPT), "pair-key", str(path)],
                cwd=directory,
                text=True,
                capture_output=True,
                check=True,
            )
        self.assertEqual(
            result.stdout.splitlines(),
            [
                f"AA:BB:CC:DD:EE:01  {self.KEY.decode()}",
                f"AA:BB:CC:DD:EE:02  {self.KEY_TWO.decode()}",
            ],
        )
        self.assertIn("Found 2 distinct keys", result.stderr)
        self.assertIn("rejected", result.stderr)

    def test_cli_reports_a_missing_key_without_crashing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "empty.log"
            path.write_bytes(b"btsnoop\x00" + struct.pack(">II", 1, 1002))
            result = subprocess.run(
                [sys.executable, "-I", str(SCRIPT), "pair-key", str(path)],
                cwd=directory,
                text=True,
                capture_output=True,
            )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn("No pair key found", result.stderr)


class DebugCaptureTests(unittest.IsolatedAsyncioTestCase):
    async def test_capture_passes_advertised_model_to_session(self):
        models = []

        class Device:
            def __init__(self, device, key, *, name, model):
                models.append(model)

            def add_disconnect_listener(self, callback):
                pass

            async def connect(self):
                pass

            async def disconnect(self):
                pass

        async def scan(args, recorder, *, advertisements):
            advertisements["address"] = bytes.fromhex("911110")
            return {"address": object()}

        args = types.SimpleNamespace(key_file=None, seconds=0.001)
        with (
            patch.object(
                debug.importlib,
                "import_module",
                return_value=types.SimpleNamespace(DjiPowerDevice=Device),
            ),
            patch.object(debug, "scan", scan),
            patch.object(debug.getpass, "getpass", return_value="ab" * 16),
        ):
            await debug.capture(args, debug.Recorder(io.StringIO(), "capture"))
        self.assertEqual(models, ["DJI Power 1000"])

    async def test_capture_reuses_real_session_auth_gets_and_cleanup(self):
        from .test_device import (
            ALTERNATE_GATT_LAYOUT,
            FakeGattService,
            FakeGattServices,
            device_module,
        )

        requests = []
        closed = []
        service = FakeGattService(*ALTERNATE_GATT_LAYOUT)
        notify = service.get_characteristic(ALTERNATE_GATT_LAYOUT[1])
        write = service.get_characteristic(ALTERNATE_GATT_LAYOUT[2])

        class Client:
            is_connected = True

            def __init__(self, device):
                self.device = device
                self.services = FakeGattServices(service)

            async def start_notify(self, uuid, callback):
                assert uuid is notify
                self.callback = callback

            async def stop_notify(self, uuid):
                pass

            async def disconnect(self):
                self.is_connected = False
                closed.append(True)

            async def write_gatt_char(self, uuid, data, *, response):
                assert uuid is write
                assert response is True
                request = debug.duml.DumlPacket.decode(data)
                requests.append(request)
                if request.command_id == 0x6A:
                    payload = b"\x00\x12\x34\x56\x78"
                else:
                    payload = b"\x00" * 4 + debug.duml.build_keyed_header(1)
                    self.device._report_event.set()
                reply = packet(
                    payload, command=request.command_id, sequence=request.sequence
                ).encode()
                self.callback(None, reply[:6])
                self.callback(None, reply[6:])

        class Device(device_module.DjiPowerDevice):
            async def _establish(self):
                return Client(self)

        stream = io.StringIO()
        args = types.SimpleNamespace(key_file=None, seconds=0.001)
        with (
            patch.object(
                debug.importlib,
                "import_module",
                return_value=types.SimpleNamespace(DjiPowerDevice=Device),
            ),
            patch.object(
                debug,
                "scan",
                AsyncMock(
                    return_value={
                        "address": types.SimpleNamespace(address="AA:BB:CC:DD:EE:FF")
                    }
                ),
            ),
            patch.object(debug.getpass, "getpass", return_value="ab" * 16),
        ):
            await debug.capture(args, debug.Recorder(stream, "capture"))

        self.assertEqual(
            [request.command_id for request in requests], [0x6A, 0x6A, 0x60]
        )
        self.assertEqual(
            requests[1].payload, b"\x01\x12\x34\x56\x78" + b"ab" * 16 + b"\x00"
        )
        self.assertEqual(closed, [True])
        self.assertNotIn((b"ab" * 16).hex(), stream.getvalue())
        rows = list(
            debug.decode(
                iter(json.loads(line) for line in stream.getvalue().splitlines())
            )
        )
        replies = [row for row in rows if row.get("direction") == "rx"]
        self.assertEqual(replies[1]["stage"], "check_secret_key")
        self.assertEqual(replies[1]["status"], "00")

    async def test_capture_preserves_rejection_and_disconnects_on_failure(self):
        disconnected = []

        class Client:
            async def write_gatt_char(self, uuid, data, *, response):
                pass

        class Device:
            def __init__(self, *args, **kwargs):
                pass

            def add_disconnect_listener(self, callback):
                pass

            async def _establish(self):
                return Client()

            def _on_notify(self, characteristic, chunk):
                pass

            async def connect(self):
                client = await self._establish()
                await client.write_gatt_char(
                    "uuid", packet(b"\x00", response=False).encode(), response=True
                )
                value = packet().encode()
                self._on_notify(None, value[:5])
                self._on_notify(None, value[5:])
                raise RuntimeError("authentication rejected")

            async def disconnect(self):
                disconnected.append(True)

        stream = io.StringIO()
        args = types.SimpleNamespace(key_file=None, seconds=1)
        with (
            patch.object(
                debug.importlib,
                "import_module",
                return_value=types.SimpleNamespace(DjiPowerDevice=Device),
            ),
            patch.object(debug, "scan", AsyncMock(return_value={"address": object()})),
            patch.object(debug.getpass, "getpass", return_value="ab" * 16),
            self.assertRaisesRegex(RuntimeError, "authentication rejected"),
        ):
            await debug.capture(args, debug.Recorder(stream, "capture"))
        self.assertEqual(disconnected, [True])
        rows = list(
            debug.decode(
                iter(json.loads(line) for line in stream.getvalue().splitlines()),
                raw=True,
            )
        )
        replies = [row for row in rows if row.get("direction") == "rx"]
        self.assertEqual(replies[0]["payload"], "0100000000")
        self.assertEqual(replies[0]["stage"], "start_bind")

    async def test_scan_filters_manufacturer_and_address_but_not_model(self):
        class Scanner:
            def __init__(self, detection_callback):
                self.callback = detection_callback

            async def __aenter__(self):
                for address, manufacturer in (
                    ("other", {}),
                    ("unselected", {2218: b"\x97\x11"}),
                    ("AA:BB", {2218: b"\xfe\x11"}),
                ):
                    self.callback(
                        types.SimpleNamespace(address=address),
                        types.SimpleNamespace(
                            manufacturer_data=manufacturer,
                            local_name="private-name",
                            rssi=-50,
                        ),
                    )

            async def __aexit__(self, *args):
                pass

        stream = io.StringIO()
        args = types.SimpleNamespace(address="aa:bb", scan_seconds=0.001)
        with patch.dict(
            sys.modules, {"bleak": types.SimpleNamespace(BleakScanner=Scanner)}
        ):
            found = await debug.scan(args, debug.Recorder(stream, "scan"))
        self.assertEqual(list(found), ["AA:BB"])
        records = [json.loads(line) for line in stream.getvalue().splitlines()]
        self.assertEqual(len(records), 2)
        self.assertEqual(records[1]["manufacturer_data"], "fe11")


if __name__ == "__main__":
    unittest.main()
