"""
The socket, the reader task and the state that belongs to one connection.

Everything true only until the next reconnect lives here: socket, reader,
readiness events, and the error that makes a connection unusable. The client
keeps the protocol and the property cache. This module knows nothing about
messages -- it hands each frame to its callback and is told by the client
when the handshake succeeded, the snapshot arrived, or the connection failed.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING, Any

import websockets
import websockets.asyncio.client

from .exceptions import WattpilotConnectionError, describe_error, where_raised

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine

    from .exceptions import WattpilotError

_LOGGER = logging.getLogger(__name__)


def _cancelled_by_caller(attempt: asyncio.Task[None]) -> bool:
    """Whether the caller itself was cancelled, not the attempt by close()."""
    current = asyncio.current_task()
    return not attempt.cancelled() or bool(current and current.cancelling())


class Connection:
    """One WebSocket connection to a charger, and everything it outlives."""

    def __init__(  # noqa: PLR0913 -- every connection knob the client offers
        self,
        url: str,
        handle_frame: Callable[[str], Awaitable[None]],
        on_reset: Callable[[str], None],
        *,
        connect_timeout: float = 30.0,
        init_timeout: float = 30.0,
        auto_reconnect: bool = True,
        reconnect_delay_min: float = 5.0,
        reconnect_delay_max: float = 30.0,
        on_lost: Callable[[], None] | None = None,
    ) -> None:
        """Configure a connection; nothing is opened until open() is awaited."""
        self._url = url
        self._handle_frame = handle_frame
        self._on_reset = on_reset
        self._on_lost = on_lost
        self.connect_timeout = connect_timeout
        self.init_timeout = init_timeout
        self._auto_reconnect = auto_reconnect
        self._reconnect_delay_min = reconnect_delay_min
        self._reconnect_delay_max = reconnect_delay_max
        self._reconnect_delay = reconnect_delay_min

        self.socket: websockets.asyncio.client.ClientConnection | None = None
        self.message_loop_task: asyncio.Task[None] | None = None
        self._readiness_guard: asyncio.Task[None] | None = None
        # One field for every reason this connection cannot be used, final
        # or not. A second flag beside it would be a second place to forget.
        self.fatal_error: WattpilotError | None = None

        self._authenticated = False
        self._initialized = False
        self._streaming_full_status = False
        self._skipped: set[str] = set()
        self._authenticated_event = asyncio.Event()
        self._initialized_event = asyncio.Event()
        self._disconnected_event = asyncio.Event()
        self._disconnected_event.set()
        # One transition at a time: opens
        # share one attempt, close() cancels it rather than waiting it out,
        # and an open() during a close() waits for a fresh connection.
        self._opening: asyncio.Task[None] | None = None
        self._closing: asyncio.Task[None] | None = None
        self._stopped = False  # a deliberate close, until the next open
        self.close_count = 0

    # ---- What the outside asks ----

    @property
    def connected(self) -> bool:
        """Return whether the handshake completed and the socket still lives."""
        return self._authenticated

    @property
    def initialized(self) -> bool:
        """Return whether the charger has sent its full state once."""
        return self._initialized

    # ---- What the message handlers report ----

    def mark_authenticated(self) -> None:
        """Record that the charger accepted the credentials."""
        self._set_authenticated(value=True)

    def _set_authenticated(self, *, value: bool) -> None:
        """
        Move the authenticated state, and the two events that mirror it.

        One place, because there are three that used to flip the flag and a
        waiter for the opposite edge depends on them agreeing (fail() then
        sets the authenticated one again, as a wake-up only).
        """
        lost = self._authenticated and not value
        self._authenticated = value
        if value:
            self._disconnected_event.clear()
            self._authenticated_event.set()
        else:
            self._authenticated_event.clear()
            self._disconnected_event.set()
        if lost and self._on_lost is not None:
            self._on_lost()

    async def wait_disconnected(self) -> None:
        """Wait until the charger is no longer authenticated."""
        await self._disconnected_event.wait()

    def receive_full_status(self, *, partial: bool) -> None:
        """Note one chunk of the full status; the last one completes it."""
        self._streaming_full_status = partial
        if not partial:
            self.mark_initialized()

    def receive_delta_status(self) -> None:
        """
        Note a delta; it completes only firmware that sends no stream.

        A delta can land between the chunks of the first full status (after
        a restart the stream paused ~1 s; deltas come every ~1 s). Counting
        it returned open() mid-stream, and later properties got no entity.
        """
        if not self._streaming_full_status:
            self.mark_initialized()

    def mark_initialized(self) -> None:
        """Record the full snapshot; a stalled socket keeps the backoff growing."""
        self._initialized = True
        self._reconnect_delay = self._reconnect_delay_min
        self._initialized_event.set()

    def fail(self, error: WattpilotError) -> None:
        """Record the refusal, sign out at once and wake open()'s waits."""
        self.fatal_error = error
        self._set_authenticated(value=False)
        self._authenticated_event.set()
        self._initialized_event.set()

    async def reject(self, error: WattpilotError) -> None:
        """Refuse the connection outright: record the reason and drop the socket."""
        self.fail(error)
        if self.socket is not None:
            await self.socket.close()

    # ---- Lifecycle ----

    async def open(self) -> None:
        """Open the socket, start the reader, and wait for a usable state."""
        # Every close in progress, not just the first: one can start as another ends.
        while self._closing is not None and not self._closing.done():
            await asyncio.wait({self._closing})
        self._stopped = False  # not in the attempt, which undid a close
        attempt = self._opening = self._ongoing(self._opening, self._open)
        try:
            # Not shielded: a caller Home Assistant gives up on takes the
            # attempt down with it, socket and reader included.
            await attempt
        except asyncio.CancelledError:
            if _cancelled_by_caller(attempt):
                raise
            msg = "Connection closed while it was being opened"
            raise WattpilotConnectionError(msg) from None

    async def _open(self) -> None:
        had_reader = self.message_loop_task is not None
        try:
            if self.connected:
                await self._finish_initialization()
                return
            # A reader still sitting out its retry backoff owns a socket;
            # replacing it without stopping it left two readers racing.
            if had_reader:
                await self._close()
            await self._open_socket()
        except BaseException:
            # That reader was the one retrying; failed, timed out or cancelled,
            # nothing reached the charger again.
            if had_reader:
                self.resume_reconnecting()
            raise

    async def _finish_initialization(self) -> None:
        if not self._initialized:
            async with self._cleanup_on_failure():
                await self._wait_for(
                    "property initialization",
                    self._initialized_event,
                    self.init_timeout,
                )

    async def _dial(self) -> websockets.asyncio.client.ClientConnection:
        """Connect straight to the charger: it is on the LAN, never behind a proxy."""
        return await websockets.asyncio.client.connect(self._url, proxy=None)

    async def _open_socket(self) -> None:
        self.begin()
        self.socket = await self._dial()
        self.message_loop_task = asyncio.create_task(self._message_loop())

        async with self._cleanup_on_failure():
            await self._wait_for(
                "authentication", self._authenticated_event, self.connect_timeout
            )
            await self._wait_for(
                "property initialization",
                self._initialized_event,
                self.init_timeout,
            )

    def resume_reconnecting(self) -> None:
        """Restart the reconnect loop after a failed attempt -- not after a refusal."""
        # Nor after a close: an unload in a firmware wait was overridden.
        final = getattr(self.fatal_error, "final", False)
        if self._stopped or final or self._reader_owned():
            return
        if self._auto_reconnect:
            self.message_loop_task = asyncio.create_task(self._message_loop())

    def _reader_owned(self) -> bool:
        """Whether a reader runs, or an open elsewhere is about to start one."""
        if self.message_loop_task is not None:
            return True
        opening = self._opening
        return (
            opening is not None
            and not opening.done()
            and opening is not asyncio.current_task()
        )

    def begin(self) -> None:
        """
        Reset everything that belongs to a single connection.

        Every path that opens a socket comes through here; carrying the
        initialized flag over let open() return before the new snapshot.
        The property cache is deliberately kept: clearing it would blank
        every entity for the length of the outage.
        """
        self._cancel_readiness_guard()
        self._initialized = False
        self._streaming_full_status = False
        self._skipped.clear()
        self._initialized_event.clear()
        self._authenticated_event.clear()
        self.fatal_error = None
        # An automatic reconnect never passes through close(), so this is the
        # only place that answers commands sent on the socket that just went
        # away.
        self._on_reset("Connection closed")

    async def close(self) -> None:
        """Stop the reader and close the socket, however either of them ended."""
        # Visible before anything is awaited: while it cancelled the pending
        # attempt unannounced, a new open() started and was torn down.
        self._stopped = True
        self.close_count += 1
        self._closing = self._ongoing(self._closing, self._cancel_and_close)
        await asyncio.shield(self._closing)

    async def _cancel_and_close(self) -> None:
        if self._opening is not None:
            self._opening.cancel()
            await asyncio.wait({self._opening})
        await self._close()

    def _ongoing(
        self,
        task: asyncio.Task[None] | None,
        start: Callable[[], Coroutine[Any, Any, None]],
    ) -> asyncio.Task[None]:
        # Done is not ongoing: _forget runs as a callback, a step later, and
        # a caller in that gap would inherit a finished transition's result.
        if task is not None and not task.done():
            return task
        task = asyncio.create_task(start())
        task.add_done_callback(self._forget)
        return task

    def _forget(self, task: asyncio.Task[None]) -> None:
        if self._opening is task:
            self._opening = None
        if self._closing is task:
            self._closing = None

    async def _close(self) -> None:
        self._cancel_readiness_guard()
        task = self.message_loop_task
        self.message_loop_task = None
        try:
            if task is not None:
                task.cancel()
                # wait(), not await: catching the reader's cancellation also
                # swallowed a close aimed at the caller.
                await asyncio.wait({task})
                if not task.cancelled() and (err := task.exception()) is not None:
                    # A failed loop re-raised here, before the socket closed.
                    # No traceback: it can quote the address.
                    _LOGGER.debug("Message loop ended: %s", describe_error(err))
        finally:
            # Reset even when close() raises, or `connected` stays True with
            # the reader already cancelled.
            try:
                if self.socket is not None:
                    await self.socket.close()
            finally:
                self.socket = None
                self._set_authenticated(value=False)
                self._initialized_event.clear()
                self._on_reset("Connection closed")

    async def send(self, payload: str) -> None:
        """Write one frame, or say plainly that there is nowhere to write it."""
        if self.socket is None:
            msg = "Not connected"
            raise WattpilotConnectionError(msg)
        await self.socket.send(payload)

    async def _wait_for(self, what: str, event: asyncio.Event, seconds: float) -> None:
        """Wait for a milestone, naming it if it never arrives; a refusal ends it."""
        try:
            await asyncio.wait_for(event.wait(), seconds)
        except TimeoutError as exc:
            msg = f"Timeout waiting for {what}"
            raise WattpilotConnectionError(msg) from exc
        if self.fatal_error is not None:
            raise self.fatal_error

    def _cancel_readiness_guard(self) -> None:
        """Stop watching a connection that is being replaced or torn down."""
        if self._readiness_guard is not None:
            self._readiness_guard.cancel()
            self._readiness_guard = None

    async def _guard_readiness(self) -> None:
        """
        Give up on a reconnected socket that never finishes the handshake.

        After an automatic reconnect the reader is this very loop, so waiting
        inline as open() does would deadlock. Watching from the side, closing
        the socket ends the frame iteration and the loop tries again.
        """
        try:
            await asyncio.wait_for(
                self._initialized_event.wait(),
                self.connect_timeout + self.init_timeout,
            )
        except TimeoutError:
            _LOGGER.debug("Reconnected socket never became ready; closing it")
            if self.socket is not None:
                await self.socket.close()

    @contextlib.asynccontextmanager
    async def _cleanup_on_failure(self) -> AsyncIterator[None]:
        """
        Hand back socket and message loop however the block ends badly.

        BaseException, not Exception: Home Assistant cancels a setup that
        takes too long, and CancelledError is not an Exception -- the
        narrower catch left both running behind it.
        """
        try:
            yield
        except BaseException:
            await self._close()
            raise

    # ---- Reader ----

    async def _read_frames(self) -> None:
        """Dispatch frames until the socket ends the iteration."""
        if self.socket is None:
            return
        async for frame in self.socket:
            if self.fatal_error is not None:
                # Frames buffered before a refusal were still applied: the
                # wrong device's amp reached the cache.
                _LOGGER.debug("Dropping a frame that arrived after the refusal")
                break
            try:
                raw = frame.decode("utf-8") if isinstance(frame, bytes) else frame
                await self._handle_frame(raw)
            except Exception as exc:  # noqa: BLE001 -- one frame, not the connection
                # A failing frame (bad JSON, not UTF-8, nested past the recursion
                # limit) ended the reader; connection errors end the loop itself.
                self.skip(f"a frame ({len(frame)} bytes)", exc)

    def skip(self, subject: str, error: Exception) -> None:
        """Warn once per connection and cause: a defect can break every frame."""
        cause = f"{type(error).__name__} at {where_raised(error)}"
        level = logging.DEBUG if cause in self._skipped else logging.WARNING
        self._skipped.add(cause)
        _LOGGER.log(level, "Skipping %s: %s", subject, cause)

    async def _message_loop(self) -> None:
        # Started without a socket (resume_reconnecting), it begins in its backoff.
        self._reconnect_delay = self._reconnect_delay_min
        try:
            while True:
                try:
                    await self._read_frames()
                except websockets.exceptions.ConnectionClosed:
                    _LOGGER.debug("WebSocket connection closed")

                self._set_authenticated(value=False)

                if not self._auto_reconnect:
                    break

                # Retrying a final refusal would loop forever.
                if getattr(self.fatal_error, "final", False):
                    _LOGGER.debug("Not reconnecting: %s", self.fatal_error)
                    break

                delay = self._reconnect_delay
                _LOGGER.debug("Reconnecting in %.0fs...", delay)
                await asyncio.sleep(delay)
                self._reconnect_delay = min(delay * 2, self._reconnect_delay_max)
                try:
                    self.begin()
                    self.socket = await self._dial()
                    self._readiness_guard = asyncio.create_task(self._guard_readiness())
                except (OSError, websockets.exceptions.WebSocketException) as exc:
                    # Once per cycle while the charger is away: DEBUG, not WARNING.
                    _LOGGER.debug("Reconnect failed: %s", describe_error(exc))
        finally:
            self._set_authenticated(value=False)
