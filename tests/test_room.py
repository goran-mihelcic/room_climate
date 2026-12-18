"""End-to-end tests of Room Climate against a real Home Assistant core."""

from __future__ import annotations

import logging
from datetime import timedelta
from types import SimpleNamespace

import pytest
from homeassistant import config_entries
from homeassistant.components.climate import ClimateEntity
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, State
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    mock_restore_cache_with_extra_data,
)

from custom_components.room_climate import command_queue, const
from custom_components.room_climate import controller as ctl_mod
from custom_components.room_climate.climate import RoomThermostat
from custom_components.room_climate.const import DOMAIN

TRV_LR = "climate.smart_radiator_thermostat_lr"
TRV_DIN = "climate.smart_radiator_thermostat_dining"
TRV_BED = "climate.smart_radiator_thermostat_bedroom"
THERMO = "climate.smart_thermostat_x"
AC = "climate.living_room_air"
BATH_TRV = "climate.bath3_radiator"
FLOOR = "climate.floor_heating_bth3"
ROOM_FLOOR = "climate.floor_heating_lr"

SEASON = "input_select.hvac_season"
AT_HOME = "input_boolean.at_home"
PREPARE = "input_boolean.prepare_house"
SCHEDULE = "schedule.living_room"
BATH_SCHEDULE = "schedule.living_room_bathroom"
TEMP = "sensor.living_temp"
HUMIDITY = "sensor.living_humidity"
OUTDOOR = "sensor.outdoor_temp"
REFERENCE = "sensor.reference_temp"
HEAT_PUMP = "input_boolean.heat_pump"
HOT_WATER = "water_heater.hot_water"

# Before 0.4: the season comes from an entity. Most behaviour tests still use it, because
# they set the season directly; the computed season has its own tests below.
HOUSE_OPTIONS = {
    "season_entity": SEASON,
    "notify_services": ["mobile_app_phone"],
}
# What the House setup form asks for now: the season is computed.
HOUSE_FORM = {
    "outdoor_entity": OUTDOOR,
    "reference_entity": REFERENCE,
    "heat_pump_entity": HEAT_PUMP,
    "notify_services": ["mobile_app_phone"],
}
ROOM_OPTIONS = {
    "heaters": [TRV_LR, TRV_DIN],
    "coolers": [AC],
    "floor_thermostat": THERMO,
    "schedule": SCHEDULE,
    "temperature_sensor": TEMP,
    "humidity_sensor": HUMIDITY,
    "manual_policy": "follow",
    "manual_heat_min": 16.0,
    "manual_heat_max": 24.0,
    "manual_cool_min": 22.0,
    "manual_cool_max": 28.0,
    "has_bathroom": True,
    "bath_heaters": [BATH_TRV],
    "bath_floor": FLOOR,
    "bath_schedule": BATH_SCHEDULE,
}
BATH_KEYS = ("bath_heaters", "bath_floor", "bath_schedule")


def _climate(hass, entity_id, mode, temp, modes=("off", "heat"), **extra):
    hass.states.async_set(
        entity_id,
        mode,
        {
            "hvac_modes": list(modes),
            "temperature": temp,
            "min_temp": 5,
            "max_temp": 30,
            "target_temp_step": 0.5,
            # below the room sensor, so radiators get no correction unless a test sets one
            "current_temperature": 15,
            **extra,
        },
    )


@pytest.fixture
async def house(hass: HomeAssistant, freezer, request, monkeypatch):
    """Fake devices that obey climate service calls, plus house entities."""
    await hass.config.async_set_time_zone("Europe/Zagreb")
    freezer.move_to("2026-11-03 10:00:00+01:00")
    ctl_mod.COMMAND_GRACE_SECONDS = 0
    if request.node.get_closest_marker("radiator_push") is None:
        # Radiators get the plain target (+ correction), as with multiplier 0, so tests of
        # schedules, manual changes etc. are not about the push; its own tests are marked.
        spec = const.HOUSE_NUMBERS["radiator_gain"]
        monkeypatch.setitem(const.HOUSE_NUMBERS, "radiator_gain", (*spec[:4], 0.0, spec[5]))

    for e in (THERMO, TRV_LR, TRV_DIN, TRV_BED, BATH_TRV, FLOOR, ROOM_FLOOR):
        _climate(hass, e, "off", 15)
    _climate(
        hass,
        AC,
        "off",
        24,
        modes=("off", "cool", "heat", "dry"),
        fan_modes=["auto", "low", "high"],
        fan_mode="low",
    )
    hass.states.async_set(SEASON, "Heating")
    hass.states.async_set(SCHEDULE, "on")
    hass.states.async_set(BATH_SCHEDULE, "off")
    hass.states.async_set(TEMP, "20.5", {"device_class": "temperature"})
    hass.states.async_set(HUMIDITY, "50", {"device_class": "humidity"})
    # computed season: 10 °C outside, 22 °C in the reference room -> heating when at home
    hass.states.async_set(OUTDOOR, "10", {"device_class": "temperature"})
    hass.states.async_set(REFERENCE, "22", {"device_class": "temperature"})
    hass.states.async_set(HEAT_PUMP, "off")
    hass.states.async_set(
        HOT_WATER, "off", {"temperature": 40, "operation_list": ["heat_pump", "off"]}
    )

    # stuck: hvac mode never changes; broken: the device's integration raises a bug;
    # linked: {a: b} copies a setpoint sent to a onto b, like heads of one Tado room
    # lagging: temperature and fan commands are accepted but not reported (slow cloud polling)
    fake = SimpleNamespace(calls=[], notes=[], stuck=set(), broken=set(), linked={}, lagging=set())

    # The rooms' thermostats load HA's climate integration, whose services would replace
    # the fakes below: set it up first, then send calls for our own thermostats to them.
    assert await async_setup_component(hass, "climate", {})

    async def _own(call) -> bool:
        entity = hass.data["climate"].get_entity(call.data["entity_id"])
        if entity is None or entity.platform.platform_name != DOMAIN:
            return False
        data = {k: v for k, v in call.data.items() if k != "entity_id"}
        if "hvac_mode" in data:
            await entity.async_set_hvac_mode(data["hvac_mode"])
        else:
            await entity.async_set_temperature(**data)
        return True

    async def set_hvac_mode(call):
        if await _own(call):
            return
        fake.calls.append(("set_hvac_mode", dict(call.data)))
        if call.data["entity_id"] in fake.stuck:
            return
        st = hass.states.get(call.data["entity_id"])
        hass.states.async_set(
            call.data["entity_id"], call.data["hvac_mode"], st.attributes, context=call.context
        )

    def _setter(service, attribute):
        async def handler(call):
            if await _own(call):
                return
            fake.calls.append((service, dict(call.data)))
            if call.data["entity_id"] in fake.broken:
                raise TypeError("'>=' not supported between instances of 'NoneType' and 'int'")
            if call.data["entity_id"] in fake.lagging:
                return
            st = hass.states.get(call.data["entity_id"])
            hass.states.async_set(
                call.data["entity_id"],
                st.state,
                {**st.attributes, attribute: call.data[attribute]},
                context=call.context,
            )
            if (partner := fake.linked.get(call.data["entity_id"])) and attribute == "temperature":
                # A Tado room has one mode and one setpoint: the device copies both, not
                # with our context.
                other = hass.states.get(partner)
                hass.states.async_set(
                    partner, st.state, {**other.attributes, attribute: call.data[attribute]}
                )

        return handler

    async def notify(call):
        fake.notes.append(dict(call.data))

    hass.services.async_register("climate", "set_hvac_mode", set_hvac_mode)
    hass.services.async_register(
        "climate", "set_temperature", _setter("set_temperature", "temperature")
    )
    hass.services.async_register("climate", "set_fan_mode", _setter("set_fan_mode", "fan_mode"))
    hass.services.async_register("notify", "mobile_app_phone", notify)

    async def heat_pump_on(call):
        fake.calls.append(("heat_pump.turn_on", {"entity_id": call.data["entity_id"]}))
        if call.data["entity_id"] not in fake.stuck:
            hass.states.async_set(call.data["entity_id"], "on")

    # a fake input_boolean: the real switch integration is loaded and would replace a fake
    hass.services.async_register("input_boolean", "turn_on", heat_pump_on)

    async def heat_pump_off(call):
        fake.calls.append(("heat_pump.turn_off", {"entity_id": call.data["entity_id"]}))
        if call.data["entity_id"] not in fake.stuck:
            hass.states.async_set(call.data["entity_id"], "off")

    hass.services.async_register("input_boolean", "turn_off", heat_pump_off)

    def _hot_water(service, change):
        async def handler(call):
            fake.calls.append((f"hot_water.{service}", dict(call.data)))
            st = hass.states.get(call.data["entity_id"])
            state, attrs = change(call, st)
            hass.states.async_set(call.data["entity_id"], state, {**st.attributes, **attrs})

        hass.services.async_register("water_heater", service, handler)

    _hot_water("turn_on", lambda call, st: ("heat_pump", {}))
    _hot_water("turn_off", lambda call, st: ("off", {}))
    _hot_water(
        "set_temperature", lambda call, st: (st.state, {"temperature": call.data["temperature"]})
    )
    return fake


async def _settle(hass, freezer, seconds=3):
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def _add(hass, title, entry_type, options) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, title=title, version=2, data={"type": entry_type}, options=options
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _setup(hass, freezer, with_house=True, **overrides) -> MockConfigEntry:
    if with_house:
        await _add(hass, "House", "house", HOUSE_OPTIONS)
    entry = await _add(hass, "Living Room", "room", {**ROOM_OPTIONS, **overrides})
    await _settle(hass, freezer)
    return entry


async def _set(hass, freezer, entity_id, state=None, **attrs):
    """Change a state as a person or another integration would (no context of ours)."""
    st = hass.states.get(entity_id)
    hass.states.async_set(
        entity_id, st.state if state is None else state, {**st.attributes, **attrs}
    )
    await _settle(hass, freezer)


async def _service(hass, freezer, domain, service, entity_id, **data):
    await hass.services.async_call(domain, service, {"entity_id": entity_id, **data}, blocking=True)
    await _settle(hass, freezer)


PRESENCE = "select.house_presence"


async def _presence(hass, freezer, option: str) -> None:
    """The House Presence select: away, arriving or home."""
    await _service(hass, freezer, "select", "select_option", PRESENCE, option=option)


def _restore_presence(hass, option: str) -> None:
    """Presence as it was before a restart (call before setting up the House)."""
    mock_restore_cache_with_extra_data(hass, [(State(PRESENCE, option), {})])


def _st(hass, entity_id):
    st = hass.states.get(entity_id)
    return st.state, st.attributes.get("temperature")


def _status(hass, entity_id="sensor.living_room_status"):
    return hass.states.get(entity_id).state


def _attr(hass, name):
    return hass.states.get("sensor.living_room_target_temperature").attributes[name]


# ---- setup dialogs ---------------------------------------------------------


async def test_config_flow_house_then_room_with_bathroom(hass: HomeAssistant, house) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["step_id"] == "house"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"name": "House", **HOUSE_FORM, "notify_services": ["notify.mobile_app_phone"]},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {"type": "house"}
    assert result["options"]["notify_services"] == ["mobile_app_phone"]

    # with a house in place, the next one is a room
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["step_id"] == "room"
    room = {k: v for k, v in ROOM_OPTIONS.items() if k not in BATH_KEYS}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"name": "Living Room", **room}
    )
    assert result["step_id"] == "bathroom"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {k: ROOM_OPTIONS[k] for k in BATH_KEYS}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Living Room"
    assert result["data"] == {"type": "room"}
    assert result["options"]["bath_schedule"] == BATH_SCHEDULE


async def test_config_flow_errors(hass: HomeAssistant, house) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"name": "House", **HOUSE_FORM, "notify_services": ["nope"]}
    )
    assert result["errors"] == {"notify_services": "unknown_notify"}

    MockConfigEntry(domain=DOMAIN, version=2, data={"type": "house"}).add_to_hass(hass)
    room = {k: v for k, v in ROOM_OPTIONS.items() if k not in BATH_KEYS}
    for change, error in (
        ({"coolers": [TRV_LR]}, {"coolers": "overlap"}),
        ({"floor_thermostat": TRV_DIN}, {"floor_thermostat": "thermostat_overlap"}),
        ({"room_floor": TRV_DIN}, {"room_floor": "floor_overlap"}),
        (
            {"room_floor": ROOM_FLOOR, "floor_thermostat": ROOM_FLOOR},
            {"floor_thermostat": "thermostat_overlap"},
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"name": "X", **room, **change}
        )
        assert result["errors"] == error


async def test_new_room_form_takes_settings_from_last_room(hass: HomeAssistant, house) -> None:
    MockConfigEntry(domain=DOMAIN, version=2, data={"type": "house"}).add_to_hass(hass)
    for policy, heat_min in (("follow", 16.0), ("block", 17.5)):
        options = {**ROOM_OPTIONS, "manual_policy": policy, "manual_heat_min": heat_min}
        MockConfigEntry(
            domain=DOMAIN, version=2, data={"type": "room"}, options=options
        ).add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["step_id"] == "room"
    suggested = {
        str(k): k.description.get("suggested_value")
        for k in result["data_schema"].schema
        if k.description
    }
    assert suggested["manual_policy"] == "block"  # from the room added last
    assert suggested["manual_heat_min"] == 17.5
    assert suggested["manual_cool_max"] == 28.0
    # devices and the bathroom are never copied
    for key in ("heaters", "coolers", "floor_thermostat", "schedule", "has_bathroom"):
        assert suggested.get(key) is None


async def test_devices_are_registered(hass: HomeAssistant, house, freezer) -> None:
    entry = await _setup(hass, freezer)
    devices = dr.async_get(hass)

    def device(entry_id, suffix=""):
        found = dr.async_entries_for_config_entry(devices, entry_id)
        return next(d for d in found if (DOMAIN, entry_id + suffix) in d.identifiers)

    room = device(entry.entry_id)
    bath = device(entry.entry_id, "_bath")
    assert room.name == "Living Room"
    assert bath.via_device_id == room.id
    house_entry = next(
        e for e in hass.config_entries.async_entries(DOMAIN) if e.data["type"] == "house"
    )
    assert device(house_entry.entry_id).name == "House"
    entities = er.async_get(hass)
    assert entities.async_get("switch.living_room_in_use").device_id == room.id
    assert entities.async_get("sensor.living_room_bathroom_status").device_id == bath.id


