"""Native HVAC actions, with reported modes, units, limits and access gates."""

import math
import time
from collections.abc import Awaitable, Callable
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, TypeGuard
from urllib.parse import quote

from .client import Client
from .const import ACTIONS, PARTNER_DEVICES
from .errors import CommandRejected, ProtocolError
from .models import Device

MODES = ("off", "heat", "cool", "heat_cool")
FAN_MODES = ("auto", "on", "circulate")
UNITS = ("celsius", "fahrenheit")


def number(value: Any) -> float | None:
    if type(value) not in (int, float):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except OverflowError:
        return None


def _enum(value: Any) -> str | None:
    """yc1 enums use Gson's default adapter, so the app reads names like HEAT_COOL.

    Writes stay lowercase (the native mwString). Compare without regard to case.
    """
    return value.lower() if isinstance(value, str) else None


def unit(device: Device | None) -> str | None:
    if device is None:
        return None
    # HvacDevice defaults a missing or null unit to Fahrenheit; an unknown one grants
    # nothing.
    value = device.state.get("temperature_unit")
    value = "fahrenheit" if value is None else _enum(value)
    return value if value in UNITS else None


def setting(device: Device | None, key: str) -> str | None:
    """Current hvac_mode_setting / fan_mode_setting, normalized to lowercase."""
    return _enum(current(device).get(key))


def current(device: Device | None) -> dict:
    value = device.state.get("current_climate_setting") if device else None
    return value if isinstance(value, dict) else {}


def modes(device: Device | None, *, fan: bool = False) -> list[str]:
    key = "available_fan_mode_settings" if fan else "available_hvac_mode_settings"
    values = device.specifications.get(key) if device else None
    if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
        return []
    reported = {_enum(value) for value in values}
    if not fan:
        # The app's on/off toggle is always shown; only heat/cool/auto follow the list.
        reported.add("off")
    return [value for value in (FAN_MODES if fan else MODES) if value in reported]


def can_control(device: Device | None) -> TypeGuard[Device]:
    return bool(
        device
        and device.is_climate
        and device.online
        and not device.monitor_only
        # GridHvacItemMapper presents !isManaged as subscription expired; HvacDevice
        # defaults a missing value to managed.
        and device.state.get("is_managed", True) is True
        and unit(device) is not None
    )


def limits(device: Device | None, kind: str) -> tuple[float, float] | None:
    if device is None or (temperature_unit := unit(device)) is None:
        return None
    low = number(device.specifications.get(f"min_{kind}_set_point_{temperature_unit}"))
    high = number(device.specifications.get(f"max_{kind}_set_point_{temperature_unit}"))
    # Setpoint bounds come from Specifications alone (HvacDevice H1). The
    # temperature_threshold is an out-of-range alert band, not a setpoint limit.
    if low is None or high is None or low > high:
        return None
    return low, high


# The Temperature Configuration screen (x60/g0, y60/p, s60/o): an alert band whose ends
# stay this far apart, within the set points' overall range (or these defaults), and
# that starts from these values when the thermostat reports none.
BAND_GAP = {"celsius": Decimal(6), "fahrenheit": Decimal(12)}
BAND_RANGE = {"celsius": (12.78, 32.22), "fahrenheit": (45.0, 85.0)}
BAND_START = {
    "celsius": (Decimal("15.6"), Decimal("29.6")),
    "fahrenheit": (Decimal(65), Decimal(85)),
}
# g01/n: the band's unit is sent as a letter.
BAND_UNIT = {"celsius": "C", "fahrenheit": "F"}


def band_range(device: Device | None) -> tuple[float, float] | None:
    """The alert band's range: the lowest and highest of the four set-point limits."""
    if device is None or (temperature_unit := unit(device)) is None:
        return None
    values = [
        reading
        for edge in ("min", "max")
        for kind in ("heating", "cooling")
        if (
            reading := number(
                device.specifications.get(f"{edge}_{kind}_set_point_{temperature_unit}")
            )
        )
        is not None
    ]
    if not values:
        return BAND_RANGE[temperature_unit]
    low, high = min(values), max(values)
    return (low, high) if low < high else BAND_RANGE[temperature_unit]


def alert_band(device: Device | None) -> tuple[bool, float | None, float | None]:
    """(enabled, lower, upper) in the thermostat's unit, as x60/g0 reads them.

    A missing ``enabled`` is off; the ends count only when both are above 0.
    """
    value = device.specifications.get("temperature_threshold") if device else None
    temperature_unit = unit(device)
    if not isinstance(value, dict) or temperature_unit is None:
        return False, None, None
    lower = number(value.get(f"lower_limit_{temperature_unit}"))
    upper = number(value.get(f"upper_limit_{temperature_unit}"))
    if lower is None or upper is None or lower <= 0 or upper <= 0:
        lower = upper = None
    return value.get("enabled") is True, lower, upper


