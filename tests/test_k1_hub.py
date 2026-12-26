"""The K1 hub class against a fake hub on the loopback interface."""

from __future__ import annotations

import asyncio
import json
import socket
from unittest.mock import patch

import pytest

from custom_components.elro_connects_realtime import hub as hub_module
from custom_components.elro_connects_realtime.const import (
    DEVICE_STATE_ALARM,
    DEVICE_STATE_CLOSED,
    DEVICE_STATE_NORMAL,
    DEVICE_STATE_OPEN,
    DEVICE_STATE_TEST_ALARM,
    DEVICE_STATE_UNKNOWN,
    K1_DEVICE_TYPES,
    ElroDeviceTypes,
    k1_device_type,
)
from custom_components.elro_connects_realtime.device import ElroDevice
from custom_components.elro_connects_realtime.hub import ElroConnectsHub

from .conftest import HUB_ID, FakeK1Hub, status_update


async def _settle() -> None:
    """Let datagrams in flight on the loopback interface arrive."""
    await asyncio.sleep(0.05)


async def test_start_collects_names_types_and_states(fake_k1_hub: FakeK1Hub) -> None:
    hub = ElroConnectsHub("127.0.0.1", HUB_ID, port=fake_k1_hub.port)
    await hub.async_start()
    await _settle()
    try:
        assert fake_k1_hub.received[0] == f"IOT_KEY?{HUB_ID}"
        # Names, all statuses, then the status sync - in that order.
        assert [c["cmdId"] for c in fake_k1_hub.commands] == [14, 15, 29]

        kitchen, door = hub.devices[1], hub.devices[2]
        assert kitchen.name == "Kitchen"
        assert kitchen.device_type == ElroDeviceTypes.FIRE_ALARM
        assert kitchen.state == DEVICE_STATE_NORMAL
        assert kitchen.battery_level == 100
        assert kitchen.signal_bars == 4
        assert kitchen.raw_status == "0464AA00"
        assert kitchen.is_available

        assert door.name == "Front door"
        assert door.state == DEVICE_STATE_CLOSED
        assert door.battery_level == 80

        # Two names, NAME_OVER and two statuses: five data messages, each
        # acknowledged. The {ST_answer_OK} is not.
        assert fake_k1_hub.count("APP_answer_OK") == 5
    finally:
        await hub.async_stop()


async def test_command_envelope_is_unchanged(fake_k1_hub: FakeK1Hub) -> None:
    """The bytes on the wire must stay what the hub has always been sent."""
    hub = ElroConnectsHub("127.0.0.1", HUB_ID, port=fake_k1_hub.port)
    await hub.async_start()
    await _settle()
    try:
        first_command = next(t for t in fake_k1_hub.received if t.startswith("{"))
        assert first_command == json.dumps(
            {
                "msgId": 1,
                "action": "appSend",
                "params": {
                    "devTid": HUB_ID,
                    "ctrlKey": "0",
                    "appTid": "0",
                    "data": {"cmdId": 14, "device_ID": 0},
                },
            }
        )
    finally:
        await hub.async_stop()


async def test_alarm_push_and_test_alarm(fake_k1_hub: FakeK1Hub) -> None:
    hub = ElroConnectsHub("127.0.0.1", HUB_ID, port=fake_k1_hub.port)
    await hub.async_start()
    await _settle()
    seen: list[tuple[int, str]] = []
    hub.add_device_update_callback(
        lambda device: seen.append((device.id, device.state))
    )
    try:
        fake_k1_hub.push({"cmdId": 25, "answer_content": "0000000001"})
        await _settle()
        assert hub.devices[1].state == DEVICE_STATE_ALARM
        assert seen == [(1, DEVICE_STATE_ALARM)]

        fake_k1_hub.push(status_update(2, "0101", "035055 00".replace(" ", "")))
        await _settle()
        assert hub.devices[2].state == DEVICE_STATE_OPEN

        await hub.async_test_device_alarm(1)  # fire alarm
        await hub.async_test_device_alarm(2)  # anything else
        await hub.async_test_device_alarm(99)  # unknown: logged, nothing sent
        await _settle()
        tests = [c for c in fake_k1_hub.commands if c["cmdId"] == 1]
        assert tests == [
            {"cmdId": 1, "device_ID": 1, "device_status": "17000000"},
            {"cmdId": 1, "device_ID": 2, "device_status": "BB000000"},
        ]
    finally:
        await hub.async_stop()


