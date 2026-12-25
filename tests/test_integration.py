"""End-to-end test inside a real Home Assistant test instance."""
from __future__ import annotations

from datetime import timedelta

import pytest
from homeassistant.core import HomeAssistant, ServiceResponse, SupportsResponse
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed, async_mock_service

DOMAIN = "drift"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


def _zone(hass, name, temp, setpoint=24, state="heat_cool"):
    hass.states.async_set(
        f"climate.ac_{name}",
        state,
        {"friendly_name": f"AC {name.title()}", "current_temperature": temp, "temperature": setpoint, "hvac_modes": ["off", "heat_cool"]},
    )


async def _setup_states(hass, nursery=24.5, outdoor=25.0, forecast_temps=None):
    hass.config.latitude, hass.config.longitude = -33.87, 151.21
    await hass.config.async_set_time_zone("Australia/Sydney")
    hass.states.async_set("climate.ac", "off", {"friendly_name": "AC", "current_temperature": nursery, "temperature": 22, "hvac_modes": ["off", "cool", "heat", "fan_only", "dry"]})
    for n, t in [("nursery", nursery), ("master", 24.4), ("office", 24.4), ("lounge", 23.6), ("living", 23.7)]:
        _zone(hass, n, t)
    hass.states.async_set("select.ac_myzone", "Inactive", {"options": ["Inactive", "Office", "Lounge", "Living", "Nursery", "Master"]})
    hass.states.async_set("sensor.nursery_temperature", str(nursery), {"device_class": "temperature", "unit_of_measurement": "°C"})
    hass.states.async_set("weather.home", "cloudy", {"temperature": outdoor, "cloud_coverage": 90})
    hass.states.async_set("sensor.grid_power", "-500", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.grid_power_phase_b", "-200", {"unit_of_measurement": "W"})
    hass.states.async_set("automation.nursery_too_hot", "on", {})

    temps = forecast_temps or [22.3, 22.0, 21.5, 20.8, 20.2, 20.4, 19.9, 20.2]

    async def get_forecasts(call) -> ServiceResponse:
        now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        return {
            "weather.home": {
                "forecast": [
                    {"datetime": (now + timedelta(hours=i + 1)).isoformat(), "temperature": t, "cloud_coverage": 90}
                    for i, t in enumerate(temps)
                ]
            }
        }

    hass.services.async_register("weather", "get_forecasts", get_forecasts, supports_response=SupportsResponse.ONLY)


async def _config_flow(hass, **zone_extra):
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert r["step_id"] == "user"
    r = await hass.config_entries.flow.async_configure(
        r["flow_id"], {"name": "Drift", "main_climate": "climate.ac", "myzone_select": "select.ac_myzone", "weather": "weather.home"}
    )
    assert r["step_id"] == "zones"
    r = await hass.config_entries.flow.async_configure(
        r["flow_id"],
        {
            "tier1_zone": "climate.ac_nursery",
            "tier1_sensor": "sensor.nursery_temperature",
            "tier2_zones": ["climate.ac_master"],
            "tier3_zones": ["climate.ac_office", "climate.ac_lounge", "climate.ac_living"],
            "constant_zones": ["climate.ac_lounge", "climate.ac_living"],
            **zone_extra,
        },
    )
    assert r["step_id"] == "energy"
    r = await hass.config_entries.flow.async_configure(
        r["flow_id"],
        {
            "grid_power": "sensor.grid_power",
            "grid_import_negative": True,
            "ac_phase_power": "sensor.grid_power_phase_b",
            "automations_to_disable": ["automation.nursery_too_hot"],
        },
    )
    assert r["type"] == "create_entry"
    await hass.async_block_till_done()
    return r["result"]


async def test_setup_shadow_mode_then_enable_cools_when_hot(hass: HomeAssistant, freezer):
    freezer.move_to("2026-01-15 21:00:00+11:00")
    await _setup_states(hass, nursery=26.4, outdoor=31, forecast_temps=[31, 30, 29, 28, 27, 26, 25, 24])
    set_mode = async_mock_service(hass, "climate", "set_hvac_mode")
    set_temp = async_mock_service(hass, "climate", "set_temperature")
    auto_off = async_mock_service(hass, "automation", "turn_off")

    entry = await _config_flow(hass)
    # the integration's own select platform registers select.select_option; mock it afterwards
    select = async_mock_service(hass, "select", "select_option")
    status = hass.states.get("sensor.drift_status")
    assert status is not None
    assert status.state == "disabled"
    assert "Shadow mode — would cool" in status.attributes["reason"]
    assert not set_mode  # shadow mode never touches the AC

    # entities exist
    for eid in [
        "switch.drift_control_enabled",
        "switch.drift_solar_pre_cool",
        "number.drift_tier_1_overnight_max",
        "time.drift_overnight_window_start",
        "binary_sensor.drift_overnight_window_active",
        "sensor.drift_tier_1_predicted_in_1h",
        "sensor.drift_ac_energy_from_grid",
        "sensor.drift_tuning_suggestions",
    ]:
        assert hass.states.get(eid) is not None, eid
    assert hass.states.get("number.drift_tier_1_overnight_max").state == "25.0"
    assert hass.states.get("time.drift_overnight_window_start").state == "17:30:00"
    assert hass.states.get("binary_sensor.drift_overnight_window_active").state == "on"

    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.drift_control_enabled"}, blocking=True)
    await hass.async_block_till_done()

    assert auto_off and auto_off[0].data["entity_id"] == ["automation.nursery_too_hot"]
    main_calls = [c for c in set_mode if c.data["entity_id"] == "climate.ac"]
    assert main_calls and main_calls[-1].data["hvac_mode"] == "cool"
    assert any(c.data == {"entity_id": "climate.ac_nursery", "temperature": 23.0} for c in set_temp)
    assert select and select[-1].data["option"] == "Nursery"
    st = hass.states.get("sensor.drift_status")
    assert st.state == "cooling", st.attributes["reason"]

    await hass.config_entries.async_unload(entry.entry_id)


async def test_tonight_scenario_holds_off(hass: HomeAssistant, freezer):
    freezer.move_to("2026-11-19 18:40:00+11:00")
    await _setup_states(hass, nursery=24.5, outdoor=25.0)
    set_mode = async_mock_service(hass, "climate", "set_hvac_mode")
    async_mock_service(hass, "automation", "turn_off")
    entry = await _config_flow(hass)
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.drift_control_enabled"}, blocking=True)
    await hass.async_block_till_done()
    st = hass.states.get("sensor.drift_status")
    assert st.state == "idle", st.attributes["reason"]
    assert not [c for c in set_mode if c.data["entity_id"] == "climate.ac"]
    pred = hass.states.get("sensor.drift_tier_1_predicted_in_3h")
    assert float(pred.state) < 24.5
    await hass.config_entries.async_unload(entry.entry_id)


async def test_manual_override_pauses(hass: HomeAssistant, freezer):
    freezer.move_to("2026-11-19 19:00:00+11:00")
    await _setup_states(hass, nursery=23.0, outdoor=22.0)
    async_mock_service(hass, "climate", "set_hvac_mode")
    async_mock_service(hass, "automation", "turn_off")
    entry = await _config_flow(hass)
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.drift_control_enabled"}, blocking=True)
    await hass.async_block_till_done()
    # someone turns the AC on by hand
    hass.states.async_set("climate.ac", "heat", {"current_temperature": 23, "temperature": 22, "hvac_modes": ["off", "cool", "heat"]})
    c = entry.runtime_data
    await c._async_control(dt_util.now() + timedelta(minutes=5))
    await hass.async_block_till_done()
    assert hass.states.get("sensor.drift_status").state == "manual_override"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_options_flow_tuning(hass: HomeAssistant, freezer):
    freezer.move_to("2026-11-19 19:00:00+11:00")
    await _setup_states(hass)
    entry = await _config_flow(hass)
    r = await hass.config_entries.options.async_init(entry.entry_id)
    assert r["type"] == "menu"
    r = await hass.config_entries.options.async_configure(r["flow_id"], {"next_step_id": "tuning"})
    assert r["step_id"] == "tuning"
    data = {k: v for k, v in {
        "min_run_minutes": 40, "min_off_minutes": 20, "start_lag_minutes": 15, "cool_depth": 2.0, "heat_depth": 1.5,
        "tolerance_c": 0.3, "recovery_max_c": 0.7, "recovery_minutes": 45, "horizon_hours": 6, "min_open_zones": 3, "override_minutes": 120, "allow_cooling": True,
        "allow_heating": True, "precool_depth": 3.0, "precool_start_hour": 13, "precool_min_outdoor_c": 28,
        "precool_min_surplus_w": 2500, "import_tariff": 0.3, "feed_in_tariff": 0.05}.items()}
    r = await hass.config_entries.options.async_configure(r["flow_id"], data)
    assert r["type"] == "create_entry"
    await hass.async_block_till_done()
    assert entry.runtime_data.cfg["cool_depth"] == 2.0
    await hass.config_entries.async_unload(entry.entry_id)


async def test_tog_select_sets_band_and_notifies(hass: HomeAssistant, freezer):
    freezer.move_to("2026-11-19 16:30:00+11:00")
    await _setup_states(hass, nursery=23.0, outdoor=24.0, forecast_temps=[24, 23, 22, 21, 20, 19, 18, 17, 16, 16, 15, 15, 15, 16, 17, 19])
    async_mock_service(hass, "climate", "set_hvac_mode")
    async_mock_service(hass, "climate", "set_temperature")
    notify = async_mock_service(hass, "notify", "mobile_app_test_phone")
    entry = await _config_flow(hass)

    await hass.services.async_call("select", "select_option", {"entity_id": "select.drift_tier_1_sleepwear_tog", "option": "1.0"}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get("number.drift_tier_1_overnight_min").state == "20.0"
    assert hass.states.get("number.drift_tier_1_overnight_max").state == "24.0"

    rec = hass.states.get("sensor.drift_tier_1_sleepwear_recommendation")
    assert rec.state in ("0.2", "1.0", "1.5", "2.5", "3.5"), rec.attributes

    # hand-editing the tier 1 band drops back to Manual
    await hass.services.async_call("number", "set_value", {"entity_id": "number.drift_tier_1_overnight_max", "value": 23.5}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get("select.drift_tier_1_sleepwear_tog").state == "Manual"

    # configure the bedtime notification via options, then reach 17:00
    r = await hass.config_entries.options.async_init(entry.entry_id)
    r = await hass.config_entries.options.async_configure(r["flow_id"], {"next_step_id": "tog"})
    assert r["step_id"] == "tog"
    form = {"notify_service": "notify.mobile_app_test_phone", "notify_time": "17:00:00"}
    for k, (lo, hi) in {"0_2": (24, 27), "1_0": (20, 24), "1_5": (18, 22), "2_5": (16, 20), "3_5": (13, 16)}.items():
        form[f"tog_{k}_min"], form[f"tog_{k}_max"] = lo, hi
    r = await hass.config_entries.options.async_configure(r["flow_id"], form)
    assert r["type"] == "create_entry"
    await hass.async_block_till_done()

    entry = hass.config_entries.async_get_entry(entry.entry_id)
    c = entry.runtime_data
    freezer.move_to("2026-11-19 17:01:00+11:00")
    await c._async_control(dt_util.now())
    await c._async_sample(dt_util.now())
    await hass.async_block_till_done()
    assert len(notify) == 1
    assert "TOG tonight" in notify[0].data["message"]
    await c._async_sample(dt_util.now())
    assert len(notify) == 1  # once per day
    await hass.config_entries.async_unload(entry.entry_id)



async def _enabled_hot(hass, freezer):
    freezer.move_to("2026-01-15 21:00:00+11:00")
    await _setup_states(hass, nursery=26.4, outdoor=31, forecast_temps=[31, 30, 29, 28, 27, 26, 25, 24])
    set_mode = async_mock_service(hass, "climate", "set_hvac_mode")
    async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "automation", "turn_off")
    pn_create = async_mock_service(hass, "persistent_notification", "create")
    pn_dismiss = async_mock_service(hass, "persistent_notification", "dismiss")
    entry = await _config_flow(hass)
    async_mock_service(hass, "select", "select_option")
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.drift_control_enabled"}, blocking=True)
    await hass.async_block_till_done()
    return entry, set_mode, pn_create, pn_dismiss


def _main_cmds(calls):
    return [c.data["hvac_mode"] for c in calls if c.data["entity_id"] == "climate.ac"]


async def test_dropped_command_is_retried_then_reported_not_treated_as_override(hass, freezer):
    entry, set_mode, pn_create, _ = await _enabled_hot(hass, freezer)
    c = entry.runtime_data
    assert _main_cmds(set_mode) == ["cool"]
    # MyAir never applies it: climate.ac stays "off"
    for _ in range(4):
        freezer.tick(timedelta(seconds=95))
        await c._async_sample(dt_util.now())
    assert _main_cmds(set_mode) == ["cool", "cool", "cool"]
    assert pn_create and "hasn't responded" in pn_create[0].data["message"]
    assert "Nursery is 26.4" in pn_create[0].data["message"]
    freezer.tick(timedelta(minutes=5))
    await c._async_control(dt_util.now())
    st = hass.states.get("sensor.drift_status")
    assert st.state == "ac_unreachable", st.attributes["reason"]
    assert c.override_until is None
    assert _main_cmds(set_mode)[-1] == "cool"  # still trying every cycle
    # it finally lands: the alert clears
    hass.states.async_set("climate.ac", "cool", {"current_temperature": 26, "temperature": 23.5, "hvac_modes": ["off", "cool", "heat"]})
    freezer.tick(timedelta(seconds=60))
    await c._async_sample(dt_util.now())
    await c._async_control(dt_util.now())
    assert c.pending is None and c.fault is None
    assert hass.states.get("sensor.drift_status").state == "cooling"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_myair_outage_and_return_in_wrong_state_is_resent_not_an_override(hass, freezer):
    entry, set_mode, pn_create, pn_dismiss = await _enabled_hot(hass, freezer)
    c = entry.runtime_data
    hass.states.async_set("climate.ac", "cool", {"current_temperature": 26, "temperature": 23.5, "hvac_modes": ["off", "cool", "heat"]})
    freezer.tick(timedelta(seconds=60))
    await c._async_sample(dt_util.now())
    assert c.pending is None
    # MyAir drops off for 12 minutes
    hass.states.async_set("climate.ac", "unavailable", {})
    for _ in range(12):
        freezer.tick(timedelta(seconds=60))
        await c._async_sample(dt_util.now())
    assert c.ac_mode_actual == "cool"  # held, not recorded as a stop
    assert pn_create and "unavailable since" in pn_create[0].data["message"]
    # ...and comes back reporting "off"
    hass.states.async_set("climate.ac", "off", {"current_temperature": 26.2, "temperature": 23.5, "hvac_modes": ["off", "cool", "heat"]})
    freezer.tick(timedelta(seconds=60))
    await c._async_sample(dt_util.now())
    await c._async_control(dt_util.now())
    assert c.override_until is None
    assert _main_cmds(set_mode)[-1] == "cool"
    assert pn_dismiss
    await hass.config_entries.async_unload(entry.entry_id)


async def test_tier1_leaving_band_triggers_an_immediate_check(hass, freezer):
    freezer.move_to("2026-01-15 21:00:00+11:00")
    await _setup_states(hass, nursery=24.0, outdoor=24, forecast_temps=[24, 23, 22, 21, 20, 19, 18, 18])
    set_mode = async_mock_service(hass, "climate", "set_hvac_mode")
    async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "automation", "turn_off")
    async_mock_service(hass, "persistent_notification", "create")
    entry = await _config_flow(hass)
    async_mock_service(hass, "select", "select_option")
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.drift_control_enabled"}, blocking=True)
    await hass.async_block_till_done()
    assert not _main_cmds(set_mode)
    freezer.tick(timedelta(minutes=3))
    hass.states.async_set("sensor.nursery_temperature", "26.3", {"device_class": "temperature", "unit_of_measurement": "°C"})
    await hass.async_block_till_done()
    assert _main_cmds(set_mode) == ["cool"]  # hard limit, acted on without waiting for the 5-minute cycle
    await hass.config_entries.async_unload(entry.entry_id)




async def test_constant_zones_are_never_closed_when_running(hass, freezer):
    entry, set_mode, _, _ = await _enabled_hot(hass, freezer)
    closed = [c.data["entity_id"] for c in set_mode if c.data.get("hvac_mode") == "off" and c.data["entity_id"] != "climate.ac"]
    assert "climate.ac_office" in closed  # an ordinary tier 3 zone is closed
    assert "climate.ac_lounge" not in closed and "climate.ac_living" not in closed
    await hass.config_entries.async_unload(entry.entry_id)


async def test_outdoor_sensor_overrides_model_and_falls_back_when_stale(hass, freezer):
    freezer.move_to("2026-11-20 17:00:00+11:00")
    await _setup_states(hass, nursery=24.4, outdoor=24.3)
    hass.states.async_set("sensor.bom_station_temp", "19.0", {"device_class": "temperature", "unit_of_measurement": "°C"})
    async_mock_service(hass, "automation", "turn_off")
    entry = await _config_flow(hass)

    r = await hass.config_entries.options.async_init(entry.entry_id)
    r = await hass.config_entries.options.async_configure(r["flow_id"], {"next_step_id": "zones"})
    r = await hass.config_entries.options.async_configure(
        r["flow_id"],
        {
            "tier1_zone": "climate.ac_nursery",
            "tier1_sensor": "sensor.nursery_temperature",
            "outdoor_sensor": "sensor.bom_station_temp",
            "tier2_zones": ["climate.ac_master"],
            "tier3_zones": ["climate.ac_office", "climate.ac_lounge", "climate.ac_living"],
            "constant_zones": ["climate.ac_lounge", "climate.ac_living"],
        },
    )
    await hass.async_block_till_done()
    entry = hass.config_entries.async_get_entry(entry.entry_id)
    ctrl = entry.runtime_data
    now = dt_util.now()
    ctrl._read_weather()
    assert ctrl.outdoor == 19.0
    assert ctrl.outdoor_source == "sensor.bom_station_temp"

    # the 5.3°C model error is carried into the next hours and gone by 3 h
    raw = {p.when: p.temp for p in ctrl.forecast}
    adj = {p.when: p.temp for p in ctrl.planning_forecast(now)}
    first, *_ = sorted(raw)
    assert adj[first] < raw[first] - 2
    late = [w for w in raw if (w - now).total_seconds() >= 3 * 3600]
    assert late and all(adj[w] == raw[w] for w in late)

    # observation goes quiet: fall back to the weather entity rather than trust a stale reading
    freezer.tick(timedelta(minutes=91))
    ctrl._read_weather()
    assert ctrl.outdoor == 24.3
    assert ctrl.outdoor_source == "weather.home"
    assert ctrl.planning_forecast(dt_util.now()) is ctrl.forecast

    # frozen upstream: the same value keeps being reported, so only its age since changing gives it away
    attrs = {"device_class": "temperature", "unit_of_measurement": "°C"}
    hass.states.async_set("sensor.bom_station_temp", "18.0", attrs)
    for _ in range(2):
        freezer.tick(timedelta(minutes=40))
        hass.states.async_set("sensor.bom_station_temp", "18.0", attrs)
    ctrl._read_weather()
    assert ctrl.outdoor_source == "sensor.bom_station_temp"  # 80 min unchanged is normal
    for _ in range(3):
        freezer.tick(timedelta(minutes=40))
        hass.states.async_set("sensor.bom_station_temp", "18.0", attrs)
    ctrl._read_weather()
    assert ctrl.outdoor == 24.3
    assert ctrl.outdoor_source == "weather.home"

    # a new value is trusted again straight away
    hass.states.async_set("sensor.bom_station_temp", "18.1", attrs)
    ctrl._read_weather()
    assert ctrl.outdoor_source == "sensor.bom_station_temp"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_manual_pause_and_last_stop_survive_a_reload(hass, freezer):
    """2026-11-20: a restart and an options reload wiped the pause and Drift restarted the AC."""
    freezer.move_to("2026-11-20 17:10:00+11:00")
    await _setup_states(hass, nursery=26.4, outdoor=31, forecast_temps=[31, 30, 29, 28, 27, 26, 25, 24])
    set_mode = async_mock_service(hass, "climate", "set_hvac_mode")
    async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "automation", "turn_off")
    entry = await _config_flow(hass)
    async_mock_service(hass, "select", "select_option")
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.drift_control_enabled"}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.drift_status").state == "cooling"
    hass.states.async_set("climate.ac", "cool", {"current_temperature": 26.4, "temperature": 22, "hvac_modes": ["off", "cool"]})
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=2))
    async_fire_time_changed(hass)  # the per-minute check sees the command landed
    await hass.async_block_till_done()
    assert entry.runtime_data.pending is None

    # someone stops it at the panel
    freezer.tick(timedelta(minutes=6))
    hass.states.async_set("climate.ac", "off", {"current_temperature": 26.3, "temperature": 22, "hvac_modes": ["off", "cool"]})
    await hass.async_block_till_done()
    await entry.runtime_data._async_control(dt_util.now())
    await hass.async_block_till_done()
    assert hass.states.get("sensor.drift_status").state == "manual_override"
    until = entry.runtime_data.override_until

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    c = entry.runtime_data
    assert c.override_until == until
    assert c.last_stop is not None
    set_mode.clear()
    await c._async_control(dt_util.now() + timedelta(minutes=1))
    await hass.async_block_till_done()
    assert hass.states.get("sensor.drift_status").state == "manual_override"
    assert not [x for x in set_mode if x.data["entity_id"] == "climate.ac"]
    await hass.config_entries.async_unload(entry.entry_id)


