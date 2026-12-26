"""Device registry calls that differ between Home Assistant versions.

Newer Home Assistant versions rebuilt the device registry around one rule: a
device belongs to exactly one config entry. The calls that assumed otherwise
are deprecated there and scheduled to stop working during 2027, while their
replacements do not exist in the oldest version this integration supports (see
hacs.json). Each helper below therefore looks at what the running Home
Assistant offers and uses the new call when it is there.

Once the minimum supported version has the new calls, this module can be
replaced by them outright.

The code is type-checked against the oldest supported version, where the new
names are unknown; hence the getattr and the cast below.
"""

from __future__ import annotations

from typing import Any, cast

from homeassistant.helpers import device_registry as dr

from .const import DOMAIN

# True where a device has a single ``config_entry_id``.
SINGLE_ENTRY_DEVICES = hasattr(dr.DeviceEntry, "config_entry_id")

# True where device info names its parent by registry ID (``via_device_id``)
# rather than by identifier (``via_device``).
VIA_DEVICE_BY_ID = "via_device_id" in dr.DeviceInfo.__annotations__


def device_config_entry_ids(device_entry: dr.DeviceEntry) -> set[str]:
    """Return the config entries a registry device belongs to."""
    if SINGLE_ENTRY_DEVICES:
        return {getattr(device_entry, "config_entry_id")}
    return set(device_entry.config_entries)


def remove_device_from_entry(
    registry: dr.DeviceRegistry, device_entry: dr.DeviceEntry, entry_id: str
) -> None:
    """Take a device away from a config entry, deleting it when none is left.

    Where a device can belong to several entries it is only unlinked, so one
    shared with a second hub entry survives.
    """
    if SINGLE_ENTRY_DEVICES:
        registry.async_remove_device(device_entry.id)
    else:
        registry.async_update_device(device_entry.id, remove_config_entry_id=entry_id)


def sub_device_info(
    *,
    identifier: str,
    name: str,
    model: str,
    hub_identifier: str,
    hub_registry_id: str | None,
) -> dr.DeviceInfo:
    """Return the device info of a sub-device, pointing at its hub."""
    info: dict[str, Any] = {
        "identifiers": {(DOMAIN, identifier)},
        "name": name,
        "manufacturer": "ELRO",
        "model": model,
    }
    if VIA_DEVICE_BY_ID and hub_registry_id is not None:
        info["via_device_id"] = hub_registry_id
    else:
        info["via_device"] = (DOMAIN, hub_identifier)
    return cast(dr.DeviceInfo, info)
