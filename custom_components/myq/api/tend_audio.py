"""Talk through a TC camera's speaker, and play the sounds stored on a camera.

Talkback goes over the camera's audio connection on its Tend signaling
(AudioConnectionManager, see tend_legacy.AudioLink): "SDNK" messages, START, DATA
every 20 ms and STOP, carried as the RTP payload (or written raw to the TLS
channel). Audio is Opus at 16 kHz or G.711 µ-law at 8 kHz, as the camera's codec list
allows. No alias, address, key or session identifier is logged.
"""

from __future__ import annotations

import asyncio
import io
import re
import struct
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterable
from fractions import Fraction
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import av

from .errors import CannotConnect, CommandRejected, MyQError
from .live_audio import CODEC_NAMES
from .models import Device, nested

if TYPE_CHECKING:
    from .client import Client
    from .tend_legacy import AudioLink, LegacyTendSession

VIDEO = "https://media.hubs.tend-us.tendplatform.com"
FRAME_MS = 20
MAX_SECONDS = 120  # The longest clip sent in one talk.
# A live talk's microphone audio arrives as 16-bit mono PCM at this rate.
MICROPHONE_RATE = 16000
LIVE_HOLD_FRAMES = 6  # 120 ms, as the app's AUDIO_CAPTURE_PRE_BUFFERING_TIME_IN_MS.
# A live talk's queue longer than this (200 ms) while sending keeps to its schedule is
# cut back to LIVE_HOLD_FRAMES: sound that arrived in a burst would otherwise keep the
# rest of the talk that much later.
LIVE_MAX_FRAMES = 10
# Sending up to this far behind its schedule catches up, as a short delay in Home
# Assistant holds up the sound's arrival as much as its sending, and the camera's
# own buffer covers the gap. Further behind (a stall), it goes on from now with the
# queue cut back the same way, rather than sending the backlog all at once.
LIVE_MAX_BEHIND_FRAMES = LIVE_HOLD_FRAMES
# The most a talk queues while its sending is held up: a second.
LIVE_LIMIT_FRAMES = 50
# How long a talk waits for the camera's own sound to learn its codec, when the camera
# lists none.
HEAR_SECONDS = 3.0
_START, _STOP, _DATA = 7, 8, 9
# Demuxers FFmpeg may use on downloaded audio. None of them opens other inputs, so a
# playlist (HLS, concat) can never make it fetch anything.
_FORMATS = "mp3,wav,ogg,flac,mov,aac,matroska,adts,au,aiff,amr"


def pick_codec(names: Iterable[str]) -> str | None:
    """AudioConnectionManager.talkbackCodec(): Opus when listed, else G.711 µ-law."""
    listed = {name.strip().lower() for name in names}
    if "opus" in listed:
        return "opus"
    if any(name.startswith("g711") for name in listed):
        return "g711"
    return None


def talkback_codec(details: dict) -> str | None:
    """The talkback codec the camera's details list (cap.spk.codecList), if any."""
    codecs = nested(details, "cap", "spk", "codecList")
    if not isinstance(codecs, list):
        return None
    return pick_codec(item for item in codecs if isinstance(item, str))


def can_talk(details: dict) -> bool:
    """cap.spk.talkback. Without a codec list in the details, the codec comes from the
    camera's row in the Tend login answer (SPKCDLIST), once connected."""
    return nested(details, "cap", "spk", "talkback") is True


def stored_tracks(details: dict) -> list[tuple[str, str]]:
    """(track id, description) of the sounds a camera can play (cap.spk.playbackTrackList)."""
    if nested(details, "cap", "spk", "playback") is not True:
        return []
    tracks = nested(details, "cap", "spk", "playbackTrackList")
    found = []
    for track in tracks if isinstance(tracks, list) else []:
        if not isinstance(track, dict):
            continue
        track_id, description = track.get("id"), track.get("descr")
        if isinstance(track_id, str) and 0 < len(track_id) <= 128 and track_id.isprintable():
            label = description if isinstance(description, str) and description.strip() else None
            found.append((track_id, (label or track_id)[:128]))
    return found


