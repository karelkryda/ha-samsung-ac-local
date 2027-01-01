"""Tests for non-blocking config entry setup and lifecycle integration."""

import asyncio
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.samsung_ac_local.api import ACStatus, DeviceInfo
from custom_components.samsung_ac_local.const import DOMAIN, Power
from custom_components.samsung_ac_local.service import (
    AcSessionService,
    ServiceConfig,
    ServiceState,
)


async def test_nonblocking_setup_stable_ids_and_background_recovery(
    hass: HomeAssistant,
) -> None:
    """Setup loads immediately while AC offline, entities recover on service push."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        data={"host": "192.168.1.100"},
        unique_id="192.168.1.100",
    )
    entry.add_to_hass(hass)

    def _fake_start(self: AcSessionService) -> None:
        self._state = ServiceState.QUIET_GUARD

    with (
        patch.object(AcSessionService, "start", _fake_start),
        patch(
            "custom_components.samsung_ac_local.build_service_config",
            return_value=ServiceConfig(port=49155, startup_quiet=30.0),
        ),
    ):
        ok = await asyncio.wait_for(
            hass.config_entries.async_setup(entry.entry_id), timeout=5.0
        )

    assert ok is True
    assert entry.state.name == "LOADED"
    runtime = entry.runtime_data
    assert runtime.coordinator.last_update_success is False
    assert entry.data["entity_device_id"] == "192.168.1.100"

    registry = er.async_get(hass)
    climate_ent = next(
        e
        for e in registry.entities.values()
        if e.config_entry_id == entry.entry_id and e.domain == "climate"
    )
    assert climate_ent.unique_id == "192.168.1.100_climate"

    runtime.service._device_info = DeviceInfo(model_id="MODEL-X", mac_wifi=None)
    assert runtime.service._on_status_cb is not None
    runtime.service._on_status_cb(ACStatus(power=Power.OFF))
    await hass.async_block_till_done()

    assert runtime.coordinator.last_update_success is True
    assert entry.data["device_info_cache"]["model_id"] == "MODEL-X"

    unloaded = await hass.config_entries.async_unload(entry.entry_id)
    assert unloaded is True
    assert runtime.service.state == ServiceState.STOPPED
