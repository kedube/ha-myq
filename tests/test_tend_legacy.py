"""Mode-9 negotiation over synthetic authenticated Tend signaling."""

import asyncio
import re
import socket
import struct
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.myq.api import tend, tend_legacy
from custom_components.myq.api.errors import (
    AccessDenied,
    CannotConnect,
    NoVideo,
    ProtocolError,
    SignalingFailed,
)
from custom_components.myq.api.tend import Frame, parse_properties, properties
from custom_components.myq.api.tend_legacy import (
    LegacyTendSession,
    _camera_registration,
    _relay,
    _texts,
)

INVENTORY = "owner:camera,AES=1234567890abcdef+LIP=192.168.1.20+GSN=OPENER-1"
REAL_FIRST_VIDEO = LegacyTendSession._first_video
# The front door's answer as the service sends it: both forms, and the block repeated.
FRONT_DOOR = (
    b"#Sun Nov 22 20:58:11 UTC 2026\n1=192.0.2.21\\:5104\n"
    b"redirectHost=b159.broker.tend-us.tendplatform.com\n"
) * 2


@pytest.fixture
async def legacy(monkeypatch):
    # Async, so the stream reader belongs to the test's own event loop.
    session = LegacyTendSession({"OPENER-1"})
    reader = asyncio.StreamReader()
    writer = MagicMock(drain=AsyncMock(), wait_closed=AsyncMock())
    receivers = []

    def receiver(on_record, on_end=None, **options):
        media = MagicMock(start=AsyncMock(), close=AsyncMock(), ended=False)
        media.on_record, media.on_end, media.options = on_record, on_end, options
        receivers.append(media)
        return media

    monkeypatch.setattr(tend_legacy, "TendRtp", receiver)
    monkeypatch.setattr(tend_legacy, "RETRY_DELAY", 0)

    async def video_came(self, mode):
        return None

    # The fakes send no video: each mode that opens counts as bringing it, except in
    # the tests that wait for it (REAL_FIRST_VIDEO).
    monkeypatch.setattr(LegacyTendSession, "_first_video", video_came)
    connections = []

    async def connect(connection, host, port):
        connections.append((host, port))
        connection._reader, connection._writer = reader, writer

    # The session signs in on a connection of its own.
    monkeypatch.setattr(tend_legacy.TendConnection, "_connect", connect)

    def feed(*frames):
        for frame in frames:
            reader.feed_data(frame if isinstance(frame, bytes) else frame.encode())

    def login(inventory=INVENTORY, **extra):
        feed(Frame(519, data=properties({"sid": "s1", "device-info-list": inventory, **extra})))

    async def sent():
        result = []
        for call in writer.write.call_args_list:
            wire = asyncio.StreamReader()
            wire.feed_data(call.args[0])
            result.append(await Frame.read(wire))
        return result

    class Harness:
        pass

    harness = Harness()
    harness.session, harness.receivers, harness.connections = session, receivers, connections
    harness.login, harness.feed, harness.sent, harness.writer = login, feed, sent, writer
    harness.reader = reader
    harness.receiver = lambda factory: monkeypatch.setattr(tend_legacy, "TendRtp", factory)
    return harness


def accept(alias="owner", metadata=b"url=rtp\\://relay.seedonk.com\\:5432\n", action=411):
    return Frame(action, options=metadata, data=f"accept-video-receive|{alias}|9|".encode())


async def commands(harness):
    return [frame for frame in await harness.sent() if frame.action == 411]


async def test_login_follows_the_front_door_and_presents_the_mode9_client(legacy):
    legacy.feed(Frame(519, options=b"clear=clear\n", data=FRONT_DOOR))
    legacy.login()
    legacy.feed(accept())
    try:
        await legacy.session.start("owner:camera", "synthetic-token")
        assert legacy.connections == [
            (tend.HOST, 5104),
            ("b159.broker.tend-us.tendplatform.com", 5104),
        ]
        logins = [frame for frame in await legacy.sent() if frame.action == 519]
        assert len(logins) == 2
        profile = parse_properties(logins[1].options)
        assert profile["CX_PASSWD"] == "myQ.accessToken:synthetic-token"
        assert profile["sdk_version"] == "2.1.0.56" and profile["partner-id"] == "myQ"
        assert parse_properties(logins[1].data) == {"CX_UNAME": "", "mode": "0"}
    finally:
        await legacy.session.close()


async def test_session_answer_is_found_behind_other_frames_and_is_never_a_redirect(legacy):
    legacy.feed(
        Frame(503, data=b"\xff\xfe binary push"),
        Frame(519, data=b"note=not yet\n"),
        # A numbered key beside a session is data, not another redirect.
        Frame(
            519,
            sender=b"R" * 16,
            recipient=77,
            data=properties({"sid": "s1", "1": "x:1", "device-info-list": INVENTORY}),
        ),
        accept(),
    )
    await legacy.session.start("owner:camera", "token")
    try:
        assert legacy.connections == [(tend.HOST, 5104)]
        frames = await commands(legacy)
        # The broker's routing block is echoed; the header's routing field stays zero.
        assert {frame.sender for frame in frames} == {b"R" * 16}
        assert {frame.recipient for frame in frames} == {0}
    finally:
        await legacy.session.close()


async def test_rejected_login_and_missing_session_fail_without_media(legacy):
    legacy.feed(Frame(1, options=struct.pack("<I", 502)))
    with pytest.raises(AccessDenied, match="login was rejected"):
        await legacy.session.start("owner:camera", "token")
    assert not legacy.receivers
    legacy.writer.close.assert_called()


async def test_video_request_start_and_stop_use_one_correlation(legacy):
    legacy.login()
    legacy.feed(accept("someone-else-entirely"))
    records = []
    legacy.session.on_video = records.append

    before_rendezvous = []

    def receiver(on_record, on_end):
        media = MagicMock(close=AsyncMock())
        media.on_record = on_record

        async def rendezvous(*args):
            before_rendezvous.extend(frame.data for frame in await commands(legacy))

        media.start = AsyncMock(side_effect=rendezvous)
        legacy.receivers.append(media)
        return media

    legacy.receiver(receiver)
    assert await legacy.session.start("owner:camera", "token") == {}
    # The camera is asked to start only once the UDP rendezvous is complete.
    assert before_rendezvous == [b"require-video-send|owner|9|"]
    media = legacy.receivers[0]
    media.start.assert_awaited_once_with(
        ("relay.seedonk.com", 5432), "owner", "192.168.1.20", b"1234567890abcdef"
    )
    media.on_record(b"record")
    assert records == [b"record"]
    connection = legacy.session._connection
    assert connection.views == 1 and legacy.session.transport["signaling"] == "own"
    await asyncio.gather(legacy.session.close(), legacy.session.close())
    # A connection of its own closes with the session.
    assert not connection.connected and connection.views == 0
    media.on_record(b"late")
    assert records == [b"record"]
    frames = await commands(legacy)
    assert [frame.data for frame in frames] == [
        b"require-video-send|owner|9|",
        b"start-video-receive|owner|9|",
        b"modify-device|owner|QTY=3+FPS=20+SIZE=0+SAVE=0|",
        b"stop-video-receive|owner|9|",
    ]
    routes = [parse_properties(frame.options) for frame in frames]
    assert {route["CX_DSTID"] for route in routes} == {"owner:camera"}
    # One trace ID for the view, as the app's: "LOG-" and 28 letters or digits.
    correlation = routes[0]["CorrelationID"]
    assert re.fullmatch(r"LOG-[A-Za-z0-9]{28}", correlation)
    assert {route["CorrelationID"] for route in routes} == {correlation}
    assert (await legacy.sent())[-1].action == 408
    media.close.assert_awaited_once()
    legacy.writer.close.assert_called_once()
    assert not legacy.session._tasks
    with pytest.raises(ProtocolError, match="cannot be reused"):
        await legacy.session.start("owner:camera", "token")