# --- IDEAS 13: restart and handover safety ---------------------------------------------------

AC_COOL = {"current_temperature": 26, "temperature": 23.5, "hvac_modes": ["off", "cool", "heat"]}
AC_OFF = {"current_temperature": 26, "temperature": 23.5, "hvac_modes": ["off", "cool", "heat"]}


async def _restart(hass, entry, mutate=None, ac_state=None):
    """Stop Drift, optionally rewrite its saved state or the AC's state, and start it again."""
    from custom_components.drift.const import STORAGE_KEY, STORAGE_VERSION
    from homeassistant.helpers.storage import Store

    await hass.config_entries.async_unload(entry.entry_id)
    if mutate:
        store = Store(hass, STORAGE_VERSION, f"{STORAGE_KEY}.{entry.entry_id}")
        data = await store.async_load()
        mutate(data)
        await store.async_save(data)
    if ac_state:
        hass.states.async_set("climate.ac", *ac_state)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry.runtime_data


async def _land(hass, freezer, c, mode="cool"):
    """The AC reports the mode Drift sent, and the per-minute check sees it land."""
    hass.states.async_set("climate.ac", mode, AC_COOL)
    freezer.tick(timedelta(seconds=60))
    await c._async_sample(dt_util.now())
    assert c.pending is None


