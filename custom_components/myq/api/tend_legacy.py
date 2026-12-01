"""Tend video negotiation for TC cameras over the authenticated TLS signaling.

The exchange follows clients known to work with these cameras. Where they are lenient
this is too: the broker's pushes are matched by their leading command text, and the
camera's own network address and encryption key come from the login's device list.
That material stays inside the session; none of it reaches entity data or logs.

Video modes are tried in the app's order (MediaConnectionManager): UDP to the camera
(mode 9 with its AES key, 8 without), UDP through Tend's relay (10, or 11 for a camera
listing RTP11=1; only for a camera listing RTP=1), then Tend's TLS video channel (0).

As in the app (VideoCallManager.connect), a live view opens the camera's audio
connection alongside its video: the camera's microphone arrives on it, and talkback
is sent over it.

As the app's ConnectionManager does, one signed-in connection (TendConnection) can
carry the account's camera status and every live view and talkback on it: a view
attaches to it instead of signing in. A view that has no connection to attach to
opens one of its own, and closes it with itself.
"""

import asyncio
import ipaddress
import re
import secrets
import string
import time
import uuid
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from typing import Any

from .errors import (
    AccessDenied,
    CameraWakeFailed,
    CannotConnect,
    MyQError,
    NoVideo,
    ProtocolError,
    SignalingFailed,
)
from .live_audio import CODEC_NAMES
from .tend import (
    HANDSHAKE_TIMEOUT,
    MAX_NAKS,
    WAKEUP_ANSWER_TIMEOUT,
    Frame,
    TendSession,
    _alias,
    denial,
    parse_properties,
    properties,
)
from .tend_channel import JOIN_AUDIO, TendChannel, channel_address
from .tend_quality import (
    COUNT_SECONDS,
    PICTURE_APP,
    QualityStepper,
    picture_size,
    start_settings,
)
from .tend_rtp import TendRtp

# The camera's audio frames: Tend's codec number, the audio, and the RTP sequence
# number (None over the TLS channel).
AudioCallback = Callable[[int, bytes, int | None], None]

OFFER_TIMEOUT = 15
# Once a mode is open and the camera told to start, how long its first video may take
# before the next mode is tried, as the app's MediaConnectionManager waits for its
# first decoded frame (1.5 s straight from the camera, 3 s through the relay, 30 s
# over the TLS channel). UDP gets more here: first video has been seen 1.5 s after
# the start. A camera that may be asleep gets the app's wake allowance on top.
FIRST_VIDEO_SECONDS = 5.0
CHANNEL_FIRST_VIDEO_SECONDS = 30.0
WAKE_ALLOWANCE_SECONDS = 7.0
# Frames read while waiting for the login's answer; a broker may push others first.
LOGIN_FRAMES = 16
RETRY_DELAY = 4
KEEPALIVE_INTERVAL = 35  # ConnectionManager's keepalive thread: every 35 seconds.
CHANNEL_MODE = 0
RTP_MODES = frozenset({8, 9, 10, 11})
_CODEC = re.compile(r"[A-Za-z0-9_.-]{1,24}")
_STATUS = (b"status|", b"device-info|", b"spydonk-device-info|", b"ptz-status|")
_VERB = re.compile(rb"[a-z][a-z0-9-]{0,39}")
RECENT_MESSAGES = 10  # Messages naming a view's camera kept for diagnostics.
RECENT_SETTINGS = 8  # Quality settings sent by a view, kept for diagnostics.
_CORRELATION = string.ascii_letters + string.digits


def correlation_id() -> str:
    """A live view's trace ID, as the app makes one: "LOG-" and 28 letters or digits."""
    return "LOG-" + "".join(secrets.choice(_CORRELATION) for _ in range(28))


def _small_int(value: Any) -> int | None:
    """A header byte the media kept, or None for anything else."""
    return value if type(value) is int and 0 <= value <= 255 else None


def _camera_row(
    inventory: str, destination: str, openers: Iterable[str] = ()
) -> tuple[str, dict[str, str]]:
    """Select one listed camera's row: (identity, NAME=value fields).

    A row is "<account alias>:<camera>,NAME=value+NAME=value". The camera's own alias
    selects its row; failing that, the row naming one of its openers (GSN) does. Zero
    or several matches never fall back to another camera.
    """
    rows = []
    # Only real line ends separate rows: a camera name may hold other separators.
    for line in re.split(r"\r\n|\r|\n", inventory):
        identity, separator, fields = line.partition(",")
        if separator and ":" in identity:
            values = dict(item.split("=", 1) for item in fields.split("+") if "=" in item)
            rows.append((identity, values))
    matches = [row for row in rows if row[0] == destination]
    if not matches:
        serials = {serial for serial in openers if serial}
        matches = [row for row in rows if row[1].get("GSN") in serials]
    if len(matches) != 1:
        raise ProtocolError(
            f"The requested camera was not uniquely listed by Tend ({len(rows)} listed)"
        )
    return matches[0]


