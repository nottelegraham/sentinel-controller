# Sentinel Controller

A ProfiLux-4-style control scheme that runs inside Home Assistant. It drives ordinary Home Assistant
switches and smart plugs (for example a Kasa KP303) the way a GHL ProfiLux 4 drives its powerbar.
Every setting comes from the GHL *ProfiLux 4 / 4e Resource Guide (GHL Connect edition)*.

It does **not** talk to a GHL controller. Probe values come from any Home Assistant sensor
(for example the ProfiLux Mini values your bridge publishes over MQTT).

## What it does

| P4 menu | Here |
|---|---|
| Sensors | Probes (temperature, pH, other): description, source sensor, nominal value, hysteresis, alarm active, max. deviation, no alarm on water change, deactivate control |
| Switch channels | 48 channels. Description, device, function, invert, blackout delay, fallback state, operating hours, manual override |
| Functions | Always off/on, Temperature (Heater/Cooler), pH value (Control upwards/downwards), Timer, Illumination, Filter (feed pause), Maintenance, Fill water, Fill water ATO only, Fill water AWC only, Drain water, Programmable logic |
| Processes | 32 timers. Normal (ON/OFF pairs) or Event start; special weekdays or day intervals (repeat every N days, starting date) |
| Illumination | 16 non-dimmable channels with ON/OFF times; temperature-dependent light reduction (OFF for the rest of the day at nominal + limit) |
| Alkalinity advice | Recommends a new daily NaOH dose from measured dKH (pick the data source in Setup: Sentinel KH's probe-mV result, the average of probe mV and the Aquarino, the Aquarino's own reading, kit tests, or any sensor), its trend and the NaOH container's actual use; shows fluoride dosed with it and kalk use. Gauge on Overview plus a notification. Never changes the doser |
| NaOH dose control | Once a day works out the NaOH dose that brings the averaged dKH to target with kalk held fixed (see below). **Simulated for now: nothing is sent to a doser** |
| Dosing containers | Tap a pump on Overview or Dosers to set its container size; the level is then what is in it divided by that size. Each size is also a number entity (`number.sentinel_controller_<pump>_container`, attributes `volume_entity`, `volume_ml`, `level_pct`) so automations and other dashboards can use the same setting. Leave it empty to use the doser's own level |
| Feed pause | 4 feed pauses, 1–120 min, Filter off, hold any outlet ON or OFF while it runs, started manually or by an Event-start timer |
| Maintenance / Power cut | 4 modes: sockets ON or OFF for up to 240 min; any mode can be the power-cut emergency program. Each outlet's editor can set its feed pause and maintenance holds, and Overview → Manage picks which pauses show there |
| Level control | 8 control circuits: Auto top off, Min/Max control, ATO with 2 sensors, Water change, ATO & water change, Leakage detection; maximum on-time failsafe, automatic error reset, ATO timer, water change timer. 8 level sensors with invert and reaction time |
| Programmable logic | 32 gates: AND, OR, Delayed ON, Delayed OFF; inputs can be inverted and can be other gates |
| Reminders | 16 reminders, days, repeat |
| Notifications | Any `notify.*` service: new alarm, cleared, repeat while active, daily status |

Entities: `binary_sensor` Alarm (attributes list the alarms), Feed pause 1–4, Maintenance 1–4,
Water change, Power cut; `sensor` Channels on (attributes list every assigned channel).

Services: `sentinel_controller.start_feed_pause`, `stop_feed_pause`, `start_maintenance`,
`stop_maintenance`, `start_water_change`, `stop_water_change`, `reset_level_error`,
`acknowledge_reminder`, `manual_override`, `channel_manual`.

## NaOH dose control (simulated)

Setup → NaOH dose control. Needs the Alkalinity advice settings (data source, target, tank volume, NaOH strength).
Each day at the decision time it makes one decision from the Sentinel KH default KH (the average of every accepted run in
the last few days):

1. **Model, not slope.** The average lags the tank by about half its window, so the controller keeps a small model,
   `dKH/dt = g × dose − loss`, where `g` is the dKH one mL of NaOH adds to your tank. It fits the tank's net daily loss
   (consumption minus kalk) from the averaged readings and *its own dose history*, so a dose change is never mistaken
   for a change in the tank's appetite, and works out the tank's true dKH now.
2. **Dose.** The new daily dose is the one that closes the gap to target over "Reach target over" days (5 by default):
   `(loss + (target − dKH now) / days) / g`. It changes the dose at most once every 3 days, so each decision sees a
   full averaging window of readings made after the last change; readings are still checked daily. Doses per day stay the same and the volume per dose changes, in steps of
   the doser's resolution (it only changes the dose count if a dose would leave 0.5–3 mL).
3. **Limits.** Largest change per decision, a wait between changes, a ceiling on dKH per day from NaOH, an optional
   fluoride ceiling, never raise when the average is above target, and lower at once when it is well above. Stale
   readings, too few runs, or a dKH outside 4–12 hold the dose and notify. The first change waits until the controller
   has seen a full averaging window of its own doses (about 4 days).

Today the doser is simulated: the controller tracks the dose it would have commanded and shows it on Overview and in
`sensor.sentinel_controller_naoh_dose_control`. Services: `alk_control_run` (decide now) and `alk_control_reset`.
Every decision (held or changed) is appended to `sentinel_controller_naoh_log.csv` in the Home Assistant config folder, with
the averaged and estimated true dKH, the fitted net loss, the dose before and after and the reason, so the controller can be
assessed after a couple of months. Writing the dose to a real doser is not connected yet.

## Where this differs from, or goes beyond, the resource guide

The guide does not spell these out, so this is how Sentinel Controller does them:

* **Hysteresis**: switch points are nominal − hysteresis ÷ 2 and nominal + hysteresis ÷ 2. The card shows both points.
* **pH "Control downwards"** turns the outlet ON when pH is above the band and OFF when below it (a calcium reactor CO2 solenoid lowers pH). The guide's prose on page 58 states the reverse; the function name was followed.
* **Water change sequence**: drain until sensor 1 (lower) is dry, then fill until sensor 2 (upper) detects water. The maximum on-time applies to each phase.
* **Blackout delay**: the outlet stays OFF for that many minutes after Home Assistant starts or power returns.
* **Manual override** starts from each channel's current state.
* **Fallback state** (the guide's powerbar fallback) is used when a function has no data: probe unavailable or older than the data timeout.

## Not included

1-10V interfaces and stream groups, the GHL Vortech controller, Mitras lightbars, dimmable
illumination, dosing-pump schedules, probe calibration, firmware and Wi-Fi settings. These need GHL
hardware or stay on the GHL controller.

## Install (HACS)

HACS → Integrations → ⋮ → Custom repositories → add this repository as *Integration* →
install **Sentinel Controller** → restart Home Assistant → Settings → Devices & services →
Add integration → Sentinel Controller. Then add the card to a dashboard:

```yaml
type: custom:sentinel-controller-card
```

## Safety

Smart plugs hold their last state if Home Assistant or Wi-Fi goes down. Set a heater's own
thermostat 1–2 °F above the setpoint as a hardware backup.

## License
Free for personal, hobby and other noncommercial use under the [PolyForm Noncommercial License 1.0.0](LICENSE). Selling this software, devices built with it, or any part of it requires written permission from TelegrahamTested.