async def test_inherited_run_is_not_held_after_restart(hass, freezer):
    freezer.move_to("2026-11-20 19:00:00+11:00")
    await _setup_states(hass, nursery=22.0, outdoor=19.0, forecast_temps=[19, 18, 18, 17, 17, 16, 16, 16])
    for n in ("master", "office", "lounge", "living"):
        _zone(hass, n, 22.0)
    set_mode = async_mock_service(hass, "climate", "set_hvac_mode")
    async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "automation", "turn_off")
    entry = await _config_flow(hass)
    async_mock_service(hass, "select", "select_option")
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.drift_control_enabled"}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.drift_status").state == "idle"

    # Someone (or an older Drift) left the AC running; the saved state predates run_is_ours/expected_mode.
    def older_version(data):
        data.pop("run_is_ours", None)
        data.pop("expected_mode", None)

    set_mode.clear()
    hass.states.async_set("climate.ac", "cool", AC_COOL)
    c = await _restart(hass, entry, older_version)
    assert c.run_is_ours is False
    await c._async_control(dt_util.now())
    await hass.async_block_till_done()
    assert "off" in _main_cmds(set_mode)
    assert hass.states.get("sensor.drift_status").state == "idle", c.reason
    await hass.config_entries.async_unload(entry.entry_id)


