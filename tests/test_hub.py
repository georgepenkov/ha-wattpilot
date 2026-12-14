"""Hub behavior: error mapping, per-property dispatch, availability."""

from __future__ import annotations

import asyncio
import errno
import logging
from datetime import time, timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
)
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.util import dt as dt_util
from websockets.exceptions import WebSocketException

from custom_components.wattpilot.api import AuthenticationError, WattpilotError
from custom_components.wattpilot.api.exceptions import CommandError
from custom_components.wattpilot.const import (
    DOMAIN,
    signal_availability,
    signal_property,
)
from custom_components.wattpilot.hub import WattpilotHub

from .ha_helpers import async_fire_time_changed

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from .conftest import FakeWattpilot

ENTRY_ID = "entry1"


def assert_translated(
    raised: pytest.ExceptionInfo[HomeAssistantError],
    translation_key: str,
    /,
    **placeholders: str,
) -> None:
    """What a user reads: the translation key, and what fills it in."""
    assert raised.value.translation_domain == DOMAIN
    assert raised.value.translation_key == translation_key
    assert raised.value.translation_placeholders == placeholders


def make_hub(
    hass: HomeAssistant,
    charger: FakeWattpilot,
    update_interval: timedelta = timedelta(0),
) -> WattpilotHub:
    return WattpilotHub(hass, ENTRY_ID, charger, update_interval)  # type: ignore[arg-type]


