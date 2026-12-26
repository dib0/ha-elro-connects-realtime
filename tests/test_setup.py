"""Setup details: registry migration, clean-up, repairs, options, sensors."""

from __future__ import annotations

import dataclasses
import logging
from unittest.mock import patch

import pytest
from elro_connects_k2_protocol.models import ThermostatMode
from elro_connects_k2_protocol.parser import parse_status_record
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.elro_connects_realtime as integration
from custom_components.elro_connects_realtime.const import DOMAIN
from custom_components.elro_connects_realtime.device import ElroDevice
from custom_components.elro_connects_realtime.hub import ElroConnectsHub
from custom_components.elro_connects_realtime.issues import (
    async_report_hub_not_reporting,
)
from custom_components.elro_connects_realtime.sensor import ElroConnectsBatterySensor

from .conftest import HUB_ID, FakeGateway
from .conftest import entry_for as _entry
from .conftest import registry_device
from .conftest import state_of as _state

PREFIX = f"elro_realtime_{HUB_ID}"


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def _unload(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


def _issue_key(hass: HomeAssistant, entry: MockConfigEntry) -> str | None:
    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, f"hub_not_reporting_{entry.entry_id}"
    )
    return issue.translation_key if issue else None


@pytest.mark.parametrize(
    ("old_id", "new_id"),
    [
        ("elro_realtime_3", f"{PREFIX}_3"),
        ("elro_realtime_3_battery", f"{PREFIX}_3_battery"),
        (f"{PREFIX}_3", None),  # already scoped
        ("elro_realtime_ST_other_3", None),  # scoped to another hub
        ("something_else_3", None),  # not ours
    ],
)
def test_rescope_id(old_id: str, new_id: str | None) -> None:
    assert integration._rescope_id(old_id, HUB_ID) == new_id


@pytest.mark.usefixtures("fake_gateway")
async def test_unscoped_registry_ids_are_migrated(hass: HomeAssistant) -> None:
    entry = _entry("k2")
    entry.add_to_hass(hass)
    devices, entities = dr.async_get(hass), er.async_get(hass)
    old_device = devices.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "elro_realtime_1")}
    )
    old_entity = entities.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        "elro_realtime_1_heat",
        config_entry=entry,
        device_id=old_device.id,
    )
    # A leftover whose scoped twin already exists stays as it is.
    entities.async_get_or_create(
        "binary_sensor", DOMAIN, f"{PREFIX}_2_door", config_entry=entry
    )
    leftover = entities.async_get_or_create(
        "binary_sensor", DOMAIN, "elro_realtime_2_door", config_entry=entry
    )

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    # Renamed in place: same registry entries, so history and names are kept.
    migrated = devices.async_get(old_device.id)
    assert migrated is not None
    assert migrated.identifiers == {(DOMAIN, f"{PREFIX}_1")}
    assert entities.async_get(old_entity.entity_id).unique_id == f"{PREFIX}_1_heat"
    assert entities.async_get(leftover.entity_id).unique_id == "elro_realtime_2_door"
    assert _state(hass, old_entity.entity_id) == "off"

    await _unload(hass, entry)


async def test_stale_devices_and_entities_are_removed(
    hass: HomeAssistant, fake_gateway: type[FakeGateway]
) -> None:
    entry = _entry("k2")
    await _setup(hass, entry)
    devices, entities = dr.async_get(hass), er.async_get(hass)

    gone = devices.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"{PREFIX}_9")}
    )
    live = registry_device(hass, entry.entry_id, f"{PREFIX}_1")
    hub_device = registry_device(hass, entry.entry_id, HUB_ID)
    # An entity from the K1 layout, left on a device the K2 still reports.
    k1_leftover = entities.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{PREFIX}_1_alarm",
        config_entry=entry,
        device_id=live.id,
    )

    # Only leftovers can be deleted from the device page.
    remove = integration.async_remove_config_entry_device
    assert await remove(hass, entry, gone) is True
    assert await remove(hass, entry, live) is False
    assert await remove(hass, entry, hub_device) is False

    await hass.services.async_call(DOMAIN, "remove_stale_devices", {}, blocking=True)

    assert devices.async_get(gone.id) is None
    assert entities.async_get(k1_leftover.entity_id) is None
    assert devices.async_get(live.id) is not None
    assert devices.async_get(hub_device.id) is not None
    assert _state(hass, "binary_sensor.heat_alarm_1_heat") == "off"

    await _unload(hass, entry)
    # With the entry unloaded nothing can claim the device any more.
    assert await remove(hass, entry, live) is True


