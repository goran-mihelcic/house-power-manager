"""Weather compensation: a heating setpoint from the outdoor temperature.

Free of Home Assistant so it can be unit tested. The setpoint is a straight line through
the setpoints at 0 °C and at 15 °C outside, and flat beyond those two points.
"""

from __future__ import annotations

COLD = 0.0  # °C outside
MILD = 15.0


def curve_setpoint(outdoor: float, at_cold: float, at_mild: float) -> float:
    """The setpoint for this outdoor temperature."""
    outdoor = min(max(outdoor, COLD), MILD)
    return at_cold + (at_mild - at_cold) * (outdoor - COLD) / (MILD - COLD)


def next_setpoint(curve: float, current: float | None, step: float) -> float | None:
    """The setpoint to send, rounded to the device's step; None to keep the current one.

    It changes only once the curve is more than ¾ step away from the current setpoint, so an
    outdoor temperature on a rounding edge doesn't make it go back and forth.
    """
    if current is not None and abs(curve - current) <= 0.75 * step:
        return None
    return round(curve / step) * step
