"""Talk through a TC camera from a microphone: a browser's, or one relayed by go2rtc.

A subscription to ``myq/camera/talk`` opens a talk on the camera's Speaker. Once the
camera listens, the subscription's ``ready`` event names a binary handler: the browser
sends its microphone as 16-bit mono PCM at 16 kHz (tend_audio.MICROPHONE_RATE) in binary
messages led by that handler's byte. Ending the subscription finishes the talk; the
``ended`` event says the talk ended by itself (its time limit, a failure, or another
talk taking the speaker), and ``error`` that it could not start.

``POST /api/myq/talk/<speaker>`` takes the same audio as the body of one request, for
players outside Home Assistant: go2rtc's backchannel, behind Frigate's talk button,
runs a command with the microphone on its input, and FFmpeg posts it here.

Each Speaker keeps its recent talks for diagnostics (TalkStats): when each began, how
long the camera took to listen, how much audio came and why it ended.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Any, Final

import aiohttp
import voluptuous as vol
from aiohttp import web
from aiohttp.http_exceptions import HttpProcessingError
from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.components import websocket_api
from homeassistant.components.http import KEY_HASS, KEY_HASS_USER, HomeAssistantView
from homeassistant.components.media_player import DATA_COMPONENT
from homeassistant.components.websocket_api.connection import ActiveConnection
from homeassistant.components.websocket_api.const import ERR_NOT_FOUND
from homeassistant.components.websocket_api.decorators import websocket_command
from homeassistant.components.websocket_api.messages import event_message
from homeassistant.core import HomeAssistant, callback, valid_entity_id
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers import config_validation as cv

from .api.errors import CommandRejected, MyQError
from .api.tend_audio import MICROPHONE_RATE, LiveTalk
from .media_player import MyQCameraSpeaker

_LOGGER = logging.getLogger(__name__)

# One press talks for at most this long, as the microphone buttons of WebRTC cameras.
MAX_TALK_SECONDS: Final = 30
MAX_CHUNK_BYTES: Final = 32000  # One second of audio in one message.
# A talk posted by a player: held while its talk button is on, so a longer limit. It
# also ends when no audio arrives for IDLE_SECONDS (a player that is talking sends
# audio all the time, silence included).
MAX_POSTED_TALK_SECONDS: Final = 300
IDLE_SECONDS: Final = 5.0
# How long a posted talk waits for its first audio. go2rtc runs its command, and
# FFmpeg's request arrives, as soon as talk is turned on: the browser's connection
# that carries the microphone may still be starting.
FIRST_AUDIO_SECONDS: Final = 60.0
READ_BYTES: Final = 3200  # A tenth of a second.
RECENT_TALKS: Final = 8  # Talks kept for diagnostics, the latest first.
# Entity IDs a talk was posted for that no Speaker has, each logged once.
MAX_UNKNOWN_IDS: Final = 32


@callback
def async_setup_live_talk(hass: HomeAssistant) -> None:
    websocket_api.async_register_command(hass, _ws_talk)
    hass.http.register_view(MyQTalkView())


def _speaker(hass: HomeAssistant, entity_id: str) -> MyQCameraSpeaker | None:
    component = hass.data.get(DATA_COMPONENT)
    speaker = component.get_entity(entity_id) if component is not None else None
    return speaker if isinstance(speaker, MyQCameraSpeaker) else None


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class TalkRecord:
    """One talk from a microphone, as its diagnostics show it.

    ``summary`` is the entry kept in TalkStats, filled in as the talk goes on.
    """

    def __init__(self, source: str, waited: float | None = None) -> None:
        self._began = time.monotonic()
        self.received = 0  # Bytes of microphone audio.
        self._talk: LiveTalk | None = None
        self.summary: dict[str, Any] = {
            # To match with a player's or the camera's own clock.
            "began_at": _now(),
            # "browser": the panel or a card; "posted": a player such as Frigate's go2rtc.
            "from": source,
            # A posted talk: seconds from the request to its first audio.
            "waited_for_audio": None if waited is None else round(waited, 1),
            "listening_after": None,  # Seconds until the camera listened.
            "seconds": None,
            "audio_seconds": None,
            # Frames left out to keep the talk close to what is being said (LiveTalk).
            "frames_dropped": None,
            # Milliseconds the frames sent waited in Home Assistant: average and longest.
            "frame_wait_ms": None,
            # Times the queue ran dry mid-talk, and the camera got nothing until it refilled.
            "underruns": None,
            # Times sending to the camera stalled, and went on without its backlog.
            "send_stalls": None,
            "ended": None,
        }

    def end(self, reason: str) -> None:
        """Why the talk ended; the first reason given stands."""
        if self.summary["ended"] is None:
            self.summary["ended"] = reason

    def listening(self, talk: LiveTalk) -> None:
        self._talk = talk
        self.summary["listening_after"] = round(time.monotonic() - self._began, 1)

    def close(self) -> None:
        self.end("ended" if self._talk is not None else "stopped before the camera listened")
        self.summary["seconds"] = round(time.monotonic() - self._began, 1)
        self.summary["audio_seconds"] = round(self.received / (MICROPHONE_RATE * 2), 1)
        if (talk := self._talk) is not None:
            self.summary["frames_dropped"] = talk.dropped
            if talk.frames_sent:
                self.summary["frame_wait_ms"] = {
                    "average": round(talk.waited / talk.frames_sent * 1000),
                    "longest": round(talk.longest_wait * 1000),
                }
            self.summary["underruns"] = talk.underruns
            self.summary["send_stalls"] = talk.stalls


class TalkStats:
    """A Speaker's recent talks from a microphone: times, counts and reasons only.

    A posted talk that brings no audio opens nothing, as go2rtc also runs its command
    when Frigate probes the stream; it is kept apart, with how long it waited and why
    its request ended.
    """

    def __init__(self) -> None:
        self.recent: deque[dict[str, Any]] = deque(maxlen=RECENT_TALKS)
        self.posted_without_audio = 0
        self.recent_without_audio: deque[dict[str, Any]] = deque(maxlen=RECENT_TALKS)

    def begin(self, source: str, waited: float | None = None) -> TalkRecord:
        record = TalkRecord(source, waited)
        self.recent.appendleft(record.summary)
        return record

    def no_audio(self, waited: float, ended: str) -> None:
        self.posted_without_audio += 1
        self.recent_without_audio.appendleft(
            {"at": _now(), "waited": round(waited, 1), "ended": ended}
        )

    def summary(self) -> dict[str, Any]:
        return {
            "recent_talks": [dict(talk) for talk in self.recent],
            "posted_without_audio": self.posted_without_audio,
            "recent_posted_without_audio": [dict(post) for post in self.recent_without_audio],
        }


def talk_stats(speaker: MyQCameraSpeaker) -> TalkStats:
    """The Speaker's talk diagnostics, kept by the coordinator for its device."""
    stats: dict[str, TalkStats] = speaker.coordinator.talk_stats
    if (found := stats.get(speaker.device_key)) is None:
        found = stats[speaker.device_key] = TalkStats()
    return found


