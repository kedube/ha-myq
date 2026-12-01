"""Wi-Fi chime, wrong-PIN lockout, lock calibration, keypad doors, voice deterrent,
camera firmware notes, and the entities and services that offer them."""

import copy
from dataclasses import replace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.update import UpdateEntityFeature
from homeassistant.const import UnitOfTemperature
from homeassistant.core import Context
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util.unit_conversion import TemperatureConverter

from custom_components.myq.api import device_options
from custom_components.myq.api.account_access import AccountAccess
from custom_components.myq.api.alerts import parse_rules
from custom_components.myq.api.camera_settings import CameraSettings, parse_voices, supported
from custom_components.myq.api.client import Client
from custom_components.myq.api.const import ACTIONS, CREDENTIALS, GDO, VKP
from custom_components.myq.api.device_options import (
    DeviceOptions,
    can_calibrate,
    chime_volume,
    lockout_settings,
    parse_keypad_doors,
)
from custom_components.myq.api.errors import CommandRejected, CommandUncertain, ProtocolError
from custom_components.myq.api.http import Response
from custom_components.myq.api.management import ReportedFailure
from custom_components.myq.api.models import Device
from custom_components.myq.api.smart_secure import parse as parse_smart_secure
from custom_components.myq.api.video import VIDEO, Video
from custom_components.myq.const import DOMAIN
from custom_components.myq.coordinator import Snapshot

from .conftest import json_response
from .ha import registry_device
from .test_app_parity import entry, load  # noqa: F401
from .test_management import access_payload, make_management

OWNER = AccountAccess("test-account", "owner", {"devices": frozenset({"All"})})
FAMILY = AccountAccess("test-account", "family", {"devices": frozenset({"All"})})


def chime(**state):
    return Device.parse(
        "test-account",
        {
            "serial_number": "CHIME-1",
            "name": "Chime",
            "device_type": "wifichimegateway",
            "device_family": "gateway",
            "state": {"online": True, "led_enabled": True, "volume": 40, **state},
        },
    )


def keypad(**state):
    return Device.parse(
        "test-account",
        {
            "serial_number": "VKP-1",
            "name": "Keypad",
            "device_type": "vkpgateway",
            "device_family": "gateway",
            "state": {
                "online": True,
                "failed_credential_lockout_enabled": True,
                "failed_credential_lockout_frequency": 5,
                "failed_credential_lockout_duration_seconds": 180,
                **state,
            },
        },
    )


def wifi_lock(**state):
    return Device.parse(
        "test-account",
        {
            "serial_number": "LOCK-1",
            "name": "Front",
            "device_type": "wifilockgateway",
            "device_family": "locks",
            "state": {"online": True, "lock_state": "locked", "orientation": "unknown", **state},
        },
    )


def options(tokens, http, device, *answers, observed=()):
    management = make_management(tokens, http, device)
    if observed:
        management.client.devices.side_effect = [[device], *([item] for item in observed)]
    http.request.side_effect = list(answers)
    return DeviceOptions(management)


# --- Wi-Fi chime ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "change,body", [({"volume": 75}, {"volume": 75}), ({"light": False}, {"led_enabled": False})]
)
async def test_the_chime_gets_only_the_changed_field(tokens, http, change, body):
    device = chime()
    after = chime(volume=body.get("volume", 40), led_enabled=body.get("led_enabled", True))
    api = options(
        tokens,
        http,
        device,
        json_response(access_payload()),
        Response(204, {}, b""),
        observed=[after],
    )
    await api.set_chime(device, **change)
    call = http.request.call_args_list[1]
    assert call.args == (
        "PUT",
        ACTIONS + "/api/v1/accounts/test-account/devices/CHIME-1/chimesetting",
    )
    assert call.kwargs["json"] == body


@pytest.mark.parametrize(
    "change", [{}, {"volume": 101}, {"volume": True}, {"volume": 5, "light": True}]
)
async def test_a_chime_change_the_app_would_not_send_is_refused(tokens, http, change):
    api = options(tokens, http, chime())
    with pytest.raises(CommandRejected):
        await api.set_chime(chime(), **change)
    http.request.assert_not_awaited()


def test_the_chime_volume_is_read_from_its_state():
    assert chime_volume(chime()) == 40
    assert chime_volume(chime(volume=None)) is None
    assert chime_volume(keypad()) is None


# --- Wrong-PIN lockout ----------------------------------------------------------------


