"""Serve a TC camera's video and sound to Home Assistant as a local stream source.

Home Assistant's own players read an MPEG transport stream from this address and
repackage it for browsers (WebRTC or HLS): the camera's H.264 as it was sent, and its
microphone as Opus (the camera's own, or its G.711 re-encoded). Video is never decoded
or re-encoded, so the picture is the camera's own; timestamps are arrival times, as a
player would give bare H.264.

A reader learns which streams there are from the tables it reads first, and go2rtc
never reads them again. So while the camera's audio connection is still opening, the
tables already list the audio, and the audio carries silence until the camera's sound
begins; a reader never waits for it.

The server listens on loopback only, under an unguessable path, and carries media
only: the MyQ token and Tend session material never leave the camera session. One
camera session is shared by every reader and ends shortly after the last one leaves.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from aiohttp import web

from .errors import CannotConnect, MyQError, SignalingFailed
from .live_audio import CODEC_NAMES, LiveAudio
from .mpegts import CLOCK, TsMuxer

_LOGGER = logging.getLogger(__name__)

# The camera stops this long after its last reader leaves, so a player that reconnects
# straight away (a page reload, a second card) reuses the open session.
IDLE_SECONDS = 15
# Login, a possible wake-up, and each video mode in turn: two UDP rendezvous attempts,
# Tend's UDP relay and its TLS video channel, each awaiting the camera's acceptance.
START_TIMEOUT = 150
# After a failed start or a session that ended on its own, readers are refused for this
# long instead of each one opening another camera login: Home Assistant's players retry
# on their own, about once a second.
RETRY_SECONDS = 15
WRITE_TIMEOUT = 30
# A session that has given its readers no keyframe after this long is ended and says
# why. Shorter than the 30 seconds Home Assistant's stream worker waits for data.
KEYFRAME_SECONDS = 25
# A session that has sent no video at all after this long is replaced at once while
# its readers wait on, once in a row (_replace): a camera's first session sometimes
# gets none, and the next one does.
FIRST_VIDEO_SECONDS = 8
NO_VIDEO = "The camera sent no video"
# A session whose camera stops sending after streaming at least this long is replaced
# at once while its readers wait on, each restarting at the new session's first
# keyframe: some cameras end a live stream after several minutes and take the next
# request straight away. A session that stops sooner ends as any other.
RENEW_AFTER_SECONDS = 60
CAMERA_STOPPED = "Tend camera stopped sending video"
# A gap at least this long between two records of one session is kept for diagnostics:
# players saw the picture stand still while the session stayed open.
PAUSE_SECONDS = 2.0
RECENT_PAUSES = 16  # Pauses kept for diagnostics, the latest first.
# Chunks one reader may fall behind before it restarts at a keyframe: about 15 seconds
# of pictures (20 a second) and sound (50 a second).
MAX_PENDING = 1024
MAX_PENDING_BYTES = 16 * 1024 * 1024  # The same limit by size: records vary widely.
MAX_END_REASONS = 16  # Distinct ways a session ended, counted for diagnostics.
RECENT_SESSIONS = 8  # Ended sessions kept for diagnostics, the latest first.
_START = b"\x00\x00\x00\x01"
_NEXT = b"\x00\x00\x01"


class VideoSession(Protocol):
    """What the source needs from a camera session.

    Its owner hands it the source's video and audio callbacks before it starts. A
    session that asks for the camera's audio says so with ``audio_pending`` until the
    audio arrives or fails.
    """

    async def wait_closed(self) -> None: ...

    async def close(self) -> None: ...


def nal_units(record: bytes) -> list[bytes]:
    """The NAL units of an Annex-B record, without start codes or trailing zero bytes."""
    units = []
    start = record.find(b"\x00\x00\x01")
    while start != -1:
        start += 3
        end = record.find(b"\x00\x00\x01", start)
        unit = (record[start:] if end == -1 else record[start:end]).rstrip(b"\x00")
        if unit:
            units.append(unit)
        start = end
    return units


def _first_ue(data: bytes) -> int:
    """The Exp-Golomb value that opens ``data``: a parameter set's own identifier."""
    bits = int.from_bytes(data[:4].ljust(4, b"\x00"), "big")
    zeros = 32 - bits.bit_length()
    return (bits >> (31 - 2 * zeros)) - 1 if zeros < 16 else 0


