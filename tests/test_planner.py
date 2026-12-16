"""Pure-logic tests for the planner, model, energy and review modules."""
from __future__ import annotations

import importlib.util
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "drift"

# Load the pure modules without importing Home Assistant (package __init__ needs HA).
pkg = types.ModuleType("sc")
pkg.__path__ = [str(ROOT)]
sys.modules["sc"] = pkg
for name in ("const", "model", "planner", "energy", "review", "tog", "bootstrap", "rules"):
    spec = importlib.util.spec_from_file_location(f"sc.{name}", ROOT / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"sc.{name}"] = mod
    spec.loader.exec_module(mod)

from sc.model import ZoneModel, solar_factor  # noqa: E402
from sc.planner import ForecastPoint, PlanInput, Settings, ZoneInput, _zone_commands, plan, project_passive  # noqa: E402
from sc.energy import AcPowerLearner, split_solar_grid  # noqa: E402
from sc.review import NightRecorder, ZoneSample, summarise, suggestions  # noqa: E402

AEDT = timezone(timedelta(hours=11))
LAT, LON = -33.87, 151.21
BANDS = {1: (21, 25), 2: (19, 25), 3: (17, 27)}
DAY = (18, 26)


ZONE_TIERS = {"nursery": 1, "master": 2}


def band_fn_factory(start="17:30", end="07:00"):
    sh, sm = map(int, start.split(":"))
    eh, em = map(int, end.split(":"))

    def band(zone_id, when):
        tier = ZONE_TIERS.get(zone_id, 3)
        mins = when.hour * 60 + when.minute
        s, e = sh * 60 + sm, eh * 60 + em
        in_win = mins >= s or mins < e
        return BANDS[tier] if in_win else DAY

    return band


def zones(nursery, master, others=23.5):
    return [
        ZoneInput("nursery", "Nursery", 1, nursery, ZoneModel()),
        ZoneInput("master", "Master", 2, master, ZoneModel()),
        ZoneInput("lounge", "Lounge", 3, others, ZoneModel()),
        ZoneInput("office", "Office", 3, others, ZoneModel()),
        ZoneInput("living", "Living", 3, others, ZoneModel()),
    ]


def mk(now, zs, forecast, outdoor_now, ac_mode="off", ac_since=None, last_stop=None, cloud=90, surplus=None, **kw):
    ws = now.replace(hour=17, minute=30, second=0, microsecond=0)
    if now >= ws:
        pass
    elif now.hour < 7:
        ws = ws - timedelta(days=1)
    return PlanInput(
        now=now, zones=zs, forecast=forecast, outdoor_now=outdoor_now, cloud_now=cloud, lat=LAT, lon=LON,
        band_fn=band_fn_factory(), window_start=ws, ac_mode=ac_mode, ac_since=ac_since, last_stop=last_stop,
        solar_surplus_w=surplus, settings=Settings(**kw),
    )


# Tonight's real met.no hourly forecast for a southern-Australian city (a mild spring evening), UTC -> AEDT
TONIGHT = [
    ("2026-11-19T08:00:00+00:00", 25.0, 100), ("2026-11-19T09:00:00+00:00", 22.3, 99),
    ("2026-11-19T10:00:00+00:00", 22.0, 94), ("2026-11-19T11:00:00+00:00", 21.5, 98),
    ("2026-11-19T12:00:00+00:00", 20.8, 99), ("2026-11-19T13:00:00+00:00", 20.2, 100),
    ("2026-11-19T14:00:00+00:00", 20.4, 99), ("2026-11-19T15:00:00+00:00", 19.9, 99),
    ("2026-11-19T16:00:00+00:00", 20.2, 100), ("2026-11-19T17:00:00+00:00", 19.4, 100),
]


def fc(rows):
    return [ForecastPoint(datetime.fromisoformat(t).astimezone(AEDT), temp, cloud) for t, temp, cloud in rows]


def hot_forecast(day: datetime, temps: dict[int, float]):
    return [ForecastPoint(day.replace(hour=h, minute=0, second=0, microsecond=0), t, 10) for h, t in temps.items()]


# ------------------------------------------------------------------ tests
def test_tonight_holds_off_because_forecast_cools():
    now = datetime(2026, 11, 19, 18, 40, tzinfo=AEDT)
    d = plan(mk(now, zones(24.5, 24.4), fc(TONIGHT), 25.0))
    assert d.action == "off", d.reason
    traj = d.predictions["nursery"]
    assert traj[-1][1] < traj[0][1], "room should be projected to cool overnight"


def test_old_threshold_case_room_at_25_1_tonight_still_waits_if_falling():
    now = datetime(2026, 11, 19, 18, 40, tzinfo=AEDT)
    d = plan(mk(now, zones(25.1, 24.4), fc(TONIGHT), 25.0))
    # 0.1 over for a short time while the night cools -> tolerated
    assert d.action == "off", d.reason


def test_ready_by_window_start_precools_before_1730():
    day = datetime(2026, 1, 15, 0, 0, tzinfo=AEDT)
    f = hot_forecast(day, {14: 34, 15: 35, 16: 35, 17: 34, 18: 33, 19: 31, 20: 29, 21: 27, 22: 25, 23: 24})
    started = None
    t = day.replace(hour=16, minute=0)
    temp = 24.6
    while t < day.replace(hour=17, minute=30):
        d = plan(mk(t, zones(temp, 24.0), f, 34.5, cloud=10))
        if d.action == "cool":
            started = t
            break
        temp += 0.08  # warming ~1°C/h
        t += timedelta(minutes=5)
    assert started is not None, "should start before the window so she's in band at 17:30"
    assert started < day.replace(hour=17, minute=30)
    assert started >= day.replace(hour=16, minute=30), f"started too early: {started}"


def test_min_run_then_stop_at_target():
    now = datetime(2026, 1, 15, 21, 0, tzinfo=AEDT)
    f = hot_forecast(now, {21: 28, 22: 26, 23: 24})
    d = plan(mk(now, zones(24.0, 23.0), f, 28, ac_mode="cool", ac_since=now - timedelta(minutes=10)))
    assert d.action == "cool" and "minimum run" in d.reason
    d = plan(mk(now, zones(23.4, 23.0), f, 28, ac_mode="cool", ac_since=now - timedelta(minutes=40)))
    assert d.action == "off", d.reason


def test_min_off_respected():
    now = datetime(2026, 1, 15, 22, 0, tzinfo=AEDT)
    f = hot_forecast(now, {22: 32, 23: 31})
    d = plan(mk(now, zones(25.2, 23.0), f, 32, last_stop=now - timedelta(minutes=5)))
    assert d.action == "off" and "minimum off" in d.reason


def test_hard_limit_overrides_min_off():
    now = datetime(2026, 1, 15, 22, 0, tzinfo=AEDT)
    f = hot_forecast(now, {22: 32, 23: 31})
    d = plan(mk(now, zones(26.5, 23.0), f, 32, last_stop=now - timedelta(minutes=6)))
    assert d.action == "cool"


def test_zone_priorities_when_cooling():
    now = datetime(2026, 1, 15, 22, 0, tzinfo=AEDT)
    f = hot_forecast(now, {22: 32, 23: 31, 0: 30})
    zs = zones(25.6, 24.8, others=24.0)
    d = plan(mk(now, zs, f, 32))
    assert d.action == "cool"
    assert d.myzone == "nursery"
    c = d.zone_commands
    assert c["nursery"].on and c["nursery"].target == 23.5 and c["nursery"].setpoint == 23  # sent as a whole degree
    assert c["master"].on  # above its target 23.5
    # tier-3 at 24.0 is well inside 17–27: only opened to satisfy min-open-zones (3)
    assert sum(1 for x in c.values() if x.on) == 3


def test_winter_heating_night():
    now = datetime(2026, 7, 10, 19, 0, tzinfo=AEDT)
    f = [ForecastPoint(now + timedelta(hours=h), 5 - h * 0.6, 50) for h in range(8)]
    d = plan(mk(now, zones(21.1, 20.0, others=18), f, 5))
    assert d.action == "heat", d.reason
    assert d.zone_commands["nursery"].target == 22.5 and d.zone_commands["nursery"].setpoint == 23  # heat rounds up


