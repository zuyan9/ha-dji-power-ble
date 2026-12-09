# Port switches and SDC accessory controls

Home Assistant looks for these controls on every supported model, including the Mini.
A control appears only when the station reports it.

## Accessory information and input readings

Each accessory on an SDC or SDC Lite port adds sensors to the station, named by port:

| Sensor | Value |
| --- | --- |
| Accessory | Accessory type, as DJI Home names it |
| Accessory firmware | Accessory firmware version |
| Solar 1 power, solar 1 voltage | One solar input; a second input adds solar 2 |
| Car recharge power, car charge power, car voltage | Car to station, station to car, and vehicle voltage |
| Grid power, grid voltage | Grid-connection output |

Recognized accessories:
- DJI Power Car Power Outlet to SDC Power Cable (12V/24V)
- DJI Power Solar Panel Adapter Module (MPPT)
- 1kW Car Charger
- 1.8kW Solar/Car Charger
- SDC to PoE Power Cable

Good to know:
- An input sensor is added the first time the station reports that input.
- An input with no power reads 0 W, and its voltage is unknown.
- Car readings are available only with the car cable or a car charger attached.
- All accessory sensors become unavailable when the accessory is removed and return
  when it is reattached.
- Inputs are numbered in the order the station lists them, and it skips inputs with no
  power. The 1.8 kW charger lists its dedicated solar input first, so its shared
  Car/Solar input shows as solar 2 while both produce, or as solar 1 when only the
  shared input produces. With a vehicle there, it shows as the car readings.
- DJI lists the car cable, the solar panel adapter and both chargers as incompatible
  with the Power Auro 2000 Elite, which has solar and car inputs built in. Its SDC
  switches and its **SDC input** and **SDC output** readings do not need these
  accessories.

## Car Power Outlet to SDC cable

- **SDC … car recharge limit** sets the most power drawn from the vehicle, in whole
  watts, within the range the station reports for that port.
- The limit and the cable's readings become unavailable when the cable is unplugged.

## Car chargers

The 1 kW Car Charger and the 1.8 kW Solar/Car Charger add these controls, named by
port:

| Control | Behavior |
| --- | --- |
| Car recharging | Turns the charger's car function on or off. The mode and all numbers are available only while it is on. |
| Car recharging mode | Auto, Recharge (car to station) or Charge (station to car). |
| Car recharge power | Car-to-station power in watts. |
| Minimum car recharging voltage | Vehicle voltage needed for car-to-station charging. |
| Car charging power | Station-to-car power in watts. |
| Car charging voltage | Vehicle voltage for station-to-car charging (DJI Home: **Voltage of Car Charging**). |
| Car auto switching voltage | In Auto, the station charges the car at or below this voltage and recharges from the car above it. |

As in DJI Home, each number shows only in the modes that use it:

| Mode | Numbers |
| --- | --- |
| Recharge | Car recharge power, minimum car recharging voltage |
| Charge | Car charging power, car charging voltage |
| Auto | Both powers, plus the auto switching voltage or both voltages, as the station decides. Only the two powers until the station reports which. |

- Ranges come from the station; a number stays unavailable until its range is
  reported. Power is set in whole watts, voltage in hundredths of a volt.
- 12 V and 24 V vehicles have separate voltage settings; the numbers follow the one the
  charger detects.
- Changing the mode does not change any power or voltage setting.
- The 1.8 kW charger decides by itself whether its shared input holds a vehicle or
  solar panels; Home Assistant has no setting for it. Its car controls are available
  only while it reports a vehicle there.

## SDC switches

- An **SDC power** or **SDC Lite power** switch appears for each port where DJI Home
  offers the toggle (the station reports a switch for the port and sets rule 11).
- On a station without that rule, an SDC switch created by an earlier version stays
  unavailable.
- SDC switches are unavailable while the station's rules are unknown, for example
  right after connecting or after a failed read.
- The port switch and **Car recharging** are separate settings.
- The original Power 1000 has no SDC power switch.

## USB outputs

- A **USB-A1 output**, **USB-A2 output**, **USB-C1 output** or **USB-C2 output**
  switch appears for each port where DJI Home offers the toggle (the station reports a
  switch for the port and sets rule 11).
- USB switches are unavailable while the station's rules are unknown, for example
  right after connecting or after a failed read.

## AC and car outlets

- Each AC output and car outlet the station reports gets a switch; it needs no station
  rule to appear. Until the station has reported its rules, for example right after
  connecting, a change fails with
  `output controls require a valid station rules snapshot`; try again shortly.

## Changes and updates

- Accessories, switches and charger settings are read again every 30 seconds, so a new
  accessory or a change made in DJI Home shows up within that time.
- A change counts as done only when the station reports the new value back. Otherwise
  Home Assistant shows an error, such as `accessory did not report the requested
  values`.
- A switch or charger change fails with `cannot read station rules` when that read
  fails; try again.
- Each change keeps every other port and charger setting as it is.

## Controls missing?

If an older installation shows the station model as **DJI Power** and these controls
are missing, open the integration entry's menu in **Settings → Devices & services**,
choose **Reconfigure**, and select the model printed on the station. The Bluetooth
address, pair key and options are kept.