async def test_drift_run_is_held_across_restart(hass, freezer):
    entry, set_mode, _, _ = await _enabled_hot(hass, freezer)
    c = entry.runtime_data
    await _land(hass, freezer, c)
    assert c.run_is_ours is True
    freezer.tick(timedelta(minutes=4))  # five minutes into the run

    c = await _restart(hass, entry)
    assert c.run_is_ours is True
    set_mode.clear()
    await c._async_control(dt_util.now())
    await hass.async_block_till_done()
    st = hass.states.get("sensor.drift_status")
    assert st.state == "cooling" and "minimum run" in st.attributes["reason"], st.attributes["reason"]
    assert "off" not in _main_cmds(set_mode)
    await hass.config_entries.async_unload(entry.entry_id)


async def test_manual_change_right_after_restart_is_respected(hass, freezer):
    entry, set_mode, _, _ = await _enabled_hot(hass, freezer)
    c = entry.runtime_data
    await _land(hass, freezer, c)

    # restart with the AC entity not loaded yet, then it appears as it was left
    c = await _restart(hass, entry, ac_state=("unavailable", {}))
    assert c.ac_unavailable_since is None and c._awaiting_first_state
    hass.states.async_set("climate.ac", "cool", AC_COOL)
    freezer.tick(timedelta(seconds=30))
    await c._async_sample(dt_util.now())
    assert not c._awaiting_first_state and c.ac_back_at is None  # no "recently back" grace
    assert c.expected_mode == "cool"

    # two minutes later a person turns it off
    freezer.tick(timedelta(minutes=2))
    hass.states.async_set("climate.ac", "off", AC_OFF)
    set_mode.clear()
    await c._async_control(dt_util.now())
    await hass.async_block_till_done()
    assert hass.states.get("sensor.drift_status").state == "manual_override"
    assert "cool" not in _main_cmds(set_mode)
    await hass.config_entries.async_unload(entry.entry_id)


async def test_first_state_after_restart_that_differs_is_the_baseline(hass, freezer):
    """If the AC isn't as we left it when it first reports, that is the starting point, not an override."""
    entry, set_mode, _, _ = await _enabled_hot(hass, freezer)
    c = entry.runtime_data
    await _land(hass, freezer, c)
    c = await _restart(hass, entry, ac_state=("unavailable", {}))
    hass.states.async_set("climate.ac", "off", AC_OFF)
    await c._async_sample(dt_util.now())
    assert c.expected_mode == "off" and c.ac_back_at is None
    await hass.config_entries.async_unload(entry.entry_id)


async def test_real_outage_still_gets_grace(hass, freezer):
    entry, set_mode, _, _ = await _enabled_hot(hass, freezer)
    c = entry.runtime_data
    await _land(hass, freezer, c)
    hass.states.async_set("climate.ac", "unavailable", {})
    for _ in range(3):
        freezer.tick(timedelta(seconds=60))
        await c._async_sample(dt_util.now())
    assert c.ac_unavailable_since is not None
    hass.states.async_set("climate.ac", "off", AC_OFF)
    freezer.tick(timedelta(seconds=60))
    await c._async_sample(dt_util.now())
    assert c.ac_back_at is not None
    await c._async_control(dt_util.now())
    assert c.override_until is None
    assert _main_cmds(set_mode)[-1] == "cool"  # resent, not respected as a manual stop
    await hass.config_entries.async_unload(entry.entry_id)


async def test_change_after_command_landed_is_manual(hass, freezer):
    entry, set_mode, _, _ = await _enabled_hot(hass, freezer)
    c = entry.runtime_data
    await _land(hass, freezer, c)
    assert c._landed_at is not None
    freezer.tick(timedelta(seconds=60))  # still inside the 3-minute echo allowance
    hass.states.async_set("climate.ac", "off", AC_OFF)
    set_mode.clear()
    await c._async_control(dt_util.now())
    await hass.async_block_till_done()
    assert hass.states.get("sensor.drift_status").state == "manual_override"
    assert c.override_until is not None
    assert "cool" not in _main_cmds(set_mode)
    await hass.config_entries.async_unload(entry.entry_id)


async def test_slow_echo_is_not_an_override(hass, freezer):
    entry, set_mode, _, _ = await _enabled_hot(hass, freezer)
    c = entry.runtime_data
    for _ in range(2):  # the AC still says "off" 90+ seconds after the command
        freezer.tick(timedelta(seconds=50))
        await c._async_sample(dt_util.now())
    assert c.pending is not None and c._landed_at is None
    await c._async_control(dt_util.now())
    assert c.override_until is None
    hass.states.async_set("climate.ac", "cool", AC_COOL)  # the echo finally arrives
    freezer.tick(timedelta(seconds=30))
    await c._async_sample(dt_util.now())
    await c._async_control(dt_util.now())
    assert c.override_until is None
    assert hass.states.get("sensor.drift_status").state == "cooling"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_ac_since_and_last_stop_are_local_time(hass, freezer):
    """main.last_changed is UTC; reasons like 'minimum run until 18:14' must read in local time."""
    freezer.move_to("2026-11-20 19:00:00+11:00")  # 08:00 UTC
    await _setup_states(hass, nursery=26.4, outdoor=31, forecast_temps=[31, 30, 29, 28, 27, 26, 25, 24])
    hass.states.async_set("climate.ac", "cool", AC_COOL)
    async_mock_service(hass, "climate", "set_hvac_mode")
    async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "automation", "turn_off")
    entry = await _config_flow(hass)
    c = entry.runtime_data
    assert c.ac_since.utcoffset() == timedelta(hours=11) and c.ac_since.hour == 19

    def saved_in_utc(data):
        data["last_stop"] = "2026-11-20T07:00:00+00:00"
        data["override_until"] = "2026-11-20T09:00:00+00:00"

    c = await _restart(hass, entry, saved_in_utc)
    assert c.last_stop.utcoffset() == timedelta(hours=11) and c.last_stop.hour == 18
    assert c.override_until.utcoffset() == timedelta(hours=11) and c.override_until.hour == 20
    await hass.config_entries.async_unload(entry.entry_id)


async def _enable_with_models(hass, freezer, forecast_temps, outdoor, trained=True):
    """Hot-room set-up (hard limit, so Drift cools at once), with a chosen forecast and trained models."""
    freezer.move_to("2026-01-15 21:00:00+11:00")
    await _setup_states(hass, nursery=26.4, outdoor=outdoor, forecast_temps=forecast_temps)
    for n, t in [("nursery", 26.4), ("master", 24.4), ("office", 24.4), ("lounge", 23.6), ("living", 23.7)]:
        _zone(hass, n, t, setpoint=30)  # nothing already matches what Drift will send
    set_mode = async_mock_service(hass, "climate", "set_hvac_mode")
    set_temp = async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "automation", "turn_off")
    entry = await _config_flow(hass)
    async_mock_service(hass, "select", "select_option")
    c = entry.runtime_data
    if trained:
        for m in c.models.values():
            m.n_passive = 100
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.drift_control_enabled"}, blocking=True)
    await hass.async_block_till_done()
    return entry, c, set_mode, set_temp


def _setpoints(set_temp, entity):
    return [x.data["temperature"] for x in set_temp if x.data["entity_id"] == entity]


async def test_whole_degree_setpoint_is_not_resent_each_cycle(hass, freezer):
    entry, c, set_mode, set_temp = await _enable_with_models(hass, freezer, [31, 30, 29, 28, 27, 26, 25, 24], 31, trained=False)
    assert _setpoints(set_temp, "climate.ac_nursery") == [23.0]  # 23.5 target, sent as a whole degree
    assert all(float(v).is_integer() for x in set_temp for v in [x.data["temperature"]])
    # the AC applies exactly what it was sent
    for x in set_temp:
        st = hass.states.get(x.data["entity_id"])
        hass.states.async_set(x.data["entity_id"], st.state, {**st.attributes, "temperature": x.data["temperature"]})
    hass.states.async_set("climate.ac", "cool", {**hass.states.get("climate.ac").attributes, "temperature": 23.0})
    sent = len(set_temp)
    for _ in range(3):
        freezer.tick(timedelta(minutes=5))
        await c._async_sample(dt_util.now())
        await c._async_control(dt_util.now())
    assert len(set_temp) == sent, [(x.data["entity_id"], x.data["temperature"]) for x in set_temp[sent:]]
    await hass.config_entries.async_unload(entry.entry_id)


