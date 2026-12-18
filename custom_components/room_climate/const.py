"""Constants for the Room Climate integration."""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "room_climate"

# ---- Config entry types (stored in entry.data) --------------------------
CONF_ENTRY_TYPE: Final = "type"
TYPE_HOUSE: Final = "house"
TYPE_ROOM: Final = "room"

# ---- House options ------------------------------------------------------
# Before 2.0 presence came from these two entities; now from the House Presence select.
# Still read once, for its first value after the upgrade.
CONF_AT_HOME: Final = "at_home_entity"
CONF_OUTDOOR: Final = "outdoor_entity"  # outdoor temperature: the season is computed from it
CONF_REFERENCE: Final = "reference_entity"  # indoor temperature that can force heat/cool
CONF_HEAT_PUMP: Final = "heat_pump_entity"  # heating while heating is needed, else off
CONF_HOT_WATER: Final = "hot_water_entity"  # on while someone is home (or prepare house)
CONF_PREPARE: Final = "prepare_entity"
CONF_NOTIFY: Final = "notify_services"
# Before 0.4: the season came from this entity. Still read while no outdoor sensor is set.
CONF_SEASON: Final = "season_entity"

# ---- Room options -------------------------------------------------------
CONF_HEATERS: Final = "heaters"
CONF_COOLERS: Final = "coolers"
CONF_FLOOR_THERMOSTAT: Final = "floor_thermostat"
CONF_ROOM_FLOOR: Final = "room_floor"  # floor heating of the room itself (from 1.2)
CONF_SCHEDULE: Final = "schedule"
CONF_TEMP_SENSOR: Final = "temperature_sensor"
CONF_HUMIDITY_SENSOR: Final = "humidity_sensor"
CONF_MANUAL_POLICY: Final = "manual_policy"
CONF_HEAT_MIN: Final = "manual_heat_min"
CONF_HEAT_MAX: Final = "manual_heat_max"
CONF_COOL_MIN: Final = "manual_cool_min"
CONF_COOL_MAX: Final = "manual_cool_max"
CONF_HAS_BATHROOM: Final = "has_bathroom"
CONF_BATH_HEATERS: Final = "bath_heaters"
CONF_BATH_FLOOR: Final = "bath_floor"
CONF_BATH_SCHEDULE: Final = "bath_schedule"

BOOST_NONE: Final = "none"  # no extra devices (radiators follow the room on their own)
BOOST_COOLERS: Final = "coolers"  # run the A/C in heat mode
BOOST_FLOOR: Final = "floor"  # floor heating on (from 1.2)
BOOST_COOLERS_FLOOR: Final = "coolers_floor"
# What each boost method uses, in the order the select offers them. Radiators are no
# boost method since 1.4: their setpoint follows the room difference all the time.
BOOST_PARTS: Final = {
    BOOST_NONE: frozenset(),
    BOOST_COOLERS: frozenset({"coolers"}),
    BOOST_FLOOR: frozenset({"floor"}),
    BOOST_COOLERS_FLOOR: frozenset({"coolers", "floor"}),
}
# Methods stored before 1.4 (they included the radiators): what they use now.
LEGACY_BOOST_METHODS: Final = {
    "heaters": BOOST_NONE,
    "both": BOOST_COOLERS,
    "heaters_floor": BOOST_FLOOR,
    "all": BOOST_COOLERS_FLOOR,
}

POLICY_FOLLOW: Final = "follow"
POLICY_BLOCK: Final = "block"
POLICY_MANUAL: Final = "manual"  # leave a device changed by hand alone until the period ends

DEFAULT_HEAT_MIN: Final = 16.0
DEFAULT_HEAT_MAX: Final = 24.0
DEFAULT_COOL_MIN: Final = 22.0
DEFAULT_COOL_MAX: Final = 28.0

# Entity domains accepted as a schedule: state "on" means inside a period.
SCHEDULE_DOMAINS: Final = ["schedule", "input_boolean", "binary_sensor"]

# ---- HVAC season --------------------------------------------------------
SEASON_HEAT: Final = "heating"
SEASON_COOL: Final = "cooling"
SEASON_FROST: Final = "frost_protection"
SEASON_COMFORT: Final = "comfort"

# States of the season entity (compared lower-case, stripped)
SEASON_MAP: Final = {
    "heating": SEASON_HEAT,
    "cooling": SEASON_COOL,
    "frost protection": SEASON_FROST,
    "frost_protection": SEASON_FROST,
    "comfort": SEASON_COMFORT,
}