def threshold(device: Device | None) -> dict[str, Any] | None:
    """The alert band shown on the app's Temperature Configuration screen."""
    value = device.specifications.get("temperature_threshold") if device else None
    if not isinstance(value, dict) or type(value.get("enabled")) is not bool:
        return None
    result: dict[str, Any] = {"enabled": value["enabled"]}
    for edge in ("lower", "upper"):
        for temperature_unit in UNITS:
            reading = number(value.get(f"{edge}_limit_{temperature_unit}"))
            if reading is not None:
                result[f"{edge}_limit_{temperature_unit}"] = reading
    return result


def target(device: Device | None, kind: str) -> float | None:
    return number(current(device).get(f"{kind}_set_point_{unit(device)}"))


# s60/HvacSetting: the minimum gap between heating and cooling targets, and the targets
# the app starts from when the thermostat reports neither.
GAP = {"celsius": Decimal(3), "fahrenheit": Decimal(5)}
DEFAULTS = {"celsius": (Decimal(20), Decimal(26)), "fahrenheit": (Decimal(68), Decimal(78))}
STEP = {"celsius": Decimal("0.1"), "fahrenheit": Decimal(1)}
NEEDED: dict[str, tuple[str, ...]] = {
    "off": (),
    "heat": ("heating",),
    "cool": ("cooling",),
    "heat_cool": ("heating", "cooling"),
}
# How long values just sent stand in for a readback that may still show the old ones.
DRAFT_SECONDS = 30.0