async def test_cold_night_cool_run_uses_the_shallow_setpoint_and_stops_there(hass, freezer):
    entry, c, set_mode, set_temp = await _enable_with_models(hass, freezer, [10, 9, 9, 8, 8, 8, 8, 8, 8, 8, 8, 8, 8, 8], 10)
    # fixed depth would be 25 - 1.5 = 23.5 -> 23; the cold night lets it stop at 24.5 -> 24
    assert _setpoints(set_temp, "climate.ac_nursery") == [24.0]
    assert _setpoints(set_temp, "climate.ac") == [24.0]
    assert c.decision.zone_commands["climate.ac_nursery"].target == 24.5

    # the AC reports it, runs the minimum, and the room reaches the shallow target
    hass.states.async_set("climate.ac", "cool", {"current_temperature": 26, "temperature": 24, "hvac_modes": ["off", "cool", "heat"]})
    freezer.tick(timedelta(seconds=60))
    await c._async_sample(dt_util.now())
    assert c.pending is None
    freezer.tick(timedelta(minutes=31))
    for n in ("nursery", "master", "office", "lounge", "living"):
        st = hass.states.get(f"climate.ac_{n}")
        hass.states.async_set(f"climate.ac_{n}", st.state, {**st.attributes, "current_temperature": 24.4})
    hass.states.async_set("sensor.nursery_temperature", "24.4", {"device_class": "temperature", "unit_of_measurement": "°C"})
    await c._async_sample(dt_util.now())
    await c._async_control(dt_util.now())
    st = hass.states.get("sensor.drift_status")
    assert "reached target" in st.attributes["reason"], st.attributes["reason"]
    await hass.config_entries.async_unload(entry.entry_id)


async def test_own_run_is_restored_when_the_ac_loads_after_a_restart(hass, freezer):
    entry, set_mode, _, _ = await _enabled_hot(hass, freezer)
    c = entry.runtime_data
    await _land(hass, freezer, c)
    started = c.ac_since
    starts = c.totals.starts
    freezer.tick(timedelta(minutes=4))

    # Home Assistant restarts and the AC entity isn't there yet when Drift starts
    c = await _restart(hass, entry, ac_state=("unavailable", {}))
    assert c._awaiting_first_state
    freezer.tick(timedelta(minutes=1))
    hass.states.async_set("climate.ac", "cool", AC_COOL)  # it loads, still running
    await c._async_sample(dt_util.now())
    assert c.run_is_ours is True
    assert c.ac_since == started  # the run's true start, not "now"
    assert c.totals.starts == starts  # the same run, not a new start
    set_mode.clear()
    await c._async_control(dt_util.now())
    await hass.async_block_till_done()
    st = hass.states.get("sensor.drift_status")
    assert st.state == "cooling" and "minimum run" in st.attributes["reason"], st.attributes["reason"]
    assert "off" not in _main_cmds(set_mode)
    await hass.config_entries.async_unload(entry.entry_id)


async def test_nothing_is_sent_while_the_ac_has_not_reported_since_a_restart(hass, freezer):
    entry, set_mode, _, _ = await _enabled_hot(hass, freezer)
    # (Drift's cool hadn't landed before the restart: forget it, so this isn't read as a person's change)
    c = await _restart(hass, entry, mutate=lambda d: d.update(expected_mode="off"), ac_state=("unavailable", {}))
    set_mode = async_mock_service(hass, "climate", "set_hvac_mode")
    set_temp = async_mock_service(hass, "climate", "set_temperature")
    await c._async_control(dt_util.now())
    await hass.async_block_till_done()
    assert not set_mode and not set_temp  # the planner wants to cool, but the AC's state is unknown
    assert hass.states.get("sensor.drift_status").state == "waiting_for_ac"
    # once it reports, control resumes
    hass.states.async_set("climate.ac", "off", AC_OFF)
    await c._async_sample(dt_util.now())
    await c._async_control(dt_util.now())
    await hass.async_block_till_done()
    assert "cool" in _main_cmds(set_mode)
    await hass.config_entries.async_unload(entry.entry_id)


# --------------------------------------------------------------------------- door sensor (IDEAS 12)
async def _door_setup(hass, freezer, door_state="off", changed_ago_min=60, at="21:00"):
    freezer.move_to(f"2026-01-15 {at}:00+11:00")
    await _setup_states(hass, nursery=24.5, outdoor=18.0)
    freezer.tick(-timedelta(minutes=changed_ago_min))
    hass.states.async_set("binary_sensor.nursery_door", door_state, {"device_class": "opening"})
    freezer.tick(timedelta(minutes=changed_ago_min))
    async_mock_service(hass, "automation", "turn_off")
    entry = await _config_flow(hass, tier1_door_sensor="binary_sensor.nursery_door")
    return entry, entry.runtime_data


async def test_door_state_selects_the_model_that_learns(hass, freezer):
    entry, c = await _door_setup(hass, freezer, door_state="off", at="13:00")  # shut for an hour, by day
    z = next(z for z in c.zones if z.tier == 1)
    dm = c.door_models[z.climate_id]
    assert c.door_closed(z) is True
    await c._async_control(dt_util.now())
    await hass.async_block_till_done()
    assert hass.states.get("sensor.drift_status").attributes["zones"][z.name]["door"] == "closed"
    assert hass.states.get("sensor.drift_thermal_model_samples").attributes[f"{z.name} door"]["closed"]["samples"] == 0
    c._learn(dt_util.now())  # first call only records the previous reading
    freezer.tick(timedelta(minutes=5))
    hass.states.async_set("sensor.nursery_temperature", "24.4", {"device_class": "temperature", "unit_of_measurement": "°C"})
    c.last_stop = None
    c._learn(dt_util.now())
    assert dm.closed.n_passive == 1 and dm.open.n_passive == 0
    assert c.models[z.climate_id].n_passive == 1  # the blended model learns from everything

    # the door is opened: samples stop reaching the shut-door model, then reach the open one once settled
    hass.states.async_set("binary_sensor.nursery_door", "on", {"device_class": "opening"})
    for temp in ("24.3", "24.2"):
        freezer.tick(timedelta(minutes=5))
        hass.states.async_set("sensor.nursery_temperature", temp, {"device_class": "temperature", "unit_of_measurement": "°C"})
        c._learn(dt_util.now())
    assert dm.closed.n_passive == 1 and dm.open.n_passive == 0  # still settling: no door model learns
    assert c.models[z.climate_id].n_passive == 3
    for temp in ("24.1", "24.0", "23.9"):
        freezer.tick(timedelta(minutes=5))
        hass.states.async_set("sensor.nursery_temperature", temp, {"device_class": "temperature", "unit_of_measurement": "°C"})
        c._learn(dt_util.now())
    assert dm.open.n_passive >= 1 and dm.closed.n_passive == 1
    await hass.config_entries.async_unload(entry.entry_id)


async def test_unreadable_door_teaches_only_the_blended_model(hass, freezer):
    entry, c = await _door_setup(hass, freezer, door_state="unavailable")
    z = next(z for z in c.zones if z.tier == 1)
    assert c.door_closed(z) is None
    c._learn(dt_util.now())
    freezer.tick(timedelta(minutes=5))
    hass.states.async_set("sensor.nursery_temperature", "24.4", {"device_class": "temperature", "unit_of_measurement": "°C"})
    c._learn(dt_util.now())
    dm = c.door_models[z.climate_id]
    assert dm.open.n_passive == dm.closed.n_passive == 0
    assert c.models[z.climate_id].n_passive == 1
    zi = c.zone_input(z)
    assert zi.door is dm and zi.door_closed is None  # the planner falls back to the blended model
    await hass.config_entries.async_unload(entry.entry_id)