async def test_device_info_is_not_used_as_a_dict(hass: HomeAssistant, house, freezer, caplog):
    """HA 2026.12 reports it (`DeviceInfo.keys()`, ...); it stops working in 2027.12."""
    await _setup(hass, freezer)
    assert "DeviceInfo" not in caplog.text


async def test_old_entry_must_be_re_added(hass: HomeAssistant, house) -> None:
    entry = MockConfigEntry(domain=DOMAIN, title="Old", version=1, options=ROOM_OPTIONS)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.MIGRATION_ERROR


async def test_options_flows(hass, house, freezer) -> None:
    entry = await _setup(hass, freezer)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "room"
    room = {k: v for k, v in ROOM_OPTIONS.items() if k not in BATH_KEYS}
    room["has_bathroom"] = False
    room["manual_policy"] = "block"
    result = await hass.config_entries.options.async_configure(result["flow_id"], room)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options["manual_policy"] == "block"
    assert "bath_floor" not in entry.options
    bath = hass.states.get("sensor.living_room_bathroom_status")
    assert bath is None or bath.state == "unavailable"
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert [d.name for d in devices] == ["Living Room"]  # bathroom device removed

    house_entry = next(
        e for e in hass.config_entries.async_entries(DOMAIN) if e.data["type"] == "house"
    )
    result = await hass.config_entries.options.async_init(house_entry.entry_id)
    assert result["step_id"] == "house"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**HOUSE_FORM, "notify_services": []}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert house_entry.options["notify_services"] == []
    await _settle(hass, freezer)
    assert _st(hass, TRV_LR) == ("heat", 21.0)  # room picks the reloaded house up again


# ---- heating season --------------------------------------------------------


async def test_heating_on_schedule(hass, house, freezer) -> None:
    await _setup(hass, freezer)
    for e in (TRV_LR, TRV_DIN):
        assert _st(hass, e) == ("heat", 21.0)
    assert _st(hass, AC)[0] == "off"
    # bathroom schedule is off -> bathroom follows the room, floor off
    assert _st(hass, BATH_TRV) == ("heat", 21.0)
    assert _st(hass, FLOOR)[0] == "off"
    assert _st(hass, THERMO) == ("heat", 21.0)
    assert _status(hass) == "comfort"
    assert _status(hass, "sensor.living_room_bathroom_status") == "follow_room"
    season = hass.states.get("sensor.house_season")
    assert season.state == "heating"
    assert season.attributes["floor_thermostats"] == {THERMO: 21.0}


async def test_season_sensor_shows_source(hass, house, freezer) -> None:
    hass.states.async_set(SEASON, "Frost Protection")
    await _setup(hass, freezer)
    season = hass.states.get("sensor.house_season")
    assert season.state == "frost_protection"
    assert season.attributes["season_entity"] == SEASON
    assert season.attributes["season_entity_state"] == "Frost Protection"


async def test_device_integration_error_does_not_stop_the_room(hass, house, freezer) -> None:
    house.broken.add(TRV_LR)
    await _setup(hass, freezer)
    assert _st(hass, TRV_LR)[1] == 15  # its integration crashed on set_temperature
    # everything after it in the room is still driven
    assert _st(hass, TRV_DIN) == ("heat", 21.0)
    assert _st(hass, BATH_TRV) == ("heat", 21.0)
    assert _st(hass, THERMO) == ("heat", 21.0)


async def test_debug_log_file(hass, house, freezer, tmp_path) -> None:
    hass.config.config_dir = str(tmp_path)
    await _setup(hass, freezer)
    switch = "switch.house_debug_log_file"
    assert hass.states.get(switch).state == "off"
    await _service(hass, freezer, "switch", "turn_on", switch)
    assert hass.states.get(switch).state == "on"
    assert hass.states.get(switch).attributes["path"] == str(tmp_path / "room_climate.log")
    await _set(hass, freezer, SCHEDULE, "off")
    await _service(hass, freezer, "switch", "turn_off", switch)
    text = await hass.async_add_executor_job((tmp_path / "room_climate.log").read_text)
    assert "Debug log file started" in text
    assert "Living Room: eco (heat, heating) target=19.0" in text
    assert "climate.set_temperature" in text
    logger = logging.getLogger("custom_components.room_climate")
    assert logger.propagate and not logger.handlers  # Home Assistant's log is back as it was


async def test_heating_off_schedule_uses_eco(hass, house, freezer) -> None:
    hass.states.async_set(SCHEDULE, "off")
    await _setup(hass, freezer)
    assert _st(hass, TRV_LR) == ("heat", 19.0)
    assert _st(hass, THERMO) == ("heat", 19.0)
    assert _status(hass) == "eco"
    await _service(
        hass, freezer, "number", "set_value", "number.living_room_eco_temperature", value=18.5
    )
    assert _st(hass, TRV_LR) == ("heat", 18.5)
    await _set(hass, freezer, SCHEDULE, "on")
    assert _st(hass, TRV_LR) == ("heat", 21.0)


async def test_room_without_schedule_is_always_on_schedule(hass, house, freezer) -> None:
    await _setup(hass, freezer, schedule=None)
    assert _st(hass, TRV_LR) == ("heat", 21.0)


async def test_comfort_temperature_number(hass, house, freezer) -> None:
    hass.states.async_set(TEMP, "21.5", {"device_class": "temperature"})
    await _setup(hass, freezer)
    await _service(
        hass, freezer, "number", "set_value", "number.living_room_comfort_temperature", value=22.5
    )
    assert _st(hass, TRV_LR) == ("heat", 22.5)


async def test_bath_schedule(hass, house, freezer) -> None:
    hass.states.async_set(BATH_SCHEDULE, "on")
    await _setup(hass, freezer)
    assert _st(hass, BATH_TRV) == ("heat", 24.0)
    assert _st(hass, FLOOR) == ("heat", 27.0)
    assert _status(hass, "sensor.living_room_bathroom_status") == "bath_period"
    # bathroom radiators are on the same floor: the pump follows them too
    assert _st(hass, THERMO) == ("heat", 24.0)
    await _set(hass, freezer, BATH_SCHEDULE, "off")
    assert _st(hass, BATH_TRV) == ("heat", 21.0)
    assert _st(hass, FLOOR)[0] == "off"
    assert _st(hass, THERMO) == ("heat", 21.0)


async def test_room_not_in_use_holds_frost(hass, house, freezer) -> None:
    hass.states.async_set(BATH_SCHEDULE, "on")
    await _setup(hass, freezer)
    await _service(hass, freezer, "switch", "turn_off", "switch.living_room_in_use")
    for e in (TRV_LR, TRV_DIN, BATH_TRV):
        assert _st(hass, e) == ("heat", 12.0)
    assert _st(hass, FLOOR)[0] == "off"
    assert _st(hass, AC)[0] == "off"
    assert _st(hass, THERMO) == ("heat", 12.0)
    assert _status(hass) == "frost_protection"


async def test_heating_but_nobody_home_is_frost(hass, house, freezer) -> None:
    await _setup(hass, freezer)
    await _presence(hass, freezer, "away")
    assert _st(hass, TRV_LR) == ("heat", 12.0)
    assert _status(hass) == "frost_protection"


async def test_out_heats_to_eco(hass, house, freezer) -> None:
    """Out for a few hours: every room as outside its schedule, the bathroom too."""
    hass.states.async_set(BATH_SCHEDULE, "on")
    await _setup(hass, freezer)
    assert _st(hass, TRV_LR) == ("heat", 21.0)
    assert _st(hass, BATH_TRV) == ("heat", 24.0)
    assert _st(hass, FLOOR)[0] == "heat"

    await _presence(hass, freezer, "out")
    for e in (TRV_LR, TRV_DIN, BATH_TRV, THERMO):
        assert _st(hass, e) == ("heat", 19.0)
    assert _st(hass, FLOOR)[0] == "off"
    assert _status(hass) == "eco"
    assert _attr(hass, "out") is True
    season = hass.states.get("sensor.house_season").attributes
    assert (season["presence"], season["at_home"], season["out"]) == ("out", True, True)

    # the dial and Override still work while out
    await _service(hass, freezer, "switch", "turn_on", "switch.living_room_override")
    assert _st(hass, TRV_LR) == ("heat", 22.0)
    await _service(hass, freezer, "switch", "turn_off", "switch.living_room_override")
    await _service(hass, freezer, "climate", "set_temperature", THERMOSTAT, temperature=20.0)
    assert _st(hass, TRV_LR) == ("heat", 20.0)

    await _presence(hass, freezer, "home")  # back: the schedules again, manual target gone
    assert _st(hass, TRV_LR) == ("heat", 21.0)
    assert _st(hass, BATH_TRV) == ("heat", 24.0)
    assert _status(hass) == "comfort"


async def test_out_drops_a_manual_target_and_the_floor_heating_switch(hass, house, freezer) -> None:
    hass.states.async_set(SCHEDULE, "off")
    await _setup(hass, freezer, room_floor=ROOM_FLOOR)
    await _service(hass, freezer, "climate", "set_temperature", THERMOSTAT, temperature=20.0)
    await _service(hass, freezer, "switch", "turn_on", FLOOR_SWITCH)
    assert _st(hass, ROOM_FLOOR)[0] == "heat"
    await _presence(hass, freezer, "out")  # schedule off already: presence still a new period
    assert _st(hass, TRV_LR) == ("heat", 19.0)
    assert hass.states.get(FLOOR_SWITCH).state == "off"
    assert _st(hass, ROOM_FLOOR)[0] == "off"


async def test_out_switches_the_ac_off_in_the_cooling_season(hass, house, freezer) -> None:
    hass.states.async_set(SEASON, "Cooling")
    await _setup(hass, freezer)
    assert _st(hass, AC) == ("cool", 25.0)
    await _presence(hass, freezer, "out")  # as outside the schedule
    assert _st(hass, AC)[0] == "off"
    assert _status(hass) == "off"
    await _presence(hass, freezer, "home")
    assert _st(hass, AC) == ("cool", 25.0)


async def test_out_keeps_the_heating_season_and_hot_water(hass, house, freezer) -> None:
    _climate(hass, "climate.hot_water", "off", 40, modes=("off", "heat"))
    await _add(hass, "House", "house", {**HOUSE_FORM, "hot_water_entity": "climate.hot_water"})
    await _setup(hass, freezer, with_house=False)
    await _outdoor(hass, freezer, 4)  # cold enough for frost protection if nobody were home
    assert _season(hass).state == "heating"
    await _presence(hass, freezer, "out")
    await _later(hass, freezer, 31 * 60)
    assert _season(hass).state == "heating"
    assert hass.states.get("climate.hot_water").state == "heat"
    assert _st(hass, TRV_LR) == ("heat", 19.0)
    assert hass.states.get(HEAT_PUMP).state == "on"


async def test_presence_select(hass, house, freezer) -> None:
    await _setup(hass, freezer)
    st = hass.states.get(PRESENCE)
    assert st.state == "home"  # a new House starts at home
    assert st.attributes["options"] == ["away", "arriving", "out", "home"]
    season = hass.states.get("sensor.house_season").attributes
    assert (season["presence"], season["at_home"], season["prepare_house"]) == (
        "home",
        True,
        False,
    )

    await _presence(hass, freezer, "arriving")  # never "home and preparing" at once
    season = hass.states.get("sensor.house_season").attributes
    assert (season["presence"], season["at_home"], season["prepare_house"]) == (
        "arriving",
        False,
        True,
    )
    assert _attr(hass, "at_home") is False
    assert _attr(hass, "prepare_house") is True


async def test_presence_is_kept_across_a_restart(hass, house, freezer) -> None:
    _restore_presence(hass, "arriving")
    await _setup(hass, freezer)
    assert hass.states.get(PRESENCE).state == "arriving"


@pytest.mark.parametrize(
    ("at_home", "prepare", "expected"),
    [
        ("on", "on", "home"),
        ("off", "on", "arriving"),
        ("off", "off", "away"),
        ("unavailable", "off", "home"),  # unknown: home, as before
    ],
)
async def test_presence_starts_from_the_old_entities(
    hass, house, freezer, at_home, prepare, expected
) -> None:
    """Upgrade to 2.0: the first Presence comes from the At home / Prepare house entities,
    which are not read after that."""
    hass.states.async_set(AT_HOME, at_home)
    hass.states.async_set(PREPARE, prepare)
    legacy = {**HOUSE_OPTIONS, "at_home_entity": AT_HOME, "prepare_entity": PREPARE}
    await _add(hass, "House", "house", legacy)
    await _add(hass, "Living Room", "room", ROOM_OPTIONS)
    await _settle(hass, freezer)
    assert hass.states.get(PRESENCE).state == expected

    hass.states.async_set(AT_HOME, "off" if at_home == "on" else "on")
    hass.states.async_set(PREPARE, "off" if prepare == "on" else "on")
    await _settle(hass, freezer)
    assert hass.states.get(PRESENCE).state == expected


async def test_floor_thermostat_takes_highest_radiator_of_all_rooms(hass, house, freezer) -> None:
    _climate(hass, TRV_BED, "off", 15, current_temperature=22.5)  # warm: no boost
    await _setup(hass, freezer)
    await _add(hass, "Bedroom", "room", {"heaters": [TRV_BED], "floor_thermostat": THERMO})
    await _settle(hass, freezer)
    await _service(
        hass, freezer, "number", "set_value", "number.bedroom_comfort_temperature", value=23
    )
    assert _st(hass, TRV_BED) == ("heat", 23.0)
    assert _st(hass, TRV_LR) == ("heat", 21.0)
    assert _st(hass, THERMO) == ("heat", 23.0)
    await _service(hass, freezer, "switch", "turn_off", "switch.bedroom_in_use")
    assert _st(hass, TRV_BED) == ("heat", 12.0)
    assert _st(hass, THERMO) == ("heat", 21.0)


# ---- radiator correction -----------------------------------------------------


