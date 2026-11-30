"""Smart Secure: chosen cameras that see a person close doors, lock locks, sound a siren
or turn on a light, during the configuration's schedules (workflows autosecures).

From the app's Smart Secure screens (nd1/b, z92/q, sh0/*). A configuration is set up in
the MyQ app, with a subscription; this module reads it, turns it on or off, snoozes it
for two or four hours, and changes its schedules. Each write is sent once and confirmed
by reading the configuration again.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

from .alerts import snooze_time
from .const import NATIVE_HEADERS
from .errors import CommandRejected, ProtocolError
from .management import WORKFLOWS
from .models import Device

# The list is read at v1.1, which carries the actions' target states; the writes
# that need no state use v1.0, as the app sends them.
SNOOZE_HOURS = {"two_hours": 2, "four_hours": 4}
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_TIME = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d")
MAX_TEXT = 128


def _text(value: Any) -> str:
    return value if isinstance(value, str) and len(value) <= MAX_TEXT else ""


def _rows(data: Any, key: str) -> list[dict[str, Any]]:
    """A null list is empty, as the app's adapters read it; anything else is invalid."""
    if not isinstance(data, dict):
        raise ProtocolError("MyQ Smart Secure response is invalid")
    rows = data.get(key)
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise ProtocolError("MyQ Smart Secure response is invalid")
    return [row for row in rows if isinstance(row, dict)]


def _when(value: Any) -> datetime | None:
    """Snooze times, UTC, with or without milliseconds (sh0/l reads both)."""
    if not isinstance(value, str) or len(value) > 40:
        return None
    for layout in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            return datetime.strptime(value, layout).replace(tzinfo=UTC)
        except ValueError:
            continue
    return None


@dataclass(frozen=True)
class SmartSecureSchedule:
    id: str = field(repr=False)
    label: str = field(repr=False)
    enabled: bool
    # Capitalised weekday names joined by ", ", as the app writes them.
    days: str = field(repr=False)
    start_time: str = field(repr=False)
    end_time: str = field(repr=False)
    active: bool | None = None

    def summary(self) -> dict[str, Any]:
        return {
            "schedule_id": self.id,
            "label": self.label,
            "enabled": self.enabled,
            "days": [day.strip().lower() for day in self.days.split(",") if day.strip()],
            "start_time": self.start_time,
            "end_time": self.end_time,
            "active": self.active,
        }


@dataclass(frozen=True)
class SmartSecure:
    id: str = field(repr=False)
    enabled: bool
    # Serial numbers of the trigger cameras, and (serial, state) of each action device.
    triggers: tuple[str, ...] = field(repr=False)
    actions: tuple[tuple[str, str], ...] = field(repr=False)
    schedules: tuple[SmartSecureSchedule, ...] = field(repr=False)
    # Whether the configuration has a snooze record, and whether it is in force.
    snooze_record: bool = False
    snoozed: bool = False
    snoozed_until: datetime | None = None
    status: str | None = None

    def summary(self, names: dict[str, str] | None = None) -> dict[str, Any]:
        names = names or {}
        return {
            "configuration_id": self.id,
            "enabled": self.enabled,
            "status": self.status,
            "cameras": [names.get(serial, serial) for serial in self.triggers],
            "actions": [
                {"device": names.get(serial, serial), "state": state}
                for serial, state in self.actions
            ],
            "snoozed_until": self.snoozed_until.isoformat()
            if self.snoozed and self.snoozed_until
            else None,
            "schedules": [schedule.summary() for schedule in self.schedules],
        }