async def test_empty_hub_raises_and_clears_a_repair(
    hass: HomeAssistant, fake_gateway: type[FakeGateway]
) -> None:
    entry = _entry("k2")
    with patch.object(FakeGateway, "sync_devices", return_value={}):
        await _setup(hass, entry)
        coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
        hub = hass.data[DOMAIN][entry.entry_id]["hub"]
        gateway = fake_gateway.instances[0]

        # One empty refresh can be a hiccup; the second one is reported.
        assert _issue_key(hass, entry) is None
        await coordinator.async_refresh()
        assert _issue_key(hass, entry) == "hub_silent"

        # Frames arrive, but the hub never acknowledges an activation.
        hub._frames_received = 3
        gateway.armed = False
        await coordinator.async_refresh()
        assert _issue_key(hass, entry) == "hub_not_armed"

        gateway.armed = True
        await coordinator.async_refresh()
        assert _issue_key(hass, entry) == "hub_no_devices"

    await coordinator.async_refresh()
    assert _issue_key(hass, entry) is None

    # A failing poll is an unavailable coordinator, not an exception.
    with patch.object(FakeGateway, "sync_devices", side_effect=OSError("boom")):
        await coordinator.async_refresh()
    assert coordinator.last_update_success is False

    await _unload(hass, entry)


async def test_hub_that_cannot_start_is_retried_and_explained(
    hass: HomeAssistant, fake_gateway: type[FakeGateway]
) -> None:
    entry = _entry("k2")
    entry.add_to_hass(hass)
    with patch.object(FakeGateway, "connect", side_effect=OSError("port in use")):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert _issue_key(hass, entry) == "hub_silent"

    # Deleting the hub withdraws the notification.
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert _issue_key(hass, entry) is None


async def test_k1_hub_gets_the_generic_repair(hass: HomeAssistant) -> None:
    entry = _entry("k1")
    entry.add_to_hass(hass)
    async_report_hub_not_reporting(hass, entry, ElroConnectsHub("127.0.0.1", HUB_ID))
    assert _issue_key(hass, entry) == "hub_no_devices"


@pytest.mark.usefixtures("fake_gateway")
@pytest.mark.parametrize(
    ("stored", "detected"),
    [("K2", None), ("auto", "k2"), (None, "k2")],
)
async def test_protocol_is_resolved_and_stored(
    hass: HomeAssistant, stored: str | None, detected: str | None
) -> None:
    data = {"host": "127.0.0.1", "device_id": HUB_ID}
    if stored is not None:
        data["protocol"] = stored
    entry = MockConfigEntry(domain=DOMAIN, unique_id=HUB_ID, data=data)
    with patch.object(
        integration, "async_detect_protocol", return_value=detected
    ) as detect:
        await _setup(hass, entry)
    assert entry.data["protocol"] == "k2"
    assert detect.await_count == (1 if detected else 0)
    await _unload(hass, entry)


# socket_enabled: with debug logging on, the K2 hub opens a socket to work out
# which local address routes to the hub.
@pytest.mark.usefixtures("fake_gateway", "socket_enabled")
async def test_debug_logging_option(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    monkeypatch.setattr(integration, "_ORIGINAL_LOG_LEVELS", {})
    monkeypatch.setattr(integration, "_debug_logging_enabled", False)
    loggers = [logging.getLogger(name) for name in integration.DEBUG_LOGGERS]
    for logger in loggers:
        # Through setLevel, not by patching the attribute: the logging module
        # caches which levels are enabled and only setLevel clears that.
        request.addfinalizer(
            lambda logger=logger, level=logger.level: logger.setLevel(level)
        )
        logger.setLevel(logging.WARNING)

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=HUB_ID,
        data={"host": "127.0.0.1", "device_id": HUB_ID, "protocol": "k2"},
        options={"debug_logging": True},
    )
    await _setup(hass, entry)
    assert all(logger.level == logging.DEBUG for logger in loggers)

    # Switching it off takes effect without a reload, and restores the level
    # the loggers had rather than clearing it.
    hass.config_entries.async_update_entry(entry, options={"debug_logging": False})
    await hass.async_block_till_done()
    assert all(logger.level == logging.WARNING for logger in loggers)
    assert entry.state is ConfigEntryState.LOADED

    await _unload(hass, entry)


