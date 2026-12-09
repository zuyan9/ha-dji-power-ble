# Custom backup reserve level

On every model, DJI Home shows **Custom Backup Reserve Level** only while the station
offers it. The integration adds two configuration entities the first time a supported
station offers it:

| Entity | Behavior |
| --- | --- |
| Custom backup reserve level | When on, the station recharges only from solar while the battery is at or above the reserve level. Below it, AC, solar, and car recharging can be used together. |
| Backup reserve level | The reserve level in whole percent. Available while the custom reserve is on. |

Good to know:
- Once added, the entities stay, unavailable while the setting is not reported.
- As in DJI Home, the level ranges from 5 % above the discharge limit to the recharge
  limit: with a 5 % discharge limit and a 90 % recharge limit, that is 10–90 %.
- The range follows changes to **Discharge limit** and **Recharge limit**, and a value
  outside it is rejected.
- If the station reports a reserve level, changing either limit also moves it into the
  new range, even while the custom reserve is off or unavailable.
- A change counts as done only when the station reports the new value back, including
  a moved reserve level.
- The **Energy reserve** diagnostic sensor, disabled by default, also shows the level.
- Whether each model, the Mini included, accepts reserve changes is not yet verified
  on hardware.

Change the setting in one place at a time: while the phone running DJI Home is online,
the app saves settings through the DJI cloud, which may later restore the app's value
on a cloud-connected station.
