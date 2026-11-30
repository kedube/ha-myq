"""Tend camera media over UDP: the mode-9 video stream, and the camera's audio connection.

The broker supplies the media identity, a relay and an optional encryption key; none
of those values are logged. What this receiver accepts follows clients known to work
with TC cameras, which are lenient: until the camera confirms a port, any setup
datagram from the relay or from a camera address the relay announced counts. A
confirmed port then keeps to the address that confirmed it (_takes). A media record is
passed on as the camera sent it. Records are the camera's encoded H.264; nothing is
decoded here.

Each camera packet comes as datagrams led by a little-endian packet number, datagram
count and index. They are filed by index, so their order of arrival does not matter,
and packets are passed on in order. As the app's receiver does
(seedonk_p2psession), the video connection asks the camera's control port to send
again what is missing from an earlier packet once a later one has begun ("SDNK_RTCP",
1, then the packets and their missing indexes), and answers each report from the
camera with a keepalive on the media port: a setup packet of kind 5.

The same rendezvous carries the app's audio connection, with kind "A" in place of "V"
(seedonk_p2psession_start): the camera's microphone arrives in "wa" envelopes, and
talkback is sent on it. Sent RTP packets are split into datagrams of at most 540
bytes, each led by a little-endian message id, fragment count and fragment index.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import secrets
import socket
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.padding import PKCS7

from .errors import CannotConnect, ProtocolError

CONNECT_TIMEOUT = 8.0
FRAME_TIMEOUT = 30.0
# A camera that has reported and then sends neither reports nor video for this long
# has ended its stream: the app's library ends the connection after two 3-second
# periods without a report.
REPORT_SILENCE = 6.0
# Media from another of the camera's addresses is taken up only once the address that
# confirmed the port has sent none for this long (_takes).
PEER_SILENCE = 2.0
MAX_PACKET = 2 * 1024 * 1024
MAX_FRAGMENTS = 4096
# Packets passed on in order: an incomplete one holds the later ones until it is
# complete or this many packets have begun after it, however long that takes. The
# app's video window is the camera's highest frame rate, 20 when it lists none; the
# integration asks the camera for 20 frames a second (modify-device FPS=20).
VIDEO_WINDOW = 20
AUDIO_WINDOW = 2
# Requests to send an incomplete video packet again, the second only once two later
# packets have begun since the first; audio is never asked for again, as in the app.
RESEND_TRIES = 2
RESEND_SPACING = 2
MAX_REQUEST = 1400  # Bytes in one resend request.
SOCKET_BUFFER = 1024 * 1024  # As the app asks for; the system may grant less.
_NUMBERS = 0xFFFFFFFF
_RESEND = b"SDNK_RTCP\x01"
SEND_CHUNK = 540  # seedonk_p2psession's default MTU for each sent datagram.
AUDIO_CLOCK = 8000  # The RTP clock of payload type 8, which the app's audio uses.
_MAGIC = b"SDNK"
_PEER = tuple[str, int]


def _setup_packet(kind: int, body: bytes) -> bytes:
    return struct.pack("!4sBBBB8sI", _MAGIC, 1, 0, 0, kind, bytes(8), len(body)) + body


def _candidates(data: bytes) -> list[_PEER]:
    """Camera addresses in the relay's 110-byte reply: four 22-byte entries."""
    if len(data) != 110:
        return []
    peers = []
    for offset in range(20, 108, 22):
        address = data[offset : offset + 4]
        number = int.from_bytes(data[offset + 20 : offset + 22], "big")
        if any(address) and number:
            peers.append((str(ipaddress.IPv4Address(address)), number))
    return peers