def _registration(identity: str, values: dict[str, str]) -> tuple[str, str, str, bytes]:
    """A camera row's (destination, account alias, camera address, AES key)."""
    owner = identity.partition(":")[0]
    if not owner.isascii() or not 1 <= len(owner) <= 256:
        raise ProtocolError("Invalid Tend legacy camera identity")
    key = values.get("AES", "")
    if key and (len(key) != 16 or not key.isascii()):
        raise ProtocolError("Invalid Tend camera media registration")
    try:
        local = str(ipaddress.IPv4Address(values.get("LIP", "")))
    except ValueError:
        local = ""  # Only a preference among the addresses the relay announces.
    return _alias(identity), owner, local, key.encode("ascii")


def _camera_registration(
    inventory: str, destination: str, openers: Iterable[str] = ()
) -> tuple[str, str, str, bytes]:
    """Select one listed camera: (destination, account alias, camera address, AES key)."""
    return _registration(*_camera_row(inventory, destination, openers))


def _modes(
    values: dict[str, str],
    key: bytes,
    channel: bool,
    skip: frozenset[int],
    preferred: int | None = None,
) -> list[int]:
    """The video modes to try, in order. The first UDP mode is tried twice: its first
    rendezvous can miss. Modes MyQ lists as failing for the camera are skipped, unless
    that would leave none. A mode that brought the camera's video recently (preferred)
    is tried first, then the others in their usual order."""
    direct = 9 if key else 8
    modes = [direct, direct]
    if values.get("RTP") == "1":
        modes.append(11 if values.get("RTP11") == "1" else 10)
    if channel:
        modes.append(CHANNEL_MODE)
    modes = [mode for mode in modes if mode not in skip] or modes
    if preferred in modes and modes[0] != preferred:
        modes = [preferred, *(mode for mode in modes if mode != preferred)]
    return modes


def _answers(text: bytes, mode: int) -> bool:
    """An acceptance for the requested mode; one that names no mode is taken as such."""
    parts = text.split(b"|")
    named = parts[2] if len(parts) > 2 else b""
    return not (named.isascii() and named.isdigit()) or int(named) == mode


def _relay(*sources: bytes) -> tuple[str, int]:
    """The first RTP endpoint named in an acceptance's metadata."""
    for source in sources:
        # Java properties escape colons; the endpoint is matched either way.
        match = re.search(rb"rtp://([a-zA-Z0-9.-]+):([0-9]{1,5})", source.replace(b"\\", b""))
        if match is None:
            continue
        host, port = match[1].decode("ascii"), int(match[2])
        if (
            len(host) > 253
            or not 1 <= port <= 65535
            or any(
                not part or len(part) > 63 or part.startswith("-") or part.endswith("-")
                for part in host.split(".")
            )
        ):
            break
        try:
            address = ipaddress.IPv4Address(host)
        except ValueError:
            return host, port
        if (
            address.is_multicast
            or address.is_unspecified
            or address.is_loopback
            or address.is_link_local
            or address.is_reserved
        ):
            break
        return host, port
    raise ProtocolError("Tend did not provide a legacy video relay")


def _texts(frame: Frame) -> list[bytes]:
    """Command texts in a frame, kept as bytes: not every broker push is text."""
    if frame.action != 501:
        return [frame.data] if frame.data else []
    texts = []
    offset = 0
    while len(frame.data) - offset >= 5:
        kind = frame.data[offset]
        length = int.from_bytes(frame.data[offset + 1 : offset + 5], "little")
        offset += 5
        if kind not in (0, 1) or length > len(frame.data) - offset:
            break
        if kind == 0:
            texts.append(frame.data[offset : offset + length])
        offset += length
    return texts


