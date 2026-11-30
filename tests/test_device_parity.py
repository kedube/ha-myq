"""Device operation and management as the app does it: commands, refusals, alert pairs,
device-list versions, thermostat settings, camera location and Smart Secure."""

import copy
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from custom_components.myq.api import climate
from custom_components.myq.api.alerts import Alerts, parse_rules
from custom_components.myq.api.client import Client, list_version
from custom_components.myq.api.const import CAMERAS, PARTNER_DEVICES
from custom_components.myq.api.device_options import (
    DeviceOptions,
    has_location,
    parse_location,
    product_code,
)
from custom_components.myq.api.errors import (
    CommandRejected,
    ProtocolError,
    ServiceRefused,
)
from custom_components.myq.api.http import Response, check_status
from custom_components.myq.api.locks import can_control as lock_can_control
from custom_components.myq.api.management import WORKFLOWS, Management
from custom_components.myq.api.models import Device
from custom_components.myq.api.smart_secure import SmartSecureApi, parse, schedule_payload
from custom_components.myq.api.video import Video
from custom_components.myq.exceptions import translation

from .conftest import json_response
from .test_locks import make_lock
from .test_management import access_payload, make_management

# --- 5. MyQ's own reason for a refusal -------------------------------------------------


@pytest.mark.parametrize(
    "body,message,sub_code",
    [
        ({"code": "400.302", "description": "Door is not responding"}, None, "302"),
        # The sub-code is not repeated when the description already has it.
        ({"code": "400.302", "description": "Error 302: offline"}, "Error 302: offline", "302"),
        # Exactly four characters: nothing to append.
        ({"code": "400.", "description": "Refused"}, "Refused", None),
    ],
)
def test_a_refusal_carries_myqs_description_and_sub_code(body, message, sub_code):
    with pytest.raises(ServiceRefused) as caught:
        check_status(json_response(body, 400))
    err = caught.value
    assert err.status == 400 and err.code == sub_code
    assert str(err) == (message or f"{body['description']} ({sub_code})")
    assert translation(err)["translation_key"] == "service_refused"


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"not json",
        b'["x"]',
        b'{"code": "400", "description": "short code"}',
        b'{"code": "400.302"}',
        b'{"code": 400302, "description": "numeric code"}',
        b'{"code": "400.302", "description": "   "}',
    ],
)
def test_a_refusal_without_a_usable_description_keeps_the_fixed_message(body):
    with pytest.raises(ServiceRefused) as caught:
        check_status(Response(404, {}, body))
    assert str(caught.value) == "Unexpected MyQ HTTP status 404"
    assert caught.value.description is None
    assert translation(caught.value)["translation_key"] == "unexpected_response"


def test_a_refusal_description_is_one_bounded_printable_line():
    body = {"code": "400.1", "description": "Line one\n\tline\x00two " + "x" * 400}
    with pytest.raises(ServiceRefused) as caught:
        check_status(json_response(body, 409))
    text = caught.value.description
    assert text.startswith("Line one line two x") and len(text) == 200 and text.endswith("…")
    # A sub-code with anything but letters, digits and . - _ is dropped.
    with pytest.raises(ServiceRefused) as caught:
        check_status(json_response({"code": "400.<a>", "description": "Refused"}, 400))
    assert str(caught.value) == "Refused"


def test_other_statuses_keep_their_errors():
    with pytest.raises(ProtocolError) as caught:
        check_status(Response(302, {}, b""))
    assert not isinstance(caught.value, ServiceRefused)


# --- 1. Doors: the phone's route, and no command while the position is unknown --------


@pytest.mark.parametrize("state", [None, "", "unknown", "UNKNOWN", "on", 7])
async def test_a_door_whose_position_is_unknown_is_not_sent_a_command(tokens, door_payload, state):
    payload = copy.deepcopy(door_payload)
    if state is None:
        del payload["state"]["door_state"]
    else:
        payload["state"]["door_state"] = state
    door = Device.parse("test-account", payload)
    client = Client(AsyncMock(), tokens)
    client.http.request = AsyncMock()
    with pytest.raises(CommandRejected, match="position is unknown"):
        await client.command(door, "open")
    client.http.request.assert_not_awaited()