async def test_door_models_are_saved_and_restored(hass, freezer):
    entry, c = await _door_setup(hass, freezer)
    z = next(z for z in c.zones if z.tier == 1)
    c.door_models[z.climate_id].closed.n_passive = 42
    c.door_models[z.climate_id].closed.a = 0.031
    await c._async_save()
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    c2 = entry.runtime_data
    z2 = next(z for z in c2.zones if z.tier == 1)
    assert c2.door_models[z2.climate_id].closed.n_passive == 42
    assert c2.door_models[z2.climate_id].closed.a == 0.031
    await hass.config_entries.async_unload(entry.entry_id)


async def test_no_door_sensor_changes_nothing(hass, freezer):
    freezer.move_to("2026-01-15 21:00:00+11:00")
    await _setup_states(hass)
    async_mock_service(hass, "automation", "turn_off")
    entry = await _config_flow(hass)
    c = entry.runtime_data
    assert c.door_models == {}
    z = next(z for z in c.zones if z.tier == 1)
    assert c.zone_input(z).door is None
    attrs = hass.states.get("sensor.drift_status").attributes
    assert "door" not in attrs["zones"][z.name]
    await hass.config_entries.async_unload(entry.entry_id)


async def test_a_door_ajar_at_night_counts_as_shut(hass, freezer):
    entry, c = await _door_setup(hass, freezer, door_state="on", at="21:00")  # reads open, for an hour
    z = next(z for z in c.zones if z.tier == 1)
    assert c.door_closed(z) is False
    c._learn(dt_util.now())
    freezer.tick(timedelta(minutes=5))
    hass.states.async_set("sensor.nursery_temperature", "24.4", {"device_class": "temperature", "unit_of_measurement": "°C"})
    c._learn(dt_util.now())
    dm = c.door_models[z.climate_id]
    assert dm.closed.n_passive == 1 and dm.open.n_passive == 0
    await hass.config_entries.async_unload(entry.entry_id)


async def _nudge_ready(hass, freezer, at="13:00", door="on"):
    entry, c = await _door_setup(hass, freezer, door_state=door, at=at)
    persist = async_mock_service(hass, "persistent_notification", "create")
    phone = async_mock_service(hass, "notify", "phone")
    c.cfg["notify_service"] = "notify.phone"
    c.enabled, c.run_is_ours = True, True
    c.ac_mode_actual, c.ac_since = "cool", dt_util.now() - timedelta(minutes=10)
    return entry, c, persist, phone


async def test_open_door_during_a_run_nudges_the_phone_once(hass, freezer):
    entry, c, persist, phone = await _nudge_ready(hass, freezer)
    await c._maybe_door_nudge(dt_util.now())
    assert len(phone) == 1 and "door is open" in phone[0].data["message"] and len(persist) == 1
    await c._maybe_door_nudge(dt_util.now())
    assert len(phone) == 1  # once per run
    c.ac_mode_actual = "off"  # the run ends: the next one may nudge again
    await c._maybe_door_nudge(dt_util.now())
    c.ac_mode_actual, c.ac_since = "cool", dt_util.now() - timedelta(minutes=5)
    await c._maybe_door_nudge(dt_util.now())
    assert len(phone) == 2
    await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    "kwargs, tweak",
    [
        ({"door": "off"}, None),  # door shut
        ({"at": "21:00"}, None),  # night: ajar counts as shut
        ({}, lambda c: setattr(c, "enabled", False)),  # shadow mode
        ({}, lambda c: setattr(c, "run_is_ours", False)),  # not Drift's run
        ({}, lambda c: setattr(c, "ac_since", dt_util.now() - timedelta(minutes=1))),  # run only just began
    ],
)
async def test_door_nudge_stays_quiet_when_it_should(hass, freezer, kwargs, tweak):
    entry, c, persist, phone = await _nudge_ready(hass, freezer, **kwargs)
    if tweak:
        tweak(c)
    await c._maybe_door_nudge(dt_util.now())
    assert not phone and not persist
    await hass.config_entries.async_unload(entry.entry_id)


# ------------------------------------------------------------------ sleep-safe watchdog
async def _watch_setup(hass, freezer, at="2026-01-15 23:00:00+11:00", nursery=27.5):
    freezer.move_to(at)
    await _setup_states(hass, nursery=nursery, outdoor=24, forecast_temps=[24] * 8)
    async_mock_service(hass, "climate", "set_hvac_mode")
    async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "automation", "turn_off")
    async_mock_service(hass, "select", "select_option")
    create = async_mock_service(hass, "persistent_notification", "create")
    dismiss = async_mock_service(hass, "persistent_notification", "dismiss")
    entry = await _config_flow(hass)
    return entry, entry.runtime_data, create, dismiss


async def _minutes(hass, freezer, c, n):
    for _ in range(n):
        freezer.tick(timedelta(seconds=60))
        await c._async_sample(dt_util.now())


async def test_watchdog_alerts_when_the_room_stays_out_of_band_even_with_control_off(hass, freezer):
    entry, c, create, dismiss = await _watch_setup(hass, freezer)
    assert not c.enabled  # shadow mode: nothing else is watching
    await _minutes(hass, freezer, c, 10)
    assert not [x for x in create if x.data["notification_id"].startswith("drift_tier1_out")]
    await _minutes(hass, freezer, c, 8)
    sev = [x for x in create if x.data["notification_id"] == "drift_tier1_out_of_band_severe"]
    assert len(sev) == 1
    msg = sev[0].data["message"]
    assert "27.5°C" in msg and "above" in msg and "Drift control is off" in msg
    await _minutes(hass, freezer, c, 20)  # still out: said once, not every minute
    assert len([x for x in create if x.data["notification_id"] == "drift_tier1_out_of_band_severe"]) == 1
    await hass.config_entries.async_unload(entry.entry_id)


async def test_watchdog_still_alerts_when_another_sample_step_raises(hass, freezer, caplog):
    entry, c, create, dismiss = await _watch_setup(hass, freezer)

    async def boom(now):
        raise RuntimeError("a bug elsewhere")

    # every step that runs before the watchdog fails: it must still raise its alert
    c._maybe_notify = boom
    c._check_ac_health = boom
    c._maybe_door_nudge = boom
    c._async_record = boom
    await _minutes(hass, freezer, c, 18)
    assert len([x for x in create if x.data["notification_id"] == "drift_tier1_out_of_band_severe"]) == 1
    assert "Drift sample step failed" in caplog.text
    await hass.config_entries.async_unload(entry.entry_id)


async def test_watchdog_clears_after_ten_minutes_back_in_band(hass, freezer):
    entry, c, create, dismiss = await _watch_setup(hass, freezer)
    await _minutes(hass, freezer, c, 18)
    assert "tier1_out_of_band_severe" in c._alerts
    hass.states.async_set("sensor.nursery_temperature", "23.0", {"device_class": "temperature", "unit_of_measurement": "°C"})
    await _minutes(hass, freezer, c, 6)
    assert "tier1_out_of_band_severe" in c._alerts  # not yet
    await _minutes(hass, freezer, c, 8)
    assert "tier1_out_of_band_severe" not in c._alerts
    assert any(x.data["notification_id"] == "drift_tier1_out_of_band_severe" for x in dismiss)
    await hass.config_entries.async_unload(entry.entry_id)


async def test_watchdog_is_overnight_only(hass, freezer):
    entry, c, create, _ = await _watch_setup(hass, freezer, at="2026-01-15 13:00:00+11:00")
    await _minutes(hass, freezer, c, 30)
    assert not [x for x in create if x.data["notification_id"].startswith("drift_tier1")]
    await hass.config_entries.async_unload(entry.entry_id)


