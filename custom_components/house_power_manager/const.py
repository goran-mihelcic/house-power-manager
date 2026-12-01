"""Constants for the House Power Manager integration."""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "house_power_manager"

# ---- Global options (stored in entry.options) ---------------------------
CONF_GRID_SENSOR: Final = "grid_sensor"
CONF_SIGN: Final = "sign_convention"
CONF_IMPORT_LIMIT: Final = "import_limit"  # W
# Switch-off margin: devices are shed while import is above target = limit - margin
CONF_MARGIN: Final = "margin"
# Switch-on margin: a device is switched on only if import, its power included, stays at
# or below limit - on_margin. Larger than the switch-off margin, so a device switched on
# isn't shed again straight away.
CONF_ON_MARGIN: Final = "on_margin"
# Before 0.6: W of headroom beyond a device's power; on_margin = margin + hysteresis
CONF_HYSTERESIS: Final = "hysteresis"
CONF_UPDATE_INTERVAL: Final = "update_interval"  # s between periodic re-checks
CONF_FAULT_TIMEOUT: Final = "fault_timeout"  # s without a fresh reading before sensor_fault
CONF_LOG_LEVEL: Final = "log_level"

SIGN_IMPORT_POSITIVE: Final = "import_positive"
SIGN_IMPORT_NEGATIVE: Final = "import_negative"

# debug: every balancing cycle is logged with all it was based on
LOG_LEVELS: Final = ("warning", "info", "debug")

DEFAULT_IMPORT_LIMIT: Final = 7600.0
DEFAULT_MARGIN: Final = 400.0
DEFAULT_HYSTERESIS: Final = 200.0
DEFAULT_ON_MARGIN: Final = DEFAULT_MARGIN + DEFAULT_HYSTERESIS
DEFAULT_UPDATE_INTERVAL: Final = 5
DEFAULT_FAULT_TIMEOUT: Final = 60
DEFAULT_LOG_LEVEL: Final = "info"

# ---- Notifications (a section of the global options) --------------------
CONF_NOTIFICATIONS: Final = "notifications"
CONF_NOTIFY_TARGETS: Final = "notify_targets"  # notify actions or notify entities
CONF_NOTIFY_SHED: Final = "notify_shed"  # a device switched off because of overload
CONF_NOTIFY_LIMIT: Final = "notify_limit"  # import close to the limit
CONF_WARNING_MARGIN: Final = "warning_margin"  # W below the limit that counts as close

NOTIFICATION_DEFAULTS: Final = {
    CONF_NOTIFY_TARGETS: [],
    CONF_NOTIFY_SHED: True,
    CONF_NOTIFY_LIMIT: True,
    CONF_WARNING_MARGIN: 200.0,
}

DEFAULTS: Final = {
    CONF_SIGN: SIGN_IMPORT_POSITIVE,
    CONF_IMPORT_LIMIT: DEFAULT_IMPORT_LIMIT,
    CONF_MARGIN: DEFAULT_MARGIN,
    CONF_ON_MARGIN: DEFAULT_ON_MARGIN,
    CONF_UPDATE_INTERVAL: DEFAULT_UPDATE_INTERVAL,
    CONF_FAULT_TIMEOUT: DEFAULT_FAULT_TIMEOUT,
    CONF_LOG_LEVEL: DEFAULT_LOG_LEVEL,
    CONF_NOTIFICATIONS: NOTIFICATION_DEFAULTS,
}

# Options the coordinator takes without a reload.
LIVE_OPTIONS: Final = frozenset(
    {CONF_IMPORT_LIMIT, CONF_MARGIN, CONF_ON_MARGIN, CONF_LOG_LEVEL, CONF_NOTIFICATIONS}
)

# Grid sensor updates closer together than this are evaluated once.
DEBOUNCE_SECONDS: Final = 1.0

# A command that didn't take effect is sent again after this long (at least the latency).
RETRY_SECONDS: Final = 10.0

# ---- Why the grid sensor can't be trusted -------------------------------
FAULT_UNAVAILABLE: Final = "unavailable"
FAULT_NOT_NUMERIC: Final = "not_numeric"
FAULT_UNSUPPORTED_UNIT: Final = "unsupported_unit"
FAULT_STALE: Final = "stale"

# ---- Managed devices (config subentries) --------------------------------
SUBENTRY_DEVICE: Final = "device"
CONF_DEVICE_TYPE: Final = "type"
# What the device is, and so which entities control it and which stand-in it gets
DEVICE_TYPE_SWITCH: Final = "switch"  # on / off; stand-in: the Requested switch
DEVICE_TYPE_CLIMATE: Final = "climate"  # switched with its HVAC mode; climate stand-in
DEVICE_TYPE_WATER_HEATER: Final = "water_heater"  # with its operation mode; stand-in too
DEVICE_TYPES: Final = (DEVICE_TYPE_CLIMATE, DEVICE_TYPE_SWITCH, DEVICE_TYPE_WATER_HEATER)
CONF_PRIORITY: Final = "priority"  # 1 = shed first
CONF_CONTROL_ENTITY: Final = "control_entity"
CONF_NOMINAL_POWER: Final = "nominal_power"  # W
CONF_POWER_SENSOR: Final = "power_sensor"
CONF_MIN_ON_TIME: Final = "min_on_time"  # s
CONF_MIN_OFF_TIME: Final = "min_off_time"  # s
CONF_LATENCY: Final = "latency"  # s before a command shows in the grid measurement
# Weather compensation of a climate device (heat pump): the setpoint follows the outdoor
# temperature on a straight line through these two points, flat beyond them
CONF_OUTDOOR_SENSOR: Final = "outdoor_sensor"
CONF_SETPOINT_AT_0: Final = "setpoint_at_0"  # °C setpoint at 0 °C outside
CONF_SETPOINT_AT_15: Final = "setpoint_at_15"  # °C setpoint at 15 °C outside
DEFAULT_SETPOINT_AT_0: Final = 40.0
DEFAULT_SETPOINT_AT_15: Final = 30.0
# The shared power supply (a supply subentry id) a device draws from, e.g. the outdoor
# unit of a multi-split air conditioner. Its power and timing settings are the supply's.
CONF_SUPPLY: Final = "supply"
# Before 0.4: devices with the same supply name shared a supply. Migrated to CONF_SUPPLY.
CONF_SUPPLY_GROUP: Final = "supply_group"

# ---- Shared power supplies (config subentries) --------------------------
SUBENTRY_SUPPLY: Final = "supply"

DEVICE_DEFAULTS: Final = {
    CONF_PRIORITY: 50,
    CONF_MIN_ON_TIME: 0,
    CONF_MIN_OFF_TIME: 0,
    CONF_LATENCY: 10,
}

# Entity domains each device type is driven through
CONTROL_DOMAINS: Final = {
    DEVICE_TYPE_SWITCH: ["switch", "input_boolean", "fan", "light"],
    DEVICE_TYPE_CLIMATE: ["climate"],
    DEVICE_TYPE_WATER_HEATER: ["water_heater"],
}

# ---- Events -------------------------------------------------------------
EVENT_DEVICE_SHED: Final = f"{DOMAIN}_device_shed"
EVENT_DEVICE_RESTORED: Final = f"{DOMAIN}_device_restored"