class _Body:
    """A request body read as whole 16-bit samples; ends when it ends, breaks or stalls.

    ``ended`` says which, once a read has returned nothing.
    """

    def __init__(self, content: aiohttp.StreamReader) -> None:
        self._content = content
        self._odd = b""
        self.ended = ""

    async def read(self, wait: float | None = None) -> bytes:
        """The next audio, waiting up to ``wait`` seconds for it (IDLE_SECONDS)."""
        wait = IDLE_SECONDS if wait is None else wait
        while True:
            try:
                async with asyncio.timeout(wait):
                    data = await self._content.read(READ_BYTES)
            except TimeoutError:
                self.ended = f"no audio for {wait:g} s"
                return b""
            except (OSError, aiohttp.ClientError, HttpProcessingError):
                self.ended = "the sender's connection broke"
                return b""
            if not data:
                self.ended = "the sender stopped"
                return b""
            data = self._odd + data
            whole = len(data) - len(data) % 2
            self._odd = data[whole:]
            if whole:
                return data[:whole]


class MyQTalkView(HomeAssistantView):
    """Talk through a camera's Speaker with the request body: 16-bit mono PCM at 16 kHz.

    Nothing is asked of the camera until sound arrives, which can take a while
    (FIRST_AUDIO_SECONDS): go2rtc runs its backchannel command as soon as talk is
    turned on, and also when Frigate probes the stream, which sends none. The talk ends
    with the body, when the sender stops sending or goes away, after
    MAX_POSTED_TALK_SECONDS, or when something else takes the speaker. The user needs
    control of the Speaker.
    """

    url = "/api/myq/talk/{entity_id}"
    name = "api:myq:talk"
    requires_auth = True

    def __init__(self) -> None:
        self._unknown: set[str] = set()

    async def post(self, request: web.Request, entity_id: str) -> web.Response:
        hass = request.app[KEY_HASS]
        user = request[KEY_HASS_USER]
        if not valid_entity_id(entity_id):
            return self._not_a_speaker(entity_id)
        if not user.permissions.check_entity(entity_id, POLICY_CONTROL):
            raise Unauthorized(entity_id=entity_id, permission=POLICY_CONTROL)
        speaker = _speaker(hass, entity_id)
        if speaker is None:
            return self._not_a_speaker(entity_id)
        stats = talk_stats(speaker)
        arrived = time.monotonic()
        body = _Body(request.content)
        first = await body.read(FIRST_AUDIO_SECONDS)
        if not first:
            stats.no_audio(time.monotonic() - arrived, body.ended)
            _LOGGER.debug("A talk posted for %s brought no audio: %s", entity_id, body.ended)
            return web.Response(status=HTTPStatus.NO_CONTENT)
        record = stats.begin("posted", time.monotonic() - arrived)
        record.received = len(first)
        try:
            try:
                talk, task = await speaker.async_start_live_talk(record.end)
            except MyQError as err:
                record.end(f"could not start: {err}")
                status = (
                    HTTPStatus.CONFLICT
                    if isinstance(err, CommandRejected)
                    else HTTPStatus.SERVICE_UNAVAILABLE
                )
                return self.json_message(str(err), status)
            record.listening(talk)

            def at_limit() -> None:
                record.end("time limit")
                talk.finish()

            limit = hass.loop.call_later(MAX_POSTED_TALK_SECONDS, at_limit)
            try:
                talk.feed(first)
                while True:
                    chunk = asyncio.ensure_future(body.read())
                    done, _ = await asyncio.wait({chunk, task}, return_when=asyncio.FIRST_COMPLETED)
                    if chunk not in done:
                        chunk.cancel()  # The talk ended by itself.
                        break
                    data = chunk.result()
                    if not data:
                        record.end(body.ended)
                        break
                    record.received += len(data)
                    talk.feed(data)
            finally:
                limit.cancel()
                talk.finish()
            # Sends what is queued, then stops; not awaited directly, as in _ws_talk.
            await asyncio.wait({task})
            return web.Response(status=HTTPStatus.NO_CONTENT)
        finally:
            record.close()
            _LOGGER.debug("A talk posted for %s ended: %s", entity_id, record.summary["ended"])

    def _not_a_speaker(self, entity_id: str) -> web.Response:
        """404, logged the first time: FFmpeg reads no response, so the talk is silent."""
        if entity_id not in self._unknown and len(self._unknown) < MAX_UNKNOWN_IDS:
            self._unknown.add(entity_id)
            _LOGGER.warning(
                "A talk was posted for %r, which is not a MyQ camera Speaker; "
                "check the entity ID in the address the talk is posted to",
                entity_id,
            )
        return self.json_message("No MyQ camera speaker has that ID", HTTPStatus.NOT_FOUND)