async def test_radiator_reading_high_is_corrected(hass, house, freezer) -> None:
    _climate(hass, TRV_LR, "off", 15, current_temperature=22.5)
    _climate(hass, TRV_DIN, "off", 15, current_temperature=22.5)
    await _setup(hass, freezer)
    # radiators read 2 °C above the room sensor -> setpoint 21 + 2
    assert _st(hass, TRV_LR) == ("heat", 23.0)
    assert _st(hass, TRV_DIN) == ("heat", 23.0)
    assert _attr(hass, "radiator_corrections") == {TRV_LR: 2.0, TRV_DIN: 2.0}
    assert _st(hass, THERMO) == ("heat", 23.0)
    # whole 0.5 °C steps, rounded down: never more than the difference
    for reading, setpoint in (
        (22.8, 23.0),  # 2.3 -> 2.0
        (21.3, 21.5),  # 0.8 -> 0.5
        (21.0, 21.5),  # exactly 0.5 -> 0.5
        (20.9, 21.0),  # 0.4: below one step, none
        (20.0, 21.0),  # room warmer than the radiators: none
        (27.0, 24.0),  # 6.5 -> capped at max correction 3
    ):
        for trv in (TRV_LR, TRV_DIN):
            st = hass.states.get(trv)
            hass.states.async_set(trv, st.state, {**st.attributes, "current_temperature": reading})
        await _settle(hass, freezer)
        assert _st(hass, TRV_LR) == ("heat", setpoint), reading
        assert _st(hass, TRV_DIN) == ("heat", setpoint), reading


async def test_radiators_of_a_room_share_one_correction(hass, house, freezer) -> None:
    # LR 2.5 °C above the room, dining 1.0 °C below (counts as 0): average 1.25 -> 1.0
    _climate(hass, TRV_LR, "off", 15, current_temperature=23.0)
    _climate(hass, TRV_DIN, "off", 15, current_temperature=19.5)
    await _setup(hass, freezer)
    assert _st(hass, TRV_LR) == ("heat", 22.0)
    assert _st(hass, TRV_DIN) == ("heat", 22.0)


async def test_radiators_syncing_their_setpoint_do_not_ratchet(hass, house, freezer) -> None:
    """Tado X copies a setpoint between the heads of one room (the 29 °C bug)."""
    house.linked.update({TRV_LR: TRV_DIN, TRV_DIN: TRV_LR})
    _climate(hass, TRV_LR, "off", 15, current_temperature=22.5)
    _climate(hass, TRV_DIN, "off", 15, current_temperature=23.0, max_temp=22.5)
    await _setup(hass, freezer)
    # one correction (average 1.75 -> 1.5), capped at the lower head's max: both 22.5
    assert _st(hass, TRV_LR) == ("heat", 22.5)
    assert _st(hass, TRV_DIN) == ("heat", 22.5)
    sent = len(house.calls)
    for _ in range(5):
        await _settle(hass, freezer, seconds=61)
    assert hass.states.get("sensor.living_room_target_temperature").state == "21.0"
    assert _status(hass) == "comfort"
    assert _attr(hass, "manual_target") is None
    assert house.calls[sent:] == []  # no ping-pong between the heads


async def test_setpoint_copied_from_another_head_is_not_manual(hass, house, freezer) -> None:
    # correction 1.5 for both; dining only takes whole degrees, so 22.5 becomes 22
    _climate(hass, TRV_LR, "off", 15, current_temperature=21.5)
    _climate(hass, TRV_DIN, "off", 15, current_temperature=22.5, target_temp_step=1.0)
    await _setup(hass, freezer)
    assert _st(hass, TRV_LR) == ("heat", 22.5)
    assert _st(hass, TRV_DIN) == ("heat", 22.0)
    # dining reports the living room head's setpoint: a copy, not a person
    await _set(hass, freezer, TRV_DIN, temperature=22.5)
    assert _attr(hass, "manual_target") is None
    assert _status(hass) == "comfort"


async def test_manual_change_on_corrected_radiator(hass, house, freezer) -> None:
    hass.states.async_set(TEMP, "21.5", {"device_class": "temperature"})
    _climate(hass, TRV_LR, "off", 15, current_temperature=23.5)
    _climate(hass, TRV_DIN, "off", 15, current_temperature=23.5)
    await _setup(hass, freezer)
    assert _st(hass, TRV_LR) == ("heat", 23.0)
    # someone turns the radiator up by 1 °C: the room target goes up by 1 °C
    await _set(hass, freezer, TRV_LR, temperature=24)
    assert hass.states.get("sensor.living_room_target_temperature").state == "22.0"
    assert _st(hass, TRV_DIN) == ("heat", 24.0)
    assert _st(hass, TRV_LR) == ("heat", 24.0)
    assert _status(hass) == "manual"


@pytest.mark.radiator_push
async def test_manual_change_on_pushed_radiator(hass, house, freezer) -> None:
    await _setup(hass, freezer)  # room 20.5, target 21: 21 + 2 × 0.5 = 22
    assert _st(hass, TRV_LR) == ("heat", 22.0)
    # turned up by 1 °C: the room target goes up by 1 °C, and the push follows the new
    # difference: 22 + 2 × 1.5 = 25
    await _set(hass, freezer, TRV_LR, temperature=23)
    assert hass.states.get("sensor.living_room_target_temperature").state == "22.0"
    assert _st(hass, TRV_DIN) == ("heat", 25.0)
    assert _st(hass, TRV_LR) == ("heat", 25.0)
    assert _status(hass) == "manual"


@pytest.mark.radiator_push
async def test_manual_change_on_capped_radiator(hass, house, freezer) -> None:
    """The cap hides part of the push: the change is taken from what was sent."""
    hass.states.async_set(TEMP, "17.0", {"device_class": "temperature"})
    await _setup(hass, freezer)
    await _number(hass, freezer, RADIATOR_MAX, 25)
    assert _attr(hass, "heater_setpoint") == 29.0  # 21 + 2 × 4
    assert _st(hass, TRV_LR) == ("heat", 25.0)
    await _set(hass, freezer, TRV_LR, temperature=24)  # turned down by 1 °C
    assert hass.states.get("sensor.living_room_target_temperature").state == "20.0"
    assert _status(hass) == "manual"


async def test_no_correction_without_room_sensor(hass, house, freezer) -> None:
    _climate(hass, TRV_LR, "off", 15, current_temperature=23)
    _climate(hass, TRV_DIN, "off", 15, current_temperature=19)
    await _setup(hass, freezer, temperature_sensor=None)
    assert _attr(hass, "room_temperature") == 21.0
    for e in (TRV_LR, TRV_DIN):
        assert _st(hass, e) == ("heat", 21.0)


# ---- boost -------------------------------------------------------------------


RADIATOR_GAIN = "number.house_radiator_multiplier"
RADIATOR_MAX = "number.house_max_radiator_temperature"
RADIATOR_BAND = "number.house_radiator_dead_band"


async def _number(hass, freezer, entity_id, value) -> None:
    await _service(hass, freezer, "number", "set_value", entity_id, value=value)


@pytest.mark.radiator_push
async def test_radiators_follow_the_room_difference(hass, house, freezer) -> None:
    """target ± 2 × |target − room|, the push rounded up to 0.5 °C (the 1.4 strategy)."""
    hass.states.async_set(TEMP, "22.7", {"device_class": "temperature"})
    await _setup(hass, freezer)
    assert hass.states.get(RADIATOR_GAIN).state == "2.0"
    assert hass.states.get(RADIATOR_MAX).state == "30.0"
    assert hass.states.get(RADIATOR_BAND).state == "0.2"
    await _number(hass, freezer, "number.living_room_comfort_temperature", 23)
    for room, setpoint in (
        ("22.7", 24.0),  # 0.3 × 2 = 0.6 -> 1.0
        ("23.7", 21.5),  # 0.7 × 2 = 1.4 -> 1.5, below the target in a warm room
        ("22.75", 23.5),  # 0.25 × 2 = 0.5 exactly: stays 0.5
        ("22.85", 23.0),  # 0.15: inside the dead band (0.2), on target
        ("23.15", 23.0),  # the same above the target
        ("22.8", 23.5),  # 0.2: the dead band edge counts, 0.4 -> 0.5
        ("23.0", 23.0),
        ("17.0", 30.0),  # 23 + 12, capped at the max radiator temperature
    ):
        await _set(hass, freezer, TEMP, room)
        assert _st(hass, TRV_LR) == ("heat", setpoint), room
        assert _st(hass, TRV_DIN) == ("heat", setpoint), room
    assert _st(hass, THERMO) == ("heat", 30.0)  # the floor thermostat follows the radiators
    assert _attr(hass, "heater_setpoint") == 35.0  # before the cap

    await _number(hass, freezer, RADIATOR_MAX, 26)
    assert _st(hass, TRV_LR) == ("heat", 26.0)
    await _set(hass, freezer, TEMP, "22.7")
    await _number(hass, freezer, RADIATOR_GAIN, 1)  # 0.3 -> 0.5
    assert _st(hass, TRV_LR) == ("heat", 23.5)
    await _number(hass, freezer, RADIATOR_GAIN, 0)  # 0: the plain target
    assert _st(hass, TRV_LR) == ("heat", 23.0)
    await _number(hass, freezer, RADIATOR_GAIN, 2)
    await _number(hass, freezer, RADIATOR_BAND, 0.5)  # 0.3 is now inside the dead band
    assert _st(hass, TRV_LR) == ("heat", 23.0)


@pytest.mark.radiator_push
async def test_radiator_push_with_correction_is_capped(hass, house, freezer) -> None:
    """The correction comes on top of the push; the maximum caps the final setpoint."""
    hass.states.async_set(TEMP, "20.5", {"device_class": "temperature"})
    _climate(hass, TRV_LR, "off", 15, current_temperature=22.5)
    _climate(hass, TRV_DIN, "off", 15, current_temperature=22.5)
    await _setup(hass, freezer)
    # 21 + 2 × 0.5 = 22, + correction 2 = 24
    assert _attr(hass, "radiator_corrections") == {TRV_LR: 2.0, TRV_DIN: 2.0}
    assert _st(hass, TRV_LR) == ("heat", 24.0)
    await _number(hass, freezer, RADIATOR_MAX, 23)
    assert _st(hass, TRV_LR) == ("heat", 23.0)
    assert _st(hass, TRV_DIN) == ("heat", 23.0)


@pytest.mark.radiator_push
async def test_radiator_push_in_frost_protection(hass, house, freezer) -> None:
    _climate(hass, TRV_LR, "off", 15, current_temperature=11)
    _climate(hass, TRV_DIN, "off", 15, current_temperature=11)
    await _setup(hass, freezer)
    await _service(hass, freezer, "switch", "turn_off", "switch.living_room_in_use")
    # frost 12 in a room at 20.5: 12 − 17 -> the radiator's minimum (5)
    assert _st(hass, TRV_LR) == ("heat", 5.0)
    await _set(hass, freezer, TEMP, "11.0")  # 12 + 2 × 1 = 14
    assert _st(hass, TRV_LR) == ("heat", 14.0)


@pytest.mark.radiator_push
async def test_no_radiator_push_without_room_sensor(hass, house, freezer) -> None:
    _climate(hass, TRV_LR, "off", 15, current_temperature=19)
    _climate(hass, TRV_DIN, "off", 15, current_temperature=19)
    await _setup(hass, freezer, temperature_sensor=None)  # room = the radiators' 19 °C
    assert _st(hass, TRV_LR) == ("heat", 21.0)


async def test_no_boost_with_method_none(hass, house, freezer) -> None:
    hass.states.async_set(TEMP, "16.2", {"device_class": "temperature"})
    await _setup(hass, freezer)
    assert hass.states.get(BOOST_SELECT).state == "none"  # the default
    assert _status(hass) == "comfort"  # nothing to add: the radiators push on their own
    assert _attr(hass, "boost") is False
    assert _st(hass, AC)[0] == "off"
    assert _st(hass, FLOOR)[0] == "off"


async def test_boost_exit_margin_is_configurable(hass, house, freezer) -> None:
    hass.states.async_set(TEMP, "18.0", {"device_class": "temperature"})
    await _setup(hass, freezer, has_bathroom=False)
    await _service(hass, freezer, "select", "select_option", BOOST_SELECT, option="coolers")
    await _number(hass, freezer, "number.living_room_boost_exit_margin", 1.0)
    assert _st(hass, AC)[0] == "heat"
    await _set(hass, freezer, TEMP, "19.5")  # 1.5 from the target: still boosting
    assert _st(hass, AC)[0] == "heat"
    await _set(hass, freezer, TEMP, "20.0")  # within 1.0: ends
    assert _st(hass, AC)[0] == "off"


async def test_boost_with_ac(hass, house, freezer) -> None:
    hass.states.async_set(TEMP, "16.2", {"device_class": "temperature"})
    await _setup(hass, freezer, has_bathroom=False)
    sel = "select.living_room_boost_method"
    assert hass.states.get(sel).state == "none"
    assert hass.states.get(sel).attributes["options"] == ["none", "coolers"]
    assert _st(hass, TRV_LR) == ("heat", 21.0)
    await _service(hass, freezer, "select", "select_option", sel, option="coolers")
    for e in (TRV_LR, TRV_DIN):
        assert _st(hass, e) == ("heat", 21.0)
    assert _st(hass, AC) == ("heat", 21.0)
    assert hass.states.get(AC).attributes["fan_mode"] == "high"  # full speed in a boost
    assert _status(hass) == "boost"

    # kid sets the AC to 30 during boost -> reverted, not adopted
    await _set(hass, freezer, AC, temperature=30)
    assert _st(hass, AC) == ("heat", 21.0)
    assert _st(hass, TRV_LR) == ("heat", 21.0)

    # room reaches target -> AC off, radiators unchanged
    await _set(hass, freezer, TEMP, "20.8")
    assert _st(hass, AC)[0] == "off"
    assert _st(hass, TRV_LR) == ("heat", 21.0)
    assert _status(hass) == "comfort"


BOOST_SELECT = "select.living_room_boost_method"
FLOOR_SWITCH = "switch.living_room_floor_heating"


async def test_boost_with_bathroom_floor_heating(hass, house, freezer) -> None:
    """A room without floor heating of its own boosts with its bathroom's floor."""
    hass.states.async_set(TEMP, "18.0", {"device_class": "temperature"})
    await _setup(hass, freezer)
    assert hass.states.get(BOOST_SELECT).attributes["options"] == [
        "none",
        "coolers",
        "floor",
        "coolers_floor",
    ]
    assert hass.states.get(FLOOR_SWITCH) is None  # no floor heating in the room itself
    assert _status(hass) == "comfort"  # method none: no boost
    assert _st(hass, FLOOR)[0] == "off"
    await _service(hass, freezer, "select", "select_option", BOOST_SELECT, option="floor")
    assert _status(hass) == "boost"
    assert _st(hass, FLOOR) == ("heat", 27.0)
    assert _st(hass, TRV_LR) == ("heat", 21.0)  # radiators are no part of a boost
    await _set(hass, freezer, TEMP, "20.8")  # boost ends: floor heating off again
    assert _status(hass) == "comfort"
    assert _st(hass, FLOOR)[0] == "off"