def test_lockout_settings_are_read_with_the_apps_defaults():
    assert lockout_settings(keypad()) == {
        "is_enabled": True,
        "frequency": 5,
        "duration_seconds": 180,
    }
    bare = keypad(
        failed_credential_lockout_frequency=None,
        failed_credential_lockout_duration_seconds=None,
    )
    assert lockout_settings(bare) == {"is_enabled": True, "frequency": 5, "duration_seconds": 180}
    assert lockout_settings(keypad(failed_credential_lockout_enabled=None)) is None
    assert lockout_settings(keypad(failed_credential_lockout_frequency=4))["frequency"] is None


async def test_a_lockout_change_sends_all_four_fields(tokens, http):
    device = keypad()
    after = keypad(failed_credential_lockout_frequency=7)
    api = options(
        tokens,
        http,
        device,
        json_response(access_payload()),
        Response(204, {}, b""),
        observed=[after],
    )
    await api.set_lockout(device, attempts=7)
    call = http.request.call_args_list[1]
    assert call.args == (
        "POST",
        CREDENTIALS + "/api/v1.0/accounts/test-account/devices/VKP-1/lockout/settings",
    )
    assert call.kwargs["json"] == {
        "credential_type": "pin",
        "frequency": 7,
        "duration_seconds": 180,
        "is_enabled": True,
    }


@pytest.mark.parametrize("change", [{"attempts": 4}, {"seconds": 30}, {"enabled": "yes"}])
async def test_a_lockout_choice_the_app_does_not_offer_is_refused(tokens, http, change):
    api = options(tokens, http, keypad(), json_response(access_payload()))
    with pytest.raises(CommandRejected):
        await api.set_lockout(keypad(), **change)
    assert all(call.args[0] == "GET" for call in http.request.call_args_list)


# --- Wi-Fi lock self-calibration ------------------------------------------------------


def test_calibration_is_offered_until_the_lock_knows_its_hand():
    assert can_calibrate(wifi_lock())
    assert can_calibrate(wifi_lock(orientation="CalibrationFailure"))
    assert not can_calibrate(wifi_lock(orientation="lefthand"))
    assert not can_calibrate(wifi_lock(online=False))


async def test_calibration_is_sent_and_followed(tokens, http, monkeypatch):
    monkeypatch.setattr(device_options, "CALIBRATION_INTERVAL", 0)
    device = wifi_lock()
    api = options(
        tokens,
        http,
        device,
        json_response(access_payload()),
        Response(204, {}, b""),
        observed=[device, wifi_lock(orientation="righthand")],
    )
    await api.calibrate_lock(device)
    call = http.request.call_args_list[1]
    assert call.args == ("PUT", ACTIONS + "/api/v1.0/accounts/test-account/devices/LOCK-1")
    assert call.kwargs["json"] == {"action": "ExecuteSelfCalibration"}


async def test_a_calibration_that_does_not_finish_is_reported(tokens, http, monkeypatch):
    monkeypatch.setattr(device_options, "CALIBRATION_INTERVAL", 0)
    device = wifi_lock()
    api = options(
        tokens,
        http,
        device,
        json_response(access_payload()),
        Response(204, {}, b""),
        observed=[device] * 6,
    )
    with pytest.raises(ReportedFailure, match="did not finish"):
        await api.calibrate_lock(device)


# --- Video keypad doors ---------------------------------------------------------------


DOORS = {
    "serial_number": "VKP-1",
    "door_controller": [
        {"door_number": "1", "door_name": "Main", "gdo_serial_number": "GDO-1", "is_primary": True},
        {"door_number": "2", "door_name": "Shed", "gdo_serial_number": ""},
        {"door_number": "x", "door_name": "Bad"},
    ],
}


def test_keypad_doors_are_read_by_button():
    assert parse_keypad_doors(DOORS) == [
        {"door_number": 1, "name": "Main", "paired": True, "primary": True},
        {"door_number": 2, "name": "Shed", "paired": False, "primary": False},
    ]
    assert parse_keypad_doors({"door_controller": None}) == []
    with pytest.raises(ProtocolError):
        parse_keypad_doors({"door_controller": "x"})


