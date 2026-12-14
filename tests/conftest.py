"""Shared fixtures. FakeWattpilot mimics the API client's surface we use."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self
from unittest.mock import patch

import pytest

from custom_components.wattpilot import _SerialMask
from custom_components.wattpilot.api import DeviceIdentityError
from custom_components.wattpilot.api.models import is_text

from .deprecations import REPORTS, assert_listening, import_every_module

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(
    no_identifier_reaches_the_log: None,
    no_deprecation_reported: None,
    drop_serial_masks: None,
    enable_custom_integrations: None,
) -> None:
    """
    Allow HA to load custom_components/wattpilot in tests.

    After the log fixtures, which then outlast hass: autouse fixtures are set
    up by name, so the stop of Home Assistant went unchecked.
    """


# Serials and addresses the tests hand out. None may reach a log record
# unmasked, tracebacks included: the static guard was widened three rounds
# running and still missed shapes, so every test now checks the real output.
# Any IPv4 literal, as a list of the tests' addresses
# missed four; 192.0.2.1 is the redaction's stand-in.
IDENTIFIERS = re.compile(
    r"(?<![\d.])(?:123456|654321|999999|111111|222222|333333"
    r"|(?!192\.0\.2\.1(?![\d]))\d{1,3}(?:\.\d{1,3}){3}"
    r"|(?:2001:db8|fe80):[0-9a-f:]*[0-9a-f])(?![\d])"
)
# Entity IDs of a device named after its host name carry the serial: an
# accepted risk for installations from before names were stored.
ENTITY_ID = re.compile(r"\b[a-z_]+\.[a-z0-9_]+")


class _LogLines(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.setFormatter(logging.Formatter("%(name)s: %(message)s"))
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


@pytest.fixture(autouse=True)
def no_identifier_reaches_the_log(request: pytest.FixtureRequest) -> Iterator[None]:
    """Fail a test whose log names a charger; mark the few that must."""
    handler = _LogLines()
    # Home Assistant's setup DEBUG lines too: it logs a setup retry's
    # traceback there.
    loggers = [
        logging.getLogger(name)
        for name in (
            "custom_components.wattpilot",
            "homeassistant.config_entries",
            "homeassistant.setup",
        )
    ]
    levels = [logger.level for logger in loggers]
    for logger in loggers:
        logger.setLevel(logging.DEBUG)
    logging.getLogger().addHandler(handler)
    yield
    logging.getLogger().removeHandler(handler)
    for logger, level in zip(loggers, levels, strict=True):
        logger.setLevel(level)
    if request.node.get_closest_marker("logs_identifiers"):
        return
    leaked = [
        line for line in handler.lines if IDENTIFIERS.search(ENTITY_ID.sub("", line))
    ]
    assert not leaked, f"identifier(s) in the log: {leaked[:3]}"


@pytest.fixture(autouse=True)
def no_deprecation_reported() -> Iterator[None]:
    """
    Fail a test during which Home Assistant reported the integration.

    What arrived before it fails it too: a deprecated constant reports while
    the tests are collected, and the first test of a run -- or of each xdist
    worker -- is where that can still fail something.
    """
    REPORTS.check("before this test, outside any test")
    yield
    REPORTS.check("during this test")


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call() -> Generator[None, object, object]:
    """
    Fail a test that stopped the deprecation check hearing reports.

    Checked right after the test body, while its fixtures still hold:
    caplog puts the levels back at its own teardown.
    """
    result = yield
    assert_listening()
    return result


def pytest_sessionfinish(session: pytest.Session) -> None:
    """
    Fail the run on what no test was there to see.

    Reports after the last test's own check, such as from a session
    fixture torn down with it, and deprecated constants in modules the
    selected tests never imported, or that do not import at all. A run that
    already failed is only told: its exit status says more about what went
    wrong, and nothing is imported over a collection error. Under xdist,
    only the controller's own imports count here.
    """
    would_pass = session.exitstatus in (
        pytest.ExitCode.OK,
        pytest.ExitCode.NO_TESTS_COLLECTED,
    )
    problems = []
    if would_pass:
        try:
            import_every_module()
        except Exception as error:  # noqa: BLE001 -- any import failure fails the run
            problems.append(f"importing the integration failed: {error!r}")
    problems += [record.getMessage() for record in REPORTS.take()]
    for problem in problems:
        sys.stderr.write(f"Home Assistant reported after the last test: {problem}\n")
    if problems and would_pass:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


@pytest.fixture(autouse=True)
def drop_serial_masks() -> Iterator[None]:
    """The mask stays for the process's life; tests start many Home Assistants."""
    yield
    for logger in (
        logging.getLogger("homeassistant.config_entries"),
        logging.getLogger("custom_components.wattpilot"),
    ):
        for log_filter in list(logger.filters):
            if isinstance(log_filter, _SerialMask):
                logger.removeFilter(log_filter)


@pytest.fixture(name="device_properties")
def device_properties_fixture() -> dict[str, Any]:
    path = Path(__file__).parent / "fixtures" / "device_properties.json"
    return json.loads(path.read_text(encoding="utf-8"))


def patch_charger(charger: FakeWattpilot) -> Any:
    """Patch the client's constructor to hand out this fake."""
    return patch(
        "custom_components.wattpilot.hub.Wattpilot", side_effect=charger.built_with
    )


