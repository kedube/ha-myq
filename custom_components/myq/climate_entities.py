"""A thermostat's Temperature Configuration screen: its unit and temperature alert.

The app shows that screen to the account owner, for a managed thermostat that is
online (t60/f0, y80/r).
"""

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.components.select import SelectEntity
from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory, UnitOfTemperature

from .api import climate as api
from .coordinator import SETTLE_SECONDS
from .entity import MyQEntity
from .exceptions import translated


def _configurable(coordinator, device) -> bool:
    access = (
        getattr(coordinator.data, "account_access", {}).get(device.account_id) if device else None
    )
    return access is not None and access.owner and api.can_control(device)


def thermostat_select_entities(coordinator, device):
    if device.is_climate and _configurable(coordinator, device):
        yield MyQThermostatUnit(coordinator, device, "temperature_unit")


def thermostat_switch_entities(coordinator, device):
    if device.is_climate and _configurable(coordinator, device):
        yield MyQTemperatureAlert(coordinator, device, "temperature_alert")


def thermostat_number_entities(coordinator, device):
    if device.is_climate and _configurable(coordinator, device):
        for edge in ("lower", "upper"):
            yield MyQTemperatureAlertLimit(coordinator, device, edge)


class _ThermostatSetting(MyQEntity):
    _attr_entity_category = EntityCategory.CONFIG

    @property
    def available(self) -> bool:
        return super().available and _configurable(self.coordinator, self.device)

    async def _run(self, operation) -> None:
        if not self.available:
            operation.close()
            raise translated("setting_unavailable")
        # The app re-reads the thermostat once the change is accepted (x60/g0).
        await self.coordinator.execute(operation, settle=SETTLE_SECONDS)


class MyQThermostatUnit(_ThermostatSetting, SelectEntity):
    _attr_translation_key = "temperature_unit"
    _attr_icon = "mdi:thermometer"
    _attr_options = list(api.UNITS)

    @property
    def current_option(self):
        return api.unit(self.device)

    async def async_select_option(self, option: str) -> None:
        if option not in self.options:
            raise translated("unsupported_option")
        await self._run(self.coordinator.thermostats.set_unit(self.device, option))


class MyQTemperatureAlert(_ThermostatSetting, SwitchEntity):
    """Alerts when the temperature leaves the band set by the two limits."""

    _attr_translation_key = "temperature_alert"
    _attr_icon = "mdi:thermometer-alert"

    @property
    def is_on(self):
        return api.alert_band(self.device)[0] if self.device else None

    async def async_turn_on(self, **kwargs) -> None:
        await self._run(self.coordinator.thermostats.set_alert_band(self.device, enabled=True))

    async def async_turn_off(self, **kwargs) -> None:
        await self._run(self.coordinator.thermostats.set_alert_band(self.device, enabled=False))


class MyQTemperatureAlertLimit(_ThermostatSetting, NumberEntity):
    """One end of the temperature alert's band; settable while the alert is on."""

    _attr_device_class = NumberDeviceClass.TEMPERATURE
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator, device, edge: str) -> None:
        super().__init__(coordinator, device, f"temperature_alert_{edge}")
        self.edge = edge
        self._attr_translation_key = f"temperature_alert_{edge}"

    @property
    def available(self) -> bool:
        enabled, lower, upper = api.alert_band(self.device)
        return super().available and enabled and lower is not None and upper is not None

    @property
    def native_unit_of_measurement(self):
        return (
            UnitOfTemperature.CELSIUS
            if api.unit(self.device) == "celsius"
            else UnitOfTemperature.FAHRENHEIT
        )

    @property
    def native_step(self):
        return 0.1 if api.unit(self.device) == "celsius" else 1

    @property
    def native_min_value(self):
        bounds = api.band_range(self.device)
        return bounds[0] if bounds else 0

    @property
    def native_max_value(self):
        bounds = api.band_range(self.device)
        return bounds[1] if bounds else 0

    @property
    def native_value(self):
        _enabled, lower, upper = api.alert_band(self.device)
        return lower if self.edge == "lower" else upper

    async def async_set_native_value(self, value: float) -> None:
        band = self.coordinator.thermostats.set_alert_band
        await self._run(
            band(self.device, lower=value)
            if self.edge == "lower"
            else band(self.device, upper=value)
        )