async def test_an_unpaired_keypad_door_is_renamed(tokens, http):
    renamed = copy.deepcopy(DOORS)
    renamed["door_controller"][1]["door_name"] = "Workshop"
    device = keypad()
    api = options(
        tokens,
        http,
        device,
        json_response(access_payload()),
        json_response(DOORS),
        Response(204, {}, b""),
        json_response(renamed),
    )
    await api.rename_keypad_door(device, 2, " Workshop ")
    read, put = http.request.call_args_list[1], http.request.call_args_list[2]
    assert read.args == ("GET", GDO + "/api/v6.0/accounts/test-account/door_openers/transmitter")
    assert read.kwargs["params"] == {"mainControlSerialNumber": "VKP-1"}
    assert put.args == ("PUT", VKP + "/api/v6.0/accounts/test-account/vkp/VKP-1/doors/2/rename")
    assert put.kwargs["json"] == {"new_name": "Workshop"}


@pytest.mark.parametrize("door,name", [(1, "Garage"), (2, ""), (2, "x" * 25), (5, "Shed")])
async def test_a_keypad_door_rename_the_app_would_not_send_is_refused(tokens, http, door, name):
    api = options(tokens, http, keypad(), json_response(access_payload()), json_response(DOORS))
    with pytest.raises(CommandRejected):
        await api.rename_keypad_door(keypad(), door, name)
    assert all(call.args[0] == "GET" for call in http.request.call_args_list)


# --- Voice deterrent and camera firmware notes ----------------------------------------


def voice_camera():
    return Device.parse(
        "test-account",
        {
            "serial_number": "CG-1234-CAM1",
            "name": "Driveway",
            "device_type": "smartflcam1",
            "device_family": "camera",
            "state": {"online": True},
        },
    )


def voice_details(enabled=False, voice=None):
    setting = {"enabled": enabled, **({"voice": voice} if voice is not None else {})}
    return {
        "status": {"online": True},
        "cap": {"cam": {"voiceDeter": True}},
        "settings": {"cam": {"voiceDeter": setting}},
    }


VOICES = {
    "filesetVersion": "v3",
    "expiresAt": "2026-12-01T00:00:00Z",
    "items": [
        {"index": 0, "label": "Polite", "previewUrl": "https://example.invalid/0"},
        {"index": 1, "label": "Firm"},
        {"index": 1, "label": "Duplicate"},
        {"index": "2", "label": "Bad"},
    ],
}


def test_the_voice_list_is_read():
    voices = parse_voices(VOICES)
    assert voices.fileset == "v3" and voices.items == ((0, "Polite"), (1, "Firm"))
    assert voices.label(1) == "Firm" and voices.index("Polite") == 0
    with pytest.raises(ProtocolError):
        parse_voices({"items": None})
    assert supported(voice_details(), "voice_deterrent")
    assert not supported(
        {"cap": {"cam": {}}, "settings": voice_details()["settings"]}, "voice_deterrent"
    )


@pytest.mark.parametrize(
    "desired,voice,body",
    [
        (True, 1, {"cam": {"voiceDeter": {"enabled": True, "voice": 1, "filesetVersion": "v3"}}}),
        # A voice the list no longer has: the first one.
        (True, 9, {"cam": {"voiceDeter": {"enabled": True, "voice": 0, "filesetVersion": "v3"}}}),
        (False, 1, {"cam": {"voiceDeter": {"enabled": False}}}),
    ],
)
async def test_the_voice_deterrent_is_switched_as_the_app_does(http, tokens, desired, voice, body):
    video = Video(Client(transport=http, tokens=tokens))
    settings = CameraSettings(video)
    video.ready = AsyncMock(return_value=voice_details(not desired, voice))
    http.request.side_effect = [json_response(VOICES), Response(204, {}, b"")]
    await settings.set(voice_camera(), "voice_deterrent", desired)
    put = http.request.call_args_list[-1]
    assert put.args == ("PUT", VIDEO + "/cxs/api/devices/CAM1/settings")
    assert put.kwargs["json"] == body


async def test_choosing_a_voice_turns_the_deterrent_on(http, tokens):
    video = Video(Client(transport=http, tokens=tokens))
    settings = CameraSettings(video)
    video.ready = AsyncMock(return_value=voice_details(True, 0))
    http.request.side_effect = [json_response(VOICES), Response(204, {}, b"")]
    await settings.set_voice(voice_camera(), 1)
    voices, put = http.request.call_args_list
    assert voices.args == ("GET", VIDEO + "/cxs/api/devices/CAM1/cam/voiceDeter/voices")
    assert put.kwargs["json"] == {
        "cam": {"voiceDeter": {"enabled": True, "voice": 1, "filesetVersion": "v3"}}
    }
    http.request.side_effect = [json_response(VOICES)]
    with pytest.raises(CommandRejected):
        await settings.set_voice(voice_camera(), 7)


