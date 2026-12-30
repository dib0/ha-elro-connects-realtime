"""ELRO Connects Real-time: set-up, services and the polling coordinator.

One config entry is one hub. Setting it up resolves the hub generation (K1 or
K2), starts the matching hub class and a coordinator that polls it, and forwards
to the sensor platforms. Entities do not read from the coordinator: they follow
the hub's device callbacks, which fire for polled and pushed updates alike.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import Any

import homeassistant.helpers.config_validation as cv
import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_DEVICE_ID, ATTR_ENTITY_ID, Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .compat import device_config_entry_ids, remove_device_from_entry
from .const import (
    CONF_DEBUG_LOGGING,
    CONF_DEVICE_ID,
    CONF_HOST,
    CONF_PROTOCOL,
    DATA_CREATED_UNIQUE_IDS,
    DEFAULT_DEBUG_LOGGING,
    DOMAIN,
    EVENT_ALARM,
    K2_PROTOCOL_LOGGER,
    PROTOCOL_AUTO,
    PROTOCOL_K1,
    PROTOCOL_K2,
    SUBDEVICE_PREFIX,
)
from .detect import async_detect_protocol
from .device import ElroDevice
from .hub import ElroConnectsHub
from .issues import async_clear_hub_issue, async_report_hub_not_reporting
from .k2_hub import ElroK2Hub
from .models import ElroHub

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.SENSOR,
]

# Loggers the debug_logging option raises to DEBUG: this integration's own
# package and the K2 protocol library, which is where the wire-level detail
# lives. __package__ is spelled out as a fallback so the tuple stays correct if
# the module is ever imported in a way that leaves it unset.
DEBUG_LOGGERS: tuple[str, ...] = (
    __package__ or "custom_components.elro_connects_realtime",
    K2_PROTOCOL_LOGGER,
)

# Levels those loggers had before the option was first applied. Turning the
# option off restores them instead of blanking them to NOTSET, so a level set in
# configuration.yaml (or by the logger integration before we ran) survives.
_ORIGINAL_LOG_LEVELS: dict[str, int] = {}

# Whether the option is currently applied, so the notice below is logged when
# it is switched on and not on every setup, unload and options change after.
_debug_logging_enabled = False

# Both hubs push alarms as they happen. Polling refreshes battery and signal
# values, catches anything missed and keeps ElroDevice.is_available true; a K2
# sync takes several seconds, so it gets the longer interval.
UPDATE_INTERVALS = {
    PROTOCOL_K1: timedelta(seconds=30),
    PROTOCOL_K2: timedelta(seconds=60),
}

# test_alarm accepts three ways of naming a device. The service has a target
# (see services.yaml), and Home Assistant delivers a target as entity_id and
# device_id keys in the service data - so device_id is either the ELRO
# sub-device number the field has always taken, or device registry IDs.
SERVICE_TEST_ALARM_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_DEVICE_ID): vol.Any(
            cv.positive_int, vol.All(cv.ensure_list, [cv.string])
        ),
        vol.Optional(ATTR_ENTITY_ID): cv.entity_ids,
    }
)
SERVICE_NO_FIELDS_SCHEMA = vol.Schema({})

SERVICE_TEST_ALARM = "test_alarm"
SERVICE_SYNC_DEVICES = "sync_devices"
SERVICE_GET_DEVICE_NAMES = "get_device_names"
SERVICE_REMOVE_STALE_DEVICES = "remove_stale_devices"

# A hub can come back empty once - a sync that timed out, a hub still booting -
# so the Repairs notification waits for this many consecutive empty refreshes.
# The first refresh happens during setup, so with the K2's 60s interval a hub
# that really is reporting nothing is flagged about a minute in.
EMPTY_REFRESHES_BEFORE_ISSUE = 2

# How long setup waits for a K1 hub's answers to the start-up requests before
# the first refresh, so the entities exist by the time setup finishes.
K1_DISCOVERY_SETTLE_SECONDS = 5


def _subdevice_id_from_identifiers(device_entry: dr.DeviceEntry) -> int | None:
    """Return the ELRO sub-device ID of a registry device, or None for the hub.

    Handles both the current f"{SUBDEVICE_PREFIX}{hub_id}_{sub_id}" identifiers
    and the pre-migration f"{SUBDEVICE_PREFIX}{sub_id}" ones, since the sub-device
    ID is the last segment either way.
    """
    for domain, identifier in device_entry.identifiers:
        if domain != DOMAIN or not identifier.startswith(SUBDEVICE_PREFIX):
            continue
        try:
            return int(identifier.rsplit("_", 1)[-1])
        except ValueError:
            return None
    return None


def _rescope_id(old_id: str, hub_id: str) -> str | None:
    """Return the hub-scoped form of an unscoped identifier, or None.

    None means "leave this one alone": it is not ours, or it is already scoped.
    """
    if not old_id.startswith(SUBDEVICE_PREFIX):
        return None
    if old_id.startswith(f"{SUBDEVICE_PREFIX}{hub_id}_"):
        return None
    remainder = old_id[len(SUBDEVICE_PREFIX) :]
    # An unscoped ID has the numeric sub-device ID first; a scoped one has the
    # hub ID there ("ST_abcf234adbfd").
    if not remainder.split("_", 1)[0].isdigit():
        return None
    return f"{SUBDEVICE_PREFIX}{hub_id}_{remainder}"


def _async_migrate_registry_ids(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Add the hub ID to registry identifiers written before they were scoped.

    Sub-device IDs restart at 1 on every hub, so the original
    f"{SUBDEVICE_PREFIX}{sub_id}" scheme collided when two hubs were configured:
    the second hub's entities landed on the first hub's devices, and one of the
    two lost its entities entirely. Renaming in place keeps entity IDs, history
    and customisations; this is idempotent, so it can run on every setup.
    """
    hub_id = entry.data[CONF_DEVICE_ID]
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)

    migrated_entities = 0
    for entity_entry in er.async_entries_for_config_entry(
        entity_registry, entry.entry_id
    ):
        new_unique_id = _rescope_id(entity_entry.unique_id, hub_id)
        if new_unique_id is None:
            continue
        if entity_registry.async_get_entity_id(
            entity_entry.domain, DOMAIN, new_unique_id
        ):
            # The scoped entity already exists — this entry is a collided
            # leftover, which remove_stale_devices can clear out.
            _LOGGER.debug(
                "Not migrating %s: %s is already taken",
                entity_entry.entity_id,
                new_unique_id,
            )
            continue
        entity_registry.async_update_entity(
            entity_entry.entity_id, new_unique_id=new_unique_id
        )
        migrated_entities += 1

    migrated_devices = 0
    for device_entry in dr.async_entries_for_config_entry(
        device_registry, entry.entry_id
    ):
        # A device shared with another entry is one of the collisions this fix
        # exists for. Renaming it would take it away from the other hub, so it
        # is left behind and a correctly scoped device is created instead.
        if len(device_config_entry_ids(device_entry)) > 1:
            continue
        new_identifiers = set()
        changed = False
        for domain, identifier in device_entry.identifiers:
            rescoped = _rescope_id(identifier, hub_id) if domain == DOMAIN else None
            new_identifiers.add((domain, rescoped or identifier))
            changed = changed or rescoped is not None
        if not changed:
            continue
        device_registry.async_update_device(
            device_entry.id, new_identifiers=new_identifiers
        )
        migrated_devices += 1

    if migrated_entities or migrated_devices:
        _LOGGER.info(
            "Scoped %d device(s) and %d entity(ies) to hub %s",
            migrated_devices,
            migrated_entities,
            hub_id,
        )