class TendConnection(TendSession):
    """One signed-in Tend connection, shared as the app's ConnectionManager is.

    It signs in with the client profile TC cameras are known to answer for mode 9,
    whose answer lists the account's cameras (device-info-list). The account's camera
    status arrives on it (``on_status``), and live views and talkback attach to it.
    Only one video request (``request_lock``) and one audio request
    (``audio_request_lock``) are outstanding on it at a time: a camera's answer may name
    only the account, not the camera it comes from. Video's and audio's answers differ,
    so one of each may be out at once, as the app's video and audio managers do.
    """

    def __init__(self, on_status: Callable[[str], None] | None = None) -> None:
        super().__init__()
        self._on_status_alias = on_status
        self.inventory = ""
        self.video_channel: tuple[str, int] | None = None
        self.audio_channel: tuple[str, int] | None = None
        self.login_recipient = 0
        self.request_lock = asyncio.Lock()
        self.audio_request_lock = asyncio.Lock()
        self._views: set[LegacyTendSession] = set()

    @property
    def user_alias(self) -> str:
        return self._user_alias

    @property
    def sender(self) -> bytes:
        return self._sender

    @property
    def views(self) -> int:
        return len(self._views)

    def _client_properties(self, access_token: str) -> dict[str, str]:
        # The client profile TC cameras are known to answer for mode 9. The app's own
        # profile (SDK 6) belongs to its KVS WebRTC negotiation, and its answer lists
        # cameras differently.
        return {
            "partner-id": "myQ",
            "CX_UNAME": "",
            "client_type": "Python myqcam",
            "sdk_version": "2.1.0.56",
            "CX_PASSWD": "myQ.accessToken:" + access_token,
            "current_version": "5.243.1.73243",
            "os_name": "Python",
            "app-id": "com.chamberlain.android.liftmaster.myq",
            "os_version": "device-free",
        }

    async def _login_reply(self) -> tuple[Frame, dict[str, str]]:
        # Read on until the answer is a rejection, a redirect or carries a session.
        for _ in range(LOGIN_FRAMES):
            response = await self._read_frame()
            if response.action not in (1, 519):
                continue
            login = parse_properties(response.data)
            if response.action == 1 or login.keys() & {
                "sid",
                "session-id",
                "alias",
                "device-info-list",
                "redirectHost",
                "1",
            }:
                return response, login
        raise ProtocolError("Tend broker did not return a session")

    def _logged_in(self, login: dict[str, str]) -> None:
        alias = login.get("alias")
        self._user_alias = _alias(alias) if alias else ""
        self.inventory = login.get("device-info-list", "")
        # The video and audio channels (mode 0) are joined with the login's identity.
        self.video_channel = channel_address(login, "video")
        self.audio_channel = channel_address(login, "audio")
        self.login_recipient = self._recipient
        # Working clients leave the header's routing field zero after login.
        self._recipient = 0

    async def open(self, access_token: str) -> None:
        """Sign in and keep the connection read and alive until it is closed.

        A network failure is raised as it is, for the caller to name.
        """
        if self._closed is not None:
            raise ProtocolError("A Tend connection cannot be reused")
        if not isinstance(access_token, str) or not 1 <= len(access_token) <= 16384:
            raise ProtocolError("Missing or invalid MyQ camera access token")
        self._closed = asyncio.get_running_loop().create_future()
        try:
            await self._login(access_token)
        except BaseException:
            await self.close()
            raise
        self._tasks = [
            asyncio.create_task(self._listen()),
            asyncio.create_task(self._keepalive()),
        ]

    def update_aliases(self, aliases: set[str]) -> None:
        """Status for every camera on the account arrives here; the owner filters it."""

    def attach(self, view: "LegacyTendSession") -> None:
        if not self.connected:
            raise CannotConnect("The camera connection is not open")
        self._views.add(view)

    def detach(self, view: "LegacyTendSession") -> None:
        self._views.discard(view)

    async def command(
        self, text: str, *, device_alias: str, correlation: str | None = None
    ) -> None:
        """Send one command to a camera; a socket write is not the camera's answer."""
        await self._send(
            411,
            options=properties(
                {"CX_DSTID": device_alias, "CorrelationID": correlation or str(uuid.uuid4())}
            ),
            data=text.encode("utf-8"),
        )

    def _dispatch(self, frame: Frame, text: bytes) -> None:
        if text.startswith(b"kick-out"):
            raise AccessDenied("Tend camera connection was denied or ended")
        if text.startswith(_STATUS):
            parts = text.split(b"|", 2)
            if len(parts) == 3 and self._on_status_alias is not None and not self._closing:
                self._on_status_alias(parts[1].decode("utf-8", "replace"))
        for view in list(self._views):
            try:
                view._message(frame, text)
            except MyQError as error:
                view._fail(error)  # One view's failure is not the connection's.

    async def _listen(self) -> None:
        try:
            while True:
                frame = await self._read_frame()
                # Repeated error replies end it, as for the status connection.
                if frame.action in (1, 310):
                    self._naks += 1
                    if self._naks > MAX_NAKS:
                        raise AccessDenied("Tend camera connection was rejected or ended")
                else:
                    self._naks = 0
                for text in _texts(frame):
                    self._dispatch(frame, text)
        except asyncio.CancelledError:
            raise
        except (AccessDenied, CameraWakeFailed) as error:
            self._fail(error)
        except (OSError, asyncio.IncompleteReadError, MyQError):
            # The camera service dropped: a start under way is tried again at once, and a
            # view that had been streaming is renewed (tend_source).
            self._fail(SignalingFailed("Tend camera signaling disconnected"))

    async def _keepalive(self) -> None:
        # Working clients send the first keepalive after one interval, not at once.
        try:
            while True:
                await asyncio.sleep(KEEPALIVE_INTERVAL)
                await self._send(526)
        except asyncio.CancelledError:
            raise
        except (OSError, MyQError):
            self._fail(SignalingFailed("Tend camera signaling disconnected"))

    def _fail(self, failure: MyQError) -> None:
        super()._fail(failure)
        for view in list(self._views):
            view._fail(failure)

    async def _close(self) -> None:
        await super()._close()
        # Views on a connection that is gone end with it.
        for view in list(self._views):
            view._fail(self._failure or CannotConnect("Tend camera signaling ended"))
        self._views.clear()


