"""Notification rules and the camera motion snooze (alerts v6.1 / v6.0), from fo0/a and eo0/m.

A rule is written back as the complete AlertDto it was read as (ho0/a), changing
only is_enabled. A linked rule is one half of a pair (CombinedCameraAccessAlert): both
halves change together, through the linked route. Creating and deleting rules is not
offered.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

from .client import Client
from .const import NATIVE_HEADERS
from .errors import CommandRejected, ProtocolError
from .models import Device

ALERTS = "https://alerts.myq-cloud.com"
ALERT_FIELDS = (
    "id",
    "serial_number",
    "display_name",
    "is_enabled",
    "linked_alert_id",
    "details",
    "schedules",
    "is_auto_created",
)
# ho0/a: a linked_alert_id that is null, empty or all zeros means a rule on its own.
UNLINKED = frozenset({None, "", "00000000-0000-0000-0000-000000000000"})
# The app's snooze choices (zn0/SnoozeInterval): two hours, four hours, or until
# 06:00 local time the next day.
SNOOZE_HOURS = {"two_hours": 2, "four_hours": 4}
SNOOZE_UNTIL_MORNING = "until_morning"
SNOOZE_CHOICES = (*SNOOZE_HOURS, SNOOZE_UNTIL_MORNING)


@dataclass(frozen=True)
class AlertRule:
    id: str = field(repr=False)
    serial: str = field(repr=False)
    name: str = field(repr=False)
    enabled: bool
    dto: dict[str, Any] = field(repr=False, compare=False)

    def summary(self) -> dict[str, Any]:
        events = [
            item.get("event_type")
            for item in self.dto.get("details") or []
            if isinstance(item, dict) and isinstance(item.get("event_type"), str)
        ]
        return {"id": self.id, "name": self.name, "enabled": self.enabled, "events": events}

    @property
    def linked(self) -> bool:
        value = self.dto.get("linked_alert_id")
        return not (value is None or (isinstance(value, str) and value in UNLINKED))


def partner(rule: AlertRule, rules: tuple[AlertRule, ...]) -> AlertRule | None:
    """The other half of a linked rule: the rule whose linked_alert_id is this one's id."""
    return next(
        (
            other
            for other in rules
            if other.id != rule.id and other.dto.get("linked_alert_id") == rule.id
        ),
        None,
    )


def parse_rules(data: Any) -> tuple[AlertRule, ...]:
    """AlertsListDto is {"items": [...]} with no count."""
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise ProtocolError("MyQ alert rules response is invalid")
    rules, seen = [], set()
    for item in data["items"]:
        if not isinstance(item, dict):
            raise ProtocolError("MyQ alert rule is invalid")
        identifier, serial = item.get("id"), item.get("serial_number")
        if not isinstance(identifier, str) or not identifier or identifier in seen:
            raise ProtocolError("MyQ alert rules contain an ambiguous identity")
        seen.add(identifier)
        enabled = item.get("is_enabled")
        if not isinstance(serial, str) or not serial or type(enabled) is not bool:
            continue  # Account-level or malformed rules grant no per-device switch.
        name = item.get("display_name")
        rules.append(
            AlertRule(
                identifier,
                serial,
                name if isinstance(name, str) and name.strip() else "Alert",
                enabled,
                {key: deepcopy(item[key]) for key in ALERT_FIELDS if key in item},
            )
        )
    return tuple(rules)


def snooze_time(value: datetime) -> str:
    """ho0/f writes yyyy-MM-dd'T'HH:mm:ss.SSS'Z' in UTC."""
    value = value.astimezone(UTC)
    return value.strftime("%Y-%m-%dT%H:%M:%S.") + f"{value.microsecond // 1000:03d}Z"


def snooze_end(choice: str, now: datetime) -> datetime:
    """When a snooze chosen now ends; ``now`` carries the local time zone.

    "Until morning" is always the next calendar day at 06:00, even after midnight.
    """
    if now.tzinfo is None:
        raise CommandRejected("The local time zone is unknown")
    if choice in SNOOZE_HOURS:
        return now + timedelta(hours=SNOOZE_HOURS[choice])
    if choice == SNOOZE_UNTIL_MORNING:
        return (now + timedelta(days=1)).replace(hour=6, minute=0, second=0, microsecond=0)
    raise CommandRejected("Snooze for two hours, four hours, or until 06:00 tomorrow")