def test_solar_precool_on_hot_afternoon():
    day = datetime(2026, 1, 15, 0, 0, tzinfo=AEDT)
    f = hot_forecast(day, {14: 34, 15: 36, 16: 36, 17: 35, 18: 34, 19: 32, 20: 30, 21: 28, 22: 26})
    now = day.replace(hour=14, minute=0)
    d = plan(mk(now, zones(23.5, 23.0), f, 34, surplus=4000, cloud=0))
    assert d.action == "cool" and d.precool, d.reason
    # overnight band applies by 17:30; the thin model means no forecast-aware target yet, so the
    # pre-cool goes no deeper than an ordinary run (25 - 1.5), not the full precool depth (25 - 3.0)
    assert d.zone_commands["nursery"].setpoint == 23.0
    d2 = plan(mk(now, zones(23.5, 23.0), f, 34, surplus=1000, cloud=0))
    assert d2.action == "off"


def test_fewer_starts_than_threshold_automation():
    """Replay a hot afternoon/evening with a simple room simulator: planner vs old >25/<24 automation."""
    day = datetime(2026, 1, 15, 0, 0, tzinfo=AEDT)
    temps = {12: 30, 13: 32, 14: 33, 15: 34, 16: 34, 17: 33, 18: 31, 19: 29, 20: 27, 21: 25, 22: 23, 23: 22}
    f = hot_forecast(day, temps)
    truth = ZoneModel(a=0.05, b=0.5, cool_rate=3.5)

    def run(policy):
        t, temp, mode, since, last_stop, starts, out_min = day.replace(hour=12), 23.5, "off", None, None, 0, 0
        while t < day.replace(hour=23, minute=55):
            if policy == "old":
                new = "cool" if (mode == "off" and temp > 25) else ("off" if (mode == "cool" and temp < 24) else mode)
            else:
                zs = [ZoneInput("nursery", "Nursery", 1, temp, ZoneModel())]
                d = plan(mk(t, zs, f, None, ac_mode=mode, ac_since=since, last_stop=last_stop, cloud=10, min_open_zones=1))
                new = d.action
            if new != mode:
                if new != "off":
                    starts += 1
                    since = t
                else:
                    last_stop = t
                mode = new
            from sc.planner import outdoor_at
            pi = mk(t, [], f, None)
            tout, cl = outdoor_at(pi, t)
            rate = truth.passive_rate(temp, tout, solar_factor(t, LAT, LON, 10))
            if mode == "cool":
                rate -= truth.cool_rate
            temp += rate * 5 / 60
            lo, hi = band_fn_factory()("nursery", t)
            # slight excursions (within tolerance) are left alone by design, so count real ones
            tol = Settings().tolerance_c
            if not lo - tol <= temp <= hi + tol:
                out_min += 5
            t += timedelta(minutes=5)
        return starts, out_min

    old_starts, old_out = run("old")
    new_starts, new_out = run("planner")
    print(f"old: {old_starts} starts, {old_out} min out of band | planner: {new_starts} starts, {new_out} min out")
    assert new_starts < old_starts
    assert new_out <= old_out + 15


def test_model_learns_passive_parameters():
    true = ZoneModel(a=0.08, b=1.0, c=0.1)
    m = ZoneModel()
    import random
    random.seed(1)
    for i in range(1500):
        tin = 20 + random.random() * 6
        tout = 10 + random.random() * 25
        sol = random.random()
        m.update_passive(tin, tout, sol, true.passive_rate(tin, tout, sol) + random.gauss(0, 0.05))
    assert abs(m.a - 0.08) < 0.01 and abs(m.b - 1.0) < 0.1


def test_ac_power_learner_from_phase_steps():
    l = AcPowerLearner()
    t0 = datetime(2026, 11, 19, 15, 14, tzinfo=AEDT)
    # observed today: phase B ~+2000 W before, ~-3400 W after start
    for m in range(-8, 12):
        w = 2000 if m < 1 else -3400
        l.add_sample(t0 + timedelta(minutes=m), w)
    l.mark("start", t0)
    for m in range(12, 16):
        l.add_sample(t0 + timedelta(minutes=m), -3400)
    # needs history around the mark: re-feed
    assert l.samples_learned == 1 and l.ac_watts == 5400


def test_split_solar_grid():
    assert split_solar_grid(4500, -3500) == (1000, 3500)
    assert split_solar_grid(4500, 1000) == (4500, 0)
    assert split_solar_grid(4500, None) == (0, 4500)


def test_review_and_suggestions():
    nights = []
    for i in range(5):
        r = NightRecorder(starts=6)
        for m in range(800):
            r.sample({"Nursery": (1, ZoneSample(25.4 if m < 30 else 23, 21, 25)), "Master": (2, ZoneSample(24, 19, 25))}, m % 3 == 0, m, controlled=True)
        r.ac_kwh, r.grid_kwh, r.solar_kwh = 5, 4.5, 0.5
        nights.append(summarise(r, f"n{i}", 0.3, 0.05))
    s = suggestions(nights, {"cool_depth": 1.5, "min_off_minutes": 20, "start_lag_minutes": 10}, precool_enabled=False)
    text = " ".join(s)
    assert "compressor starts" in text and "pre-start lead" in text and "solar pre-cool" in text
    assert nights[0]["est_cost"] == round(4.5 * 0.3 + 0.5 * 0.05, 2)


def _night(label, controlled_minutes, total=800):
    r = NightRecorder(starts=6)
    for m in range(total):
        r.sample({"Nursery": (1, ZoneSample(25.4 if m < 30 else 23, 21, 25))}, m % 3 == 0, m, controlled=m < controlled_minutes)
    r.ac_kwh, r.grid_kwh, r.solar_kwh = 5, 4.5, 0.5
    return summarise(r, label, 0.3, 0.05)


def test_review_counts_only_nights_drift_was_in_control_of():
    settings = {"cool_depth": 1.5, "min_off_minutes": 20, "start_lag_minutes": 10}
    assert _night("a", 800)["controlled_pct"] == 100.0 and _night("b", 400)["controlled_pct"] == 50.0
    # control off for the whole stretch: nothing to say about the tuning
    assert suggestions([_night(f"n{i}", 0) for i in range(5)], settings, precool_enabled=False) == []
    # mostly paused after a manual change: also left out; 90% exactly still counts
    assert suggestions([_night("p", 700)], settings, precool_enabled=False) == []
    assert suggestions([_night("ok", 720)], settings, precool_enabled=False)
    # nights stored before the figure existed count as not controlled
    old = _night("old", 800)
    del old["controlled_pct"]
    assert suggestions([old], settings, precool_enabled=False) == []
    # the pre-cool advice follows the switch as it is when asked
    nights = [_night(f"n{i}", 800) for i in range(3)]
    assert any("pre-cool" in x for x in suggestions(nights, settings, precool_enabled=False))
    assert not any("pre-cool" in x for x in suggestions(nights, settings, precool_enabled=True))


from sc.tog import DEFAULT_CHART, band_for, chart_from_options, recommend  # noqa: E402


def test_tog_bands_use_the_chart_range_as_is():
    assert band_for("1.0", DEFAULT_CHART) == (20.0, 24.0)
    assert band_for("1.5", DEFAULT_CHART) == (18.0, 22.0)
    assert band_for("0.2", DEFAULT_CHART) == (24.0, 27.0)
    chart = chart_from_options({"tog_1_0_min": 21, "tog_1_0_max": 23})
    assert band_for("1.0", chart) == (21.0, 23.0)


def test_tog_recommendation_follows_natural_overnight_temps():
    assert recommend([23.8, 23.0, 22.4, 21.9, 21.5, 21.2], DEFAULT_CHART)["tog"] == "1.0"
    assert recommend([26.5, 26.0, 25.6, 25.2, 24.9], DEFAULT_CHART)["tog"] == "0.2"
    assert recommend([19.5, 18.4, 17.6, 17.0], DEFAULT_CHART)["tog"] == "2.5"
    # 1.0 (20-24) and 1.5 (18-22) overlap: a room sitting 20-22 all night suits 1.5
    assert recommend([21.8, 21.2, 20.6, 20.2], DEFAULT_CHART)["tog"] == "1.5"
    assert recommend([], DEFAULT_CHART) is None



