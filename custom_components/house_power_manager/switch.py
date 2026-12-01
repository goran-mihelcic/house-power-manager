"""Master switch and debug log file; requested and managed switches per device."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import ENTITY_ID_FORMAT, SwitchEntity, SwitchEntityDescription
from homeassistant.const import STATE_ON, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .coordinator import HpmConfigEntry, HpmCoordinator
from .entity import HpmDeviceEntity, HpmEntity

ENABLED = SwitchEntityDescription(key="enabled", translation_key="enabled")
REQUESTED = SwitchEntityDescription(key="requested", translation_key="requested")
MANAGED = SwitchEntityDescription(
    key="managed", translation_key="managed", entity_category=EntityCategory.CONFIG
)
DEBUG_LOG = SwitchEntityDescription(
    key="debug_log", translation_key="debug_log", entity_category=EntityCategory.CONFIG
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HpmConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    async_add_entities([HpmEnabledSwitch(coordinator), HpmDebugLogSwitch(coordinator)])
    for device in coordinator.devices.values():
        async_add_entities(
            [
                RequestedSwitch(coordinator, device, REQUESTED),
                ManagedSwitch(coordinator, device, MANAGED),
            ],
            config_subentry_id=device.id,
        )


class HpmEnabledSwitch(HpmEntity, SwitchEntity):
    """When off, the integration measures but leaves devices alone."""

    def __init__(self, coordinator: HpmCoordinator) -> None:
        super().__init__(coordinator, ENABLED, ENTITY_ID_FORMAT)

    @property
    def is_on(self) -> bool:
        return self.coordinator.enabled

    async def async_turn_on(self, **kwargs: Any) -> None:
        self.coordinator.async_set_enabled(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        self.coordinator.async_set_enabled(False)


class HpmDebugLogSwitch(HpmEntity, SwitchEntity, RestoreEntity):
    """Everything at debug level in /config/house_power_manager.log; kept after restarts."""

    def __init__(self, coordinator: HpmCoordinator) -> None:
        super().__init__(coordinator, DEBUG_LOG, ENTITY_ID_FORMAT)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None and last.state == STATE_ON:
            await self.coordinator.debug_log.async_enable()

    @property
    def is_on(self) -> bool:
        return self.coordinator.debug_log.active

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"path": self.coordinator.debug_log.path}

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.debug_log.async_enable()
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.debug_log.async_disable()
        self.async_write_ha_state()


class RequestedSwitch(HpmDeviceEntity, SwitchEntity):
    """Asks for power. The device itself is switched only when the request is granted."""

    @property
    def is_on(self) -> bool:
        return self._device.requested

    async def async_turn_on(self, **kwargs: Any) -> None:
        self.coordinator.async_request(self._device, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        self.coordinator.async_request(self._device, False)


class ManagedSwitch(HpmDeviceEntity, SwitchEntity):
    """When off, the device is left alone; its power still shows in grid import."""

    @property
    def is_on(self) -> bool:
        return self._device.managed

    async def async_turn_on(self, **kwargs: Any) -> None:
        self.coordinator.async_set_managed(self._device, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        self.coordinator.async_set_managed(self._device, False)