def speaker_summary(details: dict) -> dict[str, Any]:
    """The speaker capabilities that decide talkback and stored sounds; no identifiers."""

    def flag(name: str) -> bool | None:
        value = nested(details, "cap", "spk", name)
        return value if type(value) is bool else None

    codecs = nested(details, "cap", "spk", "codecList")
    listed = (
        sorted(
            {
                item.strip().lower()
                for item in codecs
                if isinstance(item, str) and re.fullmatch(r"\s*[A-Za-z0-9_.-]{1,24}\s*", item)
            }
        )[:8]
        if isinstance(codecs, list)
        else None
    )
    return {
        "talkback": flag("talkback"),
        "full_duplex": flag("fullDuplex"),
        "codecs": listed,
        "talkback_codec": talkback_codec(details),
        "playback": flag("playback"),
        "stored_sounds": len(stored_tracks(details)),
    }


async def play_track(client: Client, device: Device, track_id: str) -> None:
    """POST /cxs/api/devices/{id}/audio/player/do/play (Devices.playAudioTrack)."""
    if not device.is_camera or not device.camera_id:
        raise CommandRejected("This device is not a camera")
    await client.device_mutation(
        device,
        "POST",
        VIDEO,
        "/cxs/api/devices/" + quote(device.camera_id, safe="") + "/audio/player/do/play",
        headers={"AntiCSRF": "AntiCSRF"},
        json={"trackId": track_id},
    )


def _message(kind: int, dest: bytes, sid: bytes, tail: bytes) -> bytes:
    body = bytes([len(sid)]) + sid + tail
    return (
        b"SDNK"
        + bytes([1, kind, 1, 0, 0])
        + struct.pack("<H", len(dest))
        + dest
        + struct.pack("<I", len(body))
        + body
    )


def start_message(dest: bytes, sid: bytes, codec: str) -> bytes:
    """START: the codec (16 for Opus, 1 otherwise) and seven zero bytes."""
    return _message(_START, dest, sid, bytes([16 if codec == "opus" else 1]) + bytes(7))


def data_message(dest: bytes, sid: bytes, sequence: int, audio: bytes) -> bytes:
    """DATA: a sequence number from 0, the audio's length, the audio and four zero bytes."""
    return _message(
        _DATA, dest, sid, struct.pack("<II", sequence & 0xFFFFFFFF, len(audio)) + audio + bytes(4)
    )


def stop_message(dest: bytes, sid: bytes) -> bytes:
    return _message(_STOP, dest, sid, bytes(4))


def _codec_rate(codec: str) -> int:
    if codec not in ("opus", "g711"):
        raise CommandRejected("The camera does not accept a supported talkback codec")
    return 16000 if codec == "opus" else 8000


def _encoder(codec: str) -> av.AudioCodecContext:
    """The camera's encoder, for 20 ms frames of 16-bit mono PCM at the codec's rate.

    Opus: libopus at 16 kHz mono, VOIP, complexity 1, constant bit rate at libopus' own
    default (InitOpusAudio). G.711: µ-law at 8 kHz.
    """
    rate = _codec_rate(codec)
    samples = rate * FRAME_MS // 1000
    try:
        if codec == "opus":
            context = av.CodecContext.create("libopus", "w")
            context.options = {
                "application": "voip",
                "vbr": "off",
                "compression_level": "1",
                "frame_duration": str(FRAME_MS),
            }
            # libopus' own default for 16 kHz mono 20 ms frames: 60*Fs/frame + Fs*channels.
            context.bit_rate = 60 * rate // samples + rate
        else:
            context = av.CodecContext.create("pcm_mulaw", "w")
    except (av.FFmpegError, ValueError):
        raise CommandRejected("This Home Assistant cannot encode talkback audio") from None
    if not isinstance(context, av.AudioCodecContext):
        raise CommandRejected("This Home Assistant cannot encode talkback audio")
    context.sample_rate, context.layout, context.format = rate, "mono", "s16"
    return context


