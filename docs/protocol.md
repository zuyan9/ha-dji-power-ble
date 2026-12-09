# BLE Protocol Reference

This reference documents the local BLE behavior implemented in
[`duml.py`](../custom_components/dji_power_ble/duml.py) and
[`device.py`](../custom_components/dji_power_ble/device.py). Multi-byte integers are
little-endian unless noted otherwise. The protocol is unofficial and may vary by model
or firmware version.

## Advertising and GATT

DJI Power stations advertise with manufacturer ID `0x08AA`. Manufacturer data contains
a model code, a status byte whose bit 4 indicates bound state, and optionally the BLE
MAC address.

| Code | Model |
| --- | --- |
| `0x91` | DJI Power 1000 |
| `0x97` | DJI Power 1000 V2 |
| `0x98` | DJI Power 1000 Mini |
| `0x94` | DJI Power 2000 |
| `0x9E` | DJI Power Auro 2000 Elite |

Other DJI products, such as Romo vacuums, advertise under the same manufacturer ID
with other codes and are ignored.

The client selects one complete layout from the discovered services on each
connection, preferring `a002` when both are present. Notify and write
characteristics must belong to the same service; selection is independent of model.

| Service | Notify | Write |
| --- | --- | --- |
| `a002` | `c305` | `c304` |
| `fff0` | `fff4` | `fff5` |

Each value expands to `0000xxxx-0000-1000-8000-00805f9b34fb`. Both layouts use
the same DUML framing and write-with-response behavior. Missing layouts or failed
notification setup trigger one cache-clear/reconnect attempt before setup fails.

The station accepts one BLE central at a time. Notifications can split frames at any
byte boundary; `DumlStream` buffers chunks and resynchronizes on a valid `0x55` frame.

## DUML v1 frame

```text
55 | length/version | CRC8 | sender | receiver | sequence | attributes |
command set | command ID | payload | CRC16
```

| Offset | Width | Field | Notes |
| --- | --- | --- | --- |
| `0` | 1 | Start | Always `0x55` |
| `1` | 1 | Length low | Low eight bits of total frame length |
| `2` | 1 | Version/length high | Version in bits 7–2; length high bits in 1–0 |
| `3` | 1 | CRC8 | Covers bytes `0..2` |
| `4` | 1 | Sender | Device type and index |
| `5` | 1 | Receiver | Device type and index |
| `6` | 2 | Sequence | Matches requests with responses |
| `8` | 1 | Attributes | Bit 7 marks a response; low nibble selects encryption |
| `9` | 1 | Command set | `0x5A` for DJI Power |
| `10` | 1 | Command ID | Operation within the command set |
| `11` | variable | Payload | Command-specific bytes |
| final 2 | 2 | CRC16 | Covers all preceding frame bytes |

Total length is a 10-bit value and includes the complete frame. CRC8 uses reflected
polynomial `0x8C` with initial value `0x77`. CRC16 uses reflected polynomial `0x8408`
with initial value `0x3692` and is stored little-endian.

The integration sends requests from `0x02` to `0xAB`. Responses set bit 7 and retain
the request sequence. Transport attributes depend on the model:

| Model | Requests | Responses | Pushes | Payload encoding |
| --- | --- | --- | --- | --- |
| Original Power 1000 | `0x26` | `0x86` | `0x06` | AES-256-CBC with PKCS#7 padding |
| Power 1000 V2, Mini, 2000, Auro 2000 Elite | `0x20` | `0x80` | `0x00` | Plaintext in the implemented path |

Power 1000 uses a fixed transport key and IV, separate from the account's `pair_key`.
Encryption covers the command payload, including authentication, configuration, and
telemetry. Frame lengths and CRC16 cover the encrypted bytes. The client selects this
profile before its first request and decrypts responses before parsing command fields.
Other encryption types are rejected without interpreting ciphertext as status or state.

## Authentication

The implemented `0x5A` command path requires application-layer authentication on every
connection. These steps describe the decoded payloads:

1. Subscribe to notifications.
2. Send command `0x6A`, operation `0x00` (`startBind`).
3. Receive a success byte and four-byte challenge.
4. Send operation `0x01`, echoing the challenge with the 32-character `pair_key`.
5. Continue only after a zero status response.

If a complete, decoded operation `0x01` response has status `03`, the client
retries the full handshake once on the same connection: it requests a fresh
challenge and echoes that challenge with the existing key. A second rejection,
other status, malformed challenge, or transport error fails setup. The retry
remains within the existing overall connection deadline. Authentication errors
report the returned status without assuming every rejection means a wrong key.