def parse(data: Any) -> tuple[SmartSecure, ...]:
    """The v1.1 list: {count, items[]} (qh0/a, ic2/h)."""
    result, seen = [], set()
    for item in _rows(data, "items"):
        identifier = item.get("id")
        if not isinstance(identifier, str) or not identifier or identifier in seen:
            raise ProtocolError("MyQ Smart Secure configuration has no identity")
        seen.add(identifier)
        triggers = tuple(
            row["serial_number"]
            for row in _rows(item.get("event") or {}, "devices")
            if isinstance(row.get("serial_number"), str)
            and row["serial_number"]
            and row.get("enabled", True) is not False
        )
        actions = tuple(
            (row["serial_number"], _text(row.get("state")))
            for row in _rows(item.get("action") or {}, "devices")
            if isinstance(row.get("serial_number"), str)
            and row["serial_number"]
            and row.get("enabled", True) is not False
        )
        schedules, schedule_ids = [], set()
        for row in _rows(item, "schedules"):
            schedule_id = row.get("id")
            if not isinstance(schedule_id, str) or not schedule_id or schedule_id in schedule_ids:
                raise ProtocolError("MyQ Smart Secure schedule is invalid")
            schedule_ids.add(schedule_id)
            active = row.get("is_active")
            schedules.append(
                SmartSecureSchedule(
                    schedule_id,
                    _text(row.get("label")),
                    row.get("enabled") is True,
                    _text(row.get("days")),
                    _text(row.get("start_time")),
                    _text(row.get("end_time")),
                    active if type(active) is bool else None,
                )
            )
        snooze = item.get("snooze")
        snooze = snooze if isinstance(snooze, dict) else None
        status = item.get("status")
        result.append(
            SmartSecure(
                identifier,
                item.get("enabled") is True,
                triggers,
                actions,
                tuple(schedules),
                snooze is not None,
                bool(snooze and snooze.get("is_active") is True),
                _when(snooze.get("end_date_time")) if snooze else None,
                status if isinstance(status, str) and len(status) <= 64 else None,
            )
        )
    return tuple(result)


def _identifier(value: Any) -> str:
    if not isinstance(value, str) or not value or len(value) > 128 or "/" in value:
        raise CommandRejected("Invalid Smart Secure identifier")
    return quote(value, safe="")


def schedule_payload(
    label: str, days: list[str], start_time: str, end_time: str, enabled: bool
) -> dict[str, Any]:
    """{label, days, start_time, end_time, enabled}: capitalised days, local HH:mm:ss.

    An end before the start runs into the next day; "all day" is 00:00:00 to 23:59:59.
    """
    label = label.strip() if isinstance(label, str) else ""
    if (
        not label
        or len(label) > 64
        or not isinstance(days, list)
        or not days
        or any(day not in WEEKDAYS for day in days)
        or len(set(days)) != len(days)
        or type(enabled) is not bool
        or any(not isinstance(t, str) or not _TIME.fullmatch(t) for t in (start_time, end_time))
        or start_time == end_time
    ):
        raise CommandRejected("Invalid Smart Secure schedule label, days or times")
    return {
        "label": label,
        "days": ", ".join(day.capitalize() for day in WEEKDAYS if day in days),
        "start_time": start_time,
        "end_time": end_time,
        "enabled": enabled,
    }


def _matches(schedule: SmartSecureSchedule, payload: dict[str, Any]) -> bool:
    return (
        schedule.label == payload["label"]
        and schedule.enabled is payload["enabled"]
        and schedule.days.lower() == payload["days"].lower()
        and schedule.start_time == payload["start_time"]
        and schedule.end_time == payload["end_time"]
    )