async def test_first_connect_is_not_announced_as_a_recovery(
    hass: HomeAssistant,
    fake_charger: FakeWattpilot,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    A charger that has only just been set up was never away.

    Availability now runs through one method for connect, disconnect and the
    periodic check, so the first connect passes through the same code that
    reports a recovery. It has to tell the two apart by `_last_available`
    still being None -- which is exactly what makes that initial value
    load-bearing rather than a formality.
    """
    hub = make_hub(hass, fake_charger)
    with caplog.at_level(logging.DEBUG):
        await hub.async_connect()
    messages = [record.getMessage() for record in caplog.records]
    assert "Charger ****56 is back online" not in messages
    assert "Charger ****56 connected" in messages


async def test_create_local_builds_client_with_host_and_password(
    hass: HomeAssistant,
) -> None:
    """The credentials the config entry holds must reach the client verbatim."""
    with patch("custom_components.wattpilot.hub.Wattpilot") as client:
        hub = WattpilotHub.create_local(hass, ENTRY_ID, "192.168.1.50", "secret")
    assert client.call_args.args == ()
    assert client.call_args.kwargs == {
        "host": "192.168.1.50",
        "password": "secret",
        "serial": None,
    }
    # Not cosmetic: every dispatcher signal is namespaced by this id, so a
    # wrong one silently detaches every entity from its pushes.
    assert hub._entry_id == ENTRY_ID


# The message matters as much as the exception type: it is what Home Assistant
# shows the user on the config entry, and a bare "None" there is useless.
async def test_connect_maps_auth_error(
    hass: HomeAssistant, fake_charger: FakeWattpilot
) -> None:
    fake_charger.connect_error = AuthenticationError("wrong password")
    hub = make_hub(hass, fake_charger)
    with pytest.raises(ConfigEntryAuthFailed) as raised:
        await hub.async_connect()
    assert_translated(raised, "authentication_failed", error="wrong password")


async def test_connect_maps_connection_error(
    hass: HomeAssistant, fake_charger: FakeWattpilot
) -> None:
    """Home Assistant logs this error on every setup retry, and a refused
    connect's own text quotes the charger's address and port."""
    fake_charger.connect_error = OSError(
        errno.ECONNREFUSED, "Connect call failed ('192.0.2.77', 80)"
    )
    hub = make_hub(hass, fake_charger)
    with pytest.raises(ConfigEntryNotReady) as raised:
        await hub.async_connect()
    assert_translated(
        raised, "cannot_connect", error="ConnectionRefusedError (ECONNREFUSED)"
    )


async def test_connect_maps_wattpilot_error(
    hass: HomeAssistant, fake_charger: FakeWattpilot
) -> None:
    fake_charger.connect_error = WattpilotError("boom")
    hub = make_hub(hass, fake_charger)
    with pytest.raises(ConfigEntryNotReady) as raised:
        await hub.async_connect()
    assert_translated(raised, "cannot_connect", error="boom")


async def test_connect_marks_available_so_first_push_is_no_transition(
    hass: HomeAssistant, fake_charger: FakeWattpilot
) -> None:
    """A successful connect already establishes availability.

    Without that, the very first property push would look like an
    unavailable -> available transition and fire a spurious signal."""
    hub = make_hub(hass, fake_charger)
    await hub.async_connect()
    hub.start_dispatch()
    events: list[bool] = []

    @callback
    def _collect(available: bool) -> None:  # noqa: FBT001 -- dispatcher callback arg
        events.append(available)

    async_dispatcher_connect(hass, signal_availability(ENTRY_ID), _collect)
    fake_charger.push("amp", 16)
    await hass.async_block_till_done()
    assert events == []


async def test_get_property_returns_default_for_unknown_key(
    hass: HomeAssistant, fake_charger: FakeWattpilot
) -> None:
    hub = make_hub(hass, fake_charger)
    assert hub.get_property("no_such_key", "fallback") == "fallback"
    assert hub.get_property("no_such_key") is None


async def test_property_push_dispatches_to_exact_signal(
    hass: HomeAssistant, fake_charger: FakeWattpilot
) -> None:
    hub = make_hub(hass, fake_charger)
    await hub.async_connect()
    hub.start_dispatch()
    received: dict[str, list[Any]] = {"amp": [], "eto": []}
    for key in received:  # noqa: PLC0206 -- key drives two things, not just values

        @callback
        def _collect(value: Any, key: str = key) -> None:
            received[key].append(value)

        async_dispatcher_connect(hass, signal_property(ENTRY_ID, key), _collect)
    fake_charger.push("amp", 16)
    await hass.async_block_till_done()
    assert received == {"amp": [16], "eto": []}


async def test_availability_transitions_fire_once(
    hass: HomeAssistant, fake_charger: FakeWattpilot
) -> None:
    hub = make_hub(hass, fake_charger)
    await hub.async_connect()
    hub.start_dispatch()
    events: list[bool] = []

    @callback
    def _collect(available: bool) -> None:  # noqa: FBT001 -- dispatcher callback arg
        events.append(available)

    async_dispatcher_connect(hass, signal_availability(ENTRY_ID), _collect)

    # Connection drops silently -> the 30s interval check must notice, once.
    fake_charger.connected = False
    for _ in range(3):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
        await hass.async_block_till_done()
    assert events == [False]

    # A property push while reconnected must flip it back immediately.
    fake_charger.connected = True
    fake_charger.push("amp", 10)
    await hass.async_block_till_done()
    assert events == [False, True]


async def test_set_property_maps_errors(
    hass: HomeAssistant, fake_charger: FakeWattpilot
) -> None:
    hub = make_hub(hass, fake_charger)
    await hub.async_connect()
    fake_charger.set_error = ConnectionError("socket closed")
    with pytest.raises(HomeAssistantError) as raised:
        await hub.async_set_property("amp", 16)
    assert_translated(raised, "set_failed", key="amp", error="ConnectionError")


async def test_set_property_maps_websocket_error(
    hass: HomeAssistant, fake_charger: FakeWattpilot
) -> None:
    hub = make_hub(hass, fake_charger)
    await hub.async_connect()
    fake_charger.set_error = WebSocketException("closed")
    with pytest.raises(HomeAssistantError) as raised:
        await hub.async_set_property("amp", 16)
    assert_translated(raised, "set_failed", key="amp", error="WebSocketException")


@pytest.mark.parametrize(
    ("write", "key"),
    [
        (lambda hub: hub.async_set_next_trip(time(7, 30)), "next_trip_failed"),
        (
            lambda hub: hub.async_set_next_trip_energy(25000),
            "next_trip_energy_failed",
        ),
        (lambda hub: hub.async_install_firmware("42.6"), "firmware_update_failed"),
    ],
    ids=["next_trip", "next_trip_energy", "firmware"],
)
async def test_write_errors_surface_with_their_cause(
    hass: HomeAssistant,
    fake_charger: FakeWattpilot,
    write: Callable[[WattpilotHub], Awaitable[object]],
    key: str,
) -> None:
    """Every write path must name what failed and why, not just raise."""
    hub = make_hub(hass, fake_charger)
    await hub.async_connect()
    fake_charger.write_error = ConnectionError("socket closed")
    with pytest.raises(HomeAssistantError) as raised:
        await write(hub)
    assert_translated(raised, key, error="ConnectionError")


async def test_shutdown_disconnects_and_stops_dispatch(
    hass: HomeAssistant, fake_charger: FakeWattpilot
) -> None:
    hub = make_hub(hass, fake_charger)
    await hub.async_connect()
    hub.start_dispatch()
    await hub.async_shutdown()
    assert fake_charger.disconnect_count == 1
    assert fake_charger._callbacks == []


async def test_disconnect_maps_disconnect_error_and_still_clears_callbacks(
    hass: HomeAssistant, fake_charger: FakeWattpilot
) -> None:
    """A failing disconnect must surface as HomeAssistantError, but the
    hub's handle cleanup (unsubscribe, cancel timer) must already have
    happened -- a failed disconnect must not leave the hub half-alive.
    Shutting down for good logs the error instead (test_init)."""
    hub = make_hub(hass, fake_charger)
    await hub.async_connect()
    hub.start_dispatch()
    fake_charger.disconnect_error = ConnectionError("socket closed")
    with pytest.raises(HomeAssistantError) as raised:
        await hub.async_disconnect()
    assert_translated(raised, "disconnect_failed", error="ConnectionError")
    assert fake_charger._callbacks == []
    assert hub._unsubscribe_properties is None
    assert hub._cancel_timer is None


async def test_start_dispatch_is_idempotent(
    hass: HomeAssistant, fake_charger: FakeWattpilot
) -> None:
    """reconnect_charger calls start_dispatch again; no duplicate callbacks."""
    hub = make_hub(hass, fake_charger)
    await hub.async_connect()
    hub.start_dispatch()
    hub.start_dispatch()
    assert len(fake_charger._callbacks) == 1


# Frozen clock: the interval runs on the event loop's real time, and a
# machine stalled for 5 s let its flush land between push and check.
@pytest.mark.usefixtures("freezer")
async def test_update_interval_coalesces_pushes_into_one_latest_value(
    hass: HomeAssistant, fake_charger: FakeWattpilot
) -> None:
    """
    With an interval set, a burst of pushes is held and delivered as a
    single latest value when the interval elapses -- at most one update per
    property per interval, which is the whole point of the setting.
    """
    hub = make_hub(hass, fake_charger, timedelta(seconds=5))
    await hub.async_connect()
    hub.start_dispatch()
    received: list[Any] = []

    @callback
    def _collect(value: Any) -> None:
        received.append(value)

    async_dispatcher_connect(hass, signal_property(ENTRY_ID, "amp"), _collect)

    fake_charger.push("amp", 6)
    fake_charger.push("amp", 10)
    fake_charger.push("amp", 16)
    await hass.async_block_till_done()
    assert received == []  # held, not dispatched yet

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=6))
    await hass.async_block_till_done()
    assert received == [16]  # only the latest, exactly once


async def test_zero_update_interval_dispatches_immediately(
    hass: HomeAssistant, fake_charger: FakeWattpilot
) -> None:
    """Interval 0 is the pass-through default: no buffering, no timer."""
    hub = make_hub(hass, fake_charger, timedelta(0))
    await hub.async_connect()
    hub.start_dispatch()
    received: list[Any] = []

    @callback
    def _collect(value: Any) -> None:
        received.append(value)

    async_dispatcher_connect(hass, signal_property(ENTRY_ID, "amp"), _collect)
    fake_charger.push("amp", 16)
    await hass.async_block_till_done()
    assert received == [16]
    assert hub._cancel_flush is None  # no flush timer when not throttling


async def test_availability_is_not_delayed_by_the_update_interval(
    hass: HomeAssistant, fake_charger: FakeWattpilot
) -> None:
    """
    A dropped connection must show at once, not up to an interval later.

    The value buffer holds property pushes; availability must skip it, or a
    dead charger would keep displaying live-looking readings until the next
    flush.
    """
    hub = make_hub(hass, fake_charger, timedelta(seconds=5))
    await hub.async_connect()
    hub.start_dispatch()
    events: list[bool] = []

    @callback
    def _collect(available: bool) -> None:  # noqa: FBT001 -- dispatcher callback arg
        events.append(available)

    async_dispatcher_connect(hass, signal_availability(ENTRY_ID), _collect)
    fake_charger.connected = False
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    await hass.async_block_till_done()
    assert events == [False]


async def test_a_reconnect_during_shutdown_does_not_revive_the_hub(
    hass: HomeAssistant, fake_charger: FakeWattpilot
) -> None:
    """Shutdown unregisters first and then waits for the disconnect. A
    reconnect in that window registered callbacks and timers again and
    cleared the torn-down flag; shutdown then returned with a hub live
    behind an entry that was being unloaded."""
    hub = make_hub(hass, fake_charger, timedelta(seconds=5))
    await hub.async_connect()
    hub.start_dispatch()
    release = asyncio.Event()
    disconnect = fake_charger.disconnect

    async def slow_disconnect() -> None:
        await release.wait()
        await disconnect()

    fake_charger.disconnect = slow_disconnect  # type: ignore[method-assign]
    shutting_down = asyncio.create_task(hub.async_shutdown())
    await asyncio.sleep(0)

    with pytest.raises(HomeAssistantError) as refused:
        await hub.async_reconnect()
    # Translated, like every error this integration shows a user.
    assert refused.value.translation_domain == DOMAIN
    assert refused.value.translation_key == "entry_unloaded"
    release.set()
    await shutting_down

    assert fake_charger._callbacks == [], "a push callback outlived shutdown"
    assert hub._cancel_timer is None
    assert hub._cancel_flush is None
    assert not hub.available


async def test_shutdown_announces_unavailable_as_a_boolean(
    hass: HomeAssistant, fake_charger: FakeWattpilot
) -> None:
    """The availability signal carries a bool, and shutdown carries False.

    Not decoration: the value is also what decides whether the *next* connect
    counts as a recovery. Sending None instead would leave the hub having
    claimed nothing, so a reconnect would be announced as a first connect.
    The mutation that does exactly that survived every test until this one
    (see scripts/equivalent-mutants.txt for the entry this replaced).
    """
    hub = make_hub(hass, fake_charger, timedelta(seconds=5))
    await hub.async_connect()
    hub.start_dispatch()
    events: list[object] = []

    @callback
    def _collect(available: object) -> None:
        events.append(available)

    async_dispatcher_connect(hass, signal_availability(ENTRY_ID), _collect)
    await hub.async_shutdown()
    await hass.async_block_till_done()

    assert events == [False]
    assert events[0] is False, "the signal must carry a bool, not a falsy stand-in"


# Frozen clock: the interval runs on the event loop's real time, and a
# machine stalled for 5 s let its flush land between push and check.
@pytest.mark.usefixtures("freezer")
async def test_shutdown_drops_buffered_values(
    hass: HomeAssistant, fake_charger: FakeWattpilot
) -> None:
    """Buffered pushes must not be dispatched to entities after shutdown."""
    hub = make_hub(hass, fake_charger, timedelta(seconds=5))
    await hub.async_connect()
    hub.start_dispatch()
    received: list[Any] = []

    @callback
    def _collect(value: Any) -> None:
        received.append(value)

    async_dispatcher_connect(hass, signal_property(ENTRY_ID, "amp"), _collect)
    fake_charger.push("amp", 16)
    await hub.async_shutdown()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=6))
    await hass.async_block_till_done()
    assert received == []
    assert hub._cancel_flush is None


async def test_deliberate_shutdown_is_not_logged_as_a_warning(
    hass: HomeAssistant,
    fake_charger: FakeWattpilot,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    A normal shutdown (unload, HA stop, config-flow probe) marks the charger
    unavailable -- but that is expected, not a fault. Logging it at WARNING
    turned every clean teardown into a scary line in the log.
    """
    hub = make_hub(hass, fake_charger)
    await hub.async_connect()
    hub.start_dispatch()
    with caplog.at_level(logging.DEBUG):
        await hub.async_shutdown()
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert "Charger ****56 is unavailable" not in warnings
    messages = [r.getMessage() for r in caplog.records]
    assert "Charger ****56 disconnected" in messages


async def test_an_unannounced_drop_is_reported_at_info(
    hass: HomeAssistant,
    fake_charger: FakeWattpilot,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    A charger that stops answering is reported once, at INFO.

    The quality-scale rule `log-when-unavailable` asks for INFO, not WARNING:
    the usual reason is a charger somebody switched off, which is neither the
    user's mistake nor something they can act on. At WARNING every such
    evening puts a red line into the log panel, attributed to this
    integration.
    """
    hub = make_hub(hass, fake_charger)
    await hub.async_connect()
    hub.start_dispatch()
    fake_charger.connected = False
    with caplog.at_level(logging.DEBUG):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
        await hass.async_block_till_done()
    gone = [
        r for r in caplog.records if r.getMessage() == "Charger ****56 is unavailable"
    ]
    assert [r.levelno for r in gone] == [logging.INFO]


async def test_a_failed_disconnect_still_reports_unavailable(
    hass: HomeAssistant, fake_charger: FakeWattpilot
) -> None:
    """`available` used to read the client's `connected`
    flag, which that client clears only after a successful ws.close(). A
    close that raises left the flag True while its message loop was already
    gone -- entities kept claiming a live charger that could never update
    them again.

    The hub owns the answer for its own teardown, whatever the client's flag
    says afterwards.
    """
    hub = WattpilotHub(hass, ENTRY_ID, fake_charger)  # type: ignore[arg-type]
    await hub.async_connect()
    assert hub.available

    fake_charger.disconnect_error = ConnectionError("close failed")
    await hub.async_shutdown()

    assert fake_charger.connected, "precondition: the client's own flag stays set"
    assert not hub.available


async def test_a_refused_write_reaches_the_user_as_an_error(
    hass: HomeAssistant, fake_charger: FakeWattpilot
) -> None:
    """From the outside: the charger refusing a value must fail
    the action, not end quietly. The client raises CommandError for
    that now; the hub has to keep translating it rather than let it escape as
    a library exception."""
    hub = make_hub(hass, fake_charger)
    await hub.async_connect()
    fake_charger.set_error = CommandError("Charger rejected command 1: nope")

    with pytest.raises(HomeAssistantError) as raised:
        await hub.async_set_property("amp", 10)
    assert_translated(
        raised, "set_failed", key="amp", error="Charger rejected command 1: nope"
    )


async def test_a_fresh_hub_does_not_claim_to_be_torn_down(
    hass: HomeAssistant, fake_charger: FakeWattpilot
) -> None:
    """`available` answers from two things: the charger's own flag and
    whether this hub has torn itself down. The second must start false --
    a hub that never tore anything down claiming otherwise would report an
    established charger as unavailable, and only until the next connect."""
    fake_charger.connected = True
    hub = WattpilotHub(hass, ENTRY_ID, fake_charger)  # type: ignore[arg-type]

    assert hub.available


async def test_a_recovery_is_announced_with_the_current_values(
    hass: HomeAssistant, fake_charger: FakeWattpilot
) -> None:
    """The first replayed value announced the recovery, so every entity
    showed its reading from before the outage -- charging, 11 kW -- until the
    next flush, and `to: charging` automations fired on stale data. The
    announcement now waits for the full status and comes after its values."""
    hub = make_hub(hass, fake_charger, update_interval=timedelta(seconds=5))
    await hub.async_connect()
    hub.start_dispatch()
    events: list[tuple[str, Any]] = []
    async_dispatcher_connect(
        hass,
        signal_availability(ENTRY_ID),
        callback(lambda a: events.append(("available", a))),
    )
    async_dispatcher_connect(
        hass,
        signal_property(ENTRY_ID, "car"),
        callback(lambda v: events.append(("car", v))),
    )
    start = dt_util.utcnow()
    fake_charger.connected = False
    async_fire_time_changed(hass, start + timedelta(seconds=31))
    await hass.async_block_till_done()
    assert events[-1] == ("available", False)

    fake_charger.connected = True
    fake_charger.properties_initialized = False  # the full status is replaying
    fake_charger.push("car", 1)
    await hass.async_block_till_done()
    assert ("available", True) not in events, "announced before the full status"

    fake_charger.properties_initialized = True
    fake_charger.push("amp", 16)
    await hass.async_block_till_done()
    assert events[-2:] == [("car", 1), ("available", True)]


async def test_a_reconnect_between_two_checks_does_not_flap_the_entities(
    hass: HomeAssistant,
    fake_charger: FakeWattpilot,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The client reconnects within its 5 s backoff, before the 30 s check
    saw it gone. The replay of the full status took every entity through
    unavailable at the moment the charger was back, logged an outage and
    fired `to:` triggers again."""
    caplog.set_level(logging.INFO, logger="custom_components.wattpilot.hub")
    hub = make_hub(hass, fake_charger)
    await hub.async_connect()
    hub.start_dispatch()
    events: list[tuple[str, Any]] = []
    async_dispatcher_connect(
        hass,
        signal_availability(ENTRY_ID),
        callback(lambda a: events.append(("available", a))),
    )

    fake_charger.properties_initialized = False  # reconnected, replaying
    fake_charger.push("car", 2)
    await hass.async_block_till_done()
    assert hub.available, "entities read this live while they write"
    fake_charger.properties_initialized = True
    fake_charger.push("amp", 16)
    await hass.async_block_till_done()

    assert events == []
    # Ours only: asyncio reports a slow callback at WARNING on a busy machine.
    assert not [
        r
        for r in caplog.records
        if r.name.startswith("custom_components.wattpilot")
        and r.levelno >= logging.INFO
    ]


async def test_a_lost_connection_is_shown_without_waiting_for_the_check(
    hass: HomeAssistant, fake_charger: FakeWattpilot
) -> None:
    """No time passes here: the client reports the loss, the hub passes it on,
    and after a teardown nobody is left listening."""
    hub = make_hub(hass, fake_charger)
    await hub.async_connect()
    hub.start_dispatch()
    events: list[bool] = []

    @callback
    def _collect(available: bool) -> None:  # noqa: FBT001 -- the signal's shape
        events.append(available)

    async_dispatcher_connect(
        hass,
        signal_availability(ENTRY_ID),
        _collect,
    )

    fake_charger.lose_connection()
    await hass.async_block_till_done()
    assert events == [False]

    await hub.async_shutdown()
    assert fake_charger._lost_callbacks == []


async def test_a_recovery_is_logged_once_at_info(
    hass: HomeAssistant,
    fake_charger: FakeWattpilot,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The quality-scale rule log-when-unavailable: one line when the charger
    goes, one when it comes back -- the serial masked in both."""
    caplog.set_level(logging.INFO, logger="custom_components.wattpilot.hub")
    hub = make_hub(hass, fake_charger)
    await hub.async_connect()
    hub.start_dispatch()
    start = dt_util.utcnow()
    fake_charger.connected = False
    async_fire_time_changed(hass, start + timedelta(seconds=31))
    await hass.async_block_till_done()
    fake_charger.connected = True
    fake_charger.push("amp", 16)
    fake_charger.push("amp", 15)
    await hass.async_block_till_done()

    back = [
        record
        for record in caplog.records
        if record.name == "custom_components.wattpilot.hub"
        and record.levelno == logging.INFO
        and record.getMessage() == "Charger ****56 is back online"
    ]
    assert len(back) == 1
