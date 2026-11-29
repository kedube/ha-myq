"""Read-only status monitor ownership, inventory changes and reconnect limits."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.myq.api import status
from custom_components.myq.api.errors import (
    AccessDenied,
    AuthenticationError,
    CannotConnect,
)


@pytest.fixture
def monitor(monkeypatch):
    instances = []
    connected = asyncio.Queue()

    class Session:
        def __init__(self, aliases, on_status):
            self.aliases = aliases
            self.on_status = on_status
            self.ended = asyncio.Event()
            self.failure = None
            self.closed = asyncio.Event()
            self.token = None
            instances.append(self)

        def update_aliases(self, aliases):
            self.aliases = aliases

        async def subscribe(self, token):
            self.token = token
            connected.put_nowait(self)

        async def wait_closed(self):
            await self.ended.wait()
            if self.failure:
                raise self.failure

        async def close(self):
            self.ended.set()
            self.closed.set()

    monkeypatch.setattr(status, "TendStatusSession", Session)
    client = MagicMock()
    client.auth.access_token = AsyncMock(side_effect=["first-token", "second-token"])
    changes = []
    subject = status.CameraStatusMonitor(client, changes.append, AsyncMock())
    return subject, connected, instances, changes, client


async def test_initially_empty_inventory_starts_when_known_alias_arrives(monitor):
    subject, connected, instances, changes, client = monitor
    await subject.start()
    await asyncio.sleep(0)
    client.auth.access_token.assert_not_awaited()
    subject.update_aliases({"camera"})
    async with asyncio.timeout(1):
        session = await connected.get()
    session.on_status("other-camera")
    session.on_status("camera")
    assert changes == ["camera"]
    subject.update_aliases(set())
    async with asyncio.timeout(1):
        await session.closed.wait()
    assert len(instances) == 1
    subject.update_aliases({"second-camera"})
    async with asyncio.timeout(1):
        second = await connected.get()
    assert second.aliases == {"second-camera"} and second.token == "second-token"
    await subject.close()
    assert second.closed.is_set()
    await subject.resume()
    assert len(instances) == 2


async def test_pause_closes_before_live_view_and_resume_uses_fresh_token(monitor):
    subject, connected, instances, changes, _ = monitor
    subject.update_aliases({"camera"})
    await subject.start()
    first = await connected.get()
    await subject.pause()
    assert first.closed.is_set()
    first.on_status("camera")
    assert not changes
    await subject.resume()
    second = await connected.get()
    assert second.token == "second-token"
    await subject.close()
    assert all(session.closed.is_set() for session in instances)
    assert subject._task is None


async def test_refresh_auth_failure_requests_reauth_without_automatic_retry(monitor):
    subject, _, _, _, client = monitor
    client.auth.access_token.side_effect = AuthenticationError("synthetic expiry")
    subject.update_aliases({"camera"})
    await subject.start()
    async with asyncio.timeout(1):
        await subject._task
    subject._on_error.assert_awaited_once()
    await subject.resume()
    subject.update_aliases({"other"})
    client.auth.access_token.assert_awaited_once()
    await subject.close()


async def test_network_failure_is_backed_off_and_pause_cancels_wait(monitor):
    subject, connected, instances, _, _ = monitor
    subject.update_aliases({"camera"})
    await subject.start()
    first = await connected.get()
    first.failure = CannotConnect("synthetic network loss")
    first.ended.set()
    async with asyncio.timeout(1):
        await first.closed.wait()
    assert len(instances) == 1
    assert status.MIN_RECONNECT_SECONDS >= 60
    await subject.pause()
    assert subject._task is None
    subject._on_error.assert_awaited_once()
    await subject.close()


async def test_pause_during_token_refresh_does_not_open_a_late_session(monitor):
    subject, _, instances, _, client = monitor
    entered = asyncio.Event()

    async def pending_token():
        entered.set()
        await asyncio.Event().wait()

    client.auth.access_token.side_effect = pending_token
    subject.update_aliases({"camera"})
    await subject.start()
    await entered.wait()
    await subject.pause()
    assert not instances
    await subject.close()


async def test_tend_session_denial_backs_off_and_reconnects(monitor, monkeypatch):
    """A kick-out, action 310 or refused Tend login is not a credential failure."""
    monkeypatch.setattr(status, "MIN_RECONNECT_SECONDS", 0)
    monkeypatch.setattr(status, "MAX_RECONNECT_SECONDS", 0)
    subject, connected, _instances, _changes, _client = monitor
    subject.update_aliases({"camera"})
    await subject.start()
    async with asyncio.timeout(1):
        first = await connected.get()
    first.failure = AccessDenied("Tend camera connection was denied or ended")
    first.ended.set()
    async with asyncio.timeout(1):
        second = await connected.get()
    assert second.token == "second-token"
    await subject.close()


async def test_tend_access_denial_waits_for_the_maximum_backoff(monitor, monkeypatch):
    """Retrying a denial must never become a hot reconnect loop."""
    subject, connected, _instances, _changes, _client = monitor
    delays = []
    backed_off = asyncio.Event()
    real_sleep = asyncio.sleep

    async def sleep(seconds, *args, **kwargs):
        if not seconds:  # Plain event-loop yields are unaffected.
            return await real_sleep(seconds, *args, **kwargs)
        delays.append(seconds)
        backed_off.set()
        await asyncio.Event().wait()  # The pause lasts until the monitor is closed.

    monkeypatch.setattr(asyncio, "sleep", sleep)
    subject.update_aliases({"camera"})
    await subject.start()
    async with asyncio.timeout(1):
        first = await connected.get()
    first.failure = AccessDenied("Tend camera login was rejected")
    first.ended.set()
    async with asyncio.timeout(1):
        await backed_off.wait()
    await subject.close()
    assert delays == [status.MAX_RECONNECT_SECONDS]


async def test_reconnect_pause_resets_after_a_session_that_worked(monitor, monkeypatch):
    """Each drop of a healthy connection used to double the pause for good."""
    subject, connected, _instances, _changes, client = monitor
    client.auth.access_token = AsyncMock(return_value="token")
    delays = []
    sleep = asyncio.sleep

    async def record(seconds):
        delays.append(seconds)
        await sleep(0)

    monkeypatch.setattr(status.asyncio, "sleep", record)
    subject.update_aliases({"camera"})
    await subject.start()
    for _ in range(4):
        async with asyncio.timeout(1):
            session = await connected.get()  # Logged in, and served for a while.
        session.ended.set()  # Then the service drops the idle connection.
    async with asyncio.timeout(1):
        await connected.get()
    await subject.close()
    assert delays[:4] == [status.MIN_RECONNECT_SECONDS] * 4


async def test_defect_in_the_status_connection_is_logged_not_swallowed(monkeypatch, caplog):
    class Broken:
        def __init__(self, aliases, on_status):
            raise RuntimeError("a defect")

    reported = AsyncMock()
    monkeypatch.setattr(status, "TendStatusSession", Broken)
    client = MagicMock()
    client.auth.access_token = AsyncMock(return_value="token")
    subject = status.CameraStatusMonitor(client, lambda alias: None, reported)
    subject.update_aliases({"camera"})
    await subject.start()
    async with asyncio.timeout(1):
        while not reported.await_count:  # noqa: ASYNC110
            await asyncio.sleep(0.005)
    await subject.close()
    assert "Unexpected error in the camera status connection" in caplog.text
    assert "RuntimeError: a defect" in caplog.text
    assert subject.last_error == "Tend camera status connection failed"


@pytest.fixture
def shared(monitor, monkeypatch):
    """The monitor of an account with TC cameras, on fake shared connections."""
    subject, _connected, _instances, changes, client = monitor
    opened = asyncio.Queue()
    connections = []

    class Connection:
        failures: list[Exception] = []

        def __init__(self, on_status=None):
            self.on_status = on_status
            self.ended = asyncio.Event()
            self.connected = False
            self.sign_in_step = None
            connections.append(self)

        async def open(self, token):
            if Connection.failures:
                self.sign_in_step = "connecting to the front door"
                raise Connection.failures.pop(0)
            self.connected = True
            opened.put_nowait(self)

        def update_aliases(self, aliases):
            pass

        async def wait_closed(self):
            await self.ended.wait()

        async def close(self):
            self.connected = False
            self.ended.set()

    monkeypatch.setattr(status, "TendConnection", Connection)
    client.auth.access_token = AsyncMock(return_value="token")
    subject.set_legacy_video(True)
    subject.update_aliases({"camera"})
    return subject, opened, connections, Connection, changes


async def test_with_tc_cameras_live_video_shares_the_status_connection(shared):
    subject, opened, _connections, _connection_class, changes = shared
    await subject.start()
    async with asyncio.timeout(1):
        connection = await opened.get()
    assert await subject.live_connection() is connection
    connection.on_status("camera")
    assert changes == ["camera"]
    # Commands keep their own sign-in in the app's profile.
    assert not await subject.command("camera", "trigger-siren-action", (("31", "01"),))
    await subject.close()
    assert not connection.connected


async def test_a_live_view_does_not_wait_out_the_pause_between_attempts(shared, monkeypatch):
    subject, opened, _connections, connection_class, _changes = shared
    connection_class.failures = [OSError("unreachable")]
    paused = asyncio.Event()
    real_sleep = asyncio.sleep

    async def sleep(seconds, *args, **kwargs):
        if not seconds:
            return await real_sleep(seconds, *args, **kwargs)
        paused.set()
        await asyncio.Event().wait()  # A pause no test would wait out.

    monkeypatch.setattr(asyncio, "sleep", sleep)
    await subject.start()
    async with asyncio.timeout(1):
        await paused.wait()
    assert subject.last_error == (
        "Tend camera status connection failed while connecting to the front door (OSError)"
    )
    async with asyncio.timeout(1):
        connection = await subject.live_connection()
    assert connection.connected and await opened.get() is connection
    await subject.close()


async def test_a_live_view_learns_at_once_that_the_connection_failed(shared, monkeypatch):
    subject, _opened, _connections, connection_class, _changes = shared
    connection_class.failures = [OSError("unreachable"), OSError("still unreachable")]
    real_sleep = asyncio.sleep
    paused = asyncio.Event()

    async def sleep(seconds, *args, **kwargs):
        if not seconds:
            return await real_sleep(seconds, *args, **kwargs)
        paused.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(asyncio, "sleep", sleep)
    await subject.start()
    async with asyncio.timeout(1):
        await paused.wait()
    paused.clear()
    with pytest.raises(CannotConnect, match="failed while connecting to the front door"):
        async with asyncio.timeout(1):
            await subject.live_connection()
    await subject.close()


async def test_the_latest_sign_in_attempts_are_kept_for_diagnostics(shared, monkeypatch):
    subject, opened, _connections, connection_class, _changes = shared
    monkeypatch.setattr(status, "MIN_RECONNECT_SECONDS", 0)
    connection_class.failures = [TimeoutError()]
    await subject.start()
    async with asyncio.timeout(1):
        first = await opened.get()
    first.ended.set()  # The service drops the connection.
    async with asyncio.timeout(1):
        await opened.get()
    await subject.close()
    attempts = subject.recent_attempts
    assert [attempt["result"] for attempt in attempts] == [
        "connected",
        "connected",
        "Tend camera status connection failed while connecting to the front door (TimeoutError)",
    ]
    assert [attempt.get("ended") for attempt in attempts] == [
        "stopped",
        "Tend camera status connection ended",
        None,
    ]
    assert all(attempt["started_at"].endswith("+00:00") for attempt in attempts)
    assert all(isinstance(attempt["seconds"], float) for attempt in attempts)
    assert isinstance(attempts[1]["ended_after"], float) and "ended_after" not in attempts[2]
    attempts[0]["result"] = "changed"  # A copy: diagnostics cannot alter the record.
    assert subject.recent_attempts[0]["result"] == "connected"


async def test_only_the_latest_sign_in_attempts_are_kept(shared, monkeypatch):
    subject, opened, _connections, connection_class, _changes = shared
    monkeypatch.setattr(status, "MIN_RECONNECT_SECONDS", 0)
    connection_class.failures = [OSError()] * (status.RECENT_ATTEMPTS + 2)
    await subject.start()
    async with asyncio.timeout(1):
        await opened.get()
    await subject.close()
    attempts = subject.recent_attempts
    assert len(attempts) == status.RECENT_ATTEMPTS
    assert attempts[0]["result"] == "connected"


async def test_the_connection_follows_whether_the_account_has_tc_cameras(shared, monitor):
    subject, opened, _connections, _connection_class, _changes = shared
    _subject, status_connected, _instances, _status_changes, _client = monitor
    await subject.start()
    async with asyncio.timeout(1):
        connection = await opened.get()
    subject.set_legacy_video(False)  # No TC cameras left: the status feed of before.
    async with asyncio.timeout(1):
        await status_connected.get()
    assert not connection.connected
    with pytest.raises(CannotConnect):
        await subject.live_connection()
    await subject.close()


async def test_live_connection_needs_a_running_monitor(shared):
    subject, _opened, _connections, _connection_class, _changes = shared
    with pytest.raises(CannotConnect, match="not running"):
        await subject.live_connection()