async def test_room_floor_heating_in_a_boost(hass, house, freezer) -> None:
    hass.states.async_set(TEMP, "18.0", {"device_class": "temperature"})
    await _setup(hass, freezer, room_floor=ROOM_FLOOR)
    assert _status(hass) == "comfort"
    assert _st(hass, ROOM_FLOOR)[0] == "off"  # default method: none
    await _service(hass, freezer, "select", "select_option", BOOST_SELECT, option="floor")
    assert _status(hass) == "boost"
    assert _st(hass, ROOM_FLOOR) == ("heat", 27.0)
    assert _st(hass, TRV_LR) == ("heat", 21.0)
    assert _st(hass, AC)[0] == "off"
    assert _st(hass, FLOOR)[0] == "off"  # the bathroom floor is not used for the room
    assert hass.states.get("sensor.living_room_target_temperature").attributes["floor_heating"]
    await _set(hass, freezer, TEMP, "20.8")
    assert _status(hass) == "comfort"
    assert _st(hass, ROOM_FLOOR)[0] == "off"


async def test_room_floor_heating_switch(hass, house, freezer) -> None:
    """Outside a boost the floor heats whenever the room heats, if its switch is on."""
    await _setup(hass, freezer, room_floor=ROOM_FLOOR)
    assert _status(hass) == "comfort"
    assert _st(hass, ROOM_FLOOR)[0] == "off"
    await _service(hass, freezer, "switch", "turn_on", FLOOR_SWITCH)
    assert _st(hass, ROOM_FLOOR) == ("heat", 27.0)
    await _service(
        hass,
        freezer,
        "number",
        "set_value",
        "number.living_room_floor_heating_temperature",
        value=25,
    )
    assert _st(hass, ROOM_FLOOR) == ("heat", 25.0)
    await _set(hass, freezer, SEASON, "Cooling")  # the room doesn't heat: floor off
    assert _st(hass, ROOM_FLOOR)[0] == "off"
    await _set(hass, freezer, SEASON, "Heating")
    assert _st(hass, ROOM_FLOOR) == ("heat", 25.0)
    await _service(hass, freezer, "switch", "turn_off", FLOOR_SWITCH)
    assert _st(hass, ROOM_FLOOR)[0] == "off"

    # on again in eco: the room still heats
    await _set(hass, freezer, SCHEDULE, "off")
    await _service(hass, freezer, "switch", "turn_on", FLOOR_SWITCH)
    assert _st(hass, ROOM_FLOOR) == ("heat", 25.0)


async def test_room_floor_heating_switch_ends_with_the_schedule_period(
    hass, house, freezer
) -> None:
    await _setup(hass, freezer, room_floor=ROOM_FLOOR)
    await _service(hass, freezer, "switch", "turn_on", FLOOR_SWITCH)
    assert _st(hass, ROOM_FLOOR) == ("heat", 27.0)
    await _set(hass, freezer, SCHEDULE, "off")  # period ends: switch off, floor off
    assert hass.states.get(FLOOR_SWITCH).state == "off"
    assert _st(hass, ROOM_FLOOR)[0] == "off"

    await _service(hass, freezer, "switch", "turn_on", FLOOR_SWITCH)
    assert _st(hass, ROOM_FLOOR) == ("heat", 27.0)
    await _set(hass, freezer, SCHEDULE, "on")  # and when the next one starts
    assert hass.states.get(FLOOR_SWITCH).state == "off"
    assert _st(hass, ROOM_FLOOR)[0] == "off"
    await _set(hass, freezer, TEMP, "20.4")  # anything else leaves it alone
    await _service(hass, freezer, "switch", "turn_on", FLOOR_SWITCH)
    await _set(hass, freezer, SEASON, "Heating")
    assert hass.states.get(FLOOR_SWITCH).state == "on"


async def test_boost_select_with_floor_heating_but_no_ac(hass, house, freezer) -> None:
    await _setup(hass, freezer, coolers=[], has_bathroom=False, room_floor=ROOM_FLOOR)
    assert hass.states.get(BOOST_SELECT).attributes["options"] == ["none", "floor"]