class LegacyTendSession(TendSession):
    """A TC camera video session: TLS signaling plus UDP ports or a TLS video channel.

    ``on_video`` receives each encoded H.264 record as the camera sent it. Given a
    ``connection``, the session runs over it; otherwise it signs in with its own.
    """

    def __init__(
        self, openers: Iterable[str] = (), connection: TendConnection | None = None
    ) -> None:
        super().__init__()
        self._video_mode = 9
        self._openers = frozenset(openers)
        self._connection = connection
        self._owns_connection = connection is None
        self._media: TendRtp | TendChannel | None = None
        self._offer: asyncio.Future[tuple[str, int] | None] | None = None
        self._audio_offer: asyncio.Future[tuple[str, int] | None] | None = None
        self._audio_mode = 9
        self._legacy_cleanup: asyncio.Task | None = None
        self._row: dict[str, str] = {}
        self._camera_ip = ""
        self._key = b""
        self._tried: list[int] = []
        # How each video mode tried turned out, in order: no addresses.
        self._results: list[str] = []
        # The latest messages naming the camera, the latest first: when (UTC) and the
        # command word alone, for diagnostics.
        self._heard: list[dict[str, str]] = []
        # How Tend's list gave the camera: under its own alias, or its opener's serial.
        self._listed_by: str | None = None
        # Set by the first video record of the mode being tried.
        self._video_seen = asyncio.Event()
        self.on_video: Callable[[bytes], None] | None = None
        self.on_audio: AudioCallback | None = None
        # Open the camera's audio connection along with its video, as a live view does.
        self.listen = False
        self.audio_error: str | None = None
        self._audio_link: AudioLink | None = None
        self._audio_task: asyncio.Task | None = None
        # One audio request at a time: the camera's answer names no request.
        self._audio_lock = asyncio.Lock()
        self._audio_heard: set[int] = set()
        # Modes MyQ lists as failing for this camera (enable_connection_mode_override).
        self.skip_modes: frozenset[int] = frozenset()
        # The mode that last brought this camera's video, given by the view's owner.
        self.preferred_mode: int | None = None
        # One trace ID for the whole view, as the app's: every mode tried, the audio
        # connection and the quality settings carry it.
        self._correlation = correlation_id()
        # The camera's details, given by the view's owner, and the integration's choice
        # of picture (tend_quality.PICTURE_*): what the camera is asked for.
        self.details: dict[str, Any] = {}
        self.picture = PICTURE_APP
        self._stepper: QualityStepper | None = None
        self._quality_task: asyncio.Task | None = None
        # Quality settings sent, the latest first: when (UTC) and the values.
        self._settings_sent: list[dict[str, str]] = []

    @property
    def media(self) -> TendRtp | TendChannel | None:
        return self._media

    @property
    def connected(self) -> bool:
        return (
            self._connection is not None
            and self._connection.connected
            and self._closed is not None
            and not self._closed.done()
            and not self._closing
        )

    @property
    def camera_messages(self) -> list[dict[str, str]]:
        return [dict(message) for message in self._heard]

    def _note(self, text: bytes) -> None:
        """Keep the command word of a message naming this camera, and when it came."""
        verb, _, rest = text.partition(b"|")
        target = rest.partition(b"|")[0].decode("utf-8", "replace")
        if not target or target not in {self._device_alias, self._video_alias}:
            return
        heard = {
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "message": verb.decode("ascii") if _VERB.fullmatch(verb) else "other",
        }
        self._heard = [heard, *self._heard][:RECENT_MESSAGES]

    @property
    def _video_channel(self) -> tuple[str, int] | None:
        return self._connection.video_channel if self._connection is not None else None

    @property
    def speaker_codecs(self) -> list[str]:
        """The talkback codecs the camera's row lists (SPKCDLIST, "opus:g711")."""
        listed = self._row.get("SPKCDLIST", "")
        return sorted(
            {name.strip().lower() for name in listed.split(":") if _CODEC.fullmatch(name.strip())}
        )[:8]

    @property
    def transport(self) -> dict[str, Any]:
        """How video and audio were reached, for diagnostics: no addresses."""
        link = self._audio_link
        return {
            # "shared": over the account's signed-in connection; "own": signed in for it.
            "signaling": "own" if self._owns_connection else "shared",
            "camera_listed_by": self._listed_by,
            "video_mode": self._video_mode if self._media is not None else None,
            "modes_tried": list(self._tried),
            "mode_preferred": self.preferred_mode,
            "mode_results": list(self._results),
            "camera_messages": self.camera_messages,
            "modes_skipped": sorted(self.skip_modes),
            "camera_lists_rtp": self._row.get("RTP") == "1",
            "camera_lists_rtp11": self._row.get("RTP11") == "1",
            "camera_has_key": bool(self._key),
            "video_channel_offered": self._video_channel is not None,
            "speaker_codecs_listed": self.speaker_codecs if self._row else None,
            "wakeup": self.wakeup,
            # The integration's choice of picture, the quality settings sent, what the
            # video's headers say the camera sends,
            # and, for a camera whose quality is stepped, the frames that arrive.
            "picture": self.picture,
            "video_settings": [dict(sent) for sent in self._settings_sent],
            "camera_fps": _small_int(getattr(self._media, "camera_fps", None)),
            "camera_picture": picture_size(
                self.details, _small_int(getattr(self._media, "size_index", None))
            ),
            "quality": self._stepper.quality if self._stepper is not None else None,
            "received_fps": self._stepper.received_fps if self._stepper is not None else None,
            # Whether the camera's sound was asked for: its audio connection.
            "sound": self.listen,
            "audio_mode": link.mode if link is not None else None,
            "audio_frames": link.frames if link is not None else 0,
            "audio_codecs": sorted(CODEC_NAMES.get(code, str(code)) for code in self._audio_heard),
            "audio_error": self.audio_error,
        }

    @property
    def audio_pending(self) -> bool:
        """The camera's audio was asked for and has neither arrived nor failed."""
        return self.listen and self.audio_error is None and not self._audio_heard

    async def _command(self, command: str, *, correlation: str | None = None) -> None:
        await self._send_native(self._device_alias, command, correlation=correlation)

    async def _send_native(
        self, device_alias: str, text: str, *, correlation: str | None = None
    ) -> None:
        # A view has no socket of its own: everything it sends, a siren or preset
        # command too, goes over the account's connection.
        if self._connection is None or not self._connection.connected:
            raise CannotConnect("The camera connection is not open")
        await self._connection.command(text, device_alias=device_alias, correlation=correlation)

    def _video(self, record: bytes) -> None:
        self._video_seen.set()
        if self._stepper is not None:
            self._stepper.frame()
        if self.on_video is not None and not self._closing:
            self.on_video(record)

    def _audio(self, codec: int, data: bytes, sequence: int | None) -> None:
        if len(self._audio_heard) < 8:
            self._audio_heard.add(codec)
        if self.on_audio is not None and not self._closing:
            self.on_audio(codec, data, sequence)

    def _fail(self, failure: MyQError) -> None:
        super()._fail(failure)
        for offer in (self._offer, self._audio_offer):
            if offer is not None and not offer.done():
                offer.set_exception(failure)

    @staticmethod
    def _accepted(
        offer: asyncio.Future[tuple[str, int] | None] | None,
        mode: int,
        frame: Frame,
        text: bytes,
    ) -> None:
        if offer is None or offer.done() or not _answers(text, mode):
            return
        if mode not in RTP_MODES:
            offer.set_result(None)  # The channel comes from the login, not the answer.
            return
        try:
            offer.set_result(_relay(frame.options, text))
        except ProtocolError as error:
            offer.set_exception(error)

    def _message(self, frame: Frame, text: bytes) -> None:
        """One message on the connection; another camera's are passed over.

        An acceptance only meets the request this view has outstanding, which is the
        only one on the connection. A refusal naming the account alone, which every
        camera of the account shares, is this view's only while it has a request out,
        or while the connection is its own.
        """
        self._note(text)
        if text.startswith(b"accept-video-receive|"):
            self._accepted(self._offer, self._video_mode, frame, text)
        elif text.startswith(b"accept-audio-receive|"):
            # accept-audio-receive|<camera>|<session id>|<mode>|: the mode is the fourth.
            parts = text.split(b"|", 2)
            rest = parts[2] if len(parts) > 2 else b""
            self._accepted(self._audio_offer, self._audio_mode, frame, b"|" + rest)
        elif text.startswith((b"deny-video-receive|", b"deny-audio-receive|")):
            audio = text.startswith(b"deny-audio-receive|")
            parts = text.split(b"|", 3)
            target = parts[1].decode("utf-8", "replace")
            reason = parts[2].decode("utf-8", "replace") if len(parts) > 2 else ""
            pending = self._audio_offer if audio else self._offer
            waiting = pending is not None and not pending.done()
            if target != self._device_alias and not (
                target == self._video_alias and (waiting or self._owns_connection)
            ):
                return
            error = denial(reason)
            if audio:
                if waiting:
                    assert pending is not None
                    pending.set_exception(
                        error
                        if isinstance(error, CameraWakeFailed)
                        else AccessDenied("The camera declined its audio connection")
                    )
                return
            self._fail(error)
        elif text.startswith(_STATUS):
            parts = text.split(b"|", 2)
            if len(parts) == 3:
                self._status_changed(parts[1].decode("utf-8", "replace"))

    def _check_open(self) -> None:
        assert self._closed is not None
        if self._closed.done():
            raise self._failure or CannotConnect("Tend signaling ended while opening video")

    async def _request_video(self, mode: int) -> tuple[str, int] | None:
        """Ask the camera to send video in one mode.

        An RTP mode's acceptance names the relay to register with; mode 0 uses the
        login's video channel instead, and its acceptance carries nothing needed.
        """
        self._check_open()
        assert self._connection is not None
        async with self._connection.request_lock:
            self._check_open()
            offer = self._offer = asyncio.get_running_loop().create_future()
            try:
                self._requested = True
                self._video_mode = mode
                self._tried.append(mode)
                await self._command(
                    self._require_video(self._video_alias), correlation=self._correlation
                )
                # A camera that may be asleep gets longer to answer.
                limit = WAKEUP_ANSWER_TIMEOUT if self.camera_asleep else OFFER_TIMEOUT
                async with asyncio.timeout(limit):
                    return await offer
            finally:
                self._offer = None
                if offer.done() and not offer.cancelled():
                    offer.exception()  # Retrieved here when the wait was interrupted.

    async def _stop_media(self) -> None:
        """Give up one attempt, telling the camera to stop first."""
        media, self._media = self._media, None
        try:
            async with asyncio.timeout(1):
                await self._command(
                    f"stop-video-receive|{self._video_alias}|{self._video_mode}|",
                    correlation=self._correlation,
                )
        except (OSError, TimeoutError, MyQError):
            pass
        finally:
            if media is not None:
                await media.close()

    async def _open_media(self, mode: int, relay: tuple[str, int] | None) -> None:
        if mode == CHANNEL_MODE:
            assert self._video_channel is not None
            # The app asks the camera to start as soon as it accepts, then joins.
            async with asyncio.timeout(HANDSHAKE_TIMEOUT):
                await self._command(
                    f"start-video-receive|{self._video_alias}|{mode}|",
                    correlation=self._correlation,
                )
            channel = self._media = TendChannel(self._video, self._fail)
            sender, recipient = self.channel_identity
            await channel.start(
                self._video_channel, sender, recipient, {self._device_alias, self._video_alias}
            )
            return
        assert relay is not None
        rtp = self._media = TendRtp(self._video, self._fail)
        await rtp.start(relay, self._video_alias, self._camera_ip, self._key)

    async def connect(self, device_alias: str, access_token: str) -> None:
        """Select the camera on the connection, signing in first without a shared one."""
        if self._closed is not None:
            raise ProtocolError("A Tend viewer session cannot be reused")
        if not isinstance(access_token, str) or not 1 <= len(access_token) <= 16384:
            raise ProtocolError("Missing or invalid MyQ camera access token")
        self._device_alias = _alias(device_alias)
        self._closed = asyncio.get_running_loop().create_future()
        if self._connection is None:
            self._connection = TendConnection()
            await self._connection.open(access_token)
        elif not self._connection.connected:
            # It closed after it was handed over: worth trying again at once.
            raise SignalingFailed("The camera connection closed before video started")
        connection = self._connection
        identity, self._row = _camera_row(connection.inventory, self._device_alias, self._openers)
        self._listed_by = "alias" if identity == self._device_alias else "opener"
        self._device_alias, self._video_alias, self._camera_ip, self._key = _registration(
            identity, self._row
        )
        self._user_alias = connection.user_alias or self._video_alias
        # The connection reads and keeps itself alive, and hands this view its messages.
        connection.attach(self)

    async def _start_video(self) -> None:
        modes = _modes(
            self._row,
            self._key,
            self._video_channel is not None,
            self.skip_modes,
            self.preferred_mode,
        )
        failure: MyQError | None = None
        no_video: MyQError | None = None
        missed = False
        for index, mode in enumerate(modes):
            if index and modes[index - 1] == mode:
                if not missed:
                    continue  # A repeat only follows a missed rendezvous.
                await asyncio.sleep(RETRY_DELAY)
            try:
                relay = await self._request_video(mode)
            except TimeoutError:
                await self._stop_media()
                failure, missed = (
                    CannotConnect("The camera did not answer the video request"),
                    False,
                )
                self._results.append(str(failure))
                continue
            self._video_seen.clear()
            try:
                await self._open_media(mode, relay)
            except (CannotConnect, TimeoutError) as error:
                if isinstance(error, CameraWakeFailed):
                    raise
                await self._stop_media()
                failure = (
                    error
                    if isinstance(error, CannotConnect)
                    else CannotConnect("Tend video channel timed out")
                )
                self._results.append(str(failure))
                missed = True
                continue
            if mode != CHANNEL_MODE:  # Mode 0 was started as the camera accepted.
                async with asyncio.timeout(HANDSHAKE_TIMEOUT):
                    await self._command(
                        f"start-video-receive|{self._video_alias}|{mode}|",
                        correlation=self._correlation,
                    )
            # Open is not enough: a relay can take the connection while the camera
            # sends nothing over it. As in the app, the next mode is tried instead.
            seconds = await self._first_video(mode)
            if seconds is not None:
                await self._stop_media()
                failure, missed = CannotConnect(f"No video came within {seconds:g} seconds"), False
                no_video = failure
                self._results.append(str(failure))
                continue
            self._results.append("connected")
            break
        else:
            if no_video is not None:
                # The camera was reached but sent nothing: a fresh request often works,
                # however the ways tried after it failed.
                raise NoVideo(str(no_video))
            raise failure or CannotConnect("Tend legacy video had no video mode to try")
        if self._closed is not None and self._closed.done():
            await self.wait_closed()
            raise CannotConnect("Tend signaling ended while opening video")
        # The picture for this session, as the app asks once video comes; SAVE=0 leaves
        # the camera's own settings intact.
        start = start_settings(self.details, self._video_mode, self.picture)
        if start.command is not None:
            await self._send_settings(start.command)
        self._stepper = QualityStepper.for_camera(self.details, start, self._video_mode)

    async def _send_settings(self, values: str) -> None:
        async with asyncio.timeout(HANDSHAKE_TIMEOUT):
            await self._command(
                f"modify-device|{self._video_alias}|{values}|", correlation=self._correlation
            )
        sent = {"at": datetime.now(UTC).isoformat(timespec="seconds"), "settings": values}
        self._settings_sent = [sent, *self._settings_sent][:RECENT_SETTINGS]

    async def _step_quality(self, stepper: QualityStepper) -> None:
        """Every COUNT_SECONDS, the camera's quality step if one is due."""
        try:
            while self.connected:
                await asyncio.sleep(COUNT_SECONDS)
                values = stepper.tick(_small_int(getattr(self._media, "camera_fps", None)))
                if values is not None and self.connected:
                    await self._send_settings(values)
        except (OSError, TimeoutError, MyQError):
            pass  # The view goes on at the quality it has.

    async def _first_video(self, mode: int) -> float | None:
        """Wait for the mode's first video; the seconds waited if none came."""
        seconds = CHANNEL_FIRST_VIDEO_SECONDS if mode == CHANNEL_MODE else FIRST_VIDEO_SECONDS
        if self.camera_asleep:
            seconds += WAKE_ALLOWANCE_SECONDS
        assert self._closed is not None
        seen = asyncio.ensure_future(self._video_seen.wait())
        try:
            await asyncio.wait(
                {seen, self._closed}, timeout=seconds, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            seen.cancel()
            await asyncio.gather(seen, return_exceptions=True)
        if self._video_seen.is_set():
            return None
        self._check_open()  # Signaling or the media ended meanwhile: that is the failure.
        return seconds

    async def start(self, device_alias: str, access_token: str) -> dict[str, Any]:
        stage = "signing in"
        try:
            await self.connect(device_alias, access_token)
            stage = "starting video"
            if self.listen:
                # As the app does, the audio connection opens alongside the video, which
                # neither waits for it nor ends without it.
                self._audio_task = asyncio.create_task(self._listen_audio())
            await self._start_video()
            if self._stepper is not None:
                self._quality_task = asyncio.create_task(self._step_quality(self._stepper))
            return {}
        except asyncio.CancelledError:
            await self.close()
            raise
        except (OSError, TimeoutError, UnicodeError, asyncio.IncompleteReadError) as error:
            # Where it failed and the kind of error, without addresses; for a sign-in of
            # its own, the step it stopped at.
            step = self._connection.sign_in_step if self._connection is not None else None
            await self.close()
            if stage == "signing in" and step is not None:
                stage = f"signing in: {step}"
            raise SignalingFailed(
                f"Tend legacy video failed while {stage} ({type(error).__name__})"
            ) from None
        except MyQError:
            await self.close()
            raise

    # Audio is a media connection of its own on the same signaling (AudioConnectionManager).

    async def _listen_audio(self) -> None:
        """Open the camera's audio connection for a live view."""
        link = AudioLink(self, self._audio)
        try:
            async with self._audio_lock:
                await link.open()
        except asyncio.CancelledError:
            await link.close()
            raise
        except (MyQError, OSError, TimeoutError) as error:
            self.audio_error = str(error) or "The camera's audio connection failed"
            await link.close()
            return
        self._audio_link = link

    async def talk_link(self) -> tuple["AudioLink", bool]:
        """The audio connection to talk over, and whether the caller must close it.

        A live view's connection is shared, as the app talks over its own; without one,
        a connection is opened for the talk.
        """
        if (task := self._audio_task) is not None and not task.done():
            await asyncio.wait({task})
        link = self._audio_link
        if link is not None and link.is_open:
            return link, False
        link = AudioLink(self)
        async with self._audio_lock:
            await link.open()
        return link, True

    @property
    def audio_channel(self) -> tuple[str, int] | None:
        return self._connection.audio_channel if self._connection is not None else None

    @property
    def media_sources(self) -> set[str]:
        """The aliases a TLS channel's messages may name as their source."""
        return {self._device_alias, self._video_alias}

    @property
    def camera_address(self) -> str:
        return self._camera_ip

    @property
    def account_alias(self) -> str:
        return self._video_alias

    @property
    def channel_identity(self) -> tuple[bytes, int]:
        """The login's sender and recipient, which join a TLS media channel."""
        assert self._connection is not None
        return self._connection.sender, self._connection.login_recipient

    async def request_audio(self, session_id: str, mode: int) -> tuple[str, int] | None:
        """require-audio-send; an RTP mode's acceptance names the relay."""
        self._check_open()
        assert self._connection is not None
        async with self._connection.audio_request_lock:
            self._check_open()
            offer = self._audio_offer = asyncio.get_running_loop().create_future()
            try:
                self._audio_mode = mode
                await self._command(
                    f"require-audio-send|{self._video_alias}|{session_id}|{mode}|",
                    correlation=self._correlation,
                )
                async with asyncio.timeout(OFFER_TIMEOUT):
                    return await offer
            finally:
                self._audio_offer = None
                if offer.done() and not offer.cancelled():
                    offer.exception()

    async def audio_command(self, verb: str, session_id: str, mode: int) -> None:
        """start-audio-receive or stop-audio-receive for one talkback session."""
        if verb not in ("start", "stop"):
            raise ProtocolError("Unsupported talkback command")
        async with asyncio.timeout(HANDSHAKE_TIMEOUT):
            await self._command(
                f"{verb}-audio-receive|{self._video_alias}|{session_id}|{mode}|",
                correlation=self._correlation,
            )

    async def close(self) -> None:
        """Finish media and TLS teardown even if the requesting viewer is cancelled."""
        if self._legacy_cleanup is None:
            self._legacy_cleanup = asyncio.create_task(self._shutdown())
        await asyncio.shield(self._legacy_cleanup)

    async def _shutdown(self) -> None:
        try:
            for task in (self._quality_task, self._audio_task):
                if task is not None:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            self._quality_task = self._audio_task = None
            link, self._audio_link = self._audio_link, None
            try:
                if link is not None:
                    await link.close()
            finally:
                if self._media is not None:
                    await self._media.close()
        finally:
            await self._leave()

    async def _leave(self) -> None:
        """Tell the camera to stop, then leave the connection, or close one of its own."""
        self._closing = True
        self.on_status = None
        connection = self._connection
        try:
            if connection is not None and connection.connected and self._requested:
                async with asyncio.timeout(2):
                    await connection.command(
                        f"stop-video-receive|{self._video_alias or self._user_alias}|"
                        f"{self._video_mode}|",
                        device_alias=self._device_alias,
                        correlation=self._correlation,
                    )
        except (OSError, TimeoutError, MyQError):
            pass
        finally:
            if connection is not None:
                connection.detach(self)
                if self._owns_connection:
                    await connection.close()
            if self._closed is not None and not self._closed.done():
                self._closed.set_result(None)


class AudioLink:
    """The camera's audio connection on a signaling session (AudioConnectionManager).

    The camera's microphone arrives on it (``on_audio``), and talkback is sent over it.
    Modes are tried in video's order: UDP to the camera (9, or 8 without a key), then
    the TLS audio channel (0) when the login names one.
    """

    def __init__(self, session: LegacyTendSession, on_audio: AudioCallback | None = None) -> None:
        self._session = session
        self._on_audio = on_audio
        self.session_id = f"{session.account_alias}:{int(time.time() * 1000)}"
        self.mode: int | None = None
        self.frames = 0  # Audio frames the camera sent.
        self.codec: int | None = None  # The codec of the first of them.
        self._heard = asyncio.Event()
        self._rtp: TendRtp | None = None
        self._channel: TendChannel | None = None
        self._stopped = False

    @property
    def is_open(self) -> bool:
        media = self._rtp or self._channel
        return media is not None and not media.ended

    def _modes(self) -> list[int]:
        modes = [9 if self._session._key else 8]
        if self._session.audio_channel is not None:
            modes.append(CHANNEL_MODE)
        return modes

    def _frame(self, codec: int, data: bytes, sequence: int | None) -> None:
        self.frames += 1
        if self.codec is None:
            self.codec = codec
            self._heard.set()
        if self._on_audio is not None:
            self._on_audio(codec, data, sequence)

    async def heard(self, seconds: float) -> int | None:
        """The codec the camera sends in, waiting up to ``seconds`` for its first frame."""
        try:
            async with asyncio.timeout(seconds):
                await self._heard.wait()
        except TimeoutError:
            pass
        return self.codec

    async def open(self) -> None:
        """Ask the camera for its audio connection, trying each mode in turn."""
        session = self._session
        failure: MyQError | None = None
        for mode in self._modes():
            try:
                relay = await session.request_audio(self.session_id, mode)
            except TimeoutError:
                failure = CannotConnect("The camera did not answer the audio request")
                await self._stop_request(mode)
                continue
            self.mode = mode
            try:
                if mode == CHANNEL_MODE:
                    # As for video, the camera is asked to start before the channel joins.
                    await session.audio_command("start", self.session_id, mode)
                    sender, recipient = session.channel_identity
                    channel = self._channel = TendChannel(lambda record: None, on_audio=self._frame)
                    assert session.audio_channel is not None
                    await channel.start(
                        session.audio_channel,
                        sender,
                        recipient,
                        session.media_sources,
                        join=JOIN_AUDIO,
                    )
                else:
                    if relay is None:
                        raise ProtocolError("Tend did not provide an audio relay")
                    rtp = self._rtp = TendRtp(
                        lambda record: None, kind=b"A", watch_silence=False, on_audio=self._frame
                    )
                    await rtp.start(
                        relay, session.account_alias, session.camera_address, session._key
                    )
                    await session.audio_command("start", self.session_id, mode)
                return
            except (CannotConnect, TimeoutError) as error:
                failure = (
                    error
                    if isinstance(error, CannotConnect)
                    else CannotConnect("The camera's audio connection timed out")
                )
                await self.close()
                self.mode, self._stopped = None, False
                continue
        raise failure or CannotConnect("The camera's audio connection could not be opened")

    async def send(self, message: bytes) -> None:
        """One talkback message to the camera."""
        if self._rtp is not None:
            self._rtp.send(message)
        elif self._channel is not None:
            await self._channel.write(message)
        else:
            raise CannotConnect("The camera's audio connection is not open")

    async def _stop_request(self, mode: int) -> None:
        try:
            await self._session.audio_command("stop", self.session_id, mode)
        except (OSError, TimeoutError, MyQError):
            pass

    async def close(self) -> None:
        """stop-audio-receive and close the connection; safe to call more than once."""
        rtp, self._rtp = self._rtp, None
        channel, self._channel = self._channel, None
        try:
            if self.mode is not None and not self._stopped:
                self._stopped = True
                await self._stop_request(self.mode)
        finally:
            if rtp is not None:
                await rtp.close()
            if channel is not None:
                await channel.close()
