"""Settings the app offers on their own screens: camera location, Smart Secure, voice
deterrent voice, Wi-Fi chime, wrong-PIN lockout and Wi-Fi lock calibration."""

import re

from homeassistant.components.button import ButtonEntity
from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.components.select import SelectEntity
from homeassistant.components.switch import SwitchEntity
from homeassistant.const import PERCENTAGE, EntityCategory
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er

from .api.camera_settings import supported as camera_supports
from .api.camera_settings import value as camera_value
from .api.camera_settings import voice_deterrent_voice
from .api.device_options import (
    CAMERA_LOCATIONS,
    CHIME_VOLUME,
    LOCKOUT_ATTEMPTS,
    LOCKOUT_SECONDS,
    can_calibrate,
    chime_volume,
    has_location,
    is_chime,
    lockout_settings,
)
from .entity import MyQEntity
from .exceptions import invalid, translated


def location_option(location: str) -> str:
    """InsideGarage -> inside_garage: the select's option, which names its translation."""
    return re.sub(r"(?<!^)(?=[A-Z])", "_", location).lower()


def _access(coordinator, device):
    return (
        getattr(coordinator.data, "account_access", {}).get(device.account_id) if device else None
    )


def _owner(coordinator, device) -> bool:
    access = _access(coordinator, device)
    return access is not None and access.owner


def _owner_or_co_owner(coordinator, device) -> bool:
    access = _access(coordinator, device)
    return access is not None and access.owner_or_co_owner


def smart_secure_home(coordinator, configuration):
    """The device a Smart Secure configuration's switch belongs to: its first trigger
    camera that Home Assistant has, by serial."""
    devices = coordinator.data.devices
    for serial in sorted(configuration.triggers):
        for device in devices.values():
            if device.serial == serial and device.is_camera:
                return device
    return None


def option_select_entities(coordinator, device):
    if device.key in getattr(coordinator.data, "camera_locations", {}) and _owner(
        coordinator, device
    ):
        yield MyQCameraLocation(coordinator, device, "camera_location")
    if device.key in getattr(coordinator.data, "voices", {}) and _owner(coordinator, device):
        yield MyQVoiceDeterrentVoice(coordinator, device, "voice_deterrent_voice")
    if lockout_settings(device) is not None and _owner_or_co_owner(coordinator, device):
        yield MyQPinLockoutChoice(coordinator, device, "frequency")
        yield MyQPinLockoutChoice(coordinator, device, "duration_seconds")


def option_switch_entities(coordinator, device):
    if is_chime(device) and type(device.state.get("led_enabled")) is bool:
        if _owner(coordinator, device):
            yield MyQChimeLight(coordinator, device, "chime_light")
    if lockout_settings(device) is not None and _owner_or_co_owner(coordinator, device):
        yield MyQPinLockout(coordinator, device, "pin_lockout")
    if not device.is_camera or not _owner(coordinator, device):
        return
    for configuration in getattr(coordinator.data, "smart_secure", {}).get(device.account_id, ()):
        home = smart_secure_home(coordinator, configuration)
        if home is not None and home.key == device.key:
            yield MyQSmartSecure(coordinator, device, configuration.id)


def option_number_entities(coordinator, device):
    if chime_volume(device) is not None and _owner(coordinator, device):
        yield MyQChimeVolume(coordinator, device, "chime_volume")


def option_button_entities(coordinator, device):
    if (
        device.device_type == "wifilockgateway"
        and "orientation" in device.state
        and _owner_or_co_owner(coordinator, device)
    ):
        yield MyQCalibrateLock(coordinator, device, "calibrate_lock")


class MyQCameraLocation(MyQEntity, SelectEntity):
    """Where a standalone camera is, as set in the app's camera settings."""

    _attr_translation_key = "camera_location"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_options = [location_option(location) for location in CAMERA_LOCATIONS]

    @property
    def available(self) -> bool:
        return (
            super().available
            and _owner(self.coordinator, self.device)
            and has_location(self.device)
            and self.device_key in self.coordinator.data.camera_locations
        )

    @property
    def current_option(self):
        location = self.coordinator.data.camera_locations.get(self.device_key)
        return location_option(location) if location else None

    async def async_select_option(self, option: str) -> None:
        device = self.device
        if option not in self.options or device is None or not self.available:
            raise invalid("unsupported_option")
        await self.coordinator.async_set_camera_location(
            device, CAMERA_LOCATIONS[self.options.index(option)]
        )


