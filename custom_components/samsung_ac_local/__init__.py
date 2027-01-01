"""
Samsung AC Local integration.

Controls Samsung OCF air conditioners locally via DTLS/CoAP using a single
long-lived session service (``AcSessionService``) with one worker thread,
explicit backoff quiet periods and TTL-guarded command queue.
"""

import asyncio
import contextlib
from time import monotonic
from typing import TYPE_CHECKING, Any

from homeassistant.const import Platform

from .api import ACStatus, DeviceInfo, SamsungACClient
from .cert import CERT_PEM, KEY_PEM
from .config_flow import CONF_HOST, CONF_POLL_INTERVAL
from .const import DOMAIN, LOGGER
from .coordinator import DEFAULT_POLL_INTERVAL, SamsungACCoordinator
from .data import SamsungACData
from .service import AcSessionService, ServiceConfig

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

    from .data import SamsungACConfigEntry

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CLIMATE,
    Platform.SENSOR,
    Platform.SWITCH,
]

_PERSIST_KEY = "service_persist"
_DEVICE_CACHE_KEY = "device_info_cache"
_ENTITY_DEVICE_ID_KEY = "entity_device_id"


def build_service_config(entry: ConfigEntry) -> ServiceConfig:
    """Build timing config from options with service defaults."""
    poll_interval = float(entry.options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL))
    port = int(entry.options.get("port", entry.data.get("port", 49155)))
    return ServiceConfig(port=port, poll_interval=poll_interval)


def _persist_bucket(hass: Any, entry_id: str) -> dict[str, Any]:
    """Return per-entry dict surviving reloads within one HA process."""
    root = hass.data.setdefault(DOMAIN, {})
    bucket = root.setdefault(_PERSIST_KEY, {})
    return bucket.setdefault(entry_id, {})


def _save_service_persist(persist: dict[str, Any], service: AcSessionService) -> None:
    """Save fail streak and quiet timestamps for reloads."""
    persist["fail_streak"] = service.fail_streak
    persist["last_close_mono"] = service.last_socket_close_mono or monotonic()
    persist["quiet_until_mono"] = service.quiet_until_mono


def _initial_quiet_seconds(persist: dict[str, Any], config: ServiceConfig) -> float:
    """Compute remaining quiet seconds from saved timestamps."""
    now = monotonic()
    if "last_close_mono" in persist:
        since_close = max(0.0, now - float(persist["last_close_mono"]))
        quiet_from_close = max(0.0, config.startup_quiet - since_close)
    else:
        quiet_from_close = config.startup_quiet
    quiet_from_backoff = max(0.0, float(persist.get("quiet_until_mono", 0.0)) - now)
    return max(quiet_from_close, quiet_from_backoff)


def _cached_device_info(entry: ConfigEntry) -> DeviceInfo:
    """Return DeviceInfo seeded from config entry cache for stable unique_ids."""
    cached = entry.data.get(_DEVICE_CACHE_KEY) or {}
    return DeviceInfo(
        mac_wifi=cached.get("mac_wifi"),
        model_id=cached.get("model_id"),
        firmware_version=cached.get("firmware_version"),
    )


async def async_setup_entry(hass: Any, entry: SamsungACConfigEntry) -> bool:
    """
    Start session service in background and register platforms immediately.

    Entities are created right away in ``unavailable`` state so HA bootstrap
    never blocks on a cold AC. ``AcSessionService`` owns reconnects and quiet
    windows in background and pushes status when verified — HA's own
    ``ConfigEntryNotReady`` retry timer is never triggered.
    """
    host = entry.data[CONF_HOST]
    config = build_service_config(entry)
    persist = _persist_bucket(hass, entry.entry_id)
    initial_quiet_s = _initial_quiet_seconds(persist, config)

    client = SamsungACClient(host, CERT_PEM, KEY_PEM, port=config.port)
    coordinator = SamsungACCoordinator(hass, client, config.poll_interval)
    service = AcSessionService(
        client,
        config,
        initial_fail_streak=int(persist.get("fail_streak", 0)),
        initial_quiet_s=initial_quiet_s,
    )
    entity_device_id = str(entry.data.get(_ENTITY_DEVICE_ID_KEY) or host)
    if entry.data.get(_ENTITY_DEVICE_ID_KEY) != entity_device_id:
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, _ENTITY_DEVICE_ID_KEY: entity_device_id},
        )
    data = SamsungACData(
        client=client,
        coordinator=coordinator,
        device_info=_cached_device_info(entry),
        service=service,
        device_id=entity_device_id,
    )
    loop = asyncio.get_running_loop()

    def _push_status_on_loop(st: ACStatus) -> None:
        dev = service.device_info
        if dev is not None:
            data.device_info = dev
            new_cache = {
                "mac_wifi": dev.mac_wifi,
                "model_id": dev.model_id,
                "firmware_version": dev.firmware_version,
            }
            if new_cache != entry.data.get(_DEVICE_CACHE_KEY):
                hass.config_entries.async_update_entry(
                    entry,
                    data={**entry.data, _DEVICE_CACHE_KEY: new_cache},
                )
        coordinator.push_status_from_service(st)

    def _on_status(st: ACStatus) -> None:
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(_push_status_on_loop, st)

    def _on_unavailable(reason: str) -> None:
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(coordinator.push_unavailable_from_service, reason)

    service.set_callbacks(on_status=_on_status, on_unavailable=_on_unavailable)
    service.start()
    coordinator.push_unavailable_from_service("DTLS session establishing")

    entry.runtime_data = data
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    LOGGER.info(
        "[AC-Service] setup complete for %s (background session started, "
        "initial_quiet=%.1fs)",
        host,
        initial_quiet_s,
    )
    return True


async def async_unload_entry(hass: Any, entry: SamsungACConfigEntry) -> bool:
    """Stop session service cleanly and unload platforms."""
    data: SamsungACData = entry.runtime_data
    service = data.service

    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    await hass.async_add_executor_job(service.stop, 3.0)
    persist = _persist_bucket(hass, entry.entry_id)
    _save_service_persist(persist, service)
    return unloaded


async def _async_options_updated(_hass: Any, entry: SamsungACConfigEntry) -> None:
    """Apply poll_interval live without dropping DTLS session."""
    data: SamsungACData | None = getattr(entry, "runtime_data", None)
    if data is None:
        return
    new_interval = float(entry.options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL))
    data.service.set_poll_interval(new_interval)


async def async_migrate_entry(hass: Any, entry: ConfigEntry) -> bool:
    """Migrate config entry v1 -> v2 (bundled cert)."""
    if entry.version == 1:
        LOGGER.debug("Migrating config entry from version 1 to 2")
        new_data = {CONF_HOST: entry.data[CONF_HOST]}
        hass.config_entries.async_update_entry(entry, data=new_data, version=2)
    return True