def _media_counts(media: Any) -> dict[str, Any]:
    """A session's route and packet counts; None for those its media does not keep."""
    return {
        "media_path": getattr(media, "path", None),
        # Video datagrams that came once the camera confirmed the way, before joining.
        "camera_datagrams": getattr(media, "datagrams", None),
        "camera_packets": getattr(media, "packets", None),
        # Packets the camera numbered that never arrived (UDP only).
        "lost_packets": getattr(media, "lost", None),
        # Packets that arrived whole but could not be read; of those, the ones shorter
        # and longer than their envelope says.
        "unreadable_packets": getattr(media, "unreadable", None),
        "incomplete_packets": getattr(media, "incomplete", None),
        "overfull_packets": getattr(media, "overfull", None),
        # Packets the camera was asked to send again, and those completed that way; and
        # packets given up with datagrams still missing.
        "resend_requests": getattr(media, "resend_requests", None),
        "recovered_packets": getattr(media, "recovered", None),
        "abandoned_packets": getattr(media, "abandoned", None),
        # Datagrams repeated or too late, and those whose header did not fit.
        "late_datagrams": getattr(media, "late", None),
        "invalid_datagrams": getattr(media, "invalid", None),
        # Video datagrams set aside as another of the camera's addresses sent them.
        "other_address_datagrams": getattr(media, "other_address", None),
        # The camera's setup packets from another address, left unanswered once the
        # way was confirmed; and datagrams from addresses never announced for it.
        "other_address_setup": getattr(media, "other_address_setup", None),
        "unknown_address_datagrams": getattr(media, "unknown_address", None),
        # Reports the camera sent, and seconds since its latest: whether the camera was
        # still there once its video stopped.
        "camera_reports": getattr(media, "reports", None),
        "camera_report_age": getattr(media, "report_age", None),
    }


def _observed(task: asyncio.Future[Any]) -> None:
    """Mark a background task's outcome as seen; its waiters report it themselves."""
    if not task.cancelled():
        task.exception()


class _Reader:
    """One local consumer; its stream always begins at a keyframe."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue[bytes] = asyncio.Queue()
        self.size = 0
        self.started = False
        self.begun = False  # Its stream has begun, at least once.
        self.ended = False

    def put(self, data: bytes, keyframe: bool) -> bool:
        """Queue one chunk; True when it is the first of this reader's stream."""
        if self.ended:
            return False
        if self.queue.qsize() >= MAX_PENDING or self.size + len(data) > MAX_PENDING_BYTES:
            # A reader this far behind restarts at a keyframe: skipping records would
            # hand its decoder a broken picture instead.
            while not self.queue.empty():
                self.queue.get_nowait()
            self.size = 0
            self.started = False
        if keyframe:
            self.started = True
        if self.started:
            self.queue.put_nowait(data)
            self.size += len(data)
        first = self.started and not self.begun
        self.begun = self.begun or self.started
        return first

    async def get(self) -> bytes:
        data = await self.queue.get()
        # Not below zero: the queue may have been emptied while this one was handed over.
        self.size = max(0, self.size - len(data))
        return data

    def end(self) -> None:
        if not self.ended:
            self.ended = True
            self.queue.put_nowait(b"")