def _apply_debug_logging(hass: HomeAssistant) -> None:
    """Set the integration and protocol library logger levels from the option.

    Loggers are global while the option is per config entry, so debug logging is
    on as soon as *any* configured hub asks for it: with a K1 and a K2 entry side
    by side, ticking the box on the misbehaving one is enough. Called on setup,
    on unload and whenever the options change.
    """
    global _debug_logging_enabled  # pylint: disable=global-statement

    enabled = any(
        entry.options.get(CONF_DEBUG_LOGGING, DEFAULT_DEBUG_LOGGING)
        for entry in hass.config_entries.async_entries(DOMAIN)
    )
    for name in DEBUG_LOGGERS:
        logger = logging.getLogger(name)
        original = _ORIGINAL_LOG_LEVELS.setdefault(name, logger.level)
        logger.setLevel(logging.DEBUG if enabled else original)

    was_enabled, _debug_logging_enabled = _debug_logging_enabled, enabled
    if enabled and not was_enabled:
        # At INFO so it is visible in a log that was captured before the option
        # was switched on, which is where the question "was debug even on?"
        # usually gets asked.
        _LOGGER.info(
            "Debug logging enabled for %s; this logs every UDP frame exchanged "
            "with the hub. Turn it off in the integration options when done",
            ", ".join(DEBUG_LOGGERS),
        )


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Apply changed options.

    Only the logger levels are involved, and those take effect immediately, so
    the entry does not need reloading - the hub connection and every entity stay
    up while debug logging is switched on or off.
    """
    _apply_debug_logging(hass)


async def _async_resolve_protocol(hass: HomeAssistant, entry: ConfigEntry) -> str:
    """Return the protocol to use for this entry, detecting it when needed.

    A detected result is written back to the config entry so the probe only runs
    once per hub; entries created before protocol selection existed land here too.
    """
    # Entries written before the protocol values were lower-cased (for use as
    # translation keys) hold "K1"/"K2", so normalise before comparing.
    configured = str(entry.data.get(CONF_PROTOCOL, PROTOCOL_AUTO)).lower()
    if configured in (PROTOCOL_K1, PROTOCOL_K2):
        if configured != entry.data.get(CONF_PROTOCOL):
            hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_PROTOCOL: configured}
            )
        return configured

    protocol = await async_detect_protocol(
        entry.data[CONF_HOST], entry.data[CONF_DEVICE_ID]
    )
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_PROTOCOL: protocol}
    )
    return protocol


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up ELRO Connects from a config entry."""
    hass.data.setdefault(DOMAIN, {})

    # First thing in setup, so protocol detection and the hub handshake below are
    # already covered when the user turns the option on and reloads.
    _apply_debug_logging(hass)
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    _LOGGER.debug(
        "Setting up entry %s: host=%s device_id=%s configured_protocol=%s options=%s",
        entry.entry_id,
        entry.data.get(CONF_HOST),
        entry.data.get(CONF_DEVICE_ID),
        entry.data.get(CONF_PROTOCOL),
        dict(entry.options),
    )

    protocol = await _async_resolve_protocol(hass, entry)

    # Must run before any entity registers, so entities come up on the identity
    # they will keep.
    _async_migrate_registry_ids(hass, entry)

    host: str = entry.data[CONF_HOST]
    hub_id: str = entry.data[CONF_DEVICE_ID]

    # The hub's own registry device. It has to exist before any entity
    # registers, because every sub-device points at it through via_device.
    hub_device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, hub_id)},
        name=f"ELRO Connects Hub ({hub_id})",
        manufacturer="ELRO",
        model=f"Connects Real-time Hub ({protocol.upper()})",
        # Neither protocol path reads the firmware version. None also clears
        # the placeholder "1.0.0" earlier releases wrote here.
        sw_version=None,
    )

    hub: ElroHub
    _LOGGER.debug("Creating %s hub instance for %s", protocol, host)
    if protocol == PROTOCOL_K2:
        hub = ElroK2Hub(host=host, device_id=hub_id)
    else:
        # The Control Key and App ID from the config flow are deliberately not
        # passed on. They never were, so every hub that works today works with
        # the defaults, and starting to send a stored value could break one.
        hub = ElroConnectsHub(host=host, device_id=hub_id)

    hub.registry_device_id = hub_device.id

    def fire_alarm_event(device: ElroDevice, code: str | None, payload: str) -> None:
        """Put an alarm frame on the event bus; see EVENT_ALARM."""
        hass.bus.async_fire(
            EVENT_ALARM,
            {
                "hub_id": hub_id,
                "sub_id": device.id,
                "name": device.name,
                "device_type": device.device_type,
                # The state byte; None for a K1, whose frame is not decoded.
                "code": code,
                "state": device.state,
                "payload": payload,
            },
        )

    hub.add_alarm_callback(fire_alarm_event)

    coordinator = ElroConnectsCoordinator(hass, entry, hub)

    # DataUpdateCoordinator only schedules its next refresh while it has at
    # least one listener, and these entities are not CoordinatorEntity
    # subclasses: they update from the hub's own callbacks. Without a listener
    # the coordinator polls exactly once, during the first refresh below, and
    # never again - and nothing else polls either hub, so every device would go
    # unavailable once ElroDevice.is_available's window expired.
    entry.async_on_unload(coordinator.async_add_listener(lambda: None))

    # A hub that is offline - or, for the K2, a UDP port 1025 still held by
    # something else - is transient, so let HA retry instead of failing the
    # entry outright.
    try:
        await hub.async_start()
    except Exception as ex:
        # The traceback names which step of the handshake failed, which is the
        # whole question in the "no devices" reports. At debug level: Home
        # Assistant retries a not-ready entry indefinitely, and an offline hub
        # should not fill the log with tracebacks.
        _LOGGER.debug("Hub start failed for %s", host, exc_info=True)
        # A retrying entry only shows "Retrying setup" in the UI, which is the
        # lack of feedback the Repairs notification exists to fix. Raised from
        # here as well as from the coordinator, so a hub that never completes
        # its handshake is explained too.
        async_report_hub_not_reporting(hass, entry, hub)
        raise ConfigEntryNotReady(
            f"Could not connect to the {protocol} hub at {host}: {ex}"
        ) from ex

    hass.data[DOMAIN][entry.entry_id] = {
        "hub": hub,
        "coordinator": coordinator,
        # Filled in by the entity platforms; see async_setup_device_entities.
        DATA_CREATED_UNIQUE_IDS: set(),
    }

    # From here on the hub is running: its tasks and its socket (UDP port 1025
    # for a K2) outlive a failed setup unless it is stopped again, and the next
    # setup attempt would then start a second hub next to it.
    try:
        # The K1 hub answers asynchronously, so give device discovery time to
        # land. The K2 hub already collected its devices during async_start().
        if protocol != PROTOCOL_K2:
            await asyncio.sleep(K1_DISCOVERY_SETTLE_SECONDS)

        await coordinator.async_config_entry_first_refresh()
        _LOGGER.debug(
            "First refresh done for %s: %d device(s) known (%s)",
            host,
            len(hub.devices),
            ", ".join(
                f"{sub_id}={device.name}" for sub_id, device in hub.devices.items()
            )
            or "none",
        )

        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except BaseException:
        # BaseException: a setup cancelled by a shutdown has to release the hub
        # just the same.
        hass.data[DOMAIN].pop(entry.entry_id, None)
        await hub.async_stop()
        raise

    _async_register_services(hass)

    return True