# ---- natural recovery: already over the limit, forecast says it comes back on its own
TOG10 = {1: (20, 24), 2: (19, 25), 3: (17, 27)}


def band_tog10(zone_id, when):
    tier = ZONE_TIERS.get(zone_id, 3)
    mins = when.hour * 60 + when.minute
    return TOG10[tier] if (mins >= 17 * 60 + 30 or mins < 7 * 60) else DAY


def test_recovers_naturally_when_slightly_over_and_cooling_outside():
    now = datetime(2026, 11, 20, 20, 30, tzinfo=AEDT)
    f = [ForecastPoint(now + timedelta(hours=h), 14 - h * 0.5, 50) for h in range(8)]
    zs = [ZoneInput("nursery", "Nursery", 1, 24.5, ZoneModel(a=0.12))]
    inp = mk(now, zs, f, 15, min_open_zones=1)
    inp.band_fn = band_tog10
    d = plan(inp)
    assert d.action == "off", d.reason
    assert "letting it recover" in d.reason and "0.5°C over" in d.reason
    assert d.recoveries and d.recoveries[0].back_in_band - now <= timedelta(minutes=45)


def test_cools_when_slightly_over_but_warm_outside():
    now = datetime(2026, 1, 15, 20, 30, tzinfo=AEDT)
    f = [ForecastPoint(now + timedelta(hours=h), 31 - h * 0.3, 10) for h in range(8)]
    zs = [ZoneInput("nursery", "Nursery", 1, 24.5, ZoneModel())]
    inp = mk(now, zs, f, 31, min_open_zones=1)
    inp.band_fn = band_tog10
    d = plan(inp)
    assert d.action == "cool", d.reason
    assert d.zone_commands["nursery"].target == 22.5  # chart edge 24 - cool depth 1.5
    assert d.zone_commands["nursery"].setpoint == 22


def test_too_far_over_to_wait_even_if_it_would_recover():
    now = datetime(2026, 11, 20, 20, 30, tzinfo=AEDT)
    f = [ForecastPoint(now + timedelta(hours=h), 10, 50) for h in range(8)]
    zs = [ZoneInput("nursery", "Nursery", 1, 24.9, ZoneModel(a=0.3))]
    inp = mk(now, zs, f, 10, min_open_zones=1)
    inp.band_fn = band_tog10
    d = plan(inp)
    assert d.action == "cool", d.reason  # 0.9 over is beyond the 0.7 recovery allowance


def test_recovery_never_applies_to_a_future_breach():
    """A breach that hasn't happened yet is still planned against (e.g. bedtime)."""
    day = datetime(2026, 1, 15, 0, 0, tzinfo=AEDT)
    f = hot_forecast(day, {16: 30, 17: 29, 18: 26, 19: 22, 20: 19, 21: 17})
    zs = [ZoneInput("nursery", "Nursery", 1, 24.6, ZoneModel(a=0.12))]
    inp = mk(day.replace(hour=17, minute=10), zs, f, 29.5, cloud=10, min_open_zones=1)
    inp.band_fn = band_tog10
    d = plan(inp)
    assert not d.recoveries
    assert d.action == "cool", d.reason



# ---- training the room model from a week of history
from sc.bootstrap import fit_from_history  # noqa: E402


def test_bootstrap_recovers_room_behaviour_from_a_week_of_history():
    """A synthetic week: hot days, cool nights, the AC cooling some evenings.

    The sensor reports in 0.1 °C steps like the real one. The fitted model should find
    the room's coupling to outside and project the overnight fall the history shows.
    """
    import math
    truth = ZoneModel(a=0.07, b=0.5, c=0.08, cool_rate=3.2)
    start = datetime(2026, 11, 12, 0, 0, tzinfo=AEDT)
    end = start + timedelta(days=7)
    temps, modes, outdoor = [], [], []
    t, room, mode = start, 23.0, "off"
    while t < end:
        h = t.hour + t.minute / 60
        tout = 19 + 9 * math.sin((h - 9) / 24 * 2 * math.pi)  # ~10 at 3am, ~28 at 3pm
        sol = solar_factor(t, LAT, LON, 30)
        want = "cool" if (17 <= h < 21 and room > 25) else ("off" if room < 21.5 or not 17 <= h < 21 else mode)
        if want != mode:
            mode = want
            modes.append((t, mode))
        rate = truth.passive_rate(room, tout, sol) - (truth.cool_rate if mode == "cool" else 0)
        room += rate / 60
        temps.append((t, round(room, 1)))
        if t.minute == 0:
            outdoor.append((t, round(tout, 1), 30))
        t += timedelta(minutes=1)
    modes.insert(0, (start, "off"))
    m = ZoneModel()
    counts = fit_from_history(m, temps, modes, outdoor, None, LAT, LON, start, end)
    assert counts["passive"] > 400 and counts["active"] >= 3
    assert abs(m.a - truth.a) < 0.02, m.a
    assert abs(m.cool_rate - truth.cool_rate) < 1.0, m.cool_rate
    # overnight projection from 24.7 at 21:00 on a 15 °C-ish night falls, like the real house
    now = datetime(2026, 11, 20, 21, 0, tzinfo=AEDT)
    f = [ForecastPoint(now + timedelta(hours=k), 16 - k * 0.6, 30) for k in range(12)]
    inp = mk(now, [ZoneInput("nursery", "Nursery", 1, 24.7, m)], f, 16, horizon_h=10)
    traj = project_passive(inp, inp.zones[0])
    assert traj[-1][1] < 23.0



def test_constant_zones_are_never_switched_off():
    now = datetime(2026, 1, 15, 22, 0, tzinfo=AEDT)
    f = hot_forecast(now, {22: 32, 23: 31, 0: 30})
    zs = zones(25.6, 24.8, others=22.0)  # tier 3 well inside its band: normally closed
    zs[2] = ZoneInput("lounge", "Lounge", 3, 22.0, ZoneModel(), constant=True)
    d = plan(mk(t := now, zs, f, 32))
    assert d.action == "cool"
    assert d.zone_commands["lounge"].on
    assert not d.zone_commands["living"].on  # an ordinary tier 3 zone still closes



# ---- daytime comfort rules
from datetime import time as dtime  # noqa: E402
from sc.rules import Rule, SensorPresence, WeeklyBlocks, presence_active, resolve_band, rule_active  # noqa: E402

OFFICE = WeeklyBlocks.from_service(
    {d: [{"from": "08:00:00", "to": "16:30:00"}] for d in ["monday", "tuesday", "wednesday", "thursday", "friday"]}
)


def test_weekly_blocks_cover_the_right_days_and_times():
    mon = datetime(2026, 11, 23, 9, 0, tzinfo=AEDT)  # a Monday
    assert OFFICE.covers(mon)
    assert not OFFICE.covers(mon.replace(hour=7, minute=59))
    assert not OFFICE.covers(mon.replace(hour=16, minute=30))
    assert not OFFICE.covers(mon + timedelta(days=5))  # Saturday
    wb = WeeklyBlocks.from_service({"monday": [{"from": dtime(7, 0), "to": "24:00:00"}]})
    assert wb.covers(mon.replace(hour=23, minute=50))


def test_band_precedence():
    guard, t1, t3 = (16, 28), (20, 24), (17, 27)
    assert resolve_band(1, True, t1, guard, [(21, 25)]) == t1  # tier 1 keeps its night band
    assert resolve_band(3, True, t3, guard, [(21, 25)]) == (21, 25)  # tier 3 takes the rule at night
    assert resolve_band(3, False, t3, guard, []) == guard
    assert resolve_band(3, False, t3, guard, [(21, 25), (22, 26)]) == (22, 25)  # narrowest
    assert resolve_band(3, False, t3, guard, [(21, 22), (24, 26)]) == (21, 22)  # disjoint: first wins


def test_presence_needs_a_real_stay_and_holds_afterwards():
    sat = datetime(2026, 11, 21, 10, 0, tzinfo=AEDT)
    r = Rule("r1", "Weekend", ["climate.ac_lounge"], "presence", presence=["b"], presence_days=["saturday", "sunday"])
    assert not presence_active(r, sat, [SensorPresence(True, sat - timedelta(minutes=3), None)])
    assert presence_active(r, sat, [SensorPresence(True, sat - timedelta(minutes=6), sat)])
    assert presence_active(r, sat, [SensorPresence(False, None, sat - timedelta(minutes=25))])
    assert not presence_active(r, sat, [SensorPresence(False, None, sat - timedelta(minutes=35))])
    tue = sat + timedelta(days=3)
    assert not presence_active(r, tue, [SensorPresence(True, tue - timedelta(minutes=30), tue)])


