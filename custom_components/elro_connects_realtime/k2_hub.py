"""ELRO Connects K2 hub, backed by the elro-connects-k2-protocol library.

All K2 wire handling (XOR framing, CMD_CODE routing, status decoding, device
profiles) lives in ``elro_connects_k2_protocol``. This module only adapts that
library's ``K2Gateway`` to the ``ElroHub`` interface the rest of this
integration expects: a ``dict[int, ElroDevice]`` plus update callbacks, exactly
like the K1 ``ElroConnectsHub``.

Library: https://github.com/ldebruijn/elro-connects-k2-protocol
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
from datetime import datetime, timezone
from typing import Any, NamedTuple

from elro_connects_k2_protocol.gateway import K2Gateway
from elro_connects_k2_protocol.models import (
    AlarmState,
    DeviceCapability,
    SubDevice,
    UpdateSource,
)
from elro_connects_k2_protocol.protocol import UDP_PORT, decrypt_message

from .const import (
    DEVICE_STATE_ALARM,
    DEVICE_STATE_CLOSED,
    DEVICE_STATE_NORMAL,
    DEVICE_STATE_OPEN,
    DEVICE_STATE_TEST_ALARM,
    DEVICE_STATE_UNKNOWN,
    K2_KEEPALIVE_SECONDS,
    PROTOCOL_K2,
    STATE_CODES_ALARM,
    STATE_CODES_SILENCED,
    STATE_CODES_TEST,
)
from .device import ElroDevice
from .models import ElroHub

_LOGGER = logging.getLogger(__name__)

# Alarm states that mean "this sensor is reporting its hazard/open condition".
# ElroDevice.alarm_state holds the name of a library AlarmState, or one of the
# names below where this integration reads the state byte itself.
#
# The library knows AA, 55, 50, BB and 11. A detector also reports 19 for real
# smoke, 17 for a press on its test button and 1B once silenced (GitHub issue
# #8), all of which the library hands over as UNKNOWN. And its ALERT (BB) is
# what a heat or CO alarm sends for a test press, so that is named TEST as well.
ALARM_STATE_TEST = "TEST"

# The names that turn a binary sensor on. OPEN and OPEN_VARIANT are the
# alternate open encodings used by GS320 series contact sensors. ALERT is in
# the set for those contact sensors only: on a detector it has become TEST.
TRIGGERED_ALARM_STATES = frozenset(
    state.name
    for state in (
        AlarmState.ALARM,
        AlarmState.ALERT,
        AlarmState.OPEN,
        AlarmState.OPEN_VARIANT,
    )
)

# Capabilities whose binary sensor is not a hazard: a contact sensor, and the
# two a thermostat reports, which repurposes the state byte altogether.
_NOT_A_HAZARD = frozenset({"door", "valve", "window"})

# The hub announces a sounding detector with a frame of its own rather than a
# status push, and that frame carries no CMD_CODE at all - only a deviceID (a
# hub-internal number, not the sub-device) and this payload. The protocol
# library dispatches on CMD_CODE, so it decodes the frame, acknowledges it and
# then drops it; the wrapper below picks it out by field name instead.
_ALARM_MESSAGE_FIELD = "alarmMessage"

# CMD_CODEs the protocol library routes itself, so anything else can be logged
# once instead of silently dropped. 0 is the NODE_ACK the library has consumed
# as its activation acknowledgement since 0.1.1.
_LIBRARY_CMD_CODES = frozenset({0, 11, 13, 17, 19, 55, 56, 62, 66})

# How much of an undecodable datagram to hex-dump. Long enough to recognise a
# frame (the XOR seed plus the start of the JSON), short enough not to flood the
# log with whatever else is broadcasting on port 1025.
_HEXDUMP_BYTES = 64


class ElroK2Hub(ElroHub):
    """Communicate with an ELRO Connects K2 hub through the protocol library."""

    def __init__(self, host: str, device_id: str) -> None:
        """Initialize the hub."""
        super().__init__(host, device_id)
        self._gateway = K2Gateway(host, device_id)
        # The library dispatches only the CMD_CODEs in _LIBRARY_CMD_CODES, which
        # leaves the alarm trigger unhandled, and it offers no raw-frame hook.
        # _on_message is resolved on the gateway instance for every datagram, so
        # assigning here shadows the method for this instance only.
        self._gateway_on_message = self._gateway._on_message
        # setattr, not a plain assignment: mypy rejects assigning over a method,
        # but only when it can resolve the library's types. An inline ignore
        # would then become an unused-ignore error in a lint environment without
        # the library installed, which is the same trap the mypy overrides in
        # pyproject.toml document for imports.
        setattr(self._gateway, "_on_message", self._on_gateway_message)
        # Same trick for the send path, so debug logging shows both directions of
        # the conversation and not just what came back.
        self._gateway_send = self._gateway._send
        setattr(self._gateway, "_send", self._send_and_log)
        # Traffic counters, reported with the "no devices" warning below: they are
        # what separates "nothing reaches us at all" (firewall, port 1025 taken,
        # hub on another subnet) from "frames arrive but say nothing useful".
        self._frames_sent = 0
        self._frames_received = 0
        self._frames_undecodable = 0
        self._last_frame_received: datetime | None = None
        # Result of the last activate(): True once the hub has acked an
        # activation ping, False if it never did, None before the first attempt.
        # An un-armed hub drops every command it is sent without answering, so
        # this is the difference between "no devices paired" and "the hub is not
        # listening to us" - see async_sync_devices.
        self._session_armed: bool | None = None
        self._running = False
        self._keepalive_task: asyncio.Task[None] | None = None
        # Serialises every exchange with the hub. The library keeps one set of
        # collect buffers and one pending activation acknowledgement per
        # gateway, so two overlapping syncs (scheduled poll + service call)
        # would interleave, and two overlapping activations would leave one of
        # them waiting for an acknowledgement the other consumed.
        self._sync_lock = asyncio.Lock()

    @property
    def protocol(self) -> str:
        """Return current protocol."""
        return PROTOCOL_K2

    @property
    def session_armed(self) -> bool | None:
        """Return whether the hub acked our last activation ping.

        None before the first attempt. False means the hub is ignoring us: it
        arms its session only once it has processed a targeted IOT_KEY? from
        this host, and until then it drops APP_SEND silently. A ``devID`` that
        does not match the hub exactly is the usual reason.
        """
        return self._session_armed

    @property
    def frames_received(self) -> int:
        """Return how many datagrams have arrived from anywhere since start.

        Zero means the socket has been silent, which is what separates "the hub
        cannot reach us" from "the hub answers but reports nothing" - the two
        halves of the repair issue raised in issues.py.
        """
        return self._frames_received

    async def async_start(self) -> None:
        """Start the hub connection and fetch the initial device state."""
        if self._running:
            return

        self._running = True

        try:
            self._gateway.add_update_callback(self._handle_gateway_update)
            _LOGGER.debug(
                "Connecting to K2 hub %s at %s:%d (local UDP port %d)",
                self._device_id,
                self._host,
                UDP_PORT,
                UDP_PORT,
            )
            await self._gateway.connect()
            self._instrument_transport()
            self._log_socket_details()

            # CMD_CODE 54 -> 55/56, followed by the nickname sync (24 -> 17).
            await self.async_sync_devices()

            self._keepalive_task = asyncio.create_task(self._async_keepalive())

            _LOGGER.info(
                "ELRO Connects K2 hub at %s started (%d device(s))",
                self._host,
                len(self._devices),
            )
        except Exception:
            # Logged by the caller, which also knows whether it will retry.
            await self.async_stop()
            raise

    async def async_stop(self) -> None:
        """Stop the hub connection."""
        self._running = False

        if self._keepalive_task and not self._keepalive_task.done():
            self._keepalive_task.cancel()
            try:
                await self._keepalive_task
            except asyncio.CancelledError:
                pass
        self._keepalive_task = None

        # Guarded: the library raises on a callback it does not have, and
        # stopping twice must not fail.
        try:
            self._gateway.remove_update_callback(self._handle_gateway_update)
        except ValueError:
            pass
        await self._gateway.disconnect()

        self._device_update_callbacks.clear()
        _LOGGER.debug("ELRO Connects K2 hub at %s stopped", self._host)

    async def _async_activate(self) -> bool:
        """Re-activate the session and remember whether the hub acknowledged.

        The hub ignores APP_SEND until the session has been activated. Callers
        hold _sync_lock.
        """
        self._session_armed = await self._gateway.activate()
        return self._session_armed

    async def async_sync_devices(self) -> None:
        """Refresh every device (CMD_CODE 54) and their names (CMD_CODE 24)."""
        async with self._sync_lock:
            # The library retries the sync itself when the activation went
            # unacknowledged, so a False here is diagnosis rather than something
            # to act on.
            await self._async_activate()
            devices = await self._gateway.sync_devices()

        if not devices:
            # sync_devices() returns whatever it collected before its timeout,
            # so a hub that never answered is an empty dict rather than an
            # error. Left silent, every device just quietly goes stale.
            _LOGGER.warning(
                "K2 sync returned no devices; the hub at %s did not answer "
                "CMD_CODE 54 (devices will go unavailable if this persists). "
                "%s. Enable debug logging in the integration options to see "
                "every frame",
                self._host,
                self.traffic_summary(),
            )
        else:
            _LOGGER.debug(
                "K2 sync returned %d device(s): %s",
                len(devices),
                ", ".join(
                    f"{sub_id}={sub_device.profile.name}"
                    f"/{sub_device.raw_type}"
                    f"/{sub_device.alarm_state.name}"
                    f"/{sub_device.battery_pct}%"
                    for sub_id, sub_device in sorted(devices.items())
                ),
            )

        for sub_id, sub_device in devices.items():
            self._update_device(sub_id, sub_device)

    async def async_sync_device_status(self) -> None:
        """Refresh device status.

        The library's sync fetches status and names in one go, so this is the
        same call as ``async_sync_devices``.
        """
        await self.async_sync_devices()

    async def async_get_device_names(self) -> None:
        """Fetch the sub-device nicknames stored in the hub (CMD_CODE 24 -> 17)."""
        async with self._sync_lock:
            await self._async_activate()
            names = await self._gateway.sync_device_names()

        _LOGGER.debug("K2 name sync returned %d name(s): %s", len(names), names)

        for sub_id, name in names.items():
            device = self._devices.get(sub_id)
            if device is None or not name or device.name == name:
                continue
            device.name = name
            device.touch()
            _LOGGER.debug("K2: Device %d name: %s", sub_id, name)
            self._notify_device_update(device)

    async def async_test_device_alarm(self, device_id: int) -> None:
        """Trigger the test alarm on a device (CMD_CODE 1)."""
        await self._async_device_action(device_id, "alarm test")

    async def async_silence_device_alarm(self, device_id: int) -> None:
        """Silence the sounding alarm of a device (CMD_CODE 1).

        The payload is the one the vendor app sends from a detector's detail
        screen, taken from the device profile in the protocol library. It has
        not been confirmed on hardware by this integration.
        """
        await self._async_device_action(device_id, "silence")

    async def _async_device_action(self, device_id: int, what: str) -> None:
        """Send a device its test or its silence payload, if it has one."""
        sub_device = self._gateway.devices.get(device_id)
        if sub_device is None:
            _LOGGER.error(
                "Cannot send %s to device %d: unknown device", what, device_id
            )
            return

        profile = sub_device.profile
        action = profile.mute_action if what == "silence" else profile.test_action
        if action is None:
            _LOGGER.warning(
                "Device %d (%s) does not support %s%s",
                device_id,
                profile.name,
                "an " if what[0] in "aeiou" else "",
                what,
            )
            return

        async with self._sync_lock:
            await self._async_activate()
            self._gateway.send_device_action(device_id, action)
        _LOGGER.info("Sent %s to device %d (payload %s)", what, device_id, action)

    async def _async_keepalive(self) -> None:
        """Re-activate the session so the hub keeps accepting commands.

        async_stop cancels this task, so the sleep is the only exit point.
        """
        while True:
            await asyncio.sleep(K2_KEEPALIVE_SECONDS)
            _LOGGER.debug("K2 keepalive: %s", self.traffic_summary())
            if self._sync_lock.locked():
                # A sync or a command is in flight, and each of those starts
                # with an activation of its own.
                continue
            try:
                async with self._sync_lock:
                    await self._async_activate()
            except Exception as ex:  # pylint: disable=broad-except
                _LOGGER.error("Error in K2 keepalive: %s", ex)

    def _instrument_transport(self) -> None:
        """Log every inbound datagram, including the ones the library discards.

        ``_K2Protocol.datagram_received`` drops anything ``decrypt_message``
        cannot turn into a JSON object, without a word in the log, so a hub that
        answers with something unexpected looks exactly like a hub that answers
        nothing at all. The library builds a fresh protocol object on every
        ``connect()``, hence the re-instrumentation after each one; asyncio looks
        ``datagram_received`` up on the instance, so shadowing it there is enough.
        """
        protocol = getattr(self._gateway, "_protocol", None)
        if protocol is None:
            _LOGGER.debug("No UDP protocol object to instrument for frame logging")
            return
        if getattr(protocol, "_elro_frame_logging", False):
            return

        original = protocol.datagram_received

        def datagram_received(data: bytes, addr: tuple[str, int]) -> None:
            self._log_datagram(data, addr)
            original(data, addr)

        setattr(protocol, "datagram_received", datagram_received)
        setattr(protocol, "_elro_frame_logging", True)

    def _log_socket_details(self) -> None:
        """Log which local address the hub conversation is bound to.

        A K2 only answers requests that came from local port 1025, so a socket
        that ended up somewhere else explains total silence. The route lookup
        adds the source address the kernel will use towards the hub, which is how
        a container bridged onto its own subnet (where the hub's replies never
        come back) shows up.
        """
        if not _LOGGER.isEnabledFor(logging.DEBUG):
            return

        transport = getattr(self._gateway, "_transport", None)
        sock = transport.get_extra_info("socket") if transport is not None else None
        try:
            bound = sock.getsockname() if sock is not None else None
        except OSError as ex:
            bound = f"unavailable ({ex})"
        _LOGGER.debug(
            "K2 socket bound to %s, talking to %s:%d (local route: %s)",
            bound,
            self._host,
            UDP_PORT,
            self._route_source_address(),
        )

    def _route_source_address(self) -> str:
        """Return the local address the kernel would send from, for logging."""
        try:
            # Only for a literal address: a hostname would have to be resolved,
            # and that blocks the event loop.
            ipaddress.ip_address(self._host)
        except ValueError:
            return "not checked (host is a name, not an address)"
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                # UDP connect() only picks a route; it sends nothing.
                probe.connect((self._host, UDP_PORT))
                return "%s:%d" % probe.getsockname()
        except OSError as ex:
            return f"unavailable ({ex})"

    def traffic_summary(self) -> str:
        """One-line UDP traffic tally for the warnings that need the context."""
        if self._frames_received == 0:
            return (
                f"nothing at all has been received from {self._host} since start "
                f"({self._frames_sent} frame(s) sent); check that UDP port "
                f"{UDP_PORT} is reachable in both directions and not already in "
                "use on this host"
            )
        if self._session_armed is False:
            session = (
                "; the hub answers but has never acknowledged an activation "
                f"ping, so it drops every command sent to it - check that the "
                f"Device ID {self._device_id!r} matches the hub exactly"
            )
        else:
            session = ""
        return (
            f"{self._frames_sent} frame(s) sent, {self._frames_received} received "
            f"({self._frames_undecodable} undecodable), last one at "
            f"{self._last_frame_received}{session}"
        )

    def _send_and_log(self, message: str) -> None:
        """Log an outgoing frame, then hand it to the library to send."""
        self._frames_sent += 1
        _LOGGER.debug("K2 --> %s:%d %s", self._host, UDP_PORT, message)
        self._gateway_send(message)

    def _log_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        """Log one received datagram. Never raises: this sits in the RX path."""
        try:
            self._frames_received += 1
            self._last_frame_received = datetime.now(timezone.utc)
            from_hub = addr[0] == self._host
            # Decoded even with debug off: the undecodable case is warned about
            # either way, and the traffic rate here is a few frames a minute.
            text, obj = decrypt_message(data)
            if obj is None:
                self._frames_undecodable += 1
                # Warning only for the hub itself; port 1025 also sees discovery
                # broadcasts from unrelated devices, and those are not a fault.
                log = _LOGGER.warning if from_hub else _LOGGER.debug
                log(
                    "K2 <-- %s:%d %d byte(s) that did not decode: hex=%s text=%r",
                    addr[0],
                    addr[1],
                    len(data),
                    data[:_HEXDUMP_BYTES].hex(),
                    text[:200],
                )
                return

            _LOGGER.debug(
                "K2 <-- %s:%d%s %s",
                addr[0],
                addr[1],
                "" if from_hub else " (not our hub)",
                text,
            )
        except Exception as ex:  # pragma: no cover - logging must not break RX
            _LOGGER.debug("Could not log received datagram from %s: %s", addr, ex)

    def _on_gateway_message(self, obj: dict[str, Any], source_ip: str) -> None:
        """See every decoded frame, then let the library handle it as usual.

        The library is called first so its automatic ACK goes back to the hub
        without waiting on anything here, and a failure in there does not stop
        the frame from being inspected below - a frame the library chokes on is
        exactly the kind this wrapper exists for. Its exception is logged and
        swallowed: this runs from the UDP receive callback, so propagating it
        would only reach asyncio's exception handler.

        Not a try/finally: a "return" inside a finally block discards whatever
        exception the try raised (and is a SyntaxWarning as of Python 3.14).
        """
        try:
            self._gateway_on_message(obj, source_ip)
        except Exception:
            _LOGGER.exception(
                "Protocol library failed to handle a frame from %s: %s", source_ip, obj
            )

        msg = obj.get("msg")
        if not isinstance(msg, dict):
            return
        payload = msg.get(_ALARM_MESSAGE_FIELD)
        if isinstance(payload, str):
            self._handle_alarm_message(payload)
            return
        cmd_code = msg.get("CMD_CODE")
        if cmd_code not in _LIBRARY_CMD_CODES:
            # Not necessarily wrong - the hub sends frames this integration has
            # no use for - but an unhandled code is the first thing to look at
            # when a hub talks and nothing appears in Home Assistant.
            _LOGGER.debug(
                "K2 frame from %s with CMD_CODE %s not routed by the library: %s",
                source_ip,
                cmd_code,
                msg,
            )

    def _handle_alarm_message(self, payload: str) -> None:
        """Apply an alarm notification to the device it names."""
        notification = _decode_alarm_message(payload)
        if notification is None:
            _LOGGER.warning("K2 alarm frame payload not understood: %r", payload)
            return

        device = self._devices.get(notification.sub_id)
        if device is None:
            # Reported rather than guessed at: applying a misread ID to whatever
            # device happens to hold it would raise a false alarm.
            _LOGGER.warning(
                "K2 alarm frame names unknown sub-device %d (known: %s); payload=%r",
                notification.sub_id,
                sorted(self._devices),
                payload,
            )
            return

        device.alarm_state = _alarm_state_name(
            notification.alarm_state, notification.state_code, device.capabilities
        )
        device.last_alarm_code = notification.state_code
        device.report_battery(notification.battery_pct)
        device.signal_bars = notification.signal_bars
        device.state = _map_state(
            device.alarm_state,
            {capability.key for capability in device.capabilities},
            device.valve_open,
        )
        device.touch()

        if device.alarm_state in TRIGGERED_ALARM_STATES:
            _LOGGER.warning(
                "ALARM! K2 device %d (%s) reports %s (state byte %s)",
                notification.sub_id,
                device.name or "unknown",
                device.alarm_state,
                notification.state_code,
            )
        else:
            _LOGGER.info(
                "K2 alarm frame for device %d (%s): %s (state byte %s)",
                notification.sub_id,
                device.name or "unknown",
                device.alarm_state,
                notification.state_code,
            )
        self._notify_device_update(device)
        self._notify_alarm(device, notification.state_code, payload)

    def _handle_gateway_update(
        self, sub_id: int, sub_device: SubDevice, source: UpdateSource
    ) -> None:
        """Handle a device update coming from the protocol library.

        Called straight from the library's UDP receive callback for every push
        (CMD_CODE 19) and pairing event (CMD_CODE 62). Poll responses (CMD_CODE
        55/56) do not come through here: the library only collects those, and
        async_sync_devices applies the collected result.
        """
        device = self._update_device(sub_id, sub_device)
        _LOGGER.debug(
            "K2 update (%s): device %d state=%s battery=%d%%",
            source.name,
            sub_id,
            device.state,
            device.battery_level,
        )

    def _update_device(self, sub_id: int, sub_device: SubDevice) -> ElroDevice:
        """Copy a library ``SubDevice`` onto our ``ElroDevice`` and notify."""
        device = self._get_or_create_device(sub_id)
        profile = sub_device.profile

        device.protocol = PROTOCOL_K2
        device.device_type = sub_device.raw_type
        device.model_name = ", ".join(profile.model_hints) or profile.name
        device.capabilities = profile.capabilities
        device.mains_powered = profile.mains_powered
        device.mute_action = profile.mute_action
        device.report_battery(sub_device.battery_pct)
        device.signal_bars = sub_device.signal_bars
        device.alarm_state = _alarm_state_name(
            sub_device.alarm_state,
            sub_device.raw_status[4:6],
            profile.capabilities,
        )
        device.raw_status = sub_device.raw_status
        device.state = _map_state(
            device.alarm_state,
            {capability.key for capability in profile.capabilities},
            sub_device.valve_open,
        )
        device.co2_ppm = sub_device.co2_ppm
        device.temperature_c = sub_device.temperature_c
        device.humidity_pct = sub_device.humidity_pct
        device.temperature_setpoint = sub_device.temperature_setpoint
        device.valve_open = sub_device.valve_open
        device.window_open = sub_device.window_open
        device.thermostat_mode = (
            sub_device.thermostat_mode.name.lower()
            if sub_device.thermostat_mode is not None
            else None
        )
        if sub_device.nickname:
            device.name = sub_device.nickname
        elif not device.name:
            device.name = f"{profile.name} {sub_id}"
        device.touch()

        self._notify_device_update(device)
        return device


class AlarmNotification(NamedTuple):
    """The contents of a K2 ``alarmMessage`` payload."""

    sub_id: int
    raw_type: str
    signal_bars: int
    battery_pct: int
    alarm_state: AlarmState
    # The state byte itself, upper case: alarm_state is UNKNOWN for every byte
    # the library has no name for.
    state_code: str


def _decode_alarm_message(payload: str) -> AlarmNotification | None:
    """Decode the ``alarmMessage`` payload of a K2 alarm notification.

    Layout, all hex. Verified against a GS412 heat alarm on 2026-08-18 by
    cross-checking every field against the same device's CMD_CODE 55 sync
    record, which independently reported sub-device 1, type 0003, 4 signal bars
    and 95 % battery::

        [0:6]   header (purpose unknown; varies between frames)
        [6:10]  sub-device ID
        [10:14] raw device type
        [14:16] signal bars
        [16:18] battery byte (& 0x7F -> percentage)
        [18:20] state byte ("AA" clear, "19" smoke, "17"/"BB" test, ...)
        [20:22] sub-state (purpose unknown)
        [22:28] trailer (purpose unknown)

    This is deliberately not the library's 14-char sync record layout: there
    signal and room share one byte as two nibbles, while here signal has a byte
    to itself. Feeding the embedded slice to ``parse_status_record`` decodes
    every other field correctly but reports the wrong signal strength.

    Returns None if the payload is too short or not hex.
    """
    if len(payload) < 20:
        return None

    try:
        sub_id = int(payload[6:10], 16)
        signal_bars = int(payload[14:16], 16)
        battery_pct = int(payload[16:18], 16) & 0x7F
    except ValueError:
        return None

    if sub_id == 0:
        return None

    state_code = payload[18:20].upper()
    try:
        alarm_state = AlarmState(state_code)
    except ValueError:
        alarm_state = AlarmState.UNKNOWN

    return AlarmNotification(
        sub_id=sub_id,
        raw_type=payload[10:14],
        signal_bars=signal_bars,
        battery_pct=battery_pct,
        alarm_state=alarm_state,
        state_code=state_code,
    )


def _alarm_state_name(
    alarm_state: AlarmState,
    state_code: str,
    capabilities: tuple[DeviceCapability, ...],
) -> str:
    """Name the alarm state of a device, reading the state byte where needed.

    Only for a device with a hazard to report. A contact sensor and a
    thermostat keep the library's reading, and so does a device with
    measurements only, whose status bytes are not known to hold a state byte.
    """
    hazard = any(
        capability.entity_type == "binary_sensor"
        and capability.key not in _NOT_A_HAZARD
        for capability in capabilities
    )
    if hazard:
        state_code = state_code.upper()
        if state_code in STATE_CODES_TEST:
            return ALARM_STATE_TEST
        if state_code in STATE_CODES_ALARM:
            return AlarmState.ALARM.name
        if state_code in STATE_CODES_SILENCED:
            return AlarmState.SILENCED.name
    return alarm_state.name


def _map_state(
    alarm_state: str, capability_keys: set[str], valve_open: bool | None
) -> str:
    """Map an alarm state name onto this integration's state strings."""
    triggered = alarm_state in TRIGGERED_ALARM_STATES

    if "door" in capability_keys:
        return DEVICE_STATE_OPEN if triggered else DEVICE_STATE_CLOSED
    if "valve" in capability_keys:
        # Thermostats repurpose the alarm byte, so read the decoded valve field.
        return DEVICE_STATE_OPEN if valve_open else DEVICE_STATE_CLOSED

    if triggered:
        return DEVICE_STATE_ALARM
    if alarm_state == ALARM_STATE_TEST:
        return DEVICE_STATE_TEST_ALARM
    if alarm_state in (AlarmState.CLEAR.name, AlarmState.SILENCED.name):
        return DEVICE_STATE_NORMAL
    # FAULT and any state byte nobody has a name for.
    return DEVICE_STATE_UNKNOWN
