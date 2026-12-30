"""The K2 hub class, through the real protocol library, against a fake hub."""

from __future__ import annotations

import asyncio
import logging

import pytest
from elro_connects_k2_protocol.models import AlarmState
from elro_connects_k2_protocol.parser import parse_status_record

from custom_components.elro_connects_realtime import k2_hub
from custom_components.elro_connects_realtime.const import (
    DEVICE_STATE_ALARM,
    DEVICE_STATE_CLOSED,
    DEVICE_STATE_NORMAL,
    DEVICE_STATE_OPEN,
    DEVICE_STATE_TEST_ALARM,
    DEVICE_STATE_UNKNOWN,
)
from custom_components.elro_connects_realtime.k2_hub import (
    ElroK2Hub,
    _alarm_state_name,
    _decode_alarm_message,
    _map_state,
)

from .conftest import HUB_ID, K2_HOST, FakeK2Hub

# sub-device 1, type 0003, 4 bars, 95 %, state byte at [18:20].
ALARM_PAYLOAD = "000000" "0001" "0003" "04" "5F" "{state}" "00" "000000"


async def _settle() -> None:
    await asyncio.sleep(0.05)


async def test_start_sync_push_and_stop(
    fake_k2_hub: FakeK2Hub, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    hub = ElroK2Hub(K2_HOST, HUB_ID)
    await hub.async_start()
    await hub.async_start()  # a second start is a no-op
    updates: list[tuple[int, str]] = []
    hub.add_device_update_callback(lambda d: updates.append((d.id, d.state)))
    try:
        heat, door = hub.devices[1], hub.devices[2]
        assert (heat.name, heat.model_name) == ("Hallway", "GS412D, GS412A")
        assert (heat.state, heat.battery_level, heat.signal_bars) == (
            DEVICE_STATE_NORMAL,
            95,
            4,
        )
        assert door.name == "Door/Contact Sensor 2"
        assert door.state == DEVICE_STATE_CLOSED
        assert hub.session_armed is True and hub.frames_received > 0
        assert "frame(s) sent" in hub.traffic_summary()
        # The socket details are only worked out with debug logging on.
        assert "K2 socket bound to" in caplog.text

        # A status push (CMD_CODE 19): the door opens.
        fake_k2_hub.node_send(19, "00020101", "035F5500")
        await _settle()
        assert door.state == DEVICE_STATE_OPEN
        assert updates[-1] == (2, DEVICE_STATE_OPEN)

        # An alarm frame, which the library does not route.
        fake_k2_hub.send({"msg": {"alarmMessage": ALARM_PAYLOAD.format(state="55")}})
        await _settle()
        assert heat.state == DEVICE_STATE_ALARM and heat.alarm_state == "ALARM"
        fake_k2_hub.send({"msg": {"alarmMessage": ALARM_PAYLOAD.format(state="AA")}})
        await _settle()
        assert heat.state == DEVICE_STATE_NORMAL

        # GitHub issue #8: 19 is real smoke, 17 and BB are a test press.
        alarms: list[tuple[int, str | None, str]] = []
        hub.add_alarm_callback(lambda d, code, _: alarms.append((d.id, code, d.state)))
        for code, state, name in (
            ("19", DEVICE_STATE_ALARM, "ALARM"),
            ("17", DEVICE_STATE_TEST_ALARM, "TEST"),
            ("bb", DEVICE_STATE_TEST_ALARM, "TEST"),
            ("1B", DEVICE_STATE_NORMAL, "SILENCED"),
        ):
            fake_k2_hub.send(
                {"msg": {"alarmMessage": ALARM_PAYLOAD.format(state=code)}}
            )
            await _settle()
            assert (heat.state, heat.alarm_state) == (state, name), code
            assert heat.last_alarm_code == code.upper()
        assert alarms == [
            (1, "19", DEVICE_STATE_ALARM),
            (1, "17", DEVICE_STATE_TEST_ALARM),
            (1, "BB", DEVICE_STATE_TEST_ALARM),
            (1, "1B", DEVICE_STATE_NORMAL),
        ]

        # The poll reads the same byte: silenced after an alarm, then smoke.
        fake_k2_hub.records = ["010003405F1B00", "020101305FAA00"]
        await hub.async_sync_devices()
        assert (heat.state, heat.alarm_state) == (DEVICE_STATE_NORMAL, "SILENCED")
        fake_k2_hub.records = ["010003405F1900", "020101305FAA00"]
        await hub.async_sync_devices()
        assert (heat.state, heat.alarm_state) == (DEVICE_STATE_ALARM, "ALARM")
        fake_k2_hub.records = ["010003405FAA00", "020101305FAA00"]
        await hub.async_sync_devices()
        assert heat.state == DEVICE_STATE_NORMAL

        # Frames that lead nowhere must not disturb anything.
        before = hub.frames_received
        fake_k2_hub.send({"msg": {"alarmMessage": "tooshort"}})
        fake_k2_hub.send(
            {"msg": {"alarmMessage": ALARM_PAYLOAD.format(state="55")[:6] + "0063" * 6}}
        )
        fake_k2_hub.send({"msg": {"CMD_CODE": 99}})
        fake_k2_hub.send({"msg": "not an object"})
        fake_k2_hub.send_bytes(b"\x00garbage")
        await _settle()
        assert hub.frames_received == before + 5
        assert "names unknown sub-device 99" in caplog.text
        assert "payload not understood" in caplog.text
        assert "did not decode" in caplog.text
        assert "CMD_CODE 99 not routed" in caplog.text
        assert "1 undecodable" in hub.traffic_summary()

        # Test alarm: sent for a device that has one, refused otherwise.
        await hub.async_test_device_alarm(1)
        await hub.async_test_device_alarm(2)  # a door sensor has no test
        await hub.async_test_device_alarm(42)
        await _settle()
        assert [m["rev_str2"] for m in fake_k2_hub.commands(1)] == ["BB000000"]
        assert "does not support an alarm test" in caplog.text

        # Silence: the same, with the payload the vendor app sends.
        assert (heat.supports_silence, door.supports_silence) == (True, False)
        await hub.async_silence_device_alarm(1)
        await hub.async_silence_device_alarm(2)
        await hub.async_silence_device_alarm(42)
        await _settle()
        assert [m["rev_str2"] for m in fake_k2_hub.commands(1)] == [
            "BB000000",
            "50000000",
        ]
        assert "does not support silence" in caplog.text

        # A renamed device is picked up by the name refresh.
        fake_k2_hub.names = {1: "Landing", 2: "Back door", 9: "Gone"}
        await hub.async_get_device_names()
        assert (heat.name, door.name) == ("Landing", "Back door")
        await hub.async_sync_device_status()
        assert heat.is_available
    finally:
        await hub.async_stop()
        await hub.async_stop()


async def test_keepalive_reactivates_the_session(
    fake_k2_hub: FakeK2Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(k2_hub, "K2_KEEPALIVE_SECONDS", 0.05)
    hub = ElroK2Hub(K2_HOST, HUB_ID)
    await hub.async_start()
    try:
        pings = sum(1 for o in fake_k2_hub.received if o["action"] == "IOT_KEY?")
        await asyncio.sleep(0.3)
        assert sum(1 for o in fake_k2_hub.received if o["action"] == "IOT_KEY?") > pings
    finally:
        await hub.async_stop()


async def test_a_silent_hub_is_diagnosed(
    fake_k2_hub: FakeK2Hub, caplog: pytest.LogCaptureFixture
) -> None:
    fake_k2_hub.silent = True
    hub = ElroK2Hub(K2_HOST, HUB_ID)
    await hub.async_start()
    try:
        assert hub.devices == {} and hub.frames_received == 0
        assert hub.session_armed is False
        assert "nothing at all has been received" in hub.traffic_summary()
        assert "K2 sync returned no devices" in caplog.text
    finally:
        await hub.async_stop()


async def test_a_hub_that_never_arms_is_diagnosed(fake_k2_hub: FakeK2Hub) -> None:
    fake_k2_hub.acks_activation = False
    fake_k2_hub.records = []
    hub = ElroK2Hub(K2_HOST, HUB_ID)
    await hub.async_start()
    try:
        # Something does arrive, just never the acknowledgement.
        fake_k2_hub.send({"msg": {"CMD_CODE": 11}})
        await _settle()
        assert hub.frames_received == 1 and hub.session_armed is False
        assert "never acknowledged an activation" in hub.traffic_summary()
    finally:
        await hub.async_stop()


async def test_start_failure_is_cleaned_up(socket_enabled: None) -> None:
    hub = ElroK2Hub(K2_HOST, HUB_ID)

    async def refuse() -> None:
        raise OSError("port in use")

    hub._gateway.connect = refuse  # type: ignore[method-assign]
    with pytest.raises(OSError):
        await hub.async_start()
    assert hub._keepalive_task is None and hub._running is False


def test_route_lookup_is_skipped_for_a_host_name() -> None:
    assert "not checked" in ElroK2Hub("hub.local", HUB_ID)._route_source_address()


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (ALARM_PAYLOAD.format(state="55"), (1, "0003", 4, 95, AlarmState.ALARM, "55")),
        (ALARM_PAYLOAD.format(state="bb"), (1, "0003", 4, 95, AlarmState.ALERT, "BB")),
        # A byte the library has no name for is UNKNOWN there; the byte itself
        # is kept.
        (
            ALARM_PAYLOAD.format(state="19"),
            (1, "0003", 4, 95, AlarmState.UNKNOWN, "19"),
        ),
        # Captured from an FR5002R (type 0013) in real smoke, GitHub issue #8.
        ("000CA100010013044B1945FF0A48", (1, "0013", 4, 75, AlarmState.UNKNOWN, "19")),
        ("0000000000" + "0" * 18, None),  # sub-device 0
        ("zzzzzz" + "zz" * 11, None),  # not hex
        ("0000", None),  # too short
    ],
)
def test_alarm_message_decoding(
    payload: str, expected: tuple[int, str, int, int, AlarmState, str] | None
) -> None:
    decoded = _decode_alarm_message(payload)
    assert (tuple(decoded) if decoded else None) == expected


