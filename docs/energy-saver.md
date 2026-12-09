# Energy Saver

DJI Home's **Energy Optimization** page sets how the station uses its battery with the
grid. On a station that offers the page, Home Assistant adds these entities:

| Entity | Available | Behavior |
| --- | --- | --- |
| Energy saver mode | While the page is offered | Disabled, Scheduled periods, Max self-consumption or Time of use (TOU). |
| Discharge during peak periods, Charge during off-peak periods | While Scheduled periods is selected | Turning either on needs [price periods](time-periods.md). |
| Off-peak charging power | While Scheduled periods is selected | Watts within the station's limits, in 10 W steps like DJI Home. |
| Energy saver auto resume | While a grid-tied mode is selected, on stations that offer it | Resumes Energy Saver when the AC port reconnects to the grid. Read the [warning](#auto-resume) first. |
| Meter phase | While the linked smart meter steers the station (diagnostic) | The phase DJI Home set for the meter: A, B, C, A+B or A+B+C. |
| Power adjustment | While Time of use is selected | **Manual** uses Recharge power and Discharge power. **Automatic** needs a smart meter linked in DJI Home and lets it steer the station. |
| Recharge power, Discharge power | In Time of use with Manual power adjustment | Whole watts within the station's limits. |
| Grid-tied AC port output | On stations that offer grid-tied modes | Watts fed into the grid through the AC input port: DJI Home's Grid-Tied AC Port output. |

- An entity appears the first time the station reports it, and is unavailable while it
  is not reported. Changes made in DJI Home show up within 30 seconds.
- **Grid-tied AC port output** reads 0 W while the port feeds nothing, for example
  while the station charges. The port's input is the **Charging input** sensor.
- **AC output** covers only the AC sockets, so **Output power** is roughly the
  grid-tied port's output plus the AC, USB and SDC outputs.

## Selecting a mode

- **Disabled** and **Scheduled periods** are always offered.
- **Scheduled periods** and **Time of use** need at least one
  [electricity price period](time-periods.md). Set the periods first.
- The grid-tied modes, **Max self-consumption** and **Time of use**, appear only on
  stations that offer them, and only after grid-tied operation was set up in DJI Home
  (a grid-tied mode selected or a meter linked there). They then stay listed, so you
  can switch back.
- **Max self-consumption** also needs a smart meter linked in DJI Home; the meter then
  steers the station.
- If the station reports a mode that DJI Home does not label, the selector shows no
  option; choosing one replaces it, as in DJI Home.

Home Assistant never sets up grid-tied operation, links or configures a meter, or
changes the meter phase; do these in DJI Home. DJI Home also checks an online list of
countries where grid-tied modes are allowed; Home Assistant cannot, and relies on the
earlier DJI Home setup.

> [!WARNING]
> Before each grid-tied selection, DJI Home reminds you that the AC input port must be
> secured with screws, as described in DJI's Grid-Tied Installation Manual. Home
> Assistant cannot show that reminder. Only select or automate grid-tied modes on an
> installation that DJI Home has set up for them.

DJI Home selects grid-tied modes only through DJI's cloud, never over Bluetooth. Home
Assistant selects them over Bluetooth, so a station could refuse them; Home Assistant
then reports that the station did not apply the change. Whether a grid-tied mode keeps
working without internet access is not known; meter readings likely reach the station
over the local network.

## Auto resume

As DJI Home explains, Energy Saver becomes unavailable when the AC port is
disconnected from the grid. **Energy saver auto resume** resumes it when the port
reconnects.

> [!WARNING]
> Turn **Energy saver auto resume** on only while the station is connected to the
> household electrical network. DJI Home warns that moving the station between other
> grids, such as RVs or microgrids, with the setting on can damage it. DJI Home asks
> you to confirm that warning before turning the setting on; Home Assistant cannot, so
> turn it on only after reading it.

## Recharge power below the station minimum (unsupported)

The station reports a minimum for Time of use **Recharge power** (600 W on a Power
2000), and DJI Home never goes below it. To go lower anyway, set **Recharge power
minimum** in **Settings → Devices & services → DJI Power BLE → Configure →
Advanced**. **Advanced** appears on stations that offer grid-tied modes. Leave the
field blank to use the station's minimum again. The setting only lowers the minimum;
the station's maximum still applies.

Use it at your own risk. On a Power 2000, below its minimum:

- the station keeps charging at the value you set, but within seconds reports the
  midpoint of its range instead (1450 W for 600–2300 W);
- the charger stopped charging below about 230 W, or when the value was less than
  about 200 W above the station's output.

While you use a value below the minimum:

- **Recharge power** shows your value instead of the midpoint, and other Energy Saver
  changes from Home Assistant keep it.
- Home Assistant goes back to the station's value once the station reports another
  value (for example after a mode or Power adjustment change), the minimum is cleared
  or raised above your value, or Home Assistant restarts or reconnects. Set your value
  again then.
- A change in DJI Home sends the midpoint back, and the station may apply it by
  itself, for example at a period change or after a restart, without Home Assistant
  noticing.
- Setting the same value again still reaches the station, at most once a minute, so
  automations can repeat it, for example at the start of each charge period.

A firmware update could change this behavior.

## Changes and automations

- A change counts as done only when the station reports the new value back.
- Each change keeps every other Energy Saver setting as it is.
- A value the station already reports is not sent again, except a **Recharge power**
  below the station minimum (see above).
- **Recharge power** and **Discharge power** are stored settings, not live setpoints:
  each change rewrites the station's whole Energy Saver record. Automations that
  follow solar or grid power should:
  - change them only in meaningful steps, for example 25–50 W;
  - change them at most every 30–60 seconds;
  - set **Recharge power** only in charge periods and **Discharge power** only in
    discharge periods.

## Test status

These controls follow DJI Home 1.6.9. Tested on a Power 2000:

- reading and selecting every mode, the Scheduled periods controls and the Meter phase
  reading ([#61](https://github.com/zuyan9/ha-dji-power-ble/issues/61));
- Recharge power and Discharge power
  ([#62](https://github.com/zuyan9/ha-dji-power-ble/issues/62));
- the grid-tied AC port's output reading in Time of use
  ([#81](https://github.com/zuyan9/ha-dji-power-ble/issues/81)).

Not yet tested: switching Power adjustment, turning Auto resume on or off, and what the
Scheduled periods switches do to charging and discharging; only their stored values
were checked.
