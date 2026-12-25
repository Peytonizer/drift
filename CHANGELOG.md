# Changelog

## 1.3.1 — 2026-12-26

### Fixed

- The energy sensors no longer drop to 0 each time Drift loads. The platforms were set up before the saved state was
  read, so each energy sensor briefly reported 0 and then its restored total, and Home Assistant's statistics
  read that as a meter reset and added the whole total again as new consumption (impossible daily jumps on any
  day with a restart or an options reload). Saved state is now restored first, and the energy sensors stay
  unknown until it is. Statistics already recorded are not repaired; they can be corrected in Developer tools →
  Statistics.

## 1.3.0 — 2026-12-17

- A run for an occupied tier 3 room now goes to that room's target. Tier 1 and 2 rooms keep a run alive until
  they are within 0.2 °C of their target, but a tier 3 room only until it was back inside its band, so a run
  started for a room with a comfort rule (a home office, say) stopped as soon as the room dropped under the top of
  its band, well short of the target it was sent. With the 15-minute minimum run that gave a string of 20-minute
  runs with the room drifting straight back up in between. Only a room whose current band comes from an active
  comfort rule, and that the run is actually for, is treated this way. Rooms that merely piggyback on a run, and
  rooms on the empty-room guard or an overnight band, end at their band edge as before.
- A safeguard keeps a room that never gets there (a big room at a nearly closed vent) from holding the AC on: after
  the tier 3 cap (45 minutes by default) of a run it goes back to ending at its band edge for the cool-down (30
  minutes). Unlike the tier 2 cap, the room stays open and is still served while above its band.
- New options in Configure → Tuning: "Run an occupied tier 3 room to its target" (on by default; off restores the
  band-edge rule for every tier 3 room), "Tier 3 run-to-target cap" and "Tier 3 cool-down after that cap".

## 1.2.1 — 2026-12-11

- A frozen outdoor sensor is no longer trusted. The 90-minute check only caught a sensor that stopped
  reporting. When the source behind it failed, the same value kept being reported and Drift planned and
  learned from it for about two days. A reading must now also have changed within 3 hours, otherwise
  the weather entity is used. A Home Assistant restart resets that clock.
- *Relearn room models from history* applies the same limit: each observation counts for at most 3 hours,
  and not past the sensor going unavailable, with the weather entity's values filling the gaps.

## 1.2.0 — 2026-12-06

- A solar pre-cool no longer starves an overdue tier 2 room. A pre-cool opens the tier 1 room only, and
  it ran until that room hit its pre-cool target or the sun faded, so a tier 2 room whose need was already
  due waited (on a hot afternoon it ran about three hours with the tier 2 room shut and warming). Now a due
  tier 2 need ends the pre-cool's special status: the run carries on as an ordinary run and that room opens.
  A tier 2 room in its run-cap cool-down still doesn't count.
- The zone setpoint now allows for a room sensor that reads off the AC's own sensor. MyAir thermostats on its
  own sensor in each zone, but Drift judges a zone that has a room sensor on that one. With a 24.0 target a
  setpoint of 24 held the AC's sensor at 24 and throttled while the room sensor sat 0.1–0.5 °C warmer, so a
  pre-cool ran about three hours and never finished. For cooling the setpoint is now lowered by how much the
  room reads above the AC's sensor (up to 2 °C), and for heating raised by how much it reads below. A gap under 0.15 °C is ignored, so sensor noise doesn't flip the setpoint a degree. Drift still
  ends the run itself at its own target. A zone without a room sensor is unchanged. Switch it off with "Lower the
  zone setpoint by how much a room sensor reads above the AC's own sensor" in Configure → Tuning.
- MyZone (the zone the AC thermostats on) is now chosen from the zones the run is for when one of them is still
  short of its target, not just the highest-priority open zone, so an open filler room or a tier 1 room that
  isn't needing the run no longer holds the AC at its own setpoint. A tier 1 room past the hard limit still drives.
  The driver also keeps the job while it is still short of its target: a tier 1 room hovering at its own target
  (24.1, 23.9, 24.1) used to take it and give it back every cycle, so the main unit's setpoint flipped and the run
  stalled. A tier 1 room takes over only when it is more than the tolerance past its target, has a need that is
  due, or is past the hard limit.
- New option "A solar pre-cool ends when a tier 2 room needs cooling" (Configure → Tuning, on by default).
  Switch it off to get the old behaviour with no restart.