def encode_audio(data: bytes, codec: str, max_seconds: float = MAX_SECONDS) -> list[bytes]:
    """Decode an audio file and encode it in 20 ms frames for the camera (blocking)."""
    rate = _codec_rate(codec)
    samples = rate * FRAME_MS // 1000
    limit = int(max_seconds * rate) * 2
    pcm = bytearray()
    try:
        with av.open(
            io.BytesIO(data), mode="r", options={"format_whitelist": _FORMATS}
        ) as container:
            stream = next((s for s in container.streams if s.type == "audio"), None)
            if stream is None:
                raise CommandRejected("The media has no audio")
            resampler = av.AudioResampler(format="s16", layout="mono", rate=rate)
            for frame in container.decode(stream):
                for out in resampler.resample(frame):  # type: ignore[arg-type]
                    pcm += bytes(out.planes[0])[: out.samples * 2]
                if len(pcm) >= limit:
                    break
            else:
                for out in resampler.resample(None):
                    pcm += bytes(out.planes[0])[: out.samples * 2]
    except (av.FFmpegError, ValueError, UnicodeError):
        raise CommandRejected("The media could not be read as audio") from None
    del pcm[limit:]
    if not pcm:
        raise CommandRejected("The media has no audio")
    step = samples * 2
    if len(pcm) % step:
        pcm += bytes(step - len(pcm) % step)
    context = _encoder(codec)
    packets: list[bytes] = []
    for index, offset in enumerate(range(0, len(pcm), step)):
        frame = av.AudioFrame(format="s16", layout="mono", samples=samples)
        frame.planes[0].update(bytes(pcm[offset : offset + step]))
        frame.sample_rate, frame.pts = rate, index * samples
        packets.extend(bytes(packet) for packet in context.encode(frame))
    packets.extend(bytes(packet) for packet in context.encode(None))
    return [packet for packet in packets if packet]