@websocket_command(
    {
        vol.Required("type"): "myq/camera/talk",
        # The camera's Speaker.
        vol.Required("entity_id"): cv.entity_id,
    }
)
@callback
def _ws_talk(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> None:
    entity_id = msg["entity_id"]
    if not connection.user.permissions.check_entity(entity_id, POLICY_CONTROL):
        raise Unauthorized(entity_id=entity_id, permission=POLICY_CONTROL)
    speaker = _speaker(hass, entity_id)
    if speaker is None:
        connection.send_error(msg["id"], ERR_NOT_FOUND, "No MyQ camera speaker has that ID")
        return
    msg_id = msg["id"]
    talk: LiveTalk | None = None
    subscribed = True
    record = talk_stats(speaker).begin("browser")

    @callback
    def receive(_hass: HomeAssistant, _connection: ActiveConnection, data: bytes) -> None:
        # Whole 16-bit samples only; anything else is ignored rather than raised, which
        # would unregister the handler and log the browser's next message as an error.
        if talk is not None and 0 < len(data) <= MAX_CHUNK_BYTES and not len(data) % 2:
            record.received += len(data)
            talk.feed(data)

    # Kept until the browser unsubscribes, so audio already on its way when the talk
    # ends by itself reaches a handler.
    handler_id, unregister = connection.async_register_binary_handler(receive)

    @callback
    def send(event: dict[str, Any]) -> None:
        if subscribed:
            connection.send_message(event_message(msg_id, event))

    async def run() -> None:
        try:
            await talk_until_done()
        finally:
            record.close()

    async def talk_until_done() -> None:
        nonlocal talk
        try:
            live, task = await speaker.async_start_live_talk(record.end)
        except MyQError as err:
            record.end(f"could not start: {err}")
            send({"type": "error", "message": str(err)})
            return
        except Exception:
            _LOGGER.exception("Unexpected error while starting a MyQ camera talk")
            record.end("could not start")
            send({"type": "error", "message": "The talk could not start"})
            return
        talk = live
        record.listening(live)
        if not subscribed:
            live.finish()  # The browser let go while the camera was asked.
            return
        send({"type": "ready", "handler_id": handler_id})

        def at_limit() -> None:
            record.end("time limit")
            live.finish()

        limit = hass.loop.call_later(MAX_TALK_SECONDS, at_limit)
        try:
            # Not awaited directly: a talk stopped by something else is cancelled,
            # which is no reason to cancel this task.
            await asyncio.wait({task})
        finally:
            limit.cancel()
            live.finish()
        send({"type": "ended"})

    opening = hass.async_create_background_task(run(), "MyQ camera live talk")

    @callback
    def unsubscribe() -> None:
        nonlocal subscribed
        subscribed = False
        unregister()
        if talk is not None:
            record.end("released")
            talk.finish()
        else:
            record.end("released before the camera listened")
            opening.cancel()

    connection.subscriptions[msg_id] = unsubscribe
    connection.send_result(msg_id)