class MyQSmartSecure(MyQEntity, SwitchEntity):
    """Smart Secure: this camera, with any others chosen, acts on a person it sees."""

    _attr_translation_key = "smart_secure"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator, device, configuration_id: str) -> None:
        super().__init__(coordinator, device, f"smart_secure_{configuration_id}")
        self.configuration_id = configuration_id

    def _listed(self):
        device = self.device
        if device is None:
            return None
        for item in getattr(self.coordinator.data, "smart_secure", {}).get(device.account_id, ()):
            if item.id == self.configuration_id:
                return item
        return None

    @property
    def configuration(self):
        """Its configuration, while this camera is still the one its switch is on."""
        item = self._listed()
        home = smart_secure_home(self.coordinator, item) if item is not None else None
        return item if home is not None and home.key == self.device_key else None

    @property
    def available(self) -> bool:
        return (
            super().available
            and _owner(self.coordinator, self.device)
            and self.configuration is not None
        )

    @callback
    def _handle_coordinator_update(self) -> None:
        # Its first trigger camera changed (in the MyQ app): the switch is offered on that
        # camera now, so this one goes rather than staying as a duplicate, then an orphan.
        item = self._listed()
        home = smart_secure_home(self.coordinator, item) if item is not None else None
        if home is not None and home.key != self.device_key and self.registry_entry is not None:
            er.async_get(self.hass).async_remove(self.entity_id)
            return
        super()._handle_coordinator_update()

    @property
    def is_on(self):
        configuration = self.configuration
        return configuration.enabled if configuration is not None else None

    @property
    def extra_state_attributes(self):
        configuration = self.configuration
        if configuration is None:
            return None
        names = {device.serial: device.name for device in self.coordinator.data.devices.values()}
        summary = configuration.summary(names)
        return {
            "configuration_id": configuration.id,
            "cameras": summary["cameras"],
            "actions": summary["actions"],
            "snoozed_until": summary["snoozed_until"],
            "schedules": len(configuration.schedules),
        }

    async def _set(self, enabled: bool) -> None:
        device = self.device
        if device is None or not self.available:
            raise translated("setting_unavailable")
        await self.coordinator.async_smart_secure(
            device.account_id,
            self.coordinator.smart_secure.set_enabled(device, self.configuration_id, enabled),
        )

    async def async_turn_on(self, **kwargs) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self._set(False)


class MyQVoiceDeterrentVoice(MyQEntity, SelectEntity):
    """The voice the camera's voice deterrent speaks; chosen while it is on."""

    _attr_translation_key = "voice_deterrent_voice"
    _attr_entity_category = EntityCategory.CONFIG

    @property
    def voices(self):
        return getattr(self.coordinator.data, "voices", {}).get(self.device_key)

    @property
    def available(self) -> bool:
        details = self.camera_details
        return (
            super().available
            and _owner(self.coordinator, self.device)
            and self.voices is not None
            and bool(self.voices.items)
            and camera_supports(details, "voice_deterrent")
            and camera_value(details, "voice_deterrent") is True
        )

    @property
    def options(self) -> list[str]:
        voices = self.voices
        return [label for _, label in voices.items] if voices is not None else []

    @property
    def current_option(self):
        voices = self.voices
        return voices.label(voice_deterrent_voice(self.camera_details)) if voices else None

    async def async_select_option(self, option: str) -> None:
        voices, device = self.voices, self.device
        index = voices.index(option) if voices is not None else None
        if index is None or device is None or not self.available:
            raise invalid("unsupported_option")
        await self.coordinator.execute(
            self.coordinator.camera_settings.set_voice(device, index), camera=device.key
        )


