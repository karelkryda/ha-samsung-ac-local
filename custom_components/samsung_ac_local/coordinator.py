"""
Push-driven DataUpdateCoordinator for the Samsung AC Local integration.

Session polling and timing belong exclusively to ``AcSessionService``.
This coordinator receives status pushes from the service on the HA loop and
fans them out to entities, keeping them available or marking them unavailable
on real session loss (never flapping on single missed polls).
"""

from dataclasses import replace
from time import monotonic
from typing import TYPE_CHECKING, Any

from homeassistant.core import callback
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)

from .api import ACStatus, SamsungACClient
from .const import LOGGER

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

DEFAULT_POLL_INTERVAL = 30
OPTIMISTIC_HOLD_S = 5.0


class SamsungACCoordinator(DataUpdateCoordinator[ACStatus]):
    """Push coordinator fed by AcSessionService callbacks."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: SamsungACClient,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
    ) -> None:
        """
        Initialize coordinator without self-polling timer.

        Args:
            hass: Home Assistant instance.
            client: Blocking AC transport client owned by the service.
            poll_interval: Kept for signature compatibility (service owns timing).

        """
        super().__init__(
            hass,
            LOGGER,
            name=f"Samsung AC ({client.host})",
            update_interval=None,
            always_update=False,
        )
        del poll_interval  # timing owned by service
        self.client = client
        self._optimistic_fields: dict[str, tuple[float, Any]] = {}

    @callback
    def push_status_from_service(self, status: ACStatus) -> None:
        """Deliver a fresh snapshot from service, keeping fresh optimistic fields."""
        now = monotonic()
        self._optimistic_fields = {
            k: v for k, v in self._optimistic_fields.items() if v[0] > now
        }
        if self._optimistic_fields:
            overrides = {k: v[1] for k, v in self._optimistic_fields.items()}
            status = replace(status, **overrides)
        self.async_set_updated_data(status)

    @callback
    def push_unavailable_from_service(self, reason: str) -> None:
        """Mark entities unavailable on real session loss (must run on HA loop)."""
        self.async_set_update_error(UpdateFailed(reason))

    @callback
    def async_update_optimistic(self, **kwargs: Any) -> None:
        """Apply confirmed optimistic fields immediately to UI and hold them briefly."""
        expires = monotonic() + OPTIMISTIC_HOLD_S
        for key, value in kwargs.items():
            self._optimistic_fields[key] = (expires, value)
        if self.data is not None:
            self.async_set_updated_data(replace(self.data, **kwargs))

    async def _async_update_data(self) -> ACStatus:
        """Return latest cached snapshot if requested manually."""
        if self.data is None:
            msg = "AC service has not produced its first snapshot yet"
            raise UpdateFailed(msg)
        return self.data
