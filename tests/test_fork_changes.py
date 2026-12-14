"""What this fork changes on purpose, on the real client where it can be."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.exceptions import HomeAssistantError

from custom_components.wattpilot.api.client import Wattpilot
from custom_components.wattpilot.descriptions import SENSOR_DESCRIPTIONS
from custom_components.wattpilot.redaction import sanitize_snapshot

from .scripted_charger import ScriptedCharger, ScriptedEntry, until

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

INTEGRATION = Path(__file__).parent.parent / "custom_components" / "wattpilot"


def _states(hass: HomeAssistant) -> set[str]:
    return {state.state for state in hass.states.async_all("sensor")}


async def test_a_lost_connection_shows_at_once_and_recovers(
    hass: HomeAssistant,
) -> None:
    """Not at the next 30 s check: until then the last reading looked current."""
    charger = ScriptedCharger()
    async with ScriptedEntry(hass, charger, backoff=0.05):
        assert _states(hass) != {STATE_UNAVAILABLE}
        charger.offline = True
        charger.sockets[-1].end()
        assert await until(lambda: _states(hass) == {STATE_UNAVAILABLE}, 0.5)

        charger.offline = False
        assert await until(lambda: len(charger.sockets) > 1)
        assert await until(lambda: charger_is_back(hass, charger))


def charger_is_back(hass: HomeAssistant, charger: ScriptedCharger) -> bool:
    """Push one delta, as a charger does about every second."""
    charger.sockets[-1].put({"type": "deltaStatus", "status": {"amp": 16}})
    return _states(hass) != {STATE_UNAVAILABLE}


async def test_a_failed_reconnect_after_a_disconnect_keeps_trying(
    hass: HomeAssistant,
) -> None:
    """disconnect_charger had stopped the retries, and nothing resumed them."""
    charger = ScriptedCharger()
    async with ScriptedEntry(hass, charger, backoff=0.02) as entry:
        hub = entry.hub
        assert hub is not None
        await hub.async_disconnect()
        charger.offline = True
        with pytest.raises(HomeAssistantError):
            await hub.async_reconnect()

        charger.offline = False
        assert await until(lambda: hub.charger.properties_initialized)


async def test_a_failed_reconnect_does_not_outlive_an_unload(
    hass: HomeAssistant,
) -> None:
    """The retries resumed above must not survive the entry."""
    charger = ScriptedCharger()
    async with ScriptedEntry(hass, charger, backoff=0.02) as entry:
        hub = entry.hub
        assert hub is not None
        await hub.async_disconnect()
        charger.offline = True
        with pytest.raises(HomeAssistantError):
            await hub.async_reconnect()
        await hub.async_shutdown()
        charger.offline = False
        opened = len(charger.sockets)
        assert not await until(lambda: len(charger.sockets) > opened, 0.2)


@pytest.mark.parametrize("spelling", [7, "7", "7sm"])
async def test_an_answer_is_matched_in_every_spelling_of_its_id(spelling: Any) -> None:
    """A signed command travels as "<id>sm"; one answered so timed out."""
    client = Wattpilot("192.0.2.10", "secret")
    client.command_timeout = 0.5
    client._request_id = 6

    async def answer(_payload: str) -> None:
        frame = {"type": "response", "requestId": spelling, "success": True}
        await client._handle_message(json.dumps(frame))

    client._connection.send = answer  # type: ignore[method-assign]
    await client.set_property("frc", 1)


async def test_the_socket_goes_straight_to_the_charger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Never through a proxy from the environment, which cannot reach the LAN."""
    seen: dict[str, Any] = {}

    async def connect(url: str, **options: Any) -> None:
        seen.update(options, url=url)
        raise OSError(113, "No route to host")

    monkeypatch.setattr("websockets.asyncio.client.connect", connect)
    with pytest.raises(OSError, match="No route"):
        await Wattpilot("192.0.2.10", "secret").connect()
    assert seen == {"url": "ws://192.0.2.10/ws", "proxy": None}


def test_the_code_names_no_outside_server() -> None:
    """Fully local: the only address it can build is the configured host's."""
    found = {
        match
        for path in INTEGRATION.rglob("*.py")
        for match in re.findall(r"\b(?:wss?|https?)://[^\s\"'`]+", path.read_text())
    }
    # The address the client builds, and two comments describing it.
    assert found == {"ws://{host}/ws", "ws://<host>/ws,", "ws://user:pass@host)."}


def test_lock_feedback_names_the_faults() -> None:
    """It had the cable-unlock table, and a jammed lock read "Unlocked"."""
    sensor = next(d for d in SENSOR_DESCRIPTIONS if d.charger_key == "ffb")
    assert sensor.enum == {0: "No Problem", 1: "Lock Problem", 2: "Unlock Problem"}


def test_diagnostics_hide_card_numbers_and_a_serial_known_elsewhere() -> None:
    """Both got through on a charger without `cards` or without `sse`."""
    snapshot = {"c0i": "04A1B2C3D4E5F6", "c1i": False, "x": "Wattpilot-91234567"}
    cleaned = sanitize_snapshot(snapshot, serial="91234567")
    assert cleaned == {"c0i": True, "c1i": False, "x": "Wattpilot-123456"}
