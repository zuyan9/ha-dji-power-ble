# Troubleshooting

These steps should work on every model. Start with the HA logs; capture Bluetooth
traffic if they are not enough.

| Where the problem occurs | Use |
| --- | --- |
| Home Assistant, including ESPHome proxies | [HA debug logs](#home-assistant-logs) |
| Direct Bluetooth discovery or communication | [`scan`, then `capture`](#local-ble-tools) |
| DJI Home, or comparing app behavior | [Android HCI capture](#dji-home-app-captures), then `decode` |

## Station stops advertising or rejects authentication

If a station that worked before is no longer found over Bluetooth ("no recent
advertisement") or rejects its pair key ("station rejected authentication
(status=03)"), power-cycle it. This has been reported after long uptime. Restarting HA
does not reset the station.

1. Unplug the AC input and any other input.
2. Hold the power button until the screen is completely dark; its outputs turn off.
3. Turn the station on. The integration reconnects when it advertises again.

## Station keeps disconnecting

The **Bluetooth source** diagnostic sensor shows the adapter or proxy holding the
connection. Its `rssi_at_connection` attribute is the station's signal strength there
just before connecting. It is not updated live: the station stops advertising while
connected.

A weak signal or a busy adapter can cause repeated disconnects: move the station or
adapter closer, or set **Bluetooth connection source** to **Automatic** so Home
Assistant can use any adapter or proxy.

## Home Assistant logs

Close DJI Home. In **Settings → Devices & services → DJI Power BLE**, enable debug
logging, reproduce the problem once, then disable logging and download the log.
Temporarily disable the entry if it keeps reloading. See
[HA's logging instructions](https://www.home-assistant.io/docs/configuration/troubleshooting/#debug-logs-and-diagnostics).

If setup fails before that menu is available, merge this into `configuration.yaml`
and restart HA. Remove it and restart again after collecting logs:

```yaml
logger:
  logs:
    custom_components.dji_power_ble: debug
```

Restart HA after updating the integration to get newly added logging.

## Keep the station connected during HA restarts and reloads

In the integration options, **Bluetooth connection source** defaults to **Automatic**.
With one local adapter selected, the station stays unavailable if that adapter
disconnects, instead of switching to another adapter or proxy.

Selecting a local Linux adapter also allows
**Keep connection during HA restarts and reloads (local adapters only)**. It attempts
to keep the connection through HA Core restarts, and reloads reuse it.
Saving with **Automatic** turns it off.

- BlueZ and the adapter must keep running.
- It cannot preserve a connection through a host reboot, Bluetooth reset, loss of
  range, or an ESPHome proxy.
- Disabling or removing the entry still disconnects.
- Switching adapters or changing credentials needs a new connection and
  authentication.
- It may help avoid fresh authentication after long uptime, but cannot fix a station
  that already rejects it;
  [power-cycle that station](#station-stops-advertising-or-rejects-authentication).

## Local BLE tools

[`scripts/dji_power_debug.py`](../scripts/dji_power_debug.py) uses the integration's
code, so keep `scripts/` and `custom_components/` together. Offline decoding needs only
Python 3.11+; scanning and capturing also need:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install "bleak>=3.0" "bleak-retry-connector>=3.5" "cryptography>=44.0.0"
```

`scan` and `capture` need a local Bluetooth adapter, not an ESPHome proxy or HA's
discovery cache. Disable the station's HA entry, close DJI Home, keep the station
nearby, and run:

```bash
.venv/bin/python scripts/dji_power_debug.py scan --output artifacts/scan.jsonl
.venv/bin/python scripts/dji_power_debug.py capture \
  --address DEVICE_IDENTIFIER --output artifacts/station.jsonl
python3 scripts/dji_power_debug.py decode artifacts/station.jsonl \
  --output artifacts/report.jsonl
```

- Use the identifier `scan` returns (a UUID on macOS) as `DEVICE_IDENTIFIER`.
- `capture` asks for the existing pair key, authenticates and listens for 30 seconds.
  It does not change settings, link accounts or update firmware. If it fails, the
  partial capture is kept.
- To run a command again, use a new `--output` name.
- Re-enable the HA entry afterwards.
- `--help` lists each command's options.
- Live captures depend on the protocol the integration currently implements.
- `decode` reports only checksum-valid DUML frames, not raw Bluetooth packets.

## DJI Home app captures

To compare the integration with DJI Home, capture an Android Bluetooth HCI log:

1. Make sure the station is set up in DJI Home, and disable its HA entry.
2. Turn off the phone's Wi-Fi and cellular data, keeping Bluetooth on, so DJI Home
   cannot use the cloud.
3. Enable Android Developer options (usually: tap **Build number** seven times in
   **Settings → About phone**).
4. In Developer options, set **Bluetooth HCI snoop log** to **Enabled** or **Full**.
   Turn Bluetooth off and on before opening DJI Home so logging starts, then disconnect
   other Bluetooth devices.
5. Open DJI Home. It should connect over Bluetooth and might show "Network
   Unavailable", which is expected. Browse until readings appear, and optionally change
   a few settings.
6. Use **Developer options → Take bug report** (choose **Full** if available), wait for
   the completion notification, and export the zip file; see
   [Android's bug-report guide](https://developer.android.com/studio/debug/bug-report#bugreportdevice).
7. Close DJI Home, turn off the snoop log, and turn Bluetooth off and on. Turn Wi-Fi and
   cellular data back on, and re-enable the HA entry.
8. Extract the zip file and search for `btsnoop_hci.log`, often under `FS/data/misc/bluetooth/logs/`. 
   Attach this log file to the Github issue, or share it privately with the maintainer
   (since this may contain sensitive information such as pair_key and device identity).
9. To refresh the Bluetooth pair key, reset the power station, set it up in DJI Home app
   and HA again.

## Inspect and share

Default HA reports contain metadata, not names, addresses, credentials, or payloads.
For private payload inspection, add `--raw` to `decode`; optionally filter with
`--command 0x66` (HMS), `0x61` (reports) or `0x62` (configuration). Known
credential-bearing authentication requests stay hidden even with `--raw`.

Keep raw captures, raw reports, and complete HA logs private. Review excerpts before
sharing. Capture one station at a time. Output files are never overwritten and use
owner-only permissions on POSIX; the examples keep them in git-ignored `artifacts/`.
When reporting a problem, include:

- model
- station and dongle firmware
- integration and HA versions
- Bluetooth adapter or proxy
- steps to reproduce
- expected and actual behavior
