# DJI Power BLE for Home Assistant

Local Bluetooth monitoring and control for DJI Power stations. Runtime traffic goes
directly between Home Assistant and the device; DJI cloud access is optional and is
used only during setup to retrieve the device's local credential.

> Unofficial community project. Not affiliated with or endorsed by DJI.

## Device support

| Model | Status |
| --- | --- |
| DJI Power 1000 V2 | Hardware-tested |
| DJI Power 1000 Mini | [Hardware-tested](https://github.com/zuyan9/ha-dji-power-ble/issues/4) |
| DJI Power 1000 | [Hardware Tested](https://github.com/zuyan9/ha-dji-power-ble/issues/10)|
| DJI Power 2000 | [Hardware Tested](https://github.com/zuyan9/ha-dji-power-ble/issues/17) |
| DJI Power Auro 2000 Elite | Untested; uses the Power 2000 protocol profile |

## Features

- Monitor:
  - Battery level, remaining time, charging time, temperature, charging status, primary battery status
  - Input, output, AC, USB, SDC, etc. power readings, [grid-tied AC port output](docs/energy-saver.md)
  - Expansion battery devices with battery level and pack diagnostics
  - Firmware, battery cycle, timezone, display, reserve, cloud status, and [Bluetooth source](docs/troubleshooting.md#station-keeps-disconnecting)
- Control:
  - AC output control, car outlet switch
  - Discharge and recharge limit, AC recharge speed control
  - [USB-A and USB-C output switches](docs/accessory-controls.md#usb-outputs)
  - Solar accessory [custom backup reserve level](docs/backup-reserve.md)
  - SDC accessory [info and controls](docs/accessory-controls.md)
  - Device, screen, and AC output timeout settings (Power 1000 V2), and light control
  - [Energy Saver](docs/energy-saver.md) mode, Scheduled periods, Time of use, and [electricity price periods](docs/time-periods.md)
  - Low battery alarm switch


## Requirements

- DJI Power Station set up and linked to the DJI account in the DJI Home app
- Home Assistant 2026.8 or newer with Bluetooth, local adapter or Bluetooth proxy

<!-- ha-marketplace:exclude-start -->
## Installation

### Marketplace

[![Open your Home Assistant instance and open this repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=zuyan9&repository=ha-dji-power-ble&category=integration)

Click the badge above, or search for **DJI Power BLE** in **Settings → Marketplace**
(or [HACS](https://hacs.xyz/)), install it, and
restart Home Assistant if prompted.

If it does not appear yet, add `https://github.com/zuyan9/ha-dji-power-ble` as a
custom Integration repository.

### Manual

Copy `custom_components/dji_power_ble` into `config/custom_components/` and
restart Home Assistant.
<!-- ha-marketplace:exclude-end -->

## Setup

Add **DJI Power BLE** from Settings → Devices & services. A nearby station should also be
discovered automatically. The setup flow offers three credential paths:

1. **DJI account** — sign in and solve captcha. The integration reads the
   station's `pair_key`, then discards the password and member token.
2. **Existing DJI member token** — use an [`x-member-token`](https://github.com/xn0tsa/dji-home-credential-extractor) once to fetch the key.
3. **Manual pair key** — enter the BLE address and 32-character key directly
   ([recover it from Android](docs/troubleshooting.md#recover-your-pair-key)).

Only the pair key and device metadata are stored. Normal operation is local BLE.

A DJI Power station accepts only one BLE central at a time. Temporarily disable
or unload the HA config entry when you need to use the DJI Home app via BLE in
offline mode. The app still works via WiFi for cloud access.

If a station that worked before is no longer found or rejects its pair key,
[power-cycle it](docs/troubleshooting.md#station-stops-advertising-or-rejects-authentication).

## Technical documentation

- [Architecture](docs/architecture.md)
- [BLE protocol reference](docs/protocol.md)
- [Troubleshooting and capture tools](docs/troubleshooting.md)

## Development

The test suite is deterministic and requires neither Home Assistant nor Bluetooth
hardware:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install "cryptography>=44.0.0" aiohttp voluptuous bleak
.venv/bin/python -m unittest discover -v
uvx ruff check custom_components tests scripts
```

The suite includes captured keyed config and `0x61` report payloads, nested interface
trees, Power 1000 encryption vectors, DUML fragmentation/recovery, advertisement model
data, the 64-bit keyed timestamp, charge-limit preservation, and per-key SET
acknowledgements.

## Known gaps

- `0x66` HMS alarm reports remain diagnostics-only; no active-alarm entity is
  implemented.
- SDC rows other than recognized accessory inputs, such as drone-battery charging,
  appear only in diagnostics until their meaning is established.
- Cell-level BMS values are not present on the known app-facing BLE command path.
- DJI can change the optional account-login endpoints at any time.


## References and other useful links

- Reverse engineering of the DJI Power SDC port protocol: [elecblu-byte](https://github.com/elecblu-byte)/[dji-power-sdc-protocol](https://github.com/elecblu-byte/dji-power-sdc-protocol)
- Home Assistant integration for DJI Power series: [hiromo](https://github.com/hiromo)/[ha-dji-power-bt](https://github.com/hiromo/ha-dji-power-bt)