AudioCallback = Callable[[int, bytes, int | None], None]


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class TendSource:
    """A loopback MPEG-TS address backed by one shared camera session."""

    def __init__(
        self,
        open_session: Callable[[Callable[[bytes], None], AudioCallback], Awaitable[Any]],
        session_closed: Callable[[Any], Awaitable[None]],
        on_stopped: Callable[[str], None] | None = None,
    ) -> None:
        self._open_session = open_session
        self._session_closed = session_closed
        # Told why a session that had started ended without being asked to.
        self._on_stopped = on_stopped
        self._runner: web.AppRunner | None = None
        self._url: str | None = None
        self._server_lock = asyncio.Lock()
        self._session_lock = asyncio.Lock()
        self._session: VideoSession | None = None
        self._start: asyncio.Future[None] | None = None
        self._watch: asyncio.Task | None = None
        self._readers: set[_Reader] = set()
        # Parameter sets by their own identifier: a camera may use more than one.
        self._sps: dict[int, bytes] = {}
        self._pps: dict[int, bytes] = {}
        # The stream's clock runs from here, across camera sessions (_clock).
        self._origin = time.monotonic()
        # The session's transport stream: one writer, the audio it carries.
        self._mux = TsMuxer()
        self._audio = LiveAudio()
        self._opened = 0.0  # When the session opened.
        self._video_pts: int | None = None
        self._picture_sliced = False  # The open picture already holds a slice.
        self._idle: asyncio.TimerHandle | None = None
        self._idle_task: asyncio.Task | None = None
        self._shutdown: asyncio.Task | None = None
        self._closed = False
        self._retry_at = 0.0
        # Set by the session's first record; whether the open session replaced one.
        self._video_came = asyncio.Event()
        self._replaced = False
        # Diagnostics: counts and the integration's own error text only.
        self.sessions = 0
        self.sessions_renewed = 0  # Replaced while their readers waited, the camera stopped.
        # Seconds from the last video before each renewal to the first after, the latest
        # first: how long players saw the picture stand still.
        self.renewal_gaps: list[float] = []
        self._last_video_at = 0.0
        self._renewing_from: float | None = None
        # Gaps of PAUSE_SECONDS or more within a session: how many, and the latest ones.
        self.video_pauses = 0
        self.recent_video_pauses: list[dict[str, Any]] = []
        self.records = 0
        self.unframed = 0
        self.keyframes = 0
        self.unplayable_keyframes = 0
        self.audio_packets = 0
        self.audio_codec: str | None = None
        self.audio_started_after: float | None = None
        self.readers_started = 0
        self.readers_with_audio = 0
        self.last_error: str | None = None
        # How the latest session reached the camera (modes tried, flags), set by its owner.
        self.last_transport: dict[str, Any] | None = None
        # The session its owner is opening, for diagnostics: how far its start has got.
        self.opening: Any = None
        # How sessions ended, by reason, and what the latest ones to end had received:
        # a session's own counts go with its media.
        self.session_ends: dict[str, int] = {}
        self.recent_sessions: list[dict[str, Any]] = []
        # Records, keyframes, unplayable keyframes and pauses as the session opened.
        self._counts_at_open = (0, 0, 0, 0)
        # Starts that failed, by reason, and the latest few: the next session that
        # starts clears last_error.
        self.start_failures: dict[str, int] = {}
        self.recent_start_failures: list[dict[str, Any]] = []
        self._attempt_at = 0.0  # When the latest attempt to open a session began.
        # The latest start: when it was asked for, seconds until the session opened,
        # and seconds until its first video. A player sees nothing before that video:
        # go2rtc answers a WebRTC offer only once it has read the stream's tracks.
        self._asked = 0.0
        self._begun: float | None = None  # When the start under way began.
        # When Home Assistant first asked for the stream's address, and when a player
        # first connected to it: what came before the integration was asked for video.
        self.address_given_at: str | None = None
        self.first_reader_at: str | None = None
        self.start_seconds: float | None = None
        self.first_video_after: float | None = None

    @property
    def session(self) -> Any:
        return self._session

    @property
    def readers(self) -> int:
        return len(self._readers)

    def status(self) -> dict[str, Any]:
        """Counts and this integration's own error text; no addresses or identifiers."""
        media = getattr(self._session, "media", None)
        # A session still opening shows the modes tried so far and what the camera said.
        transport = getattr(self._session or self.opening, "transport", None)
        begun = self._begun if self._start is not None else None
        return {
            "address_served": self._url is not None,
            "address_given_at": self.address_given_at,
            "first_reader_at": self.first_reader_at,
            "session_open": self._session is not None,
            "starting": self._start is not None,
            # Seconds the start under way has run: it fails after START_TIMEOUT.
            "starting_for": None if begun is None else round(time.monotonic() - begun, 1),
            "readers": len(self._readers),
            "sessions_started": self.sessions,
            "sessions_renewed": self.sessions_renewed,
            "renewal_gaps": list(self.renewal_gaps),
            "video_pauses": self.video_pauses,
            "recent_video_pauses": [dict(pause) for pause in self.recent_video_pauses],
            # "idle", "stopped", or why the session ended by itself.
            "session_ends": dict(self.session_ends),
            "recent_sessions": [dict(ended) for ended in self.recent_sessions],
            "start_failures": dict(self.start_failures),
            "recent_start_failures": [dict(failure) for failure in self.recent_start_failures],
            "start_seconds": self.start_seconds,
            "first_video_after": self.first_video_after,
            "records": self.records,
            # Records that were not H.264 with start codes, so could not be served.
            "unframed_records": self.unframed,
            "keyframes": self.keyframes,
            # Keyframes that came before the session's parameter sets: none could play.
            "unplayable_keyframes": self.unplayable_keyframes,
            # Readers whose stream began, and those whose first tables listed audio.
            "readers_started": self.readers_started,
            "readers_with_audio": self.readers_with_audio,
            # Opus packets of the camera's sound served, the codec it arrived in, and
            # seconds from the latest session opening to its first sound.
            "audio_packets": self.audio_packets,
            "audio_codec": self.audio_codec,
            "audio_dropped": self._audio.dropped,
            # Packets left out because the audio was already 250 ms ahead of their
            # arrival, as the sound held back during a pause is when it all arrives.
            "audio_skipped": self._audio.skipped,
            "audio_started_after": self.audio_started_after,
            **_media_counts(media),
            "transport": transport if isinstance(transport, dict) else self.last_transport,
            "last_error": self.last_error,
        }

    async def url(self) -> str:
        """The stream address, starting the loopback server on first use."""
        async with self._server_lock:
            if self._closed:
                raise CannotConnect("The camera stream is closed")
            if self._url is None:
                path = "/" + secrets.token_urlsafe(24) + ".ts"
                app = web.Application()
                # GET only: a HEAD request must not open the camera.
                app.router.add_get(path, self._serve, allow_head=False)
                # A reader that disconnects cancels its handler; shutdown does not wait.
                runner = web.AppRunner(
                    app, access_log=None, handler_cancellation=True, shutdown_timeout=0.1
                )
                await runner.setup()
                try:
                    await web.TCPSite(runner, "127.0.0.1", 0).start()
                    # The port the system assigned; the site itself only knows "0".
                    port = runner.addresses[0][1]
                except BaseException:
                    await runner.cleanup()
                    raise
                self._runner, self._url = runner, f"http://127.0.0.1:{port}{path}"
                self.address_given_at = _now()
            return self._url

    async def _serve(self, request: web.Request) -> web.StreamResponse:
        try:
            reader = await self._subscribe()
        except MyQError as error:
            raise web.HTTPServiceUnavailable(text=str(error)) from None
        response = web.StreamResponse(
            headers={"Content-Type": "video/mp2t", "Cache-Control": "no-store"}
        )
        try:
            await response.prepare(request)
            while data := await reader.get():
                async with asyncio.timeout(WRITE_TIMEOUT):
                    await response.write(data)
        except ConnectionError:
            pass  # The reader went away.
        except TimeoutError:
            # The reader stopped reading: drop the connection instead of waiting on it.
            if request.transport is not None:
                request.transport.abort()
        finally:
            self._unsubscribe(reader)
        return response

    async def _subscribe(self) -> _Reader:
        """Join the camera session, starting one when there is none.

        The start belongs to the source, not to the reader that asked for it: a player
        that gives up waiting (Home Assistant's stream worker does after 30 seconds)
        leaves the start running, and its retry joins the same one.
        """
        if self.first_reader_at is None:
            self.first_reader_at = _now()
        while self._session is None:
            if self._closed:
                raise CannotConnect("The camera stream is closed")
            start = self._start
            if start is None:
                if time.monotonic() < self._retry_at:
                    raise CannotConnect(self.last_error or "The camera stream is unavailable")
                start = self._start = asyncio.ensure_future(self._begin())
                start.add_done_callback(_observed)
            try:
                await asyncio.shield(start)
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if task is not None and task.cancelling():
                    raise  # This reader went away.
                raise CannotConnect("The camera stream was stopped") from None
        if self._idle is not None:
            self._idle.cancel()
            self._idle = None
        reader = _Reader()
        self._readers.add(reader)
        return reader

    async def _begin(self) -> None:
        """Open the camera session and take ownership of it, or record why not."""
        asked = self._begun = time.monotonic()
        try:
            async with self._session_lock:
                # A new session's stream: its continuity counters and audio, the audio
                # going on from where the last session's ended.
                self._mux, self.audio_started_after = TsMuxer(), None
                self._audio = LiveAudio(self._audio.end)
                self._video_came.clear()
                self._asked, self.start_seconds, self.first_video_after = asked, None, None
                self._video_pts, self._picture_sliced = None, False
                try:
                    async with asyncio.timeout(START_TIMEOUT):
                        # Awaited directly: a cancellation lands inside the opener,
                        # which then cleans up after itself; no result can be lost.
                        session = await self._open()
                except TimeoutError:
                    message = "The camera did not start sending video in time"
                    self._start_failed(message)
                    raise CannotConnect(message) from None
                except MyQError as error:
                    self._start_failed(str(error))
                    raise
                except Exception:
                    # A defect, not a camera answer: it still must not be retried by
                    # every player once a second.
                    _LOGGER.exception("Unexpected error while starting camera video")
                    message = "The camera stream could not start"
                    self._start_failed(message)
                    raise CannotConnect(message) from None
                self.sessions += 1
                self.last_error = None
                self._session = session
                self._opened = time.monotonic()
                self.start_seconds = round(self._opened - asked, 1)
                self._counts_at_open = (
                    self.records,
                    self.keyframes,
                    self.unplayable_keyframes,
                    self.video_pauses,
                )
                self._watch = asyncio.create_task(self._watch_session(session))
                if not self._readers:
                    # Whoever asked has left; keep it for their retry, briefly.
                    self._arm_idle()
        finally:
            if self._start is asyncio.current_task():
                self._start = self._begun = None

    def _failed(self, message: str) -> None:
        self.last_error = message
        self._retry_at = time.monotonic() + RETRY_SECONDS

    async def _open(self) -> VideoSession:
        """Open the camera session, once more at once if the camera service dropped it.

        A start that lost its connection to Tend's camera service, or timed out on it,
        usually works when tried again straight away, so players are not turned away
        for the first one.
        """
        self._attempt_at = time.monotonic()
        try:
            return await self._open_session(self._record, self._audio_frame)
        except SignalingFailed as error:
            self._note_start_failure(str(error), retried=True)
        self._attempt_at = time.monotonic()
        return await self._open_session(self._record, self._audio_frame)

    def _note_start_failure(self, message: str, *, retried: bool = False) -> None:
        if message in self.start_failures or len(self.start_failures) < MAX_END_REASONS:
            self.start_failures[message] = self.start_failures.get(message, 0) + 1
        failure = {
            "failed_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "seconds": round(max(0.0, time.monotonic() - self._attempt_at), 1),
            "reason": message,
            # Tried again at once, rather than turning the players away.
            "retried": retried,
        }
        self.recent_start_failures = [failure, *self.recent_start_failures][:RECENT_SESSIONS]

    def _start_failed(self, message: str) -> None:
        self._note_start_failure(message)
        self._failed(message)

    def _unsubscribe(self, reader: _Reader) -> None:
        reader.ended = True
        self._readers.discard(reader)
        if not self._readers and self._session is not None and not self._closed:
            self._arm_idle()

    def _arm_idle(self) -> None:
        if self._idle is not None:
            self._idle.cancel()
        self._idle = asyncio.get_running_loop().call_later(IDLE_SECONDS, self._idle_elapsed)

    def _idle_elapsed(self) -> None:
        self._idle = None
        self._idle_task = asyncio.create_task(self._close_if_idle())

    async def _close_if_idle(self) -> None:
        async with self._session_lock:
            if not self._readers:
                await self._close_session("idle")

    def _clock(self) -> int:
        """The stream's 90 kHz clock, from one second, so no time is ever negative.

        It runs on from one camera session to the next. go2rtc passes these times on
        as they are, and its viewers stay connected while it reconnects here, so a new
        session continues their timeline instead of starting it again. The muxer wraps
        the clock at 33 bits, as transport stream times do.
        """
        return int((time.monotonic() - self._origin) * CLOCK) + CLOCK

    def _audio_pending(self) -> bool:
        """The session asked for the camera's audio, which has neither begun nor failed."""
        return bool(getattr(self._session, "audio_pending", False))

    def _audio_frame(self, codec: int, data: bytes, sequence: int | None) -> None:
        """Hand one camera audio frame to every reader, as Opus."""
        placed = self._audio.packets(codec, data, sequence, self._clock())
        if not placed:
            return
        if self.audio_started_after is None:
            # From when the start was asked for, as first_video_after: the audio opens
            # alongside the video, so its first frames can come before the session has.
            self.audio_started_after = round(max(0.0, time.monotonic() - self._asked), 1)
        self.audio_codec = CODEC_NAMES.get(codec)
        self.audio_packets += len(placed)
        chunk = b"".join(self._mux.audio(pts, packet) for pts, packet in placed)
        for reader in self._readers:
            reader.put(chunk, False)

    def _record(self, record: bytes) -> None:
        """Hand one camera record to every reader as a transport stream access unit.

        As FFmpeg writes H.264: each keyframe is led by the current SPS and PPS, a
        picture's first slice and the parameter sets get 4-byte start codes, and any
        further slice of the same picture gets a 3-byte one. Parameter sets the camera
        sends on their own are held and sent with the keyframe they describe.

        A picture is one PES. A new one begins with each picture's first slice, or with
        what leads it (an SEI, an access unit delimiter), once the open one holds a
        slice; further slices join the open one. Each keyframe begins a PES of its own
        behind the stream's tables, so a reader can begin there.

        The tables list the audio once the camera's sound is carried, or while it is
        still on its way; until it arrives, each record brings the silence since the
        last one.
        """
        now = time.monotonic()
        if not self._video_came.is_set():
            self._video_came.set()
            self.first_video_after = round(now - self._asked, 1)
            if self._renewing_from is not None:
                gap = round(max(0.0, now - self._renewing_from), 1)
                self.renewal_gaps = [gap, *self.renewal_gaps][:RECENT_SESSIONS]
                self._renewing_from = None
        elif (gap := now - self._last_video_at) >= PAUSE_SECONDS:
            self._note_pause(gap)
        self._last_video_at = now
        units = nal_units(record)
        if not units:
            self.unframed += 1
            return
        self.records += 1
        body = []
        keyframe = sliced = False
        for unit in units:
            kind = unit[0] & 0x1F
            sliced = sliced or kind in (1, 5)
            if kind == 7:
                # After the NAL header: profile, constraint flags and level, then the id.
                if (identifier := _first_ue(unit[4:])) < 32:
                    self._sps[identifier] = unit
            elif kind == 8:
                if (identifier := _first_ue(unit[1:])) < 256:
                    self._pps[identifier] = unit
            elif kind in (1, 5) and not (len(unit) > 1 and unit[1] & 0x80):
                # A slice's header opens with first_mb_in_slice, coded as a single 1 bit
                # when it is zero. Anything else continues the picture already begun.
                body.append(_NEXT + unit)
            else:
                body.append(_START + unit)
                keyframe = keyframe or kind == 5
        if not body:
            return
        if keyframe:
            if not self._sps or not self._pps:
                self.unplayable_keyframes += 1
                return  # Not decodable by anyone yet.
            self.keyframes += 1
            body = [
                *(_START + self._sps[key] for key in sorted(self._sps)),
                *(_START + self._pps[key] for key in sorted(self._pps)),
                *body,
            ]
        data = b"".join(body)
        begins = body[0].startswith(_START) and self._picture_sliced
        if keyframe or begins or self._video_pts is None:
            # Arrival time, after the last picture's even when they arrive together.
            last = self._video_pts
            self._video_pts = self._clock() if last is None else max(self._clock(), last + 1)
            chunk = self._mux.video(self._video_pts, data, keyframe)
            self._picture_sliced = sliced
        else:
            chunk = self._mux.video_continued(data)  # More of the open picture.
            self._picture_sliced = self._picture_sliced or sliced
        pending = self._audio_pending()
        audio = bool(self._audio.frames) or pending
        if keyframe:
            chunk = self._mux.tables(audio, self._audio.channels) + chunk
        if pending:
            silence = self._audio.silence(self._clock())
            chunk += b"".join(self._mux.audio(pts, packet) for pts, packet in silence)
        for reader in self._readers:
            if reader.put(chunk, keyframe):
                self.readers_started += 1
                self.readers_with_audio += audio

    def _note_pause(self, seconds: float) -> None:
        """Keep a gap between two records of one session, from when it began."""
        self.video_pauses += 1
        began = datetime.now(UTC) - timedelta(seconds=seconds)
        pause = {
            # To match with a recording's own clock.
            "began_at": began.isoformat(timespec="seconds"),
            "seconds": round(seconds, 1),
        }
        self.recent_video_pauses = [pause, *self.recent_video_pauses][:RECENT_PAUSES]

    async def _watch_session(self, session: VideoSession) -> None:
        """End every reader when the camera session ends, or never becomes playable.

        A session that sends no video at all is first replaced, unless it is itself a
        replacement (_replace).
        """
        before = self.keyframes
        replaceable, self._replaced = not self._replaced, False
        loop = asyncio.get_running_loop()
        deadline = loop.time() + KEYFRAME_SECONDS
        ended = asyncio.ensure_future(session.wait_closed())
        message = None
        try:
            if replaceable:
                came = asyncio.ensure_future(self._video_came.wait())
                try:
                    await asyncio.wait(
                        {ended, came},
                        timeout=FIRST_VIDEO_SECONDS,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    came.cancel()
                if not ended.done() and self._readers and not self._video_came.is_set():
                    message = NO_VIDEO
            while message is None and not ended.done():
                if self.keyframes != before:
                    await asyncio.wait({ended})
                    break
                await asyncio.wait({ended}, timeout=max(0.0, deadline - loop.time()))
                deadline = loop.time() + KEYFRAME_SECONDS
                if not ended.done() and self._readers and self.keyframes == before:
                    # Packets may be arriving, yet nothing a player could start from:
                    # without this the readers would wait on an open, silent stream.
                    message = "The camera sent no playable keyframe"
            if message is None:
                try:
                    ended.result()
                    message = "The camera session ended"
                except MyQError as error:
                    message = str(error)
        finally:
            if not ended.done():
                ended.cancel()
        if message == NO_VIDEO:
            await self._replace(session, message)
        elif (
            message == CAMERA_STOPPED
            and self._readers
            and self._video_came.is_set()
            and time.monotonic() - self._opened >= RENEW_AFTER_SECONDS
        ):
            await self._replace(session, message)
        elif self._session is session and not self._closed:
            # Players reconnect at once; the pause keeps a session that keeps ending
            # (a camera going offline, a second login elsewhere) from re-logging in
            # every second.
            self._failed(message)
            if self._on_stopped is not None:
                self._on_stopped(message)
            async with self._session_lock:
                if self._session is session:
                    await self._close_session(message, watcher=True)

    async def _replace(self, session: VideoSession, reason: str) -> None:
        """Swap a session for a new one, while its readers wait on.

        Readers of a session that sent no video have been sent nothing yet, as a
        reader's stream begins at a keyframe, so the new session is simply where their
        stream comes from. Those of a session whose camera stopped each restart at the
        new session's first keyframe (RENEW_AFTER_SECONDS). The new start is in place
        before the old session closes: a player arriving meanwhile joins it.
        """
        async with self._session_lock:
            if self._session is not session or self._closed:
                return
            _LOGGER.debug("Camera session replaced: %s", reason)
            if reason != NO_VIDEO:
                self.sessions_renewed += 1
                self._renewing_from = self._last_video_at
                for reader in self._readers:
                    reader.started = False
            self._replaced = True
            start = self._start = asyncio.ensure_future(self._begin())
            start.add_done_callback(self._replacement_done)
            await self._close_session(reason, watcher=True, keep_readers=True)

    def _replacement_done(self, start: asyncio.Future[None]) -> None:
        """A replacement that could not start ends the readers left waiting for it."""
        if start.cancelled() or start.exception() is not None:
            self._replaced = False
            self._renewing_from = None
            for reader in self._readers:
                reader.end()

    def _session_ended(self, session: VideoSession, ended: str) -> None:
        """Keep an ending session's counts for diagnostics, and count how it ended."""
        records, keyframes, unplayable, pauses = self._counts_at_open
        summary = {
            "ended": ended,
            # The time it ended, to match with a recording's own clock.
            "ended_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "seconds": round(max(0.0, time.monotonic() - self._opened), 1),
            "records": self.records - records,
            "keyframes": self.keyframes - keyframes,
            "unplayable_keyframes": self.unplayable_keyframes - unplayable,
            "video_pauses": self.video_pauses - pauses,
            "start_seconds": self.start_seconds,
            "first_video_after": self.first_video_after,
            **_media_counts(getattr(session, "media", None)),
            # What MyQ's service said about the camera meanwhile: when, and the command.
            "camera_messages": getattr(session, "camera_messages", None),
        }
        self.recent_sessions = [summary, *self.recent_sessions][:RECENT_SESSIONS]
        if ended in self.session_ends or len(self.session_ends) < MAX_END_REASONS:
            self.session_ends[ended] = self.session_ends.get(ended, 0) + 1

    async def _close_session(
        self, ended: str, *, watcher: bool = False, keep_readers: bool = False
    ) -> None:
        session, self._session = self._session, None
        watch, self._watch = self._watch, None
        self._sps, self._pps = {}, {}
        if self._idle is not None:
            self._idle.cancel()
            self._idle = None
        # However a session ends, its readers end with it, unless they wait for the
        # one replacing it.
        if not keep_readers:
            for reader in self._readers:
                reader.end()
        if session is None:
            return
        self._session_ended(session, ended)
        if watch is not None and not watcher:
            watch.cancel()
            await asyncio.gather(watch, return_exceptions=True)
        try:
            await session.close()
        finally:
            await self._session_closed(session)

    async def stop(self, *, pause: float = 0) -> None:
        """End the camera session and its readers now; the address stays valid.

        ``pause`` refuses readers for that many seconds afterwards, so a player that
        reconnects at once does not reopen the camera while it is being turned off.
        """
        if pause:
            self._retry_at = max(self._retry_at, time.monotonic() + pause)
        # A start in flight holds the session lock for as long as the camera takes:
        # end it, and with it the wait of every reader queued behind it.
        if (start := self._start) is not None:
            start.cancel()
            await asyncio.gather(start, return_exceptions=True)
        async with self._session_lock:
            await self._close_session("stopped")

    async def close(self) -> None:
        """Stop for good; completes even when the caller is cancelled."""
        if self._shutdown is None:
            self._closed = True
            self._shutdown = asyncio.create_task(self._close())
        await asyncio.shield(self._shutdown)

    async def _close(self) -> None:
        try:
            await self.stop()
            if self._idle_task is not None:
                await asyncio.gather(self._idle_task, return_exceptions=True)
        finally:
            async with self._server_lock:
                runner, self._runner, self._url = self._runner, None, None
                if runner is not None:
                    await runner.cleanup()