async def test_requested_wakeup_is_carried_by_the_video_request_only(legacy):
    # The app's seedonkRequireVideoSend formats "%@|%@|%@|%@" with "wakeup=1|" last.
    legacy.login()
    legacy.feed(accept())
    legacy.session.wakeup = 1
    await legacy.session.start("owner:camera", "token")
    await legacy.session.close()
    frames = await commands(legacy)
    assert [frame.data for frame in frames] == [
        b"require-video-send|owner|9|wakeup=1|",
        b"start-video-receive|owner|9|",
        b"modify-device|owner|QTY=3+FPS=20+SIZE=0+SAVE=0|",
        b"stop-video-receive|owner|9|",
    ]
    assert parse_properties(frames[0].options)["CX_DSTID"] == "owner:camera"


async def test_first_rendezvous_miss_is_retried_once_with_a_fresh_request(legacy):
    legacy.login()
    legacy.feed(accept())
    attempts = 0

    def receiver(on_record, on_end):
        nonlocal attempts
        attempts += 1
        media = MagicMock(close=AsyncMock())
        if attempts == 1:
            media.start = AsyncMock(side_effect=CannotConnect("UDP timed out"))
        else:
            media.start = AsyncMock()
        legacy.receivers.append(media)
        if attempts == 1:
            # The camera accepts the second request only once it is made.
            asyncio.get_running_loop().call_later(0.05, legacy.feed, accept())
        return media

    legacy.receiver(receiver)
    await legacy.session.start("owner:camera", "token")
    try:
        assert attempts == 2
        frames = await commands(legacy)
        assert [frame.data.split(b"|")[0] for frame in frames] == [
            b"require-video-send",
            b"stop-video-receive",
            b"require-video-send",
            b"start-video-receive",
            b"modify-device",
        ]
        # A fresh request, under the view's one trace ID.
        ids = {parse_properties(frame.options)["CorrelationID"] for frame in frames}
        assert len(ids) == 1
        legacy.receivers[0].close.assert_awaited()
    finally:
        await legacy.session.close()


async def test_two_rendezvous_misses_end_the_session(legacy):
    legacy.login()
    legacy.feed(accept())

    def receiver(on_record, on_end):
        media = MagicMock(
            start=AsyncMock(side_effect=CannotConnect("UDP timed out")), close=AsyncMock()
        )
        if not legacy.receivers:
            asyncio.get_running_loop().call_later(0.05, legacy.feed, accept())
        legacy.receivers.append(media)
        return media

    legacy.receiver(receiver)
    with pytest.raises(CannotConnect, match="UDP timed out"):
        async with asyncio.timeout(2):
            await legacy.session.start("owner:camera", "token")
    assert len(legacy.receivers) == 2
    assert not any(f.data.startswith(b"start-video") for f in await commands(legacy))
    legacy.writer.close.assert_called_once()


async def test_denial_binary_pushes_and_other_cameras_denials(legacy):
    legacy.login()
    legacy.feed(
        Frame(410, data=b"\xff\xfe\x00 not text"),
        Frame(999, data=b"\x80\x81 unknown action, not text either"),
        Frame(411, data=b"deny-video-receive|another-owner|9|"),
        Frame(411, data=b"deny-video-receive|owner|9|"),
    )
    with pytest.raises(AccessDenied, match="declined live video"):
        async with asyncio.timeout(2):
            await legacy.session.start("owner:camera", "token")
    assert not legacy.receivers
    assert [f.data.split(b"|")[0] for f in await commands(legacy)] == [
        b"require-video-send",
        b"stop-video-receive",
    ]


async def test_acceptance_inside_a_batched_push_names_its_relay(legacy):
    text = b"accept-video-receive|owner|9|rtp://203.0.113.9:6000|"
    other = b"status|someone|1|"
    batch = b"".join(
        bytes([kind]) + len(item).to_bytes(4, "little") + item
        for kind, item in ((1, b"\x00binary"), (0, other), (0, text))
    )
    legacy.login()
    legacy.feed(Frame(501, data=batch + b"\x00\xff\xff\xff\x7f"))
    await legacy.session.start("owner:camera", "token")
    try:
        assert legacy.receivers[0].start.await_args.args[0] == ("203.0.113.9", 6000)
    finally:
        await legacy.session.close()
    assert _texts(Frame(501, data=batch)) == [other, text]
    assert _texts(Frame(411)) == []


async def test_no_acceptance_times_out(legacy, monkeypatch):
    monkeypatch.setattr(tend_legacy, "OFFER_TIMEOUT", 0.05)
    legacy.login()
    with pytest.raises(CannotConnect, match="did not answer the video request"):
        await legacy.session.start("owner:camera", "token")
    assert not legacy.receivers
    legacy.writer.close.assert_called_once()
    # An unanswered request is not repeated: the camera did not miss a rendezvous.
    sent = [frame.data for frame in await commands(legacy)]
    assert sent.count(b"require-video-send|owner|9|") == 1
    assert legacy.session.transport["modes_tried"] == [9]


async def test_signaling_loss_kick_out_and_media_failure_end_the_session(legacy):
    legacy.login()
    legacy.feed(accept())
    seen = []
    legacy.session.on_status = lambda: seen.append("status")
    await legacy.session.start("owner:camera", "token")
    legacy.feed(
        Frame(411, data=b"status|other:camera|1|"),
        Frame(411, data=b"status|owner:camera|1|"),
        Frame(411, data=b"accept-video-receive|owner|9|"),  # Unrequested: ignored.
    )
    await asyncio.sleep(0.01)
    assert seen == ["status"]
    legacy.feed(Frame(411, data=b"kick-out|"))
    with pytest.raises(AccessDenied):
        async with asyncio.timeout(2):
            await legacy.session.wait_closed()
    await legacy.session.close()


