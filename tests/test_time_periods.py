"""Synthetic schedule validation and protocol tests, independent of hardware."""

from __future__ import annotations

import copy
import hashlib
import random
import struct
import unittest

from tests.test_duml import SYNTHETIC_ECO_MODE, duml, record


def period(
    start: str = "00:30",
    end: str = "05:30",
    *,
    kind: str = "off_peak",
    days: list[str] | None = None,
) -> dict[str, object]:
    value: dict[str, object] = {"type": kind, "start": start, "end": end}
    if days is not None:
        value["days"] = days
    return value


class TimePeriodValidationTests(unittest.TestCase):
    def test_everyday_default_and_canonical_order_without_mutation(self) -> None:
        periods = [
            period(),
            period("17:00", "21:00", kind="peak", days=["fri", "mon", "wed"]),
        ]
        original = copy.deepcopy(periods)
        result = duml.normalize_time_periods(periods)

        self.assertEqual(periods, original)
        self.assertEqual(result[0]["days"], ["mon", "wed", "fri"])
        self.assertEqual(result[1]["days"], list(duml.TIME_PERIOD_DAYS))
        self.assertEqual(result, duml.normalize_time_periods(list(reversed(periods))))
        self.assertEqual(result, duml.normalize_time_periods(result))

    def test_empty_schedule_is_valid(self) -> None:
        self.assertEqual(duml.normalize_time_periods([]), [])

    def test_invalid_structure_or_fields_are_rejected(self) -> None:
        invalid = (
            None,
            {},
            "periods",
            [None],
            [{}],
            [period() | {"type": "valley"}],
            [period() | {"type": []}],
            [period() | {"unexpected": 1}],
            [period() | {"days": "mon"}],
            [period() | {"days": []}],
            [period() | {"days": ["Monday"]}],
            [period() | {"days": ["mon", "mon"]}],
            [period() | {"days": [1]}],
            [period() | {"days": [[]]}],
        )
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(duml.ProtocolError):
                duml.normalize_time_periods(value)

    def test_invalid_clock_times_are_rejected(self) -> None:
        for value in (
            None,
            1230,
            "0:30",
            "00:3",
            "00:30:00",
            "00.30",
            "24:00",
            "12:60",
            "-1:00",
            " 0:30",
            "００:３０",
        ):
            for field in ("start", "end"):
                with (
                    self.subTest(field=field, value=value),
                    self.assertRaises(duml.ProtocolError),
                ):
                    duml.normalize_time_periods([period() | {field: value}])

    def test_equal_start_and_end_are_rejected(self) -> None:
        with self.assertRaisesRegex(duml.ProtocolError, "must differ"):
            duml.normalize_time_periods([period("00:00", "00:00")])

    def test_eight_periods_of_each_type_are_allowed(self) -> None:
        periods = [
            period(
                f"{hour:02d}:00",
                f"{hour:02d}:30",
                kind="peak" if hour < 8 else "off_peak",
            )
            for hour in range(16)
        ]
        self.assertEqual(len(duml.normalize_time_periods(periods)), 16)
        for kind in ("peak", "off_peak"):
            with self.subTest(kind=kind), self.assertRaisesRegex(
                duml.ProtocolError, "eight"
            ):
                duml.normalize_time_periods(
                    periods + [period("20:00", "21:00", kind=kind)]
                )

    def test_overlaps_across_types_and_within_a_type_are_rejected(self) -> None:
        for kind in ("peak", "off_peak"):
            for start, end in (("01:00", "02:00"), ("05:00", "06:00")):
                with (
                    self.subTest(kind=kind, start=start),
                    self.assertRaisesRegex(duml.ProtocolError, "overlap"),
                ):
                    duml.normalize_time_periods(
                        [period(), period(start, end, kind=kind, days=["wed"])]
                    )

    def test_adjacent_periods_and_disjoint_weekdays_are_allowed(self) -> None:
        periods = [
            period(days=["mon"]),
            period("05:30", "06:00", kind="peak", days=["mon"]),
            period(days=["tue"]),
        ]
        self.assertEqual(len(duml.normalize_time_periods(periods)), 3)

    def test_overnight_overlap_including_week_boundary_is_rejected(self) -> None:
        for start_day, next_day in (("mon", "tue"), ("sun", "mon")):
            with (
                self.subTest(start_day=start_day),
                self.assertRaisesRegex(duml.ProtocolError, "overlap"),
            ):
                duml.normalize_time_periods(
                    [
                        period("23:00", "02:00", days=[start_day]),
                        period("01:00", "03:00", kind="peak", days=[next_day]),
                    ]
                )

    def test_overnight_adjacency_across_week_boundary_is_allowed(self) -> None:
        periods = [
            period("23:00", "02:00", days=["sun"]),
            period("02:00", "03:00", kind="peak", days=["mon"]),
        ]
        self.assertEqual(len(duml.normalize_time_periods(periods)), 2)


