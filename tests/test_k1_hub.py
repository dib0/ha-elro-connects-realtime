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
    DEVICE_STATE_UNKNOWN,
    ElroDeviceTypes,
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
        fake_k1_hub.push(status_update(1, "0005", "0464BB00"))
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
        ("0005", "0464BB00", DEVICE_STATE_ALARM, 100, 4),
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


def test_name_decoding() -> None:
    assert hub_module._decode_name("4b69746368656e" + "40" * 9) == "Kitchen"
    assert hub_module._decode_name("4b69" + "00" * 12 + "2424") == "Ki"
    assert hub_module._decode_name("not hex") == ""
