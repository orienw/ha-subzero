"""Temperature controls for reported refrigeration zones and oven cavities."""

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity import EntityDescription
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.temperature import display_temp
from homeassistant.util.unit_conversion import TemperatureConverter

from . import SubZeroConfigEntry
from .controls import (
    freezer_setpoint_enabled,
    is_finite_number,
    setpoint_value,
    supports_control,
    temperature_range,
)
from .entity import SubZeroEntity, async_setup_entities

DESCRIPTIONS = tuple(
    EntityDescription(key=key, name=name)
    for key, name in (
        ("ref_set_temp", "Refrigerator"),
        ("ref2_set_temp", "Refrigerator drawer"),
        ("frz_set_temp", "Freezer"),
        ("wine_set_temp", "Wine"),
        ("wine2_set_temp", "Wine 2"),
        ("cav_set_temp", "Oven"),
        ("cav2_set_temp", "Lower oven"),
    )
)


async def async_setup_entry(
    hass: HomeAssistant, entry: SubZeroConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_setup_entities(
        entry,
        async_add_entities,
        DESCRIPTIONS,
        SubZeroClimate,
        lambda coordinator, description: (
            coordinator.device.get("temperature_unit") in ("F", "C")
            and supports_control(coordinator.data, description.key)
            and (
                not description.key.startswith("cav")
                or description.key.replace("set_temp", "unit_on") in coordinator.data
            )
        ),
    )


class SubZeroClimate(SubZeroEntity, ClimateEntity):
    _attr_native_temperature_unit = UnitOfTemperature.FAHRENHEIT
    _attr_target_temperature_step = 1

    def __init__(self, coordinator, description):
        super().__init__(coordinator, description)
        self._prefix = description.key.split("_", 1)[0]
        self._oven = self._prefix in {"cav", "cav2"}
        self._attr_hvac_modes = [HVACMode.OFF, HVACMode.HEAT] if self._oven else [HVACMode.COOL]
        if self._oven:
            self._attr_target_temperature_step = 5

    @property
    def supported_features(self) -> ClimateEntityFeature:
        features = ClimateEntityFeature(0)
        if self._oven:
            features |= ClimateEntityFeature.TURN_ON | ClimateEntityFeature.TURN_OFF
        if temperature_range(self.entity_description.key, self.coordinator.start_state) is not None:
            features |= ClimateEntityFeature.TARGET_TEMPERATURE
        return features

    @property
    def available(self) -> bool:
        data = self.coordinator.data
        key = self.entity_description.key
        return (
            super().available
            and is_finite_number(data.get(key))
            and supports_control(data, key)
            and (key != "frz_set_temp" or freezer_setpoint_enabled(data))
            and (not self._oven or type(data.get(f"{self._prefix}_unit_on")) is bool)
        )

    @property
    def hvac_mode(self) -> HVACMode | None:
        if not self._oven:
            return HVACMode.COOL
        value = self.coordinator.data.get(f"{self._prefix}_unit_on")
        return HVACMode.HEAT if value is True else HVACMode.OFF if value is False else None

    @property
    def hvac_action(self) -> HVACAction | None:
        if not self._oven:
            return None
        data = self.coordinator.data
        on = data.get(f"{self._prefix}_unit_on")
        if on is False:
            return HVACAction.OFF
        at_temperature = data.get(f"{self._prefix}_at_set_temp")
        if on is not True or type(at_temperature) is not bool:
            return None
        return HVACAction.HEATING if at_temperature else HVACAction.PREHEATING

    @property
    def native_current_temperature(self) -> int | float | None:
        key = f"{self._prefix}_{'temp' if self._oven else 'display_temp'}"
        value = self.coordinator.data.get(key)
        if not is_finite_number(value):
            return None
        if self._oven and self.coordinator.data.get(f"{self._prefix}_unit_on") is False:
            # Ranges keep reporting their last temperature after turning off.
            return None
        return None if self._oven and value == 0 else value

    @property
    def native_target_temperature(self) -> int | float | None:
        value = self.coordinator.start_state.get(self.entity_description.key)
        if not is_finite_number(value):
            return None
        return None if self._oven and value == 0 else value

    if not hasattr(ClimateEntity, "native_current_temperature"):
        # Home Assistant before 2026.11 reads the old names.
        _attr_temperature_unit = _attr_native_temperature_unit
        current_temperature = native_current_temperature
        target_temperature = native_target_temperature

    @property
    def min_temp(self) -> float:
        state = self.coordinator.start_state
        lower = (temperature_range(self.entity_description.key, state) or (85, 550))[0]
        return min(lower, self._shown(lower))

    @property
    def max_temp(self) -> float:
        state = self.coordinator.start_state
        upper = (temperature_range(self.entity_description.key, state) or (85, 550))[1]
        return max(upper, self._shown(upper))

    def _shown(self, temperature: float) -> float:
        """A range end as Home Assistant shows it, back in °F.

        Rounded for display in Celsius, an end can fall just outside the range, and
        Home Assistant before 2026.12 refuses it when it is sent back.
        """
        shown = display_temp(self.hass, temperature, UnitOfTemperature.FAHRENHEIT, self.precision)
        return TemperatureConverter.convert(
            shown, self.hass.config.units.temperature_unit, UnitOfTemperature.FAHRENHEIT
        )

    async def async_set_temperature(self, **kwargs) -> None:
        value = kwargs.get(ATTR_TEMPERATURE)
        if not is_finite_number(value):
            raise ServiceValidationError("Enter a valid temperature.")
        mode = kwargs.get("hvac_mode")
        if mode is not None and mode not in self.hvac_modes:
            raise ServiceValidationError("The appliance does not support that mode.")
        key = self.entity_description.key
        native = setpoint_value(
            key, value, self.hass.config.units.temperature_unit != UnitOfTemperature.FAHRENHEIT
        )
        if self._oven and mode == HVACMode.HEAT:
            await self.coordinator.async_start(f"{self._prefix}_unit_on", native)
            return
        properties = {key: native}
        if self._oven and mode is not None:
            properties[f"{self._prefix}_unit_on"] = False
        await self.coordinator.async_set_properties(properties)

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        if hvac_mode not in self.hvac_modes:
            raise ServiceValidationError("The appliance does not support that mode.")
        if not self._oven:
            return
        if hvac_mode == HVACMode.HEAT:
            await self.coordinator.async_start(f"{self._prefix}_unit_on")
            return
        await self.coordinator.async_set_properties({f"{self._prefix}_unit_on": False})

    async def async_turn_on(self) -> None:
        await self.async_set_hvac_mode(HVACMode.HEAT)

    async def async_turn_off(self) -> None:
        await self.async_set_hvac_mode(HVACMode.OFF)