def _rounded(value: Any, temperature_unit: str) -> Decimal | None:
    """HvacSetting rounds before sending: whole degrees Fahrenheit, tenths Celsius, half up."""
    value = number(value)
    if value is None:
        return None
    try:
        return Decimal(repr(value)).quantize(STEP[temperature_unit], rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return None  # A magnitude no thermostat reports, beyond the rounding precision.


def _filled(
    heat: Decimal | None, cool: Decimal | None, temperature_unit: str
) -> tuple[Decimal, Decimal]:
    """HvacSetting.Companion.c: derive a missing target from the other one."""
    gap = GAP[temperature_unit]
    if heat is not None and cool is not None:
        return heat, cool
    if heat is not None:
        return heat, heat + gap
    if cool is not None:
        return cool - gap, cool
    return DEFAULTS[temperature_unit]


def _within(device: Device, kind: str, value: Decimal) -> bool:
    bounds = limits(device, kind)
    return bounds is not None and bounds[0] <= float(value) <= bounds[1]


class Thermostats:
    def __init__(
        self,
        client: Client,
        require_owner: Callable[[str], Awaitable[Any]] | None = None,
    ) -> None:
        self.client = client
        # The settings screen is the account owner's (t60/f0); this checks it afresh.
        self._require_owner = require_owner
        self._sent: dict[str, tuple[float, dict[str, Any]]] = {}

    def settings(self, device: Device) -> dict[str, Any]:
        """Mode, fan and targets to build the next request from.

        The app builds each request from its screen's draft, never from a readback that
        may lag (it waits two seconds before re-reading). Values sent in the last
        DRAFT_SECONDS override the reported ones, so a setpoint change right after a mode
        change cannot send the old mode back.
        """
        values: dict[str, Any] = {
            "mode": setting(device, "hvac_mode_setting"),
            "fan": setting(device, "fan_mode_setting"),
            "heating": target(device, "heating"),
            "cooling": target(device, "cooling"),
        }
        sent = self._sent.get(device.key)
        if sent is not None and time.monotonic() - sent[0] < DRAFT_SECONDS:
            values.update(sent[1])
        return values

    async def _send(self, device: Device, payload: dict) -> None:
        path = (
            f"/api/v1.0/accounts/{quote(device.account_id, safe='')}/devices/"
            f"{quote(device.serial, safe='')}"
        )
        await self.client.device_mutation(device, "PUT", ACTIONS, path, json=payload)

    def _targets(
        self, device: Device, draft: dict[str, Any], heating: Any, cooling: Any
    ) -> dict[str, Decimal]:
        """The app's HvacSetting rules: round, fill a missing target, keep the gap."""
        temperature_unit = unit(device)
        assert temperature_unit is not None  # can_control checked it
        gap = GAP[temperature_unit]
        for supplied in (heating, cooling):
            # Only a missing target is derived; an unusable supplied one is refused.
            if supplied is not None and _rounded(supplied, temperature_unit) is None:
                raise CommandRejected("Thermostat temperature is not a number")
        heat, cool = _filled(
            _rounded(heating if heating is not None else draft["heating"], temperature_unit),
            _rounded(cooling if cooling is not None else draft["cooling"], temperature_unit),
            temperature_unit,
        )
        if cool - heat < gap:
            # HvacSettingUpdater moves the other target when one is changed.
            if heating is not None and cooling is not None:
                raise CommandRejected("Heating and cooling targets are too close together")
            if cooling is not None:
                heat = cool - gap
            else:
                cool = heat + gap
        return {"heating": heat, "cooling": cool}

    async def _write(
        self,
        device: Device,
        mode: str,
        *,
        heating: Any = None,
        cooling: Any = None,
        fan: str | None = None,
    ) -> None:
        """One mode action carrying its targets and the fan, as HvacControlViewModel sends."""
        draft = self.settings(device)
        needed = NEEDED[mode]
        if any(
            value is not None and kind not in needed
            for kind, value in (("heating", heating), ("cooling", cooling))
        ):
            raise CommandRejected("Temperature does not apply to this thermostat mode")
        payload: dict[str, Any] = {
            "action": mode,
            "device_family": "hvacs",
            "temperature_unit": unit(device),
        }
        sent: dict[str, Any] = {"mode": mode}
        if needed:
            targets = self._targets(device, draft, heating, cooling)
            for kind in needed:
                if not _within(device, kind, targets[kind]):
                    raise CommandRejected("Thermostat temperature is outside its reported limits")
                payload[f"{kind}_set_point"] = sent[kind] = float(targets[kind])
        fan = fan or draft["fan"]
        if fan in modes(device, fan=True):
            payload["fan_mode"] = sent["fan"] = fan
        await self._send(device, payload)
        self._sent[device.key] = (time.monotonic(), sent)

    async def set_mode(
        self,
        device: Device | None,
        mode: str,
        *,
        heating: float | None = None,
        cooling: float | None = None,
    ) -> None:
        if not can_control(device) or mode not in modes(device):
            raise CommandRejected("Thermostat does not permit this mode")
        await self._write(device, mode, heating=heating, cooling=cooling)

    async def set_temperature(
        self,
        device: Device | None,
        *,
        temperature: float | None = None,
        heating: float | None = None,
        cooling: float | None = None,
        mode: str | None = None,
    ) -> None:
        """A single target applies to heat or cool; a range applies to heat_cool."""
        if not can_control(device):
            raise CommandRejected("Thermostat does not permit this mode")
        mode = mode or self.settings(device)["mode"]
        if temperature is not None:
            if mode == "heat":
                heating = temperature
            elif mode == "cool":
                cooling = temperature
            else:
                raise CommandRejected("A single temperature needs heat or cool mode")
        await self.set_mode(device, mode or "", heating=heating, cooling=cooling)

    async def set_fan(self, device: Device | None, fan: str) -> None:
        """The app changes the fan only inside the current mode's action (no set_fan_mode)."""
        if not can_control(device) or fan not in modes(device, fan=True):
            raise CommandRejected("Thermostat does not permit this fan mode")
        mode = self.settings(device)["mode"]
        if mode not in modes(device):
            raise CommandRejected("Thermostat mode is not known")
        await self._write(device, mode, fan=fan)

    def _settings_path(self, device: Device) -> str:
        return (
            f"/api/v1.0/accounts/{quote(device.account_id, safe='')}/devices/thermostats/"
            f"{quote(device.serial, safe='')}"
        )

    async def _owner(self, device: Device | None) -> Device:
        if not can_control(device):
            raise CommandRejected("Thermostat settings are unavailable")
        if self._require_owner is not None:
            await self._require_owner(device.account_id)
        return device

    async def set_unit(self, device: Device | None, temperature_unit: str) -> None:
        """The thermostat's own unit: PUT .../settings with device_temperature_unit."""
        if temperature_unit not in UNITS:
            raise CommandRejected("Choose Celsius or Fahrenheit")
        device = await self._owner(device)
        await self.client.device_mutation(
            device,
            "PUT",
            PARTNER_DEVICES,
            self._settings_path(device) + "/settings",
            json={"name": "device_temperature_unit", "value": temperature_unit},
        )
        # Targets just sent were in the other unit.
        self._sent.pop(device.key, None)

    async def set_alert_band(
        self,
        device: Device | None,
        *,
        enabled: bool | None = None,
        lower: float | None = None,
        upper: float | None = None,
    ) -> None:
        """Turn the temperature alert on or off, or move one or both of its ends.

        As the app's sliders: an end moved too close to the other pushes it along,
        both stay within band_range, and values are rounded as targets are.
        """
        device = await self._owner(device)
        temperature_unit = unit(device)
        bounds = band_range(device)
        assert temperature_unit is not None and bounds is not None  # can_control checked it
        current, low, high = alert_band(device)
        enabled = current if enabled is None else enabled
        if type(enabled) is not bool:
            raise CommandRejected("The temperature alert must be on or off")
        if not enabled:
            if lower is not None or upper is not None:
                raise CommandRejected("Turn the temperature alert on to set its range")
            body: dict[str, Any] = {"enabled": False}
        else:
            for supplied in (lower, upper):
                if supplied is not None and _rounded(supplied, temperature_unit) is None:
                    raise CommandRejected("Temperature is not a number")
            start_low, start_high = BAND_START[temperature_unit]
            new_low = _rounded(lower if lower is not None else low, temperature_unit)
            new_high = _rounded(upper if upper is not None else high, temperature_unit)
            if new_low is None and new_high is None:
                # y60/p: no band yet starts at 65-85 °F (15.6-29.6 °C), the high end no
                # higher than the highest heating target, the low end no lower than the
                # lowest cooling target.
                heat_max = _rounded(
                    device.specifications.get(f"max_heating_set_point_{temperature_unit}"),
                    temperature_unit,
                )
                cool_min = _rounded(
                    device.specifications.get(f"min_cooling_set_point_{temperature_unit}"),
                    temperature_unit,
                )
                new_low = start_low if cool_min is None else max(start_low, cool_min)
                new_high = start_high if heat_max is None else min(start_high, heat_max)
            gap = BAND_GAP[temperature_unit]
            if new_low is None:
                new_low = new_high - gap  # type: ignore[operator]
            if new_high is None:
                new_high = new_low + gap
            if new_high - new_low < gap:
                if lower is not None and upper is not None:
                    raise CommandRejected("The alert's low and high temperatures are too close")
                if upper is not None:
                    new_low = new_high - gap
                else:
                    new_high = new_low + gap
            if not (bounds[0] <= float(new_low) and float(new_high) <= bounds[1]):
                raise CommandRejected("Temperature is outside the thermostat's range")
            body = {
                "lower_limit": float(new_low),
                "upper_limit": float(new_high),
                "temperature_unit": BAND_UNIT[temperature_unit],
                "enabled": True,
            }
        await self.client.device_mutation(
            device, "POST", PARTNER_DEVICES, self._settings_path(device) + "/threshold", json=body
        )


def _program_value(value: Any) -> Any:
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, str):
        return value if len(value) <= 256 else None
    return number(value)


