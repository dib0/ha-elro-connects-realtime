"""The integration set up inside Home Assistant, against fake hubs."""

from __future__ import annotations

import asyncio
import dataclasses
from typing import Any
from unittest.mock import patch

import pytest
from elro_connects_k2_protocol.models import AlarmState, UpdateSource
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import async_capture_events

import custom_components.elro_connects_realtime as integration
from custom_components.elro_connects_realtime.const import DOMAIN, EVENT_ALARM
from custom_components.elro_connects_realtime.hub import ElroConnectsHub

from .conftest import HUB_ID, FakeGateway, FakeK1Hub
from .conftest import entry_for as _entry
from .conftest import registry_device
from .conftest import state_of as _state
from .conftest import status_update

SERVICES = ("test_alarm", "sync_devices", "get_device_names", "remove_stale_devices")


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
    hub_device = registry_device(hass, entry.entry_id, HUB_ID)
    assert hub_device is not None and hub_device.sw_version is None

    # A pushed alarm reaches the entity without a poll, and the event bus.
    events = async_capture_events(hass, EVENT_ALARM)
    fake_k1_hub.push({"cmdId": 25, "answer_content": "0000000001"})
    await asyncio.sleep(0.05)
    await hass.async_block_till_done()
    assert _state(hass, "binary_sensor.kitchen_fire_alarm") == "on"
    assert [event.data for event in events] == [
        {
            "hub_id": HUB_ID,
            "sub_id": 1,
            "name": "Kitchen",
            "device_type": "0005",
            "code": None,
            "state": "alarm",
            "payload": "0000000001",
        }
    ]

    # A test alarm reported in a status is not an alarm.
    fake_k1_hub.push(status_update(1, "0005", "0464BB00"))
    await asyncio.sleep(0.05)
    await hass.async_block_till_done()
    alarm = hass.states.get("binary_sensor.kitchen_fire_alarm")
    assert alarm is not None and alarm.state == "off"
    assert alarm.attributes["alarm_state"] == "test_alarm"
    assert alarm.attributes["state_code"] == "BB"

    # The detector has a silence button, the door sensor has none.
    assert hass.states.get("button.front_door_silence") is None
    await hass.services.async_call(
        "button", "press", {"entity_id": "button.kitchen_silence"}, blocking=True
    )
    await asyncio.sleep(0.05)
    assert fake_k1_hub.commands[-1] == {
        "cmdId": 1,
        "device_ID": 1,
        "device_status": "00000000",
    }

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
    device = registry_device(hass, entry.entry_id, f"elro_realtime_{HUB_ID}_1")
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

    # GitHub issue #8. Real smoke (19) turns the sensor on; a press on the
    # test button (17) does not, and both reach the event bus.
    events = async_capture_events(hass, EVENT_ALARM)
    for code, expected, name in (("19", "on", "ALARM"), ("17", "off", "TEST")):
        payload = "000000" "0001" "0003" "04" "5F" + code + "00" "000000"
        hub._on_gateway_message({"msg": {"alarmMessage": payload}}, "127.0.0.1")
        await hass.async_block_till_done()
        heat = hass.states.get("binary_sensor.heat_alarm_1_heat")
        assert heat is not None and heat.state == expected, code
        assert heat.attributes["alarm_state"] == name
        assert heat.attributes["last_alarm_code"] == code
    assert [(e.data["sub_id"], e.data["code"], e.data["state"]) for e in events] == [
        (1, "19", "alarm"),
        (1, "17", "test_alarm"),
    ]

    # The detector has a silence button, the contact sensor has none.
    assert hass.states.get("button.door_contact_sensor_2_silence") is None
    await hass.services.async_call(
        "button", "press", {"entity_id": "button.heat_alarm_1_silence"}, blocking=True
    )
    assert gateway.actions[-1] == (1, "50000000")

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
