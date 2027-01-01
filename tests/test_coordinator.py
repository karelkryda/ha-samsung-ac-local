"""Tests for the push-driven Samsung AC Local coordinator."""

from dataclasses import replace
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.samsung_ac_local.api import ACStatus
from custom_components.samsung_ac_local.const import FanMode, Power
from custom_components.samsung_ac_local.coordinator import (
    OPTIMISTIC_HOLD_S,
    SamsungACCoordinator,
)


@pytest.fixture
def coordinator(hass: HomeAssistant, mock_client: MagicMock) -> SamsungACCoordinator:
    """Return a push-driven coordinator with mocked client."""
    return SamsungACCoordinator(hass, mock_client)


def test_push_mode_has_no_polling_timer(coordinator: SamsungACCoordinator) -> None:
    """Push coordinator never schedules its own polling."""
    assert coordinator.update_interval is None


def test_push_status_updates_data_and_notifies(
    coordinator: SamsungACCoordinator, mock_status: ACStatus
) -> None:
    """Status push sets data, last_update_success and notifies listeners."""
    listener = MagicMock()
    coordinator.async_add_listener(listener)

    coordinator.push_status_from_service(mock_status)

    assert coordinator.data is mock_status
    assert coordinator.last_update_success is True
    listener.assert_called_once()


def test_push_unavailable_then_recover_notifies_listeners(
    coordinator: SamsungACCoordinator, mock_status: ACStatus
) -> None:
    """Unavailable push marks failed; subsequent status push restores success."""
    coordinator.push_status_from_service(mock_status)
    listener = MagicMock()
    coordinator.async_add_listener(listener)

    coordinator.push_unavailable_from_service("session in backoff quiet")
    assert coordinator.last_update_success is False
    listener.assert_called_once()

    coordinator.push_status_from_service(mock_status)
    assert coordinator.last_update_success is True
    assert listener.call_count == 2


async def test_optimistic_update_preserves_unrelated_fields(
    coordinator: SamsungACCoordinator, mock_status: ACStatus
) -> None:
    """async_update_optimistic replaces given fields only."""
    coordinator.push_status_from_service(mock_status)
    coordinator.async_update_optimistic(target_temperature=25.0, power=Power.OFF)

    assert coordinator.data.target_temperature == 25.0
    assert coordinator.data.power is Power.OFF
    assert coordinator.data.current_temperature == mock_status.current_temperature
    assert coordinator.data.fan_mode is FanMode.AUTO


async def test_optimistic_hold_survives_early_poll_then_expires(
    coordinator: SamsungACCoordinator, mock_status: ACStatus
) -> None:
    """Poll within hold window keeps optimistic fields; later poll replaces them."""
    t0 = 1000.0
    with patch(
        "custom_components.samsung_ac_local.coordinator.monotonic", return_value=t0
    ):
        coordinator.push_status_from_service(mock_status)
        coordinator.async_update_optimistic(target_temperature=26.0)

    stale = replace(mock_status, target_temperature=22.0)
    with patch(
        "custom_components.samsung_ac_local.coordinator.monotonic",
        return_value=t0 + OPTIMISTIC_HOLD_S - 0.5,
    ):
        coordinator.push_status_from_service(stale)
        assert coordinator.data.target_temperature == 26.0

    with patch(
        "custom_components.samsung_ac_local.coordinator.monotonic",
        return_value=t0 + OPTIMISTIC_HOLD_S + 0.5,
    ):
        coordinator.push_status_from_service(stale)
        assert coordinator.data.target_temperature == 22.0


async def test_manual_refresh_returns_cached_or_raises(
    coordinator: SamsungACCoordinator, mock_status: ACStatus
) -> None:
    """Manual refresh returns cached snapshot and raises UpdateFailed if none."""
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()

    coordinator.push_status_from_service(mock_status)
    assert await coordinator._async_update_data() is mock_status


def test_coordinator_name(
    coordinator: SamsungACCoordinator, mock_client: MagicMock
) -> None:
    """Coordinator name includes client host."""
    assert mock_client.host in coordinator.name
