"""
Tests for Samsung AC Local entity
platforms (climate, sensor, switch, binary_sensor).
"""

import asyncio
from dataclasses import replace
from unittest.mock import MagicMock, call, patch

import pytest
from homeassistant.components.button.const import DOMAIN as BUTTON_DOMAIN
from homeassistant.components.button.const import SERVICE_PRESS
from homeassistant.components.climate import ClimateEntity
from homeassistant.components.climate.const import (
    ATTR_FAN_MODE,
    ATTR_HVAC_MODE,
    ATTR_PRESET_MODE,
    ATTR_SWING_MODE,
    HVACMode,
)
from homeassistant.components.climate.const import (
    DOMAIN as CLIMATE_DOMAIN,
)
from homeassistant.components.switch.const import DOMAIN as SWITCH_DOMAIN
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_TEMPERATURE,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_OFF,
    STATE_ON,
    STATE_UNKNOWN,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.deprecation import (
    DeprecatedEntityAttr,
    DeprecatedEntityProperty,
)
from pytest_homeassistant.common import MockConfigEntry

from custom_components.samsung_ac_local.api import ACStatus
from custom_components.samsung_ac_local.climate import SamsungACClimateEntity
from custom_components.samsung_ac_local.const import (
    DOMAIN,
    AirPurifyMode,
    AutoCleanAction,
    AutoCleanSetting,
    BeepVolume,
    ConvenientMode,
    FanMode,
    FreezeWashAction,
    HvacMode,
    LightMode,
    Power,
    SwingMode,
    TemperatureUnit,
)
from custom_components.samsung_ac_local.service import ServiceConfig

DEVICE_ID = "AA:BB:CC:DD:EE:FF"


@pytest.fixture
async def setup_integration(
    hass: HomeAssistant,
    mock_client: MagicMock,
) -> MockConfigEntry:
    """Set up the Samsung AC Local integration with a mocked client."""
    return await _async_setup_integration(hass, mock_client)


async def _async_setup_integration(
    hass: HomeAssistant,
    mock_client: MagicMock,
) -> MockConfigEntry:
    """Add and set up a config entry that uses the mocked client."""
    with (
        patch(
            "custom_components.samsung_ac_local.SamsungACClient",
        ) as mock_cls,
        patch(
            "custom_components.samsung_ac_local.build_service_config",
            return_value=ServiceConfig(
                port=49155,
                poll_interval=30.0,
                startup_quiet=0.0,
                inter_request_delay=0.0,
                post_command_poll_delay=0.05,
            ),
        ),
    ):
        mock_cls.return_value = mock_client
        entry = MockConfigEntry(
            domain=DOMAIN,
            data={"host": "192.168.1.100", "entity_device_id": DEVICE_ID},
            version=2,
        )
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        for _ in range(150):
            if (
                entry.runtime_data.coordinator.last_update_success
                and entry.runtime_data.coordinator.data is not None
            ):
                break
            await asyncio.sleep(0.01)
        await hass.async_block_till_done()
    return entry


def _get_entity_id(hass: HomeAssistant, platform: str, unique_id: str) -> str:
    """Look up entity_id from the entity registry by platform and unique_id."""
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(platform, DOMAIN, unique_id)
    if entity_id is None:
        msg = f"Entity with unique_id '{unique_id}' not found in platform '{platform}'"
        raise ValueError(msg)
    return entity_id


