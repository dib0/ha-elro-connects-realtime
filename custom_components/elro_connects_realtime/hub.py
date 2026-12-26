"""ELRO Connects K1 hub communication.

The K1 speaks plain UTF-8 over UDP port 1025: an ``IOT_KEY?<device id>`` opens
the conversation, after which commands and replies are JSON objects of the form
``{"params": {"data": {"cmdId": ..., ...}}}``. Every data message the hub sends
has to be acknowledged with ``APP_answer_OK``.

K2 hubs are handled by :mod:`.k2_hub`, which wraps the
``elro-connects-k2-protocol`` library.
"""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import time
from typing import Any

from .const import (
    DEFAULT_APP_ID,
    DEFAULT_CTRL_KEY,
    DEFAULT_PORT,
    DEVICE_STATE_ALARM,
    DEVICE_STATE_CLOSED,
    DEVICE_STATE_NORMAL,
    DEVICE_STATE_OPEN,
    DEVICE_STATE_TEST_ALARM,
    DEVICE_STATE_UNKNOWN,
    K1_ALARM_TYPES,
    PROTOCOL_K1,
    STATE_CODE_NORMAL,
    STATE_CODES_ALARM,
    STATE_CODES_TEST,
    ElroCommands,
    ElroDeviceTypes,
)
from .device import ElroDevice
from .models import ElroHub

_LOGGER = logging.getLogger(__name__)

# How often the watchdog looks at the connection, and how long the hub may stay
# silent before it is reconnected. The coordinator polls every 30 seconds, so
# two minutes of silence is four unanswered polls.
WATCHDOG_INTERVAL = 30.0
SILENCE_BEFORE_RECONNECT = 120.0

# The conversation is also reopened on a fixed schedule, whether or not the hub
# has gone silent. Kept from the original implementation, which did not record
# what prompted it.
PERIODIC_RESET_INTERVAL = 4 * 60 * 60.0

# Pauses in the start-up sequence, kept from the original implementation: the
# hub answers asynchronously, so each request gets time to be answered before
# the next one goes out.
_CONNECT_SETTLE_SECONDS = 2.0
_REQUEST_SETTLE_SECONDS = 1.0

# Test alarm payloads for EQUIPMENT_CONTROL. Fire alarms use a different one.
_TEST_PAYLOAD = "BB000000"
_TEST_PAYLOAD_FIRE_ALARM = "17000000"
# Silences a sounding alarm. From jbouwh/lib-elro-connects (elro/k1/command.py,
# SILENCE_ALARM); not confirmed on hardware by this integration.
_SILENCE_PAYLOAD = "00000000"

# The hub fills the status of a device it has not heard from with FF.
_NO_READING = 0xFF


class _K1Protocol(asyncio.DatagramProtocol):
    """Hand every datagram to the hub that owns the socket."""

    def __init__(self, hub: ElroConnectsHub) -> None:
        self._hub = hub

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self._hub.handle_datagram(data, addr)

    def error_received(self, exc: Exception) -> None:
        # Typically ICMP "port unreachable" while the hub is rebooting. The
        # watchdog reconnects if the silence lasts.
        _LOGGER.debug("K1 UDP error: %s", exc)

    def connection_lost(self, exc: Exception | None) -> None:
        self._hub.handle_connection_lost(self, exc)


