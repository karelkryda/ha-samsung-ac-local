"""
Button platform for the Samsung AC Local integration.

Exposes one-shot actions: start/stop auto-clean cycle, start/stop freeze wash.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, AutoCleanAction, FreezeWashAction
from .coordinator import SamsungACCoordinator

if TYPE_CHECKING:
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .data import SamsungACConfigEntry, SamsungACData
    from .service import AcSessionService


@dataclass(frozen=True, kw_only=True)
class SamsungACButtonDescription(ButtonEntityDescription):
    """Extended button description with Samsung-specific action."""

    method: str
    argument: Any


BUTTONS: tuple[SamsungACButtonDescription, ...] = (
    SamsungACButtonDescription(
        key="start_auto_clean",
        translation_key="start_auto_clean",
        method="set_auto_clean_action",
        argument=AutoCleanAction.START,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:vacuum",
    ),
    SamsungACButtonDescription(
        key="stop_auto_clean",
        translation_key="stop_auto_clean",
        method="set_auto_clean_action",
        argument=AutoCleanAction.STOP,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:stop-circle-outline",
    ),
    SamsungACButtonDescription(
        key="start_freeze_wash",
        translation_key="start_freeze_wash",
        method="set_freeze_wash_action",
        argument=FreezeWashAction.START,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:snowflake-melt",
    ),
    SamsungACButtonDescription(
        key="stop_freeze_wash",
        translation_key="stop_freeze_wash",
        method="set_freeze_wash_action",
        argument=FreezeWashAction.STOP,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:stop-circle-outline",
    ),
)


async def async_setup_entry(
    _hass: object,
    entry: SamsungACConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Samsung AC button entities."""
    data: SamsungACData = entry.runtime_data
    device_id = data.device_id
    async_add_entities(
        SamsungACButton(data.coordinator, data.service, description, device_id)
        for description in BUTTONS
    )


class SamsungACButton(CoordinatorEntity[SamsungACCoordinator], ButtonEntity):
    """Button entity for Samsung AC Local."""

    _attr_has_entity_name = True
    entity_description: SamsungACButtonDescription

    def __init__(
        self,
        coordinator: SamsungACCoordinator,
        service: AcSessionService,
        description: SamsungACButtonDescription,
        device_id: str,
    ) -> None:
        """
        Initialize the button.

        Args:
            coordinator: The data update coordinator.
            service: Session service handling command queue.
            description: Entity description defining the button type.
            device_id: Device identifier (MAC or host).

        """
        super().__init__(coordinator)
        self._service = service
        self.entity_description = description
        self._attr_unique_id = f"{device_id}_{description.key}"
        self._attr_device_info = {"identifiers": {(DOMAIN, device_id)}}

    async def async_press(self) -> None:
        """Execute the button action via session service queue."""
        desc = self.entity_description
        ok = bool(await self._service.async_call(desc.method, desc.argument))
        if not ok:
            msg = f"Кондиционер недоступен или не подтвердил действие ({desc.method})"
            raise HomeAssistantError(msg)
