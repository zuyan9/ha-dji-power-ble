# Troubleshooting

These steps apply to every supported model. Start with Home Assistant logs; capture
Bluetooth traffic only if the logs are not enough.

| Where the problem occurs | Use |
| --- | --- |
| Home Assistant, including ESPHome proxies | [HA debug logs](#home-assistant-logs) |
| Direct Bluetooth discovery or communication | [`scan`, then `capture`](#local-ble-tools) |
| DJI Home, or comparing app behavior | [Android HCI capture](#dji-home-app-captures), then `decode` |

## Station stops advertising or rejects authentication

If a previously working station is no longer found (`no recent advertisement`) or
rejects its pair key (`station rejected authentication (status=03)`), power-cycle it.
This has been reported after long uptime; restarting Home Assistant does not reset the
station.

1. Unplug AC and all other power inputs.
2. Hold the power button until the screen goes completely dark (outputs turn off).
3. Turn the station back on; the integration reconnects once it advertises again.

## Station keeps disconnecting

The **Bluetooth source** diagnostic sensor shows the adapter or proxy holding the
connection. Its `rssi_at_connection` attribute records signal strength just before
connecting; it does not update live because the station stops advertising while
connected.

A weak signal or busy adapter causes disconnects. Move the station or adapter closer, or
set **Bluetooth connection source** to **Automatic** so Home Assistant can use any
adapter or proxy.

## Home Assistant logs

Close DJI Home. In **Settings → Devices & services → DJI Power BLE**, enable debug
logging, reproduce the issue once, then disable logging and download the log.
Temporarily disable the entry if it keeps reloading. See
[HA's logging instructions](https://www.home-assistant.io/docs/configuration/troubleshooting/#debug-logs-and-diagnostics).

If setup fails before that menu is available, add this to `configuration.yaml` and
restart Home Assistant (remove it and restart again afterward):

```yaml
logger:
  logs:
    custom_components.dji_power_ble: debug
```

Restart Home Assistant after updating the integration to pick up newly added logging.

## Keep the station connected during HA restarts and reloads

In integration options, **Bluetooth connection source** defaults to **Automatic**.
Selecting a specific local adapter pins the station to it—if that adapter disconnects,
the station stays unavailable instead of failing over to another adapter or proxy.

Selecting a local Linux adapter also enables **Keep connection during HA restarts and
reloads (local adapters only)**, which attempts to hold the connection across HA Core
restarts and reuse it on reloads. Saving with **Automatic** turns it off.

- BlueZ and the selected adapter must stay running.
- Connections cannot survive a host reboot, Bluetooth reset, loss of range, or an
  ESPHome proxy.
- Disabling or removing the entry still disconnects.
- Switching adapters or changing credentials requires a new connection and
  authentication.
- This may avoid fresh authentication after long uptime, but cannot recover a station
  that already rejects it—[power-cycle the
  station](#station-stops-advertising-or-rejects-authentication).

## Local BLE tools

[`scripts/dji_power_debug.py`](../scripts/dji_power_debug.py) shares the integration's
code, so keep `scripts/` and `custom_components/` together. Offline decoding needs only
Python 3.11+; `scan` and `capture` also need:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install "bleak>=3.0" "bleak-retry-connector>=3.5" "cryptography>=44.0.0"
```

`scan` and `capture` require a local Bluetooth adapter—not an ESPHome proxy or Home
Assistant's discovery cache. Disable the station's HA entry, close DJI Home, keep the
station nearby, and run:

```bash
.venv/bin/python scripts/dji_power_debug.py scan --output artifacts/scan.jsonl
.venv/bin/python scripts/dji_power_debug.py capture \
  --address DEVICE_IDENTIFIER --output artifacts/station.jsonl
python3 scripts/dji_power_debug.py decode artifacts/station.jsonl \
  --output artifacts/report.jsonl
```

- Pass the identifier returned by `scan` (a UUID on macOS) as `DEVICE_IDENTIFIER`.
- `capture` prompts for the existing pair key, authenticates, and listens for
  30 seconds. It never changes settings, links accounts, or updates firmware. Partial
  captures are kept if it fails.
- Use a new `--output` path each time; existing files are never overwritten.
- Re-enable the HA entry afterward.
- Pass `--help` to any command for all options.
- Live captures depend on the protocol currently implemented by the integration.
- `decode` outputs only checksum-valid DUML frames, not raw Bluetooth packets.

## DJI Home app captures

To compare the integration with DJI Home, capture an Android Bluetooth HCI log:

1. Confirm the station is set up in DJI Home, and disable its HA entry.
2. Turn off Wi-Fi and cellular data on the phone (keeping Bluetooth on) so DJI Home
   cannot use the cloud.
3. Enable Android Developer options (usually: tap **Build number** seven times under
   **Settings → About phone**).
4. In Developer options, set **Bluetooth HCI snoop log** to **Enabled** or **Full**.
   Toggle Bluetooth off and on to start logging, and disconnect other Bluetooth devices.
5. Open DJI Home. It should connect over Bluetooth ("Network Unavailable" is expected).
   Browse until readings appear, and optionally change a few settings.
6. Run **Developer options → Take bug report** (**Full** if available), wait for the
   notification, and export the zip; see
   [Android's bug-report guide](https://developer.android.com/studio/debug/bug-report#bugreportdevice).
7. Close DJI Home, turn off the HCI snoop log, toggle Bluetooth off and on, re-enable
   Wi-Fi and cellular data, and re-enable the HA entry.
8. Unzip the bug report and locate `btsnoop_hci.log` (often under
   `FS/data/misc/bluetooth/logs/`). Share it privately with the maintainer rather than
   posting it on a public GitHub issue, as it can contain your `pair_key` and device
   identity.
9. To rotate the Bluetooth pair key afterward, reset the station and set it up again in
   DJI Home and Home Assistant.

## Inspect and share

By default, `decode` reports contain only metadata—no names, addresses, credentials, or
payloads. For private payload inspection, pass `--raw` to `decode` and optionally filter
with `--command 0x66` (HMS), `0x61` (reports), or `0x62` (configuration). Known
credential-bearing authentication requests stay redacted even with `--raw`.

Keep raw captures, raw reports, and complete Home Assistant logs private, and review
excerpts before sharing. Capture one station at a time. Output files are never
overwritten and use owner-only permissions on POSIX; the examples save them in
git-ignored `artifacts/`.

When reporting an issue, include:

- Station model
- Station and dongle firmware versions
- Integration and Home Assistant versions
- Bluetooth adapter or proxy
- Steps to reproduce
- Expected vs. actual behavior