async def test_firmware_notes_are_read_for_the_update_dialog(http, tokens):
    video = Video(Client(transport=http, tokens=tokens))
    http.request.return_value = json_response(
        {
            "currentVersion": "1.0",
            "upgradeAvailable": {
                "version": "1.1",
                "importanceLevel": "C",
                "releaseNotesUrl": "https://example.invalid/notes",
                "releaseNotesPlainText": " Fixes. ",
            },
        }
    )
    assert await video.firmware_info(voice_camera()) == {
        "version": "1.1",
        "importance": "critical",
        "notes": "Fixes.",
        "url": "https://example.invalid/notes",
    }
    assert http.request.call_args.args == ("GET", VIDEO + "/cxs/api/devices/CAM1/hw/firmwareInfo")
    http.request.return_value = json_response(
        {"upgradeAvailable": {"releaseNotesUrl": "javascript:alert(1)", "importanceLevel": 5}}
    )
    info = await video.firmware_info(voice_camera())
    assert info["url"] is None and info["importance"] == "normal"
    http.request.return_value = json_response({"currentVersion": "1.0"})
    assert await video.firmware_info(voice_camera()) == {}


# --- Entities -------------------------------------------------------------------------


def thermostat():
    return Device.parse(
        "test-account",
        {
            "serial_number": "HVAC-1",
            "name": "Hall",
            "device_type": "ecobee_thermostat",
            "device_family": "hvacs",
            "state": {"online": True, "temperature_unit": "fahrenheit"},
            "specifications": {
                "min_heating_set_point_fahrenheit": 45,
                "max_heating_set_point_fahrenheit": 79,
                "temperature_threshold": {
                    "enabled": True,
                    "lower_limit_fahrenheit": 60,
                    "upper_limit_fahrenheit": 80,
                },
            },
        },
    )


CAMERA_DETAILS = {voice_camera().key: voice_details(True, 1)}
SECURE = parse_smart_secure(
    {
        "items": [
            {
                "id": "cfg",
                "enabled": True,
                "event": {"devices": [{"serial_number": "CG-1234-CAM1"}]},
                "action": {"devices": [{"serial_number": "CHIME-1", "state": "closed"}]},
                "snooze": {"is_active": True, "end_date_time": "2026-11-20T08:00:00.000Z"},
                "schedules": [],
            }
        ]
    }
)


async def test_the_new_settings_appear_for_the_owner(hass, entry):  # noqa: F811
    devices = [chime(), keypad(), wifi_lock(), thermostat(), voice_camera()]
    coordinator = await load(hass, entry, *devices, cameras=CAMERA_DETAILS)
    coordinator.async_set_updated_data(
        Snapshot(
            {device.key: device for device in devices},
            cameras={voice_camera().key: voice_details(True, 1)},
            account_access={"test-account": OWNER},
            camera_locations={voice_camera().key: "InsideGarage"},
            smart_secure={"test-account": SECURE},
            voices={voice_camera().key: parse_voices(VOICES)},
        )
    )
    await hass.async_block_till_done()
    states = {
        state.entity_id: state
        for state in hass.states.async_all()
        if state.domain in {"select", "switch", "number", "button"}
    }
    expected = {
        "number.chime_chime_volume": "40",
        "switch.chime_status_light": "on",
        "switch.keypad_wrong_pin_lockout": "on",
        "select.keypad_wrong_pin_attempts": "5",
        "select.keypad_wrong_pin_lockout_time": "180",
        "select.hall_temperature_unit": "fahrenheit",
        "switch.hall_temperature_alert": "on",
        "select.driveway_location": "inside_garage",
        "switch.driveway_smart_secure": "on",
        "switch.driveway_voice_deterrent": "on",
        "select.driveway_voice_deterrent_voice": "Firm",
    }
    for entity_id, state in expected.items():
        assert entity_id in states, entity_id
        assert states[entity_id].state == state, entity_id
    # Shown in Home Assistant's own units, as the thermostat is: 60-80 °F here.
    low = states["number.hall_temperature_alert_low"]
    high = states["number.hall_temperature_alert_high"]
    shown = [
        TemperatureConverter.convert(
            value, UnitOfTemperature.FAHRENHEIT, low.attributes["unit_of_measurement"]
        )
        for value in (60, 80)
    ]
    assert [float(low.state), float(high.state)] == pytest.approx(shown, abs=0.1)
    secure = states["switch.driveway_smart_secure"].attributes
    assert secure["actions"] == [{"device": "Chime", "state": "closed"}]
    assert secure["snoozed_until"] == "2026-11-20T08:00:00+00:00"
    # Calibration moves the bolt: offered, but off until enabled.
    assert "button.front_calibrate_lock" not in states