def _body(payload: bytes, key: bytes) -> bytes | None:
    """What follows an envelope's 10-byte header, decrypted when its flags say so.

    The flags byte's top three bits are 001 for AES-128-CBC: a 16-byte IV, then the
    ciphertext with PKCS#7 padding, under the camera's key.
    """
    body = payload[10:]
    if payload[6] >> 5 != 1:
        return body
    if len(key) != 16 or len(body) < 32:
        return None
    try:
        decoder = Cipher(algorithms.AES(key), modes.CBC(body[:16])).decryptor()
        padded = decoder.update(body[16:]) + decoder.finalize()
        unpad = PKCS7(128).unpadder()
        return unpad.update(padded) + unpad.finalize()
    except ValueError:
        return None


def audio_frame(payload: bytes, key: bytes) -> tuple[int, bytes] | None:
    """The codec and audio of one camera audio envelope (AudioConnectionManager).

    "wa", a little-endian u32 length of what follows the first 6 bytes, the flags byte
    (low five bits the codec, top three the encryption), three bytes, then a
    little-endian u32 length, four bytes, and the audio.
    """
    if len(payload) < 10 or payload[:2] != b"wa":
        return None
    size = int.from_bytes(payload[2:6], "little")
    if size < 4 or size + 6 != len(payload):
        return None
    body = _body(payload, key)
    if body is None or len(body) <= 8:
        return None
    length = int.from_bytes(body[:4], "little")
    if length <= 4 or len(body) not in (length + 4, length + 8):
        return None
    return payload[6] & 0x1F, body[8:]


def _video_records(payload: bytes, key: bytes) -> list[bytes]:
    """The records of one camera media envelope, decrypted when it is marked encrypted.

    A malformed tail ends the list; the records before it are still returned.
    """
    if len(payload) < 10 or payload[:2] != b"w1":
        return []
    if int.from_bytes(payload[2:6], "little") + 6 != len(payload):
        return []
    body = _body(payload, key)
    if body is None:
        return []
    records = []
    cursor = 0
    while cursor + 4 <= len(body):
        size = int.from_bytes(body[cursor : cursor + 4], "little")
        cursor += 4
        if not size or cursor + size > len(body):
            break
        records.append(body[cursor : cursor + size])
        cursor += size
    return records


@dataclass(slots=True)
class _Packet:
    """One camera packet being filed: its datagrams by index, and requests for it."""

    count: int  # 0 while nothing of it has come.
    parts: dict[int, bytes] = field(default_factory=dict)
    size: int = 0
    asks: int = 0
    asked_at: int = 0  # The newest packet number when it was last asked for.

    @property
    def complete(self) -> bool:
        return bool(self.count) and len(self.parts) == self.count


class _Port(asyncio.DatagramProtocol):
    def __init__(self, owner: TendRtp, index: int) -> None:
        self.owner = owner
        self.index = index
        self.transport: asyncio.DatagramTransport | None = None
        self.number = 0
        self.peer: _PEER | None = None
        self.ready = False
        self.heard_at = 0.0  # When the peer last sent media, or confirmed the port.

    def connection_made(self, transport) -> None:
        self.transport = transport
        self.number = transport.get_extra_info("sockname")[1]

    def datagram_received(self, data: bytes, addr: _PEER) -> None:
        self.owner._receive(self, data, addr)

    def error_received(self, exc: Exception) -> None:
        # A candidate can refuse an initial probe while another remains reachable.
        # Handshake and media deadlines bound these asynchronous socket errors.
        pass

    def send(self, packet: bytes, peer: _PEER) -> None:
        if self.transport is not None and not self.transport.is_closing():
            self.transport.sendto(packet, peer)