async def test_bad_datagrams_are_survived(fake_k1_hub: FakeK1Hub) -> None:
    hub = ElroConnectsHub("127.0.0.1", HUB_ID, port=fake_k1_hub.port)
    await hub.async_start()
    await _settle()
    acks = fake_k1_hub.count("APP_answer_OK")
    try:
        fake_k1_hub.send_raw(b"\xff\xfe\x00")  # not UTF-8
        fake_k1_hub.send_raw("{not json")
        fake_k1_hub.send_raw('{"params": 5}')  # JSON without a data block
        fake_k1_hub.send_raw('{"params": {"data": [1, 2]}}')
        fake_k1_hub.send_raw("hello")
        fake_k1_hub.push(status_update(1, "0005", "04641900"))
        await _settle()
        # The receive path is still alive and only the real message was acked.
        assert hub.devices[1].state == DEVICE_STATE_ALARM
        assert fake_k1_hub.count("APP_answer_OK") == acks + 1
    finally:
        await hub.async_stop()


async def test_watchdog_reconnects_a_silent_hub(
    fake_k1_hub: FakeK1Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hub_module, "WATCHDOG_INTERVAL", 0.05)
    monkeypatch.setattr(hub_module, "SILENCE_BEFORE_RECONNECT", 0.1)
    hub = ElroConnectsHub("127.0.0.1", HUB_ID, port=fake_k1_hub.port)
    await hub.async_start()
    try:
        fake_k1_hub.answering = False
        await asyncio.sleep(0.5)
        assert fake_k1_hub.count(f"IOT_KEY?{HUB_ID}") >= 2
        # State and callbacks survive a reconnect.
        assert set(hub.devices) == {1, 2}

        # And the conversation picks up again once the hub is back.
        fake_k1_hub.answering = True
        await hub.async_sync_devices()
        await _settle()
        assert hub.devices[1].is_available
    finally:
        await hub.async_stop()


async def test_stop_is_clean_and_sending_after_it_fails(
    fake_k1_hub: FakeK1Hub,
) -> None:
    hub = ElroConnectsHub("127.0.0.1", HUB_ID, port=fake_k1_hub.port)
    await hub.async_start()
    await hub.async_stop()
    await hub.async_stop()  # twice must not raise
    with pytest.raises(ConnectionError):
        await hub.async_sync_devices()


async def test_start_failure_leaves_nothing_running(socket_enabled: None) -> None:
    hub = ElroConnectsHub("no-such-host.invalid", HUB_ID)
    with (
        patch.object(
            asyncio.get_running_loop(),
            "getaddrinfo",
            side_effect=socket.gaierror("no such host"),
        ),
        pytest.raises(OSError),
    ):
        await hub.async_start()
    assert hub._watchdog_task is None and hub._transport is None


@pytest.mark.parametrize(
    ("device_type", "status", "state", "battery", "signal"),
    [
        ("0005", "0464AA00", DEVICE_STATE_NORMAL, 100, 4),
        # GitHub issue #4: 19 and 22 are a sounding detector, BB is its test.
        ("0005", "04641900", DEVICE_STATE_ALARM, 100, 4),
        ("0005", "04642200", DEVICE_STATE_ALARM, 100, 4),
        ("0005", "04641800", DEVICE_STATE_ALARM, 100, 4),
        ("0005", "0464BB00", DEVICE_STATE_TEST_ALARM, 100, 4),
        ("0005", "0464bb00", DEVICE_STATE_TEST_ALARM, 100, 4),
        ("0005", "04641700", DEVICE_STATE_TEST_ALARM, 100, 4),
        # Silenced is left as it was: not told apart, so unknown.
        ("0005", "04641B00", DEVICE_STATE_UNKNOWN, 100, 4),
        # GitHub issue #5: the other codes of a type behave like the first.
        ("0013", "04641900", DEVICE_STATE_ALARM, 100, 4),
        ("0011", "0464AA00", DEVICE_STATE_NORMAL, 100, 4),
        ("100E", "0464BB00", DEVICE_STATE_TEST_ALARM, 100, 4),
        ("2101", "04645500", DEVICE_STATE_OPEN, 100, 4),
        # A temperature sensor's status bytes are not a state.
        ("0102", "0464AA00", DEVICE_STATE_UNKNOWN, 100, 4),
        # A type nobody knows is read as a detector, as it always was.
        ("0999", "04641900", DEVICE_STATE_ALARM, 100, 4),
        ("0005", "04641100", DEVICE_STATE_UNKNOWN, 100, 4),
        ("0101", "0464AA00", DEVICE_STATE_CLOSED, 100, 4),
        ("0101", "04645500", DEVICE_STATE_OPEN, 100, 4),
        # A device the hub has not heard from: all FF. No signal, and the
        # battery byte is passed on for the sensor to reject.
        ("0005", "FFFFFFFF", DEVICE_STATE_UNKNOWN, 255, None),
        # Too short for a state: battery and signal only.
        ("0005", "0464", DEVICE_STATE_UNKNOWN, 100, 4),
        ("0005", "", DEVICE_STATE_UNKNOWN, -1, None),
        ("0005", "ZZZZAA00", DEVICE_STATE_NORMAL, -1, None),
    ],
)
def test_status_decoding(
    device_type: str, status: str, state: str, battery: int, signal: int | None
) -> None:
    device = ElroDevice(1, HUB_ID)
    device.device_type = device_type
    ElroConnectsHub._apply_status(device, status)
    assert (device.state, device.battery_level, device.signal_bars) == (
        state,
        battery,
        signal,
    )
    assert device.raw_status == (status or None)


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("0000", ElroDeviceTypes.CO_ALARM),
        ("200e", ElroDeviceTypes.CO_ALARM),
        ("0001", ElroDeviceTypes.SMOKE_ALARM),
        ("100A", ElroDeviceTypes.GAS_ALARM),
        ("0011", ElroDeviceTypes.HEAT_ALARM),
        ("0012", ElroDeviceTypes.WATER_ALARM),
        ("0013", ElroDeviceTypes.FIRE_ALARM),
        ("0102", ElroDeviceTypes.TEMPERATURE_SENSOR),
        ("1101", ElroDeviceTypes.DOOR_WINDOW_SENSOR),
        ("0999", None),
        ("", None),
        (None, None),
    ],
)
def test_type_codes(code: str | None, expected: str | None) -> None:
    assert k1_device_type(code) == expected
    # No code is claimed by two types.
    assert len(K1_DEVICE_TYPES) == 55


