"""Shared fixtures: a fake K1 hub that speaks the real protocol over UDP."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import pytest

HUB_ID = "ST_aabbccddeeff"


@pytest.fixture(autouse=True)
def _enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Let Home Assistant load the integration from custom_components/."""


def name_reply(sub_id: int, name: str) -> dict[str, Any]:
    """Build the data block of a K1 device name reply."""
    padded = name.encode().hex() + "40" * (16 - len(name))
    return {"cmdId": 17, "answer_content": f"{sub_id:04X}{padded}"}


def status_update(sub_id: int, device_type: str, status: str) -> dict[str, Any]:
    """Build the data block of a K1 device status update."""
    return {
        "cmdId": 19,
        "device_ID": sub_id,
        "device_name": device_type,
        "device_status": status,
    }


class FakeK1Hub(asyncio.DatagramProtocol):
    """A K1 hub on a loopback UDP port.

    Answers the opening query and the two list requests the way a real hub
    does, and records everything it is sent.
    """

    def __init__(self) -> None:
        self.transport: asyncio.DatagramTransport | None = None
        self.received: list[str] = []
        self.commands: list[dict[str, Any]] = []
        self.client: tuple[str, int] | None = None
        # Set to False to play a hub that has stopped answering.
        self.answering = True
        self.names = {1: "Kitchen", 2: "Front door"}
        self.statuses = {
            1: ("0005", "0464AA00"),  # fire alarm, 4 bars, 100 %, normal
            2: ("0101", "0350AA00"),  # door sensor, 3 bars, 80 %, closed
        }

    @property
    def port(self) -> int:
        assert self.transport is not None
        return int(self.transport.get_extra_info("sockname")[1])

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        text = data.decode()
        self.received.append(text)
        self.client = addr
        if not self.answering:
            return
        if text.startswith("IOT_KEY?"):
            self.send_raw("{ST_answer_OK}")
            return
        if not text.startswith("{"):
            return
        command = json.loads(text)["params"]["data"]
        self.commands.append(command)
        if command["cmdId"] == 14:
            for sub_id, name in self.names.items():
                self.push(name_reply(sub_id, name))
            self.push({"cmdId": 17, "answer_content": "NAME_OVER"})
        elif command["cmdId"] == 15:
            for sub_id, (device_type, status) in self.statuses.items():
                self.push(status_update(sub_id, device_type, status))

    def send_raw(self, text: str | bytes) -> None:
        assert self.transport is not None and self.client is not None
        payload = text if isinstance(text, bytes) else text.encode()
        self.transport.sendto(payload, self.client)

    def push(self, command: dict[str, Any]) -> None:
        """Send a data message, as the hub does for replies and alarms alike."""
        self.send_raw(json.dumps({"msgId": 1, "params": {"data": command}}))

    def count(self, text: str) -> int:
        return sum(1 for item in self.received if item == text)


@pytest.fixture
async def fake_k1_hub(socket_enabled: None) -> AsyncIterator[FakeK1Hub]:
    """Run a fake K1 hub for the duration of a test."""
    loop = asyncio.get_running_loop()
    transport, protocol = await loop.create_datagram_endpoint(
        FakeK1Hub, local_addr=("127.0.0.1", 0)
    )
    try:
        yield protocol
    finally:
        transport.close()


@pytest.fixture(autouse=True)
def _fast_k1_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shrink the pauses that give a real hub time to answer."""
    from custom_components.elro_connects_realtime import hub

    monkeypatch.setattr(hub, "_CONNECT_SETTLE_SECONDS", 0.05)
    monkeypatch.setattr(hub, "_REQUEST_SETTLE_SECONDS", 0.05)
