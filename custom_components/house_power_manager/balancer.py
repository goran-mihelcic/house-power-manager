"""Balancing decisions, free of Home Assistant so they can be unit tested.

The coordinator measures grid import, describes each managed device as a
`DeviceInput` and calls `decide`, which returns the grant changes to make.

- Over target: shed granted devices in ascending priority (1 first) until the
  deficit is covered. Minimum on-times are respected unless import is above the
  hard limit itself.
- Under target: restore one requested device per cycle, most important first,
  if headroom covers its nominal power plus hysteresis and its minimum off-time
  has passed. If the most important waiting device doesn't fit, less important
  running devices are shed to make room for it (preemption).
- Changes made within a device's latency are not in the measurement yet. Their
  power is accounted for when shedding, and nothing is restored until they
  have settled.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum

_WATTS_PER_UNIT: dict[str, float] = {"W": 1.0, "kW": 1_000.0, "MW": 1_000_000.0}
POWER_UNITS = frozenset(_WATTS_PER_UNIT)


class Status(StrEnum):
    """What the integration is doing about grid import."""

    NORMAL = "normal"  # import at or below target
    LIMITING = "limiting"  # import above target
    EMERGENCY = "emergency"  # import above the hard limit
    SENSOR_FAULT = "sensor_fault"  # no trustworthy measurement


def to_watts(value: float, unit: str | None) -> float:
    """Convert a power reading to W. A missing or unknown unit is refused, not guessed."""
    factor = _WATTS_PER_UNIT.get(unit) if unit else None
    if factor is None:
        raise ValueError(f"unsupported power unit: {unit!r}")
    return value * factor


def normalize_import(value: float, unit: str | None, import_positive: bool) -> float:
    """Grid power in W: positive while importing, negative while exporting."""
    watts = to_watts(value, unit)
    return watts if import_positive else -watts


@dataclass(frozen=True, slots=True)
class GridSnapshot:
    """One evaluation of grid import against the limit."""

    grid_import: float | None  # W, negative while exporting; None until known
    limit: float
    margin: float
    fault: str | None = None  # why there is no trustworthy measurement

    @property
    def target(self) -> float:
        return self.limit - self.margin

    @property
    def headroom(self) -> float | None:
        """W that may still be drawn before reaching target; negative when over it."""
        if self.grid_import is None:
            return None
        return self.target - self.grid_import

    @property
    def status(self) -> Status | None:
        """None while waiting for the first reading after start-up."""
        if self.fault:
            return Status.SENSOR_FAULT
        if self.grid_import is None:
            return None
        if self.grid_import > self.limit:
            return Status.EMERGENCY
        if self.grid_import > self.target:
            return Status.LIMITING
        return Status.NORMAL


class Reason(StrEnum):
    """Why a grant changed."""

    HEADROOM = "headroom"  # restored: enough headroom
    RELEASED = "released"  # the request ended
    OVER_TARGET = "over_target"
    EMERGENCY = "emergency"  # import above the hard limit
    PREEMPTED = "preempted"  # made room for a more important device
    MANUAL = "manual"  # switched outside the integration: followed, not decided here


@dataclass(frozen=True, slots=True)
class DeviceInput:
    """A managed device as the balancer sees it. Times are seconds (epoch)."""

    id: str
    priority: int  # 1 = shed first
    nominal_power: float  # W when running
    measured_power: float | None  # W from its power sensor, None without one
    requested: bool
    granted: bool
    min_on: float = 0
    min_off: float = 0
    latency: float = 0  # s before a grant change shows in the measurement
    changed_at: float | None = None  # last grant change
    commanded_at: float | None = None  # last command to the device, e.g. re-applying a grant
    # Switched outside the integration: its power isn't anticipated, so it is only shed
    # once the measurement shows import over target
    followed: bool = False
    name: str = ""  # for the decision trace
    import_at_change: float | None = None  # W grid import when changed or commanded

    @property
    def label(self) -> str:
        return f"{self.name or self.id} [priority {self.priority}]"

    def settling(self, now: float) -> bool:
        """A recent change or command may not show in the measurement yet."""
        return self.settle_left(now) > 0

    def settle_left(self, now: float) -> float:
        times = [t for t in (self.changed_at, self.commanded_at) if t is not None]
        return max(self.latency - (now - max(times)), 0) if times else 0

    def on_long_enough(self, now: float) -> bool:
        return self.on_left(now) <= 0

    def on_left(self, now: float) -> float:
        """s of minimum on time still to run."""
        return 0 if self.changed_at is None else self.min_on - (now - self.changed_at)

    def off_long_enough(self, now: float) -> bool:
        return self.off_left(now) <= 0

    def off_left(self, now: float) -> float:
        """s of minimum off time still to wait."""
        return 0 if self.changed_at is None else self.min_off - (now - self.changed_at)

    def load(self, now: float) -> float:
        """W that revoking the grant would free."""
        if self.settling(now) or self.measured_power is None:
            return self.nominal_power
        return self.measured_power

    def unseen(self, now: float, grid_import: float | None = None) -> float:
        """W a recent grant change will still add to (negative: remove from) the measurement.

        What already shows counts: the device's own power sensor, or how far grid import
        has moved since the change (`import_at_change`). Without that a device already
        drawing was counted again for its whole latency, pushed import over target on
        paper and was switched off while import was well under target (2026-12-01).
        """
        if self.followed or not self.settling(now):
            return 0.0
        nominal, measured = self.nominal_power, self.measured_power
        moved = (
            grid_import - self.import_at_change
            if grid_import is not None and self.import_at_change is not None
            else None
        )
        if self.granted:
            arrived = max(measured or 0.0, moved or 0.0)
            return nominal - min(max(arrived, 0.0), nominal)
        drawing = nominal if measured is None else measured
        if moved is not None:
            drawing = min(drawing, nominal - min(max(-moved, 0.0), nominal))
        return -drawing


@dataclass(frozen=True, slots=True)
class Action:
    device_id: str
    grant: bool
    reason: Reason


def _shed_order(devices: Iterable[DeviceInput], now: float) -> list[DeviceInput]:
    """Least important first; among equals the largest load, so fewer devices go off."""
    return sorted(devices, key=lambda d: (d.priority, -d.load(now), d.id))


def decide(
    grid: GridSnapshot,
    devices: Sequence[DeviceInput],
    now: float,
    hysteresis: float = 0,
    trace: list[str] | None = None,
) -> list[Action]:
    """The grant changes to make now.

    `hysteresis` is the extra headroom needed to switch a device on (switch-on margin minus
    switch-off margin). With a `trace` list, why: a line for each step and each device.
    """
    actions: list[Action] = []
    revoked: set[str] = set()

    def note(text: str) -> None:
        if trace is not None:
            trace.append(text)

    def revoke(device: DeviceInput, reason: Reason) -> None:
        actions.append(Action(device.id, False, reason))
        revoked.add(device.id)

    for device in devices:
        if device.granted and not device.requested:
            if device.on_long_enough(now):
                revoke(device, Reason.RELEASED)
                note(f"{device.label}: request ended -> switched off")
            else:
                left = device.on_left(now)
                note(f"{device.label}: request ended, runs {left:.0f} s more (minimum on time)")

    if grid.headroom is None:  # no trustworthy measurement: hold
        note(f"No trustworthy grid measurement ({grid.fault}): grants held, nothing switched on")
        return actions

    # Headroom once changes not yet in the measurement have taken effect
    pending = {d.id: d.unseen(now, grid.grid_import) for d in devices if d.id not in revoked}
    headroom = grid.headroom - sum(pending.values())
    headroom += sum(d.load(now) for d in devices if d.id in revoked)
    for device in devices:
        if (unseen := pending.get(device.id)) or (device.id in pending and device.settling(now)):
            since = (
                f", import {device.import_at_change:.0f} W at the change"
                if device.import_at_change is not None
                else ""
            )
            note(
                f"{device.label}: {unseen:+.0f} W not in the measurement yet "
                f"({device.settle_left(now):.0f} s of {device.latency:.0f} s latency left{since})"
            )
    for device in devices:
        if device.id in revoked:
            note(f"{device.label}: switching off frees {device.load(now):.0f} W")
    note(f"Headroom {grid.headroom:.0f} W measured, {headroom:.0f} W once pending changes show")
    running = [d for d in devices if d.granted and d.id not in revoked and d.load(now) > 0]

    if headroom < 0:
        emergency = grid.status is Status.EMERGENCY
        note(
            f"Over target by {-headroom:.0f} W"
            + (": over the hard limit, minimum on times ignored" if emergency else "")
        )
        for device in _shed_order(running, now):
            if headroom >= 0:
                note(f"{device.label}: keeps running, enough was shed")
                continue
            if emergency or device.on_long_enough(now):
                reason = Reason.EMERGENCY if emergency else Reason.OVER_TARGET
                revoke(device, reason)
                headroom += device.load(now)
                note(f"{device.label}: shed ({reason}), frees {device.load(now):.0f} W")
            else:
                note(f"{device.label}: kept, {device.on_left(now):.0f} s of minimum on time left")
        if headroom < 0:
            note(f"Still {-headroom:.0f} W over target: nothing more can be shed now")
        return actions

    if actions:
        note("A device was switched off this cycle: switching on waits for the next")
        return actions
    if settling := [d for d in devices if d.settling(now)]:
        names = ", ".join(f"{d.label} {d.settle_left(now):.0f} s" for d in settling)
        note(f"Waiting for changes to show in the measurement ({names}): nothing switched on")
        return actions  # one step per cycle, on a settled measurement

    for device in devices:
        if device.requested and not device.granted and not device.off_long_enough(now):
            note(f"{device.label}: waits {device.off_left(now):.0f} s more (minimum off time)")
    waiting = sorted(
        (d for d in devices if d.requested and not d.granted and d.off_long_enough(now)),
        key=lambda d: (-d.priority, d.id),
    )
    for device in waiting:
        need = device.nominal_power + hysteresis
        if headroom >= need:
            note(
                f"{device.label}: needs {need:.0f} W ({device.nominal_power:.0f} W + "
                f"{hysteresis:.0f} W switch-on margin), headroom {headroom:.0f} W -> switched on"
            )
            return [Action(device.id, True, Reason.HEADROOM)]
        lower = [d for d in running if d.priority < device.priority and d.on_long_enough(now)]
        freeable = sum(d.load(now) for d in lower)
        if headroom + freeable >= need:
            for victim in _shed_order(lower, now):
                if headroom >= need:
                    break
                revoke(victim, Reason.PREEMPTED)
                headroom += victim.load(now)
                note(
                    f"{victim.label}: switched off to make room for {device.label}, "
                    f"frees {victim.load(now):.0f} W"
                )
            note(f"{device.label}: switched on once that shows in the measurement")
            return actions
        note(
            f"{device.label}: needs {need:.0f} W, headroom {headroom:.0f} W"
            + (f" (+{freeable:.0f} W from less important devices)" if freeable else "")
            + " -> waits"
        )
    return actions