async def test_retired_boost_floor_switch_is_removed(hass, house, freezer) -> None:
    """The 1.1.0 'Boost with floor heating' switch is replaced by the Boost method select."""
    await _add(hass, "House", "house", HOUSE_OPTIONS)
    entry = MockConfigEntry(
        domain=DOMAIN, title="Living Room", version=2, data={"type": "room"}, options=ROOM_OPTIONS
    )
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    registry.async_get_or_create(
        "switch", DOMAIN, f"{entry.entry_id}_boost_floor", config_entry=entry
    )
    # 1.4.0: radiators are no boost method, so the boost offset is gone too
    registry.async_get_or_create(
        "number", DOMAIN, f"{entry.entry_id}_boost_offset", config_entry=entry
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await _settle(hass, freezer)
    assert registry.async_get_entity_id("switch", DOMAIN, f"{entry.entry_id}_boost_floor") is None
    assert registry.async_get_entity_id("number", DOMAIN, f"{entry.entry_id}_boost_offset") is None
    assert hass.states.get("number.living_room_comfort_temperature") is not None


BATH_ON = "switch.living_room_bathroom_heating_on"


async def test_bathroom_heating_on_outside_its_schedule(hass, house, freezer) -> None:
    await _setup(hass, freezer)  # 10:00, bathroom schedule off: follows the room
    assert _st(hass, BATH_TRV) == ("heat", 21.0)
    await _service(hass, freezer, "switch", "turn_on", BATH_ON)
    assert _st(hass, BATH_TRV) == ("heat", 24.0)
    assert _st(hass, FLOOR) == ("heat", 27.0)
    assert _status(hass, "sensor.living_room_bathroom_status") == "heating_on"
    # back to the schedule after the 60 minute default
    await _later(hass, freezer, 61 * 60)
    await _settle(hass, freezer)
    assert hass.states.get(BATH_ON).state == "off"
    assert _st(hass, BATH_TRV) == ("heat", 21.0)
    assert _st(hass, FLOOR)[0] == "off"


async def test_bathroom_heating_on_by_season(hass, house, freezer) -> None:
    hass.states.async_set(SEASON, "Comfort")
    await _setup(hass, freezer)
    await _service(hass, freezer, "switch", "turn_on", BATH_ON)
    # outside the heating season too: the heat pump follows the radiators that heat
    assert _st(hass, FLOOR) == ("heat", 27.0)
    assert _st(hass, BATH_TRV) == ("heat", 24.0)
    assert _st(hass, TRV_LR)[0] == "off"  # only the bathroom
    assert _status(hass, "sensor.living_room_bathroom_status") == "heating_on"
    await _set(hass, freezer, SEASON, "Cooling")  # never in the cooling season
    assert _st(hass, FLOOR)[0] == "off"
    assert _st(hass, BATH_TRV)[0] == "off"


async def test_heat_pump_follows_radiators_not_the_season(hass, house, freezer) -> None:
    """Comfort season, nothing heats: heat pump off; bathroom Heating on: on, then off."""
    hass.states.async_set(OUTDOOR, "20", {"device_class": "temperature"})  # comfort weather
    hass.states.async_set(HEAT_PUMP, "on")
    await _setup_computed(hass, freezer)
    assert _season(hass).state == "comfort"
    assert hass.states.get(HEAT_PUMP).state == "off"
    await _service(hass, freezer, "switch", "turn_on", BATH_ON)
    assert _st(hass, BATH_TRV) == ("heat", 24.0)
    assert hass.states.get(HEAT_PUMP).state == "on"
    await _service(hass, freezer, "switch", "turn_off", BATH_ON)
    assert hass.states.get(HEAT_PUMP).state == "off"


async def test_resume_automatic_ends_bathroom_heating_on(hass, house, freezer) -> None:
    await _setup(hass, freezer)
    await _service(hass, freezer, "switch", "turn_on", BATH_ON)
    assert _st(hass, FLOOR) == ("heat", 27.0)
    await _service(hass, freezer, "button", "press", "button.living_room_resume_automatic")
    assert hass.states.get(BATH_ON).state == "off"
    assert _st(hass, FLOOR)[0] == "off"


@pytest.mark.parametrize(
    ("stored", "method", "ac", "floor"),
    [
        ("heaters", "none", "off", "off"),
        ("both", "coolers", "heat", "off"),
        ("heaters_floor", "floor", "off", "heat"),
        ("all", "coolers_floor", "heat", "heat"),
    ],
)
async def test_boost_method_from_before_1_4_is_mapped(
    hass, house, freezer, stored, method, ac, floor
) -> None:
    """Radiators are no boost method any more: a stored choice keeps its other parts."""
    mock_restore_cache_with_extra_data(hass, [(State(BOOST_SELECT, stored), {})])
    hass.states.async_set(TEMP, "16.2", {"device_class": "temperature"})
    await _setup(hass, freezer)
    assert hass.states.get(BOOST_SELECT).state == method
    assert _st(hass, AC)[0] == ac
    assert _st(hass, FLOOR)[0] == floor
    assert _st(hass, TRV_LR) == ("heat", 21.0)


async def test_boost_when_ac_integration_crashes(hass, house, freezer, caplog) -> None:
    """LG ThinQ raises TypeError on set_temperature: the room goes on, boost still ends."""
    hass.states.async_set(TEMP, "16.2", {"device_class": "temperature"})
    house.broken.add(AC)
    await _setup(hass, freezer, has_bathroom=False)
    await _service(hass, freezer, "select", "select_option", BOOST_SELECT, option="coolers")
    assert _st(hass, TRV_LR) == ("heat", 21.0)
    assert _st(hass, AC) == ("heat", 24)  # mode set, its own setpoint kept: set_temperature failed
    assert _st(hass, THERMO) == ("heat", 21.0)
    assert _status(hass) == "boost"
    await _settle(hass, freezer, seconds=61)  # retried, but the traceback is logged once
    assert caplog.text.count("set_temperature raised an error in climate.living_room_air") == 1

    await _set(hass, freezer, TEMP, "20.8")
    assert _st(hass, TRV_LR) == ("heat", 21.0)
    assert _st(hass, AC)[0] == "off"
    assert _st(hass, THERMO) == ("heat", 21.0)
    assert _status(hass) == "comfort"


async def test_no_boost_select_without_ac(hass, house, freezer) -> None:
    await _setup(hass, freezer, coolers=[], has_bathroom=False)
    assert hass.states.get("select.living_room_boost_method") is None


async def test_manual_raise_far_above_room_triggers_boost(hass, house, freezer) -> None:
    await _setup(hass, freezer)
    await _service(hass, freezer, "select", "select_option", BOOST_SELECT, option="coolers")
    assert _status(hass) == "comfort"  # 0.5 below the target
    await _set(hass, freezer, TRV_LR, temperature=23)
    assert hass.states.get("sensor.living_room_target_temperature").state == "23.0"
    assert _st(hass, TRV_DIN) == ("heat", 23.0)
    assert _st(hass, AC) == ("heat", 23.0)  # 2.5 below the new target: boost with the A/C
    assert _status(hass) == "boost"


# ---- frost protection season and pre-heat ------------------------------------


async def test_frost_season_and_prepare_house(hass, house, freezer) -> None:
    hass.states.async_set(SEASON, "Frost protection")
    _restore_presence(hass, "away")
    await _setup(hass, freezer)
    for e in (TRV_LR, TRV_DIN, BATH_TRV):
        assert _st(hass, e) == ("heat", 12.0)
    assert _st(hass, THERMO) == ("heat", 12.0)

    await _presence(hass, freezer, "arriving")
    for e in (TRV_LR, TRV_DIN, BATH_TRV):
        assert _st(hass, e) == ("heat", 18.0)
    assert _status(hass) == "preheat"
    assert _st(hass, THERMO) == ("heat", 18.0)

    await _service(
        hass, freezer, "number", "set_value", "number.house_pre_heat_temperature", value=19
    )
    assert _st(hass, TRV_LR) == ("heat", 19.0)

    # a room's own pre-heat temperature overrides the House's; 0 goes back to the House's
    room_preheat = "number.living_room_pre_heat_temperature"
    assert hass.states.get(room_preheat).state == "0.0"
    await _service(hass, freezer, "number", "set_value", room_preheat, value=21)
    assert _st(hass, TRV_LR) == ("heat", 21.0)
    assert _st(hass, BATH_TRV) == ("heat", 21.0)  # the bathroom follows the room
    await _service(hass, freezer, "number", "set_value", room_preheat, value=0)
    assert _st(hass, TRV_LR) == ("heat", 19.0)

    # rooms not in use are not pre-heated
    await _service(hass, freezer, "switch", "turn_off", "switch.living_room_in_use")
    assert _st(hass, TRV_LR) == ("heat", 12.0)
    assert _status(hass) == "frost_protection"


async def test_frost_temperature_is_set_on_the_house(hass, house, freezer) -> None:
    hass.states.async_set(SEASON, "Frost protection")
    await _setup(hass, freezer)
    await _service(
        hass,
        freezer,
        "number",
        "set_value",
        "number.house_frost_protection_temperature",
        value=10,
    )
    assert _st(hass, TRV_LR) == ("heat", 10.0)


async def test_comfort_season_everything_off(hass, house, freezer) -> None:
    await _setup(hass, freezer)
    await _set(hass, freezer, SEASON, "Comfort")
    for e in (TRV_LR, TRV_DIN, AC, BATH_TRV, FLOOR, THERMO):
        assert _st(hass, e)[0] == "off"
    assert _status(hass) == "off"


TARGET = "sensor.living_room_target_temperature"
BATH_TARGET = "sensor.living_room_bathroom_target_temperature"


async def test_target_shown_while_off(hass, house, freezer) -> None:
    await _setup(hass, freezer)
    assert hass.states.get(TARGET).state == "21.0"
    assert _attr(hass, "target_source") == "target"

    # off: the frost limit the room is kept above (display only: devices stay off)
    await _set(hass, freezer, SEASON, "Comfort")
    assert hass.states.get(TARGET).state == "12.0"
    assert _attr(hass, "target_source") == "frost_limit"
    assert hass.states.get(BATH_TARGET).state == "12.0"
    assert _st(hass, TRV_LR)[0] == "off"
    assert _status(hass) == "off"
    await _service(
        hass, freezer, "number", "set_value", "number.house_frost_protection_temperature", value=8
    )
    assert hass.states.get(TARGET).state == "8.0"

    # cooling season with the A/C off: the cooling temperature
    await _set(hass, freezer, SEASON, "Cooling")
    await _set(hass, freezer, SCHEDULE, "off")
    assert _st(hass, AC)[0] == "off"
    assert hass.states.get(TARGET).state == "25.0"
    assert _attr(hass, "target_source") == "cooling_off"
    assert hass.states.get(BATH_TARGET).state == "unknown"  # nothing cools a bathroom
    await _service(hass, freezer, "switch", "turn_off", "switch.living_room_in_use")
    assert hass.states.get(TARGET).state == "25.0"


async def test_no_frost_limit_shown_without_room_sensor(hass, house, freezer) -> None:
    hass.states.async_set(SEASON, "Comfort")
    await _setup(hass, freezer, temperature_sensor=None)
    assert hass.states.get(TARGET).state == "unknown"  # not guarded


async def test_room_below_frost_temperature_heats_in_comfort(hass, house, freezer) -> None:
    for e in (TRV_LR, TRV_DIN):
        _climate(hass, e, "off", 15, current_temperature=10)  # no correction
    _restore_presence(hass, "away")
    await _setup(hass, freezer)
    await _set(hass, freezer, SEASON, "Comfort")
    assert _st(hass, TRV_LR)[0] == "off"

    # below the House frost temperature (12): the room keeps it, the bathroom with it
    await _set(hass, freezer, TEMP, "11.5")
    for e in (TRV_LR, TRV_DIN, BATH_TRV):
        assert _st(hass, e) == ("heat", 12.0)
    assert _st(hass, THERMO) == ("heat", 12.0)
    assert _st(hass, AC)[0] == "off"
    assert _status(hass) == "frost_protection"
    assert _attr(hass, "reason") == "room_below_frost"

    # keeps heating until the frost hysteresis (0.5) above it
    await _set(hass, freezer, TEMP, "12.4")
    assert _st(hass, TRV_LR) == ("heat", 12.0)
    await _set(hass, freezer, TEMP, "12.5")
    for e in (TRV_LR, TRV_DIN, BATH_TRV, THERMO):
        assert _st(hass, e)[0] == "off"
    assert _status(hass) == "off"
    await _set(hass, freezer, TEMP, "12.0")
    assert _st(hass, TRV_LR)[0] == "off"  # not below: stays off

    # the hysteresis is a House setting
    await _service(
        hass,
        freezer,
        "number",
        "set_value",
        "number.house_frost_protection_hysteresis",
        value=1.0,
    )
    await _set(hass, freezer, TEMP, "11.9")
    await _set(hass, freezer, TEMP, "12.5")
    assert _st(hass, TRV_LR) == ("heat", 12.0)
    await _set(hass, freezer, TEMP, "13.0")
    assert _st(hass, TRV_LR)[0] == "off"


async def test_room_below_frost_temperature_heats_when_not_in_use(hass, house, freezer) -> None:
    for e in (TRV_LR, TRV_DIN):
        _climate(hass, e, "off", 15, current_temperature=10)
    hass.states.async_set(SEASON, "Comfort")
    hass.states.async_set(TEMP, "10")
    await _setup(hass, freezer)
    await _service(hass, freezer, "switch", "turn_off", "switch.living_room_in_use")
    assert _st(hass, TRV_LR) == ("heat", 12.0)
    assert _status(hass) == "frost_protection"


@pytest.mark.radiator_push
async def test_room_below_frost_temperature_radiators_pushed(hass, house, freezer) -> None:
    for e in (TRV_LR, TRV_DIN):
        _climate(hass, e, "off", 15, current_temperature=10)
    hass.states.async_set(SEASON, "Comfort")
    _restore_presence(hass, "away")
    hass.states.async_set(TEMP, "11.1")
    await _setup(hass, freezer)
    assert _st(hass, TRV_LR) == ("heat", 14.0)  # 12 + 2 × 0.9 rounded up


async def test_no_frost_guard_in_cooling_season(hass, house, freezer) -> None:
    hass.states.async_set(SEASON, "Cooling")
    _restore_presence(hass, "away")
    hass.states.async_set(TEMP, "10")
    await _setup(hass, freezer)
    assert _st(hass, TRV_LR)[0] == "off"
    assert _status(hass) == "off"


async def test_no_frost_guard_without_room_sensor(hass, house, freezer) -> None:
    hass.states.async_set(SEASON, "Comfort")
    _climate(hass, TRV_LR, "off", 15, current_temperature=10)
    _climate(hass, TRV_DIN, "off", 15, current_temperature=10)
    await _setup(hass, freezer, temperature_sensor=None)
    assert _st(hass, TRV_LR)[0] == "off"


async def test_waiting_when_season_unavailable(hass, house, freezer) -> None:
    hass.states.async_set(SEASON, "unavailable")
    await _setup(hass, freezer)
    assert house.calls == []  # nothing commanded
    assert _status(hass) == "waiting"
    assert hass.states.get("sensor.house_season").state == "waiting"


async def test_waiting_without_house(hass, house, freezer) -> None:
    await _setup(hass, freezer, with_house=False)
    assert house.calls == []
    assert _status(hass) == "waiting"
    await _add(hass, "House", "house", HOUSE_OPTIONS)
    await _settle(hass, freezer)
    assert _st(hass, TRV_LR) == ("heat", 21.0)


# ---- computed season -----------------------------------------------------------


async def _setup_computed(hass, freezer, **room) -> MockConfigEntry:
    await _add(hass, "House", "house", HOUSE_FORM)
    return await _setup(hass, freezer, with_house=False, **room)


def _season(hass):
    return hass.states.get("sensor.house_season")


async def _outdoor(hass, freezer, value):
    hass.states.async_set(OUTDOOR, str(value), {"device_class": "temperature"})
    await _settle(hass, freezer)


async def test_season_from_outdoor_temperature_with_delay(hass, house, freezer) -> None:
    await _setup_computed(hass, freezer)
    # 10 °C outside, at home: heating, and the heat pump is turned on
    assert _season(hass).state == "heating"
    assert _season(hass).attributes["outdoor_temperature"] == 10.0
    assert hass.states.get(HEAT_PUMP).state == "on"
    assert _st(hass, TRV_LR) == ("heat", 21.0)

    # hot outside: cooling, but only after the 30 minute season change delay
    await _outdoor(hass, freezer, 31)
    assert _season(hass).state == "heating"
    assert _season(hass).attributes["next_season"] == "cooling"
    await _later(hass, freezer, 29 * 60)
    assert _season(hass).state == "heating"
    await _later(hass, freezer, 2 * 60)
    assert _season(hass).state == "cooling"
    assert _st(hass, AC) == ("cool", 25.0)
    assert _st(hass, TRV_LR)[0] == "off"
    assert hass.states.get(HEAT_PUMP).state == "off"  # no heating needed: off


async def test_season_hysteresis(hass, house, freezer) -> None:
    await _setup_computed(hass, freezer)
    assert _season(hass).state == "heating"
    # 18.5 °C is above the 18 °C heating threshold, but within the 1 °C hysteresis
    await _outdoor(hass, freezer, 18.5)
    await _later(hass, freezer, 31 * 60)
    assert _season(hass).state == "heating"
    await _outdoor(hass, freezer, 19.1)
    await _later(hass, freezer, 31 * 60)
    assert _season(hass).state == "comfort"
    assert _st(hass, TRV_LR)[0] == "off"


async def test_back_to_previous_season_cancels_the_change(hass, house, freezer) -> None:
    await _setup_computed(hass, freezer)
    await _outdoor(hass, freezer, 31)
    await _later(hass, freezer, 20 * 60)
    await _outdoor(hass, freezer, 10)  # a warm spell shorter than the delay
    await _later(hass, freezer, 20 * 60)
    assert _season(hass).state == "heating"
    assert _season(hass).attributes["next_season"] is None


async def test_indoor_thresholds_force_heating_and_cooling(hass, house, freezer) -> None:
    hass.states.async_set(OUTDOOR, "22", {"device_class": "temperature"})  # mild outside
    hass.states.async_set(REFERENCE, "20", {"device_class": "temperature"})  # cold inside
    await _setup_computed(hass, freezer)
    assert _season(hass).state == "heating"
    await _set(hass, freezer, REFERENCE, "29.5")  # hot inside
    await _later(hass, freezer, 31 * 60)
    assert _season(hass).state == "cooling"


async def _setup_reference_is_living_room(hass, freezer) -> None:
    """The House's reference sensor is the Living Room's own temperature sensor."""
    await _add(hass, "House", "house", {**HOUSE_FORM, "reference_entity": TEMP})
    await _setup(hass, freezer, with_house=False)


async def test_indoor_heating_runs_until_the_room_target(hass, house, freezer) -> None:
    hass.states.async_set(OUTDOOR, "22", {"device_class": "temperature"})  # mild outside
    hass.states.async_set(TEMP, "18", {"device_class": "temperature"})  # cold inside
    await _setup_reference_is_living_room(hass, freezer)
    assert _season(hass).state == "heating"
    assert _season(hass).attributes["started_by"] == "indoor"
    await _service(
        hass, freezer, "number", "set_value", "number.living_room_comfort_temperature", value=24
    )
    # 22.5 °C is past threshold + hysteresis (22), but the room's target is 24 °C
    await _set(hass, freezer, TEMP, "22.5")
    await _later(hass, freezer, 31 * 60)
    assert _season(hass).state == "heating"
    await _set(hass, freezer, TEMP, "24.2")
    await _later(hass, freezer, 31 * 60)
    assert _season(hass).state == "comfort"


async def test_indoor_cooling_runs_until_the_room_target(hass, house, freezer) -> None:
    hass.states.async_set(OUTDOOR, "22", {"device_class": "temperature"})
    hass.states.async_set(TEMP, "29.5", {"device_class": "temperature"})  # hot inside
    await _setup_reference_is_living_room(hass, freezer)
    assert _season(hass).state == "cooling"
    assert _st(hass, AC) == ("cool", 25.0)
    # 27 °C is below threshold - hysteresis (28), but the room cools to 25 °C
    await _set(hass, freezer, TEMP, "27")
    await _later(hass, freezer, 31 * 60)
    assert _season(hass).state == "cooling"
    await _set(hass, freezer, TEMP, "24.8")
    await _later(hass, freezer, 31 * 60)
    assert _season(hass).state == "comfort"


async def test_outdoor_heating_ends_with_hysteresis_not_room_target(hass, house, freezer) -> None:
    hass.states.async_set(TEMP, "20", {"device_class": "temperature"})
    await _setup_reference_is_living_room(hass, freezer)  # 10 °C outside: outdoor heating
    assert _season(hass).attributes["started_by"] == "outdoor"
    await _set(hass, freezer, TEMP, "22.5")
    await _outdoor(hass, freezer, 19.5)
    await _later(hass, freezer, 31 * 60)
    assert _season(hass).state == "comfort"


async def test_indoor_started_season_survives_a_restart(hass, house, freezer) -> None:
    mock_restore_cache_with_extra_data(
        hass,
        [
            (State("sensor.house_season", "heating", {"started_by": "indoor"}), {}),
            (
                State("number.living_room_comfort_temperature", "24"),
                {
                    "native_value": 24,
                    "native_min_value": 10,
                    "native_max_value": 28,
                    "native_step": 0.5,
                    "native_unit_of_measurement": "°C",
                },
            ),
        ],
    )
    hass.states.async_set(OUTDOOR, "22", {"device_class": "temperature"})
    hass.states.async_set(TEMP, "23", {"device_class": "temperature"})
    await _setup_reference_is_living_room(hass, freezer)
    await _later(hass, freezer, 61)
    assert _season(hass).state == "heating"
    assert _season(hass).attributes["next_season"] is None


async def test_season_thresholds_are_house_settings(hass, house, freezer) -> None:
    await _setup_computed(hass, freezer)
    await _service(
        hass,
        freezer,
        "number",
        "set_value",
        "number.house_heating_season_temperature",
        value=8,
    )
    await _later(hass, freezer, 31 * 60)
    assert _season(hass).state == "comfort"  # 10 °C is no longer heating weather


async def test_nobody_home_in_heating_weather_turns_everything_off(hass, house, freezer) -> None:
    hass.states.async_set(BATH_SCHEDULE, "on")
    await _setup_computed(hass, freezer)
    assert _st(hass, THERMO) == ("heat", 24.0)
    # leaving home acts at once, without the season change delay
    await _presence(hass, freezer, "away")
    assert _season(hass).state == "comfort"
    for e in (TRV_LR, TRV_DIN, BATH_TRV, FLOOR, THERMO):
        assert _st(hass, e)[0] == "off"
    # and coming home too
    await _presence(hass, freezer, "home")
    assert _season(hass).state == "heating"
    assert _st(hass, TRV_LR) == ("heat", 21.0)


async def test_frost_season_when_away_and_freezing(hass, house, freezer) -> None:
    _restore_presence(hass, "away")
    hass.states.async_set(OUTDOOR, "4", {"device_class": "temperature"})
    await _setup_computed(hass, freezer)
    assert _season(hass).state == "frost_protection"
    assert _st(hass, TRV_LR) == ("heat", 12.0)
    assert hass.states.get(HEAT_PUMP).state == "on"
    await _outdoor(hass, freezer, 5.5)  # within the hysteresis above 5 °C
    await _later(hass, freezer, 31 * 60)
    assert _season(hass).state == "frost_protection"


async def test_prepare_house_preheats_when_away_in_heating_weather(hass, house, freezer) -> None:
    _restore_presence(hass, "away")
    await _setup_computed(hass, freezer)
    assert _season(hass).state == "comfort"
    assert _st(hass, TRV_LR)[0] == "off"
    assert hass.states.get(HEAT_PUMP).state == "off"

    await _presence(hass, freezer, "arriving")
    assert _season(hass).attributes["preheat"] is True
    assert _st(hass, TRV_LR) == ("heat", 18.0)
    assert _status(hass) == "preheat"
    assert hass.states.get(HEAT_PUMP).state == "on"


async def test_computed_season_survives_a_restart(hass, house, freezer) -> None:
    mock_restore_cache_with_extra_data(hass, [(State("sensor.house_season", "heating"), {})])
    hass.states.async_set(OUTDOOR, "18.5", {"device_class": "temperature"})
    await _setup_computed(hass, freezer)
    # within the hysteresis of the restored heating season: no change
    assert _season(hass).state == "heating"
    assert _season(hass).attributes["next_season"] is None


async def test_season_waits_for_the_outdoor_sensor(hass, house, freezer) -> None:
    hass.states.async_set(OUTDOOR, "unavailable")
    await _setup_computed(hass, freezer)
    assert _season(hass).state == "waiting"
    assert _status(hass) == "waiting"
    await _outdoor(hass, freezer, 10)
    assert _season(hass).state == "heating"  # first value: at once
    # an unavailable sensor later holds the season
    await _outdoor(hass, freezer, "unavailable")
    await _later(hass, freezer, 31 * 60)
    assert _season(hass).state == "heating"


# ---- cooling -----------------------------------------------------------------


async def test_cooling_follows_schedule(hass, house, freezer) -> None:
    hass.states.async_set(SEASON, "Cooling")
    await _setup(hass, freezer)
    assert _st(hass, AC) == ("cool", 25.0)
    for e in (TRV_LR, TRV_DIN, BATH_TRV, FLOOR, THERMO):
        assert _st(hass, e)[0] == "off"
    await _set(hass, freezer, SCHEDULE, "off")
    assert _st(hass, AC)[0] == "off"
    assert _status(hass) == "off"


async def test_ac_command_order(hass, house, freezer) -> None:
    hass.states.async_set(SEASON, "Cooling")
    await _setup(hass, freezer)
    ac_calls = [(name, data) for name, data in house.calls if data["entity_id"] == AC]
    assert ac_calls == [
        ("set_hvac_mode", {"entity_id": AC, "hvac_mode": "cool"}),
        ("set_temperature", {"entity_id": AC, "temperature": 25.0}),
        ("set_fan_mode", {"entity_id": AC, "fan_mode": "auto"}),
    ]


async def _later(hass, freezer, seconds):
    """Let `seconds` pass in one step, then let the update cycle run."""
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    await _settle(hass, freezer)


def _ac_calls(house):
    return [name for name, data in house.calls if data["entity_id"] == AC]


async def test_ac_that_does_not_switch_is_retried_and_reported(hass, house, freezer) -> None:
    hass.states.async_set(SEASON, "Cooling")
    house.stuck.add(AC)
    await _setup(hass, freezer)
    response = hass.states.get("number.living_room_a_c_response_time")
    assert response.state == "60.0"
    assert _ac_calls(house) == ["set_hvac_mode"]  # no temperature for the wrong mode

    await _later(hass, freezer, 61)  # no report within the response time: second attempt
    assert _ac_calls(house) == ["set_hvac_mode"] * 2
    assert house.notes == []
    await _later(hass, freezer, 61)  # second attempt failed too: reported, and tried again
    assert _ac_calls(house) == ["set_hvac_mode"] * 3
    assert len(house.notes) == 1
    assert AC in house.notes[0]["message"]
    await _later(hass, freezer, 61)
    await _later(hass, freezer, 61)
    assert len(house.notes) == 1  # reported once per failure

    house.stuck.clear()
    await _later(hass, freezer, 61)
    assert _st(hass, AC) == ("cool", 25.0)
    assert hass.states.get(AC).attributes["fan_mode"] == "auto"


async def test_failure_reported_to_notify_entity(hass, house, freezer) -> None:
    """notify.igoran is an entity (a notify group helper), not a notify action."""
    sent = []

    async def send_message(call):
        sent.append(dict(call.data))

    hass.services.async_register("notify", "send_message", send_message)
    hass.states.async_set("notify.igoran", "unknown")
    hass.states.async_set(OUTDOOR, "31", {"device_class": "temperature"})  # cooling season

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"name": "House", **HOUSE_FORM, "notify_services": ["notify.igoran"]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["options"]["notify_services"] == ["igoran"]

    house.stuck.add(AC)
    await _setup(hass, freezer, with_house=False)
    await _later(hass, freezer, 61)
    await _later(hass, freezer, 61)
    assert len(sent) == 1
    assert sent[0]["entity_id"] == "notify.igoran"
    assert AC in sent[0]["message"]


async def test_ac_temperature_waits_for_the_slow_report(hass, house, freezer) -> None:
    """LG accepts the temperature but reports it only at its next cloud poll."""
    hass.states.async_set(SEASON, "Cooling")
    house.lagging.add(AC)
    await _setup(hass, freezer)
    assert _ac_calls(house) == ["set_hvac_mode", "set_temperature", "set_fan_mode"]
    # within the response time nothing is sent again, though the A/C still shows 24 °C
    await _later(hass, freezer, 30)
    assert _ac_calls(house) == ["set_hvac_mode", "set_temperature", "set_fan_mode"]
    # then it reports the temperature: no manual change, nothing more to send
    await _set(hass, freezer, AC, temperature=25.0)
    await _later(hass, freezer, 61)
    assert _ac_calls(house) == ["set_hvac_mode", "set_temperature", "set_fan_mode"]
    assert _attr(hass, "manual_target") is None
    assert _status(hass) == "comfort"


async def test_ac_temperature_resent_when_not_followed(hass, house, freezer) -> None:
    hass.states.async_set(SEASON, "Cooling")
    house.lagging.add(AC)  # e.g. refused while someone uses the LG app
    await _setup(hass, freezer)
    await _later(hass, freezer, 61)
    assert _ac_calls(house).count("set_temperature") == 2
    await _later(hass, freezer, 61)
    assert _ac_calls(house).count("set_temperature") == 3
    assert len(house.notes) == 1
    assert "cool 25" in house.notes[0]["message"]


async def test_hot_water_on_while_home_or_preparing(hass, house, freezer) -> None:
    await _add(hass, "House", "house", {**HOUSE_FORM, "hot_water_entity": HOT_WATER})
    await _setup(hass, freezer, with_house=False)
    # at home: on, then (once it reports on) the hot water temperature
    st = hass.states.get(HOT_WATER)
    assert (st.state, st.attributes["temperature"]) == ("heat_pump", 45.0)
    calls = [n for n, d in house.calls if n.startswith("hot_water.")]
    assert calls == ["hot_water.turn_on", "hot_water.set_temperature"]

    await _service(
        hass, freezer, "number", "set_value", "number.house_hot_water_temperature", value=50
    )
    assert hass.states.get(HOT_WATER).attributes["temperature"] == 50.0

    await _presence(hass, freezer, "away")  # nobody home: off, in any season
    assert hass.states.get(HOT_WATER).state == "off"
    await _presence(hass, freezer, "arriving")  # coming home: pre-heat the water
    assert hass.states.get(HOT_WATER).state == "heat_pump"


async def test_climate_hot_water_set_to_heat_and_off(hass, house, freezer) -> None:
    """A climate hot water device (e.g. a template over the heat pump) gets heat/off."""
    _climate(hass, "climate.hot_water", "off", 40, modes=("off", "heat"))
    await _add(hass, "House", "house", {**HOUSE_FORM, "hot_water_entity": "climate.hot_water"})
    await _setup(hass, freezer, with_house=False)
    st = hass.states.get("climate.hot_water")
    assert (st.state, st.attributes["temperature"]) == ("heat", 45.0)

    await _presence(hass, freezer, "away")  # nobody home: off
    assert hass.states.get("climate.hot_water").state == "off"
    calls = [n for n, d in house.calls if d.get("entity_id") == "climate.hot_water"]
    assert calls == ["set_hvac_mode", "set_temperature", "set_hvac_mode"]


async def test_cloud_commands_are_queued_with_a_pause(hass, house, freezer, monkeypatch) -> None:
    """LG ThinQ (a cloud integration) gets one command at a time with a pause between."""
    pauses = []

    async def fake_sleep(seconds):
        pauses.append(seconds)

    monkeypatch.setattr(command_queue, "sleep", fake_sleep)
    registry = er.async_get(hass)
    bed_ac = "climate.bedroom_air"
    for entity_id in (AC, bed_ac):  # register both A/Cs as LG ThinQ entities
        hass.states.async_remove(entity_id)
        entry = registry.async_get_or_create(
            "climate", "lg_thinq", entity_id, suggested_object_id=entity_id.split(".")[1]
        )
        assert entry.entity_id == entity_id
        _climate(
            hass,
            entity_id,
            "off",
            24,
            modes=("off", "cool", "heat", "dry"),
            fan_modes=["auto", "low"],
            fan_mode="low",
        )
    hass.states.async_set(SEASON, "Cooling")
    await _setup(hass, freezer)
    await _add(
        hass, "Bedroom", "room", {"heaters": [TRV_BED], "coolers": [bed_ac], "schedule": SCHEDULE}
    )
    await _settle(hass, freezer)
    assert _st(hass, AC) == ("cool", 25.0)
    assert _st(hass, bed_ac) == ("cool", 25.0)
    # 6 LG commands (mode, temperature, fan for each A/C). Each A/C's three go back to
    # back, so at least 4 waited; the Bedroom's first came > 5 s after the Living Room's.
    lg_calls = [d for n, d in house.calls if d.get("entity_id") in (AC, bed_ac)]
    assert len(lg_calls) == 6
    assert len(pauses) >= 4
    assert all(0 < p <= 5.0 for p in pauses)

    # with no pause set, commands still go one at a time, but without waiting
    await _service(
        hass, freezer, "number", "set_value", "number.house_cloud_command_pause", value=0
    )
    pauses.clear()
    await _set(hass, freezer, SEASON, "Comfort")
    assert _st(hass, AC)[0] == "off"
    assert pauses == []


async def test_climate_heat_pump_set_to_heat_and_off(hass, house, freezer) -> None:
    """A climate heat pump gets hvac_mode heat (not its last mode) and off."""
    _climate(hass, "climate.heat_pump", "cool", 45, modes=("off", "heat", "cool"))
    # as at a restart: the room exists before the House decides (no stray "off" first)
    await _add(hass, "Living Room", "room", ROOM_OPTIONS)
    await _add(hass, "House", "house", {**HOUSE_FORM, "heat_pump_entity": "climate.heat_pump"})
    await _settle(hass, freezer)
    assert hass.states.get("climate.heat_pump").state == "heat"  # cool counted as wrong

    await _outdoor(hass, freezer, 20)  # comfort weather
    await _later(hass, freezer, 31 * 60)
    assert _season(hass).state == "comfort"
    assert hass.states.get("climate.heat_pump").state == "off"
    calls = [d["hvac_mode"] for n, d in house.calls if d.get("entity_id") == "climate.heat_pump"]
    assert calls == ["heat", "off"]

    # switched on by hand while no heating is needed: off again
    await _set(hass, freezer, "climate.heat_pump", "heat")
    assert hass.states.get("climate.heat_pump").state == "off"


async def test_heat_pump_is_kept_on_and_checked(hass, house, freezer) -> None:
    house.stuck.add(HEAT_PUMP)  # LG: accepted, but not reported on yet
    await _setup_computed(hass, freezer)
    assert hass.states.get("number.house_heat_pump_response_time").state == "300.0"

    def pump_calls():
        return [c for c in house.calls if c[0] == "heat_pump.turn_on"]

    assert len(pump_calls()) == 1
    await _later(hass, freezer, 120)  # within the 5 minute response time
    assert len(pump_calls()) == 1
    await _later(hass, freezer, 200)
    assert len(pump_calls()) == 2
    assert house.notes == []
    await _later(hass, freezer, 310)
    assert len(pump_calls()) == 3
    assert len(house.notes) == 1
    assert HEAT_PUMP in house.notes[0]["message"]

    # it comes on; someone switches it off while heating is needed: on again at once
    house.stuck.clear()
    await _set(hass, freezer, HEAT_PUMP, "on")
    await _set(hass, freezer, HEAT_PUMP, "off")
    assert hass.states.get(HEAT_PUMP).state == "on"


async def test_slow_ac_does_not_hold_up_the_room(hass, house, freezer) -> None:
    hass.states.async_set(TEMP, "16.2", {"device_class": "temperature"})
    house.stuck.add(AC)  # it switches, but reports that only later
    await _setup(hass, freezer, has_bathroom=False)
    await _service(hass, freezer, "select", "select_option", BOOST_SELECT, option="coolers")
    # radiators set at once; the A/C got its mode command and is given time
    assert _st(hass, TRV_LR) == ("heat", 21.0)
    assert _ac_calls(house) == ["set_hvac_mode"]

    # 40 s later the A/C reports heat, still with its old setpoint: not a manual change
    await _later(hass, freezer, 40)
    await _set(hass, freezer, AC, "heat")
    assert _ac_calls(house) == ["set_hvac_mode", "set_temperature", "set_fan_mode"]
    assert _st(hass, AC) == ("heat", 21.0)
    assert _attr(hass, "manual_target") is None
    assert house.notes == []


async def test_cooling_needs_room_in_use_and_someone_home(hass, house, freezer) -> None:
    hass.states.async_set(SEASON, "Cooling")
    await _setup(hass, freezer)
    await _service(hass, freezer, "switch", "turn_off", "switch.living_room_in_use")
    assert _st(hass, AC)[0] == "off"
    await _service(hass, freezer, "switch", "turn_on", "switch.living_room_in_use")
    await _presence(hass, freezer, "away")
    assert _st(hass, AC)[0] == "off"
    # pre-cool before arrival
    await _presence(hass, freezer, "arriving")
    assert _st(hass, AC) == ("cool", 25.0)


async def test_kid_sets_ac_to_18(hass, house, freezer) -> None:
    hass.states.async_set(SEASON, "Cooling")
    await _setup(hass, freezer)
    # 18 °C on the remote -> clamped to 22
    await _set(hass, freezer, AC, temperature=18)
    assert _st(hass, AC) == ("cool", 22.0)
    assert _status(hass) == "manual"
    # a reasonable change is adopted as-is
    await _set(hass, freezer, AC, temperature=23.5)
    assert _st(hass, AC) == ("cool", 23.5)
    # schedule ends -> A/C off; next period starts without the manual target
    await _set(hass, freezer, SCHEDULE, "off")
    assert _st(hass, AC)[0] == "off"
    await _set(hass, freezer, SCHEDULE, "on")
    assert _st(hass, AC) == ("cool", 25.0)


async def test_ac_turned_on_in_heating_is_reverted(hass, house, freezer) -> None:
    await _setup(hass, freezer)
    await _set(hass, freezer, AC, "cool", temperature=18)
    assert _st(hass, AC)[0] == "off"


# ---- drying ------------------------------------------------------------------


async def test_drying_in_comfort_season(hass, house, freezer) -> None:
    hass.states.async_set(SEASON, "Comfort")
    hass.states.async_set(HUMIDITY, "70", {"device_class": "humidity"})
    await _setup(hass, freezer)
    assert _st(hass, AC)[0] == "dry"
    assert hass.states.get(AC).attributes["fan_mode"] == "auto"
    assert _status(hass) == "drying"
    # keeps drying until humidity is below threshold - hysteresis (65 - 5)
    await _set(hass, freezer, HUMIDITY, "62")
    assert _st(hass, AC)[0] == "dry"
    await _set(hass, freezer, HUMIDITY, "60")
    assert _st(hass, AC)[0] == "off"
    assert _status(hass) == "off"


async def test_drying_allowed_in_frost_protection_but_not_while_heating(
    hass, house, freezer
) -> None:
    hass.states.async_set(HUMIDITY, "70", {"device_class": "humidity"})
    await _setup(hass, freezer)
    assert _st(hass, AC)[0] == "off"
    await _service(hass, freezer, "switch", "turn_off", "switch.living_room_in_use")
    assert _st(hass, AC)[0] == "dry"
    assert _st(hass, TRV_LR) == ("heat", 12.0)
    assert _status(hass) == "frost_protection"
    assert _attr(hass, "drying") is True


async def test_no_drying_while_cooling(hass, house, freezer) -> None:
    hass.states.async_set(SEASON, "Cooling")
    hass.states.async_set(HUMIDITY, "80", {"device_class": "humidity"})
    await _setup(hass, freezer)
    assert _st(hass, AC) == ("cool", 25.0)
    await _set(hass, freezer, SCHEDULE, "off")
    assert _st(hass, AC)[0] == "dry"


async def test_drying_threshold_on_house_and_humidity_from_devices(hass, house, freezer) -> None:
    hass.states.async_set(SEASON, "Comfort")
    _climate(hass, TRV_LR, "off", 15, current_humidity=58)
    _climate(hass, TRV_DIN, "off", 15, current_humidity=62)
    await _setup(hass, freezer, humidity_sensor=None)
    assert _attr(hass, "humidity") == 60.0
    assert _st(hass, AC)[0] == "off"
    await _service(
        hass, freezer, "number", "set_value", "number.house_drying_humidity_threshold", value=55
    )
    assert _st(hass, AC)[0] == "dry"


# ---- manual changes, override, restart ---------------------------------------


async def test_block_policy(hass, house, freezer) -> None:
    await _setup(hass, freezer, manual_policy="block")
    await _set(hass, freezer, TRV_LR, "heat", temperature=26)
    assert _st(hass, TRV_LR) == ("heat", 21.0)


async def test_follow_heating_applies_to_whole_room(hass, house, freezer) -> None:
    hass.states.async_set(TEMP, "22.5", {"device_class": "temperature"})
    await _setup(hass, freezer)
    await _set(hass, freezer, TRV_LR, temperature=23)
    for e in (TRV_LR, TRV_DIN):
        assert _st(hass, e) == ("heat", 23.0)
    # bathroom follows the room target outside its schedule
    assert _st(hass, BATH_TRV) == ("heat", 23.0)


async def test_manual_target_dropped_when_schedule_ends(hass, house, freezer) -> None:
    await _setup(hass, freezer)
    await _set(hass, freezer, TRV_LR, temperature=22)
    assert _st(hass, TRV_DIN) == ("heat", 22.0)
    # straight to eco on the same update, not one cycle later
    await _set(hass, freezer, SCHEDULE, "off")
    for e in (TRV_LR, TRV_DIN):
        assert _st(hass, e) == ("heat", 19.0)
    assert _status(hass) == "eco"


async def test_resume_automatic_button(hass, house, freezer) -> None:
    hass.states.async_set(TEMP, "22.5", {"device_class": "temperature"})
    await _setup(hass, freezer)
    button = "button.living_room_resume_automatic"
    await _set(hass, freezer, TRV_LR, temperature=23)
    await _set(hass, freezer, TRV_DIN, "off")
    assert _status(hass) == "manual"
    assert _st(hass, TRV_DIN)[0] == "off"

    await _service(hass, freezer, "button", "press", button)
    for e in (TRV_LR, TRV_DIN):
        assert _st(hass, e) == ("heat", 21.0)
    assert _status(hass) == "comfort"

    # ends an override as well
    await _service(hass, freezer, "switch", "turn_on", "switch.living_room_override")
    assert _st(hass, TRV_LR) == ("heat", 22.0)
    await _service(hass, freezer, "button", "press", button)
    assert hass.states.get("switch.living_room_override").state == "off"
    assert _st(hass, TRV_LR) == ("heat", 21.0)


# ---- room thermostat (dial) ------------------------------------------------------

THERMOSTAT = "climate.living_room"


async def test_thermostat_shows_the_room(hass, house, freezer) -> None:
    await _setup(hass, freezer)
    st = hass.states.get(THERMOSTAT)
    assert st.state == "heat"
    assert st.attributes["hvac_modes"] == ["heat"]
    assert st.attributes["hvac_action"] == "heating"  # 20.5 below 21
    assert st.attributes["temperature"] == 21.0
    assert st.attributes["current_temperature"] == 20.5
    assert st.attributes["current_humidity"] == 50.0
    assert (st.attributes["min_temp"], st.attributes["max_temp"]) == (16.0, 24.0)
    assert st.attributes["status"] == "comfort"

    await _set(hass, freezer, TEMP, "21.2")
    assert hass.states.get(THERMOSTAT).attributes["hvac_action"] == "idle"

    await _set(hass, freezer, SEASON, "Comfort")
    st = hass.states.get(THERMOSTAT)
    assert st.state == "off"
    assert st.attributes.get("temperature") is None
    assert st.attributes["hvac_action"] == "off"

    await _set(hass, freezer, HUMIDITY, "80")  # drying with the A/C
    assert hass.states.get(THERMOSTAT).state == "dry"

    await _presence(hass, freezer, "away")
    await _set(hass, freezer, SEASON, "Cooling")
    await _presence(hass, freezer, "home")
    st = hass.states.get(THERMOSTAT)
    assert (st.state, st.attributes["temperature"]) == ("cool", 25.0)
    assert (st.attributes["min_temp"], st.attributes["max_temp"]) == (22.0, 28.0)


def test_thermostat_native_temperature_names() -> None:
    """HA 2026.11 reads native_*; the old names are only provided to older versions."""
    old_ha = not hasattr(ClimateEntity, "native_temperature_unit")
    for prop in ("temperature_unit", "current_temperature", "target_temperature"):
        assert f"native_{prop}" in vars(RoomThermostat)
        assert (prop in vars(RoomThermostat)) is old_ha
    assert "_attr_temperature_unit" not in vars(RoomThermostat)


async def test_thermostat_dial_sets_a_manual_target(hass, house, freezer) -> None:
    await _setup(hass, freezer)
    await _service(hass, freezer, "climate", "set_temperature", THERMOSTAT, temperature=22.5)
    for e in (TRV_LR, TRV_DIN, BATH_TRV):
        assert _st(hass, e) == ("heat", 22.5)
    assert _status(hass) == "manual"
    assert hass.states.get(THERMOSTAT).attributes["temperature"] == 22.5

    # until the schedule changes
    await _set(hass, freezer, SCHEDULE, "off")
    assert _st(hass, TRV_LR) == ("heat", 19.0)
    assert hass.states.get(THERMOSTAT).attributes["temperature"] == 19.0
    assert _status(hass) == "eco"


async def test_thermostat_dial_ends_an_override(hass, house, freezer) -> None:
    await _setup(hass, freezer)
    await _service(hass, freezer, "switch", "turn_on", "switch.living_room_override")
    assert _st(hass, TRV_LR) == ("heat", 22.0)
    await _service(hass, freezer, "climate", "set_temperature", THERMOSTAT, temperature=20)
    assert hass.states.get("switch.living_room_override").state == "off"
    assert _st(hass, TRV_LR) == ("heat", 20.0)
    assert _status(hass) == "manual"


async def test_thermostat_dial_in_cooling(hass, house, freezer) -> None:
    hass.states.async_set(SEASON, "Cooling")
    await _setup(hass, freezer)
    assert _st(hass, AC) == ("cool", 25.0)
    await _service(hass, freezer, "climate", "set_temperature", THERMOSTAT, temperature=23.5)
    assert _st(hass, AC) == ("cool", 23.5)
    assert _status(hass) == "manual"


async def test_thermostat_dial_only_while_heating_or_cooling(hass, house, freezer) -> None:
    hass.states.async_set(SEASON, "Frost protection")
    await _setup(hass, freezer)
    st = hass.states.get(THERMOSTAT)
    assert (st.state, st.attributes["temperature"]) == ("heat", 12.0)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            "climate",
            "set_temperature",
            {"entity_id": THERMOSTAT, "temperature": 20},
            blocking=True,
        )
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            "climate", "set_hvac_mode", {"entity_id": THERMOSTAT, "hvac_mode": "off"}, blocking=True
        )
    await _settle(hass, freezer)
    assert _st(hass, TRV_LR) == ("heat", 12.0)


