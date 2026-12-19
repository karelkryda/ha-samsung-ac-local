"""
DataUpdateCoordinator for the Samsung AC Local integration.

Wraps the blocking SamsungACClient.get_status() call in an executor job
and provides the ACStatus dataclass to all subscribed entities.
"""

import time
from dataclasses import replace
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.core import callback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    ACStatus,
    SamsungACClient,
    SamsungACConnectionError,
    SamsungACRequestError,
)
from .const import LOGGER

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

DEFAULT_POLL_INTERVAL = 30
# How long a value set from HA wins over what the AC still reports
COMMAND_HOLD_SECONDS = 15


class SamsungACCoordinator(DataUpdateCoordinator[ACStatus]):
    """
    Coordinator for Samsung AC status polling.

    Calls the blocking DTLS/CoAP client in an executor thread and
    distributes the resulting ACStatus to all entities.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        client: SamsungACClient,
        poll_interval: int = DEFAULT_POLL_INTERVAL,
    ) -> None:
        """
        Initialize the coordinator.

        Args:
            hass: Home Assistant instance.
            client: Connected SamsungACClient instance.
            poll_interval: Polling interval in seconds.

        """
        super().__init__(
            hass,
            LOGGER,
            name=f"Samsung AC ({client.host})",
            update_interval=timedelta(seconds=poll_interval),
            always_update=False,
        )
        self.client = client
        self._pending: dict[str, tuple[Any, float]] = {}

    @callback
    def async_update_optimistic(self, **kwargs: Any) -> None:
        """
        Optimistically update status fields and notify all entities.

        Called after the AC confirms a command to immediately reflect
        the change in the UI. Also resets the poll timer to prevent a
        scheduled poll from overwriting with stale data.

        Args:
            **kwargs: ACStatus field names and their new values.

        """
        expiry = time.monotonic() + COMMAND_HOLD_SECONDS
        for field, value in kwargs.items():
            self._pending[field] = (value, expiry)

        self.async_set_updated_data(replace(self.data, **kwargs))

    def _apply_pending(self, status: ACStatus) -> ACStatus:
        """
        Keep recently commanded values over stale readings from the AC.

        The AC takes a few seconds to apply a command, and a poll that was
        already in flight can return the old value. Without this the entity
        would jump back and only change again on a later poll.
        """
        now = time.monotonic()
        hold: dict[str, Any] = {}
        for field, (value, expiry) in list(self._pending.items()):
            if expiry <= now or getattr(status, field) == value:
                del self._pending[field]
            else:
                hold[field] = value

        return replace(status, **hold) if hold else status

    async def _async_update_data(self) -> ACStatus:
        """Fetch AC status via the blocking DTLS client."""
        try:
            status = await self.hass.async_add_executor_job(self.client.get_status)
        except (SamsungACConnectionError, SamsungACRequestError) as err:
            msg = f"Error communicating with AC: {err}"
            raise UpdateFailed(msg) from err

        return self._apply_pending(status)