- Record-only airflow log. `sensor.drift_status` gains `fan_mode`, `open_zones`, `vents` (each zone's
  damper opening, when its vent sensor exists) and `active_rates`: the running mean of the active cooling and
  heating sample by zone, fan mode and number of open zones, kept in Drift's store. Nothing reads it to plan; it is
  there to show whether fan speed or airflow sharing changes the real rate before the model is taught about it.

## 1.1.0 — 2026-11-29

- The tier 1 room is no longer opened for every run. Before, its zone was always open, so a heat run for
  the living areas could also warm a bedroom that was comfortably in band (and its zone became the MyZone
  driver). Now it opens for a pre-cool, a need of its own, when it is within 1 °C of the band edge the run
  works against (Tuning: "…or when it is within this of its band edge"), or past the hard limit. It is the
  last room chosen when the ductwork needs more zones open, and a closed tier 1 room no longer keeps a run
  alive. Switch it off with "Open the tier 1 room only when it needs it" in Configure → Tuning to get the
  old always-open behaviour back, with no restart.
- Optional fallback weather entity (Configure → Zones). When the main weather entity fails or returns no
  forecast (met.no was unavailable for an hour on 27 Nov, and Drift planned on the last forecast it had),
  Drift takes the hourly forecast from the fallback until the main one is back. The switch is logged once
  each way and `forecast_source` on the status sensor shows which one is in use. A fallback without cloud
  cover borrows the cloud figures from the forecast Drift already held for the same hours, as a missing
  value would read as a clear sky. A failed refresh is now logged once per outage, not every cycle.
  With no fallback set, behaviour is unchanged.
- The nightly review records two more numbers: `tier1_open_unneeded_min` (minutes the tier 1 room was
  open in a run that wasn't for it and wasn't near its band edge, which the tier 1 gate aims to hold at
  0) and `runs_for_lower_tiers` (runs started for a tier 2 or 3 need). Both show on the last-night sensor.
- The tier 2 run-cap clocks and the "this run is a solar pre-cool" flag are now saved, so a restart or
  reload no longer reopens a capped room at once or judges a running pre-cool by the ordinary rules.
- The nightly review now counts only nights Drift was in control of. Each night records the share of
  minutes control was switched on and not paused after a manual change (`controlled_pct`); tuning
  suggestions use only nights at 90% or more, so a night with control off, or mostly paused, no longer
  skews them. Nights stored before this was recorded don't count. The pre-cool suggestion is now worked
  out when the sensor is read, so it follows the switch as it is rather than as it was at 07:00.
- The sleep-safe watchdog can no longer be silenced by a bug elsewhere. Each step of the one-minute
  sample (energy and night record, AC health check, notifications, door nudge, watchdog, save) now runs
  guarded on its own; a failure is logged with its traceback and the rest carry on.

## 1.0.0 — 2026-11-27

First release: the code that has been in control, without a manual override, since 23 November 2026.

- Pre-cool is forecast-aware. It now aims for the shallowest target from which the tier 1 room's
  own drift stays in band for the next 12 hours (the same rule an ordinary run uses), and
  `precool_depth` is only the deepest it may go. Before, it always cooled `precool_depth` below the
  band edge, which with a wide band could bank the room cold enough to fall below its band
  overnight and need heat. Until the room's model is trusted (enough samples, and both door models
  for a room with a door sensor) the forecast can't say how deep is safe, so a pre-cool goes no
  deeper than an ordinary run (`cool_depth`). With forecast-aware targets switched off it keeps the
  full `precool_depth`.
- Run cap for the tier 2 room. A tier 2 room now stops at its target *or* after 45 minutes open
  (Tuning: "Tier 2 run cap", 0 turns it off), whichever comes first. Its zone is then shut for a
  60-minute cool-down (Tuning: "Tier 2 cool-down") and its needs are ignored until it ends, so a
  big room with its door always open, or a thermometer that never reaches target, can't keep the
  AC running. If another room still needs the AC, the run carries on without the capped room; if
  not, it stops with the reason "hit the 45-minute run cap". A room more than 1 °C past its band
  edge is still cooled whatever the cool-down says. The clocks are in memory, so a restart resets
  them. The status sensor shows `capped_until` for a room in its cool-down.
