"""Allowlisted diagnostics exclude identifiers, tokens, media, and arbitrary payloads."""

from datetime import UTC, datetime

from .api.associations import wifi_gdo_pairs
from .api.client import list_version
from .api.tend_audio import speaker_summary
from .api.tend_quality import video_capabilities
from .api.video import override_modes, power_summary
from .camera import _live_route
from .media_player import has_speaker


def changed_at(value: object) -> str | None:
    """When MyQ last saw a device go online or offline, in UTC to the second.

    Only a time is kept: anything else MyQ sends there is shown as "unrecognised".
    """
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 40:
        return "unrecognised"
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return "unrecognised"
    if moment.tzinfo is not None:
        moment = moment.astimezone(UTC)
    return moment.isoformat(timespec="seconds")


async def async_get_config_entry_diagnostics(hass, entry):
    coordinator = entry.runtime_data
    devices = coordinator.data.devices
    positions = {key: index for index, key in enumerate(devices)}
    pairs = wifi_gdo_pairs(devices)
    merged = getattr(coordinator, "gateway_openers", {})
    monitor = getattr(coordinator, "status_monitor", None)

    def live_video(device):
        if not device.is_camera:
            return {}
        source = getattr(coordinator, "video_sources", {}).get(device.key)
        details = coordinator.data.cameras.get(device.key)
        video = getattr(coordinator, "video", None)
        return {
            # "legacy": a TC camera served as a stream source; "kvs": MyQ WebRTC.
            "live_video_route": _live_route(device, details or {}),
            # Whether the camera reports MyQ's WebRTC route, which the app can use.
            "webrtc_listed": (
                details.get("cap", {}).get("cam", {}).get("kvsWebRTC") is True if details else None
            ),
            # What decides whether live video wakes the camera, and the last wake's result.
            "camera_power": power_summary(details) if details else None,
            # The video limits the camera lists and its own picture settings.
            "video_quality": video_capabilities(details) if details else None,
            # Talkback and stored sounds, and whether the camera has a Speaker entity.
            "speaker": (
                {**speaker_summary(details), "entity": has_speaker(device, details)}
                if details
                else None
            ),
            # The Speaker's recent talks from a microphone (the panel, a card, or posted by
            # a player such as Frigate's go2rtc), and posted talks that brought no audio.
            "talks": stats.summary()
            if (stats := getattr(coordinator, "talk_stats", {}).get(device.key)) is not None
            else None,
            # Where the device document lists video modes that fail (key path only).
            "override_modes_path": override_modes(details)[1] if details else None,
            "last_wake": getattr(video, "wakes", {}).get(device.key),
            "live_video_source": source.status() if source is not None else None,
            "live_view_open": device.key in getattr(coordinator, "live_sessions", {})
            or (source is not None and source.session is not None),
        }

    def gateway_status(device):
        if device.device_type != "wifigdogateway":
            return {}
        opener = pairs.get(device.key)
        status = "no_unique_match"
        if opener is not None:
            status = "merged" if merged.get(device.key) == opener.key else "registry_blocked"
        return {
            "opener_index": positions[opener.key] if opener is not None else None,
            "merge_status": status,
        }

    return {
        "last_update_success": coordinator.last_update_success,
        "account_access_error": coordinator.data.account_access_error,
        # Account feature flags that change how live video starts (None: not read yet).
        "live_video_flags": getattr(getattr(coordinator, "video", None), "live_flags", None),
        # The device list's version, chosen by the account's flags.
        "device_list_version": list_version(
            getattr(getattr(coordinator, "client", None), "flags", frozenset())
        ),
        # The idle Tend connection uses the same login as live video.
        "camera_status_connected": getattr(monitor, "connected", None),
        "camera_status_error": getattr(monitor, "last_error", None),
        # Its latest sign-in attempts: when, how long, how each turned out and ended.
        "camera_status_attempts": getattr(monitor, "recent_attempts", None),
        "devices": [
            {
                "device_type": device.device_type,
                "family": device.family,
                "online": device.online,
                # MyQ's time of its last online change: a reconnection shows here.
                "online_changed_at": changed_at(device.state.get("online_change_time")),
                "door_state": device.door_state,
                "state_fields": sorted(device.state),
                "parent_link_fields": [
                    name
                    for name, value in (
                        ("gateway_id", device.gateway_id),
                        ("parent_device_id", device.parent_device_id),
                        ("parent_serial_number", device.state.get("parent_serial_number")),
                    )
                    if isinstance(value, str) and value
                ],
                **gateway_status(device),
                **live_video(device),
                "camera_details_available": device.key in coordinator.data.cameras,
                "camera_error": coordinator.data.camera_errors.get(device.key),
                "garage_settings_error": coordinator.data.garage_errors.get(device.key),
                # Counts and error names only: history and alert content name people.
                "history_events": len(coordinator.data.history.get(device.key, ())),
                "history_error": coordinator.data.history_errors.get(device.account_id),
                "alert_rules": len(coordinator.data.alerts.get(device.key, ())),
                "alert_error": coordinator.data.alert_errors.get(device.account_id),
                # Camera location, voice list or the account's Smart Secure read.
                "option_error": (options := getattr(coordinator.data, "option_errors", {})).get(
                    device.key
                )
                or options.get(device.account_id),
                "account_role": (
                    access.role
                    if (access := coordinator.data.account_access.get(device.account_id))
                    else "unknown"
                ),
            }
            for device in devices.values()
        ],
    }