def test_presence_rule_looks_two_hours_ahead_and_never_runs_at_night():
    sat = datetime(2026, 11, 21, 10, 0, tzinfo=AEDT)
    r = Rule("r1", "Weekend", ["z"], "presence", presence=["b"], presence_days=["saturday"])
    on = {"r1": True}
    assert rule_active(r, sat + timedelta(minutes=90), sat, False, {}, on)
    assert not rule_active(r, sat + timedelta(hours=3), sat, False, {}, on)
    assert not rule_active(r, sat, sat, True, {}, on)
    assert not rule_active(r, sat, sat, False, {}, {"r1": False})


def test_schedule_rule_preconditions_before_it_starts():
    """Office rule 08:00-16:30 at 21-25; empty-room guard 16-28. A warm office at 26.4
    needs cooling to be under 25 by 08:00, so the AC starts shortly before, not at 07:00."""
    mon = datetime(2026, 11, 23, 0, 0, tzinfo=AEDT)
    rule = Rule("o", "Office", ["office"], "schedule", schedule="schedule.office", min=21, max=25)

    def band(zone_id, when):
        in_win = when.hour * 60 + when.minute >= 17 * 60 + 30 or when.hour < 7
        rb = [(rule.min, rule.max)] if zone_id in rule.zones and rule_active(rule, when, when, in_win, {"schedule.office": OFFICE}, {}) else []
        return resolve_band(3, in_win, (17, 27), (16, 28), rb)

    f = hot_forecast(mon, {7: 26, 8: 28, 9: 30, 10: 31})
    def at(h, m):
        now = mon.replace(hour=h, minute=m)
        zs = [ZoneInput("office", "Office", 3, 26.4, ZoneModel(a=0.03, b=0.2))]
        inp = mk(now, zs, f, 26, cloud=50, min_open_zones=1)
        inp.band_fn = band
        return plan(inp)
    assert at(7, 0).action == "off"
    d = at(7, 30)
    assert d.action == "cool", d.reason
    assert d.zone_commands["office"].target == 23.5  # 25 - cool depth, the rule's band ahead
    assert d.zone_commands["office"].setpoint == 23


def test_merge_outdoor_history_prefers_observations_and_borrows_cloud():
    from sc.bootstrap import merge_outdoor_history

    t0 = datetime(2026, 11, 13, 12, tzinfo=timezone.utc)
    weather = [(t0 + timedelta(hours=h), 25.0, 80.0 + h) for h in range(10)]
    assert merge_outdoor_history(weather, []) == (weather, None)

    obs = [(t0 + timedelta(hours=4, minutes=5), 19.0), (t0 + timedelta(hours=6), None), (t0 + timedelta(hours=7), 18.5)]
    merged, since = merge_outdoor_history(weather, obs)
    assert since == (t0 + timedelta(hours=4, minutes=5)).isoformat()
    # model values before the first observation, in the unavailable gap and after the last one lapses
    assert [p[1] for p in merged] == [25.0] * 5 + [19.0, 25.0, 18.5, 25.0]
    assert merged[5][2] == 84.0 and merged[7][2] == 87.0


def test_merge_outdoor_history_drops_a_frozen_observation():
    from sc.bootstrap import merge_outdoor_history

    t0 = datetime(2026, 11, 13, 12, tzinfo=timezone.utc)
    weather = [(t0 + timedelta(hours=h), 25.0 + h, 50.0) for h in range(12)]
    # one value, recorded again hours later, then the sensor recovers
    obs = [(t0, 19.0), (t0 + timedelta(hours=5), 19.0), (t0 + timedelta(hours=9, minutes=30), 18.0)]
    merged, _ = merge_outdoor_history(weather, obs)
    assert [(t - t0).total_seconds() / 3600 for t, _, _ in merged[:3]] == [0, 3, 4]
    assert [v for _, v, _ in merged] == [19.0, 28.0, 29.0, 30.0, 31.0, 32.0, 33.0, 34.0, 18.0, 36.0]
    assert [p[0] for p in merged] == sorted(p[0] for p in merged)


# ---- slight but long excursions (2026-11-20: 24.3 °C at 17:22, back under 24 by about 20:00)
def test_slight_long_overshoot_at_bedtime_is_left_to_come_back_on_its_own():
    now = datetime(2026, 11, 20, 17, 10, tzinfo=AEDT)
    f = [ForecastPoint(now + timedelta(hours=h), 20.5 - h * 0.4, 100) for h in range(8)]
    zs = [ZoneInput("nursery", "Nursery", 1, 24.28, ZoneModel(a=0.025, c=0.0))]
    inp = mk(now, zs, f, 20.7, min_open_zones=1)
    inp.band_fn = band_tog10
    d = plan(inp)
    over = [t for w, t in d.predictions["nursery"] if t > 24]
    assert len(over) * inp.settings.step_min > 60, "scenario must be a long overshoot"
    assert d.action == "off", d.reason


def test_slight_overshoot_that_never_comes_back_is_still_cooled():
    now = datetime(2026, 1, 15, 17, 10, tzinfo=AEDT)
    f = [ForecastPoint(now + timedelta(hours=h), 27, 10) for h in range(8)]
    zs = [ZoneInput("nursery", "Nursery", 1, 24.2, ZoneModel(a=0.02, c=0.0))]
    inp = mk(now, zs, f, 27, min_open_zones=1)
    inp.band_fn = band_tog10
    d = plan(inp)
    assert d.action == "cool", d.reason


def test_slight_long_undershoot_is_left_to_warm_back_on_its_own():
    now = datetime(2026, 9, 10, 22, 0, tzinfo=AEDT)
    f = [ForecastPoint(now + timedelta(hours=h), 22, 100) for h in range(8)]
    zs = [ZoneInput("nursery", "Nursery", 1, 19.75, ZoneModel(a=0.05, b=0.0, c=0.0))]
    inp = mk(now, zs, f, 22, min_open_zones=1, allow_heating=True)
    inp.band_fn = band_tog10
    d = plan(inp)
    under = [t for w, t in d.predictions["nursery"] if t < 20]
    assert len(under) * inp.settings.step_min > 60, "scenario must be a long undershoot"
    assert d.action == "off", d.reason


def test_exactly_at_tolerance_is_within_it():
    now = datetime(2026, 11, 20, 17, 40, tzinfo=AEDT)
    f = [ForecastPoint(now + timedelta(hours=h), 20.5 - h * 0.4, 100) for h in range(8)]
    zs = [ZoneInput("nursery", "Nursery", 1, 24.3, ZoneModel(a=0.025, c=0.0))]
    inp = mk(now, zs, f, 20.7, min_open_zones=1)
    inp.band_fn = band_tog10
    d = plan(inp)
    assert d.action == "off", d.reason


# ------------------------------------------------------------------ IDEAS 14: forecast-aware target
import sc.planner as pl  # noqa: E402

NIGHT = datetime(2026, 11, 20, 22, 0, tzinfo=AEDT)


def _flat_band(zone_id, when):
    return (20.0, 24.0)


def _coast(temp, outdoor_rows, tier=1, n_passive=100, a=0.05, mode="cool", **kw):
    f = [ForecastPoint(NIGHT + timedelta(hours=h), v, 100) for h, v in outdoor_rows]
    zs = [ZoneInput("nursery", "Nursery", tier, temp, ZoneModel(a=a, b=0.0, c=0.0, n_passive=n_passive))]
    inp = mk(NIGHT, zs, f, outdoor_rows[0][1], min_open_zones=1, **kw)
    inp.band_fn = _flat_band
    return inp, zs[0]


def _breaches(inp, z, start, mode):
    """(upper, lower) breach over the 12 h coast horizon, as the planner judges them."""
    sim = pl.replace(inp, settings=pl.replace(inp.settings, horizon_h=12))
    tol = inp.settings.tolerance_c
    pts = [v for _, v in pl.project_passive(sim, z, start_temp=start)]
    return any(v > 24 + tol for v in pts), any(v < 20 - tol for v in pts)