# socket_enabled: capturing the log turns debug logging on; see the test above.
@pytest.mark.usefixtures("socket_enabled")
async def test_test_alarm_with_two_hubs(
    hass: HomeAssistant,
    fake_gateway: type[FakeGateway],
    caplog: pytest.LogCaptureFixture,
) -> None:
    first, second = _entry("k2"), _entry("k2", "ST_112233445566")
    await _setup(hass, first)
    await _setup(hass, second)
    gateway_1, gateway_2 = fake_gateway.instances

    # The bare number exists on both hubs: the first is tested, with a warning.
    await hass.services.async_call(
        DOMAIN, "test_alarm", {"device_id": 1}, blocking=True
    )
    assert (len(gateway_1.actions), len(gateway_2.actions)) == (1, 0)
    assert "exists on 2 hubs" in caplog.text

    # An entity says which hub is meant.
    entity_id = er.async_get(hass).async_get_entity_id(
        "binary_sensor", DOMAIN, "elro_realtime_ST_112233445566_1_heat"
    )
    await hass.services.async_call(
        DOMAIN, "test_alarm", {"entity_id": [entity_id]}, blocking=True
    )
    assert (len(gateway_1.actions), len(gateway_2.actions)) == (1, 1)

    # Things that are not ELRO devices are reported and skipped.
    hub_device = registry_device(hass, first.entry_id, HUB_ID)
    await hass.services.async_call(
        DOMAIN,
        "test_alarm",
        {"entity_id": ["sun.sun"], "device_id": [hub_device.id, "no-such-device"]},
        blocking=True,
    )
    assert (len(gateway_1.actions), len(gateway_2.actions)) == (1, 1)
    assert "sun.sun is not an ELRO device" in caplog.text

    await _unload(hass, first)
    assert hass.services.has_service(DOMAIN, "test_alarm")  # second hub remains
    await _unload(hass, second)
    assert not hass.services.has_service(DOMAIN, "test_alarm")


async def test_failed_platform_unload_keeps_the_hub(
    hass: HomeAssistant, fake_gateway: type[FakeGateway]
) -> None:
    entry = _entry("k2")
    await _setup(hass, entry)
    with patch.object(
        hass.config_entries, "async_unload_platforms", return_value=False
    ):
        assert not await integration.async_unload_entry(hass, entry)
    assert fake_gateway.instances[0].connected
    assert entry.entry_id in hass.data[DOMAIN]
    await _unload(hass, entry)


async def test_k2_measurement_and_thermostat_entities(
    hass: HomeAssistant, fake_gateway: type[FakeGateway]
) -> None:
    def record(text: str, **fields: object) -> object:
        device = parse_status_record(text)
        assert device is not None
        return dataclasses.replace(device, **fields)

    extra = {
        3: record("030018405FAA00", co2_ppm=612, temperature_c=21.5, humidity_pct=48.0),
        4: record(
            "040215405FAA00",
            valve_open=True,
            window_open=False,
            temperature_setpoint=19.5,
            temperature_c=20.0,
            thermostat_mode=ThermostatMode.MANUAL,
        ),
        # Mains powered with no cells: the battery byte is 0 and means nothing.
        5: record("0502144000AA00"),
    }
    with patch.object(
        FakeGateway,
        "sync_devices",
        side_effect=lambda: dict(extra),
    ):
        entry = _entry("k2")
        await _setup(hass, entry)

    registry = er.async_get(hass)

    def state(platform: str, suffix: str) -> str:
        entity_id = registry.async_get_entity_id(platform, DOMAIN, f"{PREFIX}_{suffix}")
        assert entity_id is not None, suffix
        return _state(hass, entity_id)

    assert state("sensor", "3_co2") == "612"
    assert state("sensor", "3_temperature") == "21.5"
    assert state("sensor", "3_humidity") == "48.0"
    assert state("sensor", "3_battery") == "95"
    assert state("binary_sensor", "4_valve") == "on"
    assert state("binary_sensor", "4_window") == "off"
    assert state("sensor", "4_setpoint") == "19.5"
    assert state("sensor", "4_mode") == "manual"
    assert state("sensor", "5_battery") == "unknown"

    await _unload(hass, entry)


@pytest.mark.parametrize(
    ("level", "mains", "value", "icon"),
    [
        (-1, False, None, "mdi:battery-unknown"),
        (255, False, None, "mdi:battery-unknown"),  # the hub's "no reading"
        (0, True, None, "mdi:battery-unknown"),  # mains powered, no cells
        (0, False, 0, "mdi:battery-10"),
        (15, False, 15, "mdi:battery-20"),
        (25, False, 25, "mdi:battery-30"),
        (35, False, 35, "mdi:battery-40"),
        (45, False, 45, "mdi:battery-50"),
        (55, False, 55, "mdi:battery-60"),
        (65, False, 65, "mdi:battery-70"),
        (75, False, 75, "mdi:battery-80"),
        (85, False, 85, "mdi:battery-90"),
        (95, True, 95, "mdi:battery"),  # mains powered with backup cells
    ],
)
def test_battery_sensor(level: int, mains: bool, value: int | None, icon: str) -> None:
    device = ElroDevice(1, HUB_ID)
    device.battery_level = level
    device.mains_powered = mains
    sensor = ElroConnectsBatterySensor(
        device, ElroConnectsHub("127.0.0.1", HUB_ID), set()
    )
    assert (sensor.native_value, sensor.icon) == (value, icon)
    assert sensor.name == "Device 1 Battery"
    assert "ElroDevice(id=1" in repr(device)