async def test_keepalive_follows_an_interval_and_its_failure_ends_the_session(legacy, monkeypatch):
    monkeypatch.setattr(tend_legacy, "KEEPALIVE_INTERVAL", 0.02)
    legacy.login()
    legacy.feed(accept())
    await legacy.session.start("owner:camera", "token")
    assert not [frame for frame in await legacy.sent() if frame.action == 526]
    await asyncio.sleep(0.07)
    keepalives = [frame for frame in await legacy.sent() if frame.action == 526]
    assert len(keepalives) >= 2
    assert all(not frame.options and not frame.data for frame in keepalives)
    legacy.writer.drain.side_effect = ConnectionResetError
    with pytest.raises(CannotConnect, match="signaling disconnected"):
        async with asyncio.timeout(2):
            await legacy.session.wait_closed()
    legacy.writer.drain.side_effect = None
    await legacy.session.close()


async def test_media_failure_is_the_sessions_failure(legacy):
    legacy.login()
    legacy.feed(accept())
    await legacy.session.start("owner:camera", "token")
    legacy.receivers[0].on_end(CannotConnect("Tend camera stopped sending video"))
    with pytest.raises(CannotConnect, match="stopped sending video"):
        await legacy.session.wait_closed()
    await legacy.session.close()


async def test_closed_signaling_ends_the_session(legacy):
    legacy.login()
    legacy.feed(accept())
    await legacy.session.start("owner:camera", "token")
    legacy.reader.feed_eof()
    with pytest.raises(CannotConnect, match="signaling disconnected"):
        async with asyncio.timeout(2):
            await legacy.session.wait_closed()
    await legacy.session.close()


async def test_cancelled_start_releases_resources(legacy):
    legacy.login()
    legacy.feed(accept())
    entered = asyncio.Event()

    def receiver(on_record, on_end):
        async def start(*args):
            entered.set()
            await asyncio.Event().wait()

        media = MagicMock(start=AsyncMock(side_effect=start), close=AsyncMock())
        legacy.receivers.append(media)
        return media

    legacy.receiver(receiver)
    task = asyncio.create_task(legacy.session.start("owner:camera", "token"))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    legacy.receivers[0].close.assert_awaited()
    legacy.writer.close.assert_called_once()
    assert not legacy.session._tasks


def test_camera_is_selected_by_its_alias_or_else_by_its_opener():
    two = (
        "owner:cam-a,AES=1234567890abcdef+LIP=192.168.1.20+GSN=OPENER-1\n"
        "owner:cam-b,LIP=not-an-address+GSN=OPENER-2\n"
        "junk-without-fields\nnocolon,GSN=OPENER-1"
    )
    assert _camera_registration(two, "owner:cam-a") == (
        "owner:cam-a",
        "owner",
        "192.168.1.20",
        b"1234567890abcdef",
    )
    # An alias Tend does not list falls back to the row naming this camera's opener.
    assert _camera_registration(two, "owner:other-spelling", {"OPENER-2", "GATEWAY-9"}) == (
        "owner:cam-b",
        "owner",
        "",
        b"",
    )
    # The camera's own row wins even when another row names one of its serials.
    assert _camera_registration(two, "owner:cam-a", {"OPENER-2"})[0] == "owner:cam-a"


@pytest.mark.parametrize(
    ("inventory", "openers", "message"),
    [
        ("", (), "0 listed"),
        ("owner:other,GSN=OPENER-9", ("OPENER-1",), "1 listed"),
        ("owner:other,GSN=", ("",), "not uniquely"),
        ("owner:camera,LIP=1.2.3.4\nowner:camera,LIP=1.2.3.5", (), "2 listed"),
        ("a:one,GSN=OPENER-1\nb:two,GSN=OPENER-1", ("OPENER-1",), "not uniquely"),
        ("owner:camera,AES=short", (), "media registration"),
        ("owner:camera,AES=" + "é" * 16, (), "media registration"),
        ("ownér:camera,GSN=x", (), "camera identity"),
    ],
)
def test_missing_ambiguous_or_invalid_registration_is_refused(inventory, openers, message):
    destination = "ownér:camera" if "ownér" in inventory else "owner:camera"
    with pytest.raises(ProtocolError, match=message):
        _camera_registration(inventory, destination, openers)


async def test_unlisted_camera_never_requests_video(legacy):
    legacy.login("owner:another,GSN=OPENER-9")
    with pytest.raises(ProtocolError, match="not uniquely listed"):
        await legacy.session.start("owner:camera", "token")
    assert not await commands(legacy)
    assert not legacy.receivers


def test_relay_is_the_first_endpoint_named():
    assert _relay(b"a=rtp\\://relay.seedonk.com\\:5432\nb=rtp://other.example:1") == (
        "relay.seedonk.com",
        5432,
    )
    assert _relay(b"", b"x|rtp://10.1.2.3:99|") == ("10.1.2.3", 99)
    assert _relay(b"url=rtp://relay.seedonk.com:5432\n") == ("relay.seedonk.com", 5432)


@pytest.mark.parametrize(
    "metadata",
    [b"", b"rtsp://relay:1", b"rtp://relay:0", b"rtp://relay:70000", b"rtp://-bad.example:5"]
    + [b"rtp://" + host + b":5" for host in (b"127.0.0.1", b"0.0.0.0", b"224.0.0.1", b"a..b")],
)
def test_unusable_relay_is_refused(metadata):
    with pytest.raises(ProtocolError, match="video relay"):
        _relay(metadata)


def test_camera_row_survives_separators_that_are_not_line_ends():
    """str.splitlines() would cut the row at these and lose the key and address."""
    for separator in ("\x0b", "\x0c", "\x1c", "\x85", "\u2028"):
        inventory = f"owner:camera,NAME=Front{separator}door+AES=1234567890abcdef+LIP=192.168.1.20"
        assert _camera_registration(inventory, "owner:camera") == (
            "owner:camera",
            "owner",
            "192.168.1.20",
            b"1234567890abcdef",
        )


@pytest.mark.parametrize("host", [b"169.254.10.20", b"255.255.255.255", b"240.0.0.1"])
def test_link_local_and_reserved_relay_addresses_are_refused(host):
    with pytest.raises(ProtocolError, match="video relay"):
        _relay(b"rtp://" + host + b":5")


async def test_login_answer_is_read_within_one_bounded_run_of_frames(legacy):
    """The wait for a session used to nest two loops and read up to 25 frames."""
    for _ in range(tend_legacy.LOGIN_FRAMES):
        legacy.feed(Frame(503, data=b"push"))
    legacy.login()
    with pytest.raises(ProtocolError, match="did not return a session"):
        await legacy.session.start("owner:camera", "token")
    assert not legacy.receivers


def answer(legacy, replies):
    """Answer each require-video-send for a mode with that mode's frame, when it is sent."""
    sent_modes = []

    def write(data):
        for mode, frame in replies.items():
            if f"require-video-send|owner|{mode}|".encode() in data:
                sent_modes.append(mode)
                legacy.feed(frame)

    legacy.writer.write.side_effect = write
    return sent_modes


def accept_mode(mode, metadata=b"url=rtp\\://relay.seedonk.com\\:5432\n"):
    return Frame(438, options=metadata, data=f"accept-video-receive|owner:camera|{mode}|".encode())


CHANNEL_LOGIN = {
    "video-channel-host": "vc.broker.tend-us.tendplatform.com",
    "video-channel-port-tls": "5101",
}