def _async_loaded_hubs(hass: HomeAssistant) -> dict[str, ElroHub]:
    """Return the hub of every loaded config entry, keyed by entry ID."""
    return {
        entry_id: entry_data["hub"]
        for entry_id, entry_data in hass.data.get(DOMAIN, {}).items()
    }


def _async_resolve_registry_device(
    hass: HomeAssistant, registry_device_id: str | None
) -> tuple[ElroHub, int] | None:
    """Return the hub and sub-device ID behind a device registry ID.

    None when the device is not one of ours, is a hub rather than a sub-device,
    or belongs to an entry that is not loaded.
    """
    if registry_device_id is None:
        return None
    device_entry = dr.async_get(hass).async_get(registry_device_id)
    # isinstance rather than "is None": newer Home Assistant versions can also
    # return a child device here, which is never one of ours.
    if not isinstance(device_entry, dr.DeviceEntry):
        return None
    sub_id = _subdevice_id_from_identifiers(device_entry)
    if sub_id is None:
        return None
    hubs = _async_loaded_hubs(hass)
    for entry_id in device_config_entry_ids(device_entry):
        if (hub := hubs.get(entry_id)) is not None and sub_id in hub.devices:
            return hub, sub_id
    return None


def _async_test_alarm_targets(
    hass: HomeAssistant, data: dict[str, Any]
) -> list[tuple[ElroHub, int]]:
    """Return the (hub, sub-device ID) pairs a test_alarm call names."""
    targets: list[tuple[ElroHub, int]] = []

    def add(target: tuple[ElroHub, int] | None, described_as: str) -> None:
        if target is None:
            _LOGGER.error("test_alarm: %s is not an ELRO device", described_as)
        elif target not in targets:
            targets.append(target)

    entity_registry = er.async_get(hass)
    for entity_id in data.get(ATTR_ENTITY_ID, []):
        entity_entry = entity_registry.async_get(entity_id)
        add(
            _async_resolve_registry_device(
                hass, entity_entry.device_id if entity_entry else None
            ),
            entity_id,
        )

    device_id = data.get(ATTR_DEVICE_ID)
    if isinstance(device_id, list):
        for registry_device_id in device_id:
            add(
                _async_resolve_registry_device(hass, registry_device_id),
                f"device {registry_device_id}",
            )
    elif device_id is not None:
        # A bare sub-device number. These restart at 1 on every hub, so with
        # two hubs configured the number alone can match a device on each.
        matches = [
            hub for hub in _async_loaded_hubs(hass).values() if device_id in hub.devices
        ]
        if len(matches) > 1:
            _LOGGER.warning(
                "test_alarm: sub-device %d exists on %d hubs; testing the first. "
                "Target an entity or a device instead to say which one is meant",
                device_id,
                len(matches),
            )
        add((matches[0], device_id) if matches else None, f"sub-device {device_id}")

    return targets


