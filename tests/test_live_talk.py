"""Talking through a TC camera from a browser: the myq/camera/talk websocket subscription."""

import asyncio

import pytest

from custom_components.myq import live_talk
from custom_components.myq.api.errors import CannotConnect

from .test_media_player import FakeSession, FakeTalk, microphone, speaker  # noqa: F401


async def subscribe(client, entity_id):
    await client.send_json_auto_id({"type": "myq/camera/talk", "entity_id": entity_id})
    result = await client.receive_json()
    return result


async def next_event(client):
    async with asyncio.timeout(2):
        return (await client.receive_json())["event"]


async def test_the_browser_talks_until_it_lets_go(hass, speaker, hass_ws_client):  # noqa: F811
    client = await hass_ws_client(hass)
    result = await subscribe(client, speaker.entity_id)
    assert result["success"]
    ready = await next_event(client)
    assert ready["type"] == "ready"
    handler = ready["handler_id"]
    talk = FakeTalk.instances[0]
    await talk.streaming.wait()
    assert hass.states.get(speaker.entity_id).state == "playing"
    # Whole samples only; an odd byte count is ignored.
    await client.send_bytes(bytes([handler]) + microphone(0.2))
    await client.send_bytes(bytes([handler]) + b"\x01\x02\x03")
    await client.send_json_auto_id({"type": "unsubscribe_events", "subscription": result["id"]})
    assert (await client.receive_json())["success"]
    await hass.async_block_till_done()  # The speaker's talk task sends what is queued.
    assert talk.closed
    assert talk.frames == list(range(10)) and talk.ended
    FakeSession.instances[0].close.assert_awaited_once()


async def test_a_talk_ends_by_itself_after_its_limit(
    hass,
    speaker,  # noqa: F811
    hass_ws_client,
    monkeypatch,
):
    monkeypatch.setattr(live_talk, "MAX_TALK_SECONDS", 0.05)
    client = await hass_ws_client(hass)
    result = await subscribe(client, speaker.entity_id)
    assert (await next_event(client))["type"] == "ready"
    assert await next_event(client) == {"type": "ended"}
    assert FakeTalk.instances[0].ended
    # Audio still on its way reaches a handler until the browser unsubscribes.
    await client.send_json_auto_id({"type": "unsubscribe_events", "subscription": result["id"]})
    assert (await client.receive_json())["success"]


async def test_a_talk_that_cannot_start_says_why(hass, speaker, hass_ws_client):  # noqa: F811
    FakeTalk.open_error = CannotConnect("The camera did not answer the talkback request")
    client = await hass_ws_client(hass)
    assert (await subscribe(client, speaker.entity_id))["success"]
    assert await next_event(client) == {
        "type": "error",
        "message": "The camera did not answer the talkback request",
    }
    assert FakeTalk.instances[0].closed


async def test_letting_go_while_the_camera_is_asked_stops_the_talk(
    hass,
    speaker,  # noqa: F811
    hass_ws_client,
    monkeypatch,
):
    opened = asyncio.Event()

    async def slow_open(self):
        opened.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(FakeTalk, "open", slow_open)
    client = await hass_ws_client(hass)
    result = await subscribe(client, speaker.entity_id)
    await opened.wait()
    await client.send_json_auto_id({"type": "unsubscribe_events", "subscription": result["id"]})
    assert (await client.receive_json())["success"]
    await hass.async_block_till_done()
    talk = FakeTalk.instances[0]
    assert talk.closed and not hasattr(talk, "ended")
    assert hass.states.get(speaker.entity_id).state == "idle"


@pytest.mark.parametrize("entity_id", ["media_player.not_myq", "camera.anything"])
async def test_only_a_myq_speaker_can_be_talked_through(
    hass,
    speaker,  # noqa: F811
    hass_ws_client,
    entity_id,
):
    client = await hass_ws_client(hass)
    result = await subscribe(client, entity_id)
    assert result["error"]["code"] == "not_found"


async def test_talking_needs_control_of_the_speaker(
    hass,
    speaker,  # noqa: F811
    hass_ws_client,
    hass_read_only_access_token,
):
    client = await hass_ws_client(hass, hass_read_only_access_token)
    result = await subscribe(client, speaker.entity_id)
    assert result["error"]["code"] == "unauthorized"
    assert FakeTalk.instances == []