@pytest.fixture
def channels(monkeypatch):
    opened = []

    def factory(on_record, on_end):
        channel = MagicMock(start=AsyncMock(), close=AsyncMock(), path="tcp_relay")
        channel.on_record, channel.on_end = on_record, on_end
        opened.append(channel)
        return channel

    monkeypatch.setattr(tend_legacy, "TendChannel", factory)
    return opened


def sending(legacy, *, missing=0, silent=frozenset()):
    """UDP receivers in turn: the first ``missing`` miss their rendezvous, those whose
    place is in ``silent`` connect and bring nothing, the rest bring video at once."""

    def receiver(on_record, on_end):
        place = len(legacy.receivers)
        if place < missing:
            start = AsyncMock(side_effect=CannotConnect("UDP timed out"))
        elif place in silent:
            start = AsyncMock()
        else:
            start = AsyncMock(side_effect=lambda *args: on_record(b"udp-video"))
        media = MagicMock(start=start, close=AsyncMock())
        legacy.receivers.append(media)
        return media

    legacy.receiver(receiver)


async def test_a_relay_that_brings_no_video_falls_through_to_the_tls_channel(legacy, monkeypatch):
    """The relay can take the connection while the camera sends nothing over it."""
    monkeypatch.setattr(LegacyTendSession, "_first_video", REAL_FIRST_VIDEO)
    monkeypatch.setattr(tend_legacy, "FIRST_VIDEO_SECONDS", 0.05)
    opened = []

    def channel(on_record, on_end):
        media = MagicMock(close=AsyncMock(), path="tcp_relay")
        media.start = AsyncMock(side_effect=lambda *args: on_record(b"channel-video"))
        opened.append(media)
        return media

    monkeypatch.setattr(tend_legacy, "TendChannel", channel)
    sending(legacy, missing=2, silent={2})
    legacy.login(INVENTORY + "+RTP=1", **CHANNEL_LOGIN)
    modes = answer(legacy, {mode: accept_mode(mode) for mode in (9, 10, 0)})
    records = []
    legacy.session.on_video = records.append
    await legacy.session.start("owner:camera", "token")
    try:
        assert modes == [9, 9, 10, 0]
        assert legacy.session.transport["mode_results"] == [
            "UDP timed out",
            "UDP timed out",
            "No video came within 0.05 seconds",
            "connected",
        ]
        legacy.receivers[2].close.assert_awaited()
        data = [frame.data for frame in await commands(legacy)]
        # The silent relay was started, then stopped in its own mode.
        assert b"start-video-receive|owner|10|" in data
        assert b"stop-video-receive|owner|10|" in data
        assert data[-1] == b"modify-device|owner|QTY=3+FPS=20+SIZE=0+SAVE=0|"
        assert records == [b"channel-video"] and legacy.session.media is opened[0]
    finally:
        await legacy.session.close()


async def test_a_direct_connection_without_video_goes_to_the_relay_without_a_repeat(
    legacy, monkeypatch
):
    monkeypatch.setattr(LegacyTendSession, "_first_video", REAL_FIRST_VIDEO)
    monkeypatch.setattr(tend_legacy, "FIRST_VIDEO_SECONDS", 0.01)
    monkeypatch.setattr(tend_legacy, "WAKE_ALLOWANCE_SECONDS", 0.02)
    sending(legacy, silent={0})
    legacy.login(INVENTORY + "+RTP=1")
    modes = answer(legacy, {mode: accept_mode(mode) for mode in (9, 10)})
    legacy.session.camera_asleep = True  # The app's wake allowance is added.
    await legacy.session.start("owner:camera", "token")
    try:
        # The rendezvous worked, so mode 9 is not tried again.
        assert modes == [9, 10]
        assert legacy.session.transport["mode_results"] == [
            "No video came within 0.03 seconds",
            "connected",
        ]
    finally:
        await legacy.session.close()


async def test_a_start_whose_camera_sends_no_video_any_way_says_so(legacy, monkeypatch):
    """The camera was reached but sent nothing: its owner tries a fresh start at once."""
    monkeypatch.setattr(LegacyTendSession, "_first_video", REAL_FIRST_VIDEO)
    monkeypatch.setattr(tend_legacy, "FIRST_VIDEO_SECONDS", 0.01)
    sending(legacy, missing=1, silent={1, 2})
    legacy.login(INVENTORY + "+RTP=1")
    answer(legacy, {mode: accept_mode(mode) for mode in (9, 10)})
    with pytest.raises(NoVideo, match="No video came within 0.01 seconds"):
        await legacy.session.start("owner:camera", "token")


async def test_a_start_that_reached_a_silent_camera_says_so_whatever_failed_after(
    legacy, monkeypatch
):
    monkeypatch.setattr(LegacyTendSession, "_first_video", REAL_FIRST_VIDEO)
    monkeypatch.setattr(tend_legacy, "FIRST_VIDEO_SECONDS", 0.01)
    monkeypatch.setattr(tend_legacy, "OFFER_TIMEOUT", 0.05)
    sending(legacy, silent={0})
    legacy.login(INVENTORY + "+RTP=1")
    answer(legacy, {9: accept_mode(9)})  # The relay's request goes unanswered.
    with pytest.raises(NoVideo, match="No video came within 0.01 seconds"):
        await legacy.session.start("owner:camera", "token")
    assert legacy.session.transport["mode_results"] == [
        "No video came within 0.01 seconds",
        "The camera did not answer the video request",
    ]


async def test_a_start_that_never_reaches_video_is_not_a_no_video_failure(legacy):
    def failing(on_record, on_end):
        media = MagicMock(
            start=AsyncMock(side_effect=CannotConnect("UDP blocked")), close=AsyncMock()
        )
        legacy.receivers.append(media)
        return media

    legacy.receiver(failing)
    legacy.login()
    answer(legacy, {9: accept_mode(9)})
    with pytest.raises(CannotConnect, match="UDP blocked") as raised:
        await legacy.session.start("owner:camera", "token")
    assert not isinstance(raised.value, NoVideo)


async def test_the_mode_that_last_brought_video_is_tried_first(legacy, channels):
    legacy.login(INVENTORY + "+RTP=1", **CHANNEL_LOGIN)
    legacy.session.preferred_mode = 0
    modes = answer(legacy, {mode: accept_mode(mode) for mode in (9, 10, 0)})
    await legacy.session.start("owner:camera", "token")
    try:
        assert modes == [0] and not legacy.receivers and len(channels) == 1
        assert legacy.session.transport["mode_preferred"] == 0
    finally:
        await legacy.session.close()


@pytest.mark.parametrize(
    ("preferred", "expected"),
    [(None, [9, 9, 10, 0]), (9, [9, 9, 10, 0]), (10, [10, 9, 9, 0]), (0, [0, 9, 9, 10])],
)
def test_a_preferred_mode_leads_the_usual_order(preferred, expected):
    values = {"RTP": "1"}
    assert tend_legacy._modes(values, b"key", True, frozenset(), preferred) == expected
    # One that is not offered, or is listed as failing, changes nothing.
    assert tend_legacy._modes(values, b"key", False, frozenset(), 0) == [9, 9, 10]
    assert tend_legacy._modes(values, b"key", True, frozenset({10}), 10) == [9, 9, 0]