class TimePeriodModeTests(unittest.TestCase):
    def test_editing_accepts_all_known_modes_without_manual_tou_gate(self) -> None:
        for mode in range(4):
            with self.subTest(mode=mode):
                eco = bytearray(SYNTHETIC_ECO_MODE)
                eco[1] = mode
                eco[16:18] = b"\x00\x00"
                duml.validate_time_periods_mode(bytes(eco))
                duml.validate_time_periods_mode(eco.hex())

    def test_clearing_requires_scheduling_disabled(self) -> None:
        for mode in range(4):
            with self.subTest(mode=mode):
                eco = bytearray(SYNTHETIC_ECO_MODE)
                eco[1] = mode
                if mode in (0, 1):
                    duml.validate_time_periods_mode(bytes(eco), clearing=True)
                else:
                    with self.assertRaisesRegex(duml.ProtocolError, "before clearing"):
                        duml.validate_time_periods_mode(bytes(eco), clearing=True)

    def test_missing_truncated_or_unknown_mode_is_rejected(self) -> None:
        unknown = bytearray(SYNTHETIC_ECO_MODE)
        unknown[1] = 255
        for value in ("not hex", b"", SYNTHETIC_ECO_MODE[:85], bytes(unknown)):
            with self.subTest(value=value), self.assertRaises(duml.ProtocolError):
                duml.validate_time_periods_mode(value)


