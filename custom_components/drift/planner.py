"""Forecast-aware planner (pure Python, no HA imports).

Every control cycle the planner:
  1. projects each zone's temperature forward with the AC OFF, using the
     learned thermal model and the hourly outdoor forecast;
  2. works out, for every future moment the zone would leave its comfort band,
     the latest time the AC could start and still prevent it (lead time);
  3. starts only when that latest start time has arrived (so the room is given
     every chance to sort itself out naturally), runs in decent blocks
     (min run / min off) to avoid short-cycling, and stops once the zones it
     was running for reach target or the forecast says they no longer need it;
  4. picks zone setpoints, which zones are open and the MyZone by tier priority.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Callable

from .model import DoorModels, ZoneModel, solar_factor

BandFn = Callable[[str, datetime], tuple[float, float]]  # (zone_id, when) -> (min, max)


@dataclass
class ZoneInput:
    zone_id: str
    name: str
    tier: int  # 1 = highest priority
    temp: float | None
    model: ZoneModel
    constant: bool = False  # the AC's pressure-relief zone: never switched off by Drift
    # Door-aware models (IDEAS 12): only for a room with a door sensor. door_closed is None when the
    # sensor is unavailable, which falls back to the blended model.
    door: DoorModels | None = None
    door_closed: bool | None = None
    # The zone's own AC sensor, which MyAir thermostats on. Only meaningful (and only used) when `temp` comes
    # from a separate room sensor, which reads warmer or cooler than the AC's sensor.
    ac_temp: float | None = None
    room_sensor: bool = False
    # The zone's current band comes from an active comfort rule (an occupied room), not from the empty-room guard
    # or an overnight tier band. Only such a room is run to its target when a run is for it (IDEAS 28).
    rule_band: bool = False


@dataclass
class ForecastPoint:
    when: datetime
    temp: float
    cloud: float | None = None


@dataclass
class Settings:
    horizon_h: float = 6
    step_min: int = 5
    cool_depth: float = 1.5
    heat_depth: float = 1.5
    precool_depth: float = 3.0
    min_run_min: int = 30
    min_off_min: int = 20
    start_lag_min: int = 10
    tolerance_c: float = 0.3
    tolerance_minutes: int = 20
    recovery_max_c: float = 0.7
    recovery_minutes: int = 45
    hard_margin_c: float = 1.0
    min_open_zones: int = 3
    precool_yields_tier2: bool = True  # a due tier 2 need ends a pre-cool's tier-1-only status
    setpoint_offset_comp: bool = True  # send a setpoint that allows for a room sensor reading off the AC's sensor
    tier1_gate: bool = True  # open the tier 1 room only when a run is for it, or it is near its band edge
    tier1_margin_c: float = 1.0  # "near": within this of the band edge the run is working against
    precool_enabled: bool = True
    precool_start_hour: int = 13
    precool_min_outdoor: float = 28.0
    precool_min_surplus_w: float = 2500
    precool_stop_after_min: float = 10  # the surplus must stay low this long before a pre-cool ends (a passing cloud isn't the sun going)
    allow_cooling: bool = True
    allow_heating: bool = True
    # IDEAS 16: a tier 2 zone stops at its target OR after this many minutes open, then stays shut for the
    # cool-down. For a big room with the door always open, whose sensor may never reach target.
    tier2_cap_min: int = 45  # 0 turns the cap off
    tier2_cooldown_min: int = 60
    # IDEAS 28: a run for an occupied tier 3 room goes to its target, as for tiers 1 and 2, instead of ending
    # as soon as the room is back inside its band. Off = the band-edge rule for every tier 3 room.
    tier3_run_to_target: bool = True
    # Forecast-aware target (IDEAS 14): aim for the shallowest target from which the room's own
    # drift stays in band for coast_horizon_h, instead of always cool_depth below the band edge.
    coast_target: bool = True
    target_margin_c: float = 0.5
    coast_horizon_h: float = 12.0
    coast_min_samples: int = 50
    # Door-aware projection. The door is assumed shut overnight whatever it reads now (it is shut
    # from about 18:00 every night), and held at its current state by day.
    door_min_samples: int = 100
    door_closed_from_hour: int = 18
    door_closed_until_hour: int = 7


@dataclass
class PlanInput:
    now: datetime  # timezone-aware, local
    zones: list[ZoneInput]
    forecast: list[ForecastPoint]
    outdoor_now: float | None
    cloud_now: float | None
    lat: float
    lon: float
    band_fn: BandFn
    window_start: datetime  # next (or current) overnight window start
    ac_mode: str  # off | cool | heat
    ac_since: datetime | None  # when current ac_mode began
    last_stop: datetime | None
    running_precool: bool = False
    # The MyZone the last cycle chose (the controller supplies it), so a run's driver doesn't flip every cycle
    prev_driver: str | None = None
    solar_surplus_w: float | None = None  # export available if AC were off
    solar_low_min: float = 0.0  # minutes the surplus has stayed below the pre-cool stop level
    # Zones that hit their run cap and are in the cool-down (the controller keeps the clocks)
    capped_zones: frozenset[str] = frozenset()
    # Tier 3 rooms whose run-to-target is suspended: they kept a run alive for the tier 3 cap without getting there
    # (IDEAS 28). They fall back to the band-edge rule; unlike a tier 2 capped room they stay open and are still served.
    tier3_suspended: frozenset[str] = frozenset()
    settings: Settings = field(default_factory=Settings)
    # False when the run in progress wasn't started by Drift (inherited across a restart or begun
    # by a person): the minimum-run hold exists to protect the compressor from Drift's own
    # short-cycling, not to keep a run nobody here asked for.
    run_is_ours: bool = True
    # The AC's own limits for a sent setpoint (it steps in whole degrees within them)
    min_setpoint: float = 16.0
    max_setpoint: float = 32.0


@dataclass
class ZoneCommand:
    on: bool
    # Whole degrees: what is sent to the AC. Rounded the stronger way (cool floors, heat ceils) so
    # the AC never stops by itself before Drift does.
    setpoint: float
    # Where Drift itself stops the run, at the sensor's 0.1 °C precision.
    target: float | None = None

    def __post_init__(self) -> None:
        if self.target is None:
            self.target = self.setpoint


@dataclass
class Need:
    zone_id: str
    tier: int
    mode: str  # cool | heat
    latest_start: datetime
    violation_at: datetime
    peak_excess: float
    degree_minutes: float


@dataclass
class Recovery:
    """A zone already outside its band that the forecast brings back on its own."""

    zone_id: str
    mode: str  # the mode it would otherwise need
    excess_now: float
    back_in_band: datetime


@dataclass
class Decision:
    action: str  # off | cool | heat
    reason: str
    precool: bool = False
    driver_zone: str | None = None
    myzone: str | None = None
    zone_commands: dict[str, ZoneCommand] = field(default_factory=dict)
    predictions: dict[str, list[tuple[datetime, float]]] = field(default_factory=dict)
    needs: list[Need] = field(default_factory=list)
    recoveries: list[Recovery] = field(default_factory=list)
    next_start: datetime | None = None
    # for the nightly review only; neither changes what the planner does
    tier1_unneeded: bool = False  # the tier 1 zone is open though the run isn't for it and it isn't near its edge
    start_tier: int | None = None  # tier of the zone whose need started this run (None: not a start, or a pre-cool)


# --------------------------------------------------------------------------- helpers
def outdoor_at(inp: PlanInput, when: datetime) -> tuple[float, float | None]:
    """Linear interpolation of outdoor temp/cloud, anchored on the current reading."""
    pts = sorted(inp.forecast, key=lambda p: p.when)
    if inp.outdoor_now is not None:
        pts = [ForecastPoint(inp.now, inp.outdoor_now, inp.cloud_now)] + [p for p in pts if p.when > inp.now]
    if not pts:
        return (inp.outdoor_now if inp.outdoor_now is not None else 20.0), inp.cloud_now
    if when <= pts[0].when:
        return pts[0].temp, pts[0].cloud
    for p0, p1 in zip(pts, pts[1:]):
        if p0.when <= when <= p1.when:
            span = (p1.when - p0.when).total_seconds() or 1
            f = (when - p0.when).total_seconds() / span
            cloud = None
            if p0.cloud is not None and p1.cloud is not None:
                cloud = p0.cloud + f * (p1.cloud - p0.cloud)
            return p0.temp + f * (p1.temp - p0.temp), cloud
    return pts[-1].temp, pts[-1].cloud


def _door_closed_at(inp: PlanInput, zone: ZoneInput, when: datetime) -> bool | None:
    s = inp.settings
    if zone.door_closed is None:
        return None
    hour = when.hour
    if hour >= s.door_closed_from_hour or hour < s.door_closed_until_hour:
        return True
    return zone.door_closed


def model_at(inp: PlanInput, zone: ZoneInput, when: datetime) -> ZoneModel:
    """The passive model for this room at this time: the door-specific one once it has learned
    enough, otherwise the blended model."""
    if zone.door is None:
        return zone.model
    closed = _door_closed_at(inp, zone, when)
    if closed is None:
        return zone.model
    m = zone.door.for_state(closed)
    return m if m.n_passive >= inp.settings.door_min_samples else zone.model


def project_passive(inp: PlanInput, zone: ZoneInput, start_temp: float | None = None) -> list[tuple[datetime, float]]:
    s = inp.settings
    temp = zone.temp if start_temp is None else start_temp
    if temp is None:
        return []
    out = [(inp.now, temp)]
    dt_h = s.step_min / 60
    steps = int(s.horizon_h * 60 / s.step_min)
    t = inp.now
    for _ in range(steps):
        t_out, cloud = outdoor_at(inp, t)
        sol = solar_factor(t, inp.lat, inp.lon, cloud)
        temp = temp + model_at(inp, zone, t).passive_rate(temp, t_out, sol) * dt_h
        t = t + timedelta(minutes=s.step_min)
        out.append((t, temp))
    return out


def _episodes(inp: PlanInput, zone: ZoneInput, traj: list[tuple[datetime, float]], mode: str) -> list[dict]:
    """Split the projection into contiguous stretches outside the band.

    Each episode records its points (time, excess), when it starts, and when the room is
    back in band (None if it is still out at the end of the horizon).
    """
    episodes: list[dict] = []
    cur: dict | None = None
    for when, temp in traj:
        lo, hi = inp.band_fn(zone.zone_id, when)
        # rounded: sensors report to 0.1 °C, and 24.3 - 24 is 0.30000000000000071 in floats,
        # which put an exactly-at-tolerance room over the line
        excess = round((temp - hi) if mode == "cool" else (lo - temp), 2)
        if excess > 0:
            if cur is None:
                cur = {"start": when, "points": [], "end": None}
                episodes.append(cur)
            cur["points"].append((when, excess))
        elif cur is not None:
            cur["end"] = when
            cur = None
    return episodes


def find_need(
    inp: PlanInput,
    zone: ZoneInput,
    traj: list[tuple[datetime, float]],
    recoveries: list[Recovery] | None = None,
) -> list[Need]:
    """Latest-start analysis for cooling and heating, one need per out-of-band episode.

    Two kinds of excursion are left alone:
    * small ones anywhere in the horizon (within tolerance): short ones always, and long
      ones as long as the room is back in band before the horizon ends, and
    * a room that is already over (or under) its band by a little, when the forecast has
      it back in band soon on its own (natural recovery). Recovery only applies to the
      episode the room is in now: a future breach is still planned against, so the room
      is in band when it should be (e.g. at bedtime).
    The hard limit in plan() overrides both.
    """
    s = inp.settings
    needs: list[Need] = []
    lag = timedelta(minutes=s.start_lag_min)
    for mode in ("cool", "heat"):
        if mode == "cool" and not s.allow_cooling:
            continue
        if mode == "heat" and not s.allow_heating:
            continue
        rate = zone.model.cool_rate if mode == "cool" else zone.model.heat_rate
        for ep in _episodes(inp, zone, traj, mode):
            pts = ep["points"]
            peak = max(e for _, e in pts)
            minutes_over = len(pts) * s.step_min
            deg_min = sum(e for _, e in pts) * s.step_min
            if peak <= s.tolerance_c and (minutes_over <= s.tolerance_minutes or deg_min <= s.tolerance_c * 30):
                continue
            # A slight excursion is tolerated however long it lasts, as long as the room comes
            # back on its own within the horizon. Starting the whole ducted system to shave
            # 0.3 °C off a room that is already drifting the right way costs more than it buys.
            if peak <= s.tolerance_c and ep["end"] is not None:
                if ep["start"] <= inp.now and recoveries is not None:
                    recoveries.append(Recovery(zone.zone_id, mode, pts[0][1], ep["end"]))
                continue
            if (
                ep["start"] <= inp.now
                and ep["end"] is not None
                and peak <= s.recovery_max_c
                and ep["end"] - inp.now <= timedelta(minutes=s.recovery_minutes)
            ):
                if recoveries is not None:
                    recoveries.append(Recovery(zone.zone_id, mode, pts[0][1], ep["end"]))
                continue
            latest = min(when - timedelta(hours=e / max(rate, 0.1)) - lag for when, e in pts)
            needs.append(Need(zone.zone_id, zone.tier, mode, latest, ep["start"], peak, deg_min))
    return needs


def _hard_violation(inp: PlanInput, zone: ZoneInput, mode: str) -> bool:
    if zone.temp is None:
        return False
    lo, hi = inp.band_fn(zone.zone_id, inp.now)
    m = inp.settings.hard_margin_c
    return zone.temp > hi + m if mode == "cool" else zone.temp < lo - m


def _band_for_target(inp: PlanInput, zone: ZoneInput, precool: bool) -> tuple[float, float]:
    lo, hi = inp.band_fn(zone.zone_id, inp.now)
    # aim for the band that applies over the next couple of hours, so pre-cooling
    # before the overnight window targets the overnight band, not the day band
    ahead = max(inp.now + timedelta(hours=2), inp.window_start) if precool else inp.now + timedelta(hours=2)
    lo2, hi2 = inp.band_fn(zone.zone_id, ahead)
    lo, hi = max(lo, lo2), min(hi, hi2)
    if lo > hi:
        lo, hi = lo2, hi2
    return lo, hi


def _depth_target(inp: PlanInput, zone: ZoneInput, mode: str, precool: bool, depth: float | None = None) -> float:
    """The fixed-depth target: a set distance inside the band edge, whatever the forecast."""
    s = inp.settings
    lo, hi = _band_for_target(inp, zone, precool)
    if mode == "cool":
        depth = depth if depth is not None else (s.precool_depth if precool else s.cool_depth)
        return round(max(lo + 0.5, hi - depth), 1)
    return round(min(hi - 0.5, lo + s.heat_depth), 1)


def coast_target(inp: PlanInput, zone: ZoneInput, mode: str, precool: bool = False) -> float | None:
    """The shallowest target from which the room's own drift stays in band for the next hours.

    A warm night needs the deep target (today's value); a cold night lets the room fall by itself,
    so cooling it as deep as cool_depth would only send it below its band and need heat. Returns
    None when it can't say (no temperature), so the caller falls back to the fixed depth.
    """
    s = inp.settings
    if zone.temp is None:
        return None
    lo, hi = _band_for_target(inp, zone, precool)
    deepest = _depth_target(inp, zone, mode, precool)
    if mode == "cool":
        shallowest = max(deepest, round(hi - s.target_margin_c, 1))
    else:
        shallowest = min(deepest, round(lo + s.target_margin_c, 1))
    n = int(round(abs(shallowest - deepest) * 10))
    sign = -1 if mode == "cool" else 1
    candidates = [round(shallowest + sign * i * 0.1, 1) for i in range(n + 1)]  # shallow -> deep

    sim = replace(inp, settings=replace(s, horizon_h=s.coast_horizon_h))
    own_breach: list[bool] = []  # would still end up on the side this run is meant to fix
    opposite_breach: list[bool] = []  # would overshoot to the other side of the band
    for t in candidates:
        own = opp = False
        for when, v in project_passive(sim, zone, start_temp=t):
            lo_w, hi_w = inp.band_fn(zone.zone_id, when)
            above = v > hi_w + s.tolerance_c
            below = v < lo_w - s.tolerance_c
            own = own or (above if mode == "cool" else below)
            opp = opp or (below if mode == "cool" else above)
        own_breach.append(own)
        opposite_breach.append(opp)

    for t, a, b in zip(candidates, own_breach, opposite_breach):
        if not a and not b:
            return round(t, 1)
    if all(opposite_breach):
        return round(candidates[0], 1)  # nothing is clean: favour the shallow one
    # No clean candidate: avoid the opposite mode where possible, even at the cost of another top-up
    for t, b in reversed(list(zip(candidates, opposite_breach))):
        if not b:
            return round(t, 1)
    return round(candidates[0], 1)  # unreachable; keeps the type checker honest


def _coast_ready(inp: PlanInput, zone: ZoneInput) -> bool:
    """The 12 h look-ahead is only trusted once the model is. For a room with a door sensor that
    means both door models have learned (and the sensor is readable), because the blended model is
    known to be off by about 0.3 °C when the door is shut. Until then the fixed depth applies."""
    s = inp.settings
    if zone.model.n_passive < s.coast_min_samples:
        return False
    if zone.door is None:
        return True
    return (
        zone.door_closed is not None
        and zone.door.open.n_passive >= s.door_min_samples
        and zone.door.closed.n_passive >= s.door_min_samples
    )


def _target(inp: PlanInput, zone: ZoneInput, mode: str, precool: bool) -> float:
    s = inp.settings
    forecast_aware = s.coast_target and zone.tier <= 2 and zone.temp is not None
    if forecast_aware and _coast_ready(inp, zone):
        # A pre-cool is forecast-aware too (IDEAS 14): precool_depth is only the deepest it may go,
        # and the room is cooled no further than the coming night needs, so it isn't banked so cold
        # that it falls below its band and needs heat.
        t = coast_target(inp, zone, mode, precool)
        if t is not None:
            return t
    if precool and forecast_aware:
        # The model isn't trusted yet, so the forecast can't say how deep is safe: a pre-cool then
        # goes no deeper than an ordinary run, not the full precool_depth.
        return _depth_target(inp, zone, mode, precool, depth=min(s.precool_depth, s.cool_depth))
    return _depth_target(inp, zone, mode, precool)


def _setpoint_for(inp: PlanInput, mode: str, target: float, zone: ZoneInput | None = None) -> float:
    """The whole-degree setpoint to send: the stronger way, so the AC never stops before Drift.

    MyAir thermostats on the zone's own sensor, but Drift judges a zone with a room sensor on that
    sensor. If the room reads 0.3 C above the AC's sensor, a setpoint of 24 for a 24.0 target holds
    the AC's sensor at 24 and throttles while the room never gets there (seen live for three hours),
    so the setpoint allows for the gap, up to 2 C. Drift still ends the run at its own target.
    """
    shift = 0.0
    if inp.settings.setpoint_offset_comp and zone is not None and zone.room_sensor and zone.temp is not None and zone.ac_temp is not None:
        gap = zone.temp - zone.ac_temp if mode == "cool" else zone.ac_temp - zone.temp
        # A gap under 0.15 C is sensor noise: with a whole-degree target it would flip the setpoint a degree
        # every cycle as the gap flickers between 0.0 and 0.1.
        shift = min(gap, 2.0) if gap >= 0.15 - 1e-9 else 0.0
    # 1e-6 absorbs float error: a target of 23.0 must stay 23, not become 22 or 24
    sp = math.floor(target - shift + 1e-6) if mode == "cool" else math.ceil(target + shift - 1e-6)
    return float(min(max(sp, inp.min_setpoint), inp.max_setpoint))


def _tier1_open(inp: PlanInput, zone: ZoneInput, mode: str, precool: bool, needing: set[str]) -> bool:
    """Whether a run in this mode should open the tier 1 room.

    It used to be always on, so a heat run for the living areas also warmed the bedroom (and its zone
    became the MyZone driver). Now it opens for a pre-cool (that is the point of it), its own need, or
    when it is within tier1_margin_c of the band edge the run works against, or past the hard limit.
    """
    if not inp.settings.tier1_gate or precool or zone.zone_id in needing or zone.temp is None:
        return True
    lo, hi = inp.band_fn(zone.zone_id, inp.now)
    m = inp.settings.tier1_margin_c
    near = zone.temp > hi - m if mode == "cool" else zone.temp < lo + m
    return near or _hard_violation(inp, zone, mode)


def _zone_commands(
    inp: PlanInput, mode: str, precool: bool, needing: set[str], capped: frozenset[str] = frozenset(),
    due: frozenset[str] = frozenset(),
) -> tuple[dict[str, ZoneCommand], str | None]:
    s = inp.settings
    cmds: dict[str, ZoneCommand] = {}
    zones = [z for z in inp.zones if z.temp is not None]
    for z in zones:
        target = _target(inp, z, mode, precool)
        lo, hi = inp.band_fn(z.zone_id, inp.now)
        if z.constant:
            # Constant zones are how the AC relieves duct pressure; leaving them on (with a
            # setpoint) lets its controller open them whenever it needs to.
            on = True
        elif z.tier == 1:
            on = _tier1_open(inp, z, mode, precool, needing)
        elif z.zone_id in capped:
            on = False  # it hit its run cap: shut until the cool-down ends
        elif z.zone_id in needing:
            on = True
        elif z.tier == 2:
            # a pre-cool is for the tier 1 room: tier 2 rooms only join it if they need cooling themselves
            on = False if precool else (z.temp > target if mode == "cool" else z.temp < target)
        else:  # tier 3: piggyback only when drifting towards the edge of its band
            on = z.temp > hi - 1.0 if mode == "cool" else z.temp < lo + 1.0
        cmds[z.zone_id] = ZoneCommand(on, _setpoint_for(inp, mode, target, z), target)
    # protect the ductwork: keep a minimum number of zones open
    open_count = sum(1 for c in cmds.values() if c.on)
    if open_count < s.min_open_zones:
        closed = [z for z in zones if not cmds[z.zone_id].on]
        # during a pre-cool the filler zones are the low-priority rooms, so the tier 2 room isn't cooled by default
        closed.sort(key=lambda z: (z.zone_id in capped, z.tier == 1, -z.tier if precool else z.tier, -(z.temp or 0) if mode == "cool" else (z.temp or 0)))
        for z in closed[: s.min_open_zones - open_count]:
            cmds[z.zone_id].on = True
    # MyZone: highest-priority zone that still needs conditioning
    driver = None
    candidates = sorted(
        (z for z in zones if cmds[z.zone_id].on),
        key=lambda z: z.tier,
    )
    # The run is for the zones in `needing`, so one of them drives MyAir when it is still short of its
    # target: the AC thermostats on the driver's sensor, and a zone that is merely open (a filler, or a
    # tier 1 room that isn't needing) would hold it at its own setpoint while the run's rooms wait.
    # (A tier 1 room past the hard limit also counts: the run has to serve it first.)
    # Hysteresis: the driver of the last cycle keeps the job while it is still short of its target. Without it
    # a tier 1 room hovering at its own target (24.1, 23.9, 24.1) takes the job and gives it back every cycle,
    # and each of its spells sets the AC to a setpoint its own sensor already meets, so the run stalls.
    # A tier 1 room takes over only when it is clearly past its target, has a need that is due, or is past the hard limit.
    prev = inp.prev_driver
    prev_z = next((z for z in candidates if z.zone_id == prev), None)
    if prev_z is not None and prev in needing:
        def short(z, margin=0.0):
            tgt = cmds[z.zone_id].target
            return z.temp > tgt + margin if mode == "cool" else z.temp < tgt - margin
        t1_takes_over = any(
            z.tier == 1 and z.zone_id != prev
            and (short(z, s.tolerance_c) or z.zone_id in due or _hard_violation(inp, z, mode))
            for z in candidates
        )
        if short(prev_z) and not t1_takes_over:
            return cmds, prev
    for pool in ([z for z in candidates if z.zone_id in needing or (z.tier == 1 and _hard_violation(inp, z, mode))], candidates):
        for z in pool:
            tgt = cmds[z.zone_id].target
            if (mode == "cool" and z.temp > tgt) or (mode == "heat" and z.temp < tgt):
                driver = z.zone_id
                break
        if driver is not None:
            break
    if driver is None and candidates:
        driver = candidates[0].zone_id
    return cmds, driver


def _pick_mode(needs: list[Need]) -> str | None:
    if not needs:
        return None
    best = sorted(needs, key=lambda n: (n.tier, n.latest_start, -n.peak_excess))[0]
    return best.mode


def _fmt(t: datetime) -> str:
    return t.strftime("%H:%M")


# --------------------------------------------------------------------------- main entry
def plan(inp: PlanInput) -> Decision:
    s = inp.settings
    now = inp.now
    step = timedelta(minutes=s.step_min)
    preds: dict[str, list[tuple[datetime, float]]] = {}
    needs: list[Need] = []
    recoveries: list[Recovery] = []
    zones_by_id = {z.zone_id: z for z in inp.zones}
    # A capped zone is left alone until its cool-down ends, except past the hard limit, which always acts.
    capped = frozenset(
        zid for zid in inp.capped_zones
        if zid in zones_by_id and not any(_hard_violation(inp, zones_by_id[zid], m) for m in ("cool", "heat"))
    )
    for z in inp.zones:
        traj = project_passive(inp, z)
        preds[z.zone_id] = traj
        if traj and z.zone_id not in capped:
            needs.extend(find_need(inp, z, traj, recoveries))

    due = [n for n in needs if n.latest_start <= now + step]
    hard = [
        (z, m)
        for z in inp.zones
        for m in ("cool", "heat")
        if ((m == "cool" and s.allow_cooling) or (m == "heat" and s.allow_heating)) and _hard_violation(inp, z, m)
    ]

    def build(action: str, reason: str, precool: bool = False) -> Decision:
        d = Decision(action=action, reason=reason, precool=precool, predictions=preds, needs=needs, recoveries=recoveries)
        if action in ("cool", "heat"):
            # a pre-cool opens the tier 1 room (and whatever the ductwork needs), not every room with a later need
            needing = {n.zone_id for n in needs if n.mode == action and (n.tier == 1 or not precool)}
            due_ids = frozenset(n.zone_id for n in due if n.mode == action)
            cmd_inp = inp if inp.ac_mode == action else replace(inp, prev_driver=None)  # only a run in progress has a driver to keep
            d.zone_commands, d.myzone = _zone_commands(cmd_inp, action, precool, needing, capped, due_ids)
            d.driver_zone = d.myzone
            t1 = next((z for z in inp.zones if z.tier == 1), None)
            if t1 and d.zone_commands.get(t1.zone_id) and d.zone_commands[t1.zone_id].on and not precool:
                strict = replace(inp, settings=replace(s, tier1_gate=True))  # judged as if the gate were on, even when it's off
                d.tier1_unneeded = not _tier1_open(strict, t1, action, precool, needing)
        future = [n.latest_start for n in needs if n.latest_start > now]
        d.next_start = min(future) if future else None
        return d

    runtime = (now - inp.ac_since) if (inp.ac_mode != "off" and inp.ac_since) else timedelta(0)
    off_for = (now - inp.last_stop) if inp.last_stop else timedelta(days=1)
    min_run = timedelta(minutes=s.min_run_min)
    min_off = timedelta(minutes=s.min_off_min)

    # ------------------------------------------------------------ currently running
    if inp.ac_mode in ("cool", "heat"):
        mode = inp.ac_mode
        precool = inp.running_precool
        future_need = [n for n in needs if n.mode == mode]
        opposite_due = [n for n in due if n.mode != mode and n.tier == 1]
        # A pre-cool lives on spare solar, so it ends when the surplus drops or the switch is turned
        # off, even though a room will need cooling later: that cooling is then an ordinary run at
        # the latest start, not a grid-powered pre-cool. If a need is already due (or a hard limit
        # is crossed) the run carries on, as an ordinary run to the ordinary target.
        # Switching it off is a decision and acts at once; a low surplus must last, so a cloud doesn't end it.
        solar_gone = (
            inp.solar_surplus_w is not None
            and inp.solar_surplus_w < 0.5 * s.precool_min_surplus_w
            and inp.solar_low_min >= s.precool_stop_after_min
        )
        precool_ending = precool and (not s.precool_enabled or solar_gone)
        needed_now = any(n.mode == mode for n in due) or any(m == mode for _, m in hard)
        # A tier 2 need that is already due also ends the pre-cool's special status: it ignores every room
        # but tier 1, so a hot tier 2 room whose latest start has passed would otherwise wait for the tier 1 room
        # to reach its pre-cool target, which can take hours on a hot afternoon (seen live: about three hours).
        tier2_due = s.precool_yields_tier2 and any(n.mode == mode and n.tier == 2 for n in due)
        precool_run = precool and not ((precool_ending and needed_now) or tier2_due)
        # zones still above/below their target (the reason we're running)
        unsatisfied = []
        needing_now = {n.zone_id for n in needs if n.mode == mode and (n.tier == 1 or not precool_run)}
        for z in inp.zones:
            if z.temp is None:
                continue
            if precool_run and z.tier != 1:
                continue  # a pre-cool is for the tier 1 room only
            if z.zone_id in capped:
                continue  # it hit its cap: its target no longer keeps the AC running
            if z.tier == 1 and not _tier1_open(inp, z, mode, precool_run, needing_now):
                continue  # a closed tier 1 room mustn't keep a run alive that isn't for it
            tgt = _target(inp, z, mode, precool_run)
            lo, hi = inp.band_fn(z.zone_id, now)
            to_target = z.tier <= 2 or (
                s.tier3_run_to_target and z.rule_band and z.zone_id in needing_now and z.zone_id not in inp.tier3_suspended
            )
            if to_target:
                if (mode == "cool" and z.temp > tgt + 0.2) or (mode == "heat" and z.temp < tgt - 0.2):
                    unsatisfied.append(z)
            elif (mode == "cool" and z.temp > hi) or (mode == "heat" and z.temp < lo):
                unsatisfied.append(z)

        if inp.run_is_ours and runtime < min_run and not opposite_due:
            return build(mode, f"{mode.title()}ing (minimum run until {_fmt(inp.ac_since + min_run)})", precool_run)
        if opposite_due:
            return build("off", f"Stopping {mode}: {zones_by_id[opposite_due[0].zone_id].name} now needs {opposite_due[0].mode}")
        if precool_ending and precool_run:
            why = "pre-cool switched off" if not s.precool_enabled else "solar surplus has dropped"
            return build("off", f"Pre-cool stopped: {why}")
        if not unsatisfied:
            hit = [zones_by_id[zid].name for zid in sorted(capped)]
            if hit:
                return build("off", f"{mode.title()}ing stopped: {', '.join(hit)} hit the {s.tier2_cap_min}-minute run cap")
            return build("off", f"{mode.title()}ing complete: zones reached target")
        if not future_need and not hard:
            return build("off", f"Stopping {mode}: forecast says zones stay in band without it")
        names = ", ".join(z.name for z in sorted(unsatisfied, key=lambda z: z.tier)[:3])
        return build(mode, f"{mode.title()}ing until target: {names}", precool_run)

    # ------------------------------------------------------------ currently off
    hard_modes = [m for _, m in hard]
    if hard:
        z, m = sorted(hard, key=lambda zm: zm[0].tier)[0]
        if off_for >= timedelta(minutes=5):  # hard limit overrides min-off (5 min debounce)
            d = build(m, f"{z.name} is {z.temp:.1f}°C, well outside its band — {m}ing now")
            d.start_tier = z.tier
            return d

    mode = _pick_mode(due)
    if mode:
        n = sorted([x for x in due if x.mode == mode], key=lambda x: (x.tier, x.latest_start))[0]
        zname = zones_by_id[n.zone_id].name
        if off_for < min_off and mode not in hard_modes:
            resume = inp.last_stop + min_off
            d = build("off", f"Waiting for minimum off time (until {_fmt(resume)}) before {mode}ing for {zname}")
            d.next_start = resume
            return d
        d = build(
            mode,
            f"{zname} forecast to reach {'above' if mode == 'cool' else 'below'} band at "
            f"{_fmt(n.violation_at)} (by {n.peak_excess:.1f}°C) — starting {mode} now",
        )
        d.start_tier = n.tier
        return d

    # solar pre-cool: bank coolness on hot afternoons while the panels are producing
    if (
        s.precool_enabled
        and s.allow_cooling
        and inp.solar_surplus_w is not None
        and inp.solar_surplus_w >= s.precool_min_surplus_w
        and s.precool_start_hour <= now.hour
        and now < inp.window_start
        and off_for >= min_off
    ):
        rest_of_day = [p.temp for p in inp.forecast if now <= p.when <= now.replace(hour=23, minute=59)]
        hot = max(rest_of_day + ([inp.outdoor_now] if inp.outdoor_now is not None else []), default=0) >= s.precool_min_outdoor
        # Only the tier 1 room is pre-cooled: it holds the cool behind a shut door, while a big
        # room with its door always open leaks it, and cooling that later (outdoors cooler) is cheaper.
        evening_need = [n for n in needs if n.mode == "cool" and n.tier == 1]
        if hot and evening_need:
            zname = zones_by_id[evening_need[0].zone_id].name
            return build(
                "cool",
                f"Solar pre-cool: {inp.solar_surplus_w / 1000:.1f} kW spare and {zname} will need cooling later",
                precool=True,
            )

    recovering = ""
    if recoveries:
        r = sorted(recoveries, key=lambda x: zones_by_id[x.zone_id].tier)[0]
        side = "over" if r.mode == "cool" else "under"
        recovering = (
            f"{zones_by_id[r.zone_id].name} is {r.excess_now:.1f}°C {side} its band but forecast back in band "
            f"by {_fmt(r.back_in_band)} on its own — letting it recover"
        )
    if needs:
        n = sorted(needs, key=lambda x: x.latest_start)[0]
        zname = zones_by_id[n.zone_id].name
        msg = (
            f"Holding off: {zname} projected out of band at {_fmt(n.violation_at)}; "
            f"will start {n.mode} around {_fmt(max(n.latest_start, now))}"
        )
        return build("off", f"{recovering}. {msg}" if recovering else msg)
    if recovering:
        return build("off", recovering)
    return build("off", "All zones forecast to stay in band — letting the house drift naturally")
