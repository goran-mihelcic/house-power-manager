"""Reads the grid import sensor, balances the managed devices and drives them."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
import logging
from typing import Any, TypeGuard

from homeassistant.components.climate import (
    ATTR_FAN_MODE,
    ATTR_HVAC_MODE,
    ATTR_HVAC_MODES,
    ATTR_MAX_TEMP,
    ATTR_MIN_TEMP,
    ATTR_TARGET_TEMP_STEP,
    SERVICE_SET_FAN_MODE,
    SERVICE_SET_HVAC_MODE,
    SERVICE_SET_TEMPERATURE,
    HVACMode,
)
from homeassistant.components.water_heater import (
    ATTR_OPERATION_LIST,
    ATTR_OPERATION_MODE,
    SERVICE_SET_OPERATION_MODE,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_TEMPERATURE,
    ATTR_UNIT_OF_MEASUREMENT,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_OFF,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import (
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
    split_entity_id,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .balancer import (
    Action,
    DeviceInput,
    GridSnapshot,
    Reason,
    Status,
    decide,
    normalize_import,
    to_watts,
)
from .compensation import curve_setpoint, next_setpoint
from .const import (
    CONF_FAULT_TIMEOUT,
    CONF_GRID_SENSOR,
    CONF_IMPORT_LIMIT,
    CONF_LOG_LEVEL,
    CONF_MARGIN,
    CONF_NOTIFICATIONS,
    CONF_NOTIFY_LIMIT,
    CONF_NOTIFY_SHED,
    CONF_NOTIFY_TARGETS,
    CONF_ON_MARGIN,
    CONF_PRIORITY,
    CONF_SIGN,
    CONF_UPDATE_INTERVAL,
    CONF_WARNING_MARGIN,
    DEBOUNCE_SECONDS,
    DEFAULT_LOG_LEVEL,
    DEVICE_TYPE_CLIMATE,
    DEVICE_TYPE_WATER_HEATER,
    DOMAIN,
    EVENT_DEVICE_RESTORED,
    EVENT_DEVICE_SHED,
    FAULT_NOT_NUMERIC,
    FAULT_STALE,
    FAULT_UNAVAILABLE,
    FAULT_UNSUPPORTED_UNIT,
    LIVE_OPTIONS,
    NOTIFICATION_DEFAULTS,
    RETRY_SECONDS,
    SIGN_IMPORT_POSITIVE,
    SUBENTRY_DEVICE,
    SUBENTRY_SUPPLY,
)
from .device import ManagedDevice, PowerUnit, Supply

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
SAVE_DELAY = 1  # s

type HpmConfigEntry = ConfigEntry[HpmCoordinator]


def _read(state: State | None, import_positive: bool) -> tuple[float | None, str | None]:
    """The grid import in W, or why the sensor state can't be used."""
    if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        return None, FAULT_UNAVAILABLE
    try:
        value = float(state.state)
    except ValueError:
        return None, FAULT_NOT_NUMERIC
    unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
    try:
        return normalize_import(value, unit, import_positive), None
    except ValueError:
        return None, FAULT_UNSUPPORTED_UNIT


def _known(state: State | None) -> TypeGuard[State]:
    return state is not None and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)


def to_float(value: Any) -> float | None:
    """A number from a state attribute; None when there is none."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True, slots=True)
class ModeControl:
    """How a device switched with a mode is driven; its state is the current mode."""

    modes: str  # attribute listing the modes
    service: str  # sets the mode
    field: str  # the mode in that service call
    preferred: tuple[str, ...]  # switched on in the first of these it has, if none asked for


MODE_CONTROLS: dict[str, ModeControl] = {
    DEVICE_TYPE_CLIMATE: ModeControl(
        ATTR_HVAC_MODES,
        SERVICE_SET_HVAC_MODE,
        ATTR_HVAC_MODE,
        (HVACMode.HEAT, HVACMode.HEAT_COOL, HVACMode.COOL, HVACMode.AUTO),
    ),
    DEVICE_TYPE_WATER_HEATER: ModeControl(
        ATTR_OPERATION_LIST,
        SERVICE_SET_OPERATION_MODE,
        ATTR_OPERATION_MODE,
        ("heat_pump", "eco", "electric", "performance", "high_demand", "gas"),
    ),
}


def modes(device: ManagedDevice, state: State) -> list[str]:
    """The modes the device offers, off included if it has one."""
    return list(state.attributes.get(MODE_CONTROLS[device.kind].modes) or [])


def on_mode(device: ManagedDevice, state: State) -> str | None:
    """The mode the device is switched on in: the one asked for, else a preferred one.
    None when it has no modes to choose from (a water heater with only on / off)."""
    on = [m for m in modes(device, state) if m != STATE_OFF]
    if device.desired_mode in on:
        return device.desired_mode
    for mode in MODE_CONTROLS[device.kind].preferred:
        if mode in on:
            return mode
    return on[0] if on else None


def _reload_relevant(entry: ConfigEntry) -> dict[str, tuple[str, dict[str, Any]]]:
    """Device settings that need a reload when changed: all but the priority."""
    return {
        subentry_id: (sub.title, {k: v for k, v in sub.data.items() if k != CONF_PRIORITY})
        for subentry_id, sub in entry.subentries.items()
    }


def apply_log_level(options: Mapping[str, Any]) -> None:
    """The integration's log level from its options; debug logs every balancing cycle."""
    level = options.get(CONF_LOG_LEVEL, DEFAULT_LOG_LEVEL)
    logging.getLogger(__package__).setLevel(level.upper())


