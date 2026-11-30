"""Further device settings the app offers, each written once and confirmed.

- Camera location (rd1/a, x5): where a standalone camera is, on MyQ's camera service.
- Wi-Fi chime (bz0/e, i60/r, r80/w): its volume and status light.
- Wrong-PIN lockout (xt0/a, r80/r0): how many wrong PINs lock the keypad, and for how long.
- Wi-Fi lock self-calibration (az0/c, sb0/y0): the lock finds which way its bolt turns.
- Video keypad doors (w11/a, vz0/z): the names of doors not yet paired with an opener.
"""

from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import quote

from .const import ACTIONS, CAMERAS, CREDENTIALS, GDO, VKP
from .errors import CommandRejected, ProtocolError
from .management import ReportedFailure, lockout_target
from .models import Device

# ne1/z2's labels without their spaces, which is how the app sends them.
CAMERA_LOCATIONS = (
    "InsideGarage",
    "FrontDoor",
    "BackDoor",
    "LivingRoom",
    "Bedroom",
    "Basement",
    "Other",
)
# x5.g4: cameras built into an opener, a keypad or a lock have no location of their own.
BUILT_IN_CAMERAS = frozenset(
    {
        "hawkeye-camera",
        "falcon-camera",
        "doublemint-camera",
        "vulcan-camera",
        "vkp-camera",
        "videokeypadcocam",
        "videokeypadcogccam",
    }
)
OPENER_CAMERA_CODE = "0005"


def product_code(serial: str) -> str:
    """The part of a serial between its first and last hyphens (devices/b)."""
    first, last = serial.find("-"), serial.rfind("-")
    return serial[first + 1 : last] if 0 <= first < last else ""


def has_location(device: Device | None) -> bool:
    """A standalone camera, whose location the app's camera settings show."""
    return (
        device is not None
        and device.is_camera
        and device.device_type not in BUILT_IN_CAMERAS
        and product_code(device.serial) != OPENER_CAMERA_CODE
    )


def parse_location(value: Any) -> str | None:
    """A reported location, spaced ("Inside Garage") or not, as one of CAMERA_LOCATIONS."""
    if not isinstance(value, str) or len(value) > 64:
        return None
    key = "".join(value.split()).lower()
    return next((choice for choice in CAMERA_LOCATIONS if choice.lower() == key), None)


# r80/w, i60/p: the chime's status light, and a volume slider from 0 to 100.
CHIME_VOLUME = (0, 100)
# qi and vi: the wrong-PIN choices the app offers; u50/f's defaults when not reported.
LOCKOUT_ATTEMPTS = (3, 5, 7, 10)
LOCKOUT_SECONDS = (60, 120, 180, 240, 300, 600, 900, 1800)
LOCKOUT_DEFAULTS = {"frequency": 5, "duration_seconds": 180}
# devices/l: a Wi-Fi lock's orientation; the app offers calibration for the last two.
CALIBRATED = frozenset({"lefthand", "righthand"})
NEEDS_CALIBRATION = frozenset({"unknown", "calibrationfailure"})
CALIBRATION_CHECKS = 5
CALIBRATION_INTERVAL = 2.0
DOOR_NAME_LENGTH = 24


def is_chime(device: Device | None) -> bool:
    return device is not None and device.device_type == "wifichimegateway"


def chime_volume(device: Device | None) -> int | None:
    value = device.state.get("volume") if is_chime(device) else None  # type: ignore[union-attr]
    low, high = CHIME_VOLUME
    return value if type(value) is int and low <= value <= high else None


def lockout_settings(device: Device | None) -> dict[str, Any] | None:
    """The reported wrong-PIN settings (u50/w), or None when the device reports none."""
    if device is None:
        return None
    enabled = device.state.get("failed_credential_lockout_enabled")
    if type(enabled) is not bool:
        return None
    result: dict[str, Any] = {"is_enabled": enabled}
    for key, choices in (("frequency", LOCKOUT_ATTEMPTS), ("duration_seconds", LOCKOUT_SECONDS)):
        value = device.state.get(f"failed_credential_lockout_{key}")
        value = LOCKOUT_DEFAULTS[key] if value is None else value
        result[key] = value if type(value) is int and value in choices else None
    return result


def orientation(device: Device | None) -> str | None:
    value = device.state.get("orientation") if device is not None else None
    return value.lower() if isinstance(value, str) else None