# House Presence select (from 2.0)
PRESENCE_AWAY: Final = "away"
PRESENCE_ARRIVING: Final = "arriving"  # pre-heat / pre-cool before arrival
PRESENCE_HOME: Final = "home"
# Out for a few hours (from 2.2): as home, but every room as if its schedule were off
PRESENCE_OUT: Final = "out"
PRESENCE_OPTIONS: Final = [PRESENCE_AWAY, PRESENCE_ARRIVING, PRESENCE_OUT, PRESENCE_HOME]

ON_STATES: Final = {"on", "home", "true"}
AWAY_STATES: Final = {"off", "not_home", "away", "false"}

# ---- Room regime (what the room is doing right now) ---------------------
REGIME_HEAT: Final = "heat"
REGIME_COOL: Final = "cool"
REGIME_FROST: Final = "frost"
REGIME_PREHEAT: Final = "preheat"
REGIME_OFF: Final = "off"

# ---- Status sensor values -----------------------------------------------
HOUSE_STATUSES: Final = [
    "waiting",
    SEASON_HEAT,
    SEASON_COOL,
    SEASON_FROST,
    SEASON_COMFORT,
]
ROOM_STATUSES: Final = [
    "waiting",
    "off",
    "frost_protection",
    "preheat",
    "comfort",
    "eco",
    "override",
    "manual",
    "manual_control",
    "boost",
    "drying",
    "paused",
]
BATH_STATUSES: Final = [
    "waiting",
    "off",
    "frost_protection",
    "bath_period",
    "heating_on",
    "follow_room",
    "manual",
    "manual_control",
    "paused",
]

# ---- Behaviour tuning ---------------------------------------------------
COMMAND_GRACE_SECONDS: Final = 45  # ignore device reports this long after we command it
UPDATE_INTERVAL_SECONDS: Final = 60
CORRECTION_STEP: Final = 0.5  # radiator corrections are whole steps of this, rounded down
RADIATOR_STEP: Final = 0.5  # the radiator push (multiplier × difference) is rounded up to this

