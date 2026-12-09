# Electricity price periods

**Scheduled periods** and **Time of use (TOU)** in [Energy Saver](energy-saver.md) share
one schedule of peak and off-peak periods. The sensor and editor appear shortly after
connection on supported stations that offer Energy Saver and report a valid schedule
(including an empty one).

## Sensor

**Electricity price time periods** reports the number of periods and becomes unavailable
if the schedule is missing or malformed. Attributes:

- `periods`: full schedule.
- `timezone_offset_min`: station UTC offset in minutes, when reported.

## Edit in Home Assistant

Open **Settings → Devices & services → DJI Power BLE → Configure → Electricity price
periods** to edit the station's current schedule. Existing overlapping periods
(including across Sunday midnight) still appear here and in the sensor; fix them before
saving.

## Automations

Use **DJI Power BLE: Set electricity price time periods**, select your station, and add
periods under **Time periods**. The form does not load the existing schedule.

**Each run replaces all peak and off-peak periods**, so include every period you want to
keep.

Also available under **Settings → Tools → Actions**, or in YAML:

```yaml
action: dji_power_ble.set_time_periods
data:
  device_id: YOUR_STATION_DEVICE_ID
  periods:
    - type: off_peak
      start: "00:30"
      end: "05:30"
    - type: peak
      days: [mon, tue, wed, thu, fri]
      start: "16:00"
      end: "20:00"
```

- `type`: `peak` or `off_peak`.
- `days`: omit (or leave blank / select all seven days in the form) for every day;
  otherwise list any of `mon`, `tue`, `wed`, `thu`, `fri`, `sat`, `sun`.
- `start` / `end`: quoted 24-hour `HH:MM` (`HH:MM:00` from the time picker also works;
  seconds must be `00`). Start and end must differ; an end earlier than the start spans
  midnight from each selected day.
- Times use the **station's local time zone**, which may differ from Home Assistant's.
  The action does not change the station's time zone or apply Home Assistant's DST
  rules.
- Periods cannot overlap, including across midnight or Sunday–Monday; adjacent periods
  are allowed.
- Up to eight peak and eight off-peak periods.

## Prices from DJI Home

Newer DJI Home versions store a price with each period, which Home Assistant neither
shows nor edits. On stations reporting extra per-period data (reported on the Power Auro
2000 Elite; not yet confirmed on hardware):

- Unchanged periods are written back byte for byte as reported.
- Added or edited periods (including from automations) have no price until set in DJI
  Home, even if later changed back.
- If the station subsequently reports different data for an unchanged period, the
  schedule still saves and Home Assistant logs a warning with both versions.

## Clearing the schedule

1. Set [Energy saver mode](energy-saver.md) to **Disabled** (in Home Assistant or DJI
   Home) so **Scheduled periods** and grid-tied modes are off.
2. Clear the schedule in **Configure**, or pass `periods: []` in YAML. Deleting the last
   row in the action form may remove the required `periods` field instead of sending an
   empty list.