class TimePeriodCodecTests(unittest.TestCase):
    # Synthetic rows with independently specified expected field bytes.
    DAILY_OFF_PEAK = bytes.fromhex("02017f000000001e051e")
    WEEKLY_PEAK = bytes.fromhex("0102450000001100151e")

    def test_set_matches_known_tariff_rows_and_rules_envelope(self) -> None:
        payload = duml.build_time_periods_set_payload(
            [
                period(),
                period("17:00", "21:30", kind="peak", days=["sun", "mon", "wed"]),
            ],
            timestamp_ms=7,
        )
        self.assertEqual(
            payload.hex(),
            "00001000070000000000000000000000"
            "16101c00"
            "16000a000102450000001100151e"
            "16000a0002017f000000001e051e"
            "0e100e000c00316530306566666666663366",
        )
        self.assertEqual(
            set(duml.parse_keyed_values(payload)),
            {duml.TIME_PERIODS_KEY, duml.RULES_KEY},
        )

    def test_parse_known_rows_and_round_trip_canonical_schedule(self) -> None:
        value = record(0x0016, self.DAILY_OFF_PEAK) + record(0x0016, self.WEEKLY_PEAK)
        parsed = duml.parse_time_periods(value)
        self.assertEqual(
            parsed,
            [
                period("17:00", "21:30", kind="peak", days=["mon", "wed", "sun"]),
                period(days=list(duml.TIME_PERIOD_DAYS)),
            ],
        )
        encoded = duml.build_time_periods_set_payload(parsed, timestamp_ms=0)
        self.assertEqual(duml.parse_telemetry(encoded)["time_periods"], parsed)

    def test_all_weekdays_encode_with_everyday_repetition_and_mask(self) -> None:
        explicit = duml.build_time_periods_set_payload(
            [period(days=list(reversed(duml.TIME_PERIOD_DAYS)))], timestamp_ms=0
        )
        default = duml.build_time_periods_set_payload([period()], timestamp_ms=0)
        self.assertEqual(explicit, default)
        self.assertEqual(
            duml.parse_keyed_values(explicit)[duml.TIME_PERIODS_KEY],
            record(0x0016, self.DAILY_OFF_PEAK),
        )

    def test_daily_read_ignores_unused_weekday_mask(self) -> None:
        row = bytearray(self.DAILY_OFF_PEAK)
        row[2:6] = b"\x00" * 4
        self.assertEqual(
            duml.parse_time_periods(record(0x0016, bytes(row))),
            [period(days=list(duml.TIME_PERIOD_DAYS))],
        )

    def test_weekly_all_days_read_normalizes_to_everyday(self) -> None:
        row = bytearray(self.DAILY_OFF_PEAK)
        row[1] = 2
        parsed = duml.parse_time_periods(record(0x0016, bytes(row)))
        encoded = duml.build_time_periods_set_payload(parsed, timestamp_ms=0)
        self.assertEqual(
            duml.parse_keyed_values(encoded)[duml.TIME_PERIODS_KEY],
            record(0x0016, self.DAILY_OFF_PEAK),
        )

    def test_inbound_nested_tag_is_not_used_to_select_the_row_schema(self) -> None:
        for tag in (0x0016, 0x1016, 0xABCD):
            with self.subTest(tag=tag):
                self.assertEqual(
                    duml.parse_time_periods(record(tag, self.DAILY_OFF_PEAK)),
                    [period(days=list(duml.TIME_PERIOD_DAYS))],
                )

    def test_empty_list_encodes_and_decodes_explicitly(self) -> None:
        self.assertEqual(duml.parse_time_periods(b""), [])
        payload = duml.build_time_periods_set_payload([], timestamp_ms=0)
        self.assertEqual(
            payload,
            duml.build_keyed_header(0)
            + bytes.fromhex("161000000e100e000c00316530306566666666663366"),
        )
        self.assertEqual(duml.parse_keyed_values(payload)[duml.TIME_PERIODS_KEY], b"")
        self.assertEqual(duml.parse_telemetry(payload)["time_periods"], [])

    def test_unknown_type_invalid_clock_and_bad_weekday_masks(self) -> None:
        for index, value in (
            (0, 0),
            (0, 3),
            (1, 0),
            (1, 3),
            (2, 0),
            (2, 128),
            (3, 1),
            (6, 24),
            (7, 60),
            (8, 24),
            (9, 60),
        ):
            row = bytearray(self.WEEKLY_PEAK)
            row[index] = value
            with (
                self.subTest(index=index, value=value),
                self.assertRaises(duml.ProtocolError),
            ):
                duml.parse_time_periods(record(0x0016, bytes(row)))

    def test_truncation_trailing_bytes_and_short_rows_are_rejected(self) -> None:
        valid = record(0x0016, self.DAILY_OFF_PEAK)
        for value in (
            b"\x16",
            b"\x16\x00\x0a",
            valid[:-1],
            valid + b"\x00",
            record(0x0016, b""),
            record(0x0016, self.DAILY_OFF_PEAK[:-1]),
            valid + record(0x0016, self.DAILY_OFF_PEAK[:-1]),
        ):
            with self.subTest(value=value), self.assertRaises(duml.ProtocolError):
                duml.parse_time_periods(value)

    def test_overlapping_readback_is_preserved_but_cannot_be_written(self) -> None:
        value = record(0x0016, self.DAILY_OFF_PEAK) * 2
        periods = duml.parse_time_periods(value)

        self.assertEqual(
            periods, [{**period(), "days": list(duml.TIME_PERIOD_DAYS)}] * 2
        )
        with self.assertRaisesRegex(duml.ProtocolError, "overlap"):
            duml.build_time_periods_set_payload(periods)

    def test_sunday_overlap_readback_keeps_telemetry_available(self) -> None:
        value = record(0x1017, bytes.fromhex("02024000000016000200"))
        value += record(0x1017, bytes.fromhex("01020100000001000300"))
        expected = [
            period("01:00", "03:00", kind="peak", days=["mon"]),
            period("22:00", "02:00", days=["sun"]),
        ]
        payload = duml.build_keyed_set_payload([(duml.TIME_PERIODS_KEY, value)])

        self.assertEqual(duml.parse_telemetry(payload)["time_periods"], expected)
        with self.assertRaisesRegex(duml.ProtocolError, "overlap"):
            duml.build_time_periods_set_payload(expected)

    def test_missing_key_preserves_and_malformed_key_clears_schedule(self) -> None:
        state = duml.parse_telemetry(
            duml.build_time_periods_set_payload([period()], timestamp_ms=0)
        )
        expected = state["time_periods"]
        partial = duml.build_keyed_set_payload([(0x15, b"\x78\x00")], timestamp_ms=0)
        self.assertNotIn("time_periods", duml.parse_telemetry(partial))
        state.update(duml.parse_telemetry(partial))
        self.assertEqual(state["time_periods"], expected)

        malformed = duml.build_keyed_set_payload(
            [(duml.TIME_PERIODS_KEY, b"\x16"), (0x15, b"\x78\x00")], timestamp_ms=0
        )
        state.update(duml.parse_telemetry(malformed))
        self.assertIsNone(state["time_periods"])
        self.assertEqual(state["timezone_offset_min"], 120)
        state.update(duml.parse_telemetry(duml.build_time_periods_set_payload([])))
        self.assertEqual(state["time_periods"], [])


