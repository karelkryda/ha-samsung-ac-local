"""Tests for Samsung AC Local setup and config-entry migration."""

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.samsung_ac_local import async_migrate_entry
from custom_components.samsung_ac_local.const import DOMAIN

DEVICE_ID = "AA:BB:CC:DD:EE:FF"


async def test_migrate_v1_to_v3_strips_cert_paths(hass: HomeAssistant) -> None:
    """A v1 entry migrates all the way to v3 and drops the legacy cert paths."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"host": "192.168.1.100", "cert_path": "/x", "key_path": "/y"},
        version=1,
    )
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry) is True

    assert entry.version == 3
    assert entry.data == {"host": "192.168.1.100"}


async def test_migrate_v2_to_v3_renames_energy_unique_id(hass: HomeAssistant) -> None:
    """v2 -> v3 moves the energy unique_id to kWh while keeping the entity_id."""
    entry = MockConfigEntry(domain=DOMAIN, data={"host": "192.168.1.100"}, version=2)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    old = registry.async_get_or_create(
        "sensor", DOMAIN, f"{DEVICE_ID}_energy_wh", config_entry=entry
    )

    assert await async_migrate_entry(hass, entry) is True

    assert entry.version == 3
    migrated = registry.async_get(old.entity_id)
    assert migrated is not None
    assert migrated.unique_id == f"{DEVICE_ID}_energy_kwh"


async def test_migrate_v2_to_v3_leaves_other_entities_untouched(
    hass: HomeAssistant,
) -> None:
    """The migration renames only the energy sensor, not other entities."""
    entry = MockConfigEntry(domain=DOMAIN, data={"host": "192.168.1.100"}, version=2)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    power = registry.async_get_or_create(
        "sensor", DOMAIN, f"{DEVICE_ID}_power_w", config_entry=entry
    )

    assert await async_migrate_entry(hass, entry) is True

    assert entry.version == 3
    assert registry.async_get(power.entity_id).unique_id == f"{DEVICE_ID}_power_w"
