"""Talking through a TC camera from a browser: the myq/camera/talk websocket subscription."""

import asyncio
from unittest.mock import MagicMock

import aiohttp
import pytest
from aiohttp import StreamReader

from custom_components.myq import live_talk
from custom_components.myq.api.errors import CannotConnect
from custom_components.myq.diagnostics import async_get_config_entry_diagnostics

from .test_media_player import FakeSession, FakeTalk, microphone, speaker  # noqa: F401


async def subscribe(client, entity_id):
    await client.send_json_auto_id({"type": "myq/camera/talk", "entity_id": entity_id})
    result = await client.receive_json()
    return result


async def next_event(client):
    async with asyncio.timeout(2):
        return (await client.receive_json())["event"]


def talks(fixture):
    """The Speaker's talk diagnostics."""
    return fixture.coordinator.talk_stats[fixture.device.key].summary()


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
    [record] = talks(speaker)["recent_talks"]
    assert record["from"] == "browser" and record["ended"] == "released"
    assert record["audio_seconds"] == 0.2 and record["frames_dropped"] == 0
    assert record["listening_after"] is not None and record["seconds"] is not None
    assert record["waited_for_audio"] is None
    assert record["underruns"] == 0 and record["send_stalls"] == 0
    wait = record["frame_wait_ms"]
    assert set(wait) == {"average", "longest"} and 0 <= wait["average"] <= wait["longest"]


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
    assert talks(speaker)["recent_talks"][0]["ended"] == "time limit"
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
    [record] = talks(speaker)["recent_talks"]
    assert record["ended"] == "could not start: The camera did not answer the talkback request"
    assert record["listening_after"] is None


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
    [record] = talks(speaker)["recent_talks"]
    assert record["ended"] == "released before the camera listened"
    assert record["listening_after"] is None and record["seconds"] is not None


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


# --- A talk posted by a player outside Home Assistant (go2rtc, for Frigate) -----------


def talk_url(entity_id):
    return f"/api/myq/talk/{entity_id}"


async def test_a_posted_microphone_talks_until_its_body_ends(
    hass,
    speaker,  # noqa: F811
    hass_client,
):
    client = await hass_client()

    async def body():
        yield microphone(0.1)
        yield microphone(0.1)[:-1]  # Samples split across pieces are joined.
        yield microphone(0.1)[-1:]

    response = await client.post(talk_url(speaker.entity_id), data=body())
    assert response.status == 204
    await hass.async_block_till_done()
    talk = FakeTalk.instances[0]
    assert talk.frames == list(range(10)) and talk.ended and talk.closed  # 0.2 s
    [record] = talks(speaker)["recent_talks"]
    assert record["from"] == "posted" and record["ended"] == "the sender stopped"
    assert record["audio_seconds"] == 0.2 and record["waited_for_audio"] is not None
    data = await async_get_config_entry_diagnostics(hass, speaker.entry)
    assert data["devices"][0]["talks"]["recent_talks"] == [record]


async def test_a_posted_talk_waits_for_its_first_audio(
    hass,
    speaker,  # noqa: F811
    hass_client,
    monkeypatch,
):
    # go2rtc runs the command as soon as talk is turned on; the browser's connection
    # that carries the microphone may take longer than a pause in the audio may.
    monkeypatch.setattr(live_talk, "IDLE_SECONDS", 0.05)
    client = await hass_client()

    async def body():
        audio = microphone(0.2)
        yield audio[:1]  # The request is on its way; not a whole sample yet.
        await asyncio.sleep(0.2)
        yield audio[1:]

    response = await client.post(talk_url(speaker.entity_id), data=body())
    assert response.status == 204
    await hass.async_block_till_done()
    assert FakeTalk.instances[0].frames == list(range(10))
    assert talks(speaker)["recent_talks"][0]["waited_for_audio"] >= 0.2


async def test_a_post_without_sound_opens_no_talk(hass, speaker, hass_client):  # noqa: F811
    # go2rtc runs its backchannel command for Frigate's probe too; it sends nothing.
    client = await hass_client()
    response = await client.post(talk_url(speaker.entity_id), data=b"")
    assert response.status == 204
    assert FakeTalk.instances == []
    summary = talks(speaker)
    assert summary["recent_talks"] == [] and summary["posted_without_audio"] == 1
    assert summary["recent_posted_without_audio"][0]["ended"] == "the sender stopped"


