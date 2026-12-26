"""The config flow and the options flow."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.elro_connects_realtime import config_flow
from custom_components.elro_connects_realtime.const import DOMAIN
from custom_components.elro_connects_realtime.discovery import DiscoveredHub

from .conftest import HUB_ID, FakeK1Hub
from .conftest import entry_for as _entry

FLOW = "custom_components.elro_connects_realtime.config_flow"
FOUND = [DiscoveredHub(host="192.168.1.20", device_id=HUB_ID)]


@pytest.fixture(autouse=True)
def no_setup() -> Iterator[AsyncMock]:
    """Keep a created entry from actually being set up."""
    with patch(
        "custom_components.elro_connects_realtime.async_setup_entry",
        return_value=True,
    ) as mock:
        yield mock


async def _start(hass: HomeAssistant, found: list[DiscoveredHub]) -> dict[str, Any]:
    with patch(f"{FLOW}.async_discover_hubs", return_value=found):
        return dict(
            await hass.config_entries.flow.async_init(
                DOMAIN, context={"source": "user"}
            )
        )


async def test_discovered_hub_is_added_as_k2(hass: HomeAssistant) -> None:
    result = await _start(hass, FOUND)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "pick_hub"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"selected_hub": HUB_ID}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {
        "host": "192.168.1.20",
        "device_id": HUB_ID,
        "protocol": "k2",
        "ctrl_key": "0",
        "app_id": "0",
    }


async def test_manual_entry_can_be_chosen_over_a_discovered_hub(
    hass: HomeAssistant,
) -> None:
    result = await _start(hass, FOUND)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"selected_hub": "manual"}
    )
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "manual"


async def test_configured_hubs_are_left_out_of_the_list(hass: HomeAssistant) -> None:
    _entry("k1").add_to_hass(hass)
    result = await _start(hass, FOUND)
    assert result["step_id"] == "manual"


async def test_no_scan_while_a_k2_hub_may_hold_the_port(hass: HomeAssistant) -> None:
    _entry("k2").add_to_hass(hass)
    with patch(f"{FLOW}.async_discover_hubs", side_effect=AssertionError("scanned")):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
    assert result["step_id"] == "manual"


async def test_manual_entry_with_auto_detection(hass: HomeAssistant) -> None:
    result = await _start(hass, [])
    assert result["step_id"] == "manual"
    with patch(f"{FLOW}.async_detect_protocol", return_value="k2") as detect:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": "192.168.1.20", "device_id": HUB_ID}
        )
    detect.assert_awaited_once_with("192.168.1.20", HUB_ID)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "ELRO Connects Real-time Hub (192.168.1.20)"
    assert result["data"]["protocol"] == "k2"


async def test_manual_k1_entry_probes_the_hub(hass: HomeAssistant) -> None:
    result = await _start(hass, [])
    user_input = {"host": "192.168.1.20", "device_id": HUB_ID, "protocol": "k1"}

    with patch(f"{FLOW}._probe_k1_hub", side_effect=OSError("no route")):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input
        )
    assert result["errors"] == {"base": "cannot_connect"}

    with patch(f"{FLOW}._probe_k1_hub", side_effect=ValueError("surprise")):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input
        )
    assert result["errors"] == {"base": "unknown"}

    with patch(f"{FLOW}._probe_k1_hub") as probe:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input
        )
    probe.assert_called_once_with("192.168.1.20", HUB_ID)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["protocol"] == "k1"


async def test_k1_probe_sends_the_opening_query(
    fake_k1_hub: FakeK1Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config_flow, "DEFAULT_PORT", fake_k1_hub.port)
    monkeypatch.setattr(config_flow, "K1_PROBE_TIMEOUT", 0.2)

    await asyncio.to_thread(config_flow._probe_k1_hub, "127.0.0.1", HUB_ID)
    assert fake_k1_hub.received == [f"IOT_KEY?{HUB_ID}"]

    # A hub that does not answer is accepted too.
    fake_k1_hub.answering = False
    await asyncio.to_thread(config_flow._probe_k1_hub, "127.0.0.1", HUB_ID)
    assert len(fake_k1_hub.received) == 2


async def test_options_flow_stores_the_debug_option(hass: HomeAssistant) -> None:
    entry = _entry("k2")
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "init"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"debug_logging": True}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {"debug_logging": True}