async def test_video_that_ends_while_awaited_fails_the_start(legacy, monkeypatch):
    monkeypatch.setattr(LegacyTendSession, "_first_video", REAL_FIRST_VIDEO)

    def ending(on_record, on_end):
        async def start(*args):
            asyncio.get_running_loop().call_soon(on_end, CannotConnect("The camera left"))

        media = MagicMock(start=AsyncMock(side_effect=start), close=AsyncMock())
        legacy.receivers.append(media)
        return media

    legacy.receiver(ending)
    legacy.login()
    answer(legacy, {9: accept_mode(9)})
    with pytest.raises(CannotConnect, match="The camera left"):
        async with asyncio.timeout(1):
            await legacy.session.start("owner:camera", "token")
    assert len(legacy.receivers) == 1  # No other mode was tried.


async def test_udp_failure_falls_back_through_the_relay_to_the_tls_channel(legacy, channels):
    def failing(on_record, on_end):
        media = MagicMock(
            start=AsyncMock(side_effect=CannotConnect("UDP blocked")), close=AsyncMock()
        )
        legacy.receivers.append(media)
        return media

    legacy.receiver(failing)
    legacy.login(INVENTORY + "+RTP=1", **CHANNEL_LOGIN)
    modes = answer(legacy, {mode: accept_mode(mode) for mode in (9, 10, 0)})
    await legacy.session.start("owner:camera", "token")
    try:
        # The app's order: UDP to the camera (twice), UDP through the relay, then TLS.
        assert modes == [9, 9, 10, 0]
        assert len(legacy.receivers) == 3 and len(channels) == 1
        channel = channels[0]
        address, sender, recipient, sources = channel.start.await_args.args
        assert address == ("vc.broker.tend-us.tendplatform.com", 5101)
        assert len(sender) == 16 and sources == {"owner:camera", "owner"}
        assert legacy.session.media is channel
        data = [frame.data for frame in await commands(legacy)]
        # Each failed attempt is stopped in its own mode; the channel is started at once.
        assert data.count(b"stop-video-receive|owner|9|") == 2
        assert b"stop-video-receive|owner|10|" in data
        assert data[-2:] == [
            b"start-video-receive|owner|0|",
            b"modify-device|owner|QTY=3+FPS=20+SIZE=0+SAVE=0|",
        ]
        transport = legacy.session.transport
        # The camera's four acceptances, the latest first, by command word alone.
        heard = transport.pop("camera_messages")
        assert [message["message"] for message in heard] == ["accept-video-receive"] * 4
        assert all(message["at"].endswith("+00:00") for message in heard)
        sent = transport.pop("video_settings")
        assert [item["settings"] for item in sent] == ["QTY=3+FPS=20+SIZE=0+SAVE=0"]
        assert sent[0]["at"].endswith("+00:00")
        assert transport == {
            "signaling": "own",
            "camera_listed_by": "alias",
            "video_mode": 0,
            "modes_tried": [9, 9, 10, 0],
            "mode_preferred": None,
            "mode_results": ["UDP blocked", "UDP blocked", "UDP blocked", "connected"],
            "modes_skipped": [],
            "camera_lists_rtp": True,
            "camera_lists_rtp11": False,
            "camera_has_key": True,
            "video_channel_offered": True,
            "speaker_codecs_listed": [],
            "wakeup": None,
            "picture": "app",
            "camera_fps": None,
            "camera_picture": None,
            "quality": None,
            "received_fps": None,
            "sound": False,
            "audio_mode": None,
            "audio_frames": 0,
            "audio_codecs": [],
            "audio_error": None,
        }
    finally:
        await legacy.session.close()
    assert (await commands(legacy))[-1].data == b"stop-video-receive|owner|0|"


async def test_rtp11_camera_and_listed_failing_modes_change_the_order(legacy, channels):
    legacy.login(INVENTORY + "+RTP=1+RTP11=1", **CHANNEL_LOGIN)
    legacy.session.skip_modes = frozenset({9})
    modes = answer(legacy, {11: accept_mode(11)})
    await legacy.session.start("owner:camera", "token")
    try:
        assert modes == [11] and len(legacy.receivers) == 1 and not channels
        assert legacy.session.transport["modes_skipped"] == [9]
    finally:
        await legacy.session.close()


async def test_camera_without_a_key_is_asked_for_mode_8(legacy):
    legacy.login("owner:camera,LIP=192.168.1.20")
    modes = answer(legacy, {8: accept_mode(8)})
    await legacy.session.start("owner:camera", "token")
    try:
        assert modes == [8]
    finally:
        await legacy.session.close()


async def test_acceptance_for_another_mode_is_not_taken(legacy, monkeypatch):
    monkeypatch.setattr(tend_legacy, "OFFER_TIMEOUT", 0.05)
    legacy.login()
    answer(legacy, {9: accept_mode(10)})
    with pytest.raises(CannotConnect, match="did not answer"):
        await legacy.session.start("owner:camera", "token")
    assert not legacy.receivers


async def test_unanswered_request_moves_on_to_the_tls_channel(legacy, channels, monkeypatch):
    monkeypatch.setattr(tend_legacy, "OFFER_TIMEOUT", 0.05)
    legacy.login(**CHANNEL_LOGIN)
    modes = answer(legacy, {0: accept_mode(0, metadata=b"")})
    await legacy.session.start("owner:camera", "token")
    try:
        assert modes == [0] and len(channels) == 1
        assert legacy.session.transport["modes_tried"] == [9, 0]
    finally:
        await legacy.session.close()


@pytest.mark.parametrize(
    "reason,message",
    [
        ("wake-timeout", "did not wake up in time"),
        ("wake-unavailable", "cannot be woken"),
        ("WAKE-BUSY", "already being woken"),
    ],
)
async def test_wake_denial_names_the_reason(legacy, reason, message):
    from custom_components.myq.api.errors import CameraWakeFailed

    legacy.login()
    deny = Frame(411, data=f"deny-video-receive|owner:camera|{reason}|".encode())
    answer(legacy, {9: deny})
    legacy.session.wakeup = 1
    with pytest.raises(CameraWakeFailed, match=message):
        await legacy.session.start("owner:camera", "token")
    assert not legacy.receivers


