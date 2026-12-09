# Electricity price periods

The **Scheduled periods** and **Time of use (TOU)** modes of
[Energy Saver](energy-saver.md) share one schedule of peak and off-peak periods. Its
sensor and editor appear on supported stations that offer Energy Saver and report a
valid schedule, even an empty one, shortly after the station connects.

## Sensor

**Electricity price time periods** shows the number of periods. It is unavailable
while the schedule is missing or malformed. Attributes:

- `periods`: the full schedule.
- `timezone_offset_min`: the station's UTC offset in minutes, when reported.

## Edit in Home Assistant

Open **Settings → Devices & services → DJI Power BLE → Configure → Electricity
price periods** to edit the station's current schedule. Overlapping periods already
on the station, including across Sunday midnight, still show here and in the sensor;
correct them before saving.

## Automations

In the **DJI Power BLE: Set electricity price time periods** action, select your
station and add each period under **Time periods**. The form does not load the
station's schedule.

**Each run replaces all peak and off-peak periods**, so include every period you want
to keep.

The action is also available under **Settings → Tools → Actions**, or in YAML:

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

- `type` is `peak` or `off_peak`.
- Omit `days`, or leave it blank in the form, for every day. Otherwise list any of
  `mon`, `tue`, `wed`, `thu`, `fri`, `sat`, `sun`.
- Write times in quotes as 24-hour `HH:MM`. The time picker's `HH:MM:00` also works;
  seconds must be `00`.
- Times use the **station's local time zone**, which may differ from Home
  Assistant's. The action does not change the station's time zone or apply Home
  Assistant's daylight saving rules.
- Start and end must differ. An end earlier than the start spans midnight, starting
  on each selected day.
- Periods must not overlap, including across midnight or from Sunday to Monday;
  adjacent periods are allowed.
- Up to eight peak and eight off-peak periods.

## Prices from DJI Home

Newer DJI Home versions store an electricity price with each period, which Home
Assistant neither shows nor edits. Where a station reports more than the schedule for
its periods:

- Unchanged periods are written back exactly as the station reported them.
- Added or changed periods, also from automations, have no price until you set one in
  DJI Home, even if you change them back.
- If the station then reports other data for an unchanged period, the schedule is
  still saved and the Home Assistant log shows a warning with both versions.

Not yet confirmed on hardware: such periods were reported for the Power Auro 2000
Elite, which has not been tested.

## Clearing the schedule

1. Turn off **Scheduled periods** and the grid-tied modes: set
   [Energy saver mode](energy-saver.md) to **Disabled**, or switch modes in DJI Home.
2. Clear the schedule in **Configure**, or with `periods: []` in YAML. Deleting the
   last row in the action form may remove the required field instead of sending an
   empty list.