class Talkback:
    """One talk over the camera's audio connection: START, the audio, then STOP.

    A live view's audio connection is shared; otherwise the talk opens one of its own
    and closes it afterwards.
    """

    def __init__(self, session: LegacyTendSession) -> None:
        self._session = session
        self._link: AudioLink | None = None
        self._owned = False
        self._sid = str(int(time.time() * 1000)).encode("ascii")
        self._dest = session._device_alias.encode("utf-8")

    async def open(self) -> None:
        """Take the session's audio connection, or open one for this talk."""
        self._link, self._owned = await self._session.talk_link()

    async def heard_codec(self, seconds: float = HEAR_SECONDS) -> str | None:
        """The codec the camera's own sound arrives in on the connection, if any.

        The app talks back in it when the camera lists no talkback codec
        (AudioConnectionManager.talkbackCodec, getCodec).
        """
        if self._link is None:
            return None
        return CODEC_NAMES.get(await self._link.heard(seconds) or -1)

    async def _send(self, message: bytes) -> None:
        if self._link is None:
            raise CannotConnect("Talkback is not open")
        await self._link.send(message)

    async def begin(self, codec: str) -> None:
        """START, naming the codec the audio comes in."""
        await self._send(start_message(self._dest, self._sid, codec))

    async def send_frame(self, sequence: int, frame: bytes) -> None:
        """One DATA message: a 20 ms frame, numbered from 0."""
        await self._send(data_message(self._dest, self._sid, sequence, frame))

    async def end(self) -> None:
        """STOP, given up on after 2 seconds or if the connection is gone."""
        try:
            async with asyncio.timeout(2):
                await self._send(stop_message(self._dest, self._sid))
        except (OSError, TimeoutError, MyQError):
            pass

    async def stream(
        self,
        frames: list[bytes],
        codec: str,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        """START, a DATA message every 20 ms in real time, then STOP (even if cancelled)."""
        loop = asyncio.get_running_loop()
        try:
            await self.begin(codec)
            await sleep(FRAME_MS / 1000)
            began = loop.time()
            for sequence, frame in enumerate(frames):
                await self.send_frame(sequence, frame)
                await sleep(max(0.0, began + (sequence + 1) * FRAME_MS / 1000 - loop.time()))
        finally:
            await self.end()

    async def close(self) -> None:
        """Close a connection opened for this talk; a shared one stays open."""
        link, self._link = self._link, None
        if link is not None and self._owned:
            await link.close()


class FrameEncoder:
    """Encode a microphone's audio for the camera as it arrives, in 20 ms frames.

    The audio comes as 16-bit mono PCM at 16 kHz (MICROPHONE_RATE), in pieces of any
    length; G.711 takes it at 8 kHz.
    """

    def __init__(self, codec: str) -> None:
        rate = _codec_rate(codec)
        self._context = _encoder(codec)
        self._resampler = (
            None
            if rate == MICROPHONE_RATE
            else av.AudioResampler(format="s16", layout="mono", rate=rate)
        )
        self._step = rate * FRAME_MS // 1000 * 2
        self._pending = bytearray()
        self._taken = 0  # Microphone samples taken in, as the resampler's clock.
        self._frames = 0

    def encode(self, pcm: bytes) -> list[bytes]:
        """The whole frames the audio so far completes; a partial frame waits for more."""
        samples = len(pcm) // 2
        if not samples:
            return []
        if self._resampler is None:
            self._pending += pcm[: samples * 2]
        else:
            frame = av.AudioFrame(format="s16", layout="mono", samples=samples)
            frame.planes[0].update(pcm[: samples * 2])
            frame.sample_rate, frame.pts = MICROPHONE_RATE, self._taken
            frame.time_base = Fraction(1, MICROPHONE_RATE)
            for out in self._resampler.resample(frame):
                self._pending += bytes(out.planes[0])[: out.samples * 2]
        self._taken += samples
        encoded: list[bytes] = []
        while len(self._pending) >= self._step:
            chunk = bytes(self._pending[: self._step])
            del self._pending[: self._step]
            frame = av.AudioFrame(format="s16", layout="mono", samples=self._step // 2)
            frame.planes[0].update(chunk)
            frame.sample_rate = self._context.sample_rate
            frame.pts = self._frames * (self._step // 2)
            self._frames += 1
            encoded.extend(bytes(packet) for packet in self._context.encode(frame))
        return [packet for packet in encoded if packet]


class LiveTalk:
    """A talk fed by a microphone while the person speaks, as the app's push-to-talk.

    Frames wait until LIVE_HOLD_FRAMES are queued, as the app holds 120 ms of sound
    before it sends, then go out one every 20 ms. After a gap in the sound (an
    underrun) the hold begins again. Sending a little behind catches up. The queue is
    kept short, so what the camera plays stays close to what is being said: beyond
    LIVE_MAX_FRAMES while sending keeps to its schedule (a burst), it is cut back to the
    hold, and sending more than LIVE_MAX_BEHIND_FRAMES behind (a stall) goes on from now
    with the queue cut back the same way. Either way the oldest frames are dropped: a
    skip, rather than a delay for the rest of the talk.
    """

    def __init__(
        self, talk: Talkback, codec: str, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._talk, self._codec = talk, codec
        self._clock = clock
        self._encoder = FrameEncoder(codec)
        # Each frame with when it was queued.
        self._frames: deque[tuple[bytes, float]] = deque()
        self._wake = asyncio.Event()
        self._finishing = False
        self.dropped = 0
        self.underruns = 0
        self.stalls = 0
        self.frames_sent = 0
        self.waited = 0.0  # Seconds the frames sent spent queued, in all.
        self.longest_wait = 0.0

    def feed(self, pcm: bytes) -> None:
        """Microphone audio: 16-bit mono PCM at 16 kHz."""
        if self._finishing:
            return
        queued = self._clock()
        self._frames.extend((frame, queued) for frame in self._encoder.encode(pcm))
        self._cut(LIVE_LIMIT_FRAMES)
        if len(self._frames) >= LIVE_HOLD_FRAMES:
            self._wake.set()

    def _cut(self, keep: int = LIVE_HOLD_FRAMES) -> None:
        """Drop the oldest frames down to ``keep``."""
        while len(self._frames) > keep:
            self._frames.popleft()
            self.dropped += 1

    def finish(self) -> None:
        """Send what is queued, then STOP."""
        self._finishing = True
        self._wake.set()

    async def run(self, sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep) -> None:
        """START, the frames as they come, then STOP once finished (even if cancelled)."""
        frame_seconds = FRAME_MS / 1000
        try:
            await self._talk.begin(self._codec)
            await sleep(frame_seconds)
            while True:
                await self._wake.wait()
                self._wake.clear()
                if self.frames_sent and self._frames:
                    self.underruns += 1  # The queue ran dry, and filled up again.
                began, sent = self._clock(), 0
                while self._frames:
                    behind = self._clock() - (began + sent * frame_seconds)
                    if behind > LIVE_MAX_BEHIND_FRAMES * frame_seconds:
                        self.stalls += 1
                        self._cut()
                        began, sent = self._clock(), 0
                    elif behind < frame_seconds and len(self._frames) > LIVE_MAX_FRAMES:
                        self._cut()  # A burst: sending keeps to its schedule.
                    frame, queued = self._frames.popleft()
                    wait = self._clock() - queued
                    self.waited += wait
                    self.longest_wait = max(self.longest_wait, wait)
                    await self._talk.send_frame(self.frames_sent, frame)
                    self.frames_sent, sent = self.frames_sent + 1, sent + 1
                    await sleep(max(0.0, began + sent * frame_seconds - self._clock()))
                if self._finishing:
                    return
        finally:
            await self._talk.end()