def test_cold_night_aims_shallow():
    inp, z = _coast(24.5, [(0, 8), (14, 8)])
    assert pl._depth_target(inp, z, "cool", False) == 22.5
    assert pl._target(inp, z, "cool", False) == 23.5  # the room would fall below its band: don't cool deep


def test_hot_night_aims_deep():
    inp, z = _coast(24.5, [(0, 30), (14, 30)])
    assert pl._target(inp, z, "cool", False) == 22.5


def test_mild_night_picks_the_shallowest_clean_target():
    inp, z = _coast(24.5, [(0, 25.5), (14, 25.5)])
    t = pl._target(inp, z, "cool", False)
    assert 22.5 < t < 23.5
    assert _breaches(inp, z, t, "cool") == (False, False)
    assert _breaches(inp, z, round(t + 0.1, 1), "cool")[0]  # one step shallower would end over the top


def test_heat_mirror():
    inp, z = _coast(19.5, [(0, 21), (14, 21)])  # warming night: the room comes up by itself
    assert pl._depth_target(inp, z, "heat", False) == 21.5
    assert pl._target(inp, z, "heat", False) == 20.5
    inp, z = _coast(19.5, [(0, 12), (14, 12)])  # freezing night: heat as deep as today
    assert pl._target(inp, z, "heat", False) == 21.5
    assert not _breaches(inp, z, 21.5, "heat")[0]  # and it never goes over the top


def test_falls_back_to_the_fixed_depth():
    cold = [(0, 8), (14, 8)]
    inp, z = _coast(24.5, cold, n_passive=10)  # thin model
    assert pl._target(inp, z, "cool", False) == pl._depth_target(inp, z, "cool", False) == 22.5
    inp, z = _coast(24.5, cold, tier=3)
    assert pl._target(inp, z, "cool", False) == pl._depth_target(inp, z, "cool", False)
    inp, z = _coast(24.5, cold, n_passive=10)  # pre-cool, thin model: no deeper than an ordinary run
    assert pl._target(inp, z, "cool", True) == pl._depth_target(inp, z, "cool", False) == 22.5
    inp, z = _coast(24.5, cold, coast_target=False)
    assert pl._target(inp, z, "cool", False) == pl._depth_target(inp, z, "cool", False)


def test_conflict_avoids_the_opposite_mode_where_it_can():
    # a hot spell then a hard cold snap: shallow targets breach the top early, deep ones the bottom late
    f = [(0, 37), (2, 37), (2.02, 12), (16, 12)]
    inp, z = _coast(24.5, f)
    t = pl._target(inp, z, "cool", False)
    assert t == 23.3
    assert not _breaches(inp, z, t, "cool")[1]  # no overshoot to the cold side
    assert _breaches(inp, z, 23.2, "cool")[1]  # but one step deeper would
    assert _breaches(inp, z, t, "cool")[0]  # accepted: it may need one more top-up


def test_setpoints_are_whole_degrees_and_stop_uses_the_target():
    inp, z = _coast(24.5, [(0, 8), (14, 8)])
    c = pl._zone_commands(inp, "cool", False, {"nursery"})[0]["nursery"]
    assert c.target == 23.5 and c.setpoint == 23.0  # cool floors
    inp, z = _coast(19.5, [(0, 12), (14, 12)])
    c = pl._zone_commands(inp, "heat", False, {"nursery"})[0]["nursery"]
    assert c.target == 21.5 and c.setpoint == 22.0  # heat rounds up
    assert pl._setpoint_for(inp, "cool", 23.0) == 23.0  # an exact whole degree is kept
    assert pl._setpoint_for(inp, "cool", 15.5) == 16.0  # clamped to the unit's range
    inp.max_setpoint = 24
    assert pl._setpoint_for(inp, "heat", 24.5) == 24.0
    # a running cool run at a 23.5 target (23 sent): a room at 23.6 is satisfied
    inp, z = _coast(23.6, [(0, 8), (14, 8)], ac_mode="cool", ac_since=NIGHT - timedelta(hours=1))
    assert pl.plan(inp).action == "off"


# --------------------------------------------------------------------------- door-aware models (IDEAS 12)
from sc.model import DoorModels  # noqa: E402


def _door_zone(door_closed, open_n=200, closed_n=200, temp=24.5):
    doors = DoorModels(
        open=ZoneModel(a=0.20, b=0.0, c=0.0, n_passive=open_n),
        closed=ZoneModel(a=0.02, b=0.0, c=0.0, n_passive=closed_n),
    )
    return ZoneInput("nursery", "Nursery", 1, temp, ZoneModel(a=0.08, b=0.0, c=0.0, n_passive=300), False, doors, door_closed)


def _door_inp(z, outdoor=8.0, **kw):
    f = [ForecastPoint(NIGHT + timedelta(hours=h), outdoor, 100) for h in (0, 14)]
    inp = mk(NIGHT, [z], f, outdoor, min_open_zones=1, **kw)
    inp.band_fn = _flat_band
    return inp


def test_door_model_choice_follows_the_door_and_the_clock():
    day = NIGHT.replace(hour=14)
    z = _door_zone(door_closed=False)
    inp = _door_inp(z)
    assert pl.model_at(inp, z, day) is z.door.open  # by day the door is held as it reads now
    assert pl.model_at(inp, z, day.replace(hour=19)) is z.door.closed  # shut from 18:00 whatever it reads
    assert pl.model_at(inp, z, day.replace(hour=3)) is z.door.closed
    assert pl.model_at(inp, z, day.replace(hour=8)) is z.door.open
    shut = _door_zone(door_closed=True)
    assert pl.model_at(_door_inp(shut), shut, day) is shut.door.closed  # shut now: held shut by day


def test_door_model_falls_back_to_the_blended_model():
    day = NIGHT.replace(hour=14)
    z = _door_zone(door_closed=None)  # sensor unavailable
    assert pl.model_at(_door_inp(z), z, day) is z.model
    z = _door_zone(door_closed=True, closed_n=10)  # shut-door model still thin
    assert pl.model_at(_door_inp(z), z, day) is z.model
    assert pl.model_at(_door_inp(z), z, day.replace(hour=19)) is z.model
    z2 = ZoneInput("nursery", "Nursery", 1, 24.5, ZoneModel(n_passive=300))  # no door sensor at all
    assert pl.model_at(_door_inp(z2), z2, day) is z2.model


def test_shut_door_projects_a_slower_fall_than_open():
    shut, opn = _door_zone(True), _door_zone(False)
    t_shut = pl.project_passive(_door_inp(shut), shut)[-1][1]
    t_open = pl.project_passive(_door_inp(opn), opn)[-1][1]
    # NIGHT is overnight, so both project with the shut-door model: the door reading only matters by day
    assert t_shut == t_open
    day_inp = lambda z: pl.replace(_door_inp(z), now=NIGHT.replace(hour=10))  # noqa: E731
    assert pl.project_passive(day_inp(opn), opn)[2][1] < pl.project_passive(day_inp(shut), shut)[2][1]


def test_coast_waits_for_both_door_models():
    for kw in ({"open_n": 10}, {"closed_n": 10}):
        z = _door_zone(True, **kw)
        inp = _door_inp(z)
        assert pl._target(inp, z, "cool", False) == pl._depth_target(inp, z, "cool", False)
    z = _door_zone(None)  # sensor unreadable: stay on the fixed depth
    inp = _door_inp(z)
    assert pl._target(inp, z, "cool", False) == pl._depth_target(inp, z, "cool", False)
    z = _door_zone(True)  # both learned: the coast target applies (a cold night, so shallow)
    inp = _door_inp(z)
    assert pl._target(inp, z, "cool", False) == 23.5


def test_door_models_round_trip():
    d = DoorModels(ZoneModel(a=0.1, n_passive=5), ZoneModel(a=0.03, n_passive=9))
    d2 = DoorModels.from_dict(d.to_dict())
    assert (d2.open.a, d2.open.n_passive, d2.closed.a, d2.closed.n_passive) == (0.1, 5, 0.03, 9)
    assert DoorModels.from_dict(None).closed.n_passive == 0