- Sleep-safe watchdog. Overnight, independent of the planner and whether control is on, off or
  paused, Drift checks the tier 1 room's thermometer against the band in force at each reading.
  More than 1 °C outside for 15 continuous minutes, or more than 0.5 °C outside for 45, raises a
  notification once per incident (Home Assistant, plus the phone if set) saying the temperature,
  the band, the TOG and what Drift is doing (cooling since a time, paused until a time, control off,
  AC unreachable, or the planner's reason for holding off). It clears after 10 minutes back inside.
  A tier 1 sensor that has been unavailable for 20 minutes overnight is reported too; Drift was
  already falling back to the AC's own thermometer in that case. "Hasn't reported for 20 minutes"
  is deliberately not the test, because a steady room's sensor reports on change only, with gaps
  of more than an hour. The readings are kept in memory, so a restart resets the clocks.
- Solar pre-cool is for the tier 1 room only, and it ends with the solar. A pre-cool now starts
  only when the tier 1 room will need cooling later, opens only that room (plus the constant
  zones, which are always open for the ductwork; if more rooms are needed to keep enough zones
  open, low-priority rooms come before the tier 2 room), and is finished when the tier 1 room
  reaches its pre-cool target. A big room that is always open to the rest of the house leaks
  banked cool, and cooling it later when it is cooler outside costs less per degree. A running
  pre-cool also stops when the spare solar has stayed below half the start threshold for 10
  minutes (before, it kept going whenever any room would need cooling later, which was on grid
  power; the 10 minutes means a passing cloud doesn't end it) and when the solar
  pre-cool switch is turned off (before, the switch only blocked starts). If a cooling need is
  already due when that happens, the run carries on as an ordinary run to the ordinary target
  instead of stopping and restarting.
- Door-aware room model (optional). Give the tier 1 room a door sensor (Configure → Zones) and
  Drift learns that room's passive drift separately for door open and door shut, because a shut
  door slows the room's heat exchange with the rest of the house and one set of parameters can
  only blend the two. A door model learns only from samples taken after the door has sat in one
  state for 10 minutes. The blended model keeps learning from everything and is the fallback while
  a door model has fewer than 100 samples or the sensor is unavailable. Projections hold the door
  at its current state by day and assume it shut from 18:00 to 07:00. The 12-hour coast target
  waits until both door models have learned, and until then the fixed depth applies. Rooms
  without a sensor are unchanged. The door state shows in `sensor.drift_status` and the model
  samples in `sensor.drift_thermal_model_samples`. Active cooling and heating rates are still
  learned as one value per room. A door left ajar from 18:00 to 07:00 counts as shut when
  learning, so the open-door model only learns from daytime readings.
- Shut-the-door nudge. When Drift is running the AC for a room with a door sensor and the door
  has been open for 3 minutes into the run, it notifies the phone (and Home Assistant) once per
  run, including solar pre-cool runs. Day only: never from 18:00 to 07:00, never in shadow
  mode, and never for a run Drift didn't start.
- Two restart gaps closed. If the AC isn't loaded when Drift starts, then once it reports Drift
  now recognises its own run (keeping the run's true start, who began it, and not counting a
  new start), so the minimum-run hold and the start statistics survive a full Home Assistant
  restart. And while the AC hasn't reported since a restart, Drift sends it nothing
  (status `waiting_for_ac`) instead of acting on a placeholder mode.
- Forecast-aware target. When Drift runs the AC for a bedroom (tier 1 or 2) it now aims for the
  shallowest target from which the room's own drift stays in its band for the next 12 hours,
  instead of always cooling (or heating) a fixed depth inside the band edge. On a warm night
  that is the same deep target as before; on a cold night it is shallower, so the room is not
  cooled and then left to fall below its band and need heat. Heat is the mirror. When no target
  is clean it avoids the opposite mode where it can. Rooms with fewer than 50 learned samples,
  tier 3 zones and solar pre-cool keep the fixed depth.
- Whole-degree setpoints. The AC steps in whole degrees, so Drift now sends a whole number (cool
  rounds down, heat up, within the unit's own range) and keeps its own 0.1 °C stop temperature,
  checking each room against that every cycle. This also stops a fractional value being resent
  to the AC every cycle. `sensor.drift_status` zone commands now include both `setpoint` and `target`.
- Restart and handover safety, after a restart-heavy evening where the AC started six times in
  30 minutes:
  - The minimum-run hold only applies to a run Drift started. A run inherited across a restart,
    or begun by a person, is never held, so the planner can stop it when it isn't needed.
  - A restart is no longer treated as an AC outage. While the AC entity hasn't loaded yet Drift
    waits, and when it first reports there is no "recently back" grace, so a person's change in
    the first ten minutes is respected rather than resent. Real outages keep the grace.
  - Once Drift's command has been seen to land, any later departure from it counts as a person,
    even inside the three-minute allowance for a slow echo (which still covers a command in flight).
  - Times in reasons ("minimum run until …") are local, not UTC.
  - The saved state gains `run_is_ours` and `expected_mode`; saves from older versions load safely.
- Slight excursions (within tolerance) are now left alone however long they last, provided
  the room comes back on its own within the look-ahead; previously only short ones were. On
  the first live evening Drift started the whole system to shave 0.3 °C off a room that was
  already falling. Applies to cooling and heating alike.
- A manual pause, the last stop time and the current run's start are saved, so a restart or
  an options reload no longer lets Drift undo someone stopping the AC or restart the
  compressor inside its minimum off time.
- Optional outdoor temperature sensor. A real observation replaces the weather entity's
  model estimate while it's fresh (reported within 90 min), and the gap between them is
  carried into the forecast, fading out over three hours, because a model running warm now
  is usually warm for the next few hours too. Falls back to the weather entity when the
  sensor goes quiet. Prompted by met.no reading 24 °C on a rainy 19 °C evening.
- Relearning from history uses the outdoor sensor's readings where it has them, and the
  weather entity's values only for the time before the sensor started recording.
- Forecast-aware planner: projects each zone six hours ahead with the AC off and starts at
  the latest moment that keeps it in band, so rooms are left to cool or warm naturally when
  the forecast allows. Small, short excursions (≤ 0.3 °C) are tolerated rather than starting
  the whole ducted system for them.
- Short-cycling guard: minimum run and off times, and a target set below the band edge. On a
  replayed hot afternoon this halves compressor starts against simple threshold automations.
- Tiered zones: tier 1 held tightly overnight and set as MyZone, tier 2 next, tier 3 allowed
  to drift; a minimum number of zones stays open whenever the system runs.
- Overnight window (default 17:30–07:00) with pre-conditioning, so tier 1 is in band at the
  window start, and a daytime guard band for every zone outside it.
- Online thermal model per zone (recursive least squares with forgetting), persisted across
  restarts.
- Solar pre-cool on hot afternoons with spare export.
- AC power learnt from the meter-phase step at each start and stop; energy split into solar
  and grid, with sensors usable in the Energy dashboard.
- Nightly review and tuning suggestions over the last seven nights. Suggestions are advice
  only; nothing is changed automatically.
- Sleepwear TOG mode: choosing a TOG sets the tier 1 band from an editable chart, a sensor
  recommends tonight's TOG from the room's natural overnight temperatures, and an optional
  notification sends it at 17:00.
- Natural recovery: a room already outside its band by up to 0.7 °C is left to come back on
  its own when the forecast has it back within 45 minutes (both adjustable). Before this,
  any room over its band by more than 0.3 °C started the AC at once, even on a cooling
  evening. It applies only to the excursion the room is in now; future breaches are still
  planned against, so the room is ready for bedtime.
- TOG bands are the chart ranges themselves, not trimmed by 0.5 °C. Trimming made the AC
  start earlier than the chart needs; the cool and heat depths already set where it aims.
  The default chart follows Love to Dream's Australian ratings and adds 1.5 TOG (18–22 °C).
- Room models are trained from the last week of recorder history on first start, so the
  first night's predictions don't rest on a single evening (which can mislead: a house still
  giving off a hot day's heat looks like a room that never cools). A button retrains them.
- Outage handling for the AC: commands are checked every minute and resent up to three
  times; an unavailable AC holds its last known state; a mismatch during or just after an
  outage, or while a command is being retried, is no longer taken as a manual change (which
  used to pause Drift for two hours). Persistent trouble raises a notification with the tier
  1 room's temperature, and the tier 1 room leaving its band triggers an immediate check.
- Constant zones: zones listed as the AC's pressure-relief zones are never switched off
  while Drift is running, so the AC's controller can always open them. Before this they
  were closed with the other tier 3 zones when they didn't need air.
- Daytime comfort rules, added as sub-entries on the integration page: a schedule helper's
  weekly blocks or presence sensors (with a dwell so walking through doesn't count, and a
  hold after the last detection), giving the listed zones a fixed range or tier 1's TOG
  range. Nights are unchanged. Schedules are read ahead so rooms are ready when a block
  starts. The planner now asks for each zone's band by zone rather than by tier.
- Shadow mode (plans without acting), a two-hour pause after any manual change, and handover
  that switches listed automations off while Drift is in control and back on when it isn't.