def test_battery_level_is_the_median_of_recent_readings() -> None:
    device = ElroDevice(1, HUB_ID)
    seen = []
    # The readings of GitHub issue #8, then a new battery.
    for reading in (71, 75, 79, 71, 75, 79, 71, 100, 100, 100):
        device.report_battery(reading)
        seen.append(device.battery_level)
    assert seen == [71, 75, 75, 75, 75, 75, 75, 75, 79, 100]

    # "No reading" is passed on at once, and the history starts again.
    device.report_battery(255)
    assert device.battery_level == 255
    device.report_battery(40)
    assert device.battery_level == 40


async def test_silence_and_family_test_payload(
    fake_k1_hub: FakeK1Hub, caplog: pytest.LogCaptureFixture
) -> None:
    fake_k1_hub.statuses[3] = ("0013", "0464AA00")  # fire alarm, a later code
    fake_k1_hub.statuses[4] = ("0102", "0464AA00")  # temperature sensor
    fake_k1_hub.statuses[5] = ("0999", "0464AA00")  # nobody knows
    hub = ElroConnectsHub("127.0.0.1", HUB_ID, port=fake_k1_hub.port)
    await hub.async_start()
    await _settle()
    alarms: list[tuple[int, str | None, str]] = []
    hub.add_alarm_callback(
        lambda d, code, payload: alarms.append((d.id, code, payload))
    )
    try:
        assert [hub.devices[n].supports_silence for n in (1, 2, 3, 4, 5)] == [
            True,
            False,
            True,
            False,
            False,
        ]
        await hub.async_silence_device_alarm(1)
        await hub.async_silence_device_alarm(2)  # a door sensor: nothing sent
        await hub.async_silence_device_alarm(99)
        await hub.async_test_device_alarm(3)
        await _settle()
        assert [c for c in fake_k1_hub.commands if c["cmdId"] == 1] == [
            {"cmdId": 1, "device_ID": 1, "device_status": "00000000"},
            # Every code of the fire alarm family gets the fire alarm test.
            {"cmdId": 1, "device_ID": 3, "device_status": "17000000"},
        ]
        assert "has no alarm to silence" in caplog.text

        # An unknown type is named in the log, once however often it reports.
        fake_k1_hub.push(status_update(5, "0999", "0464AA00"))
        await _settle()
        assert caplog.text.count("reports type code 0999") == 1
        assert "type code 0102" not in caplog.text

        fake_k1_hub.push({"cmdId": 25, "answer_content": "0000000003"})
        await _settle()
        assert alarms == [(3, None, "0000000003")]
    finally:
        await hub.async_stop()


def test_name_decoding() -> None:
    assert hub_module._decode_name("4b69746368656e" + "40" * 9) == "Kitchen"
    assert hub_module._decode_name("4b69" + "00" * 12 + "2424") == "Ki"
    assert hub_module._decode_name("not hex") == ""