AUTOMATIC = "switch.house_automatic_control"


async def test_automatic_control_off_leaves_devices_as_they_are(hass, house, freezer) -> None:
    await _setup(hass, freezer)
    assert hass.states.get(AUTOMATIC).state == "on"
    await _service(hass, freezer, "switch", "turn_off", AUTOMATIC)
    sent = len(house.calls)
    assert _status(hass) == "paused"
    assert _status(hass, "sensor.living_room_bathroom_status") == "paused"

    # the schedule ends and someone turns a radiator up: nothing is sent, nothing adopted
    await _set(hass, freezer, SCHEDULE, "off")
    await _set(hass, freezer, TRV_LR, temperature=25)
    await _later(hass, freezer, 61)
    assert house.calls[sent:] == []
    assert _st(hass, TRV_LR) == ("heat", 25)
    assert _st(hass, TRV_DIN) == ("heat", 21.0)
    assert _st(hass, THERMO) == ("heat", 21.0)

    # back on: follows the current situation (eco, schedule off), the hand change dropped
    await _service(hass, freezer, "switch", "turn_on", AUTOMATIC)
    for e in (TRV_LR, TRV_DIN):
        assert _st(hass, e) == ("heat", 19.0)
    assert _st(hass, THERMO) == ("heat", 19.0)
    assert _status(hass) == "eco"
    assert _attr(hass, "manual_target") is None