# ------------------------------------------------------------------ pre-cool: tier 1 room only, ends with the solar
def _hot_day():
    day = datetime(2026, 1, 15, 0, 0, tzinfo=AEDT)
    f = hot_forecast(day, {14: 34, 15: 36, 16: 36, 17: 35, 18: 34, 19: 32, 20: 30, 21: 28, 22: 26})
    return day.replace(hour=14, minute=0), f


def _running_precool(now, f, nursery, master, surplus, low_min=12.0, **kw):
    from dataclasses import replace

    inp = mk(now, zones(nursery, master), f, 34, ac_mode="cool", ac_since=now - timedelta(minutes=45), surplus=surplus, cloud=0, **kw)
    return plan(replace(inp, run_is_ours=True, running_precool=True, solar_low_min=low_min))


def test_precool_needs_a_tier_one_need():
    """Another room needing cooling later doesn't start a pre-cool: only the room that keeps its cool does."""
    now, f = _hot_day()
    no_tier1 = [z for z in zones(23.5, 24.8) if z.tier != 1]
    d = plan(mk(now, no_tier1, f, 34, surplus=4000, cloud=0))
    assert not d.precool, d.reason
    d = plan(mk(now, zones(23.5, 24.8), f, 34, surplus=4000, cloud=0))
    assert d.precool and "Nursery" in d.reason


def test_precool_leaves_the_tier_two_room_closed():
    now, f = _hot_day()
    d = plan(mk(now, zones(23.5, 24.8), f, 34, surplus=4000, cloud=0))
    assert d.precool
    assert d.zone_commands["nursery"].on
    assert not d.zone_commands["master"].on, "the big open-door room is cooled later, not pre-cooled"
    # the duct-protection filler is a tier 3 room, not Master
    assert sum(1 for c in d.zone_commands.values() if c.on) == 3


def test_ordinary_cooling_still_opens_the_tier_two_room():
    now = datetime(2026, 1, 15, 22, 0, tzinfo=AEDT)
    f = hot_forecast(now, {22: 32, 23: 31, 0: 30})
    d = plan(mk(now, zones(25.6, 24.8, others=24.0), f, 32))
    assert not d.precool and d.zone_commands["master"].on


def test_running_precool_ignores_the_tier_two_room():
    """Done when the tier 1 room is at its pre-cool target, however warm Master still is."""
    now, f = _hot_day()
    d = _running_precool(now, f, nursery=22.0, master=24.9, surplus=4000)
    assert d.action == "off" and "complete" in d.reason
    d = _running_precool(now, f, nursery=23.9, master=22.0, surplus=4000)
    assert d.action == "cool" and d.precool and "Nursery" in d.reason


def test_precool_stops_when_the_solar_drops_even_with_a_later_need():
    """The old rule kept it going whenever any room would need cooling later: i.e. on grid power."""
    now, f = _hot_day()
    d = _running_precool(now, f, nursery=25.5, master=24.0, surplus=500)
    assert d.action == "off" and "solar surplus" in d.reason
    d = _running_precool(now, f, nursery=25.5, master=24.0, surplus=4000)
    assert d.action == "cool" and d.precool


def test_precool_stops_when_the_switch_is_turned_off():
    now, f = _hot_day()
    d = _running_precool(now, f, nursery=25.5, master=24.0, surplus=4000, precool_enabled=False)
    assert d.action == "off" and "switched off" in d.reason


def test_precool_not_stopped_inside_the_minimum_run():
    from dataclasses import replace

    now, f = _hot_day()
    inp = mk(now, zones(25.5, 24.0), f, 34, ac_mode="cool", ac_since=now - timedelta(minutes=10), surplus=500, cloud=0)
    d = plan(replace(inp, run_is_ours=True, running_precool=True))
    assert d.action == "cool" and "minimum run" in d.reason


def test_precool_with_a_need_due_carries_on_as_an_ordinary_run():
    """The solar fades but the room's cooling is due: no stop and restart, just the ordinary target."""
    now, f = _hot_day()
    d = _running_precool(now, f, nursery=26.3, master=24.0, surplus=500)
    assert d.action == "cool" and not d.precool, d.reason
    assert d.zone_commands["master"].on  # ordinary cooling: Master is above its target too


def test_a_passing_cloud_does_not_end_a_precool():
    """The surplus must stay low for 10 minutes before the pre-cool stops; a dip is not the sun going."""
    now, f = _hot_day()
    for minutes in (0.0, 3.0, 9.0):
        d = _running_precool(now, f, nursery=25.5, master=24.0, surplus=500, low_min=minutes)
        assert d.action == "cool" and d.precool, (minutes, d.reason)
    d = _running_precool(now, f, nursery=25.5, master=24.0, surplus=500, low_min=10.0)
    assert d.action == "off" and "solar surplus" in d.reason
    # recovered: back above the stop level, so it carries on whatever the earlier dip was
    d = _running_precool(now, f, nursery=25.5, master=24.0, surplus=4000, low_min=30.0)
    assert d.action == "cool" and d.precool


def test_switching_the_precool_off_is_immediate_not_debounced():
    now, f = _hot_day()
    d = _running_precool(now, f, nursery=25.5, master=24.0, surplus=4000, low_min=0.0, precool_enabled=False)
    assert d.action == "off" and "switched off" in d.reason


# ------------------------------------------------------------------ tier 2 run cap (IDEAS 16)
def _night_run(master, nursery=23.0, capped=(), **kw):
    from dataclasses import replace

    now = datetime(2026, 1, 15, 22, 0, tzinfo=AEDT)
    f = hot_forecast(now, {22: 30, 23: 29, 0: 28, 1: 27})
    inp = mk(now, zones(nursery, master, others=24.0), f, 30, ac_mode="cool", ac_since=now - timedelta(minutes=50), **kw)
    return plan(replace(inp, run_is_ours=True, capped_zones=frozenset(capped)))


def test_a_run_for_the_tier_two_room_alone_stops_when_it_hits_the_cap():
    d = _night_run(master=25.6)
    assert d.action == "cool" and d.zone_commands["master"].on  # not capped: carries on to target
    d = _night_run(master=25.6, capped=["master"])
    assert d.action == "off" and "run cap" in d.reason and "Master" in d.reason


def test_a_capped_tier_two_room_is_shut_while_another_room_still_needs_the_ac():
    d = _night_run(master=25.6, nursery=25.4, capped=["master"])
    assert d.action == "cool" and d.zone_commands["nursery"].on
    assert not d.zone_commands["master"].on
    assert sum(1 for c in d.zone_commands.values() if c.on) == 3  # ductwork still protected, by other rooms
    assert d.myzone != "master"


def test_cool_down_stops_the_tier_two_room_starting_a_run():
    now = datetime(2026, 1, 15, 22, 0, tzinfo=AEDT)
    f = hot_forecast(now, {22: 30, 23: 30, 0: 30, 1: 30})
    inp = mk(now, zones(23.0, 25.6, others=24.0), f, 30, last_stop=now - timedelta(minutes=30))
    assert plan(inp).action == "cool"  # it would start
    from dataclasses import replace

    d = plan(replace(inp, capped_zones=frozenset(["master"])))
    assert d.action == "off" and not d.needs


def test_the_hard_limit_overrides_the_cap():
    """Master 1 °C past its band edge (25 + 1.0) is cooled regardless of the cool-down."""
    d = _night_run(master=26.4, capped=["master"])
    assert d.action == "cool" and d.zone_commands["master"].on


def test_the_cap_applies_only_to_what_the_controller_reports():
    assert _night_run(master=25.6, capped=["nursery"]).zone_commands["master"].on


# ------------------------------------------------------------------ forecast-aware pre-cool
def test_precool_on_a_cold_night_aims_shallow():
    """The same logic as an ordinary run: a night that cools the room by itself needs little banked."""
    inp, z = _coast(24.5, [(0, 8), (14, 8)])
    assert pl._depth_target(inp, z, "cool", True) == 21.0  # the fixed pre-cool depth: 24 - 3.0
    assert pl._target(inp, z, "cool", True) == 23.5  # even this falls below the band by morning: the shallowest is chosen


def test_precool_on_a_hot_night_may_go_to_the_full_precool_depth():
    inp, z = _coast(24.5, [(0, 36), (14, 36)])
    assert pl._target(inp, z, "cool", True) <= 22.5
    assert pl._target(inp, z, "cool", True) >= pl._depth_target(inp, z, "cool", True)  # never deeper than precool_depth


