"""Owned Tend status connection; for TC cameras, also the connection live video runs over.

For an account with TC cameras the connection signs in as their video needs
(TendConnection), and live views and talkback attach to it instead of signing in, as
the app's single ConnectionManager carries them. Otherwise it is a read-only status
feed, paused while native live views exist.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any

from .client import Client
from .errors import (
    AccessDenied,
    AuthenticationError,
    CannotConnect,
    MyQError,
    ProtocolError,
    RateLimited,
)
from .tend import TendStatusSession, _alias, sign_in_failure
from .tend_legacy import TendConnection

_LOGGER = logging.getLogger(__name__)
MIN_RECONNECT_SECONDS = 60
MAX_RECONNECT_SECONDS = 900
# How long a live view waits for the shared connection to sign in when it is down.
LIVE_CONNECT_SECONDS = 25
RECENT_ATTEMPTS = 8  # Sign-in attempts kept for diagnostics, the latest first.


class CameraStatusMonitor:
    """No media wake-up, registrations, or optimistic state updates. Only explicit
    siren and preset commands (CameraCommands) are ever sent over it."""

    def __init__(
        self,
        client: Client,
        on_status: Callable[[str], None],
        on_error: Callable[[MyQError], Awaitable[None]],
    ) -> None:
        self.client = client
        self._on_status = on_status
        self._on_error = on_error
        self._aliases: set[str] = set()
        self._session: TendStatusSession | TendConnection | None = None
        self._task: asyncio.Task | None = None
        self._closed = False
        self._paused = True
        self._auth_failed = False
        self._changed = asyncio.Event()
        self._lifecycle = asyncio.Lock()
        # The account has TC cameras: the connection is the one their video runs over.
        self.legacy_video = False
        # Ends the pause between attempts when a live view needs the connection now.
        self._wake = asyncio.Event()
        # Attempts that have ended, and a condition signalled as one opens or ends.
        self._attempts = 0
        self._state = asyncio.Condition()
        # This integration's own error text, for diagnostics.
        self.last_error: str | None = None
        # The latest sign-in attempts: when each began (UTC), how long it took, how it
        # turned out, and for one that connected, how long it lasted and why it ended.
        self._recent_attempts: list[dict[str, Any]] = []

    @property
    def connected(self) -> bool:
        return self._session is not None and self._session.connected

    @property
    def recent_attempts(self) -> list[dict[str, Any]]:
        return [dict(attempt) for attempt in self._recent_attempts]

    def _record(self, attempt: dict[str, Any], since: float, text: str) -> None:
        """An attempt's sign-in result, or once it had connected, how it ended."""
        seconds = round(max(0.0, time.monotonic() - since), 1)
        if attempt["result"] is None:
            attempt.update(seconds=seconds, result=text)
            self._recent_attempts = [attempt, *self._recent_attempts][:RECENT_ATTEMPTS]
        else:
            attempt.update(ended_after=seconds, ended=text)

    def update_aliases(self, aliases: set[str]) -> None:
        if len(aliases) > 4096:
            raise ProtocolError("Too many camera status aliases")
        validated = {_alias(alias) for alias in aliases}
        if validated != self._aliases:
            self._aliases = validated
            if self._session is not None and validated:
                self._session.update_aliases(validated)
            self._changed.set()

    def set_legacy_video(self, legacy: bool) -> None:
        """Whether the account has TC cameras; the connection follows on its next check."""
        if legacy != self.legacy_video:
            self.legacy_video = legacy
            self._changed.set()

    async def live_connection(self) -> TendConnection:
        """The signed-in connection TC live video runs over.

        When it is down, the next attempt is made at once rather than after the pause
        between attempts, and this waits for it.
        """
        if not self.legacy_video or self._paused or self._closed or self._auth_failed:
            raise CannotConnect("The camera status connection is not running")
        if self._task is None or self._task.done():
            raise CannotConnect("The camera status connection is not running")
        async with self._state:
            attempts = self._attempts

            def settled() -> bool:
                return self._open_connection() is not None or self._attempts != attempts

            self._wake.set()
            try:
                async with asyncio.timeout(LIVE_CONNECT_SECONDS):
                    await self._state.wait_for(settled)
            except TimeoutError:
                raise CannotConnect("The camera status connection did not open in time") from None
        connection = self._open_connection()
        if connection is None:
            raise CannotConnect(self.last_error or "The camera status connection failed")
        return connection

    def _open_connection(self) -> TendConnection | None:
        session = self._session
        if isinstance(session, TendConnection) and session.connected:
            return session
        return None

    async def _settle(self, *, ended: bool) -> None:
        async with self._state:
            if ended:
                self._attempts += 1
            self._state.notify_all()

    async def start(self) -> None:
        await self.resume()

    async def resume(self) -> None:
        async with self._lifecycle:
            if self._closed or self._auth_failed:
                return
            self._paused = False
            if self._task is None or self._task.done():
                self._task = asyncio.create_task(self._run())

    async def pause(self) -> None:
        async with self._lifecycle:
            self._paused = True
            await self._stop_worker()

    async def close(self) -> None:
        async with self._lifecycle:
            self._closed = self._paused = True
            await self._stop_worker()

    async def _stop_worker(self) -> None:
        task, self._task = self._task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def command(self, alias: str, command: str, actions: tuple[tuple[str, str], ...]) -> bool:
        """Send over the open status session, as the app does; False if none is open.

        Over a connection signed in for TC video, commands keep their own sign-in in
        the app's profile, as before.
        """
        session = self._session
        if (
            not isinstance(session, TendStatusSession)
            or self._paused
            or self._closed
            or not session.connected
        ):
            return False
        await session.send_to(alias, command, actions)
        return True

    def _status(self, alias: str) -> None:
        if not self._paused and not self._closed and alias in self._aliases:
            self._on_status(alias)

    async def _watch(self, session: TendStatusSession | TendConnection) -> None:
        """Wait while the session lasts; return when it should be replaced at once."""
        ended = asyncio.create_task(session.wait_closed())
        changed: asyncio.Task | None = None
        try:
            while self._aliases:
                changed = asyncio.create_task(self._changed.wait())
                done, _ = await asyncio.wait({ended, changed}, return_when=asyncio.FIRST_COMPLETED)
                if ended in done:
                    await ended
                    raise CannotConnect("Tend camera status connection ended")
                self._changed.clear()
                if isinstance(session, TendConnection) != self.legacy_video:
                    return  # Sign in again as the account's cameras now need.
                if self._aliases:
                    session.update_aliases(self._aliases)
        finally:
            tasks = [task for task in (ended, changed) if task is not None]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _pause(self, seconds: float) -> None:
        """The pause between attempts, cut short when a live view needs the connection."""
        self._wake.clear()
        waits = {
            asyncio.ensure_future(asyncio.sleep(seconds)),
            asyncio.ensure_future(self._wake.wait()),
        }
        try:
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for wait in waits:
                wait.cancel()
            await asyncio.gather(*waits, return_exceptions=True)

    async def _report(self, error: MyQError) -> None:
        self.last_error = str(error)
        # A consumer callback must not strand the owned socket or spawn retries.
        with suppress(Exception):
            await self._on_error(error)

    async def _run(self) -> None:
        delay = MIN_RECONNECT_SECONDS
        try:
            while not self._paused and not self._closed:
                if not self._aliases:
                    self._changed.clear()
                    await self._changed.wait()
                    continue
                session: TendStatusSession | TendConnection | None = None
                retry_after = 0.0
                replaced = False
                attempt: dict[str, Any] = {
                    "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
                    "seconds": None,
                    "result": None,
                }
                since = time.monotonic()
                try:
                    token = await self.client.auth.access_token()
                    # Inventory may disappear while token refresh is pending.
                    if not self._aliases:
                        continue
                    if self.legacy_video:
                        session = self._session = TendConnection(self._status)
                        try:
                            await session.open(token)
                        except (
                            OSError,
                            TimeoutError,
                            UnicodeError,
                            asyncio.IncompleteReadError,
                        ) as error:
                            raise CannotConnect(
                                sign_in_failure(
                                    "Tend camera status connection", session.sign_in_step, error
                                )
                            ) from None
                    else:
                        session = self._session = TendStatusSession(self._aliases, self._status)
                        await session.subscribe(token)
                    self.last_error = None
                    self._record(attempt, since, "connected")
                    since = time.monotonic()
                    # A login that worked ends the run of failures: the next drop
                    # reconnects after the shortest pause, not the longest reached.
                    delay = MIN_RECONNECT_SECONDS
                    await self._settle(ended=False)
                    await self._watch(session)
                    self._record(attempt, since, "closed")
                    replaced = True
                except asyncio.CancelledError:
                    if session is not None:  # Paused or closed once it had begun.
                        self._record(attempt, since, "stopped")
                    raise
                except AuthenticationError as error:
                    self._record(attempt, since, str(error))
                    self._auth_failed = True
                    await self._report(error)
                    return
                except MyQError as error:
                    self._record(attempt, since, str(error))
                    if isinstance(error, RateLimited):
                        retry_after = error.retry_after
                    elif isinstance(error, AccessDenied):
                        # Session-level refusal (kick-out, repeated NAKs, refused login) is not a
                        # credential failure: back off to the ceiling, then reconnect.
                        retry_after = MAX_RECONNECT_SECONDS
                    await self._report(error)
                except Exception:
                    # A defect here would otherwise retry forever without a trace.
                    _LOGGER.exception("Unexpected error in the camera status connection")
                    self._record(attempt, since, "Tend camera status connection failed")
                    await self._report(CannotConnect("Tend camera status connection failed"))
                finally:
                    if session is not None:
                        await session.close()
                        if self._session is session:
                            self._session = None
                    await self._settle(ended=True)
                if not self._aliases or replaced:
                    continue
                # Never reauthenticate in a hot loop or replay a media/control request,
                # unless a live view is waiting on the connection.
                await self._pause(max(delay, retry_after))
                delay = min(delay * 2, MAX_RECONNECT_SECONDS)
        finally:
            if self._session is not None:
                await self._session.close()
                self._session = None