def _async_register_services(hass: HomeAssistant) -> None:
    """Register the integration's services, once for all config entries."""
    if hass.services.has_service(DOMAIN, SERVICE_TEST_ALARM):
        return

    async def async_test_alarm(call: ServiceCall) -> None:
        """Sound the test alarm of the devices the call names."""
        targets = _async_test_alarm_targets(hass, call.data)
        if not targets:
            _LOGGER.error(
                "test_alarm: no device to test; give a device_id or target an "
                "entity or a device of this integration"
            )
            return
        for hub, sub_id in targets:
            await hub.async_test_device_alarm(sub_id)

    async def async_sync_devices(call: ServiceCall) -> None:
        """Ask every hub for the current state of its devices."""
        for hub in _async_loaded_hubs(hass).values():
            await hub.async_sync_devices()

    async def async_get_device_names(call: ServiceCall) -> None:
        """Ask every hub for the device names stored in it."""
        for hub in _async_loaded_hubs(hass).values():
            await hub.async_get_device_names()

    async def async_remove_stale_devices(call: ServiceCall) -> None:
        """Delete registry devices and entities the hub no longer reports.

        Pairing a K1 hub and then a K2 hub against the same config entry leaves
        the old sub-devices behind: nothing removes a device registry entry when
        it simply stops being reported. This prunes every device whose ID the
        hub does not currently know, plus entities left over from the K1 entity
        layout on devices that do still exist (a K1 "alarm" entity next to the
        K2 per-hazard ones, for instance).
        """
        device_registry = dr.async_get(hass)
        entity_registry = er.async_get(hass)
        removed_devices = 0
        removed_entities = 0

        for entry_id, entry_data in hass.data[DOMAIN].items():
            hub: ElroHub = entry_data["hub"]
            live_ids = set(hub.devices)
            live_unique_ids: set[str] = entry_data[DATA_CREATED_UNIQUE_IDS]

            for device_entry in dr.async_entries_for_config_entry(
                device_registry, entry_id
            ):
                sub_id = _subdevice_id_from_identifiers(device_entry)
                # None is the hub device itself; removing it would orphan the
                # rest, so it is always kept.
                if sub_id is None or sub_id in live_ids:
                    continue
                _LOGGER.info(
                    "Removing stale ELRO device %s (sub-device %d)",
                    device_entry.name_by_user or device_entry.name,
                    sub_id,
                )
                remove_device_from_entry(device_registry, device_entry, entry_id)
                removed_devices += 1

            for entity_entry in er.async_entries_for_config_entry(
                entity_registry, entry_id
            ):
                if entity_entry.unique_id in live_unique_ids:
                    continue
                # Resolved through the device link rather than by parsing the
                # unique ID, which cannot be split reliably: both the hub ID and
                # the entity suffix contain underscores.
                entity_device = (
                    device_registry.async_get(entity_entry.device_id)
                    if entity_entry.device_id
                    else None
                )
                sub_id = (
                    _subdevice_id_from_identifiers(entity_device)
                    if isinstance(entity_device, dr.DeviceEntry)
                    else None
                )
                # Entities of a removed device went with it above.
                if sub_id is None or sub_id not in live_ids:
                    continue
                # Only prune when this device does have current entities;
                # otherwise a device that was missing from the last sync would
                # lose all of them.
                prefix = f"{hub.devices[sub_id].unique_id}_"
                if not any(uid.startswith(prefix) for uid in live_unique_ids):
                    continue
                _LOGGER.info("Removing stale ELRO entity %s", entity_entry.entity_id)
                entity_registry.async_remove(entity_entry.entity_id)
                removed_entities += 1

        _LOGGER.info(
            "Cleanup removed %d stale device(s) and %d stale entity(ies)",
            removed_devices,
            removed_entities,
        )

    for service, handler, schema in (
        (SERVICE_TEST_ALARM, async_test_alarm, SERVICE_TEST_ALARM_SCHEMA),
        (SERVICE_SYNC_DEVICES, async_sync_devices, SERVICE_NO_FIELDS_SCHEMA),
        (SERVICE_GET_DEVICE_NAMES, async_get_device_names, SERVICE_NO_FIELDS_SCHEMA),
        (
            SERVICE_REMOVE_STALE_DEVICES,
            async_remove_stale_devices,
            SERVICE_NO_FIELDS_SCHEMA,
        ),
    ):
        hass.services.async_register(DOMAIN, service, handler, schema=schema)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok: bool = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if not unload_ok:
        # The entry stays loaded, so the hub has to keep running for it.
        _LOGGER.error("Failed to unload the ELRO Connects platforms")
        return False

    entry_data = hass.data[DOMAIN].pop(entry.entry_id, None)
    if entry_data is not None:
        try:
            await entry_data["hub"].async_stop()
        except Exception:  # pylint: disable=broad-except
            _LOGGER.exception("Error stopping the hub during unload")

    # Recheck the option now this entry is on its way out: any other hub still
    # asking for debug logging keeps it on, otherwise the loggers go back to the
    # level they had. A reload still counts the entry that is coming back, so no
    # debug output is lost across one.
    _apply_debug_logging(hass)

    # The services act on every loaded hub, so they go with the last one.
    if not hass.data[DOMAIN]:
        for service in (
            SERVICE_TEST_ALARM,
            SERVICE_SYNC_DEVICES,
            SERVICE_GET_DEVICE_NAMES,
            SERVICE_REMOVE_STALE_DEVICES,
        ):
            hass.services.async_remove(DOMAIN, service)

    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Withdraw this hub's Repairs notification when the hub is deleted.

    Not done on unload: a reload unloads too, and the notification should stay up
    across one instead of flickering off and back on a minute later.
    """
    async_clear_hub_issue(hass, entry)


async def async_remove_config_entry_device(
    hass: HomeAssistant, config_entry: ConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Allow deleting a device from its Home Assistant device page.

    Defining this is what makes the "Delete" button appear at all. A device the
    hub still reports would come straight back on the next update, so only
    leftovers are removable; the hub device itself never is.
    """
    sub_id = _subdevice_id_from_identifiers(device_entry)
    if sub_id is None:
        return False

    entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id)
    if entry_data is None:
        # Entry not loaded, so nothing can claim the device.
        return True

    hub: ElroHub = entry_data["hub"]
    return sub_id not in hub.devices


