"""Constants for the ELRO Connects Real-time integration."""

DOMAIN = "elro_connects_realtime"

# Configuration constants
CONF_HOST = "host"
CONF_DEVICE_ID = "device_id"
CONF_CTRL_KEY = "ctrl_key"
CONF_APP_ID = "app_id"
CONF_PROTOCOL = "protocol"

# Config entry *option* (not data): turns on wire-level debug logging for this
# integration and for the K2 protocol library, without the user having to edit
# configuration.yaml. See _apply_debug_logging in __init__.py.
CONF_DEBUG_LOGGING = "debug_logging"

# Default values
DEFAULT_PORT = 1025
DEFAULT_CTRL_KEY = "0"
DEFAULT_APP_ID = "0"
DEFAULT_DEBUG_LOGGING = False

# Logger of the K2 protocol library, raised to DEBUG together with our own when
# the option above is on: most of what is worth seeing about a failing K2 hub
# (socket bind, every frame decoded, sync timeouts) is logged in there.
K2_PROTOCOL_LOGGER = "elro_connects_k2_protocol"

# Protocol selection. AUTO is resolved to K1 or K2 by detect.py and the result
# is stored in the config entry, so detection only runs once per hub.
PROTOCOL_AUTO = "auto"
PROTOCOL_K1 = "k1"
PROTOCOL_K2 = "k2"

# The K2 ignores APP_SEND commands until it has received a targeted IOT_KEY?
# from the controlling host, so the session needs re-activating periodically.
K2_KEEPALIVE_SECONDS = 60


# ELRO Connects command constants (from original code)
class ElroCommands:
    """ELRO Connects command constants."""

    # Send commands
    SWITCH_TIMER = -34
    DELETE_EQUIPMENT_DETAIL = -4
    EQUIPMENT_CONTROL = 1
    INCREACE_EQUIPMENT = 2
    REPLACE_EQUIPMENT = 3
    DELETE_EQUIPMENT = 4
    MODIFY_EQUIPMENT_NAME = 5
    CHOOSE_SCENE_GROUP = 6
    CANCEL_INCREACE_EQUIPMENT = 7
    INCREACE_SCENE = 8
    MODIFY_SCENE = 9
    DELETE_SCENE = 10
    GET_DEVICE_NAME = 14
    GET_ALL_EQUIPMENT_STATUS = 15
    GET_ALL_SCENE_INFO = 18
    TIME_CHECK = 21
    INCREACE_SCENE_GROUP = 23
    SYN_DEVICE_NAME = 24  # K2 command for device names
    SYN_DEVICE_STATUS = 29
    SYN_SCENE = 31
    SCENE_HANDLE = 32
    SCENE_GROUP_DELETE = 33
    MODEL_SWITCH_TIMER = 34
    MODEL_TIMER_SYN = 35
    UPLOAD_MODEL_TIMER = 36
    MODEL_TIMER_DEL = 37
    SYN_ALL_DEVICE_STATUS = 54  # K2 hub command
    SEND_TIMEZONE = 251

    # Receive commands
    DEVICE_NAME_REPLY = 17
    DEVICE_STATUS_UPDATE = 19
    DEVICE_ALARM_TRIGGER = 25
    SCENE_STATUS_UPDATE = 26


class ElroDeviceTypes:
    """K1 device types, each named by the first of the codes a hub reports for it."""

    CO_ALARM = "0000"
    SMOKE_ALARM = "0001"
    GAS_ALARM = "0002"
    HEAT_ALARM = "0003"
    WATER_ALARM = "0004"
    FIRE_ALARM = "0005"
    DOOR_WINDOW_SENSOR = "0101"
    # Recognised so the device is not reported as unknown. It gets no
    # measurement entities: the layout of its K1 status bytes is not confirmed.
    TEMPERATURE_SENSOR = "0102"