@pytest.mark.parametrize("state", ["moving", "Open", "stopped"])
async def test_a_door_in_any_known_position_can_be_sent_a_command(tokens, door_payload, state):
    payload = copy.deepcopy(door_payload)
    payload["state"]["door_state"] = state
    client = Client(AsyncMock(), tokens)
    client.http.request = AsyncMock(return_value=Response(204, {}, b""))
    await client.command(Device.parse("test-account", payload), "close")
    assert client.http.request.call_args.args[1].endswith("/door_openers/TEST-GDO-1/close")


@pytest.mark.parametrize("managed,allowed", [(None, True), (True, True), (False, False)])
def test_an_unmanaged_lock_is_not_controlled(managed, allowed):
    state = {} if managed is None else {"is_managed": managed}
    assert lock_can_control(make_lock(**state)) is allowed


# --- 4. The device list's version follows the account's flags -------------------------


@pytest.mark.parametrize(
    "flags,version",
    [
        (set(), "v6.0"),
        ({"enable_new_lock_integration"}, "v6.1"),
        ({"enable_third_party_devices"}, "v6.2"),
        ({"enable_builder_program", "enable_new_lock_integration"}, "v6.2"),
    ],
)
async def test_the_device_list_version_follows_the_flags(http, tokens, flags, version):
    assert list_version(frozenset(flags)) == version
    client = Client(transport=http, tokens=tokens)
    http.request.return_value = json_response({"features": [{"feature_id": f} for f in flags]})
    await Video(client).account_features()
    assert client.flags == frozenset(flags)
    http.request.return_value = json_response({"items": [], "count": 0})
    await client.devices("test-account")
    assert http.request.call_args.args[1].endswith(f"/api/{version}/Accounts/test-account/Devices")


# --- 2. Linked alert rules change as a pair -------------------------------------------


def rule(identifier, serial, linked=None, enabled=True):
    return {
        "id": identifier,
        "serial_number": serial,
        "display_name": identifier,
        "is_enabled": enabled,
        "linked_alert_id": linked,
        "details": [{"event_type": "x"}],
        "schedules": [],
    }


@pytest.mark.parametrize("linked", [None, "", "00000000-0000-0000-0000-000000000000"])
async def test_a_rule_on_its_own_is_written_alone(http, tokens, door, linked):
    rules = parse_rules({"items": [rule("a", door.serial, linked)]})
    http.request.return_value = Response(204, {}, b"")
    changed = await Alerts(Client(transport=http, tokens=tokens)).set_enabled(
        door, rules[0], False, rules
    )
    assert changed == ("a",)
    assert http.request.call_args.args[1].endswith("/api/v6.1/accounts/test-account/alerts/a")


async def test_a_linked_rule_is_written_with_its_partner(http, tokens, door):
    # CombinedCameraAccessAlert: the partner is the rule whose linked_alert_id is this id.
    rules = parse_rules(
        {
            "items": [
                rule("door-rule", door.serial, "camera-rule"),
                rule("camera-rule", "CAM-1", "door-rule"),
                rule("other", "CAM-1", "elsewhere"),
            ]
        }
    )
    http.request.return_value = Response(204, {}, b"")
    alerts = Alerts(Client(transport=http, tokens=tokens))
    assert await alerts.set_enabled(door, rules[0], False, rules) == ("door-rule", "camera-rule")
    call = http.request.call_args
    assert call.args == (
        "PUT",
        "https://alerts.myq-cloud.com/api/v6.1/accounts/test-account/linked/alerts",
    )
    assert call.kwargs["json"] == {
        "items": [
            {**rule("door-rule", door.serial, "camera-rule"), "is_enabled": False},
            {**rule("camera-rule", "CAM-1", "door-rule"), "is_enabled": False},
        ]
    }
    # Without its partner the pair cannot be written.
    http.request.reset_mock()
    with pytest.raises(CommandRejected, match="other half"):
        await alerts.set_enabled(door, rules[2], False, rules)
    http.request.assert_not_awaited()


# --- Thermostat unit and temperature alert --------------------------------------------