async def test_automatic_control_off_leaves_heat_pump_and_hot_water(hass, house, freezer) -> None:
    await _add(hass, "House", "house", {**HOUSE_FORM, "hot_water_entity": HOT_WATER})
    await _setup(hass, freezer, with_house=False)
    assert hass.states.get(HEAT_PUMP).state == "on"
    assert hass.states.get(HOT_WATER).state == "heat_pump"
    await _service(hass, freezer, "switch", "turn_off", AUTOMATIC)

    await _presence(hass, freezer, "away")  # would switch hot water and heating off
    await _later(hass, freezer, 61)
    assert hass.states.get(HEAT_PUMP).state == "on"
    assert hass.states.get(HOT_WATER).state == "heat_pump"
    assert _season(hass).state == "comfort"  # still worked out, just not acted on

    await _service(hass, freezer, "switch", "turn_on", AUTOMATIC)
    assert hass.states.get(HEAT_PUMP).state == "off"
    assert hass.states.get(HOT_WATER).state == "off"


async def test_automatic_control_off_survives_a_restart(hass, house, freezer) -> None:
    mock_restore_cache_with_extra_data(hass, [(State(AUTOMATIC, "off"), {})])
    await _setup(hass, freezer)
    assert hass.states.get(AUTOMATIC).state == "off"
    assert house.calls == []
    assert _status(hass) == "paused"


async def test_radiator_turned_off_manually_is_respected(hass, house, freezer) -> None:
    await _setup(hass, freezer)
    await _set(hass, freezer, TRV_DIN, "off")
    assert _st(hass, TRV_DIN)[0] == "off"
    assert _st(hass, TRV_LR) == ("heat", 21.0)


async def test_override_expires(hass, house, freezer) -> None:
    await _setup(hass, freezer)
    await _service(
        hass, freezer, "number", "set_value", "number.living_room_override_duration", value=30
    )
    await _service(hass, freezer, "switch", "turn_on", "switch.living_room_override")
    assert _st(hass, TRV_LR) == ("heat", 22.0)
    freezer.tick(timedelta(minutes=31))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    await _settle(hass, freezer)
    assert hass.states.get("switch.living_room_override").state == "off"
    assert _st(hass, TRV_LR) == ("heat", 21.0)


async def test_override_is_refused_while_away(hass, house, freezer) -> None:
    """Nobody home: frost protection, where an override does nothing."""
    override = "switch.living_room_override"
    await _setup(hass, freezer)
    await _presence(hass, freezer, "away")
    assert _status(hass) == "frost_protection"
    for service in ("turn_on", "toggle"):
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                "switch", service, {"entity_id": override}, blocking=True
            )
    assert hass.states.get(override).state == "off"
    await _settle(hass, freezer)
    assert _st(hass, TRV_LR) == ("heat", 12.0)

    # allowed again at once when somebody is home
    await _presence(hass, freezer, "home")
    await _service(hass, freezer, "switch", "turn_on", override)
    assert _st(hass, TRV_LR) == ("heat", 22.0)

    # one already running ends when everybody leaves
    await _presence(hass, freezer, "away")
    assert hass.states.get(override).state == "off"
    assert _st(hass, TRV_LR) == ("heat", 12.0)