async def test_watchdog_says_what_drift_is_doing(hass, freezer):
    entry, c, create, _ = await _watch_setup(hass, freezer)
    c.enabled = True
    c.fault = None
    hass.states.async_set("climate.ac", "cool", {"current_temperature": 27, "temperature": 23, "hvac_modes": ["off", "cool", "heat"]})
    c.ac_mode_actual, c.ac_since = "cool", dt_util.now() - timedelta(minutes=30)
    assert "cooling since" in c._t1_doing(dt_util.now())
    c.override_until = dt_util.now() + timedelta(minutes=40)
    assert "paused after a manual AC change" in c._t1_doing(dt_util.now())
    c.fault = "The AC (MyAir) has been unavailable"
    assert c._t1_doing(dt_util.now()) == "Drift can't reach the AC"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_tier1_sensor_unavailable_is_reported_and_the_ac_thermometer_used(hass, freezer):
    entry, c, create, dismiss = await _watch_setup(hass, freezer, nursery=24.5)
    t1 = next(z for z in c.zones if z.tier == 1)
    hass.states.async_set("sensor.nursery_temperature", "unavailable", {})
    await _minutes(hass, freezer, c, 10)
    assert "tier1_sensor_down" not in c._alerts
    await _minutes(hass, freezer, c, 12)
    assert "tier1_sensor_down" in c._alerts
    assert c.zone_temp(t1) == 24.5  # the AC's own reading, via climate.ac_nursery
    hass.states.async_set("sensor.nursery_temperature", "24.4", {"device_class": "temperature", "unit_of_measurement": "°C"})
    await _minutes(hass, freezer, c, 1)
    assert "tier1_sensor_down" not in c._alerts
    await hass.config_entries.async_unload(entry.entry_id)


async def test_a_steady_sensor_that_reports_rarely_is_not_called_unavailable(hass, freezer):
    """The real sensor reports on change only, with hour-long gaps when steady: silence is not a fault."""
    entry, c, create, _ = await _watch_setup(hass, freezer, nursery=24.5)
    await _minutes(hass, freezer, c, 90)
    assert not [x for x in create if x.data["notification_id"].startswith("drift_tier1")]
    await hass.config_entries.async_unload(entry.entry_id)


async def test_solar_dip_is_timed_from_when_the_surplus_first_fell_low(hass, freezer):
    """The planner only ends a pre-cool once the dip has lasted, so the controller must time it."""
    entry, c, _, _ = await _watch_setup(hass, freezer, at="2026-01-15 14:00:00+11:00", nursery=24.5)
    await _minutes(hass, freezer, c, 3)
    low_since = c._solar_low_since
    assert low_since is not None  # export is -500 W: well under the stop level
    await _minutes(hass, freezer, c, 3)
    assert c._solar_low_since == low_since  # still the same dip, not restarted
    hass.states.async_set("sensor.grid_power", "4000", {"unit_of_measurement": "W"})  # a good surplus returns
    await _minutes(hass, freezer, c, 1)
    assert c._solar_low_since is None
    hass.states.async_set("sensor.grid_power", "-500", {"unit_of_measurement": "W"})
    await _minutes(hass, freezer, c, 2)
    assert c._solar_low_since is not None and c._solar_low_since > low_since  # a new dip, timed afresh
    await hass.config_entries.async_unload(entry.entry_id)


# ------------------------------------------------------------------ tier 2 run cap
def _master_open(hass, on=True):
    hass.states.async_set("climate.ac_master", "cool" if on else "off", {"temperature": 24, "hvac_modes": ["off", "cool"]})


async def test_tier2_zone_is_capped_after_the_cap_and_released_after_the_cool_down(hass, freezer):
    entry, c, _, _ = await _watch_setup(hass, freezer, at="2026-01-15 22:00:00+11:00", nursery=24.5)
    zid = "climate.ac_master"
    _master_open(hass)
    c.ac_mode_actual = "cool"
    now = dt_util.now()
    assert c._update_caps(now) == frozenset()
    assert c._update_caps(now + timedelta(minutes=44)) == frozenset()
    assert c._update_caps(now + timedelta(minutes=45)) == frozenset({zid})  # 45-minute default
    z = next(z for z in c.zones if z.climate_id == zid)
    assert c.zone_capped_until(z) == (now + timedelta(minutes=105)).strftime("%H:%M")
    assert c._update_caps(now + timedelta(minutes=100)) == frozenset({zid})
    assert c._update_caps(now + timedelta(minutes=106)) == frozenset()  # cool-down over
    await hass.config_entries.async_unload(entry.entry_id)


async def test_the_cap_clock_stops_when_the_ac_or_the_zone_is_off(hass, freezer):
    entry, c, _, _ = await _watch_setup(hass, freezer, at="2026-01-15 22:00:00+11:00", nursery=24.5)
    now = dt_util.now()
    _master_open(hass)
    c.ac_mode_actual = "cool"
    c._update_caps(now)
    c.ac_mode_actual = "off"  # the run ended: the clock resets
    assert c._update_caps(now + timedelta(minutes=30)) == frozenset()
    c.ac_mode_actual = "cool"
    assert c._update_caps(now + timedelta(minutes=50)) == frozenset()  # a fresh clock, not 50 minutes
    _master_open(hass, on=False)
    assert c._update_caps(now + timedelta(minutes=120)) == frozenset()
    await hass.config_entries.async_unload(entry.entry_id)


async def test_a_zero_cap_switches_the_cap_off(hass, freezer):
    entry, c, _, _ = await _watch_setup(hass, freezer, at="2026-01-15 22:00:00+11:00", nursery=24.5)
    c.cfg["tier2_cap_minutes"] = 0
    _master_open(hass)
    c.ac_mode_actual = "cool"
    now = dt_util.now()
    c._update_caps(now)
    assert c._update_caps(now + timedelta(minutes=300)) == frozenset()
    await hass.config_entries.async_unload(entry.entry_id)


async def test_cap_clocks_and_the_precool_flag_survive_a_reload(hass, freezer):
    entry, c, _, _ = await _watch_setup(hass, freezer, at="2026-01-15 22:00:00+11:00", nursery=24.5)
    zid = "climate.ac_master"
    now = dt_util.now()
    hass.states.async_set("climate.ac", "cool", {"current_temperature": 24, "temperature": 23, "hvac_modes": ["off", "cool", "heat"]})
    c.ac_mode_actual, c.run_is_ours, c.running_precool = "cool", True, True
    c._zone_open_since[zid] = now - timedelta(minutes=20)
    c._zone_capped_until[zid] = now + timedelta(minutes=40)
    c._zone_open_since["climate.gone"] = now  # a zone no longer configured is dropped on load
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    c2 = entry.runtime_data
    assert c2 is not c
    assert c2._zone_open_since == {zid: now - timedelta(minutes=20)}
    assert c2._zone_capped_until == {zid: now + timedelta(minutes=40)}
    assert c2.running_precool
    await hass.config_entries.async_unload(entry.entry_id)


# ------------------------------------------------------------------ forecast fallback
async def _fallback_setup(hass, freezer):
    from homeassistant.exceptions import HomeAssistantError

    entry, c, _, _ = await _watch_setup(hass, freezer, at="2026-01-15 22:00:00+11:00", nursery=24.5)
    state = {"primary_down": False, "backup_down": False}
    hour = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)

    async def get_forecasts(call) -> ServiceResponse:
        eid = call.data["entity_id"]
        if (eid == "weather.home" and state["primary_down"]) or (eid == "weather.backup" and state["backup_down"]):
            raise HomeAssistantError("entity unavailable")
        # the backup has no cloud cover, like a forecast that only gives temperatures
        row = lambda i, t: {"datetime": (hour + timedelta(hours=i + 1)).isoformat(), "temperature": t, **({"cloud_coverage": 70} if eid == "weather.home" else {})}  # noqa: E731
        base = 30 if eid == "weather.home" else 12
        return {eid: {"forecast": [row(i, base + i) for i in range(6)]}}

    hass.services.async_remove("weather", "get_forecasts")
    hass.services.async_register("weather", "get_forecasts", get_forecasts, supports_response=SupportsResponse.ONLY)
    c.cfg["weather_fallback"] = "weather.backup"
    return entry, c, state


async def _refresh(c):
    c._forecast_at = None
    await c._async_refresh_forecast(dt_util.now())


