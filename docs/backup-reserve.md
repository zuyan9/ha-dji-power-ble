# Custom backup reserve level

When a station offers DJI Home's **Custom Backup Reserve Level**, Home Assistant adds
two configuration entities:

| Entity | Behavior |
| --- | --- |
| Custom backup reserve level | When on, recharges only from solar while the battery is at or above the reserve level. Below it, AC, solar, and car recharging can run together. |
| Backup reserve level | Target reserve in whole percent. Available while **Custom backup reserve level** is on. |

- Once added, entities remain and show as unavailable whenever the station stops
  reporting the setting.
- Range is 5 % above **Discharge limit** up to **Recharge limit** (e.g., 10–90 % for
  limits of 5 % and 90 %), matching DJI Home. Values outside this range are rejected.
- Changing **Discharge limit** or **Recharge limit** updates the range and clamps any
  reported reserve into it—even while **Custom backup reserve level** is off or
  unavailable.
- Changes confirm only after the station reports the new value back, including a clamped
  reserve.
- The **Energy reserve** diagnostic sensor (disabled by default) also reports the level.
- Hardware acceptance across models (including the Mini) is not yet verified.

Edit this setting in one place at a time: while online, DJI Home saves through DJI's
cloud and may later overwrite the station's value.