@pytest.mark.parametrize("leaving", ["out", "away"])
async def test_leaving_resumes_automatic(hass, house, freezer, leaving) -> None:
    """Out or Away: every room drops what was set by hand, as with Resume automatic."""
    override, bath_on = "switch.living_room_override", "switch.living_room_bathroom_heating_on"
    await _setup(hass, freezer, manual_policy="manual")
    await _set(hass, freezer, TRV_LR, temperature=25)  # manual control
    await _service(hass, freezer, "switch", "turn_on", override)
    await _service(hass, freezer, "switch", "turn_on", bath_on)
    await _presence(hass, freezer, leaving)
    assert hass.states.get(override).state == "off"
    assert hass.states.get(bath_on).state == "off"
    assert _attr(hass, "manual_control") == []
    expected = 19.0 if leaving == "out" else 12.0
    assert _st(hass, TRV_LR) == ("heat", expected)

    # coming home or arriving leaves them alone
    await _presence(hass, freezer, "home")
    await _service(hass, freezer, "switch", "turn_on", override)
    await _presence(hass, freezer, "arriving")
    await _presence(hass, freezer, "home")
    assert hass.states.get(override).state == "on"


async def test_own_command_echo_is_not_manual(hass, house, freezer) -> None:
    """A device reporting our command back must never become a manual target."""
    await _setup(hass, freezer)
    assert _attr(hass, "manual_target") is None


async def test_restore_after_restart(hass, house, freezer) -> None:
    future = (dt_util.utcnow() + timedelta(hours=1)).isoformat()
    mock_restore_cache_with_extra_data(
        hass,
        [
            (State("switch.living_room_override", "on", {"until": future}), {}),
            (State("switch.living_room_in_use", "on"), {}),
            (
                State("number.living_room_override_temperature", "23.5"),
                {
                    "native_value": 23.5,
                    "native_min_value": 10,
                    "native_max_value": 32,
                    "native_step": 0.5,
                    "native_unit_of_measurement": "°C",
                },
            ),
        ],
    )
    hass.states.async_set(TEMP, "23.0", {"device_class": "temperature"})
    await _setup(hass, freezer)
    assert hass.states.get("switch.living_room_override").state == "on"
    assert _st(hass, TRV_LR) == ("heat", 23.5)


# ---- Manual control policy ----------------------------------------------------------


async def test_manual_control_leaves_a_device_alone_until_the_schedule_changes(
    hass, house, freezer
) -> None:
    await _setup(hass, freezer, manual_policy="manual")
    assert _st(hass, TRV_LR) == ("heat", 21.0)
    await _set(hass, freezer, TRV_LR, temperature=25)  # someone turns the head up
    await _settle(hass, freezer, seconds=61)
    assert _st(hass, TRV_LR) == ("heat", 25.0)  # left alone
    assert _st(hass, TRV_DIN) == ("heat", 21.0)  # the other head stays automatic
    assert hass.states.get("sensor.living_room_target_temperature").state == "21.0"
    assert _status(hass) == "manual_control"
    attrs = hass.states.get("sensor.living_room_target_temperature").attributes
    assert attrs["manual_control"] == [TRV_LR]
    assert _st(hass, THERMO) == ("heat", 25.0)  # the pump follows what was set by hand
    await _set(hass, freezer, SCHEDULE, "off")  # next schedule change: automatic again
    assert _st(hass, TRV_LR) == ("heat", 19.0)
    assert _status(hass) == "eco"


async def test_manual_control_device_turned_on_until_the_situation_changes(
    hass, house, freezer
) -> None:
    await _setup(hass, freezer, manual_policy="manual")
    assert _st(hass, AC)[0] == "off"
    await _set(hass, freezer, AC, "heat", temperature=26)  # A/C switched on with its remote
    await _settle(hass, freezer, seconds=61)
    assert _st(hass, AC) == ("heat", 26.0)
    assert _status(hass) == "manual_control"
    await _service(hass, freezer, "switch", "turn_off", "switch.living_room_in_use")
    assert _st(hass, AC)[0] == "off"  # In use changed: back to automatic
    assert _status(hass) == "frost_protection"


async def test_manual_control_device_turned_off_by_hand(hass, house, freezer) -> None:
    await _setup(hass, freezer, manual_policy="manual")
    await _set(hass, freezer, TRV_DIN, "off")
    await _settle(hass, freezer, seconds=61)
    assert _st(hass, TRV_DIN)[0] == "off"
    assert _st(hass, TRV_LR) == ("heat", 21.0)
    await _service(hass, freezer, "button", "press", "button.living_room_resume_automatic")
    assert _st(hass, TRV_DIN) == ("heat", 21.0)
    assert _status(hass) == "comfort"


async def test_manual_control_bathroom_separately(hass, house, freezer) -> None:
    await _setup(hass, freezer, manual_policy="manual")
    await _set(hass, freezer, BATH_TRV, temperature=26)
    await _settle(hass, freezer, seconds=61)
    assert _st(hass, BATH_TRV) == ("heat", 26.0)
    assert _status(hass, "sensor.living_room_bathroom_status") == "manual_control"
    assert _status(hass) == "comfort"  # the room is not affected
    await _set(hass, freezer, BATH_SCHEDULE, "on")  # bathroom schedule change
    assert _st(hass, BATH_TRV) == ("heat", 24.0)
    assert _status(hass, "sensor.living_room_bathroom_status") == "bath_period"


async def test_manual_control_heat_pump_follows_a_radiator_on_by_hand(hass, house, freezer) -> None:
    hass.states.async_set(OUTDOOR, "20", {"device_class": "temperature"})  # comfort weather
    await _setup_computed(hass, freezer, manual_policy="manual")
    assert _st(hass, TRV_LR)[0] == "off"
    assert hass.states.get(HEAT_PUMP).state == "off"
    await _set(hass, freezer, TRV_LR, "heat", temperature=22)
    await _settle(hass, freezer, seconds=61)
    assert _st(hass, TRV_LR) == ("heat", 22.0)
    assert hass.states.get(HEAT_PUMP).state == "on"
    await _set(hass, freezer, TRV_LR, "off")  # still under manual control: switched off
    assert hass.states.get(HEAT_PUMP).state == "off"


async def test_follow_policy_still_reverts_a_device_turned_on(hass, house, freezer) -> None:
    await _setup(hass, freezer)  # Follow
    await _set(hass, freezer, AC, "heat", temperature=26)
    await _settle(hass, freezer, seconds=61)
    assert _st(hass, AC)[0] == "off"


async def test_manual_control_floor_heating_turned_on_without_a_boost(hass, house, freezer) -> None:
    await _setup(hass, freezer, manual_policy="manual", room_floor=ROOM_FLOOR)
    assert _status(hass) == "comfort"  # no boost needed
    assert _st(hass, ROOM_FLOOR)[0] == "off"
    await _set(hass, freezer, ROOM_FLOOR, "heat", temperature=28)  # on at its thermostat
    await _settle(hass, freezer, seconds=61)
    assert _st(hass, ROOM_FLOOR) == ("heat", 28.0)
    assert _status(hass) == "manual_control"
    assert _st(hass, TRV_LR) == ("heat", 21.0)  # radiators stay automatic
    await _set(hass, freezer, SCHEDULE, "off")
    assert _st(hass, ROOM_FLOOR)[0] == "off"


async def test_raising_the_drying_threshold_stops_drying(hass, house, freezer) -> None:
    hass.states.async_set(SEASON, "Comfort")
    hass.states.async_set(HUMIDITY, "67", {"device_class": "humidity"})
    await _setup(hass, freezer)
    assert _st(hass, AC)[0] == "dry"  # 67 % > 65 %
    await _service(
        hass,
        freezer,
        "number",
        "set_value",
        "number.house_drying_humidity_threshold",
        value=75,
    )
    assert _st(hass, AC)[0] == "off"  # 67 % <= 75 - 5 %
    assert _status(hass) == "off"
    await _settle(hass, freezer, seconds=61)
    assert _st(hass, AC)[0] == "off"


async def test_raised_drying_threshold_applies_inside_the_hysteresis(hass, house, freezer) -> None:
    """The 2026-11-12 case: drying at 71 % after the threshold went from 65 to 75 %."""
    hass.states.async_set(SEASON, "Comfort")
    hass.states.async_set(HUMIDITY, "71.4", {"device_class": "humidity"})
    await _setup(hass, freezer)
    assert _st(hass, AC)[0] == "dry"  # 71.4 % > 65 %
    await _service(
        hass,
        freezer,
        "number",
        "set_value",
        "number.house_drying_humidity_threshold",
        value=75,
    )
    assert _st(hass, AC)[0] == "off"  # 71.4 % is not above 75 %, although above 75 - 5 %
    await _settle(hass, freezer, seconds=61)
    assert _st(hass, AC)[0] == "off"

    # The hysteresis itself is unchanged: above 75 % it dries, and it keeps going until 70 %.
    await _set(hass, freezer, HUMIDITY, "76")
    assert _st(hass, AC)[0] == "dry"
    await _set(hass, freezer, HUMIDITY, "72")
    assert _st(hass, AC)[0] == "dry"
    await _set(hass, freezer, HUMIDITY, "70")
    assert _st(hass, AC)[0] == "off"


async def test_drying_continues_when_the_new_threshold_is_still_exceeded(
    hass, house, freezer
) -> None:
    hass.states.async_set(SEASON, "Comfort")
    hass.states.async_set(HUMIDITY, "80", {"device_class": "humidity"})
    await _setup(hass, freezer)
    assert _st(hass, AC)[0] == "dry"
    await _service(
        hass,
        freezer,
        "number",
        "set_value",
        "number.house_drying_humidity_threshold",
        value=75,
    )
    assert _st(hass, AC)[0] == "dry"  # 80 % > 75 %


# ---- Heat pump weather compensation -----------------------------------------------

CURVE_COLD = "number.house_heat_pump_outlet_at_0_degc"
CURVE_MILD = "number.house_heat_pump_outlet_at_15_degc"


async def _setup_climate_heat_pump(hass, freezer, temp=25):
    _climate(hass, "climate.heat_pump", "off", temp)  # 5–30 °C in 0.5 °C steps
    await _add(hass, "Living Room", "room", ROOM_OPTIONS)
    await _add(hass, "House", "house", {**HOUSE_FORM, "heat_pump_entity": "climate.heat_pump"})
    await _settle(hass, freezer)


def _pump_temps(house) -> list[float]:
    return [
        d["temperature"]
        for name, d in house.calls
        if d.get("entity_id") == "climate.heat_pump" and "temperature" in d
    ]


async def test_heat_pump_outlet_follows_the_outdoor_temperature(hass, house, freezer) -> None:
    await _setup_climate_heat_pump(hass, freezer)
    # off until both points are set: the heat pump keeps its own setpoint
    assert hass.states.get(CURVE_COLD).state == "0.0"
    assert _st(hass, "climate.heat_pump") == ("heat", 25)
    assert _pump_temps(house) == []

    await _number(hass, freezer, CURVE_COLD, 28)
    await _number(hass, freezer, CURVE_MILD, 20)
    # 10 °C outside: 28 − 8 × 10/15 = 22.67, rounded to the 0.5 °C step
    assert _st(hass, "climate.heat_pump") == ("heat", 22.5)
    assert _season(hass).attributes["heat_pump_setpoint"] == 22.5

    await _outdoor(hass, freezer, 4)  # 25.87
    assert _st(hass, "climate.heat_pump")[1] == 26.0
    await _outdoor(hass, freezer, 4.2)  # 25.76: within ¾ step, not sent again
    assert _pump_temps(house) == [22.5, 26.0]


AWAY_COLD = "number.house_heat_pump_outlet_away_at_0_degc"
AWAY_MILD = "number.house_heat_pump_outlet_away_at_15_degc"


async def test_heat_pump_outlet_away_curve(hass, house, freezer) -> None:
    """Nobody home, rooms at frost protection: the lower away curve (not when preparing)."""
    await _setup_climate_heat_pump(hass, freezer)
    await _number(hass, freezer, CURVE_COLD, 28)
    await _number(hass, freezer, CURVE_MILD, 20)
    await _outdoor(hass, freezer, 4)  # home curve: 25.87
    assert _st(hass, "climate.heat_pump") == ("heat", 26.0)

    await _presence(hass, freezer, "away")  # 4 °C outside, nobody home: frost protection
    assert _season(hass).state == "frost_protection"
    assert _st(hass, TRV_LR) == ("heat", 12.0)
    # no away curve set: the home curve goes on
    assert _st(hass, "climate.heat_pump") == ("heat", 26.0)
    assert _season(hass).attributes["heat_pump_curve"] == "home"

    await _number(hass, freezer, AWAY_COLD, 18)
    await _number(hass, freezer, AWAY_MILD, 14)
    # 18 − 4 × 4/15 = 16.93
    assert _st(hass, "climate.heat_pump") == ("heat", 17.0)
    assert _season(hass).attributes["heat_pump_curve"] == "away"
    assert _season(hass).attributes["heat_pump_setpoint"] == 17.0

    await _presence(hass, freezer, "arriving")  # warming up for arrival: the home curve
    assert _st(hass, "climate.heat_pump") == ("heat", 26.0)
    await _presence(hass, freezer, "away")
    assert _st(hass, "climate.heat_pump") == ("heat", 17.0)
    await _presence(hass, freezer, "home")
    assert _season(hass).state == "heating"
    assert _st(hass, "climate.heat_pump") == ("heat", 26.0)
    assert _season(hass).attributes["heat_pump_curve"] == "home"


async def test_heat_pump_outlet_is_flat_beyond_the_points_and_within_limits(
    hass, house, freezer
) -> None:
    await _setup_climate_heat_pump(hass, freezer)
    await _number(hass, freezer, CURVE_COLD, 40)
    await _number(hass, freezer, CURVE_MILD, 24)
    await _outdoor(hass, freezer, -8)  # flat below 0 °C: 40, but the heat pump stops at 30
    assert _st(hass, "climate.heat_pump") == ("heat", 30.0)


async def test_heat_pump_outlet_without_outdoor_reading_is_kept(hass, house, freezer) -> None:
    await _setup_climate_heat_pump(hass, freezer)
    await _number(hass, freezer, CURVE_COLD, 28)
    await _number(hass, freezer, CURVE_MILD, 20)
    await _set(hass, freezer, OUTDOOR, "unavailable")
    await _later(hass, freezer, 120)
    assert _st(hass, "climate.heat_pump") == ("heat", 22.5)


async def test_no_outlet_numbers_without_an_outdoor_sensor(hass, house, freezer) -> None:
    await _add(hass, "House", "house", {**HOUSE_OPTIONS, "heat_pump_entity": HEAT_PUMP})
    assert hass.states.get(CURVE_COLD) is None
    assert hass.states.get("number.house_heat_pump_response_time") is not None