def _notifications(options: Mapping[str, Any]) -> dict[str, Any]:
    return {**NOTIFICATION_DEFAULTS, **options.get(CONF_NOTIFICATIONS, {})}


class HpmCoordinator(DataUpdateCoordinator[GridSnapshot]):
    """Evaluates grid import on every sensor update (debounced) and on a periodic tick."""

    config_entry: HpmConfigEntry

    def __init__(self, hass: HomeAssistant, entry: HpmConfigEntry) -> None:
        options = entry.options
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=options[CONF_UPDATE_INTERVAL]),
            request_refresh_debouncer=Debouncer(
                hass, _LOGGER, cooldown=DEBOUNCE_SECONDS, immediate=True
            ),
        )
        self._options = dict(options)
        self._subentries = _reload_relevant(entry)
        self.grid_sensor: str = options[CONF_GRID_SENSOR]
        self.import_positive = options[CONF_SIGN] == SIGN_IMPORT_POSITIVE
        self.fault_timeout = timedelta(seconds=options[CONF_FAULT_TIMEOUT])
        self.limit = float(options[CONF_IMPORT_LIMIT])
        self.margin = float(options[CONF_MARGIN])
        self.on_margin = float(options[CONF_ON_MARGIN])
        apply_log_level(options)
        self.notifications = _notifications(options)
        self._limit_warned = False  # re-armed once import is back under target
        self.enabled = True
        self.devices: dict[str, ManagedDevice] = {
            subentry_id: ManagedDevice.from_subentry(sub)
            for subentry_id, sub in entry.subentries.items()
            if sub.subentry_type == SUBENTRY_DEVICE
        }
        self.supplies: dict[str, Supply] = {
            subentry_id: Supply.from_subentry(sub)
            for subentry_id, sub in entry.subentries.items()
            if sub.subentry_type == SUBENTRY_SUPPLY
        }
        for device in self.devices.values():
            if supply := self.supplies.get(device.supply_id or ""):
                supply.members.append(device)
            elif device.supply_id:  # its supply was deleted: the device stands on its own
                _LOGGER.warning(
                    "The power supply of %s was deleted: reconfigure %s to set its own power",
                    device.name,
                    device.name,
                )
                device.supply_id = None
        # Time of the last valid reading. Start-up counts as one, so a grid sensor that
        # loads after this integration doesn't raise a fault straight away.
        self.measured_at = dt_util.utcnow()
        self.status: Status | None = None
        self.status_since = self.measured_at
        self._last_import: float | None = None
        self._lock = asyncio.Lock()
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}"
        )
        self.device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="House Power Manager",
            entry_type=DeviceEntryType.SERVICE,
        )

    # ---- Lifecycle -------------------------------------------------------

    async def async_load(self) -> None:
        """Restore requests and grants from before the restart."""
        stored = await self._store.async_load() or {}
        self.enabled = stored.get("enabled", True)
        stored_supplies = stored.get("supplies", {})
        for supply in self.supplies.values():
            if supply.id in stored_supplies:
                supply.restore(stored_supplies[supply.id])
        stored_devices = stored.get("devices", {})
        for device in self.devices.values():
            if device.id in stored_devices:
                device.restore(stored_devices[device.id])
            else:  # just added: a device that is already on keeps running
                self._take_over(device)

    def _take_over(self, device: ManagedDevice) -> None:
        """Follow the device's current on/off state instead of switching it."""
        state = self.hass.states.get(device.control_entity)
        is_on = _known(state) and state.state != STATE_OFF
        now = dt_util.utcnow().timestamp()
        if is_on and not device.granted:
            device.changed_at = now
            device.reason = Reason.MANUAL
        device.granted = is_on
        device.requested = device.requested or is_on
        device.commanded_at = None
        if is_on and device.uses_modes:
            device.desired_mode = state.state
            device.desired_temp = to_float(state.attributes.get(ATTR_TEMPERATURE))
        self._follow_supply(device, now)

    def _follow_supply(self, device: ManagedDevice, now: float) -> None:
        """A device on a shared supply running outside our control means the supply runs."""
        supply = self.supplies.get(device.supply_id or "")
        if supply and device.granted and not supply.granted:
            supply.granted = True
            supply.changed_at = now
            supply.reason = Reason.MANUAL

    @callback
    def async_start(self) -> None:
        """Re-evaluate whenever the grid sensor changes; follow devices switched by others."""
        self.config_entry.async_on_unload(
            async_track_state_change_event(self.hass, self.grid_sensor, self._async_grid_changed)
        )
        if self.devices:
            self.config_entry.async_on_unload(
                async_track_state_change_event(
                    self.hass,
                    [device.control_entity for device in self.devices.values()],
                    self._async_control_changed,
                )
            )

    async def async_shutdown(self) -> None:
        await super().async_shutdown()
        await self._store.async_save(self._stored())

    def _stored(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "devices": {device.id: device.stored() for device in self.devices.values()},
            "supplies": {supply.id: supply.stored() for supply in self.supplies.values()},
        }

    @callback
    def _save(self) -> None:
        self._store.async_delay_save(self._stored, SAVE_DELAY)

    @callback
    def _async_grid_changed(self, event: Event[EventStateChangedData]) -> None:
        self.config_entry.async_create_task(self.hass, self.async_request_refresh())

    @callback
    def _async_control_changed(self, event: Event[EventStateChangedData]) -> None:
        """A device switched on or off by someone else becomes the new request and grant.

        Normal balancing then applies: a device switched on by hand is shed like any
        other when import goes over target.
        """
        old, new = event.data["old_state"], event.data["new_state"]
        if not _known(old) or not _known(new):
            return  # coming online or dropping out is not a manual change
        device = next((d for d in self.devices.values() if d.control_entity == new.entity_id), None)
        if device is None or not device.managed:
            return
        now = dt_util.utcnow().timestamp()
        if device.commanded_at is not None and now - device.commanded_at < device.latency:
            return  # our own command is still taking effect
        is_on = new.state != STATE_OFF
        if device.uses_modes and self._follow_modes(device, old, new, is_on):
            self._save()
            self.async_update_listeners()
        if is_on == (old.state != STATE_OFF) or is_on == device.granted:
            return
        _LOGGER.info(
            "%s switched %s outside House Power Manager: following",
            device.name,
            "on" if is_on else "off",
        )
        device.requested = device.granted = is_on
        device.changed_at = now
        device.reason = Reason.MANUAL
        device.commanded_at = None
        self._follow_supply(device, now)
        self._save()
        self.async_update_listeners()
        self._refresh_now()

    @staticmethod
    def _follow_modes(device: ManagedDevice, old: State, new: State, is_on: bool) -> bool:
        """A mode or setpoint set on the device itself becomes the one asked for.

        Not the setpoint of a weather-compensated device: that is the curve's."""
        changed = False
        if is_on and new.state != old.state and new.state != device.desired_mode:
            device.desired_mode = new.state
            changed = True
        temp = to_float(new.attributes.get(ATTR_TEMPERATURE))
        if (
            not device.compensated
            and temp is not None
            and temp != to_float(old.attributes.get(ATTR_TEMPERATURE))
            and temp != device.desired_temp
        ):
            device.desired_temp = temp
            changed = True
        return changed

    @callback
    def _refresh_now(self) -> None:
        """Re-balance straight away, not debounced: for changes made by the user."""
        self.config_entry.async_create_task(self.hass, self.async_refresh())

    # ---- Cycle -----------------------------------------------------------

    async def _async_update_data(self) -> GridSnapshot:
        async with self._lock:
            snapshot = self._evaluate()
            self._check_limit_warning(snapshot)
            if self.enabled:
                now = dt_util.utcnow().timestamp()
                self._compensate()
                # Re-apply existing grants first (e.g. restored after a restart), so the
                # balancer knows that power is on its way
                await self._async_enforce(now)
                if self._balance(snapshot, now):
                    await self._async_enforce(now)
            return snapshot

    def _evaluate(self) -> GridSnapshot:
        now = dt_util.utcnow()
        state = self.hass.states.get(self.grid_sensor)
        grid_import, fault = _read(state, self.import_positive)
        if state is not None and grid_import is not None:
            self._last_import, self.measured_at = grid_import, state.last_reported
            fault = FAULT_STALE  # only counts once the reading is too old
        # A bad or old reading is bridged with the last good one until the timeout.
        if now - self.measured_at <= self.fault_timeout:
            fault = None
        snapshot = GridSnapshot(
            grid_import=None if fault else self._last_import,
            limit=self.limit,
            margin=self.margin,
            fault=fault,
        )
        self._track_status(snapshot)
        return snapshot

    def _track_status(self, snapshot: GridSnapshot) -> None:
        status = snapshot.status
        if status == self.status:
            return
        level = (
            logging.WARNING if status in (Status.SENSOR_FAULT, Status.EMERGENCY) else logging.INFO
        )
        _LOGGER.log(
            level,
            "Status %s -> %s (import %s W, target %.0f W, limit %.0f W%s)",
            self.status,
            status,
            "?" if snapshot.grid_import is None else f"{snapshot.grid_import:.0f}",
            snapshot.target,
            snapshot.limit,
            f", {self.grid_sensor} {snapshot.fault}" if snapshot.fault else "",
        )
        self.status = status
        self.status_since = dt_util.utcnow()

    def _balance(self, grid: GridSnapshot, now: float) -> bool:
        """Apply the balancer's decisions. True when a grant changed."""
        units: list[ManagedDevice | Supply] = [
            d for d in self.devices.values() if d.managed and d.supply_id is None
        ]
        units += [s for s in self.supplies.values() if s.active]
        inputs = [u.as_input(self.measured_power(u)) for u in units]
        trace: list[str] | None = [] if _LOGGER.isEnabledFor(logging.DEBUG) else None
        actions = decide(grid, inputs, now, self.on_margin - self.margin, trace)
        if trace is not None:
            self._log_cycle(grid, inputs, trace, actions, now)
        for action in actions:
            self._apply(self.unit(action.device_id), action, grid, now)
        changed = bool(actions)
        for supply in self.supplies.values():
            changed |= self._sync_members(supply, now)
        if changed:
            self._save()
        if actions:
            self._notify_overload(actions, grid)
        return changed

    def _log_cycle(
        self,
        grid: GridSnapshot,
        inputs: list[DeviceInput],
        trace: list[str],
        actions: list[Action],
        now: float,
    ) -> None:
        """Everything one balancing decision was based on, and why it went as it did."""
        sensor = self.hass.states.get(self.grid_sensor)
        raw = (
            f"{sensor.state} {sensor.attributes.get(ATTR_UNIT_OF_MEASUREMENT, '')}".strip()
            if sensor
            else "missing"
        )
        age = (dt_util.utcnow() - self.measured_at).total_seconds()
        lines = [
            f"Cycle: import {_watts(grid.grid_import)} ({self.grid_sensor} {raw}, {age:.0f} s "
            f"old), status {grid.status}, limit {grid.limit:.0f} W, switch-off above "
            f"{grid.target:.0f} W, switch-on up to {self.limit - self.on_margin:.0f} W",
        ]
        for device_input in inputs:
            unit = self.unit(device_input.id)
            lines.append("  " + self._describe(unit, device_input, now))
            if isinstance(unit, Supply):
                lines += [f"    {self._describe_control(d)}" for d in unit.members]
        for device in self.devices.values():
            if not device.managed:
                lines.append(
                    f"  {device.name}: left alone (Managed off), {self._describe_control(device)}"
                )
        lines += ["  Decision:"] + [f"    {line}" for line in trace]
        lines.append(
            "  Actions: "
            + (
                ", ".join(
                    f"{self.unit(a.device_id).name} {'on' if a.grant else 'off'} ({a.reason})"
                    for a in actions
                )
                or "none"
            )
        )
        _LOGGER.debug("%s", "\n".join(lines))

    def _describe(self, unit: ManagedDevice | Supply, device_input: DeviceInput, now: float) -> str:
        parts = [
            f"{device_input.label}:",
            "requested" if unit.requested else "not requested",
            "granted" if unit.granted else "not granted",
            f"nominal {device_input.nominal_power:.0f} W",
        ]
        if device_input.measured_power is not None:
            parts.append(f"measured {device_input.measured_power:.0f} W")
        if (left := device_input.on_left(now)) > 0 and unit.granted:
            parts.append(f"min on {left:.0f} s left")
        if (left := device_input.off_left(now)) > 0 and not unit.granted:
            parts.append(f"min off {left:.0f} s left")
        if device_input.followed:
            parts.append("switched by hand")
        if isinstance(unit, ManagedDevice):
            parts.append(self._describe_control(unit))
        return f"{parts[0]} {', '.join(parts[1:])}"

    def _describe_control(self, device: ManagedDevice) -> str:
        state = self.hass.states.get(device.control_entity)
        text = f"{device.control_entity} {state.state if state else 'missing'}"
        if state is not None and device.uses_modes:
            temp = state.attributes.get(ATTR_TEMPERATURE)
            text += f" {temp} °" if temp is not None else ""
            text += f" (asked {device.desired_mode or '-'}"
            text += f" {device.desired_temp} °)" if device.desired_temp is not None else ")"
        if isinstance(device, ManagedDevice) and device.supply_id:
            text = (
                f"{device.name} [priority {device.priority}]: "
                + ("requested, " if device.requested else "not requested, ")
                + text
            )
        return text

    def _compensate(self) -> None:
        """Weather compensation: a heat pump's setpoint from the outdoor temperature."""
        for device in self.devices.values():
            if not device.compensated or not device.managed:
                continue
            outdoor = self.hass.states.get(device.outdoor_sensor or "")
            outdoor_temp = to_float(outdoor.state) if _known(outdoor) else None
            if outdoor_temp is None:
                _LOGGER.debug(
                    "%s: outdoor temperature %s unavailable, setpoint kept at %s",
                    device.name,
                    device.outdoor_sensor,
                    device.desired_temp,
                )
                continue
            curve = curve_setpoint(outdoor_temp, device.setpoint_at_0, device.setpoint_at_15)
            state = self.hass.states.get(device.control_entity)
            attrs = state.attributes if state else {}
            # Within the device's own limits, so it isn't asked for what it can't take
            if (low := to_float(attrs.get(ATTR_MIN_TEMP))) is not None:
                curve = max(curve, low)
            if (high := to_float(attrs.get(ATTR_MAX_TEMP))) is not None:
                curve = min(curve, high)
            step = to_float(attrs.get(ATTR_TARGET_TEMP_STEP)) or 1
            setpoint = next_setpoint(curve, device.desired_temp, step)
            _LOGGER.debug(
                "%s: outdoor %.1f °C -> curve %.1f °C (%.1f °C at 0 °C, %.1f °C at 15 °C), "
                "setpoint %s",
                device.name,
                outdoor_temp,
                curve,
                device.setpoint_at_0,
                device.setpoint_at_15,
                f"{device.desired_temp} kept" if setpoint is None else f"-> {setpoint}",
            )
            if setpoint is not None:
                if device.desired_temp is not None:
                    _LOGGER.info(
                        "%s: setpoint %s -> %s °C for %.1f °C outside",
                        device.name,
                        device.desired_temp,
                        setpoint,
                        outdoor_temp,
                    )
                device.desired_temp = setpoint
                self._save()

    def _sync_members(self, supply: Supply, now: float, reason: str | None = None) -> bool:
        """A supply's devices run while it is granted and they are requested.

        The last one released keeps running until the supply itself is released, so the
        supply's minimum on time protects the outdoor unit. True when a grant changed.
        """
        devices = supply.active
        any_requested = any(d.requested for d in devices)
        changed = False
        for device in devices:
            run = supply.granted and (device.requested or (device.granted and not any_requested))
            if run == device.granted:
                continue
            device.granted = run
            device.changed_at = now
            device.reason = reason or (Reason.HEADROOM if run else Reason.RELEASED)
            device.commanded_at = None
            changed = True
        return changed

    def _apply(
        self, unit: ManagedDevice | Supply, action: Action, grid: GridSnapshot, now: float
    ) -> None:
        unit.granted = action.grant
        unit.changed_at = now
        unit.reason = action.reason
        unit.commanded_at = None
        if isinstance(unit, Supply):
            self._sync_members(unit, now, action.reason)
        if action.grant:
            verb = "Restoring"
        else:
            verb = "Releasing" if action.reason is Reason.RELEASED else "Shedding"
        _LOGGER.info(
            "%s %s (%s): import %s W, headroom %s W",
            verb,
            self.label(unit),
            action.reason,
            "?" if grid.grid_import is None else f"{grid.grid_import:.0f}",
            "?" if grid.headroom is None else f"{grid.headroom:.0f}",
        )
        if action.reason is Reason.RELEASED:
            return
        self.hass.bus.async_fire(
            EVENT_DEVICE_RESTORED if action.grant else EVENT_DEVICE_SHED,
            {
                "device": unit.name,
                "device_id": self.registry_device_id(unit),
                "devices": [d.name for d in unit.active] if isinstance(unit, Supply) else [],
                "reason": action.reason.value,
                "power": unit.nominal_power,
                "grid_import": grid.grid_import,
            },
        )

    def unit(self, unit_id: str) -> ManagedDevice | Supply:
        return self.devices.get(unit_id) or self.supplies[unit_id]

    def label(self, unit: ManagedDevice | Supply) -> str:
        """The name, with a supply's requested devices: "Outdoor unit (Bedroom AC, Living AC)"."""
        if isinstance(unit, Supply) and (names := [d.name for d in unit.active if d.requested]):
            return f"{unit.name} ({', '.join(names)})"
        return unit.name

    # ---- Notifications ---------------------------------------------------

    def _notify_overload(self, actions: list[Action], grid: GridSnapshot) -> None:
        """One message for the devices switched off in this cycle because of overload."""
        shed = [a for a in actions if a.reason in (Reason.OVER_TARGET, Reason.EMERGENCY)]
        if not shed or not self.notifications[CONF_NOTIFY_SHED]:
            return
        names = ", ".join(self.label(self.unit(a.device_id)) for a in shed)
        if any(a.reason is Reason.EMERGENCY for a in shed):
            cause = f"over the {self.limit:.0f} W limit"
        else:
            cause = f"over the {grid.target:.0f} W target"
        self._notify(f"Switched off {names}: grid import {grid.grid_import:.0f} W is {cause}.")

    def _check_limit_warning(self, grid: GridSnapshot) -> None:
        """Warn once when import comes close to the limit; again after it was under target."""
        if grid.grid_import is None:
            return
        if grid.grid_import <= grid.target:
            self._limit_warned = False
            return
        level = self.limit - self.notifications[CONF_WARNING_MARGIN]
        if self._limit_warned or grid.grid_import < level:
            return
        self._limit_warned = True
        if self.notifications[CONF_NOTIFY_LIMIT]:
            self._notify(
                f"Grid import {grid.grid_import:.0f} W is close to the {self.limit:.0f} W limit."
            )

    @callback
    def _notify(self, message: str) -> None:
        _LOGGER.warning("%s", message)
        targets = self.notifications[CONF_NOTIFY_TARGETS]
        if targets:
            self.config_entry.async_create_background_task(
                self.hass, self._async_send(targets, message), "house_power_manager notify"
            )

    async def _async_send(self, targets: list[str], message: str) -> None:
        for target in targets:
            name = target.removeprefix("notify.")
            if self.hass.services.has_service("notify", name):
                # A notify action, e.g. notify.mobile_app_my_phone
                service = name
                data = {"title": "House Power Manager", "message": message}
            else:
                # A notify entity, e.g. a notify group helper: notify.send_message
                service = "send_message"
                data = {"entity_id": f"notify.{name}", "message": f"House Power Manager: {message}"}
            try:
                await self.hass.services.async_call("notify", service, data, blocking=True)
            except Exception as err:  # a broken notifier must not stop balancing
                _LOGGER.warning("notify.%s failed: %s", name, err)

    async def _async_enforce(self, now: float) -> None:
        """Bring each managed control entity to its grant, retrying slow devices."""
        for device in self.devices.values():
            state = self.hass.states.get(device.control_entity)
            if not device.managed or not _known(state):
                continue
            commands = self._commands(device, state)
            if not commands:
                continue
            if device.commanded_at is not None:
                if now - device.commanded_at < max(device.latency, RETRY_SECONDS):
                    continue
                _LOGGER.info(
                    "%s is %s but %s: sending the command again",
                    device.control_entity,
                    state.state,
                    "granted" if device.granted else "not granted",
                )
            device.commanded_at = now
            for service, data in commands:
                await self._async_call(device, service, data)

    @staticmethod
    def _commands(device: ManagedDevice, state: State) -> list[tuple[str, dict[str, Any]]]:
        """What brings the control entity to the grant; nothing when it is there already.

        A climate device or water heater is switched with its mode (turn_on / turn_off are
        optional features for both): on in the mode asked for, with the setpoint asked for.
        """
        is_on = state.state != STATE_OFF
        if not device.uses_modes:
            if is_on == device.granted:
                return []
            return [(SERVICE_TURN_ON if device.granted else SERVICE_TURN_OFF, {})]
        control = MODE_CONTROLS[device.kind]
        if not device.granted:
            if not is_on:
                return []
            if STATE_OFF in modes(device, state):
                return [(control.service, {control.field: STATE_OFF})]
            return [(SERVICE_TURN_OFF, {})]
        mode = on_mode(device, state)
        if is_on and (not device.desired_mode or state.state == mode):
            # Running; in its own mode until a mode is asked for. A weather-compensated
            # setpoint is kept up to date while it runs.
            setpoint = to_float(state.attributes.get(ATTR_TEMPERATURE))
            if (
                device.compensated
                and device.desired_temp is not None
                and (setpoint is None or abs(setpoint - device.desired_temp) > 0.01)
            ):
                return [(SERVICE_SET_TEMPERATURE, {ATTR_TEMPERATURE: device.desired_temp})]
            return []
        if mode is None:  # nothing to choose from: plain on
            return [] if is_on else [(SERVICE_TURN_ON, {})]
        commands = [(control.service, {control.field: mode})]
        if device.desired_temp is not None:
            commands.append((SERVICE_SET_TEMPERATURE, {ATTR_TEMPERATURE: device.desired_temp}))
        return commands

    async def _async_call(
        self, device: ManagedDevice, service: str, data: dict[str, Any] | None = None
    ) -> None:
        """A command to the control entity; its echo is not taken for a manual change."""
        device.commanded_at = dt_util.utcnow().timestamp()
        _LOGGER.debug("%s: %s %s %s", device.name, service, device.control_entity, data or "")
        try:
            await self.hass.services.async_call(
                split_entity_id(device.control_entity)[0],
                service,
                {ATTR_ENTITY_ID: device.control_entity, **(data or {})},
                blocking=False,
            )
        except HomeAssistantError as err:
            _LOGGER.warning("Cannot %s %s: %s", service, device.control_entity, err)

    # ---- Readings --------------------------------------------------------

    def registry_device_id(self, device: PowerUnit) -> str | None:
        """The device registry id. `async_get_device` is deprecated from HA 2026.10 and its
        replacement doesn't exist in older versions, so the entry's devices are searched."""
        registry = dr.async_get(self.hass)
        for entry in dr.async_entries_for_config_entry(registry, self.config_entry.entry_id):
            if (DOMAIN, device.id) in entry.identifiers:
                return entry.id
        return None

    def measured_power(self, device: PowerUnit) -> float | None:
        """W from the device's power sensor; None without one or while it can't be read."""
        if not device.power_sensor:
            return None
        state = self.hass.states.get(device.power_sensor)
        if not _known(state):
            return None
        try:
            return to_watts(float(state.state), state.attributes.get(ATTR_UNIT_OF_MEASUREMENT))
        except ValueError:
            return None

    def _is_on(self, unit: ManagedDevice | Supply) -> bool:
        """The control entity is on (a supply: any of its devices); while it can't be read,
        the grant is assumed."""
        if isinstance(unit, Supply):
            return any(self._is_on(device) for device in unit.members)
        state = self.hass.states.get(unit.control_entity)
        return state.state != STATE_OFF if _known(state) else unit.granted

    def device_power(self, unit: ManagedDevice | Supply) -> float:
        """W drawn: the power sensor, else the declared power while it is on."""
        measured = self.measured_power(unit)
        if measured is not None:
            return measured
        return unit.nominal_power if self._is_on(unit) else 0.0

    @property
    def managed_load(self) -> float:
        """Managed devices on their own plus shared supplies (which include their devices)."""
        standalone = sum(
            self.device_power(d) for d in self.devices.values() if d.managed and not d.supply_id
        )
        return standalone + sum(self.device_power(s) for s in self.supplies.values() if s.active)

    # ---- Changes from entities, services and the UI ----------------------

    @callback
    def apply_entry_update(self, entry: HpmConfigEntry) -> bool:
        """Take limits, notifications and priorities live. False when a reload is needed."""
        options = entry.options
        changed = {
            k
            for k in options.keys() | self._options.keys()
            if options.get(k) != self._options.get(k)
        }
        if changed - LIVE_OPTIONS or _reload_relevant(entry) != self._subentries:
            return False
        self._options = dict(options)
        self.limit = float(options[CONF_IMPORT_LIMIT])
        self.margin = float(options[CONF_MARGIN])
        self.on_margin = float(options[CONF_ON_MARGIN])
        apply_log_level(options)
        self.notifications = _notifications(options)
        for subentry_id, device in self.devices.items():
            device.priority = int(entry.subentries[subentry_id].data[CONF_PRIORITY])
        self._refresh_now()
        return True

    @callback
    def async_set_option(self, key: str, value: float) -> None:
        """Store a runtime-adjustable setting; the entry update listener applies it."""
        options = {**self.config_entry.options, key: value}
        if options[CONF_ON_MARGIN] >= options[CONF_IMPORT_LIMIT]:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="margin_too_large"
            )
        if options[CONF_ON_MARGIN] < options[CONF_MARGIN]:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="on_margin_too_small"
            )
        self.hass.config_entries.async_update_entry(self.config_entry, options=options)

    @callback
    def async_set_enabled(self, enabled: bool) -> None:
        if enabled != self.enabled:
            _LOGGER.info("Power management %s", "enabled" if enabled else "disabled")
        self.enabled = enabled
        self._save()
        self.async_update_listeners()
        if enabled:
            self._refresh_now()

    @callback
    def async_request(self, device: ManagedDevice, requested: bool) -> None:
        if requested != device.requested:
            _LOGGER.info("%s %s", device.name, "requested" if requested else "released")
        device.requested = requested
        self._save()
        self.async_update_listeners()
        self._refresh_now()

    async def async_mode_command(
        self,
        device: ManagedDevice,
        *,
        mode: str | None = None,
        on: bool | None = None,
        temperature: float | None = None,
        fan_mode: str | None = None,
    ) -> None:
        """A command to a power-managed stand-in (climate entity or water heater).

        A mode other than off (or on) is a request, off releases it; the device gets the
        mode once granted. Setpoint and fan mode go to the device while it runs. With
        power management off, or the device left alone, everything goes straight through.
        """
        through = not self.enabled or not device.managed
        if temperature is not None and device.compensated and not through:
            _LOGGER.debug(
                "%s: setpoint %s not taken: it follows the outdoor temperature",
                device.name,
                temperature,
            )
            temperature = None
        if temperature is not None:
            device.desired_temp = temperature
            if through or device.granted:
                await self._async_call(
                    device, SERVICE_SET_TEMPERATURE, {ATTR_TEMPERATURE: temperature}
                )
        if fan_mode is not None:
            await self._async_call(device, SERVICE_SET_FAN_MODE, {ATTR_FAN_MODE: fan_mode})
        if mode is not None:
            on = mode != STATE_OFF
            if on:
                device.desired_mode = mode
        if on is not None:
            if on != device.requested:
                _LOGGER.info("%s %s", device.name, "requested" if on else "released")
            device.requested = on
            if through:
                device.granted = on
            if through or (on and device.granted):
                if mode is not None:
                    control = MODE_CONTROLS[device.kind]
                    await self._async_call(device, control.service, {control.field: mode})
                else:
                    await self._async_call(device, SERVICE_TURN_ON if on else SERVICE_TURN_OFF)
        self._save()
        self.async_update_listeners()
        if not through:
            self._refresh_now()

    @callback
    def async_set_managed(self, device: ManagedDevice, managed: bool) -> None:
        """When management resumes, the device's current state is taken over."""
        if managed == device.managed:
            return
        _LOGGER.info("%s %s", device.name, "managed" if managed else "overridden: left alone")
        device.managed = managed
        if managed:
            self._take_over(device)
        self._save()
        self.async_update_listeners()
        self._refresh_now()

    @callback
    def async_set_priority(self, device: ManagedDevice, priority: int) -> None:
        """Store a new priority; the entry update listener applies it."""
        subentry = self.config_entry.subentries[device.id]
        self.hass.config_entries.async_update_subentry(
            self.config_entry, subentry, data={**subentry.data, CONF_PRIORITY: priority}
        )


def _watts(value: float | None) -> str:
    return "?" if value is None else f"{value:.0f} W"