@pytest.mark.parametrize(
    ("alarm_state", "capabilities", "valve_open", "expected"),
    [
        ("ALARM", {"smoke"}, None, DEVICE_STATE_ALARM),
        ("TEST", {"smoke"}, None, DEVICE_STATE_TEST_ALARM),
        ("CLEAR", {"smoke"}, None, DEVICE_STATE_NORMAL),
        ("SILENCED", {"smoke"}, None, DEVICE_STATE_NORMAL),
        ("FAULT", {"smoke"}, None, DEVICE_STATE_UNKNOWN),
        ("UNKNOWN", {"smoke"}, None, DEVICE_STATE_UNKNOWN),
        ("OPEN", {"door"}, None, DEVICE_STATE_OPEN),
        ("ALERT", {"door"}, None, DEVICE_STATE_OPEN),
        ("CLEAR", {"door"}, None, DEVICE_STATE_CLOSED),
        # A thermostat repurposes the alarm byte; the valve field decides.
        ("ALARM", {"valve"}, False, DEVICE_STATE_CLOSED),
        ("CLEAR", {"valve"}, True, DEVICE_STATE_OPEN),
    ],
)
def test_state_mapping(
    alarm_state: str,
    capabilities: set[str],
    valve_open: bool | None,
    expected: str,
) -> None:
    assert _map_state(alarm_state, capabilities, valve_open) == expected


