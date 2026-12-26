"""Shared hub interface for the ELRO Connects Real-time integration."""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from typing import Callable

from .device import ElroDevice

_LOGGER = logging.getLogger(__name__)

DeviceUpdateCallback = Callable[[ElroDevice], None]
AlarmCallback = Callable[[ElroDevice, "str | None", str], None]


class ElroHub(ABC):
    """What the coordinator, the entity platforms and the services rely on.

    Both hub generations keep a ``dict[int, ElroDevice]`` keyed by sub-device ID
    and call back whenever one of those devices changes. Everything about how
    that dict gets filled is protocol specific and lives in the subclasses:
    ``ElroConnectsHub`` (K1) in hub.py and ``ElroK2Hub`` in k2_hub.py.
    """

    def __init__(self, host: str, device_id: str) -> None:
        """Initialize the state shared by both hub generations."""
        self._host = host
        self._device_id = device_id
        self._devices: dict[int, ElroDevice] = {}
        self._device_update_callbacks: list[DeviceUpdateCallback] = []
        self._alarm_callbacks: list[AlarmCallback] = []
        # Device registry ID of the hub's own device, set by async_setup_entry.
        # The entities name it as the parent of their sub-device.
        self.registry_device_id: str | None = None

    @property
    def devices(self) -> dict[int, ElroDevice]:
        """Return every known device, keyed by sub-device ID."""
        return self._devices

    @property
    @abstractmethod
    def protocol(self) -> str:
        """Return PROTOCOL_K1 or PROTOCOL_K2."""

    @abstractmethod
    async def async_start(self) -> None:
        """Open the connection and request the initial device state."""

    @abstractmethod
    async def async_stop(self) -> None:
        """Close the connection and stop every background task."""

    @abstractmethod
    async def async_sync_devices(self) -> None:
        """Ask the hub for the current state of every device."""

    @abstractmethod
    async def async_get_device_names(self) -> None:
        """Ask the hub for the device names stored in it."""

    @abstractmethod
    async def async_test_device_alarm(self, device_id: int) -> None:
        """Sound the test alarm of one device."""

    @abstractmethod
    async def async_silence_device_alarm(self, device_id: int) -> None:
        """Silence the sounding alarm of one device."""

    def add_alarm_callback(self, callback: AlarmCallback) -> None:
        """Call ``callback`` for every alarm frame the hub sends.

        It receives the device, the state byte of the frame (None where the
        frame is not known to carry one) and the frame's payload as sent.
        """
        if callback not in self._alarm_callbacks:
            self._alarm_callbacks.append(callback)

    def _notify_alarm(self, device: ElroDevice, code: str | None, payload: str) -> None:
        """Tell every alarm listener about an alarm frame."""
        for callback in tuple(self._alarm_callbacks):
            try:
                callback(device, code, payload)
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Alarm callback failed for device %d", device.id)

    def add_device_update_callback(self, callback: DeviceUpdateCallback) -> None:
        """Call ``callback`` with the device whenever one changes."""
        if callback not in self._device_update_callbacks:
            self._device_update_callbacks.append(callback)

    def remove_device_update_callback(self, callback: DeviceUpdateCallback) -> None:
        """Stop calling ``callback``."""
        if callback in self._device_update_callbacks:
            self._device_update_callbacks.remove(callback)

    def _get_or_create_device(self, sub_id: int) -> ElroDevice:
        """Return the device with this sub-device ID, creating it if needed."""
        device = self._devices.get(sub_id)
        if device is None:
            device = self._devices[sub_id] = ElroDevice(sub_id, self._device_id)
            _LOGGER.debug("Hub %s: new device %d", self._device_id, sub_id)
        return device

    def _notify_device_update(self, device: ElroDevice) -> None:
        """Tell every listener that ``device`` changed.

        Iterates over a copy: a listener may add entities, and those register
        callbacks of their own while this loop is still running. One failing
        listener must not keep the update from the others, so it is logged with
        its traceback and skipped.
        """
        for callback in tuple(self._device_update_callbacks):
            try:
                callback(device)
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception(
                    "Device update callback failed for device %d", device.id
                )
