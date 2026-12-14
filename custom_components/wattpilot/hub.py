"""
Connection hub: owns the charger client, dispatches push updates.

The ONLY module in this package allowed to import the client in api/
(architecture guard). Everything device-facing funnels through here.
"""

from __future__ import annotations

import logging
from datetime import datetime, time, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
    HomeAssistantError,
)
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from websockets.exceptions import WebSocketException

from .api import (
    AuthenticationError,
    DeviceIdentityError,
    Wattpilot,
    WattpilotError,
    describe_error,
)
from .api import mask_serial as mask_serial  # noqa: PLC0414 -- for __init__
from .const import DOMAIN, signal_availability, signal_property

_LOGGER = logging.getLogger(__name__)

_AVAILABILITY_CHECK_INTERVAL = timedelta(seconds=30)
# The client's own errors, raw websockets errors it does not wrap, and socket
# failures. A write the charger refused (CommandError) lands here too: either
# way the action did not take effect. Raised `from None`: a setup traceback
# shows the cause, and a refused connect quotes the address.
_WRITE_ERRORS = (WattpilotError, WebSocketException, OSError)
_REFUSAL_ISSUES = ("wrong_charger", "charger_refused")  # also translation keys

type WattpilotConfigEntry = ConfigEntry[WattpilotHub]