def thermostat(unit="fahrenheit", band=None, **specifications):
    return Device.parse(
        "test-account",
        {
            "serial_number": "T-1",
            "device_type": "ecobee_thermostat",
            "device_family": "hvacs",
            "state": {"online": True, "temperature_unit": unit},
            "specifications": {
                "min_heating_set_point_fahrenheit": 45,
                "max_heating_set_point_fahrenheit": 79,
                "min_cooling_set_point_fahrenheit": 65,
                "max_cooling_set_point_fahrenheit": 92,
                "min_heating_set_point_celsius": 7,
                "max_heating_set_point_celsius": 26,
                "min_cooling_set_point_celsius": 18,
                "max_cooling_set_point_celsius": 33,
                **({"temperature_threshold": band} if band is not None else {}),
                **specifications,
            },
        },
    )


def thermostats(http, tokens):
    owner = AsyncMock()
    return climate.Thermostats(Client(transport=http, tokens=tokens), owner), owner


async def test_the_thermostat_unit_is_set_for_the_owner(http, tokens):
    api, owner = thermostats(http, tokens)
    http.request.return_value = Response(204, {}, b"")
    await api.set_unit(thermostat(), "celsius")
    owner.assert_awaited_once_with("test-account")
    call = http.request.call_args
    assert call.args == (
        "PUT",
        PARTNER_DEVICES + "/api/v1.0/accounts/test-account/devices/thermostats/T-1/settings",
    )
    assert call.kwargs["json"] == {"name": "device_temperature_unit", "value": "celsius"}
    with pytest.raises(CommandRejected):
        await api.set_unit(thermostat(), "kelvin")


def test_the_alert_band_is_read_in_the_thermostats_unit():
    band = {"enabled": True, "lower_limit_fahrenheit": 60, "upper_limit_fahrenheit": 80}
    assert climate.alert_band(thermostat(band=band)) == (True, 60.0, 80.0)
    # Only both ends above 0 count; a missing enabled is off.
    assert climate.alert_band(thermostat(band={"lower_limit_fahrenheit": 0})) == (
        False,
        None,
        None,
    )
    assert climate.alert_band(thermostat("celsius", band=band)) == (True, None, None)
    assert climate.band_range(thermostat()) == (45.0, 92.0)
    assert climate.band_range(
        Device.parse(
            "a",
            {
                "serial_number": "T",
                "device_type": "x_thermostat",
                "device_family": "hvacs",
                "state": {"temperature_unit": "celsius"},
            },
        )
    ) == (12.78, 32.22)


@pytest.mark.parametrize(
    "unit,band,change,body",
    [
        # Turned on with no band: 65-85 °F, the high end no higher than the top heat target.
        (
            "fahrenheit",
            None,
            {"enabled": True},
            {"lower_limit": 65.0, "upper_limit": 79.0, "temperature_unit": "F", "enabled": True},
        ),
        # Moving one end too close pushes the other.
        (
            "fahrenheit",
            {"enabled": True, "lower_limit_fahrenheit": 60, "upper_limit_fahrenheit": 80},
            {"lower": 72.4},
            {"lower_limit": 72.0, "upper_limit": 84.0, "temperature_unit": "F", "enabled": True},
        ),
        (
            "celsius",
            {"enabled": True, "lower_limit_celsius": 16, "upper_limit_celsius": 28},
            {"upper": 20.04},
            {"lower_limit": 14.0, "upper_limit": 20.0, "temperature_unit": "C", "enabled": True},
        ),
        # Off sends only that.
        (
            "fahrenheit",
            {"enabled": True, "lower_limit_fahrenheit": 60, "upper_limit_fahrenheit": 80},
            {"enabled": False},
            {"enabled": False},
        ),
    ],
)
async def test_the_temperature_alert_is_written_as_the_app_does(
    http, tokens, unit, band, change, body
):
    api, _owner = thermostats(http, tokens)
    http.request.return_value = Response(204, {}, b"")
    await api.set_alert_band(thermostat(unit, band), **change)
    call = http.request.call_args
    assert call.args == (
        "POST",
        PARTNER_DEVICES + "/api/v1.0/accounts/test-account/devices/thermostats/T-1/threshold",
    )
    assert call.kwargs["json"] == body


@pytest.mark.parametrize(
    "band,change",
    [
        ({"enabled": False}, {"lower": 60}),  # Off: no ends to move.
        (
            {"enabled": True, "lower_limit_fahrenheit": 60, "upper_limit_fahrenheit": 80},
            {"lower": 70, "upper": 75},
        ),
        (
            {"enabled": True, "lower_limit_fahrenheit": 60, "upper_limit_fahrenheit": 80},
            {"upper": 95},
        ),
        (
            {"enabled": True, "lower_limit_fahrenheit": 60, "upper_limit_fahrenheit": 80},
            {"lower": float("nan")},
        ),
    ],
)
async def test_a_band_the_app_would_not_send_is_refused(http, tokens, band, change):
    api, _owner = thermostats(http, tokens)
    with pytest.raises(CommandRejected):
        await api.set_alert_band(thermostat(band=band), **change)
    http.request.assert_not_awaited()


