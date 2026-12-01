"""Weather compensation maths, without Home Assistant."""

import pytest

from custom_components.house_power_manager.compensation import curve_setpoint, next_setpoint


@pytest.mark.parametrize(
    ("outdoor", "setpoint"),
    [(0, 40), (15, 30), (7.5, 35), (3, 38), (-10, 40), (25, 30)],
)
def test_curve(outdoor: float, setpoint: float) -> None:
    # 40 °C at 0 °C outside, 30 °C at 15 °C, flat beyond
    assert curve_setpoint(outdoor, 40, 30) == pytest.approx(setpoint)


def test_first_setpoint_is_rounded_to_the_step() -> None:
    assert next_setpoint(36.3, None, 1) == 36
    assert next_setpoint(36.3, None, 0.5) == 36.5


def test_small_changes_keep_the_setpoint() -> None:
    # 36 °C set; the curve drifting around 36.5 doesn't make it flip
    assert next_setpoint(36.6, 36, 1) is None
    assert next_setpoint(35.3, 36, 1) is None
    assert next_setpoint(36.8, 36, 1) == 37
    assert next_setpoint(35.1, 36, 1) == 35