def can_calibrate(device: Device | None) -> bool:
    """home/data/j, y80/h: an online Wi-Fi lock that has not found its orientation."""
    return (
        device is not None
        and device.device_type == "wifilockgateway"
        and device.online
        and orientation(device) in NEEDS_CALIBRATION
    )


def parse_keypad_doors(data: Any) -> list[dict[str, Any]]:
    """door_openers/transmitter: {serial_number, door_controller[...]}, as vz0/z reads it."""
    rows = data.get("door_controller") if isinstance(data, dict) else None
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise ProtocolError("MyQ keypad door list is invalid")
    doors = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        number = row.get("door_number")
        number = int(number) if isinstance(number, str) and number.isdigit() else number
        if type(number) is not int or not 1 <= number <= 9:
            continue
        name = row.get("door_name")
        opener = row.get("gdo_serial_number")
        doors.append(
            {
                "door_number": number,
                "name": name if isinstance(name, str) and len(name) <= 64 else "",
                # A door paired with an opener takes the opener's name.
                "paired": isinstance(opener, str) and bool(opener),
                "primary": row.get("is_primary") is True,
            }
        )
    return doors


class DeviceOptions:
    def __init__(self, management: Any) -> None:
        self.management = management
        self.client = management.client

    @staticmethod
    def _location_path(device: Device) -> str:
        return (
            f"/api/v6.0/accounts/{quote(device.account_id, safe='')}/cameras/"
            f"{quote(device.serial, safe='')}/location"
        )

    async def camera_location(self, device: Device) -> str | None:
        """The camera's location; None when it has none set."""
        response = await self.client.request("GET", CAMERAS, self._location_path(device))
        data = response.json()
        if not isinstance(data, dict):
            raise ProtocolError("MyQ camera location response is invalid")
        return parse_location(data.get("location"))

    async def set_camera_location(self, device: Device, location: str) -> None:
        """PUT .../location/{location} with no body; owner only, standalone cameras only."""
        if location not in CAMERA_LOCATIONS:
            raise CommandRejected("Unsupported camera location")
        if not has_location(device) or not device.online:
            raise CommandRejected("This camera has no location setting")
        async with self.management._operation(device):
            await self.management.require_access(device.account_id, "devices", "Manage", owner=True)
            await self.client.device_mutation(
                device,
                "PUT",
                CAMERAS,
                self._location_path(device) + "/" + quote(location, safe=""),
            )

            async def confirmed() -> bool:
                return await self.camera_location(device) == location

            await self.management._confirm(confirmed)

    async def _refresh(self, device: Device | None) -> Device:
        if device is None:
            raise CommandRejected("Device is no longer registered")
        return await self.management._current(device)

    async def set_chime(
        self, device: Device | None, *, volume: int | None = None, light: bool | None = None
    ) -> None:
        """PUT .../chimesetting (v1) with only the changed field, as the app sends it."""
        if (volume is None) == (light is None):
            raise CommandRejected("Change the chime's volume or its light")
        low, high = CHIME_VOLUME
        if volume is not None and (type(volume) is not int or not low <= volume <= high):
            raise CommandRejected("Chime volume must be a whole number from 0 to 100")
        if light is not None and type(light) is not bool:
            raise CommandRejected("The chime light must be on or off")
        body: dict[str, Any] = {"volume": volume} if volume is not None else {"led_enabled": light}
        if device is None:
            raise CommandRejected("Device is no longer registered")
        async with self.management._operation(device):
            current = await self._refresh(device)
            if not is_chime(current) or not current.online:
                raise CommandRejected("This chime is unavailable")
            await self.management.require_access(device.account_id, "devices", "Manage", owner=True)
            await self.client.device_mutation(
                current,
                "PUT",
                ACTIONS,
                f"/api/v1/accounts/{quote(device.account_id, safe='')}/devices/"
                f"{quote(current.serial, safe='')}/chimesetting",
                json=body,
            )
            key, value = next(iter(body.items()))

            async def confirmed() -> bool:
                return (await self._refresh(current)).state.get(key) == value

            await self.management._confirm(confirmed)

    async def set_lockout(
        self,
        device: Device | None,
        *,
        enabled: bool | None = None,
        attempts: int | None = None,
        seconds: int | None = None,
    ) -> None:
        """POST .../lockout/settings with all four fields, the others as reported."""
        if device is None:
            raise CommandRejected("Device is no longer registered")
        async with self.management._operation(device):
            current = await self._refresh(device)
            reported = lockout_settings(current)
            if reported is None or not current.online:
                raise CommandRejected("This device has no wrong-PIN lockout settings")
            await self.management.require_access(
                device.account_id, "devices", "Manage", owner=True, co_owner=True
            )
            body = {
                "credential_type": "pin",
                "frequency": reported["frequency"] if attempts is None else attempts,
                "duration_seconds": reported["duration_seconds"] if seconds is None else seconds,
                "is_enabled": reported["is_enabled"] if enabled is None else enabled,
            }
            if (
                type(body["is_enabled"]) is not bool
                or type(body["frequency"]) is not int
                or body["frequency"] not in LOCKOUT_ATTEMPTS
                or type(body["duration_seconds"]) is not int
                or body["duration_seconds"] not in LOCKOUT_SECONDS
            ):
                raise CommandRejected("Unsupported wrong-PIN lockout setting")
            await self.client.device_mutation(
                current,
                "POST",
                CREDENTIALS,
                f"/api/v1.0/accounts/{quote(device.account_id, safe='')}/devices/"
                f"{quote(lockout_target(current), safe='')}/lockout/settings",
                json=body,
            )

            async def confirmed() -> bool:
                observed = lockout_settings(await self._refresh(current))
                return observed is not None and all(
                    observed[key] == body[key]
                    for key in ("is_enabled", "frequency", "duration_seconds")
                )

            await self.management._confirm(confirmed)

    async def calibrate_lock(self, device: Device | None) -> None:
        """{"action": "ExecuteSelfCalibration"}; done when the lock reports a hand."""
        if device is None:
            raise CommandRejected("Device is no longer registered")
        async with self.management._operation(device):
            current = await self._refresh(device)
            if not can_calibrate(current):
                raise CommandRejected("This lock does not need calibrating")
            await self.management.require_access(
                device.account_id, "devices", "Manage", owner=True, co_owner=True
            )
            await self.client.device_mutation(
                current,
                "PUT",
                ACTIONS,
                f"/api/v1.0/accounts/{quote(device.account_id, safe='')}/devices/"
                f"{quote(current.serial, safe='')}",
                json={"action": "ExecuteSelfCalibration"},
            )
            # sb0/y0: up to five re-reads, two seconds apart.
            for _ in range(CALIBRATION_CHECKS):
                await asyncio.sleep(CALIBRATION_INTERVAL)
                if orientation(await self._refresh(current)) in CALIBRATED:
                    return
            raise ReportedFailure("The lock did not finish calibrating")

    @staticmethod
    def _keypad(device: Device | None) -> Device:
        if device is None or device.device_type != "vkpgateway" or not device.online:
            raise CommandRejected("This device is not an online video keypad")
        return device

    async def keypad_doors(self, device: Device) -> list[dict[str, Any]]:
        keypad = self._keypad(device)
        response = await self.client.request(
            "GET",
            GDO,
            f"/api/v6.0/accounts/{quote(keypad.account_id, safe='')}/door_openers/transmitter",
            params={"mainControlSerialNumber": keypad.serial},
        )
        return parse_keypad_doors(response.json())

    async def rename_keypad_door(self, device: Device, door_number: int, name: str) -> None:
        """Rename a keypad door not paired with an opener (1 to 24 characters)."""
        keypad = self._keypad(device)
        name = name.strip() if isinstance(name, str) else ""
        if not name or len(name) > DOOR_NAME_LENGTH or not name.isprintable():
            raise CommandRejected("A door name must contain 1 to 24 characters")
        if type(door_number) is not int:
            raise CommandRejected("Unknown keypad door")
        async with self.management._operation(keypad):
            await self.management.require_access(keypad.account_id, "devices", "Manage", owner=True)
            door = next(
                (d for d in await self.keypad_doors(keypad) if d["door_number"] == door_number),
                None,
            )
            if door is None:
                raise CommandRejected("Unknown keypad door")
            if door["paired"] or not door["name"]:
                raise CommandRejected("A door paired with an opener takes the opener's name")
            await self.client.device_mutation(
                keypad,
                "PUT",
                VKP,
                f"/api/v6.0/accounts/{quote(keypad.account_id, safe='')}/vkp/"
                f"{quote(keypad.serial, safe='')}/doors/{door_number}/rename",
                json={"new_name": name},
            )

            async def confirmed() -> bool:
                return any(
                    d["door_number"] == door_number and d["name"] == name
                    for d in await self.keypad_doors(keypad)
                )

            await self.management._confirm(confirmed)