async def test_talkback_signaling_on_an_open_session(legacy):
    legacy.login()
    await legacy.session.connect("owner:camera", "token")
    try:
        session_id = "owner:1700000000000"

        def write(data):
            if b"require-audio-send|" in data:
                legacy.feed(
                    Frame(
                        436,
                        options=b"url=rtp\\://audio.seedonk.com\\:6000\n",
                        data=f"accept-audio-receive|owner:camera|{session_id}|9|".encode(),
                    )
                )

        legacy.writer.write.side_effect = write
        assert await legacy.session.request_audio(session_id, 9) == ("audio.seedonk.com", 6000)
        await legacy.session.audio_command("start", session_id, 9)
        await legacy.session.audio_command("stop", session_id, 9)
        with pytest.raises(ProtocolError):
            await legacy.session.audio_command("pause", session_id, 9)
        frames = await commands(legacy)
        assert [frame.data for frame in frames] == [
            f"require-audio-send|owner|{session_id}|9|".encode(),
            f"start-audio-receive|owner|{session_id}|9|".encode(),
            f"stop-audio-receive|owner|{session_id}|9|".encode(),
        ]
        assert {parse_properties(frame.options)["CX_DSTID"] for frame in frames} == {"owner:camera"}
        assert not legacy.receivers  # Connecting alone opens no video.

        def deny(data):
            if b"require-audio-send|" in data:
                legacy.feed(Frame(411, data=b"deny-audio-receive|owner:camera|busy|"))

        legacy.writer.write.side_effect = deny
        with pytest.raises(AccessDenied, match="declined its audio connection"):
            await legacy.session.request_audio(session_id, 9)
        # A talkback refusal leaves the session itself open.
        assert legacy.session.connected
    finally:
        await legacy.session.close()


async def test_login_row_lists_the_speaker_codecs(legacy):
    legacy.login(INVENTORY + "+SPKCDLIST=OPUS: g711 :bad name:")
    await legacy.session.connect("owner:camera", "token")
    try:
        assert legacy.session.speaker_codecs == ["g711", "opus"]
        assert legacy.session.transport["speaker_codecs_listed"] == ["g711", "opus"]
    finally:
        await legacy.session.close()


def audio_answers(legacy, *, deny=False):
    """The camera accepts (or refuses) each audio request, naming a UDP relay."""

    def write(data):
        found = re.search(rb"require-audio-send\|owner\|([^|]+)\|9\|", data)
        if found is None:
            return
        if deny:
            legacy.feed(Frame(411, data=b"deny-audio-receive|owner:camera|busy|"))
            return
        legacy.feed(
            Frame(
                436,
                options=b"url=rtp\\://audio.seedonk.com\\:6000\n",
                data=b"accept-audio-receive|owner:camera|" + found.group(1) + b"|9|",
            )
        )

    legacy.writer.write.side_effect = write


async def test_live_view_opens_the_cameras_audio_and_talks_over_it(legacy):
    legacy.login()
    legacy.feed(accept())
    audio_answers(legacy)
    heard = []
    session = legacy.session
    session.listen, session.on_audio = True, lambda *frame: heard.append(frame)
    await session.start("owner:camera", "token")
    try:
        assert session.audio_pending  # Asked for; nothing heard yet.
        await asyncio.wait({session._audio_task})
        video, audio = legacy.receivers
        assert "kind" not in video.options
        assert (audio.options["kind"], audio.options["watch_silence"]) == (b"A", False)
        # The camera's key decrypts its audio, as it does its video.
        audio.start.assert_awaited_once_with(
            ("audio.seedonk.com", 6000), "owner", "192.168.1.20", b"1234567890abcdef"
        )
        audio.options["on_audio"](4, b"opus packet", 3)
        assert heard == [(4, b"opus packet", 3)] and not session.audio_pending
        transport = session.transport
        assert (transport["audio_mode"], transport["audio_frames"]) == (9, 1)
        assert (transport["audio_codecs"], transport["audio_error"]) == (["opus"], None)
        # A talk goes over the live view's connection and leaves it open.
        link, owned = await session.talk_link()
        assert link is session._audio_link and not owned
    finally:
        await session.close()
    audio.close.assert_awaited_once()
    frames = await commands(legacy)
    texts = [frame.data.decode() for frame in frames]
    audio = [text for text in texts if "-audio-" in text]
    session_id = audio[0].split("|")[2]
    assert session_id.startswith("owner:")
    # The audio connection opens alongside the video, as the app's do.
    assert texts[0] == "require-video-send|owner|9|"
    assert [text for text in texts if text not in audio] == [
        "require-video-send|owner|9|",
        "start-video-receive|owner|9|",
        "modify-device|owner|QTY=3+FPS=20+SIZE=0+SAVE=0|",
        "stop-video-receive|owner|9|",
    ]
    assert audio == [
        f"require-audio-send|owner|{session_id}|9|",
        f"start-audio-receive|owner|{session_id}|9|",
        # Audio is stopped before video, as the session ends.
        f"stop-audio-receive|owner|{session_id}|9|",
    ]
    assert texts.index(audio[-1]) < texts.index("stop-video-receive|owner|9|")
    # Video, audio and quality commands all carry the view's one trace ID.
    assert len({parse_properties(frame.options)["CorrelationID"] for frame in frames}) == 1


async def test_refused_audio_leaves_the_video_playing(legacy):
    legacy.login()
    legacy.feed(accept())
    audio_answers(legacy, deny=True)
    session = legacy.session
    session.listen = True
    await session.start("owner:camera", "token")
    try:
        await asyncio.wait({session._audio_task})
        assert session.connected and not session.audio_pending
        assert session.transport["audio_error"] == "The camera declined its audio connection"
        assert len(legacy.receivers) == 1  # Video only.
    finally:
        await session.close()


async def test_session_without_a_live_view_opens_a_connection_for_the_talk(legacy):
    legacy.login()
    audio_answers(legacy)
    await legacy.session.connect("owner:camera", "token")
    try:
        assert not legacy.session.audio_pending
        link, owned = await legacy.session.talk_link()
        assert owned and link.is_open and link.mode == 9
        await link.close()
    finally:
        await legacy.session.close()


async def test_a_broken_connection_says_where_the_start_failed(monkeypatch):
    """Not a camera's answer: the camera service's connection broke, so it may be retried."""
    session = LegacyTendSession()

    async def reset(*_args):
        raise ConnectionResetError

    monkeypatch.setattr(session, "connect", reset)
    with pytest.raises(SignalingFailed) as failed:
        await session.start("owner:camera", "token")
    assert str(failed.value) == "Tend legacy video failed while signing in (ConnectionResetError)"
    later = LegacyTendSession()
    monkeypatch.setattr(later, "connect", AsyncMock())
    monkeypatch.setattr(later, "_start_video", AsyncMock(side_effect=TimeoutError))
    with pytest.raises(SignalingFailed) as failed:
        await later.start("owner:camera", "token")
    assert str(failed.value) == "Tend legacy video failed while starting video (TimeoutError)"


def test_messages_naming_the_camera_are_kept_by_command_word_alone():
    session = LegacyTendSession()
    session._device_alias, session._video_alias = "owner:camera", "owner"
    session._note(b"status|owner:camera|online=0|")
    session._note(b"status|owner:other|online=0|")  # Another camera's.
    session._note(b"stop-video-send|owner|9|")
    session._note(b"Odd Word|owner|")  # Not a command word: named only as other.
    session._note(b"no-target")
    assert [message["message"] for message in session.camera_messages] == [
        "other",
        "stop-video-send",
        "status",
    ]
    for _ in range(tend_legacy.RECENT_MESSAGES + 3):
        session._note(b"status|owner:camera|")
    assert len(session.camera_messages) == tend_legacy.RECENT_MESSAGES
    assert "owner" not in str(session.camera_messages)