def _snooze_reading(value: Any) -> datetime | None:
    """A snooze time as ho0/e reads it: UTC, with or without milliseconds."""
    if not isinstance(value, str) or len(value) > 40:
        return None
    for layout in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            return datetime.strptime(value, layout).replace(tzinfo=UTC)
        except ValueError:
            continue
    return None


class Alerts:
    def __init__(self, client: Client) -> None:
        self.client = client

    @staticmethod
    def _path(account_id: str) -> str:
        return f"/api/v6.1/accounts/{quote(account_id, safe='')}/alerts"

    async def rules(self, account_id: str) -> tuple[AlertRule, ...]:
        response = await self.client.request(
            "GET", ALERTS, self._path(account_id), headers=NATIVE_HEADERS
        )
        return parse_rules(response.json())

    async def rule(self, device: Device, rule_id: str) -> AlertRule:
        for rule in await self.rules(device.account_id):
            if rule.id == rule_id and rule.serial == device.serial:
                return rule
        raise CommandRejected("Alert rule is no longer associated with this device")

    async def set_enabled(
        self,
        device: Device,
        rule: AlertRule,
        enabled: bool,
        rules: tuple[AlertRule, ...] = (),
    ) -> tuple[str, ...]:
        """Turn a rule on or off, with its partner when it is linked; the IDs changed.

        ``rules`` is the account's rules as just read, to find a linked rule's partner.
        """
        if type(enabled) is not bool:
            raise CommandRejected("Alert state must be a Boolean")
        if not rule.linked:
            await self.client.device_mutation(
                device,
                "PUT",
                ALERTS,
                self._path(device.account_id) + "/" + quote(rule.id, safe=""),
                headers=NATIVE_HEADERS,
                json={**deepcopy(rule.dto), "is_enabled": enabled},
            )
            return (rule.id,)
        other = partner(rule, rules)
        if other is None:
            raise CommandRejected("The other half of this linked alert rule was not found")
        # co0/a, zn0/c: a pair is always written together, both changed alike.
        await self.client.device_mutation(
            device,
            "PUT",
            ALERTS,
            f"/api/v6.1/accounts/{quote(device.account_id, safe='')}/linked/alerts",
            headers=NATIVE_HEADERS,
            json={
                "items": [{**deepcopy(item.dto), "is_enabled": enabled} for item in (rule, other)]
            },
        )
        return rule.id, other.id

    @staticmethod
    def _snooze_path(account_id: str) -> str:
        return f"/api/v6.0/accounts/{quote(account_id, safe='')}/alerts/snooze"

    async def snoozed_until(self, account_id: str) -> datetime | None:
        """When the account's camera motion snooze ends; None when none is active.

        204 means none (eo0/m); an end time already past is no snooze either (ff2/d).
        """
        response = await self.client.request(
            "GET", ALERTS, self._snooze_path(account_id), headers=NATIVE_HEADERS
        )
        if response.status == 204 or not response.body.strip():
            return None
        data = response.json()
        end = _snooze_reading(data.get("expires_at")) if isinstance(data, dict) else None
        if end is None:
            raise ProtocolError("MyQ snooze response is invalid")
        return end if end > datetime.now(UTC) else None

    async def snooze(self, device: Device, choice: str, now: datetime) -> dict[str, str]:
        """Snooze the account's camera motion notifications, as one of the app's choices."""
        body = {
            "created_at": snooze_time(now),
            "expires_at": snooze_time(snooze_end(choice, now)),
        }
        await self.client.device_mutation(
            device,
            "POST",
            ALERTS,
            self._snooze_path(device.account_id),
            headers=NATIVE_HEADERS,
            json=body,
        )
        return body

    async def cancel_snooze(self, device: Device) -> None:
        await self.client.device_mutation(
            device, "DELETE", ALERTS, self._snooze_path(device.account_id), headers=NATIVE_HEADERS
        )
