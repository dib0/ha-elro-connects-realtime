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


def registry_device(hass: Any, entry_id: str, identifier: str) -> Any:
    """Return an entry's registry device by its identifier, or None.

    Goes through the entry's device list, which works the same way on every
    Home Assistant version the integration supports.
    """
    from homeassistant.helpers import device_registry as dr

    from custom_components.elro_connects_realtime.const import DOMAIN

    for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry_id):
        if (DOMAIN, identifier) in device.identifiers:
            return device
    return None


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


# --- K2 ---------------------------------------------------------------------

# The fake K2 hub listens on a second loopback address. A K2 conversation needs
# the same UDP port on both ends, and binding the hub to an address of its own
# lets it share that port with the integration's wildcard socket.
K2_HOST = "127.0.0.2"


class FakeK2Hub(asyncio.DatagramProtocol):
    """A K2 hub, speaking the XOR-framed protocol through the real library."""

    def __init__(self) -> None:
        self.transport: asyncio.DatagramTransport | None = None
        self.port = 0
        self.received: list[dict[str, Any]] = []
        self.client: tuple[str, int] | None = None
        # What kind of hub to play.
        self.silent = False  # answers nothing at all
        self.acks_activation = True
        self.hub_id = HUB_ID
        # 14-character sync records: heat alarm 1 and door sensor 2.
        self.records = ["010003405FAA00", "020101305FAA00"]
        self.names = {1: "Hallway"}

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        from elro_connects_k2_protocol.protocol import decrypt_message

        _text, obj = decrypt_message(data)
        if obj is None:
            return
        self.received.append(obj)
        self.client = addr
        if self.silent:
            return
        action = obj.get("action")
        if action == "IOT_KEY?":
            if self.acks_activation and obj.get("devID") in ("NULL", self.hub_id):
                self.send({"action": "NODE_ACK", "msg": {"CMD_CODE": 0}})
        elif action == "APP_SEND" and self.acks_activation:
            # A hub that has not armed its session drops commands in silence.
            code = obj["msg"]["CMD_CODE"]
            if code == 54 and self.records:
                self.node_send(55, "".join(self.records), "")
            elif code == 24:
                for sub_id, name in self.names.items():
                    field = (name + "$").rjust(16, "@").encode("gbk").hex()
                    self.node_send(17, "", f"{sub_id:04X}{field}")
                self.node_send(17, "", "NAME_OVER")

    def send(self, obj: dict[str, Any]) -> None:
        from elro_connects_k2_protocol.protocol import encrypt_message

        assert self.transport is not None and self.client is not None
        obj = {"devID": self.hub_id, **obj}
        self.transport.sendto(
            encrypt_message(json.dumps(obj, separators=(",", ":"))), self.client
        )

    def send_bytes(self, data: bytes) -> None:
        assert self.transport is not None and self.client is not None
        self.transport.sendto(data, self.client)

    def node_send(self, cmd_code: int, data_str1: str, data_str2: str) -> None:
        self.send(
            {
                "action": "NODE_SEND",
                "msg": {
                    "msg_ID": 1,
                    "CMD_CODE": cmd_code,
                    "data_str1": data_str1,
                    "data_str2": data_str2,
                },
            }
        )

    def commands(self, cmd_code: int) -> list[dict[str, Any]]:
        return [
            obj["msg"]
            for obj in self.received
            if obj.get("action") == "APP_SEND" and obj["msg"]["CMD_CODE"] == cmd_code
        ]


@pytest.fixture
async def fake_k2_hub(
    socket_enabled: None, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[FakeK2Hub]:
    """Run a fake K2 hub and point everything that says "port 1025" at it."""
    import socket

    import pytest_socket
    from elro_connects_k2_protocol import gateway

    from custom_components.elro_connects_realtime import detect, discovery, k2_hub

    # The test harness only lets sockets connect to 127.0.0.1; it resets this
    # before every test.
    pytest_socket.socket_allow_hosts(["127.0.0.1", K2_HOST])

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.setblocking(False)
    sock.bind((K2_HOST, 0))
    port = sock.getsockname()[1]

    loop = asyncio.get_running_loop()
    transport, protocol = await loop.create_datagram_endpoint(FakeK2Hub, sock=sock)
    protocol.port = port

    for module in (gateway, detect, discovery, k2_hub):
        monkeypatch.setattr(module, "UDP_PORT", port)
    # The library waits out fixed collect windows; a loopback hub answers at once.
    monkeypatch.setattr(gateway, "_SYNC_COLLECT_SECONDS", 0.15)
    monkeypatch.setattr(gateway, "_NAME_COLLECT_SECONDS", 0.15)
    monkeypatch.setattr(gateway, "_ACTIVATION_TIMEOUT", 0.1)
    try:
        yield protocol
    finally:
        transport.close()


# --- Home Assistant level helpers -------------------------------------------


def state_of(hass: Any, entity_id: str) -> str:
    """Return the state of an entity that has to exist."""
    state = hass.states.get(entity_id)
    assert state is not None, f"{entity_id} does not exist"
    return state.state


def entry_for(protocol: str, hub_id: str = HUB_ID) -> Any:
    """Return a config entry for a hub on the loopback interface."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.elro_connects_realtime.const import DOMAIN

    return MockConfigEntry(
        domain=DOMAIN,
        unique_id=hub_id,
        data={"host": "127.0.0.1", "device_id": hub_id, "protocol": protocol},
    )


class FakeGateway:
    """Stands in for the protocol library's K2Gateway."""

    instances: list[FakeGateway] = []

    def __init__(self, ip: str, device_name: str) -> None:
        from elro_connects_k2_protocol.parser import parse_status_record

        self.sync_result: dict[int, Any] = {}
        for record in ("010003405FAA00", "020101305FAA00"):
            device = parse_status_record(record)
            assert device is not None
            self.sync_result[device.sub_id] = device
        self.callbacks: list[Any] = []
        self.activations = 0
        self.max_concurrent_activations = 0
        self._activating = 0
        # What activate() reports: whether the hub acknowledged.
        self.armed = True
        self.fail_connect = False
        self.actions: list[tuple[int, str]] = []
        self.connected = False
        FakeGateway.instances.append(self)

    async def connect(self) -> None:
        if self.fail_connect:
            raise OSError("UDP port in use")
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
        return self.armed

    async def sync_devices(self) -> dict[int, Any]:
        await asyncio.sleep(0.02)
        return dict(self.sync_result)

    async def sync_device_names(self) -> dict[int, str]:
        return {1: "Hallway"}

    def add_update_callback(self, callback: Any) -> None:
        self.callbacks.append(callback)

    def remove_update_callback(self, callback: Any) -> None:
        self.callbacks.remove(callback)

    @property
    def devices(self) -> dict[int, Any]:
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
    from custom_components.elro_connects_realtime import k2_hub

    monkeypatch.setattr(k2_hub, "K2Gateway", FakeGateway)
    return FakeGateway