class _DeviceOption(MyQEntity):
    _attr_entity_category = EntityCategory.CONFIG
    owner_only = True

    def __init__(self, coordinator, device, key: str) -> None:
        super().__init__(coordinator, device, key)
        self._attr_translation_key = key

    @property
    def available(self) -> bool:
        allowed = _owner if self.owner_only else _owner_or_co_owner
        return super().available and allowed(self.coordinator, self.device)

    async def _run(self, operation) -> None:
        if self.device is None or not self.available:
            operation.close()
            raise translated("setting_unavailable")
        await self.coordinator.execute(operation)


class MyQChimeLight(_DeviceOption, SwitchEntity):
    """The Wi-Fi chime's status light."""

    @property
    def available(self) -> bool:
        return super().available and self.is_on is not None

    @property
    def is_on(self):
        value = self.device.state.get("led_enabled") if is_chime(self.device) else None
        return value if type(value) is bool else None

    async def async_turn_on(self, **kwargs) -> None:
        await self._run(self.coordinator.options.set_chime(self.device, light=True))

    async def async_turn_off(self, **kwargs) -> None:
        await self._run(self.coordinator.options.set_chime(self.device, light=False))


class MyQChimeVolume(_DeviceOption, NumberEntity):
    """The Wi-Fi chime's volume, 0 to 100, as the app's slider."""

    _attr_mode = NumberMode.SLIDER
    _attr_native_min_value, _attr_native_max_value = CHIME_VOLUME
    _attr_native_step = 1
    _attr_native_unit_of_measurement = PERCENTAGE

    @property
    def available(self) -> bool:
        return super().available and self.native_value is not None

    @property
    def native_value(self):
        return chime_volume(self.device)

    async def async_set_native_value(self, value: float) -> None:
        if not float(value).is_integer():
            raise invalid("whole_number")
        await self._run(self.coordinator.options.set_chime(self.device, volume=int(value)))


class MyQPinLockout(_DeviceOption, SwitchEntity):
    """Whether too many wrong PINs lock the keypad for a while."""

    owner_only = False

    @property
    def available(self) -> bool:
        return super().available and lockout_settings(self.device) is not None

    @property
    def is_on(self):
        settings = lockout_settings(self.device)
        return settings["is_enabled"] if settings else None

    async def async_turn_on(self, **kwargs) -> None:
        await self._run(self.coordinator.options.set_lockout(self.device, enabled=True))

    async def async_turn_off(self, **kwargs) -> None:
        await self._run(self.coordinator.options.set_lockout(self.device, enabled=False))


class MyQPinLockoutChoice(_DeviceOption, SelectEntity):
    """How many wrong PINs lock the keypad (frequency), or for how long."""

    owner_only = False

    def __init__(self, coordinator, device, field: str) -> None:
        key = "pin_lockout_attempts" if field == "frequency" else "pin_lockout_duration"
        super().__init__(coordinator, device, key)
        self.field = field
        choices = LOCKOUT_ATTEMPTS if field == "frequency" else LOCKOUT_SECONDS
        self._attr_options = [str(choice) for choice in choices]

    @property
    def available(self) -> bool:
        return super().available and lockout_settings(self.device) is not None

    @property
    def current_option(self):
        settings = lockout_settings(self.device)
        value = settings.get(self.field) if settings else None
        return str(value) if value is not None else None

    async def async_select_option(self, option: str) -> None:
        if option not in self.options:
            raise invalid("unsupported_option")
        options = self.coordinator.options
        await self._run(
            options.set_lockout(self.device, attempts=int(option))
            if self.field == "frequency"
            else options.set_lockout(self.device, seconds=int(option))
        )


class MyQCalibrateLock(_DeviceOption, ButtonEntity):
    """Has a Wi-Fi lock find which way its bolt turns. The bolt moves: off by default."""

    _attr_entity_registry_enabled_default = False
    owner_only = False

    @property
    def available(self) -> bool:
        return super().available and can_calibrate(self.device)

    async def async_press(self) -> None:
        await self._run(self.coordinator.options.calibrate_lock(self.device))