# A K1 hub reports a family of codes per device type, not just the first one.
# The families are those of jbouwh/lib-elro-connects (elro/device.py,
# DeviceType); of the later codes, 0011, 0013 and 0102 have been seen on a hub
# by a user of this integration (GitHub issue #5).
_K1_TYPE_FAMILIES: dict[str, list[str]] = {
    ElroDeviceTypes.CO_ALARM: ("0000 1000 2000 0008 1008 2008 000E 100E 200E".split()),
    ElroDeviceTypes.GAS_ALARM: "0002 1002 2002 1006 000A 100A 200A".split(),
    ElroDeviceTypes.SMOKE_ALARM: "0001 1001 2001 0009 1009 2009".split(),
    ElroDeviceTypes.WATER_ALARM: (
        "0004 1004 2004 000C 100C 200C 0012 1012 2012".split()
    ),
    ElroDeviceTypes.HEAT_ALARM: (
        "0003 1003 2003 000B 100B 200B 0011 1011 2011".split()
    ),
    ElroDeviceTypes.FIRE_ALARM: (
        "0005 1109 2109 000D 100D 200D 0013 1013 2013".split()
    ),
    ElroDeviceTypes.TEMPERATURE_SENSOR: "0102 1102 2102".split(),
    ElroDeviceTypes.DOOR_WINDOW_SENSOR: "0101 1101 2101".split(),
}

# Every K1 type code, mapped to the ElroDeviceTypes member it belongs to.
K1_DEVICE_TYPES: dict[str, str] = {
    code: device_type
    for device_type, codes in _K1_TYPE_FAMILIES.items()
    for code in codes
}

# The K1 types that sound an alarm.
K1_ALARM_TYPES = frozenset(
    {
        ElroDeviceTypes.CO_ALARM,
        ElroDeviceTypes.SMOKE_ALARM,
        ElroDeviceTypes.GAS_ALARM,
        ElroDeviceTypes.HEAT_ALARM,
        ElroDeviceTypes.WATER_ALARM,
        ElroDeviceTypes.FIRE_ALARM,
    }
)


def k1_device_type(code: str | None) -> str | None:
    """Return the ElroDeviceTypes member for a K1 type code, None if unknown."""
    return K1_DEVICE_TYPES.get((code or "").upper())


# The state byte of a detector, the third byte of its status on both hub
# generations. Sources: the table in jbouwh/lib-elro-connects (elro/device.py,
# DEVICE_STATE) and, for 17, 19 and 1B on a K2, frames captured from FR5002R
# smoke alarms during a test press, real smoke and after silencing (GitHub
# issue #8). 18 ("temperature alarm") and 22 come from that table alone.
STATE_CODE_NORMAL = "AA"
STATE_CODES_ALARM = frozenset({"18", "19", "22", "55"})
# The detector sounds because its test button was pressed, or because a test
# was requested through the hub. Kept apart from a real alarm, so an automation
# on the alarm entity is not set off by a test.
STATE_CODES_TEST = frozenset({"17", "BB"})
STATE_CODES_SILENCED = frozenset({"15", "1B", "50"})

# Device state constants
DEVICE_STATE_UNKNOWN = "unknown"
DEVICE_STATE_NORMAL = "normal"
DEVICE_STATE_ALARM = "alarm"
DEVICE_STATE_TEST_ALARM = "test_alarm"
DEVICE_STATE_OPEN = "open"
DEVICE_STATE_CLOSED = "closed"

# hass.data[DOMAIN][entry_id] key holding the unique IDs both entity platforms
# have created for that entry.
DATA_CREATED_UNIQUE_IDS = "created_unique_ids"

# Leading part of every sub-device identifier: the device registry identifier of
# a sub-device is f"{SUBDEVICE_PREFIX}{hub_device_id}_{sub_id}", and every entity
# unique ID is that followed by "_{entity suffix}".
SUBDEVICE_PREFIX = "elro_realtime_"

# Attribute names
ATTR_DEVICE_ID = "device_id"
ATTR_DEVICE_TYPE = "device_type"
ATTR_BATTERY_LEVEL = "battery_level"
ATTR_LAST_SEEN = "last_seen"
ATTR_LAST_ALARM_CODE = "last_alarm_code"

# Fired on the Home Assistant event bus for every alarm frame a hub sends: a
# real alarm, a test, or a detector reporting itself clear again. An alarm is a
# short pulse, so an event is easier to act on than a state change.
EVENT_ALARM = f"{DOMAIN}_alarm"
