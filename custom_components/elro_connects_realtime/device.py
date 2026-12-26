"""ELRO Connects device representation."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

from homeassistant.helpers.device_registry import DeviceInfo

from .compat import sub_device_info
from .const import DEVICE_STATE_UNKNOWN, PROTOCOL_K1, SUBDEVICE_PREFIX, ElroDeviceTypes

if TYPE_CHECKING:
    from elro_connects_k2_protocol.models import DeviceCapability

# A device the hub has not mentioned for this long is reported as unavailable.
# Both hubs are polled at least once a minute, so this allows for a handful of
# lost replies before a detector drops out.
AVAILABILITY_WINDOW = timedelta(minutes=5)

# Model names for the K1 type codes. A K2 device brings its own model name,
# resolved from the device profile in the protocol library.
_K1_MODEL_NAMES = {
    ElroDeviceTypes.CO_ALARM: "CO Alarm",
    ElroDeviceTypes.WATER_ALARM: "Water Alarm",
    ElroDeviceTypes.HEAT_ALARM: "Heat Alarm",
    ElroDeviceTypes.FIRE_ALARM: "Fire Alarm",
    ElroDeviceTypes.DOOR_WINDOW_SENSOR: "Door/Window Sensor",
}


class ElroDevice:
    """Representation of an ELRO Connects device.

    The K1 hub only fills in the basic fields (name, type, state, battery,
    signal, raw status). The K2 hub additionally resolves a device profile
    through the protocol library, which populates ``capabilities`` and the
    measurement fields below; the entity platforms use ``capabilities`` to
    decide which entities a device exposes.
    """

    def __init__(self, device_id: int, hub_device_id: str) -> None:
        """Initialize the device."""
        self.id = device_id
        self._hub_device_id = hub_device_id
        self.name: str | None = None
        self.device_type: str | None = None
        self.state = DEVICE_STATE_UNKNOWN
        # -1 until the hub has reported a battery byte.
        self.battery_level = -1
        # Timezone-aware UTC; see touch().
        self.last_seen: datetime | None = None
        self.protocol = PROTOCOL_K1
        # The status bytes as the hub sent them: [signal][battery][state][value],
        # one hex byte each, on both hub generations.
        self.raw_status: str | None = None
        self.signal_bars: int | None = None

        # K2 only: resolved from the device profile in the protocol library.
        self.capabilities: tuple[DeviceCapability, ...] = ()
        self.model_name: str | None = None
        self.mains_powered = False
        self.alarm_state: str | None = None
        self.co2_ppm: int | None = None
        self.temperature_c: float | None = None
        self.humidity_pct: float | None = None
        self.temperature_setpoint: float | None = None
        self.valve_open: bool | None = None
        self.window_open: bool | None = None
        self.thermostat_mode: str | None = None

    @property
    def unique_id(self) -> str:
        """Return unique ID for this device.

        The hub's device ID is part of it because sub-device IDs are only unique
        within one hub: they restart at 1 on every hub, so two configured hubs
        would otherwise hand out the same identifier for unrelated devices.
        """
        return f"{SUBDEVICE_PREFIX}{self._hub_device_id}_{self.id}"

    def touch(self) -> None:
        """Record that the hub just reported this device.

        Stored as timezone-aware UTC rather than naive local time: the
        availability check below subtracts two of these, and a local clock that
        jumps an hour at a daylight saving change would otherwise mark every
        device unavailable until its next update.
        """
        self.last_seen = datetime.now(timezone.utc)

    @property
    def is_available(self) -> bool:
        """Return True if the hub reported this device recently."""
        if self.last_seen is None:
            return False
        return datetime.now(timezone.utc) - self.last_seen < AVAILABILITY_WINDOW

    def device_info(self, hub_registry_id: str | None = None) -> DeviceInfo:
        """Return device information for the device registry.

        ``hub_registry_id`` is the registry ID of the hub's own device, which is
        how newer Home Assistant versions want the parent named; see compat.py.
        """
        return sub_device_info(
            identifier=self.unique_id,
            name=self.name or f"ELRO Device {self.id}",
            model=self._model_name(),
            hub_identifier=self._hub_device_id,
            hub_registry_id=hub_registry_id,
        )

    def _model_name(self) -> str:
        """Return a human-readable model name."""
        if self.model_name:
            return self.model_name
        return _K1_MODEL_NAMES.get(
            self.device_type or "", f"Unknown ({self.device_type})"
        )

    def __repr__(self) -> str:
        """Return string representation."""
        return (
            f"ElroDevice(id={self.id}, name={self.name}, "
            f"type={self.device_type}, state={self.state})"
        )
