"""
Samsung AC Local integration.

Controls Samsung OCF air conditioners locally via DTLS/CoAP,
bypassing the Samsung SmartThings cloud.
"""

from datetime import timedelta
from typing import TYPE_CHECKING

from homeassistant.const import Platform, UnitOfEnergy
from homeassistant.core import callback
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import entity_registry as er

from .api import SamsungACClient, SamsungACConnectionError
from .cert import CERT_PEM, KEY_PEM
from .const import (
    CONF_HOST,
    CONF_POLL_INTERVAL,
    CONF_PORT,
    CONF_TRANSPORT,
    LOGGER,
    TransportMode,
)
from .coordinator import DEFAULT_POLL_INTERVAL, SamsungACCoordinator
from .data import SamsungACConfigEntry, SamsungACData

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_registry import RegistryEntry

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CLIMATE,
    Platform.SENSOR,
    Platform.SWITCH,
]


async def async_setup_entry(hass: HomeAssistant, entry: SamsungACConfigEntry) -> bool:
    """
    Set up Samsung AC Local from a config entry.

    Establishes the DTLS connection using the bundled certificate,
    fetches device info, and starts the polling coordinator.
    """
    host = entry.data[CONF_HOST]
    transport = TransportMode(entry.data.get(CONF_TRANSPORT, TransportMode.AUTO))
    port = entry.data.get(CONF_PORT)
    client = SamsungACClient(host, CERT_PEM, KEY_PEM, transport, port)
    try:
        await hass.async_add_executor_job(client.connect)
    except SamsungACConnectionError as err:
        await hass.async_add_executor_job(client.disconnect)
        msg = f"Failed to connect to Samsung AC at {host}"
        raise ConfigEntryNotReady(msg) from err

    device_info = await hass.async_add_executor_job(client.get_device_info)

    # Persist a transport/port resolved by auto-detection or rediscovery so the
    # next startup reuses it instead of re-detecting. Done before the update
    # listener is attached, so it does not trigger a reload.
    _persist_resolved(hass, entry, client)

    poll_interval = entry.options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL)
    coordinator = SamsungACCoordinator(hass, entry, client, poll_interval)
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = SamsungACData(
        client=client,
        coordinator=coordinator,
        device_info=device_info,
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    return True


async def async_unload_entry(hass: HomeAssistant, entry: SamsungACConfigEntry) -> bool:
    """Unload a config entry and disconnect from the AC."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await hass.async_add_executor_job(entry.runtime_data.client.disconnect)

    return unloaded


def _persist_resolved(
    hass: HomeAssistant, entry: SamsungACConfigEntry, client: SamsungACClient
) -> None:
    """Write the resolved transport/port back to the entry if they changed."""
    port = client.port
    transport = client.resolved_transport.value
    if port == entry.data.get(CONF_PORT) and transport == entry.data.get(
        CONF_TRANSPORT
    ):
        return
    hass.config_entries.async_update_entry(
        entry,
        data={**entry.data, CONF_PORT: port, CONF_TRANSPORT: transport},
    )


async def _async_options_updated(
    hass: HomeAssistant, entry: SamsungACConfigEntry
) -> None:
    """Reload on a user options change; ignore internal data updates.

    The coordinator persists a rediscovered port into entry.data, which also
    fires this listener. Only a changed poll interval needs a reload.
    """
    coordinator = entry.runtime_data.coordinator
    new_interval = timedelta(
        seconds=entry.options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL)
    )
    if coordinator.update_interval != new_interval:
        await hass.config_entries.async_reload(entry.entry_id)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """
    Migrate config entry to a new version.

    v1 -> v2: Removed cert_path and key_path (now using bundled certificate).
    v2 -> v3: Renamed the energy sensor from Wh to kWh. The entity's unique_id
        carries the key, so its registry entry and long-term statistics are
        migrated here to keep history and Energy-dashboard wiring continuous.
    """
    if entry.version == 1:
        LOGGER.debug("Migrating config entry from version 1 to 2")
        new_data = {CONF_HOST: entry.data[CONF_HOST]}
        hass.config_entries.async_update_entry(entry, data=new_data, version=2)

    if entry.version == 2:  # noqa: PLR2004
        LOGGER.debug("Migrating config entry from version 2 to 3")
        await _async_migrate_energy_to_kwh(hass, entry)
        hass.config_entries.async_update_entry(entry, version=3)

    return True


async def _async_migrate_energy_to_kwh(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """
    Carry the energy sensor's history across the Wh -> kWh rename.

    Point the old ``..._energy_wh`` registry entry at the new ``..._energy_kwh``
    unique_id (keeping its entity_id, so recorder history stays attached), then
    convert its long-term statistics from Wh to kWh. The conversion rescales the
    stored values by 1/1000 and updates the stored unit, so the recorder does not
    reject the unit change and the graph stays continuous.
    """
    suffix = "_energy_wh"
    migrated: list[str] = []

    @callback
    def _rename(reg_entry: RegistryEntry) -> dict[str, str] | None:
        if not reg_entry.unique_id.endswith(suffix):
            return None
        migrated.append(reg_entry.entity_id)
        new_unique_id = f"{reg_entry.unique_id[: -len(suffix)]}_energy_kwh"
        return {"new_unique_id": new_unique_id}

    await er.async_migrate_entries(hass, entry.entry_id, _rename)

    if not migrated:
        return
    if "recorder" not in hass.config.components:
        LOGGER.debug("Recorder not loaded; skipping energy statistics migration")
        return

    # Imported here so the integration does not pull the recorder on every setup.
    from homeassistant.components.recorder.statistics import (  # noqa: PLC0415
        async_change_statistics_unit,
    )

    for entity_id in migrated:
        try:
            await async_change_statistics_unit(
                hass,
                entity_id,
                new_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
                old_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
            )
        except HomeAssistantError as err:
            LOGGER.debug("No energy statistics to migrate for %s: %s", entity_id, err)