async def test_a_view_signing_in_for_itself_says_which_step_stalled(monkeypatch):
    monkeypatch.setattr(tend, "LOGIN_TIMEOUT", 0.05)

    async def stall(self, host, port):
        await asyncio.Event().wait()

    monkeypatch.setattr(tend_legacy.TendConnection, "_connect", stall)
    session = LegacyTendSession()
    with pytest.raises(SignalingFailed) as failed:
        await session.start("owner:camera", "token")
    assert str(failed.value) == (
        "Tend legacy video failed while signing in: connecting to the front door (TimeoutError)"
    )


GARAGE = "owner:garage,AES=abcdef1234567890+LIP=192.168.1.21+GSN=OPENER-2"


async def sent_count(harness, text, count):
    """Wait until ``count`` commands with ``text`` have been written."""
    async with asyncio.timeout(1):
        while sum(frame.data == text for frame in await commands(harness)) < count:  # noqa: ASYNC110
            await asyncio.sleep(0.005)


async def shared(harness, statuses=None):
    """A connection signed in once, listing two cameras, for views to attach to."""
    connection = tend_legacy.TendConnection(
        on_status=statuses.append if statuses is not None else None
    )
    harness.login(inventory=INVENTORY + "\n" + GARAGE)
    await connection.open("token")
    return connection


async def test_diagnostics_say_when_tend_listed_the_camera_under_its_opener(legacy):
    connection = await shared(legacy)
    view = tend_legacy.LegacyTendSession({"OPENER-2"}, connection)
    start = asyncio.create_task(view.start("owner:renamed", "token"))
    await sent_count(legacy, b"require-video-send|owner|9|", 1)
    legacy.feed(accept())
    await start
    try:
        assert view.transport["camera_listed_by"] == "opener"
    finally:
        await view.close()
        await connection.close()


async def test_a_siren_or_preset_during_a_view_goes_over_the_shared_connection(legacy):
    connection = await shared(legacy)
    view = tend_legacy.LegacyTendSession({"OPENER-1"}, connection)
    start = asyncio.create_task(view.start("owner:camera", "token"))
    await sent_count(legacy, b"require-video-send|owner|9|", 1)
    legacy.feed(accept())
    await start
    try:
        await view.send_to("owner:camera", "trigger-siren-action", (("31", "01"),))
        await view.send_to("owner:camera", "set-ptz", (("G", "2"),))
        sent = [f for f in await commands(legacy) if not f.data.startswith(b"require-video")]
        assert [(parse_properties(f.options)["CX_DSTID"], f.data) for f in sent[-2:]] == [
            ("owner:camera", b"trigger-siren-action|owner|31|01|"),
            ("owner:camera", b"set-ptz|owner|G|2|"),
        ]
        assert view.connected  # A command is not the end of the view.
    finally:
        await view.close()
        await connection.close()


async def test_views_share_one_signed_in_connection_and_take_turns_asking(legacy):
    statuses = []
    connection = await shared(legacy, statuses)
    first = tend_legacy.LegacyTendSession({"OPENER-1"}, connection)
    second = tend_legacy.LegacyTendSession({"OPENER-2"}, connection)
    first_start = asyncio.create_task(first.start("owner:camera", "token"))
    await sent_count(legacy, b"require-video-send|owner|9|", 1)
    second_start = asyncio.create_task(second.start("owner:garage", "token"))
    await asyncio.sleep(0.02)
    # One request at a time: the camera's answer may name only the account.
    await sent_count(legacy, b"require-video-send|owner|9|", 1)
    assert sum(f.data == b"require-video-send|owner|9|" for f in await commands(legacy)) == 1
    legacy.feed(accept())
    await first_start
    await sent_count(legacy, b"require-video-send|owner|9|", 2)
    legacy.feed(accept())
    await second_start
    assert len(legacy.connections) == 1  # Signed in once, for both.
    assert [media.start.await_args.args[2:] for media in legacy.receivers] == [
        ("192.168.1.20", b"1234567890abcdef"),
        ("192.168.1.21", b"abcdef1234567890"),
    ]
    destinations = {
        parse_properties(frame.options)["CX_DSTID"]
        for frame in await commands(legacy)
        if frame.data.startswith(b"require-video-send")
    }
    assert destinations == {"owner:camera", "owner:garage"}
    assert first.transport["signaling"] == second.transport["signaling"] == "shared"
    assert first.transport["camera_listed_by"] == "alias"
    await first.close()
    # The first view's camera is told to stop; the connection stays for the second.
    stops = [f for f in await commands(legacy) if f.data.startswith(b"stop-video-receive")]
    assert [parse_properties(f.options)["CX_DSTID"] for f in stops] == ["owner:camera"]
    assert connection.connected and connection.views == 1 and second.connected
    assert not [frame for frame in await legacy.sent() if frame.action == 408]
    legacy.feed(Frame(411, data=b"status|owner:garage|1|"))
    async with asyncio.timeout(1):
        while not statuses:  # noqa: ASYNC110
            await asyncio.sleep(0.005)
    assert statuses == ["owner:garage"]
    await second.close()
    await connection.close()
    assert [frame.action for frame in await legacy.sent()].count(408) == 1  # Logged out once.


async def test_a_refusal_naming_only_the_account_ends_just_the_view_that_asked(legacy):
    connection = await shared(legacy)
    first = tend_legacy.LegacyTendSession({"OPENER-1"}, connection)
    second = tend_legacy.LegacyTendSession({"OPENER-2"}, connection)
    first_start = asyncio.create_task(first.start("owner:camera", "token"))
    await sent_count(legacy, b"require-video-send|owner|9|", 1)
    legacy.feed(accept())
    await first_start
    second_start = asyncio.create_task(second.start("owner:garage", "token"))
    await sent_count(legacy, b"require-video-send|owner|9|", 2)
    legacy.feed(Frame(411, data=b"deny-video-receive|owner|busy|"))
    with pytest.raises(AccessDenied):
        await second_start
    assert first.connected and connection.connected
    # A refusal naming a camera ends that camera's view alone.
    legacy.feed(Frame(411, data=b"deny-video-receive|owner:camera|busy|"))
    with pytest.raises(AccessDenied):
        async with asyncio.timeout(1):
            await first.wait_closed()
    assert connection.connected
    await first.close()
    await connection.close()


async def test_a_kick_out_ends_the_connection_and_every_view_on_it(legacy):
    connection = await shared(legacy)
    view = tend_legacy.LegacyTendSession({"OPENER-1"}, connection)
    starting = asyncio.create_task(view.start("owner:camera", "token"))
    await sent_count(legacy, b"require-video-send|owner|9|", 1)
    legacy.feed(accept())
    await starting
    legacy.feed(Frame(411, data=b"kick-out|"))
    with pytest.raises(AccessDenied):
        async with asyncio.timeout(1):
            await connection.wait_closed()
    assert not view.connected
    with pytest.raises(AccessDenied):
        await view.wait_closed()
    await view.close()
    await connection.close()


