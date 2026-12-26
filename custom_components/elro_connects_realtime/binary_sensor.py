"""Binary sensor platform for ELRO Connects Real-time."""

from __future__ import annotations

from typing import Any

from elro_connects_k2_protocol.models import DeviceCapability
from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    ATTR_BATTERY_LEVEL,
    ATTR_LAST_ALARM_CODE,
    DEVICE_STATE_ALARM,
    DEVICE_STATE_OPEN,
    PROTOCOL_K2,
    ElroDeviceTypes,
)
from .device import ElroDevice
from .entity import ElroEntity, async_setup_device_entities
from .k2_hub import TRIGGERED_ALARM_STATES
from .models import ElroHub

# Maps the device classes used by the protocol library's device profiles onto
# Home Assistant binary sensor device classes.
_CAPABILITY_DEVICE_CLASSES: dict[str, BinarySensorDeviceClass] = {
    "smoke": BinarySensorDeviceClass.SMOKE,
    "carbon_monoxide": BinarySensorDeviceClass.CO,
    "gas": BinarySensorDeviceClass.GAS,
    "heat": BinarySensorDeviceClass.HEAT,
    "moisture": BinarySensorDeviceClass.MOISTURE,
    "motion": BinarySensorDeviceClass.MOTION,
    "door": BinarySensorDeviceClass.DOOR,
    "window": BinarySensorDeviceClass.WINDOW,
    "opening": BinarySensorDeviceClass.OPENING,
    "vibration": BinarySensorDeviceClass.VIBRATION,
    "problem": BinarySensorDeviceClass.PROBLEM,
}


# K1 device types that report an alarm, with the name their entity gets.
_K1_ALARM_NAMES = {
    ElroDeviceTypes.CO_ALARM: "CO Alarm",
    ElroDeviceTypes.SMOKE_ALARM: "Smoke Alarm",
    ElroDeviceTypes.GAS_ALARM: "Gas Alarm",
    ElroDeviceTypes.WATER_ALARM: "Water Alarm",
    ElroDeviceTypes.HEAT_ALARM: "Heat Alarm",
    ElroDeviceTypes.FIRE_ALARM: "Fire Alarm",
}


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up ELRO Connects binary sensor platform."""
    async_setup_device_entities(
        hass, config_entry, async_add_entities, _create_binary_sensors_for_device
    )


def _create_binary_sensors_for_device(
    device: ElroDevice, hub: ElroHub, created: set[str]
) -> list[ElroConnectsBinarySensor]:
    """Return the binary sensors a device should have, based on its type."""
    # A device has no type until its first status update has arrived.
    if not device.device_type:
        return []

    # K2: the protocol library resolved a device profile, which lists exactly
    # which hazards this device reports. No type-code branching needed.
    if device.protocol == PROTOCOL_K2:
        return [
            ElroConnectsCapabilitySensor(device, hub, created, capability)
            for capability in device.capabilities
            if capability.entity_type == "binary_sensor"
        ]

    # A K1 reports a family of type codes per kind of device; k1_type folds
    # them onto one. A temperature sensor is recognised but has no entity here.
    if device.k1_type == ElroDeviceTypes.DOOR_WINDOW_SENSOR:
        return [ElroConnectsDoorWindowSensor(device, hub, created)]
    if device.k1_type in _K1_ALARM_NAMES:
        return [ElroConnectsAlarmSensor(device, hub, created)]
    return []


class ElroConnectsBinarySensor(ElroEntity, BinarySensorEntity):
    """Base class for ELRO Connects binary sensors."""

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional state attributes."""
        attrs = super().extra_state_attributes

        # Above 100 is the FF a hub sends for a device it has no reading for.
        if 0 <= self._device.battery_level <= 100:
            attrs[ATTR_BATTERY_LEVEL] = self._device.battery_level

        # The raw status and the signal let a template read what this platform
        # does not model: the state byte, which distinguishes a fault or a low
        # battery from no contact at all, and how well the hub hears the device.
        if self._device.raw_status:
            attrs["raw_status"] = self._device.raw_status
            if len(self._device.raw_status) >= 6:
                attrs["state_code"] = self._device.raw_status[4:6]
        if self._device.signal_bars is not None:
            attrs["signal_bars"] = self._device.signal_bars
        if self._device.last_alarm_code:
            attrs[ATTR_LAST_ALARM_CODE] = self._device.last_alarm_code

        return attrs


class ElroConnectsDoorWindowSensor(ElroConnectsBinarySensor):
    """Door/Window sensor for ELRO Connects."""

    _attr_device_class = BinarySensorDeviceClass.DOOR

    @property
    def _sensor_type(self) -> str:
        """Return the sensor type identifier."""
        return "door_window"

    @property
    def _sensor_name(self) -> str:
        """Return the sensor name suffix."""
        return "Door/Window"

    @property
    def is_on(self) -> bool:
        """Return true if the door/window is open."""
        return self._device.state == DEVICE_STATE_OPEN


class ElroConnectsAlarmSensor(ElroConnectsBinarySensor):
    """Alarm sensor for ELRO Connects devices."""

    _attr_device_class = BinarySensorDeviceClass.SAFETY

    @property
    def _sensor_type(self) -> str:
        """Return the sensor type identifier."""
        return "alarm"

    @property
    def _sensor_name(self) -> str:
        """Return the sensor name suffix."""
        return _K1_ALARM_NAMES.get(self._device.k1_type or "", "Alarm")

    @property
    def is_on(self) -> bool:
        """Return true if alarm is triggered. A test alarm does not count."""
        return self._device.state == DEVICE_STATE_ALARM

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional state attributes."""
        attrs = super().extra_state_attributes
        # "test_alarm" while a test sounds, which is_on leaves out.
        attrs["alarm_state"] = self._device.state
        return attrs


class ElroConnectsCapabilitySensor(ElroConnectsBinarySensor):
    """Binary sensor for one capability of a K2 device.

    Which capabilities a device has comes from the device profile registry in
    the elro-connects-k2-protocol library, so a smoke/CO combi detector gets one
    entity per hazard instead of a single generic "alarm" entity.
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
    def is_on(self) -> bool | None:
        """Return true if this capability is reporting its active state."""
        # Thermostats repurpose the alarm byte, so the library decodes those
        # bits into dedicated fields instead.
        if self._capability.key == "valve":
            return self._device.valve_open
        if self._capability.key == "window":
            return self._device.window_open
        if self._device.alarm_state is None:
            return None
        return self._device.alarm_state in TRIGGERED_ALARM_STATES

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional state attributes."""
        attrs = super().extra_state_attributes
        attrs["alarm_state"] = self._device.alarm_state
        # Always present on a K2 entity, where the base class leaves it out
        # while it is empty.
        attrs["raw_status"] = self._device.raw_status
        return attrs
