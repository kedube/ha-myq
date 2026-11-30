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
"""

from __future__ import annotations

import asyncio
import logging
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
from .api.tend_audio import LiveTalk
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
READ_BYTES: Final = 3200  # A tenth of a second.


@callback
def async_setup_live_talk(hass: HomeAssistant) -> None:
    websocket_api.async_register_command(hass, _ws_talk)
    hass.http.register_view(MyQTalkView())


def _speaker(hass: HomeAssistant, entity_id: str) -> MyQCameraSpeaker | None:
    component = hass.data.get(DATA_COMPONENT)
    speaker = component.get_entity(entity_id) if component is not None else None
    return speaker if isinstance(speaker, MyQCameraSpeaker) else None


class _Body:
    """A request body read as whole 16-bit samples; ends when it ends, breaks or stalls."""

    def __init__(self, content: aiohttp.StreamReader) -> None:
        self._content = content
        self._odd = b""

    async def read(self) -> bytes:
        while True:
            try:
                async with asyncio.timeout(IDLE_SECONDS):
                    data = await self._content.read(READ_BYTES)
            except (TimeoutError, OSError, aiohttp.ClientError, HttpProcessingError):
                return b""
            if not data:
                return b""
            data = self._odd + data
            whole = len(data) - len(data) % 2
            self._odd = data[whole:]
            if whole:
                return data[:whole]


class MyQTalkView(HomeAssistantView):
    """Talk through a camera's Speaker with the request body: 16-bit mono PCM at 16 kHz.

    Nothing is asked of the camera until sound arrives: go2rtc also runs its backchannel
    command when Frigate probes the stream, and that sends none. The talk ends with the
    body, when the sender stops sending or goes away, after MAX_POSTED_TALK_SECONDS,
    or when something else takes the speaker. The user needs control of the Speaker.
    """

    url = "/api/myq/talk/{entity_id}"
    name = "api:myq:talk"
    requires_auth = True

    async def post(self, request: web.Request, entity_id: str) -> web.Response:
        hass = request.app[KEY_HASS]
        user = request[KEY_HASS_USER]
        if not valid_entity_id(entity_id):
            return self.json_message("No MyQ camera speaker has that ID", HTTPStatus.NOT_FOUND)
        if not user.permissions.check_entity(entity_id, POLICY_CONTROL):
            raise Unauthorized(entity_id=entity_id, permission=POLICY_CONTROL)
        speaker = _speaker(hass, entity_id)
        if speaker is None:
            return self.json_message("No MyQ camera speaker has that ID", HTTPStatus.NOT_FOUND)
        body = _Body(request.content)
        first = await body.read()
        if not first:
            return web.Response(status=HTTPStatus.NO_CONTENT)
        try:
            talk, task = await speaker.async_start_live_talk()
        except MyQError as err:
            status = (
                HTTPStatus.CONFLICT
                if isinstance(err, CommandRejected)
                else HTTPStatus.SERVICE_UNAVAILABLE
            )
            return self.json_message(str(err), status)
        limit = hass.loop.call_later(MAX_POSTED_TALK_SECONDS, talk.finish)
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
                    break
                talk.feed(data)
        finally:
            limit.cancel()
            talk.finish()
        # Sends what is queued, then stops; not awaited directly, as in _ws_talk.
        await asyncio.wait({task})
        return web.Response(status=HTTPStatus.NO_CONTENT)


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

    @callback
    def receive(_hass: HomeAssistant, _connection: ActiveConnection, data: bytes) -> None:
        # Whole 16-bit samples only; anything else is ignored rather than raised, which
        # would unregister the handler and log the browser's next message as an error.
        if talk is not None and 0 < len(data) <= MAX_CHUNK_BYTES and not len(data) % 2:
            talk.feed(data)

    # Kept until the browser unsubscribes, so audio already on its way when the talk
    # ends by itself reaches a handler.
    handler_id, unregister = connection.async_register_binary_handler(receive)

    @callback
    def send(event: dict[str, Any]) -> None:
        if subscribed:
            connection.send_message(event_message(msg_id, event))

    async def run() -> None:
        nonlocal talk
        try:
            talk, task = await speaker.async_start_live_talk()
        except MyQError as err:
            send({"type": "error", "message": str(err)})
            return
        except Exception:
            _LOGGER.exception("Unexpected error while starting a MyQ camera talk")
            send({"type": "error", "message": "The talk could not start"})
            return
        if not subscribed:
            talk.finish()  # The browser let go while the camera was asked.
            return
        send({"type": "ready", "handler_id": handler_id})
        limit = hass.loop.call_later(MAX_TALK_SECONDS, talk.finish)
        try:
            # Not awaited directly: a talk stopped by something else is cancelled,
            # which is no reason to cancel this task.
            await asyncio.wait({task})
        finally:
            limit.cancel()
            talk.finish()
        send({"type": "ended"})

    opening = hass.async_create_background_task(run(), "MyQ camera live talk")

    @callback
    def unsubscribe() -> None:
        nonlocal subscribed
        subscribed = False
        unregister()
        if talk is not None:
            talk.finish()
        else:
            opening.cancel()

    connection.subscriptions[msg_id] = unsubscribe
    connection.send_result(msg_id)