class TestClimateState:
    """Tests for the climate entity state representation."""

    async def test_hvac_mode_cool(
        self,
        hass: HomeAssistant,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Climate entity reports 'cool' HVAC mode."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "climate", f"{DEVICE_ID}_climate")
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == HVACMode.COOL

    async def test_power_on_unknown_mode_adds_entity(
        self,
        hass: HomeAssistant,
        mock_client: MagicMock,
        mock_status: ACStatus,
    ) -> None:
        """A running unit with an unknown HVAC mode is added in an unknown state."""
        mock_client.get_status.return_value = replace(mock_status, hvac_mode=None)
        await _async_setup_integration(hass, mock_client)
        entity_id = _get_entity_id(hass, "climate", f"{DEVICE_ID}_climate")
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == STATE_UNKNOWN

    async def test_missing_fan_swing_and_preset_adds_entity(
        self,
        hass: HomeAssistant,
        mock_client: MagicMock,
        mock_status: ACStatus,
    ) -> None:
        """A unit without fan, swing and preset modes is added with them unset."""
        mock_client.get_status.return_value = replace(
            mock_status, fan_mode=None, swing_mode=None, convenient_mode=None
        )
        await _async_setup_integration(hass, mock_client)
        entity_id = _get_entity_id(hass, "climate", f"{DEVICE_ID}_climate")
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == HVACMode.COOL
        assert state.attributes["fan_mode"] is None
        assert state.attributes["swing_mode"] is None
        assert state.attributes["preset_mode"] is None

    async def test_power_on_unknown_mode_clears_off(
        self,
        hass: HomeAssistant,
        mock_client: MagicMock,
        mock_status: ACStatus,
        setup_integration: MockConfigEntry,
    ) -> None:
        """A unit turned on with an unreadable mode is unknown, not still off."""
        coordinator = setup_integration.runtime_data.coordinator
        mock_client.get_status.return_value = replace(mock_status, power=Power.OFF)
        coordinator.push_status_from_service(
            replace(mock_client.get_status.return_value)
        )
        await hass.async_block_till_done()
        entity_id = _get_entity_id(hass, "climate", f"{DEVICE_ID}_climate")
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == HVACMode.OFF

        mock_client.get_status.return_value = replace(mock_status, hvac_mode=None)
        coordinator.push_status_from_service(
            replace(mock_client.get_status.return_value)
        )
        await hass.async_block_till_done()
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == STATE_UNKNOWN

    async def test_target_temperature(
        self,
        hass: HomeAssistant,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Climate entity reports correct target temperature."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "climate", f"{DEVICE_ID}_climate")
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.attributes["temperature"] == 22.0

    async def test_current_temperature(
        self,
        hass: HomeAssistant,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Climate entity reports correct current temperature."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "climate", f"{DEVICE_ID}_climate")
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.attributes["current_temperature"] == 24.0

    def test_no_deprecated_class_members(self) -> None:
        """Climate entity class provides no deprecated ClimateEntity members."""
        deprecated = {
            name
            for name, member in vars(ClimateEntity).items()
            if isinstance(member, DeprecatedEntityAttr | DeprecatedEntityProperty)
        }
        assert deprecated
        assert deprecated.isdisjoint(vars(SamsungACClimateEntity))

    async def test_no_deprecated_attribute_writes(
        self,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Coordinator updates write no deprecated climate attributes."""
        # Every write to a deprecated _attr_ alias goes through its __set__,
        # before HA deduplicates the warning per process.
        with patch.object(
            DeprecatedEntityAttr,
            "__set__",
            autospec=True,
            side_effect=DeprecatedEntityAttr.__set__,
        ) as deprecated_set:
            setup_integration.runtime_data.coordinator.async_update_optimistic(
                target_temperature=25.0
            )

        deprecated_set.assert_not_called()

    async def test_fan_mode(
        self,
        hass: HomeAssistant,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Climate entity reports correct fan mode."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "climate", f"{DEVICE_ID}_climate")
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.attributes["fan_mode"] == "auto"

    async def test_swing_mode(
        self,
        hass: HomeAssistant,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Climate entity reports correct swing mode."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "climate", f"{DEVICE_ID}_climate")
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.attributes["swing_mode"] == "off"

    async def test_preset_mode(
        self,
        hass: HomeAssistant,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Climate entity reports 'none' preset when no convenient mode active."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "climate", f"{DEVICE_ID}_climate")
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.attributes["preset_mode"] == "none"

    async def test_humidity(
        self,
        hass: HomeAssistant,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Climate entity reports current humidity."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "climate", f"{DEVICE_ID}_climate")
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.attributes["current_humidity"] == 45

    async def test_min_max_temp(
        self,
        hass: HomeAssistant,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Climate entity reports min/max temperature bounds."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "climate", f"{DEVICE_ID}_climate")
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.attributes["min_temp"] == 16.0
        assert state.attributes["max_temp"] == 30.0

    async def test_temperature_unit_fahrenheit(
        self,
        hass: HomeAssistant,
        mock_status: ACStatus,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Fahrenheit values from the AC are converted once to the configured unit."""
        setup_integration.runtime_data.coordinator.async_set_updated_data(
            replace(
                mock_status,
                temperature_unit=TemperatureUnit.FAHRENHEIT,
                current_temperature=59.0,
                target_temperature=65.0,
                temperature_min=47.0,
                temperature_max=86.0,
                temperature_step=1.0,
            )
        )
        await hass.async_block_till_done()

        assert hass.config.units.temperature_unit == UnitOfTemperature.CELSIUS
        entity_id = _get_entity_id(hass, "climate", f"{DEVICE_ID}_climate")
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.attributes["current_temperature"] == 15.0
        assert state.attributes[ATTR_TEMPERATURE] == 18.3
        assert state.attributes["min_temp"] == 8.3
        assert state.attributes["max_temp"] == 30.0
        assert state.attributes["target_temp_step"] == 1.0


class TestClimateCommands:
    """Tests for climate entity service calls."""

    async def test_turn_off(
        self,
        hass: HomeAssistant,
        mock_client: MagicMock,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Turning off calls set_power with Power.OFF."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "climate", f"{DEVICE_ID}_climate")
        await hass.services.async_call(
            CLIMATE_DOMAIN,
            SERVICE_TURN_OFF,
            {ATTR_ENTITY_ID: entity_id},
            blocking=True,
        )
        mock_client.set_power.assert_called_with(Power.OFF)

    async def test_turn_on(
        self,
        hass: HomeAssistant,
        mock_client: MagicMock,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Turning on calls set_power with Power.ON."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "climate", f"{DEVICE_ID}_climate")
        await hass.services.async_call(
            CLIMATE_DOMAIN,
            SERVICE_TURN_ON,
            {ATTR_ENTITY_ID: entity_id},
            blocking=True,
        )
        mock_client.set_power.assert_called_with(Power.ON)

    async def test_set_temperature(
        self,
        hass: HomeAssistant,
        mock_client: MagicMock,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Setting temperature calls set_target_temperature."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "climate", f"{DEVICE_ID}_climate")
        await hass.services.async_call(
            CLIMATE_DOMAIN,
            "set_temperature",
            {ATTR_ENTITY_ID: entity_id, ATTR_TEMPERATURE: 25.0},
            blocking=True,
        )
        mock_client.set_target_temperature.assert_called_once_with(25.0)

    async def test_set_temperature_with_hvac_mode_turns_unit_on(
        self,
        hass: HomeAssistant,
        mock_client: MagicMock,
        mock_status: ACStatus,
        setup_integration: MockConfigEntry,
    ) -> None:
        """set_temperature with hvac_mode powers on, sets the mode, then the temp."""
        mock_client.get_status.return_value = replace(mock_status, power=Power.OFF)
        setup_integration.runtime_data.coordinator.push_status_from_service(
            replace(mock_client.get_status.return_value)
        )
        await hass.async_block_till_done()
        entity_id = _get_entity_id(hass, "climate", f"{DEVICE_ID}_climate")
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == HVACMode.OFF

        await hass.services.async_call(
            CLIMATE_DOMAIN,
            "set_temperature",
            {
                ATTR_ENTITY_ID: entity_id,
                ATTR_HVAC_MODE: HVACMode.HEAT,
                ATTR_TEMPERATURE: 25.0,
            },
            blocking=True,
        )
        command_calls = [
            c
            for c in mock_client.mock_calls
            if c[0] in {"set_power", "set_hvac_mode", "set_target_temperature"}
        ]
        assert command_calls == [
            call.set_power(Power.ON),
            call.set_hvac_mode(HvacMode.HEAT),
            call.set_target_temperature(25.0),
        ]
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == HVACMode.HEAT
        assert state.attributes[ATTR_TEMPERATURE] == 25.0

    async def test_set_temperature_with_hvac_mode_off(
        self,
        hass: HomeAssistant,
        mock_client: MagicMock,
        setup_integration: MockConfigEntry,
    ) -> None:
        """set_temperature with hvac_mode off powers off and stores the temp."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "climate", f"{DEVICE_ID}_climate")
        await hass.services.async_call(
            CLIMATE_DOMAIN,
            "set_temperature",
            {
                ATTR_ENTITY_ID: entity_id,
                ATTR_HVAC_MODE: HVACMode.OFF,
                ATTR_TEMPERATURE: 25.0,
            },
            blocking=True,
        )
        mock_client.set_power.assert_called_once_with(Power.OFF)
        mock_client.set_hvac_mode.assert_not_called()
        mock_client.set_target_temperature.assert_called_once_with(25.0)

    @pytest.mark.parametrize(
        ("hvac_mode", "supported_modes"),
        [
            # A mode Samsung units never offer
            (
                HVACMode.HEAT_COOL,
                [HvacMode.AUTO, HvacMode.COOL, HvacMode.HEAT],
            ),
            # A mode this unit does not report as supported
            (HVACMode.HEAT, [HvacMode.AUTO, HvacMode.COOL, HvacMode.DRY]),
        ],
    )
    @pytest.mark.usefixtures("setup_integration")
    async def test_set_temperature_with_unsupported_hvac_mode_sends_nothing(
        self,
        hass: HomeAssistant,
        mock_client: MagicMock,
        hvac_mode: HVACMode,
        supported_modes: list[HvacMode],
    ) -> None:
        """An unsupported hvac_mode is rejected before any command is sent."""
        mock_client.get_status.return_value = replace(
            mock_client.get_status.return_value,
            power=Power.OFF,
            supported_modes=supported_modes,
        )
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        entry.runtime_data.coordinator.push_status_from_service(
            replace(mock_client.get_status.return_value)
        )
        await hass.async_block_till_done()
        entity_id = _get_entity_id(hass, "climate", f"{DEVICE_ID}_climate")

        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                CLIMATE_DOMAIN,
                "set_temperature",
                {
                    ATTR_ENTITY_ID: entity_id,
                    ATTR_HVAC_MODE: hvac_mode,
                    ATTR_TEMPERATURE: 25.0,
                },
                blocking=True,
            )

        mock_client.set_power.assert_not_called()
        mock_client.set_hvac_mode.assert_not_called()
        mock_client.set_target_temperature.assert_not_called()
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == HVACMode.OFF

    async def test_set_fan_mode(
        self,
        hass: HomeAssistant,
        mock_client: MagicMock,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Setting fan mode calls set_fan_mode."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "climate", f"{DEVICE_ID}_climate")
        await hass.services.async_call(
            CLIMATE_DOMAIN,
            "set_fan_mode",
            {ATTR_ENTITY_ID: entity_id, ATTR_FAN_MODE: "high"},
            blocking=True,
        )
        mock_client.set_fan_mode.assert_called_once_with(FanMode.HIGH)

    async def test_set_swing_mode(
        self,
        hass: HomeAssistant,
        mock_client: MagicMock,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Setting swing mode calls set_swing_mode."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "climate", f"{DEVICE_ID}_climate")
        await hass.services.async_call(
            CLIMATE_DOMAIN,
            "set_swing_mode",
            {ATTR_ENTITY_ID: entity_id, ATTR_SWING_MODE: "vertical"},
            blocking=True,
        )
        mock_client.set_swing_mode.assert_called_once_with(SwingMode.VERTICAL)

    async def test_set_preset_mode(
        self,
        hass: HomeAssistant,
        mock_client: MagicMock,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Setting preset mode calls set_convenient_mode."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "climate", f"{DEVICE_ID}_climate")
        await hass.services.async_call(
            CLIMATE_DOMAIN,
            "set_preset_mode",
            {ATTR_ENTITY_ID: entity_id, ATTR_PRESET_MODE: "sleep"},
            blocking=True,
        )
        mock_client.set_convenient_mode.assert_called_once_with(ConvenientMode.SLEEP)

    async def test_set_hvac_mode_off(
        self,
        hass: HomeAssistant,
        mock_client: MagicMock,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Setting HVAC mode to OFF calls set_power with Power.OFF."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "climate", f"{DEVICE_ID}_climate")
        await hass.services.async_call(
            CLIMATE_DOMAIN,
            "set_hvac_mode",
            {ATTR_ENTITY_ID: entity_id, ATTR_HVAC_MODE: HVACMode.OFF},
            blocking=True,
        )
        mock_client.set_power.assert_called_with(Power.OFF)

    async def test_set_hvac_mode_heat(
        self,
        hass: HomeAssistant,
        mock_client: MagicMock,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Setting HVAC mode to heat calls set_hvac_mode."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "climate", f"{DEVICE_ID}_climate")
        await hass.services.async_call(
            CLIMATE_DOMAIN,
            "set_hvac_mode",
            {ATTR_ENTITY_ID: entity_id, ATTR_HVAC_MODE: HVACMode.HEAT},
            blocking=True,
        )
        mock_client.set_hvac_mode.assert_called_once_with(HvacMode.HEAT)


class TestSensorsState:
    """Tests for sensor entity state values."""

    async def test_outdoor_temperature(
        self,
        hass: HomeAssistant,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Outdoor temperature sensor reports correct value."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "sensor", f"{DEVICE_ID}_outdoor_temperature")
        state = hass.states.get(entity_id)
        assert state is not None
        assert float(state.state) == 35.0

    async def test_energy(
        self,
        hass: HomeAssistant,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Energy sensor reports cumulative consumption in Wh."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "sensor", f"{DEVICE_ID}_energy_wh")
        state = hass.states.get(entity_id)
        assert state is not None
        assert int(state.state) == 15000

    async def test_filter_usage(
        self,
        hass: HomeAssistant,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Filter usage sensor reports hours of operation."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "sensor", f"{DEVICE_ID}_filter_usage_hours")
        state = hass.states.get(entity_id)
        assert state is not None
        assert int(state.state) == 120

    async def test_rssi(
        self,
        hass: HomeAssistant,
        setup_integration: MockConfigEntry,
    ) -> None:
        """RSSI sensor reports WiFi signal strength."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "sensor", f"{DEVICE_ID}_rssi")
        state = hass.states.get(entity_id)
        assert state is not None
        assert int(state.state) == -55

    async def test_duration_on(
        self,
        hass: HomeAssistant,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Duration on sensor reports minutes."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "sensor", f"{DEVICE_ID}_duration_on_minutes")
        state = hass.states.get(entity_id)
        assert state is not None
        assert int(state.state) == 90

    async def test_operation_count(
        self,
        hass: HomeAssistant,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Operation count sensor reports total operations."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "sensor", f"{DEVICE_ID}_operation_count")
        state = hass.states.get(entity_id)
        assert state is not None
        assert int(state.state) == 450

    async def test_ai_temperature(
        self,
        hass: HomeAssistant,
        setup_integration: MockConfigEntry,
    ) -> None:
        """AI temperature sensor reports the computed value."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "sensor", f"{DEVICE_ID}_ai_temperature")
        state = hass.states.get(entity_id)
        assert state is not None
        assert float(state.state) == 23.5

    async def test_freeze_wash_progress(
        self,
        hass: HomeAssistant,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Freeze wash progress sensor reports percentage."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "sensor", f"{DEVICE_ID}_freeze_wash_progress")
        state = hass.states.get(entity_id)
        assert state is not None
        assert int(state.state) == 0


class TestSwitchesState:
    """Tests for switch entity state values."""

    async def test_light_switch_on(
        self,
        hass: HomeAssistant,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Light switch reports ON when display light is on."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "switch", f"{DEVICE_ID}_light")
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == STATE_ON

    async def test_beep_switch_on(
        self,
        hass: HomeAssistant,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Beep switch reports ON when volume is not muted."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "switch", f"{DEVICE_ID}_beep")
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == STATE_ON

    async def test_auto_clean_switch_on(
        self,
        hass: HomeAssistant,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Auto-clean switch reports ON when setting is enabled."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "switch", f"{DEVICE_ID}_auto_clean")
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == STATE_ON

    async def test_air_purify_switch_unknown(
        self,
        hass: HomeAssistant,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Air purify switch reports unknown when value is None."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "switch", f"{DEVICE_ID}_air_purify")
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == "unknown"


class TestSwitchCommands:
    """Tests for switch entity service calls."""

    async def test_light_turn_on(
        self,
        hass: HomeAssistant,
        mock_client: MagicMock,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Turning on light switch calls set_light with LightMode.ON."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "switch", f"{DEVICE_ID}_light")
        await hass.services.async_call(
            SWITCH_DOMAIN,
            SERVICE_TURN_ON,
            {ATTR_ENTITY_ID: entity_id},
            blocking=True,
        )
        mock_client.set_light.assert_called_with(LightMode.ON)

    async def test_light_turn_off(
        self,
        hass: HomeAssistant,
        mock_client: MagicMock,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Turning off light switch calls set_light with LightMode.OFF."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "switch", f"{DEVICE_ID}_light")
        await hass.services.async_call(
            SWITCH_DOMAIN,
            SERVICE_TURN_OFF,
            {ATTR_ENTITY_ID: entity_id},
            blocking=True,
        )
        mock_client.set_light.assert_called_with(LightMode.OFF)

    async def test_beep_turn_off(
        self,
        hass: HomeAssistant,
        mock_client: MagicMock,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Turning off beep calls set_beep with BeepVolume.OFF."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "switch", f"{DEVICE_ID}_beep")
        await hass.services.async_call(
            SWITCH_DOMAIN,
            SERVICE_TURN_OFF,
            {ATTR_ENTITY_ID: entity_id},
            blocking=True,
        )
        mock_client.set_beep.assert_called_with(BeepVolume.OFF)

    async def test_auto_clean_turn_off(
        self,
        hass: HomeAssistant,
        mock_client: MagicMock,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Turning off auto-clean calls set_auto_clean with AutoCleanSetting.OFF."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "switch", f"{DEVICE_ID}_auto_clean")
        await hass.services.async_call(
            SWITCH_DOMAIN,
            SERVICE_TURN_OFF,
            {ATTR_ENTITY_ID: entity_id},
            blocking=True,
        )
        mock_client.set_auto_clean.assert_called_with(AutoCleanSetting.OFF)

    async def test_air_purify_turn_on(
        self,
        hass: HomeAssistant,
        mock_client: MagicMock,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Turning on air purify calls set_air_purify with AirPurifyMode.ON."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "switch", f"{DEVICE_ID}_air_purify")
        await hass.services.async_call(
            SWITCH_DOMAIN,
            SERVICE_TURN_ON,
            {ATTR_ENTITY_ID: entity_id},
            blocking=True,
        )
        mock_client.set_air_purify.assert_called_with(AirPurifyMode.ON)


class TestBinarySensorsState:
    """Tests for binary sensor entity state values."""

    async def test_cloud_connected(
        self,
        hass: HomeAssistant,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Cloud connected binary sensor reports ON."""
        _ = setup_integration
        entity_id = _get_entity_id(
            hass, "binary_sensor", f"{DEVICE_ID}_cloud_connected"
        )
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == STATE_ON

    async def test_auto_clean_active(
        self,
        hass: HomeAssistant,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Auto-clean active binary sensor reports OFF when not running."""
        _ = setup_integration
        entity_id = _get_entity_id(
            hass, "binary_sensor", f"{DEVICE_ID}_auto_clean_active"
        )
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == STATE_OFF

    async def test_freeze_wash_active(
        self,
        hass: HomeAssistant,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Freeze wash active binary sensor reports OFF when not running."""
        _ = setup_integration
        entity_id = _get_entity_id(
            hass, "binary_sensor", f"{DEVICE_ID}_freeze_wash_active"
        )
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == STATE_OFF

    async def test_outdoor_connected(
        self,
        hass: HomeAssistant,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Outdoor connected binary sensor reports ON."""
        _ = setup_integration
        entity_id = _get_entity_id(
            hass, "binary_sensor", f"{DEVICE_ID}_outdoor_connected"
        )
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == STATE_ON

    async def test_ai_sleep_active(
        self,
        hass: HomeAssistant,
        setup_integration: MockConfigEntry,
    ) -> None:
        """AI sleep binary sensor reports OFF when not active."""
        _ = setup_integration
        entity_id = _get_entity_id(
            hass, "binary_sensor", f"{DEVICE_ID}_ai_sleep_active"
        )
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == STATE_OFF

    async def test_mute_once(
        self,
        hass: HomeAssistant,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Mute once binary sensor reports OFF when not set."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "binary_sensor", f"{DEVICE_ID}_mute_once")
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == STATE_OFF


class TestButtonCommands:
    """Tests for button entity press actions."""

    async def test_start_auto_clean(
        self,
        hass: HomeAssistant,
        mock_client: MagicMock,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Pressing start auto clean calls set_auto_clean_action with START."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "button", f"{DEVICE_ID}_start_auto_clean")
        await hass.services.async_call(
            BUTTON_DOMAIN,
            SERVICE_PRESS,
            {ATTR_ENTITY_ID: entity_id},
            blocking=True,
        )
        mock_client.set_auto_clean_action.assert_called_with(AutoCleanAction.START)

    async def test_stop_auto_clean(
        self,
        hass: HomeAssistant,
        mock_client: MagicMock,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Pressing stop auto clean calls set_auto_clean_action with STOP."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "button", f"{DEVICE_ID}_stop_auto_clean")
        await hass.services.async_call(
            BUTTON_DOMAIN,
            SERVICE_PRESS,
            {ATTR_ENTITY_ID: entity_id},
            blocking=True,
        )
        mock_client.set_auto_clean_action.assert_called_with(AutoCleanAction.STOP)

    async def test_start_freeze_wash(
        self,
        hass: HomeAssistant,
        mock_client: MagicMock,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Pressing start freeze wash calls set_freeze_wash_action with START."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "button", f"{DEVICE_ID}_start_freeze_wash")
        await hass.services.async_call(
            BUTTON_DOMAIN,
            SERVICE_PRESS,
            {ATTR_ENTITY_ID: entity_id},
            blocking=True,
        )
        mock_client.set_freeze_wash_action.assert_called_with(FreezeWashAction.START)

    async def test_stop_freeze_wash(
        self,
        hass: HomeAssistant,
        mock_client: MagicMock,
        setup_integration: MockConfigEntry,
    ) -> None:
        """Pressing stop freeze wash calls set_freeze_wash_action with STOP."""
        _ = setup_integration
        entity_id = _get_entity_id(hass, "button", f"{DEVICE_ID}_stop_freeze_wash")
        await hass.services.async_call(
            BUTTON_DOMAIN,
            SERVICE_PRESS,
            {ATTR_ENTITY_ID: entity_id},
            blocking=True,
        )
        mock_client.set_freeze_wash_action.assert_called_with(FreezeWashAction.STOP)
