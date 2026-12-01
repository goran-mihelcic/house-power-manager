"""The dashboard generator in dashboards/power_manager.jinja."""

from pathlib import Path

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.template import Template
import yaml

from .conftest import device, member, set_grid, setup_booleans, setup_hpm, supply

GENERATOR = Path(__file__).parent.parent / "dashboards" / "power_manager.jinja"


async def _render(hass: HomeAssistant, source: str, **variables) -> str:
    return Template(source, hass).async_render(variables, parse_result=False)


async def _dashboard(hass: HomeAssistant) -> dict:
    source = await hass.async_add_executor_job(GENERATOR.read_text, "utf-8")
    return yaml.safe_load(await _render(hass, source))


async def _setup(hass: HomeAssistant) -> None:
    await setup_booleans(hass, "floor", "pool", "bedroom_ac")
    set_grid(hass, 3000)
    await setup_hpm(
        hass,
        [
            device("floor", "Floor heating", "input_boolean.floor", 2000, priority=5),
            device("pool", "Pool pump", "input_boolean.pool", 1000, priority=1),
            supply("outdoor", "Outdoor unit", 2500),
            member("bedroom_ac", "Bedroom AC", "input_boolean.bedroom_ac", "outdoor", 3),
        ],
    )


async def test_one_tile_per_device_most_important_first(hass: HomeAssistant) -> None:
    await _setup(hass)
    dashboard = await _dashboard(hass)
    house, devices = dashboard["views"][0]["sections"]
    assert [c.get("entity") for c in house["cards"][1:]] == [
        "switch.hpm_enabled",
        "sensor.hpm_headroom",
        "sensor.hpm_managed_load",
        "sensor.hpm_grid_import",
        "sensor.hpm_status",
    ]
    tiles = devices["cards"][1:]
    assert [(t["primary"], t["entity"]) for t in tiles] == [
        ("Floor heating", "sensor.floor_heating_state"),
        ("Bedroom AC", "sensor.bedroom_ac_state"),
        ("Outdoor unit", "sensor.outdoor_unit_state"),
        ("Pool pump", "sensor.pool_pump_state"),
    ]


async def _tile(hass: HomeAssistant, entity: str) -> tuple[str, str]:
    dashboard = await _dashboard(hass)
    tile = next(
        t for t in dashboard["views"][0]["sections"][1]["cards"] if t.get("entity") == entity
    )
    return (
        await _render(hass, tile["secondary"], entity=entity),
        await _render(hass, tile["icon_color"], entity=entity),
    )


async def test_tiles_show_off_requested_and_granted(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    await _setup(hass)
    assert await _tile(hass, "sensor.floor_heating_state") == ("Off", "grey")

    set_grid(hass, 6000)  # no room for the floor heating
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": "switch.floor_heating_requested"}, blocking=True
    )
    await hass.async_block_till_done()
    assert await _tile(hass, "sensor.floor_heating_state") == ("Requested", "orange")

    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": "switch.pool_pump_requested"}, blocking=True
    )
    await hass.async_block_till_done()
    assert await _tile(hass, "sensor.pool_pump_state") == ("Granted 1000 W", "green")

    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": "switch.pool_pump_managed"}, blocking=True
    )
    await hass.async_block_till_done()
    assert await _tile(hass, "sensor.pool_pump_state") == ("Manual", "blue")


async def test_device_on_a_supply_names_it(hass: HomeAssistant) -> None:
    await _setup(hass)
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": "switch.bedroom_ac_requested"}, blocking=True
    )
    await hass.async_block_till_done()
    assert await _tile(hass, "sensor.bedroom_ac_state") == ("Granted (Outdoor unit)", "green")
    assert await _tile(hass, "sensor.outdoor_unit_state") == ("Granted 2500 W", "green")


async def _tap(hass: HomeAssistant, entity: str) -> dict:
    """Run a device tile's tap action as the dashboard would; returns the action."""
    dashboard = await _dashboard(hass)
    tile = next(
        t for t in dashboard["views"][0]["sections"][1]["cards"] if t.get("entity") == entity
    )
    action = tile["tap_action"]
    if action["action"] == "perform-action":
        domain, service = action["perform_action"].split(".")
        await hass.services.async_call(domain, service, action["target"], blocking=True)
        await hass.async_block_till_done()
    return tile


async def test_tapping_a_device_toggles_its_request(hass: HomeAssistant) -> None:
    await _setup(hass)
    tile = await _tap(hass, "sensor.pool_pump_state")  # Off -> requested, and granted
    assert tile["tap_action"]["target"] == {"entity_id": "switch.pool_pump_requested"}
    assert tile["hold_action"] == {"action": "more-info"}
    assert hass.states.get("switch.pool_pump_requested").state == "on"
    assert await _tile(hass, "sensor.pool_pump_state") == ("Granted 1000 W", "green")

    await _tap(hass, "sensor.pool_pump_state")  # granted -> released
    assert await _tile(hass, "sensor.pool_pump_state") == ("Off", "grey")

    set_grid(hass, 6000)  # no room: requested, not granted
    await _tap(hass, "sensor.floor_heating_state")
    assert await _tile(hass, "sensor.floor_heating_state") == ("Requested", "orange")
    await _tap(hass, "sensor.floor_heating_state")  # requested -> released
    assert await _tile(hass, "sensor.floor_heating_state") == ("Off", "grey")


async def test_tapping_a_supply_opens_its_details(hass: HomeAssistant) -> None:
    await _setup(hass)
    tile = await _tap(hass, "sensor.outdoor_unit_state")
    assert tile["tap_action"] == {"action": "more-info"}
    assert "hold_action" not in tile