# j01/f (presets) and j01/g (schedules): the fields the app's preset screens read.
PRESET_FIELDS = (
    "climate_preset_key",
    "name",
    "hvac_mode_setting",
    "fan_mode_setting",
    "heating_set_point_celsius",
    "heating_set_point_fahrenheit",
    "cooling_set_point_celsius",
    "cooling_set_point_fahrenheit",
    "manual_override_allowed",
)


def _rows(data: Any, key: str) -> list[dict]:
    rows = data.get(key) if isinstance(data, dict) else None
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ProtocolError(f"MyQ thermostat {key} response is invalid")
    return rows


def parse_presets(data: Any) -> list[dict[str, Any]]:
    return [
        {key: _program_value(row.get(key)) for key in PRESET_FIELDS if key in row}
        for row in _rows(data, "presets")
    ]


def parse_schedules(data: Any) -> list[dict[str, Any]]:
    result = []
    for row in _rows(data, "schedules"):
        days = row.get("days")
        entries = row.get("scheduled_presets")
        result.append(
            {
                "climate_schedule_key": _program_value(row.get("climate_schedule_key")),
                "name": _program_value(row.get("name")),
                # k01/e: Monday = 1 ... Sunday = 7.
                "days": [d for d in days if type(d) is int and 1 <= d <= 7]
                if isinstance(days, list)
                else [],
                "scheduled_presets": [
                    {
                        "start_time": _program_value(item.get("start_time")),
                        "climate_preset_key": _program_value(item.get("climate_preset_key")),
                    }
                    for item in entries
                    if isinstance(item, dict)
                ]
                if isinstance(entries, list)
                else [],
            }
        )
    return result


async def programs(client: Client, device: Device | None) -> dict[str, list[dict[str, Any]]]:
    """Read-only presets and schedules (myq-partner-devices v1.0, h01/a).

    The app offers these only for a managed, online thermostat. There is no working
    preset activation call in the app, so none is offered here.
    """
    if (
        device is None
        or not device.is_climate
        or not device.online
        or device.state.get("is_managed", True) is not True
    ):
        raise CommandRejected("Thermostat programs are unavailable")
    base = (
        f"/api/v1.0/accounts/{quote(device.account_id, safe='')}/devices/thermostats/"
        f"{quote(device.serial, safe='')}"
    )
    presets = parse_presets(
        (await client.request("GET", PARTNER_DEVICES, base + "/presets")).json()
    )
    schedules = parse_schedules(
        (await client.request("GET", PARTNER_DEVICES, base + "/schedules")).json()
    )
    return {"presets": presets, "schedules": schedules}