def test_precool_with_the_forecast_aware_target_off_keeps_the_full_depth():
    inp, z = _coast(24.5, [(0, 8), (14, 8)], coast_target=False)
    assert pl._target(inp, z, "cool", True) == 21.0


# --- tier 1 gate (batch 2, item 1): the bedroom is opened only when a run is for it --------------------
DAYTIME = datetime(2026, 11, 29, 14, 0, tzinfo=AEDT)  # day band 18-26 for every zone
FLAT = [ForecastPoint(DAYTIME + timedelta(hours=h), 20.0, 50) for h in range(1, 8)]


def gate_inp(nursery, others=17.5, **kw):
    return mk(DAYTIME, zones(nursery, 22.0, others), FLAT, 20.0, **kw)


def test_gate_a_a_heat_run_for_other_rooms_leaves_the_nursery_shut():
    # the 27 Nov case: the living areas are cold, the bedroom sits comfortably in band
    inp = gate_inp(22.3)
    cmds, myzone = _zone_commands(inp, "heat", False, {"lounge", "office", "living"})
    assert not cmds["nursery"].on
    assert myzone not in (None, "nursery")


def test_gate_b_inside_the_margin_of_the_edge_it_opens():
    cmds, _ = _zone_commands(gate_inp(18.8), "heat", False, {"lounge", "office", "living"})
    assert cmds["nursery"].on  # 18.8 < 18 + 1.0
    cmds, _ = _zone_commands(gate_inp(19.2), "heat", False, {"lounge", "office", "living"})
    assert not cmds["nursery"].on


def test_gate_c_its_own_need_opens_it():
    cmds, myzone = _zone_commands(gate_inp(22.3), "heat", False, {"nursery", "lounge"})
    assert cmds["nursery"].on


def test_gate_d_an_opposite_need_still_ends_the_run():
    now = DAYTIME
    zs = zones(26.8, 22.0, 20.0)
    hot = [ForecastPoint(now + timedelta(hours=h), 34.0, 10) for h in range(1, 8)]
    inp = mk(now, zs, hot, 34.0, ac_mode="heat", ac_since=now - timedelta(minutes=60))
    d = plan(inp)
    assert d.action == "off" and d.reason.startswith("Stopping heat")


def test_gate_e_a_precool_still_opens_the_nursery():
    cmds, myzone = _zone_commands(gate_inp(22.3, others=23.0), "cool", True, {"nursery"})
    assert cmds["nursery"].on and myzone == "nursery"


def test_gate_f_the_filler_picks_the_nursery_last():
    inp = gate_inp(22.3)
    cmds, _ = _zone_commands(inp, "heat", False, {"lounge", "office"})
    assert sum(c.on for c in cmds.values()) == 3 and not cmds["nursery"].on
    inp = mk(DAYTIME, zones(22.3, 22.0, 17.5), FLAT, 20.0, min_open_zones=5)
    cmds, _ = _zone_commands(inp, "heat", False, {"lounge", "office"})
    assert cmds["nursery"].on  # the ductwork rule outranks the gate when nothing else is left


def test_gate_g_off_reproduces_the_old_commands():
    inp = gate_inp(22.3, tier1_gate=False)
    cmds, _ = _zone_commands(inp, "heat", False, {"lounge", "office", "living"})
    assert cmds["nursery"].on


def test_gate_h_a_hard_violation_opens_it_and_drives():
    inp = gate_inp(16.5, tier1_margin_c=0.0)
    cmds, myzone = _zone_commands(inp, "heat", False, {"lounge"})
    assert cmds["nursery"].on and myzone == "nursery"


def test_gate_i_a_shut_nursery_does_not_keep_a_run_alive():
    now = DAYTIME
    zs = zones(19.0, 22.0, 23.5)  # nursery a little under its heat target, but outside the margin
    warm = [ForecastPoint(now + timedelta(hours=h), 24.0, 20) for h in range(1, 8)]  # no need of its own later
    inp = mk(now, zs, warm, 24.0, ac_mode="heat", ac_since=now - timedelta(minutes=60))
    assert "complete" in plan(inp).reason
    inp = mk(now, zs, warm, 24.0, ac_mode="heat", ac_since=now - timedelta(minutes=60), tier1_gate=False)
    assert "complete" not in plan(inp).reason


def test_review_flags_the_nursery_open_for_a_run_that_is_not_for_it_and_the_tier_that_started_it():
    # the gate on: she is shut, so nothing is "unneeded"; the run started for a tier 3 need
    zs = zones(22.3, 22.0, 16.0)  # the other rooms are hard-violation cold in the day band
    d = plan(mk(DAYTIME, zs, FLAT, 20.0))
    assert d.action == "heat" and d.start_tier == 3 and not d.tier1_unneeded
    # the gate off: she is opened anyway, and the review counts it
    d = plan(mk(DAYTIME, zs, FLAT, 20.0, tier1_gate=False))
    assert d.tier1_unneeded
    # near her edge she is open on purpose, so it isn't counted
    d = plan(mk(DAYTIME, zones(18.5, 22.0, 16.0), FLAT, 20.0))
    assert d.zone_commands["nursery"].on and not d.tier1_unneeded
    # a pre-cool is for her
    assert not plan(mk(DAYTIME, zones(22.3, 22.0, 16.0), FLAT, 20.0)).precool


def test_precool_yields_to_a_due_tier_two_need():
    """A running pre-cool ignored Master however overdue it was; once its need is due the run is ordinary."""
    now, f = _hot_day()
    now = now.replace(hour=16, minute=30)
    d = _running_precool(now, f, nursery=24.3, master=27.5, surplus=4000)
    assert d.action == "cool" and not d.precool, d.reason
    assert d.zone_commands["master"].on
    # not due yet (Master cool): the pre-cool stays tier 1 only
    d = _running_precool(now, f, nursery=24.3, master=22.0, surplus=4000)
    assert d.precool and not d.zone_commands["master"].on


# ------------------------------------------------------------------ IDEAS 26: record-only fan/airflow log
def test_active_rate_log_keeps_a_running_mean_per_fan_and_zone_count():
    from sc.model import ActiveRateLog

    log = ActiveRateLog()
    for s in (2.0, 4.0):
        log.add("z1", "cool", "medium", 4, s)
    log.add("z2", "cool", "high", 4, 6.0)
    log.add("z1", "heat", None, 3, 1.0)
    assert log.summary()["z1|cool|medium|4"] == {"n": 2, "mean": 3.0}
    assert log.summary()["z2|cool|high|4"] == {"n": 1, "mean": 6.0}
    assert "z1|heat|unknown|3" in log.summary()


def test_active_rate_log_ignores_samples_outside_the_learning_window():
    from sc.model import ActiveRateLog

    log = ActiveRateLog()
    for s in (0.1, -1.0, 12.5):
        log.add("z1", "cool", "medium", 4, s)
    assert log.summary() == {}


def test_active_rate_log_round_trips_and_survives_damaged_storage():
    from sc.model import ActiveRateLog

    log = ActiveRateLog()
    log.add("z1", "cool", "high", 5, 3.0)
    again = ActiveRateLog.from_dict(log.to_dict())
    assert again.summary() == log.summary()
    assert ActiveRateLog.from_dict(None).summary() == {}  # a store from an older version
    assert ActiveRateLog.from_dict({"z1|cool|high|5": "junk", "x": [2, 1.5]}).summary() == {"x": {"n": 2, "mean": 1.5}}


# ------------------------------------------------------------------ setpoint offset for a room sensor, MyZone, pre-cool yield
def _with_ac_temp(zs, zone_id, ac_temp, room_sensor=True):
    from dataclasses import replace as rep

    return [rep(z, ac_temp=ac_temp, room_sensor=room_sensor) if z.zone_id == zone_id else z for z in zs]


def _nursery_sp(room, ac, target_inp_kw=None, mode="cool", **kw):
    from sc.planner import _setpoint_for

    zs = _with_ac_temp(zones(room, 24.0), "nursery", ac, **(target_inp_kw or {}))
    inp = mk(DAYTIME, zs, FLAT, 30.0, **kw)
    return _setpoint_for(inp, mode, 24.0 if mode == "cool" else 22.0, zs[0])