async def test_a_posted_talk_that_cannot_start_says_why(hass, speaker, hass_client):  # noqa: F811
    FakeTalk.open_error = CannotConnect("The camera did not answer the talkback request")
    client = await hass_client()
    response = await client.post(talk_url(speaker.entity_id), data=microphone(0.1))
    assert response.status == 503
    assert (await response.json())["message"] == "The camera did not answer the talkback request"
    assert talks(speaker)["recent_talks"][0]["ended"] == (
        "could not start: The camera did not answer the talkback request"
    )


@pytest.mark.parametrize("entity_id", ["media_player.not_myq", "camera.anything", "bad id"])
async def test_only_a_myq_speaker_takes_a_posted_talk(
    hass,
    speaker,  # noqa: F811
    hass_client,
    entity_id,
):
    client = await hass_client()
    response = await client.post(talk_url(entity_id), data=microphone(0.1))
    assert response.status == 404
    assert FakeTalk.instances == []


async def test_a_talk_posted_for_another_entity_is_logged_once(
    hass,
    speaker,  # noqa: F811
    hass_client,
    caplog,
):
    client = await hass_client()
    for _ in range(2):
        response = await client.post(talk_url("media_player.not_myq"), data=microphone(0.1))
        assert response.status == 404
    warnings = [r for r in caplog.records if "not a MyQ camera Speaker" in r.getMessage()]
    assert len(warnings) == 1
    assert "media_player.not_myq" in warnings[0].getMessage()


async def test_a_posted_talk_needs_control_of_the_speaker(
    hass,
    speaker,  # noqa: F811
    hass_client,
    hass_client_no_auth,
    hass_read_only_access_token,
):
    client = await hass_client(hass_read_only_access_token)
    response = await client.post(talk_url(speaker.entity_id), data=microphone(0.1))
    assert response.status == 401
    anonymous = await hass_client_no_auth()
    response = await anonymous.post(talk_url(speaker.entity_id), data=microphone(0.1))
    assert response.status == 401
    assert FakeTalk.instances == []


async def test_a_posted_body_is_read_in_whole_samples_until_it_stalls(monkeypatch):
    monkeypatch.setattr(live_talk, "IDLE_SECONDS", 0.05)
    content = StreamReader(MagicMock(), 2**16, loop=asyncio.get_running_loop())
    body = live_talk._Body(content)
    content.feed_data(b"\x01\x02\x03")
    assert await body.read() == b"\x01\x02"
    content.feed_data(b"\x04")
    assert await body.read() == b"\x03\x04"
    assert await body.read() == b""  # Nothing more within IDLE_SECONDS: the talk ends.
    assert body.ended == "no audio for 0.05 s"
    content.feed_eof()
    assert await body.read() == b""
    assert body.ended == "the sender stopped"
    broken = StreamReader(MagicMock(), 2**16, loop=asyncio.get_running_loop())
    broken.set_exception(ConnectionResetError("Connection lost"))
    broken_body = live_talk._Body(broken)
    assert await broken_body.read() == b""
    assert broken_body.ended == "the sender's connection broke"


async def test_a_posted_talk_ends_at_its_limit_while_the_sender_still_sends(
    hass,
    speaker,  # noqa: F811
    hass_client,
    monkeypatch,
):
    monkeypatch.setattr(live_talk, "MAX_POSTED_TALK_SECONDS", 0.05)
    client = await hass_client()
    sent = 0

    async def body():
        nonlocal sent
        for _ in range(200):  # Two seconds, far past the limit.
            sent += 1
            yield microphone(0.01)
            await asyncio.sleep(0.01)

    try:
        response = await client.post(talk_url(speaker.entity_id), data=body())
        assert response.status == 204
    except aiohttp.ClientError:
        pass  # The answer may come while the body is still on its way.
    await hass.async_block_till_done()
    talk = FakeTalk.instances[0]
    assert talk.ended and talk.closed
    assert sent < 200
    assert talks(speaker)["recent_talks"][0]["ended"] == "time limit"