class LongTimePeriodRowTests(unittest.TestCase):
    """Rows with bytes after the ten schedule bytes; all such bytes are synthetic.

    DJI Home 1.7.5 appends a u32 price to each row. Rows of fifteen bytes were
    reported for one station, without their content (issue #61).
    """

    PEAK = TimePeriodCodecTests.WEEKLY_PEAK
    OFF_PEAK = TimePeriodCodecTests.DAILY_OFF_PEAK
    # Bytes after the schedule fields of the peak and of the off-peak row.
    TAILS = {
        10: (b"", b""),
        14: (bytes.fromhex("350c0000"), bytes.fromhex("d2040000")),
        15: (bytes.fromhex("350c000001"), bytes.fromhex("d204000001")),
    }
    # The client rules record that goes with the station's row length: that of
    # DJI Home 1.6.9 with ten-byte rows, that of DJI Home 1.7.1 with longer ones.
    RULES = {10: b"1e00efffff3f", 14: b"1f00efffff7f", 15: b"1f00efffff7f"}
    # The schedule of the two rows, in the order in which it is written.
    PERIODS = [
        period("17:00", "21:30", kind="peak", days=["mon", "wed", "sun"]),
        period(days=list(duml.TIME_PERIOD_DAYS)),
    ]
    LATER_OFF_PEAK = bytes.fromhex("02017f000000001e0600")
    SATURDAY_OFF_PEAK = bytes.fromhex("0202200000000c000d00")

    def station(self, size: int, tag: int = 0x1017) -> bytes:
        """Return a station list with rows of ``size`` bytes, off-peak row first."""
        peak, off_peak = self.TAILS[size]
        return record(tag, self.OFF_PEAK + off_peak) + record(tag, self.PEAK + peak)

    @staticmethod
    def rows(payload: bytes) -> list[bytes]:
        """Return the rows of a SET payload, which all use the 0x0016 tag."""
        records = duml.parse_tlvs(
            duml.parse_keyed_values(payload)[duml.TIME_PERIODS_KEY], strict=True
        )
        assert all(item.tag == 0x0016 for item in records)
        return [item.value for item in records]

    @staticmethod
    def rules(payload: bytes) -> bytes:
        return duml.parse_keyed_values(payload)[duml.RULES_KEY][2:]

    def test_rows_of_ten_fourteen_and_fifteen_bytes_decode_alike(self) -> None:
        for size in self.TAILS:
            with self.subTest(size=size):
                value = self.station(size)
                self.assertEqual(duml.parse_time_periods(value), self.PERIODS)
                state = duml.parse_telemetry(
                    duml.build_keyed_set_payload([(duml.TIME_PERIODS_KEY, value)])
                )
                self.assertEqual(state["time_periods"], self.PERIODS)
                self.assertEqual(state["key_16"], value.hex())

    def test_rows_of_different_lengths_decode_in_one_list(self) -> None:
        value = record(0x1017, self.PEAK) + record(
            0x1017, self.OFF_PEAK + self.TAILS[15][1]
        )
        self.assertEqual(duml.parse_time_periods(value), self.PERIODS)

    def test_schedule_fields_of_longer_rows_are_still_validated(self) -> None:
        for index, value in ((0, 3), (1, 0), (2, 128), (6, 24), (9, 60)):
            row = bytearray(self.PEAK + self.TAILS[15][0])
            row[index] = value
            with (
                self.subTest(index=index, value=value),
                self.assertRaises(duml.ProtocolError),
            ):
                duml.parse_time_periods(record(0x1017, bytes(row)))

    def test_raw_rows_keep_the_station_order_and_every_byte(self) -> None:
        peak, off_peak = (
            (item["type"], tuple(item["days"]), item["start"], item["end"])
            for item in self.PERIODS
        )
        for size, (peak_tail, off_peak_tail) in self.TAILS.items():
            with self.subTest(size=size):
                expected = [
                    (off_peak, self.OFF_PEAK + off_peak_tail),
                    (peak, self.PEAK + peak_tail),
                ]
                value = self.station(size)
                self.assertEqual(duml.time_period_rows(value), expected)
                self.assertEqual(duml.time_period_rows(value.hex()), expected)
        self.assertEqual(duml.time_period_rows(b""), [])

    def test_unchanged_periods_are_written_back_as_reported(self) -> None:
        for size, (peak, off_peak) in self.TAILS.items():
            with self.subTest(size=size):
                current = self.station(size)
                payload = duml.build_time_periods_set_payload(
                    self.PERIODS, current_value=current, timestamp_ms=7
                )
                self.assertEqual(
                    self.rows(payload), [self.PEAK + peak, self.OFF_PEAK + off_peak]
                )
                self.assertEqual(self.rules(payload), self.RULES[size])
                # The device passes the record as the hex text it keeps.
                self.assertEqual(
                    payload,
                    duml.build_time_periods_set_payload(
                        list(reversed(self.PERIODS)),
                        current_value=current.hex(),
                        timestamp_ms=7,
                    ),
                )

    def test_changed_period_is_padded_and_other_rows_are_kept(self) -> None:
        edited = [self.PERIODS[0], period("00:30", "06:00")]
        for size, (peak, _) in self.TAILS.items():
            with self.subTest(size=size):
                payload = duml.build_time_periods_set_payload(
                    edited, current_value=self.station(size)
                )
                self.assertEqual(
                    self.rows(payload),
                    [self.PEAK + peak, self.LATER_OFF_PEAK + bytes(size - 10)],
                )
                self.assertEqual(self.rules(payload), self.RULES[size])
                self.assertEqual(
                    duml.parse_telemetry(payload)["time_periods"],
                    duml.normalize_time_periods(edited),
                )

    def test_added_period_is_padded_and_a_removed_row_is_dropped(self) -> None:
        added = period("12:00", "13:00", days=["sat"])
        for size, (peak, off_peak) in self.TAILS.items():
            with self.subTest(size=size):
                current = self.station(size)
                self.assertEqual(
                    self.rows(
                        duml.build_time_periods_set_payload(
                            [added, *self.PERIODS], current_value=current
                        )
                    ),
                    [
                        self.PEAK + peak,
                        self.OFF_PEAK + off_peak,
                        self.SATURDAY_OFF_PEAK + bytes(size - 10),
                    ],
                )
                removed = duml.build_time_periods_set_payload(
                    [self.PERIODS[1]], current_value=current
                )
                self.assertEqual(self.rows(removed), [self.OFF_PEAK + off_peak])
                self.assertEqual(self.rules(removed), self.RULES[size])

    def test_rows_are_matched_by_schedule_and_not_by_position(self) -> None:
        # The peak row becomes a late off-peak period, which moves it behind the
        # unchanged row. Neither list order decides which row keeps its bytes.
        moved = period("23:00", "23:30")
        for size, (peak, off_peak) in self.TAILS.items():
            reverse = record(0x1017, self.PEAK + peak) + record(
                0x1017, self.OFF_PEAK + off_peak
            )
            for current in (self.station(size), reverse):
                with self.subTest(size=size, current=current):
                    payload = duml.build_time_periods_set_payload(
                        [moved, self.PERIODS[1]], current_value=current
                    )
                    self.assertEqual(
                        self.rows(payload),
                        [
                            self.OFF_PEAK + off_peak,
                            bytes.fromhex("02017f0000001700171e") + bytes(size - 10),
                        ],
                    )

    def test_long_row_keeps_its_own_encoding_of_the_schedule(self) -> None:
        # Weekly repetition on all seven days, and a daily row with a stray mask:
        # both decode to the everyday off-peak period.
        for repetition, mask in ((2, 0x7F), (1, 0)):
            row = bytearray(self.OFF_PEAK)
            row[1] = repetition
            row[2:6] = mask.to_bytes(4, "little")
            for size, (_, tail) in self.TAILS.items():
                with self.subTest(repetition=repetition, size=size):
                    reported = bytes(row) + tail
                    payload = duml.build_time_periods_set_payload(
                        [self.PERIODS[1]], current_value=record(0x1017, reported)
                    )
                    # A station with ten-byte rows has nothing to keep: its
                    # rows are encoded from their fields, as they always were.
                    self.assertEqual(
                        self.rows(payload),
                        [self.OFF_PEAK if size == 10 else reported],
                    )

    def test_period_reported_twice_is_written_once_from_its_first_row(self) -> None:
        first = self.OFF_PEAK + bytes.fromhex("0100000001")
        second = self.OFF_PEAK + bytes.fromhex("0200000001")
        current = record(0x1017, first) + record(0x1017, second)
        self.assertEqual(
            duml.parse_time_periods(current), [self.PERIODS[1], self.PERIODS[1]]
        )
        payload = duml.build_time_periods_set_payload(
            [self.PERIODS[1]], current_value=current
        )
        self.assertEqual(self.rows(payload), [first])
        # Removing the period drops both rows.
        payload = duml.build_time_periods_set_payload(
            [self.PERIODS[0]], current_value=current
        )
        self.assertEqual(self.rows(payload), [self.PEAK + bytes(5)])

    def test_empty_station_list_uses_the_given_row_length(self) -> None:
        for size in (None, 10, 14, 15):
            for current in (b"", None):
                with self.subTest(size=size, current=current):
                    payload = duml.build_time_periods_set_payload(
                        self.PERIODS,
                        current_value=current,
                        row_size=size,
                        timestamp_ms=7,
                    )
                    written = size or 10
                    self.assertEqual(
                        self.rows(payload),
                        [
                            self.PEAK + bytes(written - 10),
                            self.OFF_PEAK + bytes(written - 10),
                        ],
                    )
                    self.assertEqual(self.rules(payload), self.RULES[written])
                    if written == 10:
                        # What DJI Home 1.6.9 writes, as before.
                        self.assertEqual(
                            payload,
                            duml.build_time_periods_set_payload(
                                self.PERIODS, timestamp_ms=7
                            ),
                        )

    def test_reported_rows_decide_the_length_before_a_remembered_one(self) -> None:
        added = period("12:00", "13:00", days=["sat"])
        for size, remembered in ((10, 15), (15, 10), (14, 15)):
            with self.subTest(size=size, remembered=remembered):
                payload = duml.build_time_periods_set_payload(
                    [added], current_value=self.station(size), row_size=remembered
                )
                self.assertEqual(
                    self.rows(payload), [self.SATURDAY_OFF_PEAK + bytes(size - 10)]
                )
                self.assertEqual(self.rules(payload), self.RULES[size])

    def test_any_row_longer_than_ten_bytes_takes_the_newer_rules_record(self) -> None:
        payload = duml.build_time_periods_set_payload(
            self.PERIODS, current_value=record(0x1017, self.OFF_PEAK + b"\x09")
        )
        self.assertEqual(
            self.rows(payload), [self.PEAK + b"\x00", self.OFF_PEAK + b"\x09"]
        )
        self.assertEqual(self.rules(payload), self.RULES[15])

    def test_clearing_sends_an_empty_list(self) -> None:
        for size in self.TAILS:
            with self.subTest(size=size):
                payload = duml.build_time_periods_set_payload(
                    [], current_value=self.station(size)
                )
                self.assertEqual(self.rows(payload), [])
                self.assertEqual(self.rules(payload), self.RULES[size])

    def test_rows_of_different_lengths_are_kept_and_new_rows_use_the_longest(
        self,
    ) -> None:
        current = record(0x1017, self.PEAK) + record(
            0x1017, self.OFF_PEAK + self.TAILS[15][1]
        )
        added = period("12:00", "13:00", days=["sat"])
        payload = duml.build_time_periods_set_payload(
            [*self.PERIODS, added], current_value=current
        )
        self.assertEqual(
            self.rows(payload),
            [
                self.PEAK,
                self.OFF_PEAK + self.TAILS[15][1],
                self.SATURDAY_OFF_PEAK + bytes(5),
            ],
        )
        self.assertEqual(self.rules(payload), self.RULES[15])
        # The rules record follows the station's rows, not the rows written.
        payload = duml.build_time_periods_set_payload(
            [self.PERIODS[0]], current_value=current
        )
        self.assertEqual(self.rows(payload), [self.PEAK])
        self.assertEqual(self.rules(payload), self.RULES[15])

    def test_ten_byte_row_in_a_longer_list_is_written_back_as_reported(self) -> None:
        # Weekly on all seven days: decodes to the everyday off-peak period.
        weekly = self.OFF_PEAK[:1] + b"\x02" + self.OFF_PEAK[2:]
        peak = self.PEAK + self.TAILS[15][0]
        payload = duml.build_time_periods_set_payload(
            self.PERIODS, current_value=record(0x1017, weekly) + record(0x1017, peak)
        )
        self.assertEqual(self.rows(payload), [peak, weekly])
        # Without a longer row the station has ten-byte rows, whatever length it
        # reported earlier: they are encoded from their fields as before.
        ten_byte = record(0x1017, weekly) + record(0x1017, self.PEAK)
        for row_size in (None, 15):
            with self.subTest(row_size=row_size):
                payload = duml.build_time_periods_set_payload(
                    self.PERIODS, current_value=ten_byte, row_size=row_size
                )
                self.assertEqual(self.rows(payload), [self.PEAK, self.OFF_PEAK])
                self.assertEqual(self.rules(payload), self.RULES[10])

    def test_unchanged_long_rows_of_different_lengths_keep_their_own(self) -> None:
        peak = self.PEAK + self.TAILS[14][0]
        off_peak = self.OFF_PEAK + self.TAILS[15][1]
        payload = duml.build_time_periods_set_payload(
            [*self.PERIODS, period("12:00", "13:00", days=["sat"])],
            current_value=record(0x1017, peak) + record(0x1017, off_peak),
        )
        self.assertEqual(
            self.rows(payload), [peak, off_peak, self.SATURDAY_OFF_PEAK + bytes(5)]
        )

    def test_written_list_round_trips_through_the_station(self) -> None:
        edited = [self.PERIODS[0], period("00:30", "06:00")]
        for size, (peak, _) in self.TAILS.items():
            with self.subTest(size=size):
                first = duml.parse_keyed_values(
                    duml.build_time_periods_set_payload(
                        edited, current_value=self.station(size)
                    )
                )[duml.TIME_PERIODS_KEY]
                self.assertEqual(
                    duml.parse_time_periods(first), duml.normalize_time_periods(edited)
                )
                # The station now reports what was written. Writing the first
                # schedule again keeps the row that never changed; the other
                # period comes back without the bytes it once had.
                second = duml.build_time_periods_set_payload(
                    self.PERIODS, current_value=first
                )
                self.assertEqual(
                    self.rows(second),
                    [self.PEAK + peak, self.OFF_PEAK + bytes(size - 10)],
                )
                self.assertEqual(
                    duml.parse_telemetry(second)["time_periods"], self.PERIODS
                )

    def test_rows_written_back_are_compared_with_the_readback(self) -> None:
        added = period("12:00", "13:00", days=["sat"])
        for size, (peak, off_peak) in self.TAILS.items():
            before = self.station(size)
            written = duml.parse_keyed_values(
                duml.build_time_periods_set_payload(
                    [*self.PERIODS, added], current_value=before
                )
            )[duml.TIME_PERIODS_KEY]
            rows = [item.value for item in duml.parse_tlvs(written, strict=True)]
            # The station reports what was written, under its own row tag.
            same = b"".join(record(0x1017, row) for row in rows)
            # It stores bytes of its own with the added period.
            filled = same[: len(same) - size] + self.SATURDAY_OFF_PEAK.ljust(
                size, b"\x07"
            )
            # It dropped what it held after the schedule of every row.
            cleared = b"".join(
                record(0x1017, row[:10].ljust(size, b"\x00")) for row in rows
            )
            # It dropped the last byte of the off-peak row.
            shorter = same.replace(
                record(0x1017, self.OFF_PEAK + off_peak),
                record(0x1017, (self.OFF_PEAK + off_peak)[: max(size - 1, 10)]),
            )
            lost = [
                (self.PEAK + peak, self.PEAK + bytes(size - 10)),
                (self.OFF_PEAK + off_peak, self.OFF_PEAK + bytes(size - 10)),
            ]
            cut = [(self.OFF_PEAK + off_peak, (self.OFF_PEAK + off_peak)[:-1])]
            for name, after, altered in (
                ("same", same, []),
                ("filled", filled, []),
                ("cleared", cleared, lost),
                ("shorter", shorter, cut),
            ):
                with self.subTest(size=size, after=name):
                    # A ten-byte row has nothing after its schedule to compare.
                    self.assertEqual(
                        duml.altered_time_period_rows(written, before, after),
                        altered if size > 10 else [],
                    )
            # The device passes the records as the hex text it keeps.
            self.assertEqual(
                duml.altered_time_period_rows(written, before.hex(), cleared.hex()),
                lost if size > 10 else [],
            )

    def test_only_the_written_row_of_a_period_reported_twice_is_compared(self) -> None:
        first = self.OFF_PEAK + bytes.fromhex("0100000001")
        second = self.OFF_PEAK + bytes.fromhex("0200000001")
        before = record(0x1017, first) + record(0x1017, second)
        written = record(0x0016, first)
        self.assertEqual(duml.altered_time_period_rows(written, before, written), [])
        self.assertEqual(
            duml.altered_time_period_rows(written, before, record(0x1017, second)),
            [(first, second)],
        )

    def test_row_that_reads_back_longer_is_reported(self) -> None:
        row = self.OFF_PEAK + self.TAILS[14][1]
        written, before = record(0x0016, row), record(0x1017, row)
        self.assertEqual(
            duml.altered_time_period_rows(
                written, before, record(0x1017, row + b"\x01")
            ),
            [(row, row + b"\x01")],
        )

    def test_ten_byte_rows_and_missing_periods_are_not_reported(self) -> None:
        # The station stores the everyday row as weekly on all seven days.
        weekly = self.OFF_PEAK[:1] + b"\x02" + self.OFF_PEAK[2:]
        self.assertEqual(
            duml.altered_time_period_rows(
                record(0x0016, self.OFF_PEAK),
                record(0x1017, self.OFF_PEAK),
                record(0x1017, weekly),
            ),
            [],
        )
        # Callers compare a confirmed readback; a period missing from it is not
        # an altered row.
        row = self.OFF_PEAK + self.TAILS[15][1]
        self.assertEqual(
            duml.altered_time_period_rows(
                record(0x0016, row), record(0x1017, row), b""
            ),
            [],
        )

    def test_unreadable_station_list_is_rejected(self) -> None:
        for current in (
            "zz",
            b"\x16",
            record(0x1017, self.OFF_PEAK[:-1]),
            record(0x1017, b"\x03" + self.OFF_PEAK[1:] + bytes(5)),
            # Readable rows that make no valid list: an end at 24:00, equal
            # start and end, and nine periods of one type.
            record(0x1017, self.OFF_PEAK[:8] + b"\x18\x00" + bytes(5)),
            record(0x1017, self.OFF_PEAK[:8] + self.OFF_PEAK[6:8] + bytes(5)),
            b"".join(
                record(0x1017, self.OFF_PEAK[:6] + bytes((hour, 0, hour, 30, 0)))
                for hour in range(9)
            ),
        ):
            with self.subTest(current=current):
                if isinstance(current, bytes):
                    # Whatever the decoder rejects, the row reader rejects too.
                    with self.assertRaises(duml.ProtocolError):
                        duml.parse_time_periods(current)
                with self.assertRaises(duml.ProtocolError):
                    duml.time_period_rows(current)
                with self.assertRaises(duml.ProtocolError):
                    duml.build_time_periods_set_payload(
                        self.PERIODS, current_value=current
                    )

    def test_list_that_does_not_fit_in_one_frame_is_rejected(self) -> None:
        full = [
            period(f"{hour:02d}:00", f"{hour:02d}:30", kind="peak")
            for hour in range(8)
        ] + [period(f"{hour:02d}:00", f"{hour:02d}:30") for hour in range(8, 16)]
        # Sixteen rows of fifteen bytes are a 355-byte frame.
        payload = duml.build_time_periods_set_payload(full, row_size=15)
        self.assertEqual(len(self.rows(payload)), 16)
        self.assertEqual(len(payload) + 13, 355)
        duml.build_time_periods_set_payload(full, row_size=55)
        with self.assertRaisesRegex(duml.ProtocolError, "do not fit"):
            duml.build_time_periods_set_payload(full, row_size=56)
        # The limit itself: four rows of 235 bytes are a payload of 994 bytes.
        payload = duml.build_time_periods_set_payload(full[:4], row_size=235)
        self.assertEqual(len(payload), 994)
        with self.assertRaisesRegex(duml.ProtocolError, "do not fit"):
            duml.build_time_periods_set_payload(full[:4], row_size=236)