async def test_owner_settings_are_not_offered_to_other_roles(hass, entry):  # noqa: F811
    devices = [chime(), thermostat(), voice_camera()]
    coordinator = await load(hass, entry, *devices, cameras=CAMERA_DETAILS)
    coordinator.async_set_updated_data(
        Snapshot(
            {device.key: device for device in devices},
            cameras={voice_camera().key: voice_details(True, 1)},
            account_access={"test-account": FAMILY},
            camera_locations={voice_camera().key: "Other"},
            smart_secure={"test-account": SECURE},
        )
    )
    await hass.async_block_till_done()
    names = {state.entity_id for state in hass.states.async_all()}
    for entity_id in (
        "number.chime_chime_volume",
        "select.hall_temperature_unit",
        "select.driveway_location",
        "switch.driveway_smart_secure",
    ):
        assert entity_id not in names


async def test_the_smart_secure_switch_turns_the_configuration_off(hass, entry):  # noqa: F811
    camera = voice_camera()
    coordinator = await load(hass, entry, camera, cameras=CAMERA_DETAILS)
    coordinator.async_set_updated_data(
        Snapshot(
            {camera.key: camera},
            account_access={"test-account": OWNER},
            smart_secure={"test-account": SECURE},
        )
    )
    await hass.async_block_till_done()
    with (
        patch.object(coordinator.smart_secure, "set_enabled", AsyncMock()) as write,
        patch.object(coordinator.client, "discover", AsyncMock(return_value={camera.key: camera})),
    ):
        await hass.services.async_call(
            "switch", "turn_off", {"entity_id": "switch.driveway_smart_secure"}, blocking=True
        )
    write.assert_awaited_once()
    assert write.call_args.args[1:] == ("cfg", False)
    assert "test-account" not in coordinator._smart_secure_cache


async def test_the_smart_secure_switch_follows_its_first_trigger_camera(hass, entry):  # noqa: F811
    """Its trigger cameras changed in the MyQ app: the switch moves to the new first one
    instead of staying as a duplicate, then an orphan."""
    driveway = voice_camera()
    porch = Device.parse(
        "test-account",
        {
            "serial_number": "CG-0001-CAM2",
            "name": "Porch",
            "device_type": "smartflcam1",
            "device_family": "camera",
            "state": {"online": True},
        },
    )
    cameras = {**CAMERA_DETAILS, porch.key: voice_details()}
    coordinator = await load(hass, entry, driveway, porch, cameras=cameras)

    def show(*triggers):
        configuration = replace(SECURE[0], triggers=triggers)
        coordinator.async_set_updated_data(
            Snapshot(
                {driveway.key: driveway, porch.key: porch},
                account_access={"test-account": OWNER},
                smart_secure={"test-account": (configuration,)},
            )
        )

    show(driveway.serial)
    await hass.async_block_till_done()
    registry = er.async_get(hass)

    def switches():
        return sorted(
            item.entity_id
            for item in er.async_entries_for_config_entry(
                registry, coordinator.config_entry.entry_id
            )
            if "smart_secure" in item.unique_id
        )

    assert switches() == ["switch.driveway_smart_secure"]
    show(driveway.serial, porch.serial)  # The porch camera sorts first now.
    await hass.async_block_till_done()
    assert switches() == ["switch.porch_smart_secure"]
    assert hass.states.get("switch.porch_smart_secure").state == "on"
    show(driveway.serial)  # And back.
    await hass.async_block_till_done()
    assert switches() == ["switch.driveway_smart_secure"]


async def test_the_snooze_service_takes_the_apps_choices(hass, entry, hass_admin_user):  # noqa: F811
    camera = voice_camera()
    coordinator = await load(hass, entry, camera, cameras=CAMERA_DETAILS)
    device_id = registry_device(
        dr.async_get(hass), coordinator.config_entry.entry_id, (DOMAIN, camera.key)
    ).id
    with (
        patch.object(coordinator.management, "require_access", AsyncMock()),
        patch.object(coordinator.alerts, "snooze", AsyncMock()) as snooze,
    ):
        await hass.services.async_call(
            DOMAIN,
            "snooze_alerts",
            {"device_id": device_id, "duration": "until_morning"},
            blocking=True,
            context=Context(user_id=hass_admin_user.id),
        )
    assert snooze.call_args.args[1] == "until_morning"
    assert snooze.call_args.args[2].tzinfo is not None
    with pytest.raises(Exception, match="duration|minutes"):
        await hass.services.async_call(
            DOMAIN,
            "snooze_alerts",
            {"device_id": device_id, "minutes": 60},
            blocking=True,
            context=Context(user_id=hass_admin_user.id),
        )