async def test_thermostat_settings_need_a_controllable_thermostat(http, tokens):
    api, owner = thermostats(http, tokens)
    unmanaged = thermostat()
    unmanaged = replace(unmanaged, state={**unmanaged.state, "is_managed": False})
    with pytest.raises(CommandRejected):
        await api.set_unit(unmanaged, "celsius")
    owner.assert_not_awaited()


# --- Camera location ------------------------------------------------------------------


def camera(serial="CG0A-1234-5678", device_type="smartindoorlccam2"):
    return Device.parse(
        "test-account",
        {
            "serial_number": serial,
            "device_type": device_type,
            "device_family": "camera",
            "state": {"online": True},
        },
    )


def test_only_standalone_cameras_have_a_location():
    assert product_code("GW-0005-ABC") == "0005" and product_code("ABC") == ""
    assert has_location(camera())
    assert not has_location(camera(device_type="hawkeye-camera"))
    assert not has_location(camera(device_type="videokeypadcocam"))
    assert not has_location(camera(serial="CG-0005-1"))  # An opener's camera.


@pytest.mark.parametrize(
    "value,expected",
    [("Inside Garage", "InsideGarage"), ("FrontDoor", "FrontDoor"), ("living room", "LivingRoom")],
)
def test_a_reported_location_is_read_spaced_or_not(value, expected):
    assert parse_location(value) == expected
    assert parse_location("Select Location") is None and parse_location(None) is None


async def test_the_camera_location_is_set_and_confirmed(tokens, http):
    device = camera()
    management = make_management(tokens, http, device)
    options = DeviceOptions(management)
    http.request.side_effect = [
        json_response(access_payload()),
        Response(204, {}, b""),
        json_response({"location": "Front Door"}),
    ]
    await options.set_camera_location(device, "FrontDoor")
    put = http.request.call_args_list[1]
    assert put.args == (
        "PUT",
        CAMERAS + "/api/v6.0/accounts/test-account/cameras/CG0A-1234-5678/location/FrontDoor",
    )
    assert "json" not in put.kwargs
    with pytest.raises(CommandRejected):
        await options.set_camera_location(device, "Garden")
    with pytest.raises(CommandRejected):
        await options.set_camera_location(camera(device_type="hawkeye-camera"), "Other")


# --- Smart Secure ---------------------------------------------------------------------


def configuration(snooze=None, enabled=True):
    return {
        "id": "cfg",
        "status": "active",
        "enabled": enabled,
        "event": {"devices": [{"serial_number": "CAM-1", "enabled": True}]},
        "action": {
            "devices": [
                {"serial_number": "TEST-GDO-1", "state": "closed", "enabled": True},
                {"serial_number": "LOCK-1", "state": "locked", "enabled": False},
            ]
        },
        "schedules": [
            {
                "id": "s1",
                "label": "Night",
                "enabled": True,
                "days": "Monday, Friday",
                "start_time": "22:00:00",
                "end_time": "06:00:00",
                "is_active": False,
            }
        ],
        **({"snooze": snooze} if snooze is not None else {}),
    }


def test_smart_secure_configurations_are_read():
    (item,) = parse(
        {
            "count": 1,
            "items": [configuration({"is_active": True, "end_date_time": "2026-11-20T08:00:00Z"})],
        }
    )
    assert item.enabled and item.triggers == ("CAM-1",)
    assert item.actions == (("TEST-GDO-1", "closed"),)
    assert item.snoozed and item.snoozed_until == datetime(2026, 11, 20, 8, tzinfo=UTC)
    summary = item.summary({"CAM-1": "Driveway"})
    assert summary["cameras"] == ["Driveway"]
    assert summary["schedules"][0]["days"] == ["monday", "friday"]
    assert parse({"items": None}) == ()
    with pytest.raises(ProtocolError):
        parse({"items": [{"id": ""}]})