class SmartSecureApi:
    """Reads and writes one account's Smart Secure configurations."""

    def __init__(self, management: Any) -> None:
        # The account owner's (as the app's other subscription features); writes check
        # it afresh and are confirmed with Management's read-back loop.
        self.management = management
        self.client = management.client

    @staticmethod
    def _path(account_id: str, version: str = "v1.0") -> str:
        return f"/api/{version}/accounts/{quote(account_id, safe='')}/workflows/autosecures"

    async def configurations(self, account_id: str) -> tuple[SmartSecure, ...]:
        response = await self.client.request(
            "GET", WORKFLOWS, self._path(account_id, "v1.1"), headers=NATIVE_HEADERS
        )
        return parse(response.json())

    async def _configuration(self, device: Device, configuration_id: str) -> SmartSecure:
        _identifier(configuration_id)
        for item in await self.configurations(device.account_id):
            if item.id == configuration_id:
                return item
        raise CommandRejected("This Smart Secure configuration is no longer in the account")

    async def _write(
        self,
        device: Device,
        configuration_id: str,
        method: str,
        suffix: str,
        body: dict[str, Any] | None,
        confirm: Any,
    ) -> None:
        async with self.management._operation(device, account_scope=True):
            await self.management.require_access(device.account_id, "devices", "Manage", owner=True)
            path = self._path(device.account_id) + f"/{_identifier(configuration_id)}" + suffix
            kwargs = {"json": body} if body is not None else {}
            await self.client.device_mutation(
                device, method, WORKFLOWS, path, headers=NATIVE_HEADERS, **kwargs
            )

            async def confirmed() -> bool:
                return bool(confirm(await self._configuration(device, configuration_id)))

            await self.management._confirm(confirmed)

    async def set_enabled(self, device: Device, configuration_id: str, enabled: bool) -> None:
        """PUT .../{id} with only {"enabled"}; the app leaves the rest out."""
        if type(enabled) is not bool:
            raise CommandRejected("Smart Secure must be on or off")
        await self._configuration(device, configuration_id)
        await self._write(
            device,
            configuration_id,
            "PUT",
            "",
            {"enabled": enabled},
            lambda item: item.enabled is enabled,
        )

    async def snooze(
        self, device: Device, configuration_id: str, duration: str, now: datetime | None = None
    ) -> None:
        """Snooze for two or four hours: POST without a snooze record, PUT with one."""
        if duration not in SNOOZE_HOURS:
            raise CommandRejected("Snooze Smart Secure for two or four hours")
        current = await self._configuration(device, configuration_id)
        if current.snoozed:
            raise CommandRejected("Smart Secure is already snoozed; end the snooze first")
        now = now or datetime.now(UTC)
        body = {"end_date_time": snooze_time(now + timedelta(hours=SNOOZE_HOURS[duration]))}
        await self._write(
            device,
            configuration_id,
            "PUT" if current.snooze_record else "POST",
            "/snooze",
            body,
            lambda item: item.snoozed,
        )

    async def end_snooze(self, device: Device, configuration_id: str) -> None:
        current = await self._configuration(device, configuration_id)
        if not current.snoozed:
            raise CommandRejected("Smart Secure is not snoozed")
        await self._write(
            device, configuration_id, "DELETE", "/snooze", None, lambda item: not item.snoozed
        )

    async def save_schedule(
        self,
        device: Device,
        configuration_id: str,
        *,
        label: str,
        days: list[str],
        start_time: str,
        end_time: str,
        enabled: bool,
        schedule_id: str | None = None,
    ) -> None:
        payload = schedule_payload(label, days, start_time, end_time, enabled)
        before = await self._configuration(device, configuration_id)
        if schedule_id is not None and not any(s.id == schedule_id for s in before.schedules):
            raise CommandRejected("This Smart Secure schedule is no longer in the configuration")
        known = {s.id for s in before.schedules}

        def saved(item: SmartSecure) -> bool:
            return any(
                (s.id == schedule_id if schedule_id is not None else s.id not in known)
                and _matches(s, payload)
                for s in item.schedules
            )

        suffix = "/schedules" + (f"/{_identifier(schedule_id)}" if schedule_id else "")
        await self._write(
            device, configuration_id, "PUT" if schedule_id else "POST", suffix, payload, saved
        )

    async def delete_schedule(
        self, device: Device, configuration_id: str, schedule_id: str
    ) -> None:
        """Deleting the last schedule turns Smart Secure off, as the app warns."""
        before = await self._configuration(device, configuration_id)
        if not any(s.id == schedule_id for s in before.schedules):
            raise CommandRejected("This Smart Secure schedule is no longer in the configuration")
        await self._write(
            device,
            configuration_id,
            "DELETE",
            f"/schedules/{_identifier(schedule_id)}",
            None,
            lambda item: all(s.id != schedule_id for s in item.schedules),
        )
