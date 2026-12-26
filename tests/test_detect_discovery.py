"""Protocol detection and broadcast discovery against the fake hubs."""

from __future__ import annotations

import asyncio
import ipaddress
import json
from unittest.mock import patch

import pytest
from elro_connects_k2_protocol.protocol import encrypt_message
from homeassistant.core import HomeAssistant

from custom_components.elro_connects_realtime import detect, discovery
from custom_components.elro_connects_realtime.const import PROTOCOL_K1, PROTOCOL_K2

from .conftest import HUB_ID, K2_HOST, FakeK2Hub


def _frame(obj: dict[str, object]) -> bytes:
    return encrypt_message(json.dumps(obj))


async def test_detects_a_k2_hub(fake_k2_hub: FakeK2Hub) -> None:
    assert await detect.async_detect_protocol(K2_HOST, HUB_ID) == PROTOCOL_K2


async def test_a_silent_hub_is_taken_for_a_k1(fake_k2_hub: FakeK2Hub) -> None:
    fake_k2_hub.silent = True
    assert (
        await detect.async_detect_protocol(K2_HOST, HUB_ID, timeout=0.2) == PROTOCOL_K1
    )


async def test_detection_without_the_port_falls_back_to_k1(
    fake_k2_hub: FakeK2Hub,
) -> None:
    with patch("socket.socket.bind", side_effect=OSError("in use")):
        assert await detect.async_detect_protocol(K2_HOST, HUB_ID) == PROTOCOL_K1
    assert fake_k2_hub.received == []


@pytest.mark.parametrize(
    ("sender", "data", "verdict"),
    [
        ("10.0.0.5", b'{"x": 1}', None),  # another host: ignored
        (K2_HOST, b"{ST_answer_OK}", False),  # plain text: a K1
        (K2_HOST, b"", False),
        (K2_HOST, encrypt_message("not json at all"), None),
        # Our own request looping back is not an answer.
        (K2_HOST, _frame({"action": "IOT_KEY?", "devID": HUB_ID}), None),
        (K2_HOST, _frame({"action": "NODE_ACK", "devID": HUB_ID}), True),
        (K2_HOST, _frame({"action": "NODE_SEND", "devID": HUB_ID}), True),
    ],
)
async def test_detect_protocol_classifies_datagrams(
    sender: str, data: bytes, verdict: bool | None
) -> None:
    result: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
    protocol = detect._DetectProtocol(K2_HOST, result)
    protocol.datagram_received(data, (sender, 1025))
    assert (result.result() if result.done() else None) is verdict

    # Whatever arrives after the verdict changes nothing, and errors are logged.
    protocol.datagram_received(b"{", (K2_HOST, 1025))
    protocol.error_received(OSError("boom"))
    if verdict is not None:
        assert result.result() is verdict
    else:
        result.cancel()


async def test_discovery_finds_the_hub(
    hass: HomeAssistant, fake_k2_hub: FakeK2Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(discovery, "GLOBAL_BROADCAST", K2_HOST)
    hubs = await discovery.async_discover_hubs(hass, timeout=0.2)
    assert hubs == [discovery.DiscoveredHub(host=K2_HOST, device_id=HUB_ID)]
    # One broadcast per round, addressed to nobody in particular.
    assert [obj["devID"] for obj in fake_k2_hub.received] == ["NULL", "NULL"]


async def test_discovery_finds_nothing(
    hass: HomeAssistant, fake_k2_hub: FakeK2Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(discovery, "GLOBAL_BROADCAST", K2_HOST)
    fake_k2_hub.silent = True
    assert await discovery.async_discover_hubs(hass, timeout=0.1) == []

    with patch("socket.socket.bind", side_effect=OSError("in use")):
        assert await discovery.async_discover_hubs(hass, timeout=0.1) == []


async def test_broadcast_targets(hass: HomeAssistant) -> None:
    with patch(
        "homeassistant.components.network.async_get_ipv4_broadcast_addresses",
        return_value={
            ipaddress.IPv4Address("192.168.1.255"),
            ipaddress.IPv4Address("255.255.255.255"),
        },
    ):
        assert await discovery._async_broadcast_targets(hass) == [
            "255.255.255.255",
            "192.168.1.255",
        ]
    with patch(
        "homeassistant.components.network.async_get_ipv4_broadcast_addresses",
        side_effect=RuntimeError("network not set up"),
    ):
        assert await discovery._async_broadcast_targets(hass) == ["255.255.255.255"]


def test_discovery_protocol_only_collects_hub_answers() -> None:
    ack = {"action": "NODE_ACK", "devID": HUB_ID, "msg": {"CMD_CODE": 0}}
    protocol = discovery._DiscoveryProtocol()
    for data in (
        b"{ST_answer_OK}",  # a K1 answering in plain text
        _frame({"action": "IOT_KEY?", "devID": "NULL"}),  # our own broadcast
        _frame({**ack, "devID": "NULL"}),
        _frame({**ack, "msg": {"CMD_CODE": 19}}),
        _frame({**ack, "msg": "nonsense"}),
        _frame(ack),
        _frame(ack),  # the same hub again, over a second broadcast address
    ):
        protocol.datagram_received(data, ("192.168.1.20", 1025))
    protocol.error_received(OSError("boom"))
    assert protocol.hubs == {
        HUB_ID: discovery.DiscoveredHub(host="192.168.1.20", device_id=HUB_ID)
    }
