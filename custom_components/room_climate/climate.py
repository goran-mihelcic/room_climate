"""A thermostat per room: the room temperature and target on a dial.

The dial sets a manual target for the room until the next period (schedule change,
season, ...), like a remote. The mode is not selectable: it shows what the room does.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.climate import (
    ATTR_TEMPERATURE,
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import RoomClimateConfigEntry
from .const import (
    CONF_COOL_MAX,
    CONF_COOL_MIN,
    CONF_HEAT_MAX,
    CONF_HEAT_MIN,
    DEFAULT_COOL_MAX,
    DEFAULT_COOL_MIN,
    DEFAULT_HEAT_MAX,
    DEFAULT_HEAT_MIN,
    REGIME_COOL,
    REGIME_FROST,
    REGIME_HEAT,
    REGIME_PREHEAT,
)
from .controller import RoomController
from .entity import RoomClimateMixin
from .house import HouseController

HEATING_REGIMES = (REGIME_HEAT, REGIME_FROST, REGIME_PREHEAT)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: RoomClimateConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    ctl = entry.runtime_data
    if isinstance(ctl, HouseController):
        return
    async_add_entities([RoomThermostat(ctl)])


class RoomThermostat(RoomClimateMixin, ClimateEntity):
    """The room as one thermostat (named after the room device)."""

    _attr_target_temperature_step = 0.5
    _attr_precision = 0.1

    def __init__(self, ctl: RoomController) -> None:
        super().__init__(ctl, "thermostat", None)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._ctl.async_add_listener(self.async_write_ha_state))

    @property
    def _adjustable(self) -> bool:
        """The dial sets a manual target: only while heating or cooling to a target."""
        ctl = self._ctl
        return ctl.regime in (REGIME_HEAT, REGIME_COOL) and ctl.room_target is not None

    @property
    def hvac_mode(self) -> HVACMode:
        ctl = self._ctl
        if ctl.room_target is not None and ctl.regime in HEATING_REGIMES:
            return HVACMode.HEAT
        if ctl.room_target is not None and ctl.regime == REGIME_COOL:
            return HVACMode.COOL
        if ctl.drying:
            return HVACMode.DRY
        return HVACMode.OFF

    @property
    def hvac_modes(self) -> list[HVACMode]:
        return [self.hvac_mode]  # shown, not chosen: the room decides

    @property
    def hvac_action(self) -> HVACAction:
        ctl = self._ctl
        mode = self.hvac_mode
        room, target = ctl.room_temperature, ctl.room_target
        if mode == HVACMode.HEAT:
            return HVACAction.HEATING if room is None or room < target else HVACAction.IDLE
        if mode == HVACMode.COOL:
            return HVACAction.COOLING if room is None or room > target else HVACAction.IDLE
        if mode == HVACMode.DRY:
            return HVACAction.DRYING
        return HVACAction.OFF

    @property
    def supported_features(self) -> ClimateEntityFeature:
        if self._ctl.room_target is None:
            return ClimateEntityFeature(0)
        return ClimateEntityFeature.TARGET_TEMPERATURE

    @property
    def native_temperature_unit(self) -> str:
        return UnitOfTemperature.CELSIUS

    @property
    def native_current_temperature(self) -> float | None:
        return self._ctl.room_temperature

    @property
    def current_humidity(self) -> float | None:
        return self._ctl.humidity

    @property
    def native_target_temperature(self) -> float | None:
        return self._ctl.room_target

    if not hasattr(ClimateEntity, "native_temperature_unit"):
        # Home Assistant before 2026.11 reads the names without native_; from 2026.11
        # providing those is deprecated, and stops working in 2027.11.
        temperature_unit = native_temperature_unit
        current_temperature = native_current_temperature
        target_temperature = native_target_temperature

    @property
    def min_temp(self) -> float:
        opts = self._ctl.entry.options
        if self._ctl.regime == REGIME_COOL:
            return float(opts.get(CONF_COOL_MIN, DEFAULT_COOL_MIN))
        if self._ctl.regime == REGIME_HEAT:
            return float(opts.get(CONF_HEAT_MIN, DEFAULT_HEAT_MIN))
        return 5.0

    @property
    def max_temp(self) -> float:
        opts = self._ctl.entry.options
        if self._ctl.regime == REGIME_COOL:
            return float(opts.get(CONF_COOL_MAX, DEFAULT_COOL_MAX))
        if self._ctl.regime == REGIME_HEAT:
            return float(opts.get(CONF_HEAT_MAX, DEFAULT_HEAT_MAX))
        return 30.0

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"status": self._ctl.room_status}

    async def async_set_temperature(self, **kwargs: Any) -> None:
        temp = kwargs.get(ATTR_TEMPERATURE)
        if temp is None:
            return
        if not self._adjustable:
            raise ServiceValidationError(
                f"{self._ctl.entry.title} is not heating or cooling to a target now "
                f"({self._ctl.room_status}); its temperature can't be changed"
            )
        self._ctl.set_manual_target(float(temp))

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        if hvac_mode != self.hvac_mode:
            raise ServiceValidationError("The mode follows the room; it can't be chosen")
