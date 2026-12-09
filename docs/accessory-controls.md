# Port switches and SDC accessory controls

Home Assistant checks for these controls on every supported model, including the Mini.
Controls appear only when the station reports them.

## Accessory information and input readings

Each recognized accessory on an SDC or SDC Lite port adds sensors named by port:

| Sensor | Value |
| --- | --- |
| Accessory | Accessory type, as DJI Home names it |
| Accessory firmware | Accessory firmware version |
| Solar 1 power, solar 1 voltage | First solar input; a second input adds solar 2 |
| Car recharge power, car charge power, car voltage | Car-to-station power, station-to-car power, and vehicle voltage |
| Grid power, grid voltage | Grid-connection output |

Recognized accessories:

- DJI Power Car Power Outlet to SDC Power Cable (12V/24V)
- DJI Power Solar Panel Adapter Module (MPPT)
- 1kW Car Charger
- 1.8kW Solar/Car Charger
- SDC to PoE Power Cable

Notes:

- Input sensors appear the first time the station reports them. Idle inputs read 0 W
  with unknown voltage.
- Car readings appear only with the car cable or a car charger attached.
- Removing an accessory makes its sensors unavailable until it is reattached.
- Inputs are numbered in the order reported, skipping idle ones. On the 1.8 kW charger,
  the dedicated solar input comes first, so the shared Car/Solar input reports as
  solar 2 when both are active, solar 1 when only the shared input is active, or car
  readings when a vehicle is connected.
- DJI lists the car cable, solar panel adapter, and both chargers as incompatible with
  the Power Auro 2000 Elite (which has built-in solar and car inputs). Its SDC switches
  and **SDC input** / **SDC output** sensors work without them.

## Car Power Outlet to SDC cable

- **SDC … car recharge limit** sets the maximum power drawn from the vehicle, in whole
  watts, within the port's reported range.
- The limit and cable readings become unavailable when the cable is unplugged.

## Car chargers

The 1 kW Car Charger and 1.8 kW Solar/Car Charger add these controls, named by port:

| Control | Behavior |
| --- | --- |
| Car recharging | Turns the charger's car function on or off. The mode and all numbers are available only while on. |
| Car recharging mode | Auto, Recharge (car to station), or Charge (station to car). |
| Car recharge power | Car-to-station power (W). |
| Minimum car recharging voltage | Minimum vehicle voltage for car-to-station charging. |
| Car charging power | Station-to-car power (W). |
| Car charging voltage | Vehicle voltage for station-to-car charging (DJI Home: **Voltage of Car Charging**). |
| Car auto switching voltage | In Auto, charges the car at or below this voltage and recharges from the car above it. |

As in DJI Home, each number appears only in the modes that use it:

| Mode | Numbers |
| --- | --- |
| Recharge | Car recharge power, minimum car recharging voltage |
| Charge | Car charging power, car charging voltage |
| Auto | Both power controls, plus either car auto switching voltage or both direction voltages (set by the station; only the two power controls appear until reported). |

- Ranges come from the station; a control stays unavailable without a reported range.
  Power uses whole watts; voltage uses hundredths of a volt.
- 12 V and 24 V vehicles store separate voltage settings; controls follow the detected
  system.
- Changing mode leaves power and voltage settings unchanged.
- The 1.8 kW charger auto-detects vehicle vs. solar on its shared input (not
  configurable in Home Assistant); car controls appear only while it detects a vehicle.

## SDC switches

- An **SDC … power** or **SDC Lite … power** switch appears for each port where the
  station reports switch support (matching DJI Home).
- On stations without port-switch support, any SDC switch created by an earlier version
  stays unavailable.
- Unavailable while station capabilities are unknown (e.g., right after connecting or
  after a failed read).
- The port switch and **Car recharging** are separate settings.
- The original Power 1000 has no SDC power switch.

## USB outputs

- A **USB-A1 output**, **USB-A2 output**, **USB-C1 output**, or **USB-C2 output** switch
  appears for each port where the station reports switch support (matching DJI Home).
- Unavailable while station capabilities are unknown (e.g., right after connecting or
  after a failed read).

## AC and car outlets

- Each reported AC output and car outlet gets a switch immediately. Until station
  capabilities are reported (e.g., right after connecting), switching fails with
  `output controls require a valid station rules snapshot`; try again shortly.

## Changes and updates

- Accessories, switches, and charger settings refresh every 30 seconds, picking up new
  accessories and DJI Home changes.
- Changes confirm only after the station reports the new value back; otherwise Home
  Assistant raises an error (such as `accessory did not report the requested values`).
- If reading station capabilities fails during a write, Home Assistant raises
  `cannot read station rules: …`; try again.
- Every write preserves all other port and charger settings.

## Controls missing?

If an older installation shows the model as **DJI Power** and these controls are
missing, open the entry's menu in **Settings → Devices & services**, choose
**Reconfigure**, and select the model printed on the station. Your Bluetooth address,
pair key, and options are preserved.