class FakeWattpilot:
    """Duck-typed stand-in for custom_components.wattpilot.api.client.Wattpilot."""

    def __init__(self, properties: dict[str, Any] | None = None) -> None:
        self._properties: dict[str, Any] = dict(properties or {})
        self.connected = False
        # The real client's full-status flag; tests of a replay clear it.
        self.properties_initialized = True
        # Why the real client stopped reconnecting for good, if it did.
        self.refusal: Exception | None = None
        # The charger's own serial. `serial` is what the client knows of it:
        # what it was built with, else what it heard, else nothing yet.
        self.device_serial = "123456"
        self._learned_serial = ""
        self.name = "Wattpilot"
        self.manufacturer = "fronius"
        self._firmware: str | None = None
        self.model = "Wattpilot Home 11 J 2.0"
        # Deliberately an int: the real device reports "var" as a number.
        self.variant = 11
        self.connect_error: Exception | None = None
        # The serial the integration built the client with, if any.
        self.expected_serial: str | None = None
        self.set_error: Exception | None = None
        self.disconnect_error: Exception | None = None
        self.disconnect_attempts = 0
        # Raised by every write path except set_property (which has its own
        # hook above), so one test can walk them all.
        self.write_error: Exception | None = None
        self.set_calls: list[tuple[str, Any]] = []
        self.next_trip_calls: list[Any] = []
        self.next_trip_energy_calls: list[float] = []
        self.install_calls: list[str | None] = []
        self.disconnect_count = 0
        self._callbacks: list[Callable[[str, Any], None]] = []
        self._lost_callbacks: list[Callable[[], None]] = []
        self.resume_count = 0

    @property
    def all_properties(self) -> dict[str, Any]:
        """Mirror the real client: a fresh copy per access, not a live view."""
        return dict(self._properties)

    @property
    def serial(self) -> str:
        """Return what the client knows, like the client."""
        return self.expected_serial or self._learned_serial

    @serial.setter
    def serial(self, value: str) -> None:
        self.device_serial = value

    def built_with(
        self, *_args: Any, serial: str | None = None, **_kwargs: Any
    ) -> Self:
        """
        Stand in for the client's constructor, keeping its contract.

        A serial it is given is checked against the charger before the
        password is. A fake that ignored it let a flow pass that built its
        client with the wrong serial.
        """
        self.expected_serial = serial
        self._learned_serial = ""
        return self

    async def connect(self) -> None:
        if self.serial not in ("", self.device_serial):
            msg = "Another charger answered"
            self.refusal = DeviceIdentityError(msg, found=self.device_serial)
            raise self.refusal
        if self.connect_error is not None:
            raise self.connect_error
        self.connected = True
        self._learned_serial = self.device_serial
        # The real client replays the whole property snapshot to its
        # subscribers as soon as the connection is up (_on_full_status ->
        # _update_property -> callbacks). Without that here, a reconnect
        # that registers its callbacks too late looks identical to one that
        # gets it right -- which is how FakeWattpilot hid the blocking-I/O
        # bug once already.
        for key, value in list(self._properties.items()):
            for callback in list(self._callbacks):
                callback(key, value)

    async def disconnect(self) -> None:
        # A real close suspends, and whatever called it runs on meanwhile.
        await asyncio.sleep(0)
        self.disconnect_attempts += 1
        if self.disconnect_error is not None:
            raise self.disconnect_error
        self.connected = False
        self.disconnect_count += 1

    def get_property(self, name: str, default: Any = None) -> Any:
        return self._properties.get(name, default)

    def on_property_change(
        self, callback: Callable[[str, Any], None]
    ) -> Callable[[], None]:
        self._callbacks.append(callback)
        return lambda: self._callbacks.remove(callback)

    def on_connection_lost(self, callback: Callable[[], None]) -> Callable[[], None]:
        self._lost_callbacks.append(callback)
        return lambda: self._lost_callbacks.remove(callback)

    def lose_connection(self) -> None:
        """Drop the connection the way the real client reports it."""
        self.connected = False
        for callback in list(self._lost_callbacks):
            callback()

    def resume_reconnecting(self) -> None:
        self.resume_count += 1

    @property
    def firmware(self) -> str | None:
        """The last usable fwv, as the real client keeps it."""
        reported = self._properties.get("fwv")
        if is_text(reported):
            self._firmware = reported
        return self._firmware

    def push(self, key: str, value: Any) -> None:
        """Test helper: simulate a device push."""
        self._properties[key] = value
        for callback in list(self._callbacks):
            callback(key, value)

    async def set_property(self, key: str, value: Any) -> None:
        if self.set_error is not None:
            raise self.set_error
        self.set_calls.append((key, value))
        self._properties[key] = value

    async def set_next_trip(self, value: Any) -> None:
        self._raise_write_error()
        self.next_trip_calls.append(value)

    async def set_next_trip_energy(self, energy_wh: float) -> None:
        self._raise_write_error()
        self.next_trip_energy_calls.append(energy_wh)

    async def install_firmware_update(self, version: str | None = None) -> None:
        self._raise_write_error()
        self.install_calls.append(version)
        self._properties["fwv"] = version

    def _raise_write_error(self) -> None:
        if self.write_error is not None:
            raise self.write_error


@pytest.fixture(name="fake_charger")
def fake_charger_fixture(device_properties: dict[str, Any]) -> FakeWattpilot:
    return FakeWattpilot(device_properties)
