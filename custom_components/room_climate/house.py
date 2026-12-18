"""House level: season, presence, global settings and the floor (pump) thermostats."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import (
    CALLBACK_TYPE,
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.start import async_at_started
from homeassistant.util import dt as dt_util

from .command_queue import async_queued_call
from .const import (
    AWAY_STATES,
    CONF_AT_HOME,
    CONF_HEAT_PUMP,
    CONF_HOT_WATER,
    CONF_NOTIFY,
    CONF_OUTDOOR,
    CONF_PREPARE,
    CONF_REFERENCE,
    CONF_SEASON,
    CONF_TEMP_SENSOR,
    DEFAULT_HEAT_PUMP_RESPONSE_SECONDS,
    DOMAIN,
    HEAT_PUMP_CURVE_NUMBERS,
    HEAT_PUMP_NUMBERS,
    HOT_WATER_NUMBERS,
    HOUSE_NUMBERS,
    ON_STATES,
    PRESENCE_ARRIVING,
    PRESENCE_AWAY,
    PRESENCE_HOME,
    PRESENCE_OPTIONS,
    PRESENCE_OUT,
    SEASON_COMFORT,
    SEASON_COOL,
    SEASON_FROST,
    SEASON_HEAT,
    SEASON_MAP,
    UPDATE_INTERVAL_SECONDS,
)
from .debug_log import DebugFileLog
from .driver import AC_MODE_ATTEMPTS, KIND_HEAT, ClimateDriver, DeviceGroup, to_float

if TYPE_CHECKING:
    from .controller import RoomController

_LOGGER = logging.getLogger(__name__)


@dataclass
class DomainData:
    """Shared between config entries: the house (if set up) and every room."""

    house: HouseController | None = None
    rooms: dict[str, RoomController] = field(default_factory=dict)


def get_data(hass: HomeAssistant) -> DomainData:
    return hass.data.setdefault(DOMAIN, DomainData())


@dataclass
class _Kept:
    """What the heat pump or hot water was last told, and when it must show it by."""

    on: bool | None = None
    temp: float | None = None
    stage: str = "on"  # "on": waiting for on/off; "temp": for the temperature
    deadline: datetime | None = None
    attempt: int = 0

    def reset(self) -> None:
        self.stage, self.deadline, self.attempt = "on", None, 0


class HouseController:
    """Reads the house inputs for the rooms and drives the floor thermostats."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.values: dict[str, Any] = {k: v[4] for k, v in HOUSE_NUMBERS.items()}
        self.values["automatic"] = True  # Automatic control switch
        self.values["presence"] = None  # Presence select; None until restored or set
        if entry.options.get(CONF_HEAT_PUMP) or entry.options.get(CONF_HOT_WATER):
            self.values.update({k: v[4] for k, v in HEAT_PUMP_NUMBERS.items()})
        if entry.options.get(CONF_HOT_WATER):
            self.values.update({k: v[4] for k, v in HOT_WATER_NUMBERS.items()})
        if entry.options.get(CONF_HEAT_PUMP) and entry.options.get(CONF_OUTDOOR):
            self.values.update({k: v[4] for k, v in HEAT_PUMP_CURVE_NUMBERS.items()})
        self.device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            manufacturer="Room Climate",
            model="House controller",
        )
        self.driver = ClimateDriver(
            hass,
            entry.title,
            self.notify_targets,
            command_pause=lambda: float(self.values["command_pause"]),
        )
        self.debug_log = DebugFileLog(hass)
        self.pumps = DeviceGroup("pumps", KIND_HEAT, [])
        # room entry_id -> {floor thermostat: highest radiator setpoint, or None}
        self._demands: dict[str, dict[str, float | None]] = {}
        # room entry_id -> any of its radiators (room or bathroom) is set to heat
        self._heat_demands: dict[str, bool] = {}
        self.pump_targets: dict[str, float | None] = {}
        self._listeners: list[CALLBACK_TYPE] = []
        # Computed season (with an outdoor sensor)
        self.season: str | None = None
        self.preheat: bool = False
        self.outdoor: float | None = None
        self.reference: float | None = None
        self.pending: tuple[str, datetime] | None = None  # (next season, wanted since)
        self._last_at_home: bool | None = None
        self.indoor_started = False  # the current season was started by the indoor temperature
        # Heat pump and hot water: kept on (heating) or off and checked, like the A/Cs
        self._kept_lock = asyncio.Lock()
        self._kept = {CONF_HEAT_PUMP: _Kept(), CONF_HOT_WATER: _Kept()}
        self._running = False
        self._pump_debouncer = Debouncer(
            hass, _LOGGER, cooldown=2.0, immediate=True, function=self._async_drive_pumps
        )

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def async_start(self) -> None:
        data = get_data(self.hass)
        data.house = self
        opts = self.entry.options
        inputs = (CONF_SEASON, CONF_OUTDOOR, CONF_REFERENCE)
        watched = [opts[k] for k in inputs if opts.get(k)]

        @callback
        def _inputs_changed(event: Event[EventStateChangedData]) -> None:
            new_state = event.data["new_state"]
            _LOGGER.debug(
                "%s: %s is now %s",
                self.entry.title,
                event.data["entity_id"],
                new_state.state if new_state else None,
            )
            self.settings_changed()

        @callback
        def _tick(_now: datetime) -> None:
            if self._evaluate_season():
                self._rooms_update()
            self._notify()
            self._schedule_pumps()
            self._check_heat_pump()

        @callback
        def _heat_pump_changed(_event: Event[EventStateChangedData]) -> None:
            self._check_heat_pump()  # switched off while heating is needed: on again

        @callback
        def _started(_hass: HomeAssistant) -> None:
            self._running = True
            if self.values["presence"] not in PRESENCE_OPTIONS:
                # First start after the upgrade to 2.0: carry on from the old entities.
                self.values["presence"] = self._legacy_presence()
                _LOGGER.info(
                    "%s: Presence starts as %s (from the At home / Prepare house entities)",
                    self.entry.title,
                    self.values["presence"],
                )
            self.entry.async_on_unload(
                async_track_state_change_event(self.hass, watched, _inputs_changed)
            )
            if kept := [opts[k] for k in (CONF_HEAT_PUMP, CONF_HOT_WATER) if opts.get(k)]:
                self.entry.async_on_unload(
                    async_track_state_change_event(self.hass, kept, _heat_pump_changed)
                )
            self.entry.async_on_unload(
                async_track_time_interval(
                    self.hass, _tick, timedelta(seconds=UPDATE_INTERVAL_SECONDS)
                )
            )
            self.settings_changed()

        @callback
        def _stop() -> None:
            self._running = False
            self._pump_debouncer.async_shutdown()
            if data.house is self:
                data.house = None
            for room in data.rooms.values():
                room.request_update()

        self.entry.async_on_unload(async_at_started(self.hass, _started))
        self.entry.async_on_unload(_stop)

    @callback
    def async_add_listener(self, update_callback: CALLBACK_TYPE) -> Callable[[], None]:
        self._listeners.append(update_callback)

        def _remove() -> None:
            self._listeners.remove(update_callback)

        return _remove

    @callback
    def _notify(self) -> None:
        for update_callback in list(self._listeners):
            update_callback()

    @callback
    def settings_changed(self) -> None:
        """An input or a setting on the house device changed: every room re-plans."""
        self._evaluate_season()
        self._notify()
        self._rooms_update()
        self._check_heat_pump()

    @callback
    def _rooms_update(self) -> None:
        for room in get_data(self.hass).rooms.values():
            room.request_update()

    # ------------------------------------------------------------------
    # Automatic control (House switch): off leaves every device as it is
    # ------------------------------------------------------------------
    @property
    def automatic(self) -> bool:
        return bool(self.values["automatic"])

    @callback
    def set_automatic(self, on: bool) -> None:
        if on == self.automatic:
            return
        self.values["automatic"] = on
        _LOGGER.info(
            "%s: automatic control %s",
            self.entry.title,
            "on: following the current situation" if on else "off: devices left as they are",
        )
        if on:
            # Back to automatic: what was done by hand meanwhile is not adopted, and the
            # heat pump and hot water are checked afresh.
            for kept in self._kept.values():
                kept.on = kept.temp = None
                kept.reset()
            for room in get_data(self.hass).rooms.values():
                room.settings_changed()
        self._evaluate_season()
        self._notify()
        self._rooms_update()
        self._schedule_pumps()
        self._check_heat_pump()

    # ------------------------------------------------------------------
    # Season, computed from the outdoor and reference (indoor) temperatures
    # ------------------------------------------------------------------
    @property
    def computes_season(self) -> bool:
        """With an outdoor sensor the house computes the season; before 0.4 it was read."""
        return bool(self.entry.options.get(CONF_OUTDOOR))

    def _read_temperature(self, key: str) -> float | None:
        entity_id = self.entry.options.get(key)
        state = self.hass.states.get(entity_id) if entity_id else None
        return to_float(state.state) if state else None

    def _reference_room_target(self) -> float | None:
        """The current target of the room whose temperature sensor is the reference."""
        reference = self.entry.options.get(CONF_REFERENCE)
        for room in get_data(self.hass).rooms.values():
            if reference and room.entry.options.get(CONF_TEMP_SENSOR) == reference:
                return room.room_target
        return None

    def _season_for(
        self, current: str | None, outdoor: float, reference: float | None, at_home: bool
    ) -> tuple[str, bool]:
        """The season the temperatures ask for, in priority order, and whether only the
        indoor (reference) temperature asks for it.

        A season that is already on keeps going until its temperature is the hysteresis
        back on the other side of its threshold. Heating or cooling that the indoor
        temperature started keeps going until the reference room reaches its own target.
        """
        v = self.values
        h = v["season_hysteresis"]
        target = self._reference_room_target()

        def above(value: float | None, threshold: float, season: str) -> bool:
            margin = h if current == season else 0.0
            return value is not None and value > threshold - margin

        def below(value: float | None, threshold: float, season: str) -> bool:
            margin = h if current == season else 0.0
            return value is not None and value < threshold + margin

        cool_out = above(outdoor, v["cool_season"], SEASON_COOL)
        if current == SEASON_COOL and self.indoor_started:
            stop = v["cool_indoor"] - h if target is None else min(v["cool_indoor"] - h, target)
            cool_in = reference is not None and reference > stop
        else:
            cool_in = above(reference, v["cool_indoor"], SEASON_COOL)
        if cool_out or cool_in:
            return SEASON_COOL, not cool_out

        heat_out = below(outdoor, v["heat_season"], SEASON_HEAT)
        if current == SEASON_HEAT and self.indoor_started:
            stop = v["heat_indoor"] + h if target is None else max(v["heat_indoor"] + h, target)
            heat_in = reference is not None and reference < stop
        else:
            heat_in = below(reference, v["heat_indoor"], SEASON_HEAT)
        if at_home and (heat_out or heat_in):
            return SEASON_HEAT, not heat_out

        frost_margin = h if current == SEASON_FROST else 0.0
        if not at_home and outdoor <= v["frost_season"] + frost_margin:
            return SEASON_FROST, False
        return SEASON_COMFORT, False

    @callback
    def _evaluate_season(self) -> bool:
        """Update the computed season and pre-heat. True if either changed."""
        if not self.computes_season:
            return False
        v = self.values
        now = dt_util.utcnow()
        self.outdoor = self._read_temperature(CONF_OUTDOOR)
        self.reference = self._read_temperature(CONF_REFERENCE)
        at_home, prepare = self.read_at_home(), self.read_prepare()
        presence_changed = self._last_at_home is not None and at_home != self._last_at_home
        self._last_at_home = at_home

        current = self.season
        wanted, indoor = current, self.indoor_started  # unavailable outdoor holds the season
        if self.outdoor is not None:
            wanted, indoor = self._season_for(current, self.outdoor, self.reference, at_home)
        season = current
        if wanted == current:
            self.pending = None
        elif current is None or presence_changed or v["season_delay"] <= 0:
            season, self.pending = wanted, None  # start-up and presence act at once
        elif self.pending is None or self.pending[0] != wanted:
            self.pending = (wanted, now)
        elif now - self.pending[1] >= timedelta(minutes=v["season_delay"]):
            season, self.pending = wanted, None
        if season != current:
            # Remembered for the whole season: started by the indoor temperature, it runs
            # until the reference room reaches its target.
            self.indoor_started = indoor

        # Prepare house while away in heating weather: rooms in use pre-heat.
        heating_weather = self.outdoor is not None and self.outdoor < v["heat_season"]
        preheat = (
            prepare
            and not at_home
            and (season == SEASON_FROST or (season == SEASON_COMFORT and heating_weather))
        )

        changed = (season, preheat) != (self.season, self.preheat)
        self.season, self.preheat = season, preheat
        if changed:
            _LOGGER.info(
                "%s: season %s%s (outdoor %s, reference %s, at home %s)",
                self.entry.title,
                season,
                ", pre-heat" if preheat else "",
                self.outdoor,
                self.reference,
                at_home,
            )
        return changed

    # ------------------------------------------------------------------
    # Heat pump (heating while heating is needed, off otherwise) and hot water (on at its
    # temperature while someone is home or the house is being prepared, off otherwise)
    # ------------------------------------------------------------------
    @property
    def heating_needed(self) -> bool | None:
        """Any room has radiators set to heat; None until every room has said so."""
        if any(room_id not in self._heat_demands for room_id in get_data(self.hass).rooms):
            return None  # start-up: don't switch off before every room has reported
        return any(self._heat_demands.values())

    @callback
    def set_heat_demand(self, room_id: str, heating: bool | None) -> None:
        """A room reports whether any of its radiators is set to heat (None: withdrawn)."""
        before = self._heat_demands.get(room_id)
        if heating is None:
            self._heat_demands.pop(room_id, None)
        else:
            self._heat_demands[room_id] = heating
        if heating != before:
            self._check_heat_pump()

    @callback
    def _check_heat_pump(self) -> None:
        opts = self.entry.options
        if not self.automatic:
            return
        if self._running and (opts.get(CONF_HEAT_PUMP) or opts.get(CONF_HOT_WATER)):
            self.hass.async_create_task(self._async_check_kept())

    def _kept_wanted(self, key: str) -> tuple[bool, float | None] | None:
        """(on, temperature) the device should have, or None to leave it alone."""
        if key == CONF_HEAT_PUMP:
            needed = self.heating_needed
            if self.read_season() is None or needed is None:
                return None  # not known yet: leave the heat pump as it is
            return needed, self._heat_pump_setpoint() if needed else None
        on = self.read_at_home() or self.read_prepare()
        return on, float(self.values["hot_water_temp"]) if on else None

    def _heat_pump_setpoint(self) -> float | None:
        """Weather compensation: the heat pump's setpoint from the outdoor temperature.

        A straight line through the House's "Heat pump outlet at 0 °C" and "at 15 °C",
        flat below 0 °C and above 15 °C, within the heat pump's min/max and rounded to its
        step. It moves only once the curve is more than ¾ step from the setpoint it has, so
        an outdoor reading on a rounding edge doesn't send the heat pump (and LG's cloud)
        a new setpoint every minute. None: off (a number at 0, or not a climate heat pump).
        Without an outdoor reading the current setpoint is kept.

        While nobody is home and Prepare house is off (rooms only keep the frost protection
        temperature), the away curve is used instead, if both its points are set.
        """
        at_cold = float(self.values.get("heat_pump_temp_0", 0))
        at_mild = float(self.values.get("heat_pump_temp_15", 0))
        entity_id = self.entry.options.get(CONF_HEAT_PUMP, "")
        if not at_cold or not at_mild or not entity_id.startswith("climate."):
            return None
        curve_name = "home"
        if self.heat_pump_away:
            at_cold = float(self.values["heat_pump_away_0"])
            at_mild = float(self.values["heat_pump_away_15"])
            curve_name = "away"
        current = self._kept[CONF_HEAT_PUMP].temp
        if self.outdoor is None:
            return current
        outdoor = min(max(self.outdoor, 0.0), 15.0)
        curve = at_cold + (at_mild - at_cold) * outdoor / 15.0
        state = self.hass.states.get(entity_id)
        attrs = state.attributes if state else {}
        if (low := to_float(attrs.get("min_temp"))) is not None:
            curve = max(curve, low)
        if (high := to_float(attrs.get("max_temp"))) is not None:
            curve = min(curve, high)
        step = to_float(attrs.get("target_temp_step")) or 0.5
        if current is not None and abs(curve - current) <= 0.75 * step:
            return current
        setpoint = round(curve / step) * step
        _LOGGER.info(
            "%s: heat pump %g °C for %.1f °C outside (%s curve: %g °C at 0 °C, %g °C at 15 °C)",
            self.entry.title,
            setpoint,
            self.outdoor,
            curve_name,
            at_cold,
            at_mild,
        )
        return setpoint

    @property
    def heat_pump_away(self) -> bool:
        """The away curve applies: nobody home, not preparing the house, both points set."""
        if self.read_at_home() or self.read_prepare():
            return False
        return bool(self.values.get("heat_pump_away_0")) and bool(
            self.values.get("heat_pump_away_15")
        )

    @staticmethod
    def _wanted_state(state: State, on: bool) -> str | None:
        """The state that shows the device followed; None: anything but off."""
        if not on:
            return "off"
        if state.domain == "climate" and "heat" in (state.attributes.get("hvac_modes") or []):
            return "heat"  # not just "on": turn_on could restore an old cool mode
        return None

    async def _async_check_kept(self) -> None:
        """Keep the heat pump and the hot water as they should be, checking they followed.

        Like the A/Cs, a command is sent once and given the heat pump response time to show
        up (LG polls its cloud and refuses commands while its app is in use). Then it is
        sent again; after AC_MODE_ATTEMPTS misses the notify services are told once. A
        change made by hand the other way is undone. On first, the temperature once the
        device reports on.
        """
        async with self._kept_lock:  # also keeps the two from sending at the same time
            for key, kept in self._kept.items():
                if entity_id := self.entry.options.get(key):
                    await self._async_keep(entity_id, kept, self._kept_wanted(key))
        self._notify()  # the Season sensor shows the heat pump setpoint

    async def _async_keep(
        self, entity_id: str, kept: _Kept, wanted: tuple[bool, float | None] | None
    ) -> None:
        if wanted is None:
            return
        on, temp = wanted
        if (on, temp) != (kept.on, kept.temp):
            kept.on, kept.temp = on, temp  # a new instruction: act at once
            kept.reset()
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return
        target = self._wanted_state(state, on)
        mode_ok = state.state == target or (target is None and state.state != "off")
        current = to_float(state.attributes.get("temperature"))
        temp_ok = temp is None or (current is not None and abs(current - temp) < 0.05)
        if mode_ok and temp_ok:
            kept.reset()
            self.driver.failure_cleared(entity_id)
            return

        now = dt_util.utcnow()
        on_arrived = mode_ok and kept.stage == "on" and kept.deadline is not None
        if kept.deadline is not None and now < kept.deadline and not on_arrived:
            return  # still waiting for it to report the change
        label = (target or "on") if temp is None else f"{target or 'on'} {temp:g} °C"
        if on_arrived:
            kept.attempt = 0  # on was reported: the temperature gets its own attempts
        elif kept.attempt >= AC_MODE_ATTEMPTS:
            await self.driver.async_report_failure(entity_id, label)
            kept.attempt = 0  # and keep trying
        elif kept.attempt:
            _LOGGER.warning(
                "%s: %s is %s %s, not %s (attempt %d)",
                self.entry.title,
                entity_id,
                state.state,
                current,
                label,
                kept.attempt,
            )
        kept.attempt += 1

        domain = state.domain
        if not mode_ok:
            kept.stage = "on"
            if target in ("heat", "off") and domain == "climate":
                service, data = "set_hvac_mode", {"entity_id": entity_id, "hvac_mode": target}
            else:
                service, data = ("turn_on" if on else "turn_off"), {"entity_id": entity_id}
        else:
            kept.stage = "temp"
            service, data = "set_temperature", {"entity_id": entity_id, "temperature": temp}
        _LOGGER.info("%s: %s.%s %s", self.entry.title, domain, service, data)
        try:
            await async_queued_call(
                self.hass, entity_id, domain, service, data, float(self.values["command_pause"])
            )
        except Exception as err:  # a missing or broken device must not stop the house
            _LOGGER.warning("%s: %s.%s failed: %s", self.entry.title, domain, service, err)
        kept.deadline = now + timedelta(
            seconds=self.values.get("heat_pump_response", DEFAULT_HEAT_PUMP_RESPONSE_SECONDS)
        )
        # A fast device reports straight away: continue with the temperature now.
        if kept.stage == "on" and temp is not None:
            state = self.hass.states.get(entity_id)
            if state is not None and state.state not in ("off", STATE_UNAVAILABLE, STATE_UNKNOWN):
                await self._async_keep(entity_id, kept, (on, temp))

    # ------------------------------------------------------------------
    # Inputs, read live so rooms never see a stale value
    # ------------------------------------------------------------------
    def notify_targets(self) -> list[str]:
        return list(self.entry.options.get(CONF_NOTIFY) or [])

    def read_season(self) -> str | None:
        """The season, or None while it is not known yet (rooms then wait)."""
        if self.computes_season:
            return self.season
        entity_id = self.entry.options.get(CONF_SEASON)
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return None
        season = SEASON_MAP.get(state.state.strip().lower())
        if season is None:
            _LOGGER.warning("%s: unknown HVAC season '%s'", self.entry.title, state.state)
        return season

    @property
    def presence(self) -> str:
        """The House Presence select: away, arriving (prepare the house) or home."""
        value = self.values.get("presence")
        return value if value in PRESENCE_OPTIONS else self._legacy_presence()

    @callback
    def set_presence(self, value: str) -> None:
        if value not in PRESENCE_OPTIONS or value == self.values.get("presence"):
            return
        _LOGGER.info("%s: Presence %s -> %s", self.entry.title, self.presence, value)
        self.values["presence"] = value
        if value in (PRESENCE_OUT, PRESENCE_AWAY):
            # Everybody left: what was set by hand for them ends (manual targets and
            # control, Override, bathroom Heating on), as with Resume automatic.
            for room in get_data(self.hass).rooms.values():
                room.resume_automatic()
        self.settings_changed()

    def _legacy_presence(self) -> str:
        """Presence from the At home / Prepare house entities of versions before 2.0,
        only until the select has a value of its own. Home while unknown."""
        opts = self.entry.options
        home_id, prepare_id = opts.get(CONF_AT_HOME), opts.get(CONF_PREPARE)
        home = self.hass.states.get(home_id) if home_id else None
        if home is None or home.state.lower() not in AWAY_STATES:
            return PRESENCE_HOME
        prepare = self.hass.states.get(prepare_id) if prepare_id else None
        if prepare is not None and prepare.state.lower() in ON_STATES:
            return PRESENCE_ARRIVING
        return PRESENCE_AWAY

    def read_at_home(self) -> bool:
        """Home or out for a few hours: the season, hot water and heat pump curve stay
        as at home."""
        return self.presence in (PRESENCE_HOME, PRESENCE_OUT)

    def read_out(self) -> bool:
        """Out for a few hours: rooms as if their schedules were off (eco, A/C off)."""
        return self.presence == PRESENCE_OUT

    def read_prepare(self) -> bool:
        return self.presence == PRESENCE_ARRIVING

    def attributes(self) -> dict[str, Any]:
        common = {
            "presence": self.presence,
            "at_home": self.read_at_home(),
            "out": self.read_out(),
            "prepare_house": self.read_prepare(),
            "floor_thermostats": dict(self.pump_targets),
            "heat_pump_setpoint": self._kept[CONF_HEAT_PUMP].temp,
            "heat_pump_curve": "away" if self.heat_pump_away else "home",
        }
        if self.computes_season:
            return {
                "outdoor_temperature": self.outdoor,
                "reference_temperature": self.reference,
                "next_season": self.pending[0] if self.pending else None,
                "next_season_since": self.pending[1].isoformat() if self.pending else None,
                "started_by": (
                    None if self.season is None else "indoor" if self.indoor_started else "outdoor"
                ),
                "preheat": self.preheat,
                **common,
            }
        entity_id = self.entry.options.get(CONF_SEASON)
        state = self.hass.states.get(entity_id) if entity_id else None
        return {
            "season_entity": entity_id,
            "season_entity_state": state.state if state else None,
            **common,
        }

    # ------------------------------------------------------------------
    # Floor thermostats: each runs its pump while any radiator on it wants heat
    # ------------------------------------------------------------------
    @callback
    def set_pump_demand(self, room_id: str, demand: dict[str, float | None] | None) -> None:
        """A room reports its highest radiator setpoint per floor thermostat (None: no opinion)."""
        if demand is None:
            if self._demands.pop(room_id, None) is None:
                return
        elif self._demands.get(room_id) == demand:
            return
        else:
            self._demands[room_id] = demand
        self._schedule_pumps()

    @callback
    def _schedule_pumps(self) -> None:
        if self._running:
            self._pump_debouncer.async_schedule_call()

    async def _async_drive_pumps(self) -> None:
        if not self.automatic:
            return  # paused: floor thermostats stay as they are
        targets: dict[str, float | None] = {}
        for demand in self._demands.values():
            for thermostat, setpoint in demand.items():
                current = targets.get(thermostat)
                if setpoint is not None and (current is None or setpoint > current):
                    targets[thermostat] = setpoint
                else:
                    targets.setdefault(thermostat, current)
        if targets != self.pump_targets:
            _LOGGER.debug("%s: floor thermostats %s", self.entry.title, targets)
        self.pump_targets = targets
        self.pumps.entities = list(targets)
        for thermostat, setpoint in targets.items():
            mode = "off" if setpoint is None else "heat"
            await self.driver.async_drive(self.pumps, thermostat, mode, setpoint)
        self._notify()