class ElroConnectsHub(ElroHub):
    """Communicate with an ELRO Connects K1 hub."""

    def __init__(
        self,
        host: str,
        device_id: str,
        ctrl_key: str = DEFAULT_CTRL_KEY,
        app_id: str = DEFAULT_APP_ID,
        port: int = DEFAULT_PORT,
    ) -> None:
        """Initialize the hub."""
        super().__init__(host, device_id)
        # Type codes already warned about; see _warn_unknown_type.
        self._unknown_types: set[str] = set()
        self._port = port
        self._ctrl_key = ctrl_key
        self._app_id = app_id

        self._transport: asyncio.DatagramTransport | None = None
        self._protocol: _K1Protocol | None = None
        # Resolved address of the hub; filled in on every (re)connect so the
        # send path never does a DNS lookup on the event loop.
        self._address: tuple[str, int] | None = None
        self._msg_id = 0
        self._running = False
        self._watchdog_task: asyncio.Task[None] | None = None
        self._periodic_reset_task: asyncio.Task[None] | None = None
        # The watchdog and the periodic reset can both decide to reconnect.
        self._connect_lock = asyncio.Lock()
        # time.monotonic() of the last datagram, for the watchdog.
        self._last_data_received = time.monotonic()

    @property
    def protocol(self) -> str:
        """Return current protocol."""
        return PROTOCOL_K1

    # -- lifecycle -----------------------------------------------------------

    async def async_start(self) -> None:
        """Start the hub connection."""
        if self._running:
            return

        self._running = True
        try:
            await self._async_connect()

            self._watchdog_task = asyncio.create_task(self._async_watchdog())
            self._periodic_reset_task = asyncio.create_task(
                self._async_periodic_reset()
            )

            # Names first, so a device already has its name by the time its
            # status creates the entities; then types and states.
            await asyncio.sleep(_CONNECT_SETTLE_SECONDS)
            await self.async_get_device_names()
            await asyncio.sleep(_REQUEST_SETTLE_SECONDS)
            await self.async_sync_devices()
            await asyncio.sleep(_REQUEST_SETTLE_SECONDS)
            await self.async_sync_device_status()

            _LOGGER.info("ELRO Connects K1 hub at %s started", self._host)
        except Exception:
            # Logged by the caller, which also knows whether it will retry.
            await self.async_stop()
            raise

    async def async_stop(self) -> None:
        """Stop the hub connection."""
        self._running = False

        for task in (self._watchdog_task, self._periodic_reset_task):
            if task is None or task.done():
                continue
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._watchdog_task = None
        self._periodic_reset_task = None

        self._close_transport()
        self._device_update_callbacks.clear()
        _LOGGER.debug("ELRO Connects K1 hub at %s stopped", self._host)

    async def _async_connect(self) -> None:
        """(Re)open the UDP socket and announce ourselves to the hub.

        Device state and the entities' callbacks are untouched, so this is also
        how a stalled conversation is restarted.
        """
        async with self._connect_lock:
            self._close_transport()

            loop = asyncio.get_running_loop()
            # Looked up again on every connect, so a hub configured by name is
            # followed to a new address.
            infos = await loop.getaddrinfo(
                self._host, self._port, family=socket.AF_INET, type=socket.SOCK_DGRAM
            )
            self._address = (str(infos[0][4][0]), self._port)

            # Any local port will do: unlike the K2, a K1 answers to wherever
            # the request came from. The socket is left unconnected so a reply
            # is accepted even if the hub sends it from another source port.
            self._transport, self._protocol = await loop.create_datagram_endpoint(
                lambda: _K1Protocol(self), local_addr=("0.0.0.0", 0)
            )
            _LOGGER.debug(
                "Connecting to K1 hub at %s:%d from %s",
                self._address[0],
                self._port,
                self._transport.get_extra_info("sockname"),
            )

            self._last_data_received = time.monotonic()
            self._send(f"IOT_KEY?{self._device_id}")

    def _close_transport(self) -> None:
        """Close the UDP socket, if there is one."""
        transport, self._transport, self._protocol = self._transport, None, None
        if transport is not None:
            transport.close()

    def handle_connection_lost(
        self, protocol: _K1Protocol, exc: Exception | None
    ) -> None:
        """Forget a socket asyncio closed underneath us (a fatal send error).

        The watchdog notices the missing transport on its next pass. A protocol
        that is not the current one belongs to a socket we closed ourselves.
        """
        if protocol is not self._protocol:
            return
        _LOGGER.warning("Connection to the K1 hub at %s lost: %s", self._host, exc)
        self._transport = None
        self._protocol = None

    async def _async_watchdog(self) -> None:
        """Reconnect when the socket is gone or the hub has gone silent.

        Polling is the coordinator's job; this only keeps the conversation
        alive. async_stop cancels the task, so the sleep is the only exit.
        """
        while True:
            await asyncio.sleep(WATCHDOG_INTERVAL)
            silent_for = time.monotonic() - self._last_data_received
            if self._transport is not None and silent_for < SILENCE_BEFORE_RECONNECT:
                continue
            # This is the line the K2 reports in the issue tracker keep
            # quoting, so it says which protocol is talking and what to do
            # about it: a K2 (SF50GA) hub answers nothing at all on the K1
            # protocol.
            _LOGGER.warning(
                "No data received from the K1 hub at %s for %.0f seconds, "
                "reconnecting (%d device(s) known). If this repeats and no "
                "devices appear, the hub may be a K2: remove it and add it "
                "again with the protocol set to K2",
                self._host,
                silent_for,
                len(self._devices),
            )
            await self._async_reconnect()

    async def _async_periodic_reset(self) -> None:
        """Reopen the conversation every PERIODIC_RESET_INTERVAL."""
        while True:
            await asyncio.sleep(PERIODIC_RESET_INTERVAL)
            _LOGGER.debug("Scheduled connection reset for the K1 hub at %s", self._host)
            await self._async_reconnect()

    async def _async_reconnect(self) -> None:
        """Reconnect from a background task, where a failure must not escape.

        A failed attempt (network down, name not resolving) leaves the hub
        without a transport, which the watchdog retries on its next pass.
        """
        try:
            await self._async_connect()
        except OSError as ex:
            _LOGGER.warning(
                "Could not reconnect to the K1 hub at %s: %s", self._host, ex
            )

    # -- sending -------------------------------------------------------------

    def _send(self, data: str) -> None:
        """Send one datagram to the hub."""
        if self._transport is None or self._address is None:
            raise ConnectionError(f"Not connected to the K1 hub at {self._host}")
        _LOGGER.debug("K1 --> %s:%d %s", *self._address, data)
        self._transport.sendto(data.encode("utf-8"), self._address)

    def _send_command(self, command: dict[str, Any]) -> None:
        """Wrap a command in the K1 message envelope and send it."""
        self._msg_id += 1
        self._send(
            json.dumps(
                {
                    "msgId": self._msg_id,
                    "action": "appSend",
                    "params": {
                        "devTid": self._device_id,
                        "ctrlKey": self._ctrl_key,
                        "appTid": self._app_id,
                        "data": command,
                    },
                }
            )
        )

    async def async_sync_device_status(self) -> None:
        """Ask the hub to push the current state of every device."""
        self._send_command(
            {"cmdId": ElroCommands.SYN_DEVICE_STATUS, "device_status": ""}
        )

    async def async_sync_devices(self) -> None:
        """Ask the hub for the type and status of every device."""
        self._send_command(
            {"cmdId": ElroCommands.GET_ALL_EQUIPMENT_STATUS, "device_status": ""}
        )

    async def async_get_device_names(self) -> None:
        """Ask the hub for the device names stored in it."""
        self._send_command({"cmdId": ElroCommands.GET_DEVICE_NAME, "device_ID": 0})

    async def async_test_device_alarm(self, device_id: int) -> None:
        """Sound the test alarm of one device."""
        device = self._devices.get(device_id)
        if device is None:
            _LOGGER.error("Cannot test device %d: unknown device", device_id)
            return

        self._send_command(
            {
                "cmdId": ElroCommands.EQUIPMENT_CONTROL,
                "device_ID": device_id,
                "device_status": (
                    _TEST_PAYLOAD_FIRE_ALARM
                    if device.k1_type == ElroDeviceTypes.FIRE_ALARM
                    else _TEST_PAYLOAD
                ),
            }
        )

    async def async_silence_device_alarm(self, device_id: int) -> None:
        """Silence the sounding alarm of one device."""
        device = self._devices.get(device_id)
        if device is None:
            _LOGGER.error("Cannot silence device %d: unknown device", device_id)
            return
        if not device.supports_silence:
            _LOGGER.warning(
                "Device %d (type %s) has no alarm to silence",
                device_id,
                device.device_type,
            )
            return

        self._send_command(
            {
                "cmdId": ElroCommands.EQUIPMENT_CONTROL,
                "device_ID": device_id,
                "device_status": _SILENCE_PAYLOAD,
            }
        )
        _LOGGER.info("Sent silence to device %d", device_id)

    # -- receiving -----------------------------------------------------------

    def handle_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        """Process one datagram. Never raises: this is the UDP receive callback."""
        self._last_data_received = time.monotonic()
        try:
            reply = data.decode("utf-8").strip()
        except UnicodeDecodeError:
            _LOGGER.warning(
                "K1 <-- %s:%d %d byte(s) that are not UTF-8: %s",
                addr[0],
                addr[1],
                len(data),
                data[:60].hex(),
            )
            return

        # Logged in full: a device status reply runs well past the first 100
        # characters, and the device list is the part worth having when someone
        # reports missing devices.
        _LOGGER.debug("K1 <-- %s:%d %s", addr[0], addr[1], reply)

        if reply == "{ST_answer_OK}":
            # The answer to IOT_KEY?; it is not JSON despite the braces.
            return
        if not reply.startswith("{"):
            return

        try:
            message = json.loads(reply)
        except json.JSONDecodeError as ex:
            _LOGGER.warning("K1 message from %s is not valid JSON (%s)", addr[0], ex)
            return
        try:
            command = message["params"]["data"]
        except (KeyError, TypeError):
            # Valid JSON without a data block: nothing to act on or acknowledge.
            return
        if not isinstance(command, dict):
            return

        try:
            self._handle_command(command)
            # Every data message is acknowledged once it has been handled.
            self._send("APP_answer_OK")
        except Exception:  # pylint: disable=broad-except
            _LOGGER.exception("Failed to handle K1 message: %s", reply)

    def _handle_command(self, command: dict[str, Any]) -> None:
        """Dispatch the data block of a K1 message on its cmdId."""
        cmd_id = command.get("cmdId")
        if cmd_id == ElroCommands.DEVICE_STATUS_UPDATE:
            self._handle_device_status_update(command)
        elif cmd_id == ElroCommands.DEVICE_ALARM_TRIGGER:
            self._handle_device_alarm_trigger(command)
        elif cmd_id == ElroCommands.DEVICE_NAME_REPLY:
            self._handle_device_name_reply(command)

    def _handle_device_status_update(self, data: dict[str, Any]) -> None:
        """Handle a device status update (cmdId 19)."""
        # The hub also sends records named "STATUES"; those are not devices.
        if data.get("device_name") == "STATUES":
            return

        device_id = data.get("device_ID")
        if not isinstance(device_id, int):
            return

        device = self._get_or_create_device(device_id)
        device.device_type = data.get("device_name")
        if device.device_type and device.k1_type is None:
            self._warn_unknown_type(device)
        self._apply_status(device, str(data.get("device_status") or ""))
        device.touch()
        _LOGGER.debug("K1: Updated device %d: %s", device_id, device.state)
        self._notify_device_update(device)

    @staticmethod
    def _apply_status(device: ElroDevice, status: str) -> None:
        """Decode a K1 status field onto the device.

        The status is [signal][battery][state][value], one hex byte each. A hub
        that has not heard from a device fills the whole field with FF, so a
        signal of FF means no contact rather than a strong link and is reported
        as unknown. The battery byte goes to the device as it is: anything above
        100 is passed on, and the battery sensor reports that as unknown.

        Of the state byte only normal, alarm and test are told apart. A fault,
        a low battery and a silenced alarm are all reported as unknown; the
        byte itself is in the state_code attribute of the alarm entity.
        """
        device.raw_status = status or None

        if len(status) >= 2:
            try:
                signal = int(status[0:2], 16)
            except ValueError:
                device.signal_bars = None
            else:
                device.signal_bars = None if signal == _NO_READING else signal

        if len(status) < 4:
            return
        try:
            device.report_battery(int(status[2:4], 16))
        except ValueError:
            pass

        if len(status) < 6:
            return
        # The state byte. On a longer field everything up to the trailing value
        # byte counts, which for the usual 8 characters is the same thing.
        state_code = (status[4:-2] if len(status) > 6 else status[4:]).upper()
        device_type = device.k1_type
        if device_type == ElroDeviceTypes.DOOR_WINDOW_SENSOR:
            device.state = (
                DEVICE_STATE_CLOSED
                if state_code == STATE_CODE_NORMAL
                else DEVICE_STATE_OPEN
            )
        elif device_type is not None and device_type not in K1_ALARM_TYPES:
            # A temperature sensor: what its status bytes mean is not known.
            device.state = DEVICE_STATE_UNKNOWN
        elif state_code in STATE_CODES_ALARM:
            device.state = DEVICE_STATE_ALARM
        elif state_code in STATE_CODES_TEST:
            device.state = DEVICE_STATE_TEST_ALARM
        elif state_code == STATE_CODE_NORMAL:
            device.state = DEVICE_STATE_NORMAL
        else:
            device.state = DEVICE_STATE_UNKNOWN

    def _warn_unknown_type(self, device: ElroDevice) -> None:
        """Log, once per type code, that a device has a type nobody knows."""
        code = str(device.device_type)
        if code in self._unknown_types:
            return
        self._unknown_types.add(code)
        _LOGGER.warning(
            "K1 device %d reports type code %s, which this integration does not "
            "know: it gets no alarm entity. Please report the code and what the "
            "device is at https://github.com/dib0/ha-elro-connects-realtime/issues",
            device.id,
            code,
        )

    def _handle_device_alarm_trigger(self, data: dict[str, Any]) -> None:
        """Handle an alarm trigger (cmdId 25).

        The sub-device ID is the two bytes at offset 6 of answer_content. The
        rest of the payload is not decoded: whether it tells a test from a real
        alarm, as the K2's alarm frame does, has not been established, so every
        trigger counts as an alarm. The payload goes out with the alarm event.
        """
        answer_content = str(data.get("answer_content") or "")
        if len(answer_content) < 10:
            return
        try:
            device_id = int(answer_content[6:10], 16)
        except ValueError:
            return

        device = self._get_or_create_device(device_id)
        device.state = DEVICE_STATE_ALARM
        device.touch()
        _LOGGER.warning("ALARM! Device ID %d (%s)", device_id, device.name or "Unknown")
        self._notify_device_update(device)
        self._notify_alarm(device, None, answer_content)

    def _handle_device_name_reply(self, data: dict[str, Any]) -> None:
        """Handle a device name reply (cmdId 17).

        answer_content is the sub-device ID (two bytes) followed by the name
        (16 bytes), all hex; "NAME_OVER" ends the list.
        """
        answer_content = str(data.get("answer_content") or "")
        if answer_content == "NAME_OVER" or len(answer_content) < 36:
            return
        try:
            device_id = int(answer_content[0:4], 16)
        except ValueError:
            return

        name = _decode_name(answer_content[4:36])
        if not name:
            return
        device = self._get_or_create_device(device_id)
        device.name = name
        device.touch()
        _LOGGER.debug("K1: Device %d name: %s", device_id, name)
        self._notify_device_update(device)


def _decode_name(name_hex: str) -> str:
    """Decode the 16-byte name field of a name reply.

    The hub pads the name with NUL, "@" and "$", which are dropped.
    """
    try:
        raw = bytes.fromhex(name_hex)
    except ValueError:
        return ""
    return "".join(chr(byte) for byte in raw if byte != 0 and chr(byte) not in "@$")
