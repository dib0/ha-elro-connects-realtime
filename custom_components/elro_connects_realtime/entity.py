"""Base entity and platform set-up shared by the sensor platforms."""

from __future__ import annotations

import logging
from typing import Any, Callable, Sequence

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    ATTR_DEVICE_ID,
    ATTR_DEVICE_TYPE,
    ATTR_LAST_SEEN,
    DATA_CREATED_UNIQUE_IDS,
    DOMAIN,
)
from .device import ElroDevice
from .models import ElroHub

_LOGGER = logging.getLogger(__name__)


class ElroEntity(Entity):
    """An entity that mirrors one aspect of an ElroDevice.

    Updates are pushed: the hub calls back whenever a device changes and the
    entity writes its state there and then. Polling is left enabled on purpose,
    though there is nothing to fetch - it is what re-evaluates ``available``
    when a hub goes quiet and the callbacks stop coming.
    """

    # last_seen changes on every poll of the hub. Keeping it out of the recorder
    # stops each poll from writing a new attribute set for every entity.
    _unrecorded_attributes = frozenset({ATTR_LAST_SEEN})

    def __init__(self, device: ElroDevice, hub: ElroHub, created: set[str]) -> None:
        """Initialize the entity."""
        self._device = device
        self._hub = hub
        # Unique IDs of the entities that exist for this config entry, shared
        # with async_setup_device_entities below.
        self._created = created
        self.elro_unique_id = f"{device.unique_id}_{self._sensor_type}"
        self._attr_unique_id = self.elro_unique_id
        self._attr_device_info = device.device_info(hub.registry_device_id)

    @property
    def _sensor_type(self) -> str:
        """Return the suffix that makes the unique ID unique within the device."""
        raise NotImplementedError

    @property
    def _sensor_name(self) -> str:
        """Return the part of the entity name that follows the device name."""
        raise NotImplementedError

    @property
    def name(self) -> str:
        """Return the name of the entity."""
        device_name = self._device.name or f"Device {self._device.id}"
        return f"{device_name} {self._sensor_name}"

    @property
    def available(self) -> bool:
        """Return True if the hub reported the device recently."""
        return self._device.is_available

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the attributes every ELRO entity carries."""
        attrs: dict[str, Any] = {
            ATTR_DEVICE_ID: self._device.id,
            ATTR_DEVICE_TYPE: self._device.device_type,
        }
        if self._device.last_seen:
            attrs[ATTR_LAST_SEEN] = self._device.last_seen.isoformat()
        return attrs

    async def async_added_to_hass(self) -> None:
        """Start following the device."""
        self._hub.add_device_update_callback(self._handle_device_update)

    async def async_will_remove_from_hass(self) -> None:
        """Stop following the device."""
        self._hub.remove_device_update_callback(self._handle_device_update)
        # Untrack so the entity can be recreated if the device comes back.
        self._created.discard(self.elro_unique_id)

    def _handle_device_update(self, device: ElroDevice) -> None:
        """Write the new state when the update is about this entity's device."""
        if device.id == self._device.id:
            self._device = device
            self.async_write_ha_state()


def async_setup_device_entities(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
    create_entities: Callable[[ElroDevice, ElroHub, set[str]], Sequence[ElroEntity]],
) -> None:
    """Create a platform's entities, now and whenever a device gains some.

    ``create_entities`` returns every entity the platform wants for a device in
    its current state. It is asked again on each update, because a device grows
    into its entities: a K1 device has no type until its first status arrives,
    and no signal sensor until the hub reports a signal for it.
    """
    entry_data = hass.data[DOMAIN][config_entry.entry_id]
    hub: ElroHub = entry_data["hub"]
    # Discarded when the entry unloads. It must not be module state: an ID
    # recorded here for an entity Home Assistant then refused to add would
    # suppress that entity for the rest of the process, which no reload could
    # clear.
    created: set[str] = entry_data[DATA_CREATED_UNIQUE_IDS]

    def new_entities(device: ElroDevice) -> list[ElroEntity]:
        entities = [
            entity
            for entity in create_entities(device, hub, created)
            if entity.elro_unique_id not in created
        ]
        created.update(entity.elro_unique_id for entity in entities)
        return entities

    def handle_device_update(device: ElroDevice) -> None:
        if entities := new_entities(device):
            async_add_entities(entities)
            _LOGGER.debug(
                "Added %s for device %d",
                ", ".join(entity.elro_unique_id for entity in entities),
                device.id,
            )

    initial = [
        entity for device in hub.devices.values() for entity in new_entities(device)
    ]
    if initial:
        async_add_entities(initial)
        _LOGGER.debug("Created %d entities", len(initial))

    hub.add_device_update_callback(handle_device_update)
    config_entry.async_on_unload(
        lambda: hub.remove_device_update_callback(handle_device_update)
    )