On the original Power 1000, the five-byte challenge becomes a 16-byte encrypted
payload with attributes `0x86`. Its first wire byte is ciphertext, so it is not an
authentication status. Verified in firmware `01.00.15.00`–`01.00.18.00` and confirmed
on hardware with `01.00.18.00`
([issue 10](https://github.com/zuyan9/ha-dji-power-ble/issues/10)).

The integration authenticates an already-bound station. Account and token setup are
optional ways to retrieve its existing pair key; they are not part of runtime BLE
traffic.

## Implemented commands

| Command | Direction | Purpose |
| --- | --- | --- |
| `0x60` | Request/response | Keyed configuration GET |
| `0x61` | Station push | Battery and power report |
| `0x62` | Station snapshot | Keyed configuration update/readback |
| `0x63` | Request/response | Keyed configuration SET |
| `0x66` | Station push | HMS data retained raw for diagnostics |
| `0x6A` | Request/response | Local authentication |

When a `0x62` report addressed to the app requests acknowledgement, the integration
replies with payload `01`, the same sequence and command, reversed addresses, and
response attributes `0x80` plus the model's transport encryption type. This confirms
report delivery; setting writes still require their own ACK and fresh readback.

## Keyed configuration

Commands `0x60`, `0x62`, and `0x63` share a keyed configuration format. Snapshot and SET
payloads begin with a 16-byte header:

| Offset | Width | Value |
| --- | --- | --- |
| `0` | 2 | Record slot, currently zero |
| `2` | 2 | Marker `0x0010` |
| `4` | 8 | Unix timestamp in milliseconds |
| `12` | 4 | Zero padding |

Each following record is `key:u8`, marker `0x10`, `length:u16`, and `value[length]`.
GET requests contain operation `0x00` followed by requested key IDs plus `0x1000`,
each encoded as a little-endian uint16. Initial setup requests base information,
network state, charge limits, energy reserve, display, power switches, rules, and
timezone in one GET for keys `0x00`, `0x02`, `0x05`, `0x06`, `0x0C`, `0x0D`, `0x0E`,
and `0x15`. Expansion-capable models use a separate `0x01` read.

After initialization, every known model gets the app's broader settings GET:
`00 02 03 05 06 07 08 09 0A 0B 0C 0D 0E 15 16 18 19 1B 1C 1D 1E 20 21 22 23 24 25 26 27 28`.
Each key selects one property. GET status is a little-endian u32 before the shared
header: `0` (success) and `2` (missing unsupported keys) are complete responses;
`1` (over) and `3` (over and missing) trigger individual-key fallback during
capability discovery. The probe is bounded to 45 seconds overall and eight seconds
per request. Failed or unvisited keys cannot retain stale capability state. A
complete reply without rules key `0x0E` does not clear the rules; see
[SDC and car-charger configuration](#sdc-and-car-charger-configuration).
Accessory key `0x04` is read separately; Mini does not poll expansion packs.
The integration decodes these fields:

| Key | Meaning | Exposed values |
| --- | --- | --- |
| `0x00` | Base information | Firmware, wireless module firmware, battery cycle count, maintenance charging |
| `0x01` | Expansion batteries | Per-pack battery percentage, cycles, rated capacity, optional temperature and firmware |
| `0x02` | Network state | Cloud connected |
| `0x04` | Accessories | Type and firmware of each attached accessory; serial numbers are discarded |
| `0x05` | Charge limits | Recharge and discharge limits and their reported bounds |
| `0x06` | Energy storage | Backup reserve availability, switch, and level |
| `0x0C` | Display | Display (screen) timeout |
| `0x0D` | Power switch | AC, SDC, USB and car-outlet states |
| `0x0E` | Rules | Station rule numbers (diagnostics); Auto car-charger layout (rule 0); Energy Saver page, grid-tied modes and Auto Resume (rules 5, 6, 17); light (rule 7); recharge speed (rule 8); SDC/USB switches (rule 11); port SET scope (rule 21) |
| `0x15` | Timezone | UTC offset in minutes |
| `0x18` | Eco mode | Energy Saver mode, Scheduled Periods switches and off-peak charging power, power adjustment, manual recharge/discharge watts, meter phase, Auto Resume |
| `0x1B` | Light | Light mode, brightness, and brightness range |
| `0x1E` | AC recharge speeds | Offered recharge speeds and the selected one |
| `0x21` | Low battery alarm | Alarm switch |

Raw keyed values are retained internally as `key_XX` hexadecimal state. Downloaded
diagnostics redact records containing known private identifiers, including expansion
packs (`key_01`), parallel devices (`key_03`), and accessories (`key_04`). The raw
rules record (`key_0e`) is also redacted; diagnostics keep its decoded rule numbers as
`station_rules`. The eco-mode record (`key_18`) is exported as its length, its
numeric settings (bytes 0–41) and, in a known layout, its numeric tail; the meter
identifier and brand are left out. Unknown raw records, including `key_19` and
`key_22`, are redacted as well. Discovery key IDs and understood numeric records
remain visible.

### Display

Key `0x0C` holds three u32 timeouts in seconds, for the whole device, its screen, and
AC output, followed by a u8 temperature unit. A timeout of `0` means never.
**Display timeout** reports the screen timeout. The Power 1000 V2 also has
selectors for all three timeouts.

Writes use `0x63` with the full 13-byte `0x0C` record and the DJI Home 1.7.1
client rules record. The integration changes the selected timeout in a fresh
record, preserves the temperature-unit byte, and verifies the new timeout with
a read.

### Recharge speed

Key `0x1E` lists the AC recharge speeds a station offers, which DJI Home shows as
Recharging Mode. Each speed is a nested record with child tag `0x101F` and six bytes
of data: a u8 index, the power in watts as a u32 LE, and a u8 switch that is `1` on
the selected speed and `2` on the others. A Power 1000 Mini reports 500 W and
1000 W.

The **Recharge speed** selector needs station rule 8 and a list of at least two
speeds with exactly one selected. Its options are the reported powers. A list with
another child tag or record length is not offered.

Writes use `0x63` with the full `0x1E` list and the DJI Home 1.6.9 client rules
record. The integration takes the list from a fresh read, sets the switch to `1` on
the chosen speed and `2` on the others, and keeps every other byte as reported,
including the child tags. It sends nothing when that speed is already selected, and
verifies the selection with a read.

### Light

Key `0x1B` holds the station's light, which DJI Home shows as Emergency Lighting,
in four bytes: a u8 mode (`1` off, `2` on, `3` SOS), the highest and the lowest
brightness the station reports, and the current brightness. A Power 1000 Mini
reports a range of 10 to 100.

The **Light** entity needs station rule 7 and a valid record: a known mode, a
lowest brightness under the highest, and a brightness between the two. Its
brightness covers the reported range, and SOS is its only effect.

Writes use `0x63` with the full `0x1B` record and the DJI Home 1.6.9 client rules
record. The integration takes the record from a fresh read, changes the mode and
the brightness, and keeps the reported range. Turning the light on or changing its
brightness writes mode `2` unless the SOS effect is requested, so a brightness
change ends SOS. It sends nothing when the record already holds the request, and
verifies the change with a read.

### Low battery alarm

Key `0x21` holds three bytes: a u8 `available` flag, a u8 switch that is `1` when
the alarm is on and `2` when it is off, and a u8 margin in percent. The station
sounds its alarm when the battery falls to the discharge limit plus the margin. A
Power 1000 Mini reports a margin of 5, so a 10% discharge limit gives an alarm at
15%.

The **Low battery alarm** switch needs a three-byte record whose `available` flag
is `1` and whose switch is `1` or `2`. DJI Home offers the setting on the same
`available` flag, and no station rule is involved. A station that omits the record,
or marks it unavailable, gets no switch. The record is read after each connection
and after each write, and follows any settings push that carries it.

Writes use `0x63` with the three-byte record and the DJI Home 1.6.9 client rules
record. The integration takes the record from a fresh read, changes only the switch,
and keeps the other two bytes as reported. It sends nothing when the alarm already
has the requested state, and verifies the change with a read.

### Base information

Key `0x00` is read at connection and pushed by the station when its contents change.
The Power 1000 V2 sends 53 bytes; the original Power 1000 sends the first 47.

| Offset | Width | Field |
| --- | --- | --- |
| `0` | 4 | Region code, ASCII; not exposed |
| `4` | 2 | Device type; not exposed |
| `6` | 1 | Version status; not exposed |
| `7` | 16 | Primary firmware, ASCII |
| `23` | 1 | Mode; not exposed |
| `24` | 16 | Wireless module firmware, ASCII; DJI Home shows it as Dongle Version |
| `40` | 4 | Capacity in Wh; not exposed |
| `44` | 2 | Built-in battery cycle count |
| `46` | 1 | Grid connection status; not exposed |
| `47` | 4 | Upgrade time; not exposed |
| `51` | 1 | Lock status; not exposed |
| `52` | 1 | Charge type: 0 unknown, 1 normal, 2 maintenance |

A maintenance charge fills the battery to 100% regardless of the recharge limit, which
DJI Home shows as "Battery maintenance in progress". **Battery maintenance charging** is
on for type 2, off for type 1, and unknown otherwise. It is created only for stations
whose record includes the charge type, so the original Power 1000 does not have it.
Type 2 is decoded as DJI Home interprets it; it has not yet been captured from a
station.

### Expansion batteries

The client requests key `0x01` with `00 01 10`. Its value contains repeated nested
`0x100F` TLVs, one per slot, decoded with the same layout for Power 1000, Power 1000 V2,
Power 2000, and Power Auro 2000 Elite. The Power Auro 2000 Elite takes its own pack
family, which the integration names DJI Power Auro 2000 Elite Expansion Battery. The
original Power 1000 retains its encrypted transport. Polling runs every 30 seconds on
these models; keyed pushes can update the same state immediately, subject to the
configured Home Assistant publication interval.

| Row offset | Width | Field |
| --- | --- | --- |
| `0` | 1 | Slot sequence; gaps are preserved |
| `1` | 2 | Battery percentage × 100 |
| `3` | 4 | Reserved capacity-like field; not exposed |
| `7` | 4 | Rated capacity in Wh; zero indicates an inactive slot |
| `11` | 4 | Cycle count |
| `15` | 16 | Pack serial number, ASCII |
| `31` | 2 | Optional signed temperature × 100 °C |
| `33` | 1 | Temperature status: 0 unknown, 1 normal, 2 high, 3 low |
| `34` | 16 | Optional firmware version, ASCII |

Rows require the 31-byte common prefix. Temperature requires its complete field and a
recognized status of 1–3; firmware requires all 16 bytes. Additional tail bytes are
accepted. An absent temperature field does not create a temperature entity. Rated
capacity is nominal capacity, not remaining energy or battery health.

An explicit empty list marks all packs absent. Unrelated keyed pushes preserve the
last pack list. A failed targeted read, malformed list, or ambiguous pack identity
makes pack sensors unavailable until a valid snapshot arrives. Pack identity uses
serial numbers, so slot changes preserve entity history. The layout is supported by
firmware/app analysis and synthetic tests; populated physical-pack captures remain
needed to validate runtime behavior across models.

## Telemetry report

Command `0x61` starts with the same 16-byte header and then uses nested records of
`tag:u16`, `length:u16`, and `value[length]`.

| Tag | Meaning |
| --- | --- |
| `0x3020` | Battery percentage, duration and time type, and optional temperature |
| `0x3030` | Total input/output and nested interface groups |
| `0x3031` | Interface container |
| `0x3032` | Power, AC, USB, SDC, 12 V, or XT60 group |
| `0x3034` | Individual interface record |
| `0x3035` → `0x3036` | Consumer rows when present, kept raw |
| `0x3038` → `0x3039` → `0x303A` | Attached accessory type and per-input rows when present |

An interface record identifies its group, one-based port sequence, type, switch state,
output watts, and input watts. The known types are power, AC, USB-A, USB-C, SDC, SDC
Lite, 12 V, and XT60. The codec exposes both aggregate and per-port values.

The power group is the AC input port. Its input watts are **Charging input**. Its
output watts are what a grid-tied station feeds into the grid through that port,
exposed as **Grid-tied AC port output** on stations that offer grid-tied modes (an
available eco record with rules 5 and 6). A report can omit a port that carries no
power, so the aggregates read 0 for an absent port.

An SDC interface can also carry an accessory record. Its 17-byte head holds the
accessory serial number, which the codec discards, followed by the accessory type:
`1` car power outlet cable, `2` solar panel adapter, `3` 1 kW car charger, `4` 1.8 kW
Solar/Car charger, and `5` PoE cable. Each 13-byte `0x303A` row describes one accessory
input: form (`1` solar, `2` car, `3` grid), output and input watts as u16 LE, then
output and input voltage as u32 LE hundredths of a volt. Rows keep the station's order
and omit inputs that carry no power. The integration exposes recognized forms as
sensors; other rows appear only in diagnostics as part of `accessory_inputs`.

A port can also carry nine-byte `0x3036` consumer rows inside `0x3035`. DJI Home shows
them as a device charging from the port, such as a drone battery. Until a station
sample confirms their layout, diagnostics keep them as raw hex in `consumer_info`.

Extended battery records include temperature at `0x3020[9:11]`, encoded as signed
16-bit hundredths of a degree Celsius. The following status byte must be `1`
(normal), `2` (high), or `3` (low) for the reading to be available. A shorter battery
record, unknown status `0`, or an unrecognized status clears the previous reading.

### Battery time and charging

The battery record's duration (`0x3020[2:4]`, minutes) and time type
(`0x3020[4]`) control the time entities. **Charging** also requires total input
power (`0x3030[2:4]`) above 0 W, matching DJI Home's green battery bar:

| Time type | Total input | Charging | Remaining Time | Recharging Time |
| --- | --- | --- | --- | --- |
| `1` | Above 0 W | Charging | Unavailable | Reported duration |
| `1` | 0 W | Not charging | Unavailable | Reported duration |
| `1` | Not yet reported | Unknown | Unavailable | Reported duration |
| `0` or `2` | Any | Not charging | Reported duration | Unavailable |
| Other or no battery data | Any | Unknown | Unavailable | Unavailable |

Battery and power reports can arrive separately. Charging is recalculated when
either reading changes, using the latest reported value of each. Input power
alone cannot turn Charging on: input can supply the station's outputs while the
battery is not charging. **Not charging** includes discharging and neutral
operation. Type `0` is treated like `2`; the raw type remains in diagnostic data.

DJI Home's time label and charging icon depend only on the time type. The time
sensors follow that rule, so **Recharging Time** can remain available with 0 W
input while **Charging** is off. Transitions are not smoothed, and there is no
separate sustaining state.

**Remaining Time** replaces the **Runtime remaining** name while retaining its
existing entity ID and history. Its value is unavailable during recharging;
automations that need the charging estimate should use **Recharging Time**.
Reported durations, including zero and 5,940 minutes (99 hours), are preserved.
A 99-hour reading can be a capped estimate or a fallback and does not identify
a distinct sustaining state.

**Primary battery status** is added when the station reports `0x3020[12]`:
`1` means **Recharging**, `2` means **Discharging**, and other values are
**Unknown**. This describes the station's own battery independently of the
aggregate time type, input power, and expansion-pack status. A short battery
record clears the old status to Unknown; reports without a battery record keep
the last status. The raw byte is retained as `primary_io_status` in diagnostics.

**Primary battery runtime** (`0x3020[7:9]`) remains a separate, disabled-by-default
sensor for compatibility. It preserves the station's value, including zero, and
is never filled from the aggregate duration.

## Writes and acknowledgement

AC output writes use keys `0x0D` and `0x0E`. Key `0x0E` carries the client rules record
that DJI Home 1.6.9 sends with its writes: a u16 LE length followed by the ASCII hex
string `1e00efffff3f`.

Charge limits use key `0x05`: six u32 LE values containing recharge maximum, minimum,
and current limit, followed by discharge maximum, minimum, and current limit. The
sliders and writes use these reported bounds. Missing or inconsistent records make
the controls unavailable. Each write reads fresh limits, changes only the requested
limit fields, and includes `0x0E`.

Charge-limit reads accept GET result `0` (success) or `2` (unsupported keys missing).
Incomplete responses, including result `1` or `3`, prevent the write rather than
being treated as proof that an optional reserve record is absent.

If a fresh `0x06` record is present, the same SET includes it with its stored level
adjusted to `min(max(level, discharge + 5), recharge)`. Availability, switch state,
and any additional bytes are preserved, including when the reserve is not offered
or is switched off. An absent record is not created; an incomplete record prevents
the write. Confirmation requires fresh matching limits and, when included, reserve
readback.

Backup reserve writes use keys `0x06` and `0x0E`. Key `0x06` holds availability
(`1` offered), the switch (`1` on, `2` off), and the level as a u16 LE percentage.
Direct reserve changes require the setting to be offered, change only the requested
switch or level, and preserve any additional bytes. The station stores the level
without checking it. Like DJI Home, the integration limits it to the discharge limit
plus 5 % through the recharge limit, from a fresh `0x05` read.

### Energy Saver

Key `0x18` (`eco_mode`) holds DJI Home's Energy Optimization page. The layout is
derived from DJI Home; integers are little-endian:

| Offset | Width | Field |
| --- | --- | --- |
| `0` | 1 | Available: `1` offered |
| `1` | 1 | Mode: `1` Disable, `2` Scheduled Periods, `3` grid-tied |
| `2` / `3` | 1 each | Discharge During Peak / Charge During Off-Peak: `1` on, other values off; written as `1` or `2` |
| `4` / `8` / `12` | 4 each | Off-peak charging power maximum / minimum / setting (W) |
| `16` | 1 | Grid-tied mode: `2` Max Self-Consumption, `3` Time of Use |
| `17` | 1 | Power adjustment: `1` Automatic, `2` Manual |
| `18` / `22` / `26` | 4 each | Manual recharge power maximum / minimum / setting (W) |
| `30` / `34` / `38` | 4 each | Manual discharge power maximum / minimum / setting (W) |
| `42` | 37 | Linked smart-meter identifier, NUL-padded |
| `79` | 17 | Smart-meter brand, NUL-padded (1.6.9 layout only) |
| tail | 2 | Meter phase bitmask: `1` A, `2` B, `3` A+B, `4` C, `7` A+B+C |
| tail + 2 | 4 | Not used by DJI Home's controls; preserved |
| tail + 6 | 1 | Auto Resume: `1` on, other values off; written as `1` or `2` |

DJI Home 1.6.0 starts the tail at byte 79, giving an 86-byte record. DJI Home 1.6.9
inserts the meter brand there and starts the tail at byte 96, giving 103 bytes. It
reads longer records the same way and drops shorter ones, including 86-byte records.
A Power 2000 on firmware `01.00.1500` reports 86 bytes.
The integration reads the tail from a record of exactly 86 bytes or of at least 103
bytes; with any other length, Meter phase and Auto Resume are unavailable. A record
shorter than 86 bytes makes every Energy Saver control unavailable.

DJI Home shows the page when byte 0 is `1` and the station sets rule 5. The
integration applies the same gate to every control below. Each write reads a fresh
record and fresh station rules inside the operation lock, changes only the named
bytes, and preserves every other byte, including any extended tail. The SET contains
keys `0x18` and `0x0E`, and confirmation requires a fresh `0x18` readback.

**Energy saver mode** shows mode `1` as Disabled, `2` as Scheduled periods, and
mode `3` with grid-tied mode `2` or `3` as Max self-consumption or Time of use.
Other combinations select no option, as in DJI Home, and can be replaced. Selecting
a mode writes only byte 1, plus byte 16 for the grid-tied modes, as DJI Home does;
leaving a grid-tied mode keeps byte 16. Selecting the active mode sends nothing.

- Disabled and Scheduled periods are always offered.
- Scheduled periods and Time of use require at least one price period in a fresh
  `0x16` read, as DJI Home does.
- Grid-tied modes require rule 6 and a byte 16 of `2` or `3`. DJI Home writes byte
  16 only when a grid-tied mode is selected or a meter is bound, so this marks an
  earlier setup there; the integration never constructs one.
- Max self-consumption also requires a linked meter: bytes 42–78, with every NUL
  byte removed, must decode as non-empty UTF-8, as in DJI Home.
- DJI Home additionally lists grid-tied modes only in countries on an online
  allow-list, and writes them only through DJI's cloud, never over BLE. The
  integration has neither check; a Power 2000 on firmware `01.00.1500` accepted
  both grid-tied modes over BLE.

**Discharge during peak periods**, **Charge during off-peak periods** and
**Off-peak charging power** write bytes 2, 3 and 12–15. They are available while
Scheduled periods is the active mode, as DJI Home shows them. Turning a switch on
requires at least one price period in a fresh `0x16` read; without one, DJI Home
asks for periods and stores the switch off. The power must be whole watts within
the reported bounds; DJI Home's slider moves in 10 W steps.

DJI Home shows Auto Resume and the meter phase only in its grid-tied section, which
requires rule 6 and an active grid-tied mode. **Energy saver auto resume** writes the
Auto Resume byte; it also requires rule 17 and a record of known length. DJI Home
asks for confirmation before turning it on. **Meter phase** is a read-only
diagnostic; it also requires a linked meter, Max self-consumption or Time of use
with Automatic power adjustment, and one of the labelled phase values. DJI Home
also hides the phase for single-phase meters, using cloud meter data that is not
available over BLE.

Manual **Recharge power** and **Discharge power** are stored as little-endian uint32
values:

| Setting | Maximum offset | Minimum offset | Setpoint offset |
| --- | --- | --- | --- |
| Recharge power (W) | 18 | 22 | 26 |
| Discharge power (W) | 30 | 34 | 38 |

Both controls require station rules 5 and 6 and grid-tied Time of Use with manual
power adjustment: mode (byte 1) = 3, grid-tied mode (byte 16) = 3, and power
adjustment (byte 17) = 2. They accept integer watts within their own returned
bounds. Recharge power is the manual Time of Use charging setpoint; it is distinct
from the recharge limit (%) and does not configure a general AC charging-power cap.
Invalid bounds or a current value outside the bounds disable only the affected
number. An unsupported option can lower the Recharge power minimum; see
[Energy Saver](energy-saver.md#recharge-power-below-the-station-minimum-unsupported).
For a write below the station's own minimum, a readback of the station's midpoint,
(minimum + maximum) / 2, also confirms the change; the integration then shows the
written value and keeps it in later eco-mode writes instead of the midpoint.

The **Power adjustment** selector changes only byte 17: **Automatic** = 1,
**Manual** = 2. It requires an existing grid-tied Time of Use configuration and
preserves both watt setpoints and all other settings. Automatic also requires a
linked smart meter; link it in DJI Home first. Both watt numbers are available only
in Manual with valid reported limits.

The Energy Saver encoding and mode checks come from DJI Home. On a Power 2000
(`01.00.1500`), every mode change in DJI Home modified only bytes 1 and 16, matching
the integration. Hardware-tested over BLE on that station:

- All four modes, both Scheduled periods switches, and off-peak charging power
  (confirmed by readback), plus the meter phase reading in Max self-consumption
  ([issue 61](https://github.com/zuyan9/ha-dji-power-ble/issues/61)).
- Manual recharge and discharge power
  ([issue 62](https://github.com/zuyan9/ha-dji-power-ble/issues/62)).

Not yet hardware-tested: writing Auto Resume or Power adjustment, actual
charging/discharging behavior of the Scheduled periods switches, and the Power Auro
2000 Elite (which shares the Power 2000's app profile).

### Electricity price periods

The **Set electricity price time periods** action replaces the complete tariff
schedule in key `0x16`. Scheduled Periods and Time of Use share this list.
Each period starts with ten bytes: a type, a recurrence type, a 32-bit weekday mask,
and four bytes for the start/end hours and minutes. The list uses outer key `0x1016`
with individual key `0x0016` records on writes. On reads, each nested record is
decoded using the tariff schema, independent of its child tag. Structurally valid
station schedules can contain overlaps and remain readable by the sensor and editor.
Outgoing schedules allow up to eight periods per tariff type and reject overlaps,
including across midnight and week boundaries. The editor retains the original
snapshot for conflict detection while overlaps are corrected. Schedules use the
station's timezone without changing it. An explicit empty list is distinct from an
omitted or malformed key.

A row can be longer than these ten schedule bytes. DJI Home 1.6.9 reads and writes
ten-byte rows, and DJI Home 1.7.5 appends a 32-bit price to each row. The integration
reads rows of ten or more bytes and decodes the schedule bytes only: it neither shows
nor edits prices, and it does not interpret anything a station stores after the
schedule. A row shorter than ten bytes, or one with an unknown type or recurrence
type, an invalid weekday mask, a time outside 00:00–23:59 (an end at 24:00 included)
or equal start and end times, makes the whole list unreadable, as does a list with
more than eight periods of one type. The record then stays in the diagnostics
download as `key_16`, as long as the station returns it.

Rows are written in the length the station reports:

- A period the station already reports is written back as the row it reported, byte
  for byte, so whatever it reported after the schedule bytes is sent back unchanged.
  Periods are matched by type, days and times, not by position. If the station
  reports a period more than once, the first of its rows is used.
- A new or changed period is written as the ten schedule bytes followed by zero bytes
  up to the station's row length, which leaves everything after the schedule empty.
- If the rows of a list differ in length, each unchanged row keeps its own length and
  new or changed periods use the longest one.
- An empty list has no row to take the length from. The integration then uses the
  row length the station last reported during the current connection, or ten bytes
  if it has reported no row since connecting.
- On a station whose rows all have ten bytes, rows are encoded from their fields, so
  it receives the same bytes as before.
- A list that does not fit in one DUML frame is refused before anything is written.
  Sixteen fifteen-byte rows are a 355-byte frame.

Schedule writes require a valid list, Eco availability and rule 5 on any known
model. They read fresh schedule, Eco configuration and rules, preserve the selected
mode, and include a client rules record in key `0x0E`: the same one as AC output
writes for a station with ten-byte rows, and the DJI Home 1.7.1 record
(`1f00efffff7f`), which the timeout selectors and the type-1 cable also send, for a
station with longer rows. Both keys require successful acknowledgements, followed by
matching tariff readback, which compares the decoded schedule. Rows longer than ten
bytes that were written back as reported are also compared, byte for byte, with the
rows the station reports afterwards. A difference there does not fail the write,
because the schedule is saved; it is logged as a warning that shows both rows. At
debug level, each write logs the row lengths reported and written and the rules
record sent. Clearing the last period is rejected while scheduled or grid operation
is active. Schedule entities appear when those capabilities are discovered. The codec
and offline confirmation tests do not establish physical schedule execution.

Saving ten-byte rows from the Configure editor was confirmed by an owner
([issue 26](https://github.com/zuyan9/ha-dji-power-ble/issues/26)). Rows longer than
ten bytes are not yet confirmed on hardware, for reading or for writing: they were
reported for a Power Auro 2000 Elite
([issue 61](https://github.com/zuyan9/ha-dji-power-ble/issues/61)), and no record
from such a station has been seen. DJI Home is not known to write rows longer than
fourteen bytes, so rows written in a greater length follow what the station reports
and not what the app sends.

### Acknowledgement and confirmation

A `0x63` response contains a four-byte status for each requested key. Every key must be
present with status zero. An acknowledgement means the command was accepted, not that
the new state is already observable, so the client polls keyed configuration until the
requested values appear or the operation times out.

The first confirmation read follows the acknowledgement immediately. If the reported
values do not match, the client makes up to eight further attempts, waiting two
seconds between attempts. Each read also has a transport timeout. AC output is
confirmed with an explicit `0x0D` GET, percentage limits with `0x05` and any included
reserve with `0x06`, Energy Saver controls with `0x18`, and tariff periods with
`0x16`. Unrelated expansion-battery or configuration reads are excluded from write
confirmation. Cached values cannot substitute for missing readback fields.
Writes remain serialized until confirmation completes, and confirmed values are
published immediately regardless of the Home Assistant update interval.

## SDC and car-charger configuration

Optional SDC controls are discovered on every known model when configuration
reports supported rows and the applicable station rules. A telemetry
interface alone is insufficient to create a switch.

Key `0x04` (`accessories`) lists attached accessories in 33-byte rows: a 16-byte
serial number, the accessory type, and a 16-byte ASCII firmware version. The
integration keeps only the type and firmware and matches each row to a reported port
by type and port order. It reads this key with the charger settings every 30 seconds.

Key `0x0A` (`car_charges`) contains nested charger rows with a 65-byte fixed prefix:

| Byte offset | Field | Encoding |
| --- | --- | --- |
| 0 / 1 / 2 | Interface type / sequence / accessory type | u8 each |
| 3 / 4 | Switch / operation mode | u8 each |
| 5 / 9 / 13 | Car-to-station power maximum / minimum / setting | u32 LE, W |
| 17 / 21 / 25 | Station-to-car power maximum / minimum / setting | u32 LE, W |
| 29 / 33 / 37 | Car-to-station voltage maximum / minimum / setting | u32 LE, 0.01 V |
| 41 / 45 / 49 | Station-to-car voltage maximum / minimum / setting | u32 LE, 0.01 V |
| 53 / 57 / 61 | Auto voltage maximum / minimum / setting | u32 LE, 0.01 V |

Switch values are `1` enabled and `2` disabled. Modes are `1` Auto, `2` Recharge
(car to station), and `3` Charge (station to car). Supported charger types are
`3` (1 kW) and `4` (1.8 kW Solar/Car); supported interfaces are `5` (SDC) and
`6` (SDC Lite). The sequence is taken from the reported row, including zero.
A 1.8 kW charger has a row only while it reports a vehicle on its shared Car/Solar
input; with solar panels there, that input is a form `1` accessory row instead. The
charger classifies the input itself, and no key selects the classification.
The implementation exposes the switch, the mode, and all five settings. A setting
is available and writable only while the charger is enabled in a mode where DJI Home
shows it, and only with valid bounds for that field:

| Mode | Settings |
| --- | --- |
| `2` Recharge | Car-to-station power and voltage |
| `3` Charge | Station-to-car power and voltage |
| `1` Auto, rule 0 set | Both powers and the Auto voltage |
| `1` Auto, rule 0 clear or no rules | Both powers and both direction voltages |

Accessory type `1` is the Car Power Outlet to SDC cable. It only exposes the
car-to-station power setting, in whole watts, within the row's reported bounds.
The captured SDC 1 row offered 0–100 W. A matching interface telemetry row must
still report the cable on that port when the SET is sent. A settings row can
remain after the cable is unplugged.

Key `0x0E` (`rules`) holds the station's own rules, which differ from the client
record sent with writes. The value is a u16 LE text length followed by ASCII hex,
which the station can end with NUL. The hex decodes to a u16 LE rule count and a
little-endian mask; rule *n* is set when *n* is below the count and mask bit *n* is
`1`. As in DJI Home, text shorter than four characters means no rules.

Not every station returns `0x0E` to a GET. The Power 1000 V2 leaves it out of every
GET reply, including DJI Home's settings request, and sends it in the `0x62`
settings report it pushes about every ten seconds. DJI Home takes the rules from
that report. The integration accepts rules from settings reports and from any GET
reply that contains them. It requests `0x0E` at connection, with every accessory
refresh and before rule-dependent writes; a complete reply without it keeps the
last reported rules. Malformed rules or a failed read make the rules unknown, as
they are before the station first reports them. Unknown rules leave the Auto layout
with only the two powers and make SDC/USB switches and rule-gated energy controls
unavailable.

Key `0x0D` (`power_sw`) contains nested rows beginning with three bytes:
`type, sequence, switch`. AC is type `2` (the legacy main output uses sequence `1`);
USB-A and USB-C use types `3` and `4`, SDC and SDC Lite use `5` and `6`, and the
car outlet uses `7`. All use the reported sequence, including zero. AC and car
outlets need valid matching rows; SDC and USB additionally need rule 11. These
checks apply to discovery, availability and fresh write validation on every known
model.

Port writes read the complete switch list and request the station rules inside the
operation lock. Rule 21 selects the full list; a clear bit selects only the addressed
row. Both forms change only its switch byte and preserve extended row bodies. A
complete response without a rules record keeps the last reported rules. Unknown
rules cannot select a write policy, so the write is refused. The client rules
declaration included in SET is separate from the station rules used for these
decisions.

SET uses child tags `0x000A` and `0x000D` inside outer properties `0x100A` and
`0x100D`. Readback child tags can differ; parsing follows the enclosing property's
schema while validating every nested length. Row bodies and unknown extended tails
are retained during edits. Truncated rows or duplicate port identities invalidate
the snapshot rather than selecting an ambiguous target.

Accessory SETs include the client rules key `0x0E`. The type-1 cable and the
timeout selectors use the declaration captured from DJI Home 1.7.1
(`1f00efffff7f` as ASCII hex). The existing charger and port switch paths use
the declaration captured from DJI Home 1.6.9.

Each written key must return zero status. Confirmation uses a fresh targeted GET
(`00 0a 10` or `00 0d 10`) and matches the addressed row, with immediate first
read and the existing retry policy. A successful ACK can precede or accompany an
ineffective setting, so it cannot substitute for matching readback. Readback itself
does not prove physical charging or switching behavior.

## Known limits

- HMS `0x66` reports remain raw diagnostics; active-alarm entities are not implemented.
- Consumer rows, such as drone-battery charging, remain raw diagnostics.
- Cell-level BMS values are not present on the known app-facing BLE command path.
- Writes remain experimental on models without model-specific hardware tests.

Treat the `pair_key` as a password. Do not publish credentials, device identifiers,
diagnostics containing private data, or raw captures.
