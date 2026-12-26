"""The integration set up inside Home Assistant, against fake hubs."""

from __future__ import annotations

import asyncio
import dataclasses
from typing import Any
from unittest.mock import patch

import pytest
from elro_connects_k2_protocol.models import AlarmState, SubDevice, UpdateSource
from elro_connects_k2_protocol.parser import parse_status_record
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.elro_connects_realtime as integration
from custom_components.elro_connects_realtime import k2_hub
from custom_components.elro_connects_realtime.const import DOMAIN
from custom_components.elro_connects_realtime.hub import ElroConnectsHub

from .conftest import HUB_ID, FakeK1Hub

SERVICES = ("test_alarm", "sync_devices", "get_device_names", "remove_stale_devices")


def _state(hass: HomeAssistant, entity_id: str) -> str:
    state = hass.states.get(entity_id)
    assert state is not None, f"{entity_id} does not exist"
    return state.state


def _entry(protocol: str, hub_id: str = HUB_ID) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id=hub_id,
        data={"host": "127.0.0.1", "device_id": hub_id, "protocol": protocol},
    )


@pytest.fixture
def k1_on_fake_port(fake_k1_hub: FakeK1Hub, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point the integration's K1 hub at the fake one instead of port 1025."""
    created: list[ElroConnectsHub] = []

    def factory(host: str, device_id: str) -> ElroConnectsHub:
        created.append(ElroConnectsHub(host, device_id, port=fake_k1_hub.port))
        return created[-1]

    monkeypatch.setattr(integration, "ElroConnectsHub", factory)
    monkeypatch.setattr(integration, "K1_DISCOVERY_SETTLE_SECONDS", 0.1)
    fake_k1_hub.created = created  # type: ignore[attr-defined]


@pytest.mark.usefixtures("k1_on_fake_port")
async def test_k1_entry_lifecycle(hass: HomeAssistant, fake_k1_hub: FakeK1Hub) -> None:
    entry = _entry("k1")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    alarm = hass.states.get("binary_sensor.kitchen_fire_alarm")
    assert alarm is not None and alarm.state == "off"
    assert alarm.attributes["device_id"] == 1
    assert alarm.attributes["battery_level"] == 100
    assert alarm.attributes["state_code"] == "AA"
    assert alarm.attributes["last_seen"].endswith("+00:00")
    assert _state(hass, "binary_sensor.front_door_door_window") == "off"
    assert _state(hass, "sensor.kitchen_battery") == "100"
    assert _state(hass, "sensor.front_door_battery") == "80"

    # The signal sensor exists but is disabled by default.
    registry = er.async_get(hass)
    signal = registry.async_get("sensor.kitchen_signal")
    assert signal is not None and signal.disabled

    # The hub device no longer carries the made-up firmware version.
    hub_device = dr.async_get(hass).async_get_device({(DOMAIN, HUB_ID)})
    assert hub_device is not None and hub_device.sw_version is None

    # A pushed alarm reaches the entity without a poll.
    fake_k1_hub.push({"cmdId": 25, "answer_content": "0000000001"})
    await asyncio.sleep(0.05)
    await hass.async_block_till_done()
    assert _state(hass, "binary_sensor.kitchen_fire_alarm") == "on"

    for service in SERVICES:
        assert hass.services.has_service(DOMAIN, service)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert hass.data[DOMAIN] == {}
    for service in SERVICES:
        assert not hass.services.has_service(DOMAIN, service)
    assert fake_k1_hub.created[0]._transport is None  # type: ignore[attr-defined]


@pytest.mark.usefixtures("k1_on_fake_port")
async def test_k1_services(hass: HomeAssistant, fake_k1_hub: FakeK1Hub) -> None:
    entry = _entry("k1")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    def tests_sent() -> list[int]:
        return [c["device_ID"] for c in fake_k1_hub.commands if c["cmdId"] == 1]

    async def call(service: str, data: dict[str, Any] | None = None) -> None:
        await hass.services.async_call(DOMAIN, service, data or {}, blocking=True)
        await asyncio.sleep(0.05)

    # By sub-device number, as the service has always worked.
    await call("test_alarm", {"device_id": 1})
    assert tests_sent() == [1]

    # By entity, which is what the target in services.yaml sends. This used to
    # be rejected by the schema before it reached the handler.
    await call("test_alarm", {"entity_id": ["binary_sensor.front_door_door_window"]})
    assert tests_sent() == [1, 2]

    # By device, the other thing a target can hold.
    device = dr.async_get(hass).async_get_device(
        {(DOMAIN, f"elro_realtime_{HUB_ID}_1")}
    )
    assert device is not None
    await call("test_alarm", {"device_id": [device.id]})
    assert tests_sent() == [1, 2, 1]

    # Unknown devices are reported, not sent.
    await call("test_alarm", {"device_id": 42})
    await call("test_alarm", {})
    assert tests_sent() == [1, 2, 1]

    # These two take no fields. get_device_names used to declare a required
    # one in services.yaml that its schema then refused.
    names_before = sum(1 for c in fake_k1_hub.commands if c["cmdId"] == 14)
    await call("get_device_names")
    await call("sync_devices")
    assert sum(1 for c in fake_k1_hub.commands if c["cmdId"] == 14) == names_before + 1

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.usefixtures("k1_on_fake_port")
async def test_failed_setup_stops_the_hub(
    hass: HomeAssistant, fake_k1_hub: FakeK1Hub
) -> None:
    """A hub that started must not outlive a setup that then fails."""
    entry = _entry("k1")
    entry.add_to_hass(hass)
    with patch.object(
        integration.ElroConnectsCoordinator,
        "_async_update_data",
        side_effect=integration.UpdateFailed("boom"),
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    hub = fake_k1_hub.created[0]  # type: ignore[attr-defined]
    assert hub._transport is None and hub._watchdog_task is None
    assert hass.data[DOMAIN] == {}

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


class FakeGateway:
    """Stands in for the protocol library's K2Gateway."""

    instances: list[FakeGateway] = []

    def __init__(self, ip: str, device_name: str) -> None:
        self.sync_result: dict[int, SubDevice] = {}
        for record in ("010003405FAA00", "020101305FAA00"):
            device = parse_status_record(record)
            assert device is not None
            self.sync_result[device.sub_id] = device
        self.callbacks: list[Any] = []
        self.activations = 0
        self.max_concurrent_activations = 0
        self._activating = 0
        self.actions: list[tuple[int, str]] = []
        self.connected = False
        FakeGateway.instances.append(self)

    async def connect(self) -> None:
        self.connected = True

    async def disconnect(self) -> None:
        self.connected = False

    async def activate(self) -> bool:
        self.activations += 1
        self._activating += 1
        self.max_concurrent_activations = max(
            self.max_concurrent_activations, self._activating
        )
        await asyncio.sleep(0.02)
        self._activating -= 1
        return True

    async def sync_devices(self) -> dict[int, SubDevice]:
        await asyncio.sleep(0.02)
        return dict(self.sync_result)

    async def sync_device_names(self) -> dict[int, str]:
        return {1: "Hallway"}

    def add_update_callback(self, callback: Any) -> None:
        self.callbacks.append(callback)

    def remove_update_callback(self, callback: Any) -> None:
        self.callbacks.remove(callback)

    @property
    def devices(self) -> dict[int, SubDevice]:
        return dict(self.sync_result)

    def send_device_action(self, sub_id: int, action: str) -> None:
        self.actions.append((sub_id, action))

    def _on_message(self, obj: dict[str, Any], source_ip: str) -> None:
        """The library's routing; nothing to do in the fake."""

    def _send(self, message: str) -> None:
        """The library's send path; nothing to do in the fake."""


@pytest.fixture
def fake_gateway(monkeypatch: pytest.MonkeyPatch) -> type[FakeGateway]:
    FakeGateway.instances = []
    monkeypatch.setattr(k2_hub, "K2Gateway", FakeGateway)
    return FakeGateway


async def test_k2_entry_lifecycle(
    hass: HomeAssistant, fake_gateway: type[FakeGateway]
) -> None:
    entry = _entry("k2")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    gateway = fake_gateway.instances[0]

    heat = hass.states.get("binary_sensor.heat_alarm_1_heat")
    assert heat is not None and heat.state == "off"
    assert heat.attributes["alarm_state"] == "CLEAR"
    assert heat.attributes["raw_status"] == "045FAA00"
    assert _state(hass, "binary_sensor.door_contact_sensor_2_door") == "off"
    assert _state(hass, "sensor.heat_alarm_1_battery") == "95"

    # A status push from the library.
    pushed = dataclasses.replace(gateway.sync_result[2], alarm_state=AlarmState.OPEN)
    for callback in gateway.callbacks:
        callback(2, pushed, UpdateSource.PUSH)
    await hass.async_block_till_done()
    assert _state(hass, "binary_sensor.door_contact_sensor_2_door") == "on"

    # An alarm frame, which the library does not route and the hub wrapper
    # picks out by field name: sub-device 1, type 0003, 4 bars, 95 %, alarm.
    hub = hass.data[DOMAIN][entry.entry_id]["hub"]
    hub._on_gateway_message(
        {"msg": {"alarmMessage": "000000" "0001" "0003" "04" "5F" "55" "00" "000000"}},
        "127.0.0.1",
    )
    await hass.async_block_till_done()
    assert _state(hass, "binary_sensor.heat_alarm_1_heat") == "on"

    # A test alarm, a name refresh and a poll at the same time: the library
    # has room for one pending activation, so they must not overlap.
    await asyncio.gather(
        hass.services.async_call(DOMAIN, "test_alarm", {"device_id": 1}, blocking=True),
        hass.services.async_call(DOMAIN, "get_device_names", {}, blocking=True),
        hass.services.async_call(DOMAIN, "sync_devices", {}, blocking=True),
    )
    assert gateway.actions == [(1, "BB000000")]
    assert gateway.max_concurrent_activations == 1

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert not gateway.connected and gateway.callbacks == []


async def test_manual_flow_aborts_before_probing_a_configured_hub(
    hass: HomeAssistant,
) -> None:
    _entry("k1").add_to_hass(hass)
    with (
        patch(
            "custom_components.elro_connects_realtime.config_flow.async_discover_hubs",
            return_value=[],
        ),
        patch(
            "custom_components.elro_connects_realtime.config_flow.validate_input",
            side_effect=AssertionError("the hub was probed"),
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        assert result["type"] is FlowResultType.FORM and result["step_id"] == "manual"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": "127.0.0.1", "device_id": HUB_ID}
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
