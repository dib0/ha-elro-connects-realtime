"""Sensor platform for ELRO Connects Real-time."""

from __future__ import annotations

from elro_connects_k2_protocol.models import DeviceCapability
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import PROTOCOL_K2
from .device import ElroDevice
from .entity import ElroEntity, async_setup_device_entities
from .models import ElroHub

# Maps the device classes used by the protocol library's device profiles onto
# Home Assistant sensor device classes.
_CAPABILITY_DEVICE_CLASSES: dict[str, SensorDeviceClass] = {
    "carbon_dioxide": SensorDeviceClass.CO2,
    "temperature": SensorDeviceClass.TEMPERATURE,
    "humidity": SensorDeviceClass.HUMIDITY,
}


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up ELRO Connects sensor platform."""
    async_setup_device_entities(
        hass, config_entry, async_add_entities, _create_sensors_for_device
    )


def _create_sensors_for_device(
    device: ElroDevice, hub: ElroHub, created: set[str]
) -> list[ElroConnectsSensor]:
    """Return the sensors a device should have in its current state."""
    entities: list[ElroConnectsSensor] = []

    # Battery: every K2 device reports the byte. A K1 device only has one once
    # its first status update has arrived.
    if device.protocol == PROTOCOL_K2 or device.battery_level >= 0:
        entities.append(ElroConnectsBatterySensor(device, hub, created))

    # Both hub generations report the signal in the first status byte. The
    # sensor is disabled by default.
    if device.signal_bars is not None:
        entities.append(ElroConnectsSignalSensor(device, hub, created))

    # K2 measurements, for the devices whose profile in the protocol library
    # declares them. A K1 device has no capabilities, so this adds nothing.
    entities.extend(
        ElroConnectsCapabilitySensor(device, hub, created, capability)
        for capability in device.capabilities
        if capability.entity_type == "sensor"
    )
    return entities


class ElroConnectsSensor(ElroEntity, SensorEntity):
    """Base class for ELRO Connects sensors."""


class ElroConnectsBatterySensor(ElroConnectsSensor):
    """Battery sensor for ELRO Connects devices."""

    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = PERCENTAGE

    @property
    def _sensor_type(self) -> str:
        """Return the sensor type identifier."""
        return "battery"

    @property
    def _sensor_name(self) -> str:
        """Return the sensor name suffix."""
        return "Battery"

    @property
    def native_value(self) -> int | None:
        """Return the battery level.

        Every K2 sub-device reports a battery byte, including the mains-powered
        profiles (sockets, lighting modules, sirens) that have no cells fitted
        and send 0. Reporting that as 0 % would look like a flat battery, so it
        is reported as unknown instead; a mains device with real backup cells —
        the GS241A CO2 detector and the gas alarms have them — sends a genuine
        percentage and is passed through.
        """
        if self._device.battery_level < 0:
            return None
        if self._device.mains_powered and self._device.battery_level == 0:
            return None
        # A hub fills the battery byte with FF for a device it has no reading
        # for, which would surface as a 255 % battery. Anything above 100 is
        # not a percentage, so report unknown instead of writing a nonsense
        # value into long term statistics.
        if self._device.battery_level > 100:
            return None
        return self._device.battery_level

    @property
    def icon(self) -> str:
        """Return the icon for the sensor."""
        battery_level = self.native_value
        if battery_level is None:
            return "mdi:battery-unknown"
        elif battery_level <= 10:
            return "mdi:battery-10"
        elif battery_level <= 20:
            return "mdi:battery-20"
        elif battery_level <= 30:
            return "mdi:battery-30"
        elif battery_level <= 40:
            return "mdi:battery-40"
        elif battery_level <= 50:
            return "mdi:battery-50"
        elif battery_level <= 60:
            return "mdi:battery-60"
        elif battery_level <= 70:
            return "mdi:battery-70"
        elif battery_level <= 80:
            return "mdi:battery-80"
        elif battery_level <= 90:
            return "mdi:battery-90"
        else:
            return "mdi:battery"


class ElroConnectsSignalSensor(ElroConnectsSensor):
    """RF signal strength in bars, as reported by either hub generation.

    Reported without a device class: the hub only exposes bars, and Home
    Assistant requires a dB/dBm unit for SensorDeviceClass.SIGNAL_STRENGTH.
    """

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_registry_enabled_default = False
    _attr_icon = "mdi:signal"

    @property
    def _sensor_type(self) -> str:
        """Return the sensor type identifier."""
        return "signal"

    @property
    def _sensor_name(self) -> str:
        """Return the sensor name suffix."""
        return "Signal"

    @property
    def native_value(self) -> int | None:
        """Return the signal strength in bars."""
        return self._device.signal_bars


class ElroConnectsCapabilitySensor(ElroConnectsSensor):
    """Measurement sensor for one capability of a K2 device.

    Which measurements a device reports comes from the device profile registry
    in the elro-connects-k2-protocol library (CO2, temperature, humidity for the
    GS241A, setpoint and mode for the GS361 thermostat, and so on).
    """

    def __init__(
        self,
        device: ElroDevice,
        hub: ElroHub,
        created: set[str],
        capability: DeviceCapability,
    ) -> None:
        """Initialize the capability sensor."""
        self._capability = capability
        super().__init__(device, hub, created)
        self._attr_device_class = _CAPABILITY_DEVICE_CLASSES.get(
            capability.device_class
        )
        if self._attr_device_class is not None:
            self._attr_state_class = SensorStateClass.MEASUREMENT
            self._attr_native_unit_of_measurement = capability.unit

    @property
    def _sensor_type(self) -> str:
        """Return the sensor type identifier."""
        # str() so the annotation holds even where the library is unavailable
        # for type checking (it is a Home Assistant runtime requirement).
        return str(self._capability.key)

    @property
    def _sensor_name(self) -> str:
        """Return the sensor name suffix."""
        return str(self._capability.label)

    @property
    def native_value(self) -> int | float | str | None:
        """Return the measured value for this capability."""
        match self._capability.key:
            case "co2":
                return self._device.co2_ppm
            case "temperature":
                return self._device.temperature_c
            case "humidity":
                return self._device.humidity_pct
            case "setpoint":
                return self._device.temperature_setpoint
            case "mode":
                return self._device.thermostat_mode
        return None