class TendRtp:
    """One video receiver: port 0 carries media, port 1 its control channel."""

    def __init__(
        self,
        on_record: Callable[[bytes], None],
        on_end: Callable[[CannotConnect], None] | None = None,
        *,
        kind: bytes = b"V",
        watch_silence: bool = True,
        on_audio: Callable[[int, bytes, int | None], None] | None = None,
    ) -> None:
        if kind not in (b"V", b"A"):
            raise ProtocolError("Invalid Tend media kind")
        self._on_record = on_record
        self._on_end = on_end
        # The camera's audio frames on an "A" connection: codec, audio, RTP sequence.
        self._on_audio = on_audio
        # "V" for video; "A" for the audio connection: the camera's microphone, and
        # the client's talkback.
        self._kind = kind
        self._watch_silence = watch_silence
        self._ports: list[_Port] = []
        self._relay: _PEER = ("", 0)
        self._camera_ip = ""
        self._source_ip = ""
        # The relay, and the camera addresses the relay announced.
        self._allowed: set[str] = set()
        # The rendezvous so far: the relay named the camera; the camera answered a check.
        self._relay_answered = False
        self._peer_answered = False
        self._identity = b""
        self._key = b""
        self._started = False
        self._ready = asyncio.Event()
        self._ended = asyncio.Event()
        self._maintenance: asyncio.Task | None = None
        # Packets being filed, by number; the next to pass on; one past the newest begun.
        self._packets: dict[int, _Packet] = {}
        self._next: int | None = None
        self._end = 0
        self._window = VIDEO_WINDOW if kind == b"V" else AUDIO_WINDOW
        self._resend_tries = RESEND_TRIES if kind == b"V" else 0
        self._last_video_at = 0.0
        self._ssrc = secrets.randbits(32)
        self._remote_ssrc: int | None = None
        self._first_sequence = 0
        self._highest_sequence = 0
        self._received = 0
        self._prior_expected = 0
        self._prior_received = 0
        self._transit: float | None = None
        self._jitter = 0.0
        self._sender_report = 0
        self._sender_report_at = 0.0
        # Counters for diagnostics: camera packets assembled, and those without video;
        # of those, the ones shorter and longer than their envelope says; and media
        # datagrams set aside because another address than the port's peer sent them.
        self.packets = 0
        self.unreadable = 0
        self.incomplete = 0
        self.overfull = 0
        # What the latest video envelope's header said: the camera's frame rate, and the
        # position of its picture size in the camera's listed sizes.
        self.camera_fps: int | None = None
        self.size_index: int | None = None
        self.other_address = 0
        # Media datagrams taken once the port was confirmed, before any are joined;
        # the camera's setup packets left unanswered as another address sent them; and
        # datagrams from an address neither the relay nor announced by it.
        self.datagrams = 0
        self.other_address_setup = 0
        self.unknown_address = 0
        # Datagrams whose header does not fit its packet; repeats and datagrams of
        # packets already passed on; packets given up with datagrams missing; resend
        # requests sent; and packets completed after being asked for.
        self.invalid = 0
        self.late = 0
        self.abandoned = 0
        self.resend_requests = 0
        self.recovered = 0
        # Reports (RTCP) from the camera, and when the latest came: whether the camera
        # was still there once its video stopped.
        self.reports = 0
        self._report_at = 0.0
        self._datagrams_at_video = 0  # Media datagrams taken as of the latest video.
        # Sending (talkback): RTP sequence, the first send's time, the datagram message id.
        self._send_sequence = secrets.randbits(16)
        self._send_started: float | None = None
        self._message_id = 0

    @property
    def ended(self) -> bool:
        return self._ended.is_set()

    @property
    def report_age(self) -> float | None:
        """Seconds since the camera's latest report; None before its first."""
        if not self.reports:
            return None
        return round(max(0.0, time.monotonic() - self._report_at), 1)

    @property
    def lost(self) -> int:
        """Camera packets missing from the RTP sequence, as the receiver reports count."""
        if self._remote_ssrc is None:
            return 0
        return max(0, self._highest_sequence - self._first_sequence + 1 - self._received)

    @property
    def path(self) -> str | None:
        """How media reaches this host: the camera's network, Tend's relay, or elsewhere."""
        peer = self._ports[0].peer if self._ports and self._ports[0].ready else None
        if peer is None:
            return None
        if peer[0] == self._relay[0]:
            return "relay"
        return "local" if ipaddress.ip_address(peer[0]).is_private else "remote"

    async def start(self, relay: _PEER, account_alias: str, local_ip: str, aes_key: bytes) -> None:
        """Register the paired UDP ports and complete the camera's connectivity checks.

        ``local_ip`` is the camera's address on its own network, when the broker gave one.
        """
        if self._started or self._ended.is_set():
            raise ProtocolError("A Tend media receiver cannot be reused")
        self._started = True
        try:
            identity = (self._kind.decode("ascii") + "_" + account_alias).encode("ascii")
        except (UnicodeError, TypeError):
            raise ProtocolError("Invalid Tend media identity") from None
        if not account_alias or b"\0" in identity:
            raise ProtocolError("Invalid Tend media identity")
        if len(aes_key) not in (0, 16) or not 1 <= relay[1] <= 65535:
            raise ProtocolError("Invalid Tend media registration")
        self._identity = identity[:32].ljust(32, b"\0")
        self._key = aes_key
        self._camera_ip = local_ip
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT):
                loop = asyncio.get_running_loop()
                addresses = await loop.getaddrinfo(
                    *relay, family=socket.AF_INET, type=socket.SOCK_DGRAM
                )
                self._relay = (str(addresses[0][4][0]), relay[1])
                self._allowed = {self._relay[0]} | ({local_ip} if local_ip else set())
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
                    route.connect(self._relay)
                    self._source_ip = route.getsockname()[0]
                await self._bind()
                await self._handshake()
            self._last_video_at = time.monotonic()
            self._maintenance = asyncio.create_task(self._maintain())
        except asyncio.CancelledError:
            await self.close()
            raise
        except TimeoutError:
            await self.close()
            raise CannotConnect(f"Tend video UDP connection timed out: {self.reached}") from None
        except OSError:
            await self.close()
            raise CannotConnect("Tend video UDP connection failed or timed out") from None
        except Exception:
            await self.close()
            raise

    @property
    def reached(self) -> str:
        """How far the rendezvous got, for diagnostics: who answered."""
        if self._ready.is_set():
            return "connected"
        if any(port.ready for port in self._ports):
            return "one port confirmed"
        if self._peer_answered:
            return "the camera answered but did not confirm"
        if self._relay_answered:
            return "the relay named the camera, which did not answer"
        return "the relay did not answer"

    async def _bind(self) -> None:
        """Bind consecutive ports; wildcard binding lets the kernel pick each source address."""
        for _ in range(32):
            sockets = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(2)]
            try:
                sockets[0].bind(("0.0.0.0", 0))
                port = sockets[0].getsockname()[1]
                if port == 65535:
                    continue
                sockets[1].bind(("0.0.0.0", port + 1))
                for sock in sockets:
                    for option in (socket.SO_RCVBUF, socket.SO_SNDBUF):
                        with contextlib.suppress(OSError):
                            sock.setsockopt(socket.SOL_SOCKET, option, SOCKET_BUFFER)
                loop = asyncio.get_running_loop()
                for index, sock in enumerate(sockets):
                    endpoint = _Port(self, index)

                    def protocol(endpoint: _Port = endpoint) -> _Port:
                        return endpoint

                    await loop.create_datagram_endpoint(protocol, sock=sock)
                    self._ports.append(endpoint)
                return
            except OSError:
                for endpoint in self._ports:
                    if endpoint.transport is not None:
                        endpoint.transport.close()
                self._ports.clear()
            finally:
                if len(self._ports) != 2:
                    for sock in sockets:
                        sock.close()
        raise OSError("Could not allocate camera UDP ports")

    async def _handshake(self) -> None:
        """Register with the relay until it names the camera, then probe the camera."""
        sequence = 0
        while not self._ready.is_set():
            if self._ended.is_set():
                raise CannotConnect("Tend video UDP receiver was closed")
            for port in self._ports:
                if port.peer is None:
                    registration = (
                        struct.pack(
                            "!BBBBc4s16sH",
                            1,
                            0,
                            0,
                            port.index,
                            self._kind,
                            socket.inet_aton(self._source_ip),
                            bytes(16),
                            port.number,
                        )
                        + self._identity * 2
                    )
                    port.send(_setup_packet(1, registration), self._relay)
                elif not port.ready:
                    port.send(
                        _setup_packet(3, bytes([1, sequence]) + self._identity * 2), port.peer
                    )
                    port.send(_setup_packet(4, b"\x01"), port.peer)
            sequence = min(2, sequence + 1)
            try:
                async with asyncio.timeout(0.1):
                    await self._ready.wait()
            except TimeoutError:
                pass

    def _receive(self, port: _Port, data: bytes, remote: _PEER) -> None:
        if self._ended.is_set():
            return
        if remote[0] not in self._allowed:
            self.unknown_address += 1
            return
        setup = data[:4] == _MAGIC and len(data) >= 20
        if port.ready and not self._takes(port, remote, data[7] if setup else None):
            return
        if setup:
            self._setup(port, data, remote)
        elif not port.ready:
            # Media and reports count only once the camera has confirmed this port:
            # nothing can be put into the stream before the handshake.
            return
        elif port.index:
            self._rtcp(data)
        else:
            self.datagrams += 1
            self._fragment(data)

    def _takes(self, port: _Port, remote: _PEER, setup: int | None) -> bool:
        """Whether a confirmed port takes this datagram: it keeps to the camera's address.

        ``setup`` is a setup packet's kind, None for media and reports. The camera may
        reach this host more than one way: from its own network, from its public
        address, through the relay. Media from two of them at once would be joined
        into each other's packets, so the media port takes the address that confirmed
        it, and only follows another once that one has gone quiet. Setup is answered
        only on the confirmed way, so the camera has no other one to use. Reports on
        the control port are read from any of them, as before.
        """
        if port.peer is None or remote[0] == port.peer[0]:
            if setup is None and not port.index:
                port.heard_at = time.monotonic()
            return True
        if setup is not None:
            if setup != 2:  # The relay repeats its answer, once per registration sent.
                self.other_address_setup += 1
            return False
        if port.index:
            return True
        now = time.monotonic()
        if now - port.heard_at < PEER_SILENCE:
            self.other_address += 1
            return False
        port.peer, port.heard_at = remote, now
        return True

    def _setup(self, port: _Port, data: bytes, remote: _PEER) -> None:
        kind = data[7]
        if kind == 2:
            # Once the camera has confirmed a port, a late or repeated relay reply must
            # not move it: receiver reports would then go where the camera is not.
            if remote[0] != self._relay[0] or port.ready:
                return
            peers = _candidates(data)
            self._relay_answered = self._relay_answered or bool(peers)
            self._allowed.update(address for address, _ in peers)
            private = [
                peer
                for peer in peers
                if ipaddress.ip_address(peer[0]).is_private and peer[0] != self._source_ip
            ]
            # The camera's own network address first, then any private one, then the
            # last announced (its public address).
            port.peer = (
                next((peer for peer in peers if peer[0] == self._camera_ip), None)
                or (private[0] if private else None)
                or (peers[-1] if peers else None)
            )
            if port.peer is not None:
                port.send(
                    _setup_packet(100, bytes([1, port.index]) + self._kind + self._identity * 2),
                    self._relay,
                )
        elif kind == 3:
            # The camera may answer from another announced address than the one probed.
            self._peer_answered = True
            port.peer = remote
            for sequence in range(3):
                port.send(_setup_packet(3, bytes([1, sequence]) + self._identity * 2), remote)
        elif kind == 4:
            self._peer_answered = True
            port.peer = remote
            port.send(_setup_packet(5, data[20:21] or b"\x01"), remote)
        elif kind == 5:
            port.peer = remote
            if not port.ready:
                port.heard_at = time.monotonic()
            port.ready = True
            if len(self._ports) == 2 and all(endpoint.ready for endpoint in self._ports):
                self._ready.set()

    def _fragment(self, data: bytes) -> None:
        """File one camera datagram by its packet number and index.

        Its header gives the packet number, the packet's datagram count and this
        datagram's index. Every datagram but a packet's last carries the same amount,
        so joining them in index order rebuilds the packet.
        """
        if len(data) <= 8:
            return
        number, count, index = struct.unpack_from("<IHH", data)
        if not count or index >= count or count > MAX_FRAGMENTS:
            self.invalid += 1
            return
        if self._next is None:
            self._next = self._end = number
        if (number - self._next) & _NUMBERS > _NUMBERS >> 1:
            self.late += 1  # Of a packet already passed on or given up.
            return
        packet = self._packets.get(number)
        if packet is not None and packet.count and packet.count != count:
            self.invalid += 1
            return
        if packet is not None and index in packet.parts:
            self.late += 1
            return
        if (packet.size if packet is not None else 0) + len(data) - 8 > MAX_PACKET:
            self.invalid += 1
            return
        if packet is None:
            packet = self._packets[number] = _Packet(count)
        packet.count = count  # Set too for a packet asked for whole before any of it came.
        packet.parts[index] = data[8:]
        packet.size += len(data) - 8
        # Only a datagram that fits its packet moves the newest packet on.
        if (number - self._end) & _NUMBERS <= _NUMBERS >> 1:
            self._end = (number + 1) & _NUMBERS
        self._pass_on()
        self._give_up()
        if self._resend_tries:
            self._ask_again()

    def _pass_on(self) -> None:
        """Pass on the complete packets at the head of the line, in order."""
        while self._next is not None and not self._ended.is_set():
            packet = self._packets.get(self._next)
            if packet is None or not packet.complete:
                return
            del self._packets[self._next]
            self._next = (self._next + 1) & _NUMBERS
            if packet.asks:
                self.recovered += 1
            self._complete_packet(b"".join(packet.parts[index] for index in range(packet.count)))

    def _give_up(self) -> None:
        """Move past what holds up the line once the later packets cannot wait on it.

        A packet waits while fewer than the window's packets have begun after it, as in
        the app: only the camera's later packets move the line on, never the time
        taken. A stretch of which nothing came is stepped over in one go, up to the
        oldest packet held.
        """
        while self._next is not None and self._next != self._end:
            behind = (self._end - 1 - self._next) & _NUMBERS
            packet = self._packets.get(self._next)
            if packet is None:
                if behind < self._window:
                    return
                step = min(
                    [(number - self._next) & _NUMBERS for number in self._packets]
                    + [behind - self._window + 1]
                )
                self._next = (self._next + step) & _NUMBERS
            elif behind < self._window:
                return
            else:
                del self._packets[self._next]
                if packet.parts or packet.asks:
                    self.abandoned += 1
                self._next = (self._next + 1) & _NUMBERS
            self._pass_on()

    def _ask_again(self) -> None:
        """Ask the camera for what is missing from packets older than the newest begun.

        One request lists each packet once: its number, then the indexes missing, or
        none for a packet of which nothing came. A packet is asked for at most
        RESEND_TRIES times, again only once RESEND_SPACING later packets have begun.
        """
        port = self._ports[1] if len(self._ports) == 2 else None
        if self._next is None or port is None or not port.ready or port.peer is None:
            return
        newest = (self._end - 1) & _NUMBERS
        entries: list[bytes] = []
        size = len(_RESEND) + 4
        number = self._next
        while number != newest and number != self._end:
            packet = self._packets.get(number)
            if packet is None:
                packet = self._packets[number] = _Packet(0)
            if (
                not packet.complete
                and packet.asks < self._resend_tries
                and (not packet.asks or (newest - packet.asked_at) & _NUMBERS >= RESEND_SPACING)
            ):
                missing = [index for index in range(packet.count) if index not in packet.parts]
                entry = struct.pack(f"<IH{len(missing)}H", number, len(missing), *missing)
                if size + len(entry) > MAX_REQUEST:
                    entry = struct.pack("<IH", number, 0)  # Too many to list: all of it.
                if size + len(entry) > MAX_REQUEST:
                    break
                entries.append(entry)
                size += len(entry)
                packet.asks += 1
                packet.asked_at = newest
            number = (number + 1) & _NUMBERS
        if entries:
            port.send(_RESEND + struct.pack("<I", len(entries)) + b"".join(entries), port.peer)
            self.resend_requests += 1

    def _keep_alive(self) -> None:
        """Answer a camera report on the media port, as the app does: a kind-5 packet."""
        port = self._ports[0] if self._ports else None
        if port is not None and port.ready and port.peer is not None:
            port.send(_setup_packet(5, b"\x00"), port.peer)

    def _complete_packet(self, packet: bytes) -> None:
        if len(packet) < 12 or packet[0] >> 6 != 2:
            return
        self.packets += 1
        if self._kind == b"A":
            found = audio_frame(packet[12:], self._key)
            self._observe(packet, found is not None)
            if found is None:
                self._unreadable(packet[12:])
            elif self._on_audio is not None:
                self._on_audio(*found, int.from_bytes(packet[2:4], "big"))
            return
        records = _video_records(packet[12:], self._key)
        self._observe(packet, bool(records))
        if not records:
            self._unreadable(packet[12:])
            return
        # The envelope's header, ahead of its records: codec, size index, frames a
        # second, flags (VideoConnectionManager.handleP2PData).
        self.size_index, self.camera_fps = packet[19], packet[20]
        self._last_video_at = time.monotonic()
        self._datagrams_at_video = self.datagrams
        for record in records:
            if self._ended.is_set():
                return
            self._on_record(record)

    def _unreadable(self, payload: bytes) -> None:
        """Count a packet that could not be read, and whether its length says why."""
        self.unreadable += 1
        if len(payload) >= 6 and payload[:2] in (b"w1", b"wa"):
            expected = int.from_bytes(payload[2:6], "little") + 6
            if len(payload) < expected:
                self.incomplete += 1  # Datagrams of it never arrived.
            elif len(payload) > expected:
                self.overfull += 1  # Datagrams of another packet, or repeats, joined in.

    def _observe(self, packet: bytes, readable: bool) -> None:
        sequence, timestamp, source = struct.unpack_from("!HII", packet, 2)
        if source != self._remote_ssrc:
            if not readable:
                # Pieces joined after a lost first datagram can pass for a header: only
                # a packet that reads whole starts the count for a new source.
                return
            self._remote_ssrc = source
            self._first_sequence = self._highest_sequence = sequence
            self._received = self._prior_expected = self._prior_received = 0
            self._transit = None
            self._jitter = 0.0
        else:
            distance = (sequence - (self._highest_sequence & 65535)) & 65535
            if 0 < distance < 32768:
                self._highest_sequence += distance
        self._received += 1
        transit = time.monotonic() * 90000 - timestamp
        if self._transit is not None:
            self._jitter += (abs(transit - self._transit) - self._jitter) / 16
        self._transit = transit

    def _rtcp(self, data: bytes) -> None:
        offset = 0
        reported = False
        while len(data) - offset >= 4:
            size = (int.from_bytes(data[offset + 2 : offset + 4], "big") + 1) * 4
            if data[offset] >> 6 != 2 or size > len(data) - offset:
                break
            reported = True
            if data[offset + 1] == 200 and size >= 20:
                # The middle 32 bits of the sender report's NTP time.
                self._sender_report = int.from_bytes(data[offset + 10 : offset + 14], "big")
                self._sender_report_at = time.monotonic()
            offset += size
        if reported:
            self.reports += 1
            self._report_at = time.monotonic()
            self._keep_alive()

    def _report(self) -> bytes | None:
        if self._remote_ssrc is None:
            return None
        expected = self._highest_sequence - self._first_sequence + 1
        interval = expected - self._prior_expected
        missing = interval - (self._received - self._prior_received)
        fraction = min(255, max(0, missing * 256 // interval)) if interval > 0 else 0
        lost = max(-(1 << 23), min((1 << 23) - 1, expected - self._received))
        self._prior_expected, self._prior_received = expected, self._received
        delay = (
            min(0xFFFFFFFF, int((time.monotonic() - self._sender_report_at) * 65536))
            if self._sender_report_at
            else 0
        )
        return (
            struct.pack("!BBHII", 0x81, 201, 7, self._ssrc, self._remote_ssrc)
            + bytes([fraction])
            + (lost & 0xFFFFFF).to_bytes(3, "big")
            + struct.pack(
                "!IIII",
                self._highest_sequence & 0xFFFFFFFF,
                min(int(self._jitter), 0xFFFFFFFF),
                self._sender_report,
                delay,
            )
        )

    async def _maintain(self) -> None:
        """Receiver reports keep the camera sending; silence ends the receiver."""
        while not self._ended.is_set():
            await asyncio.sleep(2)
            now = time.monotonic()
            quiet = now - self._last_video_at
            if self._watch_silence and quiet > FRAME_TIMEOUT:
                # More than a datagram a second since the last video: the camera kept
                # sending, but none of it could be read.
                if self.datagrams - self._datagrams_at_video > FRAME_TIMEOUT:
                    self._finish(CannotConnect("Tend camera video arrived but could not be read"))
                else:
                    self._finish(CannotConnect("Tend camera stopped sending video"))
                return
            if (
                self._watch_silence
                and self.reports
                and quiet > REPORT_SILENCE
                and now - self._report_at > REPORT_SILENCE
            ):
                self._finish(CannotConnect("Tend camera stopped sending video"))
                return
            report = self._report()
            if report is not None and len(self._ports) == 2:
                port = self._ports[1]
                if port.peer is not None:
                    port.send(report, port.peer)

    def send(self, payload: bytes, payload_type: int = 8) -> None:
        """Send one RTP packet to the camera over the media port, in datagram fragments.

        The timestamp counts the payload clock from the first packet sent; the marker
        bit is clear (oRTP's rtp_session_send_with_ts, as the app sends talkback).
        """
        port = self._ports[0] if self._ports else None
        if self._ended.is_set() or port is None or not port.ready or port.peer is None:
            raise CannotConnect("Tend media connection is not open")
        if not 0 <= payload_type <= 127 or len(payload) > MAX_PACKET:
            raise ProtocolError("Invalid Tend media packet")
        now = time.monotonic()
        if self._send_started is None:
            self._send_started = now
        timestamp = round((now - self._send_started) * AUDIO_CLOCK) & 0xFFFFFFFF
        packet = (
            struct.pack("!BBHII", 0x80, payload_type, self._send_sequence, timestamp, self._ssrc)
            + payload
        )
        self._send_sequence = (self._send_sequence + 1) & 0xFFFF
        count = -(-len(packet) // SEND_CHUNK)
        for index in range(count):
            chunk = packet[index * SEND_CHUNK : (index + 1) * SEND_CHUNK]
            port.send(struct.pack("<IHH", self._message_id, count, index) + chunk, port.peer)
        self._message_id = (self._message_id + 1) & 0xFFFFFFFF

    def _finish(self, error: CannotConnect | None = None) -> None:
        if self._ended.is_set():
            return
        self._ended.set()
        self._packets.clear()
        self._key = b""
        self._identity = b""
        for port in self._ports:
            if port.index and port.peer is not None:
                bye = struct.pack("!BBHI", 0x81, 203, 1, self._ssrc)
                port.send(bye, port.peer)
                port.send(bye, port.peer)
            if port.transport is not None:
                port.transport.close()
        if error is not None and self._on_end is not None:
            self._on_end(error)

    async def close(self) -> None:
        """Close both sockets, including during setup."""
        self._finish()
        if self._maintenance is not None:
            self._maintenance.cancel()
            await asyncio.gather(self._maintenance, return_exceptions=True)
            self._maintenance = None