class ElroConnectsCoordinator(DataUpdateCoordinator[dict[int, ElroDevice]]):
    """Poll the hub on a schedule.

    This is the only thing that polls: it asks the hub to sync, and the hub
    hands the result to the entities through its device callbacks. For a K1 the
    answers arrive after this has returned, so ``data`` is whatever the hub
    knew at the time of asking.
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, hub: ElroHub) -> None:
        """Initialize."""
        self.hub = hub
        # Kept next to the base class's config_entry, which is typed as
        # optional; this one never is.
        self.entry = entry
        self._empty_refreshes = 0
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {entry.data[CONF_DEVICE_ID]}",
            update_interval=UPDATE_INTERVALS[hub.protocol],
        )

    async def _async_update_data(self) -> dict[int, ElroDevice]:
        """Ask the hub for the state of every device."""
        try:
            await self.hub.async_sync_devices()
        except Exception as exception:
            # Not logged here: the base class logs a failing update once, and
            # once more when it recovers.
            raise UpdateFailed(str(exception)) from exception

        self._review_reporting()
        return self.hub.devices

    def _review_reporting(self) -> None:
        """Raise or withdraw the Repairs notification about an empty hub.

        A sync that returns nothing is not an error - the hub simply never
        answered - so nothing above this point notices, and every entity just
        goes stale after ElroDevice.is_available's five-minute window.
        """
        if self.hub.devices:
            self._empty_refreshes = 0
            async_clear_hub_issue(self.hass, self.entry)
            return

        self._empty_refreshes += 1
        if self._empty_refreshes < EMPTY_REFRESHES_BEFORE_ISSUE:
            _LOGGER.debug(
                "Refresh %d returned no devices; notifying after %d",
                self._empty_refreshes,
                EMPTY_REFRESHES_BEFORE_ISSUE,
            )
            return

        async_report_hub_not_reporting(self.hass, self.entry, self.hub)