@pytest.mark.parametrize(
    ("record", "state_code", "expected"),
    [
        # A heat alarm (0003): the state byte decides.
        ("010003405FAA00", "AA", "CLEAR"),
        ("010003405FAA00", "19", "ALARM"),
        ("010003405FAA00", "22", "ALARM"),
        ("010003405FAA00", "18", "ALARM"),
        ("010003405FAA00", "55", "ALARM"),
        ("010003405FAA00", "17", "TEST"),
        ("010003405FAA00", "BB", "TEST"),
        ("010003405FAA00", "1b", "SILENCED"),
        ("010003405FAA00", "50", "SILENCED"),
        ("010003405FAA00", "11", "FAULT"),
        ("010003405FAA00", "7C", "UNKNOWN"),
        # A contact sensor (0101) keeps the library's reading: BB stays ALERT.
        ("020101305FAA00", "BB", "ALERT"),
        ("020101305FAA00", "19", "UNKNOWN"),
        # Measurements only (0018) and a thermostat (0215): no state byte.
        ("030018405FAA00", "19", "UNKNOWN"),
        ("040215405FAA00", "19", "UNKNOWN"),
    ],
)
def test_alarm_state_naming(record: str, state_code: str, expected: str) -> None:
    device = parse_status_record(record)
    assert device is not None
    try:
        library_state = AlarmState(state_code.upper())
    except ValueError:
        library_state = AlarmState.UNKNOWN
    name = _alarm_state_name(library_state, state_code, device.profile.capabilities)
    assert name == expected