class _Draw:
    """Reproducible choices from a seed.

    Only ``random()`` is guaranteed to give the same sequence on every Python
    version, so every choice is derived from it.
    """

    def __init__(self, seed: int) -> None:
        self._random = random.Random(seed).random

    def below(self, limit: int) -> int:
        return int(self._random() * limit)

    def shuffled(self, items: list) -> list:
        items = list(items)
        return [items.pop(self.below(len(items))) for _ in range(len(items))]


def _valid_schedule(draw: _Draw) -> list[dict[str, object]]:
    """Return up to eight periods of each type that never overlap.

    Distinct times of day cut the day into a ring of intervals, the last of
    which crosses midnight. Each period takes one interval on any set of days.
    """
    count = draw.below(17)
    cuts: set[int] = set()
    while len(cuts) < count + 1:
        cuts.add(draw.below(24 * 60))
    times = [f"{cut // 60:02d}:{cut % 60:02d}" for cut in sorted(cuts)]
    intervals = list(zip(times, times[1:] + times[:1], strict=True))
    intervals.pop(draw.below(len(intervals)))
    periods: list[dict[str, object]] = []
    peaks = 0
    for start, end in draw.shuffled(intervals):
        off_peaks = len(periods) - peaks
        peak = off_peaks == 8 or (peaks < 8 and draw.below(2) == 0)
        peaks += peak
        mask = 0x7F if draw.below(3) == 0 else 1 + draw.below(0x7F)
        days = [
            day for index, day in enumerate(duml.TIME_PERIOD_DAYS) if mask >> index & 1
        ]
        item = period(start, end, kind="peak" if peak else "off_peak")
        if mask != 0x7F or draw.below(2):
            item["days"] = draw.shuffled(days)
        periods.append(item)
    return periods


