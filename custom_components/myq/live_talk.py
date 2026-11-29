"""Talk through a TC camera from a browser's microphone, over Home Assistant's websocket.

A subscription to ``myq/camera/talk`` opens a talk on the camera's Speaker. Once the
camera listens, the subscription's ``ready`` event names a binary handler: the browser
sends its microphone as 16-bit mono PCM at 16 kHz (tend_audio.MICROPHONE_RATE) in binary
messages led by that handler's byte. Ending the subscription finishes the talk; the
``ended`` event says the talk ended by itself (its time limit, a failure, or another
talk taking the speaker), and ``error`` that it could not start.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Final

import voluptuous as vol
from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.components import websocket_api
from homeassistant.components.media_player import DATA_COMPONENT
from homeassistant.components.websocket_api.connection import ActiveConnection
from homeassistant.components.websocket_api.const import ERR_NOT_FOUND
from homeassistant.components.websocket_api.decorators import websocket_command
from homeassistant.components.websocket_api.messages import event_message
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers import config_validation as cv

from .api.errors import MyQError
from .api.tend_audio import LiveTalk
from .media_player import MyQCameraSpeaker

_LOGGER = logging.getLogger(__name__)

# One press talks for at most this long, as the microphone buttons of WebRTC cameras.
MAX_TALK_SECONDS: Final = 30
MAX_CHUNK_BYTES: Final = 32000  # One second of audio in one message.


@callback
def async_setup_live_talk(hass: HomeAssistant) -> None:
    websocket_api.async_register_command(hass, _ws_talk)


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
    component = hass.data.get(DATA_COMPONENT)
    speaker = component.get_entity(entity_id) if component is not None else None
    if not isinstance(speaker, MyQCameraSpeaker):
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