def test_setpoint_allows_for_a_room_sensor_reading_warmer_than_the_ac_sensor():
    """5 Dec: target 24.0, room 24.3, AC sensor 24.1: a setpoint of 24 held the AC's sensor at 24 for three hours."""
    assert _nursery_sp(24.3, 24.1) == 23.0
    assert _nursery_sp(24.3, 24.1, setpoint_offset_comp=False) == 24.0


def test_setpoint_offset_ignores_a_gap_under_the_deadband():
    assert _nursery_sp(24.1, 24.0) == 24.0  # 0.1: noise, unchanged
    assert _nursery_sp(24.2, 24.0) == 23.0  # 0.2: shifted
    assert _nursery_sp(23.9, 24.0) == 24.0  # AC reads warmer: never raises a cool setpoint


def test_setpoint_offset_leaves_a_half_degree_target_alone_and_is_capped():
    from sc.planner import _setpoint_for

    zs = _with_ac_temp(zones(23.0, 24.0), "nursery", 22.7)
    inp = mk(DAYTIME, zs, FLAT, 30.0)
    assert _setpoint_for(inp, "cool", 22.5, zs[0]) == 22.0  # 22.5 - 0.3 floors to 22, same as without the offset
    zs = _with_ac_temp(zones(30.0, 24.0), "nursery", 20.0)  # a 10 C gap is capped at 2
    assert _setpoint_for(mk(DAYTIME, zs, FLAT, 30.0), "cool", 24.0, zs[0]) == 22.0


def test_setpoint_offset_heat_mirror_and_no_room_sensor_or_ac_temp():
    from sc.planner import _setpoint_for

    zs = _with_ac_temp(zones(21.7, 24.0), "nursery", 21.9)  # AC reads 0.2 warmer than the room: heat harder
    assert _setpoint_for(mk(DAYTIME, zs, FLAT, 5.0), "heat", 22.0, zs[0]) == 23.0
    zs = _with_ac_temp(zones(24.3, 24.0), "nursery", 24.1, room_sensor=False)
    assert _setpoint_for(mk(DAYTIME, zs, FLAT, 30.0), "cool", 24.0, zs[0]) == 24.0  # no room sensor: unchanged
    zs = zones(24.3, 24.0)  # no ac_temp
    assert _setpoint_for(mk(DAYTIME, zs, FLAT, 30.0), "cool", 24.0, zs[0]) == 24.0
    zs = _with_ac_temp(zones(24.0, 24.0), "nursery", 24.3)  # room cooler than the AC sensor: never raise the setpoint
    assert _setpoint_for(mk(DAYTIME, zs, FLAT, 30.0), "cool", 24.0, zs[0]) == 24.0


def test_myzone_is_a_zone_the_run_is_for_not_a_zone_that_is_merely_open():
    inp = mk(DAYTIME, zones(25.5, 26.5, 23.0), FLAT, 30.0)  # nursery within a degree of the band top: the gate opens it
    cmds, myzone = _zone_commands(inp, "cool", False, {"master"})
    assert cmds["nursery"].on and myzone == "master"  # nursery is open but the run isn't for it
    cmds, myzone = _zone_commands(inp, "cool", False, {"nursery", "master"})
    assert myzone == "nursery"  # an ordinary tier 1 need still makes it the driver


def test_precool_yields_only_when_the_option_is_on():
    now, f = _hot_day()
    now = now.replace(hour=16, minute=30)
    d = _running_precool(now, f, nursery=24.3, master=27.5, surplus=4000, precool_yields_tier2=False)
    assert d.precool and not d.zone_commands["master"].on


def _driver(nursery, prev, due=frozenset(), needing=frozenset({"nursery", "master"}), master=27.0):
    inp = mk(DAYTIME, zones(nursery, master, 23.0), FLAT, 30.0, ac_mode="cool")
    inp.prev_driver = prev
    cmds, myzone = _zone_commands(inp, "cool", False, set(needing), frozenset(), due)
    return cmds, myzone


def test_myzone_stays_with_the_driver_while_tier_1_hovers_at_its_target():
    tgt = _driver(25.0, None)[0]["nursery"].target
    # without a previous driver the room just past its target takes the job, then gives it back
    assert _driver(tgt + 0.1, None)[1] == "nursery" and _driver(tgt - 0.1, None)[1] == "master"
    # with Master holding it, the room hovering around its target never takes it
    for t in (tgt + 0.1, tgt - 0.1, tgt + 0.1, tgt + 0.3):
        assert _driver(t, "master")[1] == "master"


def test_tier_1_takes_the_driver_back_when_clearly_over_due_or_past_the_hard_limit():
    tgt = _driver(25.0, None)[0]["nursery"].target
    assert _driver(tgt + 0.5, "master")[1] == "nursery"  # more than the tolerance over
    assert _driver(tgt + 0.1, "master", due=frozenset({"nursery"}))[1] == "nursery"  # its own need is due


def test_driver_hysteresis_lets_go_once_the_driver_is_at_its_target():
    cmds, _ = _driver(25.0, None)
    mt = cmds["master"].target
    # Master reached its target: the job moves on rather than sticking to a zone that is done
    assert _driver(_driver(25.0, None)[0]["nursery"].target + 0.1, "master", master=mt - 0.1)[1] == "nursery"


# ------------------------------------------------------------------ IDEAS 28: tier 3 rooms a run is for go to target
from dataclasses import replace  # noqa: E402


def _t3_run(temp, rule_band=True, mins=20, suspended=frozenset(), heat=False, **kw):
    """An occupied tier 3 room (a comfort rule, day band 18-26, cool target 24.5 / heat target 19.5) mid-run."""
    now = DAYTIME
    out = 4.0 if heat else 36.0
    f = [ForecastPoint(now + timedelta(hours=h), out, 0) for h in range(1, 8)]
    zs = [replace(z, temp=temp, rule_band=rule_band) if z.zone_id == "lounge" else z for z in zones(22.0, 22.0, 22.0)]
    inp = mk(now, zs, f, out, ac_mode="heat" if heat else "cool", ac_since=now - timedelta(minutes=mins), min_run_min=15, **kw)
    return plan(replace(inp, run_is_ours=True, tier3_suspended=suspended))


def test_tier3_run_for_an_occupied_room_goes_to_its_target_not_just_back_into_band():
    """16 Dec: runs for a rule-band room ended at 23.9-24.4 against a 23.5 target, as soon as it was back in band."""
    d = _t3_run(25.0)  # inside its 18-26 band, above target + 0.2
    assert d.action == "cool" and "Lounge" in d.reason
    assert _t3_run(24.6).action == "off"  # within 0.2 of the 24.5 target
    # unchanged: the same room without a rule band ends at its band edge, as before
    assert _t3_run(25.0, rule_band=False).action == "off"
    assert _t3_run(26.5, rule_band=False).action == "cool"  # above the band top it still counts


def test_tier3_run_to_target_option_off_reproduces_the_band_edge_rule():
    assert _t3_run(25.0, tier3_run_to_target=False).action == "off"
    assert _t3_run(26.5, tier3_run_to_target=False).action == "cool"


def test_tier3_suspended_room_falls_back_to_the_band_edge_but_is_still_served_above_it():
    sus = frozenset({"lounge"})
    assert _t3_run(25.0, suspended=sus).action == "off"
    assert _t3_run(26.5, suspended=sus).action == "cool"  # above its band top it is still served


def test_tier3_heat_mirror():
    assert _t3_run(19.0, heat=True).action == "heat"  # inside its band, below target - 0.2
    assert _t3_run(19.4, heat=True).action == "off"
    assert _t3_run(19.0, heat=True, tier3_run_to_target=False).action == "off"


def test_tier1_and_2_rules_are_unchanged_by_the_tier3_option():
    on = plan(mk(DAYTIME, zones(24.9, 24.9, 22.0), FLAT, 30.0, ac_mode="cool", ac_since=DAYTIME - timedelta(minutes=45), min_run_min=15))
    off = plan(mk(DAYTIME, zones(24.9, 24.9, 22.0), FLAT, 30.0, ac_mode="cool", ac_since=DAYTIME - timedelta(minutes=45), min_run_min=15, tier3_run_to_target=False))
    assert (on.action, on.reason) == (off.action, off.reason)