# ---- Entity defaults ----------------------------------------------------
# key: (name, min, max, step, default, unit)
HOUSE_NUMBERS: Final = {
    "frost": ("Frost protection temperature", 5.0, 18.0, 0.5, 12.0, "°C"),
    # A room that would be off but is below the frost temperature heats until it is this
    # much above it (rooms with a temperature sensor, any season but cooling).
    "frost_hysteresis": ("Frost protection hysteresis", 0.0, 3.0, 0.1, 0.5, "°C"),
    "preheat": ("Pre-heat temperature", 10.0, 25.0, 0.5, 18.0, "°C"),
    "dry_humidity": ("Drying humidity threshold", 40.0, 90.0, 1.0, 65.0, "%"),
    "dry_hysteresis": ("Drying hysteresis", 1.0, 20.0, 1.0, 5.0, "%"),
    # Radiators: target + gain × (target − room), rounded away from the target to 0.5 °C
    "radiator_gain": ("Radiator multiplier", 0.0, 5.0, 0.5, 2.0, "×"),
    "radiator_max": ("Max radiator temperature", 15.0, 30.0, 0.5, 30.0, "°C"),
    "radiator_deadband": ("Radiator dead band", 0.0, 1.0, 0.1, 0.2, "°C"),
    # Season, computed from the outdoor and reference (indoor) temperatures
    "heat_season": ("Heating season temperature", 5.0, 30.0, 0.5, 18.0, "°C"),
    "cool_season": ("Cooling season temperature", 15.0, 40.0, 0.5, 29.0, "°C"),
    "heat_indoor": ("Indoor heating threshold", 10.0, 28.0, 0.5, 21.0, "°C"),
    "cool_indoor": ("Indoor cooling threshold", 20.0, 35.0, 0.5, 29.0, "°C"),
    "frost_season": ("Frost season temperature", -20.0, 15.0, 0.5, 5.0, "°C"),
    "season_hysteresis": ("Season hysteresis", 0.0, 5.0, 0.5, 1.0, "°C"),
    "season_delay": ("Season change delay", 0.0, 240.0, 5.0, 30.0, "min"),
    # Pause between two commands to the same cloud integration (LG ThinQ)
    "command_pause": ("Cloud command pause", 0.0, 30.0, 1.0, 5.0, "s"),
}
DEFAULT_COMMAND_PAUSE_SECONDS: Final = 5.0
# Only for a House with hot water.
HOT_WATER_NUMBERS: Final = {
    "hot_water_temp": ("Hot water temperature", 30.0, 65.0, 1.0, 45.0, "°C"),
}
ROOM_NUMBERS: Final = {
    "heat_comfort": ("Comfort temperature", 10.0, 28.0, 0.5, 21.0, "°C"),
    "heat_eco": ("Eco temperature", 10.0, 28.0, 0.5, 19.0, "°C"),
    "cool": ("Cooling temperature", 18.0, 32.0, 0.5, 25.0, "°C"),
    "boost_delta": ("Boost threshold", 0.5, 6.0, 0.5, 1.5, "°C"),
    "boost_margin": ("Boost exit margin", 0.0, 2.0, 0.1, 0.3, "°C"),
    "correction_max": ("Max radiator correction", 0.0, 6.0, 0.5, 3.0, "°C"),
    "override_temp": ("Override temperature", 10.0, 32.0, 0.5, 22.0, "°C"),
    # 0: use the House pre-heat temperature
    "preheat": ("Pre-heat temperature", 0.0, 25.0, 0.5, 0.0, "°C"),
    "override_minutes": ("Override duration", 0.0, 720.0, 15.0, 120.0, "min"),
}
DEFAULT_HEAT_PUMP_RESPONSE_SECONDS: Final = 300.0
# Only for a House with a heat pump or hot water (the same LG unit).
HEAT_PUMP_NUMBERS: Final = {
    "heat_pump_response": (
        "Heat pump response time",
        30.0,
        1800.0,
        10.0,
        DEFAULT_HEAT_PUMP_RESPONSE_SECONDS,
        "s",
    ),
}
# Only for a House with a heat pump and an outdoor sensor: weather compensation. While it
# heats, a climate heat pump's setpoint (its outlet water temperature) follows the outdoor
# temperature on a straight line through these two points, flat beyond them. 0 = off.
HEAT_PUMP_CURVE_NUMBERS: Final = {
    "heat_pump_temp_0": ("Heat pump outlet at 0 °C", 0.0, 70.0, 0.5, 0.0, "°C"),
    "heat_pump_temp_15": ("Heat pump outlet at 15 °C", 0.0, 70.0, 0.5, 0.0, "°C"),
    # While nobody is home and Prepare house is off (rooms at the frost protection
    # temperature): a lower curve. 0 = the home curve then too. Needs the home curve.
    "heat_pump_away_0": ("Heat pump outlet away at 0 °C", 0.0, 70.0, 0.5, 0.0, "°C"),
    "heat_pump_away_15": ("Heat pump outlet away at 15 °C", 0.0, 70.0, 0.5, 0.0, "°C"),
}
DEFAULT_AC_RESPONSE_SECONDS: Final = 60.0
# Only for rooms with an A/C.
AC_NUMBERS: Final = {
    "ac_response": ("A/C response time", 3.0, 600.0, 1.0, DEFAULT_AC_RESPONSE_SECONDS, "s"),
}
# Only for rooms with their own floor heating.
FLOOR_NUMBERS: Final = {
    "floor_temp": ("Floor heating temperature", 15.0, 35.0, 0.5, 27.0, "°C"),
}
BATH_NUMBERS: Final = {
    "bath_comfort": ("Comfort temperature", 15.0, 30.0, 0.5, 24.0, "°C"),
    "bath_floor_temp": ("Floor heating temperature", 15.0, 35.0, 0.5, 27.0, "°C"),
    # how long the "Heating on" switch keeps the bathroom on; 0 = until switched off
    "bath_on_minutes": ("Heating on duration", 0.0, 240.0, 15.0, 60.0, "min"),
}
# Shown under "Configuration" on the device page rather than "Controls".
CONFIG_NUMBERS: Final = {
    "frost_hysteresis",
    "dry_hysteresis",
    "heat_season",
    "cool_season",
    "heat_indoor",
    "cool_indoor",
    "frost_season",
    "season_hysteresis",
    "season_delay",
    "boost_delta",
    "radiator_gain",
    "radiator_max",
    "radiator_deadband",
    "boost_margin",
    "correction_max",
    "override_minutes",
    "bath_on_minutes",
    "ac_response",
    "heat_pump_response",
    "heat_pump_temp_0",
    "heat_pump_temp_15",
    "heat_pump_away_0",
    "heat_pump_away_15",
    "command_pause",
}