async def test_a_dropped_shared_connection_ends_its_views_as_a_dropped_service(legacy):
    """Not a refusal: a start under way is tried again, a view that streamed is renewed."""
    connection = await shared(legacy)
    view = tend_legacy.LegacyTendSession({"OPENER-1"}, connection)
    starting = asyncio.create_task(view.start("owner:camera", "token"))
    await sent_count(legacy, b"require-video-send|owner|9|", 1)
    legacy.feed(accept())
    await starting
    legacy.reader.feed_eof()
    with pytest.raises(SignalingFailed, match="Tend camera signaling disconnected"):
        async with asyncio.timeout(1):
            await view.wait_closed()
    await view.close()
    await connection.close()


def test_a_connection_that_goes_silent_is_ended_by_the_system():
    sock = MagicMock()
    writer = MagicMock(get_extra_info=MagicMock(return_value=sock))
    tend._end_when_silent(writer)
    options = {call.args[1]: call.args[2] for call in sock.setsockopt.call_args_list}
    assert options[socket.SO_KEEPALIVE] == 1
    if hasattr(socket, "TCP_USER_TIMEOUT"):
        assert options[socket.TCP_USER_TIMEOUT] == tend.TCP_USER_TIMEOUT_MS
    # A system without an option keeps the connection as it is.
    sock.setsockopt.side_effect = OSError("not supported")
    tend._end_when_silent(writer)
    tend._end_when_silent(MagicMock(get_extra_info=MagicMock(return_value=None)))


async def test_a_view_needs_its_shared_connection_signed_in(legacy):
    connection = tend_legacy.TendConnection()
    view = tend_legacy.LegacyTendSession({"OPENER-1"}, connection)
    with pytest.raises(CannotConnect):
        await view.start("owner:camera", "token")


async def test_repeated_error_replies_end_the_shared_connection(legacy):
    connection = await shared(legacy)
    for _ in range(tend.MAX_NAKS + 1):
        legacy.feed(Frame(310))
    with pytest.raises(AccessDenied):
        async with asyncio.timeout(1):
            await connection.wait_closed()
    await connection.close()


async def test_a_view_that_fails_on_a_message_leaves_the_others_running(legacy):
    connection = await shared(legacy)
    broken = tend_legacy.LegacyTendSession({"OPENER-1"}, connection)
    steady = tend_legacy.LegacyTendSession({"OPENER-2"}, connection)
    await broken.connect("owner:camera", "token")
    await steady.connect("owner:garage", "token")

    def fail(frame, text):
        raise ProtocolError("a damaged message")

    broken._message = fail
    legacy.feed(Frame(411, data=b"status|owner:garage|1|"))
    with pytest.raises(ProtocolError):
        async with asyncio.timeout(1):
            await broken.wait_closed()
    assert steady.connected and connection.connected
    await broken.close()
    await steady.close()
    await connection.close()


OPENER_DETAILS = {
    "hw": {"platform": "MyQ:Chicony-SAV520-I"},
    "cap": {
        "cam": {
            "resList": [{"id": "a", "w": 1920, "h": 1080}, {"id": "b", "w": 1280, "h": 720}],
            "qualityMin": 1,
            "qualityMax": 5,
            "fpsMin": 5,
            "fpsMax": 20,
        }
    },
    "settings": {"cam": {"videoAutoAdjust": True}},
}


async def test_the_camera_is_asked_for_the_apps_picture_for_its_model(legacy):
    legacy.login()
    legacy.feed(accept())
    legacy.session.details = OPENER_DETAILS
    await legacy.session.start("owner:camera", "token")
    try:
        frames = await commands(legacy)
        assert frames[-1].data == b"modify-device|owner|QTY=3+FPS=20+SIZE=1+SAVE=0|"
        correlation = parse_properties(frames[0].options)["CorrelationID"]
        assert parse_properties(frames[-1].options)["CorrelationID"] == correlation
        legacy.receivers[0].size_index, legacy.receivers[0].camera_fps = 1, 20
        transport = legacy.session.transport
        assert (transport["camera_fps"], transport["camera_picture"]) == (20, "1280x720")
        assert transport["quality"] == 3
    finally:
        await legacy.session.close()


@pytest.mark.parametrize(
    "picture,expected",
    [
        ("fixed", b"modify-device|owner|QTY=3+FPS=20+SIZE=0+SAVE=0|"),
        ("camera", None),
        ("app", b"modify-device|owner|QTY=3+FPS=20+SIZE=1+SAVE=0|"),
    ],
)
async def test_the_options_picture_decides_what_the_camera_is_asked_for(legacy, picture, expected):
    legacy.login()
    legacy.feed(accept())
    legacy.session.details, legacy.session.picture = OPENER_DETAILS, picture
    await legacy.session.start("owner:camera", "token")
    try:
        sent = [f.data for f in await commands(legacy) if f.data.startswith(b"modify-device")]
        assert sent == ([expected] if expected else [])
        assert legacy.session.transport["picture"] == picture
        # Only the app's own choice is stepped.
        assert (legacy.session._stepper is not None) == (picture == "app")
    finally:
        await legacy.session.close()


async def test_a_camera_set_not_to_adjust_keeps_its_own_picture(legacy):
    legacy.login()
    legacy.feed(accept())
    legacy.session.details = {**OPENER_DETAILS, "settings": {"cam": {"videoAutoAdjust": False}}}
    await legacy.session.start("owner:camera", "token")
    try:
        assert b"modify-device" not in b"".join(f.data for f in await commands(legacy))
        assert legacy.session.transport["video_settings"] == []
    finally:
        await legacy.session.close()


async def test_an_opener_camera_short_of_frames_is_stepped_down_while_it_streams(
    legacy, monkeypatch
):
    monkeypatch.setattr(tend_legacy, "COUNT_SECONDS", 0.01)
    legacy.login()
    legacy.feed(accept())
    legacy.session.details = OPENER_DETAILS
    await legacy.session.start("owner:camera", "token")
    try:
        legacy.receivers[0].camera_fps = 20  # The camera says 20 a second; none arrive.
        async with asyncio.timeout(2):
            while legacy.session.transport["quality"] != 2:  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        frames = await commands(legacy)
        step = [frame for frame in frames if frame.data == b"modify-device|owner|QTY=2+SAVE=0|"]
        assert step
        correlation = parse_properties(frames[0].options)["CorrelationID"]
        assert parse_properties(step[0].options)["CorrelationID"] == correlation
        sent = legacy.session.transport["video_settings"]
        assert sent[0]["settings"].startswith("QTY=") and len(sent) <= 8
        assert sent[-1]["settings"] == "QTY=3+FPS=20+SIZE=1+SAVE=0"
        assert legacy.session.transport["received_fps"] == 0
    finally:
        await legacy.session.close()
    assert legacy.session._quality_task is None