async def test_the_fallback_forecast_is_used_while_the_main_one_fails_and_borrows_its_cloud(hass, freezer, caplog):
    entry, c, state = await _fallback_setup(hass, freezer)
    await _refresh(c)
    assert c.forecast_source == "weather.home" and c.forecast[0].temp == 30 and c.forecast[0].cloud == 70
    state["primary_down"] = True
    await _refresh(c)
    assert c.forecast_source == "weather.backup" and c.forecast[0].temp == 12
    assert all(p.cloud == 70 for p in c.forecast)  # carried over from the last good forecast, same hours
    assert caplog.text.count("using the fallback") == 1
    await _refresh(c)
    assert caplog.text.count("using the fallback") == 1  # said once per switch, not every cycle
    state["primary_down"] = False
    await _refresh(c)
    assert c.forecast_source == "weather.home" and c.forecast[0].temp == 30
    await hass.config_entries.async_unload(entry.entry_id)


async def test_with_both_sources_down_the_old_forecast_is_kept_and_one_warning_logged(hass, freezer, caplog):
    entry, c, state = await _fallback_setup(hass, freezer)
    await _refresh(c)
    kept = list(c.forecast)
    state["primary_down"] = state["backup_down"] = True
    await _refresh(c)
    await _refresh(c)
    assert c.forecast == kept
    assert caplog.text.count("Forecast refresh failed") == 1
    await hass.config_entries.async_unload(entry.entry_id)


async def test_without_a_fallback_nothing_changes(hass, freezer):
    entry, c, state = await _fallback_setup(hass, freezer)
    c.cfg.pop("weather_fallback")
    await _refresh(c)
    state["primary_down"] = True
    await _refresh(c)
    assert c.forecast_source == "weather.home" and c.forecast[0].temp == 30  # kept, no switch
    await hass.config_entries.async_unload(entry.entry_id)


async def test_status_shows_fan_mode_open_zones_and_vents(hass: HomeAssistant, freezer):
    """IDEAS 26: record-only airflow context. A missing vent sensor reads as None, never an error."""
    freezer.move_to("2026-01-15 21:00:00+11:00")
    await _setup_states(hass)
    hass.states.async_set(
        "climate.ac", "off",
        {"friendly_name": "AC", "temperature": 22, "fan_mode": "high", "hvac_modes": ["off", "cool", "heat", "fan_only", "dry"]},
    )
    hass.states.async_set("sensor.ac_master_vent", "75")
    await _config_flow(hass)
    attrs = hass.states.get("sensor.drift_status").attributes
    assert attrs["fan_mode"] == "high"
    assert attrs["open_zones"] == 5  # every fixture zone is heat_cool
    assert attrs["active_rates"] == {}
    vents = attrs["vents"]
    assert vents["AC Master"] == 75.0 if "AC Master" in vents else list(vents.values()).count(75.0) == 1
    assert None in vents.values()


# ------------------------------------------------------------------ IDEAS 28: tier 3 run-to-target cap
def _office_open(hass, on=True):
    hass.states.async_set("climate.ac_office", "cool" if on else "off", {"current_temperature": 25.0, "temperature": 23})


async def test_tier3_cap_suspends_run_to_target_then_lets_it_back(hass, freezer):
    entry, c, _, _ = await _watch_setup(hass, freezer, at="2026-01-15 14:00:00+11:00", nursery=24.0)
    zid = "climate.ac_office"
    c.rule_band = lambda z, when: z.climate_id == zid  # as if a comfort rule holds the Office's band
    _office_open(hass)
    c.ac_mode_actual = "cool"
    now = dt_util.now()
    assert c._update_tier3_caps(now) == frozenset()
    assert c._update_tier3_caps(now + timedelta(minutes=44)) == frozenset()
    assert c._update_tier3_caps(now + timedelta(minutes=45)) == frozenset({zid})  # the 45-minute default
    assert c._update_tier3_caps(now + timedelta(minutes=70)) == frozenset({zid})  # still in the 30-minute cool-down
    assert c._update_tier3_caps(now + timedelta(minutes=76)) == frozenset()  # cool-down over
    await hass.config_entries.async_unload(entry.entry_id)


async def test_tier3_cap_clock_resets_with_the_run_and_a_zero_cap_or_option_off_disables_it(hass, freezer):
    entry, c, _, _ = await _watch_setup(hass, freezer, at="2026-01-15 14:00:00+11:00", nursery=24.0)
    zid = "climate.ac_office"
    c.rule_band = lambda z, when: z.climate_id == zid
    _office_open(hass)
    c.ac_mode_actual = "cool"
    now = dt_util.now()
    c._update_tier3_caps(now)
    c.ac_mode_actual = "off"  # the run ended
    assert c._update_tier3_caps(now + timedelta(minutes=30)) == frozenset() and zid not in c._t3_open_since
    c.ac_mode_actual = "cool"
    assert c._update_tier3_caps(now + timedelta(minutes=60)) == frozenset()  # a fresh clock, not 60 minutes
    c.rule_band = lambda z, when: False  # the room's rule is no longer active
    assert c._update_tier3_caps(now + timedelta(minutes=200)) == frozenset() and zid not in c._t3_open_since
    c.rule_band = lambda z, when: z.climate_id == zid
    c.cfg["tier3_cap_minutes"] = 0
    c._update_tier3_caps(now + timedelta(minutes=300))
    assert c._update_tier3_caps(now + timedelta(minutes=900)) == frozenset()
    c.cfg["tier3_cap_minutes"] = 45
    c.cfg["tier3_run_to_target"] = False
    c._update_tier3_caps(now + timedelta(minutes=1000))
    assert c._update_tier3_caps(now + timedelta(minutes=1100)) == frozenset()
    await hass.config_entries.async_unload(entry.entry_id)


async def test_tier3_cap_clocks_survive_a_reload_and_rule_band_follows_the_rules(hass, freezer):
    entry, c, _, _ = await _watch_setup(hass, freezer, at="2026-01-15 14:00:00+11:00", nursery=24.0)
    zid = "climate.ac_office"
    now = dt_util.now()
    nursery, office = (next(z for z in c.zones if z.climate_id == i) for i in ("climate.ac_nursery", zid))
    assert not c.rule_band(office, now)  # no comfort rule here: the guard band
    assert not c.rule_band(nursery, now)
    c._t3_open_since[zid] = now - timedelta(minutes=20)
    c._t3_suspended_until[zid] = now + timedelta(minutes=10)
    c._t3_open_since["climate.gone"] = now  # a zone no longer configured is dropped on load
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    c2 = entry.runtime_data
    assert c2 is not c
    assert c2._t3_open_since == {zid: now - timedelta(minutes=20)}
    assert c2._t3_suspended_until == {zid: now + timedelta(minutes=10)}
    await hass.config_entries.async_unload(entry.entry_id)


async def test_energy_sensor_never_publishes_a_zero_on_load(hass, freezer):
    """IDEAS 29: a 0 before the restored total reads as a meter reset in long-term statistics."""
    from custom_components.drift.const import STORAGE_KEY, STORAGE_VERSION
    from homeassistant.const import EVENT_STATE_CHANGED
    from homeassistant.helpers.storage import Store

    freezer.move_to("2026-11-20 17:10:00+11:00")
    await _setup_states(hass)
    async_mock_service(hass, "climate", "set_hvac_mode")
    async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "automation", "turn_off")
    entry = await _config_flow(hass)
    await hass.config_entries.async_unload(entry.entry_id)
    store = Store(hass, STORAGE_VERSION, f"{STORAGE_KEY}.{entry.entry_id}")
    data = await store.async_load()
    data["totals"] = {**(data.get("totals") or {}), "ac_kwh": 123.4}
    await store.async_save(data)

    seen = []
    hass.bus.async_listen(
        EVENT_STATE_CHANGED,
        lambda e: seen.append(e.data["new_state"].state) if e.data["entity_id"] == "sensor.drift_ac_energy" else None,
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert seen and float(seen[0]) == 123.4
    assert all(s not in ("0", "0.0") for s in seen)

    seen.clear()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert all(s not in ("0", "0.0") for s in seen)
    assert float(hass.states.get("sensor.drift_ac_energy").state) == 123.4
    await hass.config_entries.async_unload(entry.entry_id)