def smart_secure(tokens, http, device, *answers):
    management = make_management(tokens, http, device)
    api = SmartSecureApi(management)
    http.request.side_effect = list(answers)
    return api


def listed(*items):
    return json_response({"count": len(items), "items": list(items)})


async def test_smart_secure_is_turned_on_and_off_with_only_enabled(tokens, http, door):
    api = smart_secure(
        tokens,
        http,
        door,
        listed(configuration(enabled=True)),
        json_response(access_payload()),
        Response(204, {}, b""),
        listed(configuration(enabled=False)),
    )
    await api.set_enabled(door, "cfg", False)
    read, _roles, put, _confirm = http.request.call_args_list
    assert read.args == ("GET", WORKFLOWS + "/api/v1.1/accounts/test-account/workflows/autosecures")
    assert put.args == (
        "PUT",
        WORKFLOWS + "/api/v1.0/accounts/test-account/workflows/autosecures/cfg",
    )
    assert put.kwargs["json"] == {"enabled": False}


@pytest.mark.parametrize(
    "snooze,method",
    [(None, "POST"), ({"is_active": False, "end_date_time": "2026-11-19T08:00:00Z"}, "PUT")],
)
async def test_smart_secure_snoozes_with_post_or_put(tokens, http, door, snooze, method):
    api = smart_secure(
        tokens,
        http,
        door,
        listed(configuration(snooze)),
        json_response(access_payload()),
        Response(204, {}, b""),
        listed(configuration({"is_active": True})),
    )
    now = datetime(2026, 11, 20, 6, 0, tzinfo=UTC)
    await api.snooze(door, "cfg", "four_hours", now)
    call = http.request.call_args_list[2]
    assert call.args == (
        method,
        WORKFLOWS + "/api/v1.0/accounts/test-account/workflows/autosecures/cfg/snooze",
    )
    assert call.kwargs["json"] == {"end_date_time": "2026-11-20T10:00:00.000Z"}


async def test_an_active_smart_secure_snooze_is_not_sent_again(tokens, http, door):
    api = smart_secure(tokens, http, door, listed(configuration({"is_active": True})))
    with pytest.raises(CommandRejected, match="already snoozed"):
        await api.snooze(door, "cfg", "two_hours")
    assert http.request.await_count == 1
    with pytest.raises(CommandRejected):
        await api.snooze(door, "cfg", "one_hour")


async def test_a_smart_secure_schedule_uses_capitalised_days(tokens, http, door):
    after = configuration()
    after["schedules"].append(
        {
            "id": "s2",
            "label": "Weekend",
            "enabled": True,
            "days": "Saturday, Sunday",
            "start_time": "00:00:00",
            "end_time": "23:59:59",
        }
    )
    api = smart_secure(
        tokens,
        http,
        door,
        listed(configuration()),
        json_response(access_payload()),
        Response(204, {}, b""),
        listed(after),
    )
    await api.save_schedule(
        door,
        "cfg",
        label="Weekend",
        days=["sunday", "saturday"],
        start_time="00:00:00",
        end_time="23:59:59",
        enabled=True,
    )
    call = http.request.call_args_list[2]
    assert call.args == (
        "POST",
        WORKFLOWS + "/api/v1.0/accounts/test-account/workflows/autosecures/cfg/schedules",
    )
    assert call.kwargs["json"] == {
        "label": "Weekend",
        "days": "Saturday, Sunday",
        "start_time": "00:00:00",
        "end_time": "23:59:59",
        "enabled": True,
    }


@pytest.mark.parametrize(
    "label,days,start,end",
    [
        ("", ["monday"], "22:00:00", "06:00:00"),
        ("Night", [], "22:00:00", "06:00:00"),
        ("Night", ["someday"], "22:00:00", "06:00:00"),
        ("Night", ["monday"], "22:00", "06:00:00"),
        ("Night", ["monday"], "06:00:00", "06:00:00"),
    ],
)
def test_a_smart_secure_schedule_the_app_would_not_send_is_refused(label, days, start, end):
    with pytest.raises(CommandRejected):
        schedule_payload(label, days, start, end, True)


async def test_management_is_not_needed_to_read_smart_secure(tokens, http):
    api = SmartSecureApi(Management(Client(transport=http, tokens=tokens)))
    http.request.return_value = listed(configuration())
    assert [item.id for item in await api.configurations("test-account")] == ["cfg"]
