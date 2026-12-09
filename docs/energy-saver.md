# Energy Saver

DJI Home's **Energy Optimization** page controls how the station uses its battery with
the grid. On stations that offer it, Home Assistant adds these entities:

| Entity | Available | Behavior |
| --- | --- | --- |
| Energy saver mode | While offered | Disabled, Scheduled periods, Max self-consumption, or Time of use (TOU). |
| Discharge during peak periods, Charge during off-peak periods | In Scheduled periods | Turning either on requires [electricity price periods](time-periods.md). |
| Off-peak charging power | In Scheduled periods | Watts within station limits, in 10 W steps (as in DJI Home). |
| Energy saver auto resume | In a grid-tied mode, where supported | Resumes Energy Saver when the AC port reconnects to the grid. Read the [warning](#auto-resume) first. |
| Meter phase | In Max self-consumption or Automatic Time of use with a linked smart meter (diagnostic) | Phase set in DJI Home: A, B, C, A+B, or A+B+C. |
| Power adjustment | In Time of use | **Manual** uses Recharge/Discharge power. **Automatic** lets a smart meter linked in DJI Home steer the station. |
| Recharge power, Discharge power | In Time of use (Manual) | Whole watts within station limits. |
| Grid-tied AC port output | On grid-tied stations | Watts fed into the grid via the AC input port (DJI Home's Grid-Tied AC Port output). |

- Entities appear when first reported and become unavailable when no longer reported.
  DJI Home changes show up within 30 seconds.
- **Grid-tied AC port output** reads 0 W when not feeding the grid (e.g., while
  charging). Input on that same port appears in **Charging input**.
- **AC output** covers only the AC sockets, so **Output power** is roughly
  **Grid-tied AC port output** plus AC, USB, and SDC outputs.

## Selecting a mode

- **Disabled** and **Scheduled periods** are always available.
- **Scheduled periods** and **Time of use** require at least one
  [electricity price period](time-periods.md).
- **Max self-consumption** and **Time of use** appear only on grid-tied stations after
  setup in DJI Home (by selecting a grid-tied mode or linking a meter). Once set up,
  they stay listed so you can switch back.
- **Max self-consumption** also requires a smart meter linked in DJI Home.
- If the station reports an unlabeled mode, no option is selected; choosing one replaces
  it, as in DJI Home.

Grid-tied setup, meter linking, and meter phase can only be done in DJI Home. DJI Home
also checks an online country allow-list; Home Assistant cannot, and relies on your
earlier DJI Home setup.

> [!WARNING]
> Before each grid-tied selection, DJI Home reminds you that the AC input port must be
> secured with screws, as described in DJI's Grid-Tied Installation Manual. Home
> Assistant cannot show that reminder. Only select or automate grid-tied modes on an
> installation set up for them in DJI Home.

DJI Home selects grid-tied modes only over DJI's cloud. Home Assistant writes them over
Bluetooth; a Power 2000 accepted both modes over Bluetooth, though other models or
firmware could refuse (Home Assistant will report that the change was not applied).
Whether grid-tied modes keep working without internet access is unknown; meter readings
likely arrive over the local network.

## Auto resume

Energy Saver becomes unavailable when the AC port disconnects from the grid; **Energy
saver auto resume** resumes it automatically on reconnection.

> [!WARNING]
> Turn **Energy saver auto resume** on only while connected to the household electrical
> network. DJI Home warns that moving the station between other grids—such as RVs or
> microgrids—with this setting on can damage it. DJI Home requires confirming this
> warning first; Home Assistant cannot, so read it before enabling.

## Recharge power below the station minimum (unsupported)

Stations report a minimum for Time of use **Recharge power** (600 W on a Power 2000),
and DJI Home never goes lower. To override it, set **Recharge power minimum** under
**Settings → Devices & services → DJI Power BLE → Configure → Advanced** (**Advanced**
appears on grid-tied stations). Leave it blank to restore the station's minimum. The
station's maximum still applies.

Use at your own risk. Below the minimum on a Power 2000:

- charging continues at your setpoint, but within seconds the station reports the
  midpoint of its range instead (1450 W for 600–2300 W);
- charging stopped below ~230 W, or when the setpoint was less than ~200 W above station
  output.

While a below-minimum setpoint is active:

- **Recharge power** shows your value instead of the midpoint, and other Home Assistant
  Energy Saver writes preserve it.
- Home Assistant reverts to the station's value if the station reports a different
  value, you leave manual Time of use, **Recharge power minimum** is cleared or raised
  above your value, or Home Assistant restarts or reconnects. Re-apply your value then.
- Any DJI Home change sends the midpoint back, and the station may revert to it on its
  own (e.g., at a period boundary or restart) without Home Assistant detecting it.
- Re-sending the same value still writes to the station (at most once per minute), so
  automations can re-apply it at the start of each charge period.

A firmware update could change this behavior.

## Changes and automations

- Changes confirm only after the station reports the new value back.
- Every write preserves all other Energy Saver settings.
- Identical values are skipped, except for a below-minimum **Recharge power** (above).
- **Recharge power** and **Discharge power** are stored settings, not live setpoints—each
  write rewrites the full Energy Saver record. Automations following solar or grid power
  should:
  - step by meaningful increments (e.g., 25–50 W);
  - update at most every 30–60 seconds;
  - set **Recharge power** only in charge periods and **Discharge power** only in
    discharge periods.

## Test status

These controls follow DJI Home 1.6.9. Hardware-tested on a Power 2000:

- Reading and selecting all four modes, Scheduled periods controls (confirmed by
  readback), and **Meter phase**
  ([#61](https://github.com/zuyan9/ha-dji-power-ble/issues/61)).
- **Recharge power** and **Discharge power**
  ([#62](https://github.com/zuyan9/ha-dji-power-ble/issues/62)).
- **Grid-tied AC port output** in Time of use
  ([#81](https://github.com/zuyan9/ha-dji-power-ble/issues/81)).

Not yet hardware-tested: switching **Power adjustment**, toggling **Energy saver auto
resume**, and actual charging/discharging behavior of the Scheduled periods switches
(only their stored values were checked).