class WattpilotHub:
    """One hub per config entry; fans device pushes out via dispatcher."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        charger: Wattpilot,
        update_interval: timedelta = timedelta(0),
        name: str | None = None,
    ) -> None:
        """Wrap an already-constructed client; see create_local for the usual path."""
        self._hass = hass
        self._name = name
        self._entry_id = entry_id
        self.charger = charger
        self._update_interval = update_interval
        self._last_available: bool | None = None
        self._unsubscribe_properties: CALLBACK_TYPE | None = None
        self._cancel_timer: CALLBACK_TYPE | None = None
        self._pending: dict[str, Any] = {}
        self._cancel_flush: CALLBACK_TYPE | None = None
        # Set by async_disconnect, cleared by async_connect: see `available`.
        self._torn_down = False
        # Set once by async_shutdown: an unloaded hub never comes back.
        self._retired = False
        self.installing_firmware = False

    @classmethod
    def create_local(  # noqa: PLR0913 -- one per piece of the entry it is built from
        cls,
        hass: HomeAssistant,
        entry_id: str,
        host: str,
        password: str,
        update_interval: timedelta = timedelta(0),
        *,
        serial: str | None = None,
        name: str | None = None,
    ) -> WattpilotHub:
        """Build a hub; a known serial is checked before the password is sent."""
        charger = Wattpilot(host=host, password=password, serial=serial)
        return cls(hass, entry_id, charger, update_interval, name)

    # ---- lifecycle ----

    async def async_connect(self) -> None:
        """Connect and authenticate; translate errors for config entry setup."""
        self._torn_down = False
        try:
            await self.charger.connect()
        except DeviceIdentityError as err:
            raise ConfigEntryError(
                translation_domain=DOMAIN,
                translation_key="wrong_charger",
                # Home Assistant logs this message as well.
                translation_placeholders={
                    "expected": mask_serial(self.serial),
                    "found": mask_serial(err.found),
                },
            ) from err
        except AuthenticationError as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN,
                translation_key="authentication_failed",
                translation_placeholders={"error": describe_error(err)},
            ) from err
        except _WRITE_ERRORS as err:
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN,
                translation_key="cannot_connect",
                translation_placeholders={"error": describe_error(err)},
            ) from None
        self._update_availability(available=True)

    def start_dispatch(self) -> None:
        """
        Start forwarding property pushes and watching availability.

        Call after async_connect. During setup this runs BEFORE the platforms
        are forwarded, on purpose: an entity subscribes before it reads its
        initial value, so starting early cannot lose a push, while starting
        late loses any push that lands between an entity's read and this call
        (see async_setup_entry). Idempotent: reconnect_charger calls it again.
        """
        if self._unsubscribe_properties is not None:
            return
        stop_properties = self.charger.on_property_change(self._handle_property_change)
        stop_lost = self.charger.on_connection_lost(self._handle_connection_lost)

        def unsubscribe() -> None:
            stop_properties()
            stop_lost()

        self._unsubscribe_properties = unsubscribe
        # cancel_on_shutdown: a self-check, not device state -- it must not
        # outlive Home Assistant if async_shutdown is ever skipped on the way.
        self._cancel_timer = async_track_time_interval(
            self._hass,
            self._check_availability,
            _AVAILABILITY_CHECK_INTERVAL,
            cancel_on_shutdown=True,
        )
        if self._update_interval:
            self._cancel_flush = async_track_time_interval(
                self._hass,
                self._flush_pending,
                self._update_interval,
                cancel_on_shutdown=True,
            )

    async def async_reconnect(self) -> None:
        """
        Re-establish the connection without missing the charger's replay.

        Subscribing before connecting is the whole point. The client pushes
        its complete property snapshot the moment the socket is up, and that
        burst is the only chance to learn what moved while nobody was
        listening. Connect first and it lands on an empty callback list, so
        anything that changed during the outage stays stale until the device
        happens to send it again -- for a rarely changing property, never.

        The opposite order is right during setup, where the entities do not
        exist yet; that is why neither caller assembles this itself.
        """
        if self._retired:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="entry_unloaded"
            )
        self.start_dispatch()
        try:
            await self.async_connect()
        except BaseException:
            # After disconnect_charger no reader is left to retry, and a charger
            # out of reach at this moment stayed unavailable for good. Does
            # nothing after a refusal or a shutdown.
            self.charger.resume_reconnecting()
            raise

    async def async_shutdown(self) -> None:
        """
        Close for good: unload, failed setup, a config-flow probe, HA stop.

        A reconnect under way loses its attempt to the close, a later one is
        refused. A failure to close is only logged: no caller can act on it,
        and a failed unload kept the entry from reloading until a restart.
        """
        self._retired = True
        self._clear_refusals()  # this hub's connection; a new setup finds out afresh
        try:
            await self.async_disconnect()
        except HomeAssistantError:
            _LOGGER.debug("Ignoring error while closing for good", exc_info=True)

    async def async_disconnect(self) -> None:
        """
        Stop dispatching and close the connection; a reconnect may follow.

        Callbacks go first, so that a failed close cannot leave them half alive.
        """
        self._torn_down = True
        if self._unsubscribe_properties is not None:
            self._unsubscribe_properties()
            self._unsubscribe_properties = None
        if self._cancel_timer is not None:
            self._cancel_timer()
            self._cancel_timer = None
        if self._cancel_flush is not None:
            self._cancel_flush()
            self._cancel_flush = None
        # Drop whatever was buffered: flushing stale values on the way out
        # would only contradict the unavailable state set below.
        self._pending.clear()
        try:
            await self.charger.disconnect()
        except _WRITE_ERRORS as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="disconnect_failed",
                translation_placeholders={"error": describe_error(err)},
            ) from None
        finally:
            # Not optional, a failed disconnect included: subscription and timer
            # are gone, so nothing else will write entity state, and every
            # sensor would keep its last reading for good. expected=True: a
            # deliberate teardown, not a fault.
            self._update_availability(available=False, expected=True)

    # ---- state ----

    @property
    def serial(self) -> str:
        """Return the charger's serial number."""
        return self.charger.serial

    @property
    def firmware(self) -> str | None:
        """Return the charger's firmware version, if known."""
        return self.charger.firmware

    @property
    def variant(self) -> object:
        """Return the charger's hardware variant (11 kW / 22 kW)."""
        return self.charger.variant

    @property
    def manufacturer(self) -> str:
        """Return the charger's manufacturer name."""
        return self.charger.manufacturer

    @property
    def model(self) -> str | None:
        """Return the charger's model name, if known."""
        return self.charger.model

    @property
    def name(self) -> str:
        """Return the device name: the entry's, or for older entries the host name."""
        return self._name or self.charger.name

    @property
    def available(self) -> bool:
        """Return whether the charger is currently reachable."""
        # Not the client's flag alone: once this hub has torn itself down no
        # update reaches an entity again. Nor before the full status -- unless
        # no outage was seen: a reconnect between two checks replays it into
        # entities still shown, and they flapped.
        return (
            not self._torn_down
            and bool(self.charger.connected)
            and (
                bool(self.charger.properties_initialized)
                or self._last_available is True
            )
        )

    @property
    def properties(self) -> dict[str, Any]:
        """Return the last known value of every charger property."""
        return self.charger.all_properties

    def get_property(self, key: str, default: Any = None) -> Any:  # noqa: ANN401
        """Return one charger property, or default if not seen yet."""
        return self.charger.get_property(key, default)

    # ---- push handling ----

    @callback
    def _handle_property_change(self, key: str, value: Any) -> None:  # noqa: ANN401
        if self._update_interval:
            # Held until the next flush; a newer value for the same key
            # overwrites the buffered one, so only the latest is delivered.
            self._pending[key] = value
        else:
            async_dispatcher_send(
                self._hass, signal_property(self._entry_id, key), value
            )
        # Not buffered: the first push after the full status (the next delta,
        # about a second later) announces a recovery.
        self._update_availability(available=self.available)

    @callback
    def _handle_connection_lost(self) -> None:
        # At once, not at the next check: until then every entity went on
        # showing its last reading as if it were current.
        self._update_availability(available=self.available)

    @callback
    def _flush_pending(self, _now: datetime | None = None) -> None:
        pending, self._pending = self._pending, {}
        for key, value in pending.items():
            async_dispatcher_send(
                self._hass, signal_property(self._entry_id, key), value
            )

    @callback
    def _check_availability(self, _now: datetime) -> None:
        self._update_availability(available=self.available)
        # The client stops for good on a refusal -- retrying would only
        # repeat it -- so the user has to be told, in the way that helps.
        refusal = self.charger.refusal
        if isinstance(refusal, AuthenticationError):
            # Home Assistant starts no second reauth flow while one is open.
            entry = self._hass.config_entries.async_get_entry(self._entry_id)
            if entry is not None:
                entry.async_start_reauth(self._hass)
        elif isinstance(refusal, DeviceIdentityError):
            # Not reauth: a new password would not bring this charger back.
            self._report_refusal("wrong_charger", {"serial": self.serial})
        elif refusal is not None:
            # A sign-in scheme the client does not know.
            self._report_refusal("charger_refused", {"error": describe_error(refusal)})

    def _clear_refusals(self) -> None:
        for kind in _REFUSAL_ISSUES:
            ir.async_delete_issue(self._hass, DOMAIN, f"{kind}_{self._entry_id}")

    def _report_refusal(self, kind: str, placeholders: dict[str, str]) -> None:
        ir.async_create_issue(
            self._hass,
            DOMAIN,
            f"{kind}_{self._entry_id}",
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key=kind,
            translation_placeholders=placeholders,
        )

    @callback
    def _update_availability(self, *, available: bool, expected: bool = False) -> None:
        if available == self._last_available:
            return
        # None means nothing has been claimed about this charger yet, so the
        # first connect is not a recovery and must not be announced as one.
        never_reported = self._last_available is None
        self._last_available = available
        if available:
            self._flush_pending()  # the values before the announcement
            self._clear_refusals()  # a reconnect left them up beside it
        self._log_availability(
            available=available, expected=expected, never_reported=never_reported
        )
        async_dispatcher_send(
            self._hass, signal_availability(self._entry_id), available
        )

    def _log_availability(
        self, *, available: bool, expected: bool, never_reported: bool
    ) -> None:
        if never_reported:
            _LOGGER.debug("Charger %s connected", mask_serial(self.serial))
        elif available:
            _LOGGER.info("Charger %s is back online", mask_serial(self.serial))
        elif expected:
            # A deliberate teardown (unload, HA stop, config-flow probe).
            _LOGGER.debug("Charger %s disconnected", mask_serial(self.serial))
        else:
            # INFO, not WARNING: the quality-scale rule `log-when-unavailable`
            # reserves WARNING for faults the user can act on, and a charger
            # that stopped answering is usually one somebody switched off.
            _LOGGER.info("Charger %s is unavailable", mask_serial(self.serial))

    # ---- writes ----

    async def async_set_property(self, key: str, value: Any) -> None:  # noqa: ANN401
        """Push a single property value to the charger."""
        try:
            await self.charger.set_property(key, value)
        except _WRITE_ERRORS as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="set_failed",
                translation_placeholders={"key": key, "error": describe_error(err)},
            ) from None

    async def async_set_next_trip(self, departure: time) -> None:
        """Set the next scheduled departure time."""
        try:
            await self.charger.set_next_trip(departure)
        except _WRITE_ERRORS as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="next_trip_failed",
                translation_placeholders={"error": describe_error(err)},
            ) from None

    async def async_set_next_trip_energy(self, energy_wh: float) -> None:
        """Set the energy target for the next scheduled trip."""
        # Verified on firmware 42.5: device holds fte=25000 with esk=True, i.e. Wh.
        try:
            await self.charger.set_next_trip_energy(energy_wh)
        except _WRITE_ERRORS as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="next_trip_energy_failed",
                translation_placeholders={"error": describe_error(err)},
            ) from None

    async def async_install_firmware(self, version: str | None) -> None:
        """Trigger a firmware update, or install the latest if version is None."""
        self.installing_firmware = True
        try:
            await self.charger.install_firmware_update(version)
        except _WRITE_ERRORS as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="firmware_update_failed",
                translation_placeholders={"error": describe_error(err)},
            ) from None
        finally:
            self.installing_firmware = False
