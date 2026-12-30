"""Button platform for ELRO Connects Real-time: silence a sounding alarm."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .device import ElroDevice
from .entity import ElroEntity, async_setup_device_entities
from .models import ElroHub


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the ELRO Connects button platform."""
    async_setup_device_entities(
        hass, config_entry, async_add_entities, _create_buttons_for_device
    )


def _create_buttons_for_device(
    device: ElroDevice, hub: ElroHub, created: set[str]
) -> list[ElroConnectsSilenceButton]:
    """Return a silence button for a device that sounds an alarm."""
    if not device.supports_silence:
        return []
    return [ElroConnectsSilenceButton(device, hub, created)]


class ElroConnectsSilenceButton(ElroEntity, ButtonEntity):
    """Silences the alarm a detector is sounding.

    Pressing it while nothing sounds does nothing. The command is the one the
    vendor app sends; see async_silence_device_alarm on either hub for where it
    comes from.
    """

    _attr_icon = "mdi:bell-off"

    @property
    def _sensor_type(self) -> str:
        """Return the sensor type identifier."""
        return "silence"

    @property
    def _sensor_name(self) -> str:
        """Return the entity name suffix."""
        return "Silence"

    async def async_press(self) -> None:
        """Send the silence command."""
        await self._hub.async_silence_device_alarm(self._device.id)