async def test_the_options_read_follows_owners_and_its_cache(hass, entry):  # noqa: F811
    camera = voice_camera()
    coordinator = await load(hass, entry, camera, cameras=CAMERA_DETAILS)
    snapshot = Snapshot(
        {camera.key: camera},
        cameras={camera.key: voice_details(False)},
        account_access={"test-account": OWNER},
    )
    with (
        patch.object(coordinator.options, "camera_location", AsyncMock(return_value="Other")),
        patch.object(
            coordinator.smart_secure, "configurations", AsyncMock(return_value=SECURE)
        ) as configurations,
        patch.object(
            coordinator.camera_settings, "voices", AsyncMock(return_value=parse_voices(VOICES))
        ),
    ):
        await coordinator._read_options(snapshot)
        assert snapshot.camera_locations == {camera.key: "Other"}
        assert snapshot.smart_secure == {"test-account": SECURE}
        assert snapshot.voices[camera.key].items[0] == (0, "Polite")
        again = replace(snapshot, camera_locations={}, smart_secure={}, voices={})
        await coordinator._read_options(again)
        assert configurations.await_count == 1  # Cached for OPTIONS_TTL.
        assert again.smart_secure == {"test-account": SECURE}
    family = Snapshot({camera.key: camera}, account_access={"test-account": FAMILY})
    await coordinator._read_options(family)
    assert not family.camera_locations and not family.smart_secure


async def test_camera_release_notes_are_read_when_firmware_waits(hass, entry):  # noqa: F811
    camera = voice_camera()
    details = {
        **voice_details(),
        "hw": {"firmwareVer": "1.0", "firmwareUpgradeAvail": "1.1"},
    }
    coordinator = await load(hass, entry, camera, cameras={camera.key: details})
    update = next(state for state in hass.states.async_all("update"))
    entity = hass.data["entity_components"]["update"].get_entity(update.entity_id)
    assert entity.supported_features & UpdateEntityFeature.RELEASE_NOTES
    info = {"notes": "Fixes.", "url": "https://example.invalid/notes", "importance": "normal"}
    with patch.object(coordinator.video, "firmware_info", AsyncMock(return_value=info)):
        assert await entity.async_release_notes() == "Fixes."
    assert entity.release_url == "https://example.invalid/notes"
    with patch.object(
        coordinator.video, "firmware_info", AsyncMock(side_effect=ProtocolError("x"))
    ):
        assert await entity.async_release_notes() is None


def linked_rules(enabled):
    return parse_rules(
        {
            "items": [
                {
                    "id": "camera-rule",
                    "serial_number": "CG-1234-CAM1",
                    "is_enabled": enabled,
                    "linked_alert_id": "door-rule",
                },
                {
                    "id": "door-rule",
                    "serial_number": "TEST-GDO-1",
                    "is_enabled": enabled,
                    "linked_alert_id": "camera-rule",
                },
            ]
        }
    )


@pytest.mark.parametrize("partner_follows,ok", [(True, True), (False, False)])
async def test_a_linked_rule_change_is_confirmed_on_both_halves(
    hass,
    entry,  # noqa: F811
    partner_follows,
    ok,
):
    camera = voice_camera()
    coordinator = await load(hass, entry, camera, cameras=CAMERA_DETAILS)
    coordinator.management.poll_interval = 0
    coordinator.management.poll_attempts = 2
    after = linked_rules(False)
    if not partner_follows:
        after = (after[0], replace(after[1], enabled=True))
    with (
        patch.object(coordinator.management, "require_access", AsyncMock()),
        patch.object(
            coordinator.alerts, "rules", AsyncMock(side_effect=[linked_rules(True), after, after])
        ),
        patch.object(coordinator.client, "device_mutation", AsyncMock()) as write,
    ):
        if ok:
            await coordinator.async_set_alert(camera, "camera-rule", False)
        else:
            with pytest.raises(CommandUncertain):
                await coordinator.async_set_alert(camera, "camera-rule", False)
    assert write.call_args.args[3].endswith("/linked/alerts")
    assert [item["id"] for item in write.call_args.kwargs["json"]["items"]] == [
        "camera-rule",
        "door-rule",
    ]
