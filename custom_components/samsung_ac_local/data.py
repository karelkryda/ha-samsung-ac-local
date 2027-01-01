"""Runtime data types for the Samsung AC Local integration."""

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

    from .api import DeviceInfo, SamsungACClient
    from .coordinator import SamsungACCoordinator
    from .service import AcSessionService

type SamsungACConfigEntry = ConfigEntry[SamsungACData]


@dataclass
class SamsungACData:
    """Runtime data for a Samsung AC config entry."""

    client: SamsungACClient
    coordinator: SamsungACCoordinator
    device_info: DeviceInfo
    service: AcSessionService
    device_id: str