def _ten_byte_station(draw: _Draw, *schedules: list[dict[str, object]]) -> bytes:
    """Return a list as a station with ten-byte rows may report these periods.

    Rows come in any order and under any nested tag. Everyday periods also
    appear in the two other encodings that decode to them.
    """
    periods = duml.normalize_time_periods(
        [item for schedule in schedules for item in schedule if draw.below(3)],
        allow_overlap=True,
    )
    tag = (0x0016, 0x1016, 0x1017)[draw.below(3)]
    value = b""
    for item in draw.shuffled(periods):
        mask = sum(1 << duml.TIME_PERIOD_DAYS.index(day) for day in item["days"])
        repetition = 1 if mask == 0x7F else 2
        if mask == 0x7F and draw.below(3) == 0:
            repetition, mask = ((2, 0x7F), (1, draw.below(1 << 32)))[draw.below(2)]
        row = struct.pack(
            "<BBI4B",
            1 if item["type"] == "peak" else 2,
            repetition,
            mask,
            *(int(part) for time in (item["start"], item["end"])
              for part in time.split(":")),
        )
        value += record(tag, row)
    return value


def ten_byte_station_cases(seed: int = 61, count: int = 2000):
    """Yield schedules to write and the ten-byte lists of the stations they go to.

    The station holds some periods of the new schedule, with or without others
    from an unrelated one that may overlap them, or nothing at all.
    """
    draw = _Draw(seed)
    for number in range(count):
        periods = _valid_schedule(draw)
        other = _valid_schedule(draw) if draw.below(2) else []
        # Four periods of each type from each schedule: a readable list holds
        # at most eight of a type.
        parts = [
            [item for item in schedule if item["type"] == kind][:4]
            for schedule in (periods, other)
            for kind in ("peak", "off_peak")
        ]
        station = _ten_byte_station(draw, *parts) if draw.below(8) else b""
        yield periods, station, (None, 10)[draw.below(2)], number


class TenByteStationTests(unittest.TestCase):
    """A station whose rows have ten bytes is written exactly as before."""

    # SHA-256 of the payloads that the builder of commit 87d9b44, which knew
    # ten-byte rows only, produces for the schedules of these cases.
    DIGEST = "83695674fcad85bf5e7fd51a5b013113d3b0da34a2eb7fec9221e6e3341f2602"

    def test_payloads_are_identical_to_those_written_before(self) -> None:
        digest = hashlib.sha256()
        stations = rows = 0
        for periods, station, row_size, timestamp in ten_byte_station_cases():
            payload = duml.build_time_periods_set_payload(
                periods,
                current_value=station,
                row_size=row_size,
                timestamp_ms=timestamp,
            )
            if payload != duml.build_time_periods_set_payload(
                periods, timestamp_ms=timestamp
            ):
                self.fail(f"station list {station.hex()} changed how {periods} is sent")
            digest.update(payload)
            stations += bool(station)
            rows += len(periods)
        # The cases are not trivial: most stations hold rows, and lists are long.
        self.assertGreater(stations, 1500)
        self.assertGreater(rows, 14000)
        self.assertEqual(digest.hexdigest(), self.DIGEST)
