"""
Comprehensive tests for the Samsung AC Local api.py module.

Tests cover CoAP message building/parsing, module-level helpers,
status polling, post validation, connection management, and token validation.
All tests are pure unit tests - no Home Assistant fixtures required.
"""

from collections.abc import Callable
from unittest.mock import MagicMock, patch

import pytest

from custom_components.samsung_ac_local.api import (
    ACStatus,
    SamsungACClient,
    SamsungACConnectionError,
    SamsungACRequestError,
    _parse_beep,
    _parse_enum,
    _parse_enum_list,
    _parse_mode_options,
    _parse_oscillation,
    _samsung_val,
    _to_float,
    _to_int,
)
from custom_components.samsung_ac_local.const import (
    COAP_GET,
    SAMSUNG_PREFIX,
    AirPurifyMode,
    AutoCleanSetting,
    BeepVolume,
    ConvenientMode,
    FanMode,
    HvacMode,
    LightMode,
    Oscillation,
    Power,
    Resource,
    SwingMode,
    TemperatureUnit,
)

FAKE_CERT = "-----BEGIN CERTIFICATE-----\nfake\n-----END CERTIFICATE-----"
FAKE_KEY = "-----BEGIN EC PRIVATE KEY-----\nfake\n-----END EC PRIVATE KEY-----"


def _canned_get_response(
    responses: dict,
) -> Callable[[Resource], tuple[str | None, dict | None]]:
    """Answer GETs with 2.05 and the canned payload, or a (code, payload) tuple."""

    def get_response(resource: Resource) -> tuple[str | None, dict | None]:
        value = responses.get(resource)
        if isinstance(value, tuple):
            return value

        return ("2.05", value) if value is not None else (None, None)

    return get_response


@pytest.fixture
def client() -> SamsungACClient:
    """Return a SamsungACClient instance without connecting."""
    return SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)


class TestSamsungVal:
    """Tests for _samsung_val bare and prefixed key lookup."""

    def test_bare_key(self) -> None:
        """Returns value when bare key exists."""
        data = {"power": "On"}
        assert _samsung_val(data, "power") == "On"

    def test_prefixed_key(self) -> None:
        """Returns value when Samsung-prefixed key exists."""
        data = {f"{SAMSUNG_PREFIX}power": "Off"}
        assert _samsung_val(data, "power") == "Off"

    def test_bare_key_takes_priority(self) -> None:
        """Bare key is checked before prefixed key."""
        data = {"power": "On", f"{SAMSUNG_PREFIX}power": "Off"}
        assert _samsung_val(data, "power") == "On"

    def test_missing_key_returns_none(self) -> None:
        """Returns None when neither key exists."""
        data = {"other": "value"}
        assert _samsung_val(data, "power") is None

    def test_empty_dict(self) -> None:
        """Returns None for empty dict."""
        assert _samsung_val({}, "anything") is None


class TestToInt:
    """Tests for _to_int numeric conversion."""

    def test_int_value(self) -> None:
        """Passes through int values."""
        assert _to_int(42) == 42

    def test_string_int(self) -> None:
        """Converts string integers."""
        assert _to_int("123") == 123

    def test_float_to_int(self) -> None:
        """Converts float to int (truncates)."""
        assert _to_int(3.7) == 3

    def test_none_returns_none(self) -> None:
        """Returns None for None input."""
        assert _to_int(None) is None

    def test_invalid_string_returns_none(self) -> None:
        """Returns None for non-numeric strings."""
        assert _to_int("abc") is None

    def test_empty_string_returns_none(self) -> None:
        """Returns None for empty string."""
        assert _to_int("") is None


class TestToFloat:
    """Tests for _to_float numeric conversion."""

    def test_float_value(self) -> None:
        """Passes through float values."""
        assert _to_float(3.14) == 3.14

    def test_string_float(self) -> None:
        """Converts string floats."""
        assert _to_float("22.5") == 22.5

    def test_int_to_float(self) -> None:
        """Converts int to float."""
        assert _to_float(10) == 10.0

    def test_none_returns_none(self) -> None:
        """Returns None for None input."""
        assert _to_float(None) is None

    def test_invalid_string_returns_none(self) -> None:
        """Returns None for non-numeric strings."""
        assert _to_float("not_a_number") is None


class TestParseEnum:
    """Tests for _parse_enum safe enum conversion."""

    def test_valid_value(self) -> None:
        """Converts valid enum value."""
        assert _parse_enum(Power, "On") == Power.ON

    def test_invalid_value_returns_none(self) -> None:
        """Returns None for invalid enum value."""
        assert _parse_enum(Power, "Invalid") is None

    def test_none_returns_none(self) -> None:
        """Returns None for None input."""
        assert _parse_enum(Power, None) is None

    def test_different_enum_types(self) -> None:
        """Works with various enum types."""
        assert _parse_enum(HvacMode, "Cool") == HvacMode.COOL
        assert _parse_enum(FanMode, "Auto") == FanMode.AUTO
        assert _parse_enum(SwingMode, "Fix") == SwingMode.FIX


class TestParseEnumList:
    """Tests for _parse_enum_list list conversion."""

    def test_valid_list(self) -> None:
        """Converts a list of valid enum values."""
        result = _parse_enum_list(HvacMode, ["Auto", "Cool", "Heat"])
        assert result == [HvacMode.AUTO, HvacMode.COOL, HvacMode.HEAT]

    def test_skips_invalid(self) -> None:
        """Skips invalid values without failing."""
        result = _parse_enum_list(HvacMode, ["Auto", "Invalid", "Cool"])
        assert result == [HvacMode.AUTO, HvacMode.COOL]

    def test_non_list_returns_empty(self) -> None:
        """Returns empty list for non-list input."""
        assert _parse_enum_list(HvacMode, None) == []
        assert _parse_enum_list(HvacMode, "Auto") == []

    def test_empty_list(self) -> None:
        """Returns empty list for empty input."""
        assert _parse_enum_list(HvacMode, []) == []


class TestParseModeOptions:
    """Tests for _parse_mode_options option string extraction."""

    def test_outdoor_temp_fahrenheit_to_celsius(self) -> None:
        """Converts outdoor temperature from Fahrenheit to Celsius."""
        status = ACStatus()
        _parse_mode_options(status, ["OutdoorTemp_77"])
        # (77 - 32) * 5/9 = 25.0
        assert status.outdoor_temperature == 25.0

    def test_outdoor_connection(self) -> None:
        """Parses outdoor connection status."""
        status = ACStatus()
        _parse_mode_options(status, ["OutdoorConnection_Connected"])
        assert status.outdoor_connected is True

        status2 = ACStatus()
        _parse_mode_options(status2, ["OutdoorConnection_Disconnected"])
        assert status2.outdoor_connected is False

    def test_duration_on(self) -> None:
        """Parses duration on minutes."""
        status = ACStatus()
        _parse_mode_options(status, ["DurationOn_120"])
        assert status.duration_on_minutes == 120

    def test_sleep_timer(self) -> None:
        """Parses sleep timer minutes."""
        status = ACStatus()
        _parse_mode_options(status, ["Sleep_60"])
        assert status.sleep_timer_minutes == 60

    def test_ai_temp_divided_by_ten(self) -> None:
        """AI temperature value is divided by 10."""
        status = ACStatus()
        _parse_mode_options(status, ["AiTemp_235"])
        assert status.ai_temperature == 23.5

    def test_multiple_options_parsed(self) -> None:
        """Multiple options are all parsed from the same list."""
        status = ACStatus()
        _parse_mode_options(
            status,
            ["OutdoorTemp_95", "DurationOn_45", "Sleep_0", "AiTemp_220"],
        )
        assert status.outdoor_temperature == pytest.approx(35.0)
        assert status.duration_on_minutes == 45
        assert status.sleep_timer_minutes == 0
        assert status.ai_temperature == 22.0

    def test_non_string_items_skipped(self) -> None:
        """Non-string items in options list are skipped."""
        status = ACStatus()
        _parse_mode_options(status, [123, None, "DurationOn_10"])
        assert status.duration_on_minutes == 10

    def test_no_underscore_skipped(self) -> None:
        """Options without underscore separator are skipped."""
        status = ACStatus()
        _parse_mode_options(status, ["NoSeparator"])
        assert status.outdoor_temperature is None
        assert status.duration_on_minutes is None

    def test_light_on_option_means_panel_off(self) -> None:
        """The inverted Light_On option means the panel is off."""
        status = ACStatus()
        _parse_mode_options(status, ["Light_On"])
        assert status.light == LightMode.OFF

    def test_light_off_option_means_panel_on(self) -> None:
        """The inverted Light_Off option means the panel is on."""
        status = ACStatus()
        _parse_mode_options(status, ["Light_Off"])
        assert status.light == LightMode.ON

    def test_unknown_light_option_value_skipped(self) -> None:
        """A Light option with an unknown value leaves the light unset."""
        status = ACStatus()
        _parse_mode_options(status, ["Light_Dim"])
        assert status.light is None

    def test_no_light_option_leaves_light_untouched(self) -> None:
        """Options without a Light option leave the light unchanged."""
        status = ACStatus(light=LightMode.ON)
        _parse_mode_options(status, ["Volume_100", "OutdoorTemp_77"])
        assert status.light == LightMode.ON


class TestParseOscillation:
    """Tests for _parse_oscillation swing mode conversion."""

    @pytest.mark.parametrize(
        ("data", "expected"),
        [
            ({"vertical": "Fix", "horizontal": "Fix"}, SwingMode.FIX),
            ({"vertical": "Swing", "horizontal": "Fix"}, SwingMode.VERTICAL),
            ({"vertical": "Fix", "horizontal": "Swing"}, SwingMode.HORIZONTAL),
            ({"vertical": "Swing", "horizontal": "Swing"}, SwingMode.ALL),
        ],
    )
    def test_both_axes(self, data: dict, expected: SwingMode) -> None:
        """Both axes map to the matching swing mode."""
        assert _parse_oscillation(data) == expected

    def test_missing_horizontal_does_not_swing(self) -> None:
        """A reply without the horizontal axis swings vertically only."""
        assert _parse_oscillation({"vertical": "Swing"}) == SwingMode.VERTICAL

    def test_missing_vertical_does_not_swing(self) -> None:
        """A reply without the vertical axis swings horizontally only."""
        assert _parse_oscillation({"horizontal": "Swing"}) == SwingMode.HORIZONTAL

    @pytest.mark.parametrize(
        "data",
        [None, {}, {"vertical": "Auto"}, {"vertical": "Auto", "horizontal": 1}],
    )
    def test_no_valid_axis_returns_none(self, data: dict | None) -> None:
        """A reply without a valid axis has no swing mode."""
        assert _parse_oscillation(data) is None


class TestParseBeep:
    """Tests for _parse_beep volume extraction."""

    def test_beep_on(self) -> None:
        """Extracts Volume_100 as BeepVolume.ON."""
        data = {f"{SAMSUNG_PREFIX}options": ["Volume_100", "OtherOption"]}
        assert _parse_beep(data) == BeepVolume.ON

    def test_beep_off(self) -> None:
        """Extracts Volume_Mute as BeepVolume.OFF."""
        data = {"options": ["Volume_Mute"]}
        assert _parse_beep(data) == BeepVolume.OFF

    def test_no_volume_option(self) -> None:
        """Returns None when no Volume_ option present."""
        data = {"options": ["SomeOther_Option"]}
        assert _parse_beep(data) is None

    def test_no_options_key(self) -> None:
        """Returns None when options key missing."""
        data = {"other": "value"}
        assert _parse_beep(data) is None

    def test_options_not_list(self) -> None:
        """Returns None when options is not a list."""
        data = {"options": "not_a_list"}
        assert _parse_beep(data) is None


class TestStatusPolling:
    """Tests for get_status with mocked GET responses."""

    def _poll(self, get_responses: dict) -> ACStatus:
        """Create a client, mock GETs with canned responses, call get_status."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
        with patch.object(
            client,
            "_get_response",
            side_effect=_canned_get_response(get_responses),
        ):
            return client.get_status()

    def test_power_polling(self) -> None:
        """Power state and operation count are populated."""
        status = self._poll(
            {
                Resource.POWER: {
                    f"{SAMSUNG_PREFIX}power": "On",
                    "operationNumber": "450",
                },
            }
        )
        assert status.power == Power.ON
        assert status.operation_count == 450

    def test_mode_polling(self) -> None:
        """HVAC mode, beep, supported modes, and mode options are populated."""
        status = self._poll(
            {
                Resource.MODE: {
                    "workingMode": "Cool",
                    f"{SAMSUNG_PREFIX}supportedModes": ["Auto", "Cool", "Heat"],
                    f"{SAMSUNG_PREFIX}options": [
                        "Volume_100",
                        "OutdoorTemp_86",
                        "DurationOn_30",
                    ],
                },
            }
        )
        assert status.hvac_mode == HvacMode.COOL
        assert status.beep == BeepVolume.ON
        assert status.supported_modes == [HvacMode.AUTO, HvacMode.COOL, HvacMode.HEAT]
        assert status.outdoor_temperature == pytest.approx(30.0)
        assert status.duration_on_minutes == 30

    def test_mode_polling_modes_list_fallback(self) -> None:
        """HVAC mode falls back to the modes list when workingMode is missing."""
        status = self._poll(
            {
                Resource.MODE: {
                    f"{SAMSUNG_PREFIX}modes": ["Heat"],
                },
            }
        )
        assert status.hvac_mode == HvacMode.HEAT

    def test_mode_polling_working_mode_precedence(self) -> None:
        """The workingMode key takes precedence over the modes list."""
        status = self._poll(
            {
                Resource.MODE: {
                    "workingMode": "Cool",
                    f"{SAMSUNG_PREFIX}modes": ["Heat"],
                },
            }
        )
        assert status.hvac_mode == HvacMode.COOL

    def test_mode_polling_unknown_working_mode_fallback(self) -> None:
        """An unknown workingMode value falls back to the modes list."""
        status = self._poll(
            {
                Resource.MODE: {
                    "workingMode": "Unknown",
                    f"{SAMSUNG_PREFIX}modes": ["Dry"],
                },
            }
        )
        assert status.hvac_mode == HvacMode.DRY

    def test_mode_polling_empty_modes_list(self) -> None:
        """An empty modes list yields no HVAC mode."""
        status = self._poll(
            {
                Resource.MODE: {
                    f"{SAMSUNG_PREFIX}modes": [],
                },
            }
        )
        assert status.hvac_mode is None

    def test_mode_polling_wind_working_mode(self) -> None:
        """A Wind workingMode is read as fan-only mode."""
        status = self._poll({Resource.MODE: {"workingMode": "Wind"}})
        assert status.hvac_mode == HvacMode.FAN

    def test_mode_polling_wind_modes_list(self) -> None:
        """A Wind entry in the modes list is read as fan-only mode."""
        status = self._poll({Resource.MODE: {f"{SAMSUNG_PREFIX}modes": ["Wind"]}})
        assert status.hvac_mode == HvacMode.FAN

    def test_mode_polling_wind_supported_modes(self) -> None:
        """Wind in supported modes is read as fan-only mode."""
        status = self._poll(
            {
                Resource.MODE: {
                    f"{SAMSUNG_PREFIX}supportedModes": [
                        "Auto",
                        "Cool",
                        "Dry",
                        "Wind",
                        "Heat",
                        "HOMECARE_WIZARD_V2",
                    ],
                },
            }
        )
        assert status.supported_modes == [
            HvacMode.AUTO,
            HvacMode.COOL,
            HvacMode.DRY,
            HvacMode.FAN,
            HvacMode.HEAT,
        ]

    def test_mode_polling_fan_and_wind_deduplicated(self) -> None:
        """Supported modes with both Fan and Wind list fan-only mode once."""
        status = self._poll(
            {
                Resource.MODE: {
                    f"{SAMSUNG_PREFIX}supportedModes": ["Fan", "Wind", "Cool"],
                },
            }
        )
        assert status.supported_modes == [HvacMode.FAN, HvacMode.COOL]

    def test_temperature_polling(self) -> None:
        """Current and target temperatures are populated."""
        status = self._poll(
            {
                Resource.TEMPERATURE_CURRENT: {
                    "temperature": "24.5",
                    "range": ["16.0", "30.0"],
                },
                Resource.TEMPERATURES: {
                    f"{SAMSUNG_PREFIX}items": [
                        {
                            f"{SAMSUNG_PREFIX}desired": "22.0",
                            f"{SAMSUNG_PREFIX}minimum": "16.0",
                            f"{SAMSUNG_PREFIX}maximum": "30.0",
                            f"{SAMSUNG_PREFIX}increment": "1.0",
                        },
                    ],
                },
            }
        )
        assert status.current_temperature == 24.5
        assert status.target_temperature == 22.0
        assert status.temperature_min == 16.0
        assert status.temperature_max == 30.0
        assert status.temperature_step == 1.0

    def test_temperature_from_items_when_current_not_found(self) -> None:
        """Current and target come from temperatures/vs/0 when current is 4.04."""
        status = self._poll(
            {
                Resource.TEMPERATURE_CURRENT: ("4.04", None),
                Resource.TEMPERATURES: {
                    f"{SAMSUNG_PREFIX}items": [
                        {
                            f"{SAMSUNG_PREFIX}current": "23.0",
                            f"{SAMSUNG_PREFIX}desired": "21.0",
                        },
                    ],
                },
            }
        )
        assert status.current_temperature == 23.0
        assert status.target_temperature == 21.0

    @pytest.mark.parametrize(
        ("current", "expected"),
        [
            ({"temperature": 24.5}, 24.5),
            (None, None),
        ],
    )
    def test_item_current_ignored_with_current_resource(
        self, current: dict | None, expected: float | None
    ) -> None:
        """The item current is ignored when current answers or its GET fails."""
        status = self._poll(
            {
                Resource.TEMPERATURE_CURRENT: current,
                Resource.TEMPERATURES: {
                    f"{SAMSUNG_PREFIX}items": [{f"{SAMSUNG_PREFIX}current": "23.0"}],
                },
            }
        )
        assert status.current_temperature == expected

    def test_temperature_unit_fahrenheit(self) -> None:
        """Temperature unit F is read from the units field."""
        status = self._poll(
            {
                Resource.TEMPERATURE_CURRENT: {
                    "temperature": "24.5",
                    "units": "F",
                },
            }
        )
        assert status.temperature_unit == TemperatureUnit.FAHRENHEIT

    def test_temperature_unit_lowercase_normalized(self) -> None:
        """A lowercase temperature unit is normalized to uppercase."""
        status = self._poll(
            {
                Resource.TEMPERATURE_CURRENT: {
                    "temperature": "24.5",
                    "units": "c",
                },
            }
        )
        assert status.temperature_unit == TemperatureUnit.CELSIUS

    def test_temperature_unit_missing_is_none(self) -> None:
        """Temperature unit stays None when the units field is missing."""
        status = self._poll(
            {
                Resource.TEMPERATURE_CURRENT: {
                    "temperature": "24.5",
                },
            }
        )
        assert status.temperature_unit is None

    def test_temperature_unit_invalid_is_none(self) -> None:
        """Temperature unit stays None when the units field is not C or F."""
        status = self._poll(
            {
                Resource.TEMPERATURE_CURRENT: {
                    "temperature": "24.5",
                    "units": "K",
                },
            }
        )
        assert status.temperature_unit is None

    def test_fan_polling(self) -> None:
        """Fan mode is resolved from index."""
        status = self._poll(
            {
                Resource.WIND_STRENGTH: {f"{SAMSUNG_PREFIX}modes": "2"},
            }
        )
        assert status.fan_mode == FanMode.MID

    def test_swing_polling(self) -> None:
        """Swing mode and supported swings are populated."""
        status = self._poll(
            {
                Resource.WIND_DIRECTION: {
                    f"{SAMSUNG_PREFIX}modes": "Fix",
                    f"{SAMSUNG_PREFIX}supportedModes": ["Fix", "Up_And_Low", "All"],
                },
            }
        )
        assert status.swing_mode == SwingMode.FIX
        assert status.supported_swing == [
            SwingMode.FIX,
            SwingMode.VERTICAL,
            SwingMode.ALL,
        ]

    def test_swing_with_mode_skips_oscillation(self) -> None:
        """A direction resource with a current mode does not read oscillation."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
        get_responses = {
            Resource.WIND_DIRECTION: {f"{SAMSUNG_PREFIX}modes": "Fix"},
            Resource.WIND_OSCILLATION: {"vertical": "Swing", "horizontal": "Swing"},
        }
        with patch.object(
            client, "_get_response", side_effect=_canned_get_response(get_responses)
        ) as mock_get:
            status = client.get_status()

        assert status.swing_mode == SwingMode.FIX
        requested = [c.args[0] for c in mock_get.call_args_list]
        assert Resource.WIND_OSCILLATION not in requested

    def test_swing_from_oscillation(self) -> None:
        """Swing comes from oscillation when direction reports no current mode."""
        status = self._poll(
            {
                Resource.WIND_DIRECTION: {
                    f"{SAMSUNG_PREFIX}supportedModes": ["Fix", "All"],
                },
                Resource.WIND_OSCILLATION: {"vertical": "Swing", "horizontal": "Fix"},
            }
        )
        assert status.swing_mode == SwingMode.VERTICAL
        assert status.supported_swing == [SwingMode.FIX, SwingMode.ALL]

    def test_swing_unknown_without_mode_or_oscillation(self) -> None:
        """Swing stays unknown when direction has no mode and oscillation fails."""
        status = self._poll(
            {Resource.WIND_DIRECTION: {f"{SAMSUNG_PREFIX}supportedModes": []}}
        )
        assert status.swing_mode is None

    def test_convenient_polling(self) -> None:
        """Convenient mode and supported modes are populated."""
        status = self._poll(
            {
                Resource.CONVENIENT: {
                    f"{SAMSUNG_PREFIX}modes": "Nano",
                    f"{SAMSUNG_PREFIX}supportedModes": ["Off", "Nano", "Sleep"],
                },
            }
        )
        assert status.convenient_mode == ConvenientMode.WINDFREE
        assert ConvenientMode.SLEEP in status.supported_convenient

    def test_auto_clean_polling(self) -> None:
        """Auto-clean setting, active state, and progress are populated."""
        status = self._poll(
            {
                Resource.AUTO_CLEAN: {
                    f"{SAMSUNG_PREFIX}settingStatus": "On",
                    f"{SAMSUNG_PREFIX}status": "Start",
                    f"{SAMSUNG_PREFIX}progress": "42",
                },
            }
        )
        assert status.auto_clean_setting == AutoCleanSetting.ON
        assert status.auto_clean_active is True
        assert status.auto_clean_progress == 42

    def test_filter_polling(self) -> None:
        """Filter usage, capacity, and status are populated."""
        status = self._poll(
            {
                Resource.FILTER: {
                    f"{SAMSUNG_PREFIX}filterUsage": "120",
                    f"{SAMSUNG_PREFIX}filterCapacity": "2000",
                    f"{SAMSUNG_PREFIX}filterStatus": "Normal",
                },
            }
        )
        assert status.filter_usage_hours == 120
        assert status.filter_capacity_hours == 2000
        assert status.filter_status == "Normal"

    def test_energy_polling(self) -> None:
        """Energy consumption is converted from Wh to kWh."""
        status = self._poll(
            {
                Resource.ENERGY: {f"{SAMSUNG_PREFIX}cumulativePower": "15000"},
            }
        )
        assert status.energy_kwh == 15.0

    def test_rssi_polling(self) -> None:
        """WiFi RSSI is populated from list."""
        status = self._poll(
            {
                Resource.RM_WIFI: {"x.com.samsung.rm.rssi": [-55]},
            }
        )
        assert status.rssi == -55

    def test_ai_sleep_polling(self) -> None:
        """AI sleep active and elapsed time are populated."""
        status = self._poll(
            {
                Resource.AI_SLEEP: {f"{SAMSUNG_PREFIX}elapsedTime": "30"},
            }
        )
        assert status.ai_sleep_active is True
        assert status.ai_sleep_elapsed_minutes == 30

    def test_mute_once_polling(self) -> None:
        """Mute once state is populated."""
        status = self._poll(
            {
                Resource.MUTE_ONCE: {"muteonce": "On"},
            }
        )
        assert status.mute_once is True

    def test_cloud_connected_polling(self) -> None:
        """Cloud connection status is populated."""
        status = self._poll(
            {
                Resource.REMOTE_DATA_CONTROL: {
                    f"{SAMSUNG_PREFIX}connectionStatus": "Connected",
                },
            }
        )
        assert status.cloud_connected is True

    def test_missing_resources_leave_none(self) -> None:
        """Fields remain None when resources return None."""
        status = self._poll({})
        assert status.power is None
        assert status.hvac_mode is None
        assert status.current_temperature is None
        assert status.fan_mode is None
        assert status.rssi is None

    def test_humidity_polling(self) -> None:
        """Humidity is populated from Samsung-prefixed key."""
        status = self._poll(
            {
                Resource.HUMIDITY: {f"{SAMSUNG_PREFIX}fivepercentHumidity": 55},
            }
        )
        assert status.humidity == 55

    def test_light_polling(self) -> None:
        """Light mode is populated."""
        status = self._poll(
            {
                Resource.LIGHT: {"mode": "Off"},
            }
        )
        assert status.light == LightMode.OFF

    def test_light_from_mode_options_skips_light_resource(self) -> None:
        """The light comes from the Light option and /light/vs/0 is not read."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
        get_responses = {
            Resource.MODE: {f"{SAMSUNG_PREFIX}options": ["Volume_100", "Light_On"]},
            Resource.LIGHT: {"mode": "On"},
        }
        with patch.object(
            client, "_get_response", side_effect=_canned_get_response(get_responses)
        ) as mock_get:
            status = client.get_status()

        assert status.light == LightMode.OFF
        requested = [c.args[0] for c in mock_get.call_args_list]
        assert Resource.LIGHT not in requested

    def test_light_resource_polled_without_light_option(self) -> None:
        """The light comes from /light/vs/0 when the options have no Light option."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
        get_responses = {
            Resource.MODE: {f"{SAMSUNG_PREFIX}options": ["Volume_100"]},
            Resource.LIGHT: {"mode": "Off"},
        }
        with patch.object(
            client, "_get_response", side_effect=_canned_get_response(get_responses)
        ) as mock_get:
            status = client.get_status()

        assert status.light == LightMode.OFF
        requested = [c.args[0] for c in mock_get.call_args_list]
        assert Resource.LIGHT in requested

    def test_failed_mode_poll_keeps_skipping_light_resource(self) -> None:
        """A failed mode poll does not fall back to the /light/vs/0 stub."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
        first = {Resource.MODE: {f"{SAMSUNG_PREFIX}options": ["Light_On"]}}
        with patch.object(
            client, "_get_response", side_effect=_canned_get_response(first)
        ):
            client.get_status()

        second = {Resource.LIGHT: {}}
        with patch.object(
            client, "_get_response", side_effect=_canned_get_response(second)
        ) as mock_get:
            client.get_status()

        requested = [c.args[0] for c in mock_get.call_args_list]
        assert Resource.LIGHT not in requested

    def test_alarms_polling(self) -> None:
        """Alarms are populated from items list."""
        status = self._poll(
            {
                Resource.ALARMS: {
                    f"{SAMSUNG_PREFIX}items": [
                        {
                            f"{SAMSUNG_PREFIX}code": "E101",
                            f"{SAMSUNG_PREFIX}state": "Active",
                            f"{SAMSUNG_PREFIX}triggeredTime": "2024-01-01T00:00:00",
                        },
                    ],
                },
            }
        )
        assert len(status.alarms) == 1
        assert status.alarms[0]["code"] == "E101"
        assert status.alarms[0]["state"] == "Active"

    def test_air_purify_polling(self) -> None:
        """Air purify mode is populated."""
        status = self._poll(
            {
                Resource.AIR_PURIFY: {f"{SAMSUNG_PREFIX}modes": "On"},
            }
        )
        assert status.air_purify == AirPurifyMode.ON


class TestSetHvacMode:
    """Tests for the HVAC mode value set_hvac_mode writes."""

    WIND_SUPPORTED = ("Auto", "Cool", "Dry", "Wind", "Heat")
    FAN_SUPPORTED = ("Auto", "Cool", "Dry", "Fan", "Heat")

    def _written_modes(self, polls: list[dict], mode: HvacMode) -> list[str] | None:
        """Poll the given responses in order, set the mode, return the written modes."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
        for responses in polls:
            with patch.object(
                client, "_get_response", side_effect=_canned_get_response(responses)
            ):
                client.get_status()

        with patch.object(client, "_post", return_value=True) as mock_post:
            assert client.set_hvac_mode(mode) is True

        return mock_post.call_args.args[1].get(f"{SAMSUNG_PREFIX}modes")

    def _mode_data(self, supported: tuple[str, ...]) -> dict:
        """Build a mode resource response with the given supported modes."""
        return {Resource.MODE: {f"{SAMSUNG_PREFIX}supportedModes": list(supported)}}

    def test_fan_written_as_wind(self) -> None:
        """Fan-only mode is written as Wind when the AC supports Wind and not Fan."""
        polls = [self._mode_data(self.WIND_SUPPORTED)]
        assert self._written_modes(polls, HvacMode.FAN) == ["Wind"]

    def test_fan_written_as_fan(self) -> None:
        """Fan-only mode is written as Fan when the AC supports Fan."""
        polls = [self._mode_data(self.FAN_SUPPORTED)]
        assert self._written_modes(polls, HvacMode.FAN) == ["Fan"]

    def test_fan_written_as_fan_when_both_supported(self) -> None:
        """Fan-only mode is written as Fan when the AC supports Fan and Wind."""
        polls = [self._mode_data((*self.FAN_SUPPORTED, "Wind"))]
        assert self._written_modes(polls, HvacMode.FAN) == ["Fan"]

    def test_fan_written_as_fan_before_mode_poll(self) -> None:
        """Fan-only mode is written as Fan before supported modes are known."""
        assert self._written_modes([], HvacMode.FAN) == ["Fan"]

    def test_other_modes_unchanged_on_wind_ac(self) -> None:
        """Modes other than fan-only are written unchanged on a Wind AC."""
        polls = [self._mode_data(self.WIND_SUPPORTED)]
        assert self._written_modes(polls, HvacMode.COOL) == ["Cool"]

    def test_failed_mode_poll_keeps_wind(self) -> None:
        """A failed mode poll keeps the Wind name learned earlier."""
        polls = [self._mode_data(self.WIND_SUPPORTED), {}]
        assert self._written_modes(polls, HvacMode.FAN) == ["Wind"]


class TestPostValidation:
    """Tests for _post command response validation logic."""

    def _post(self, code: str, data: dict | None, payload: dict) -> bool:
        """Create a client, mock _request_locked, call _post."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
        with patch.object(client, "_request_locked", return_value=(code, data)):
            return client._post(Resource.POWER, payload)

    def test_success_result_true(self) -> None:
        """Accepts 2.04 with controlResponse.result=True."""
        result = self._post(
            "2.04", {"controlResponse": {"result": True}}, {"power": "On"}
        )
        assert result is True

    def test_success_error_code_unchanged(self) -> None:
        """Accepts 2.04 with controlResponse.errorCode='unchanged'."""
        result = self._post(
            "2.04",
            {"controlResponse": {"errorCode": "unchanged"}},
            {"power": "On"},
        )
        assert result is True

    def test_rejected_result_logged(self, caplog: pytest.LogCaptureFixture) -> None:
        """Rejects 2.04 with controlResponse.result=False and logs the reason."""
        response = {"result": False, "errorCode": "invalid"}
        result = self._post("2.04", {"controlResponse": response}, {"power": "On"})
        assert result is False
        assert "POST power/vs/0 rejected" in caplog.text
        assert "'errorCode': 'invalid'" in caplog.text

    def test_accepted_result_not_logged(self, caplog: pytest.LogCaptureFixture) -> None:
        """Accepting 2.04 with controlResponse.result=True logs no warning."""
        result = self._post(
            "2.04", {"controlResponse": {"result": True}}, {"power": "On"}
        )
        assert result is True
        assert "rejected" not in caplog.text

    def test_wrong_code_rejected(self) -> None:
        """Rejects non-2.04 response codes."""
        result = self._post(
            "4.00", {"controlResponse": {"result": True}}, {"power": "On"}
        )
        assert result is False

    def test_no_control_response_rejected(self) -> None:
        """Rejects 2.04 without controlResponse when no written key is echoed back."""
        assert self._post("2.04", {"other": "data"}, {"power": "On"}) is False

    def test_no_control_response_body_with_written_key_accepted(self) -> None:
        """Accepts 2.04 without controlResponse when a written key is echoed back."""
        # The echoed value can still be the old one because writes apply later
        assert self._post("2.04", {"power": "Off"}, {"power": "On"}) is True

    def test_no_control_response_empty_body_rejected(self) -> None:
        """Rejects 2.04 with an empty payload."""
        assert self._post("2.04", {}, {"power": "On"}) is False

    def test_no_control_response_wrong_code_rejected(self) -> None:
        """Rejects non-2.04 codes even when a written key is echoed back."""
        assert self._post("4.00", {"power": "On"}, {"power": "On"}) is False

    def test_no_control_response_prefixed_key_echoed_bare(self) -> None:
        """Accepts a prefixed written key that is echoed back without the prefix."""
        result = self._post("2.04", {"power": "On"}, {f"{SAMSUNG_PREFIX}power": "On"})
        assert result is True

    def test_no_control_response_bare_key_echoed_prefixed(self) -> None:
        """Accepts a bare written key that is echoed back with the prefix."""
        result = self._post("2.04", {f"{SAMSUNG_PREFIX}power": "On"}, {"power": "On"})
        assert result is True

    def test_none_data_rejected(self) -> None:
        """Rejects 2.04 with None payload."""
        assert self._post("2.04", None, {"power": "On"}) is False

    def test_result_false_rejected(self) -> None:
        """Rejects controlResponse with result=False and no 'unchanged' errorCode."""
        result = self._post(
            "2.04",
            {"controlResponse": {"result": False, "errorCode": "failed"}},
            {"power": "On"},
        )
        assert result is False

    def test_connection_error_returns_false(self) -> None:
        """Returns False on connection error."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
        with patch.object(
            client,
            "_request_locked",
            side_effect=SamsungACConnectionError("conn failed"),
        ):
            assert client._post(Resource.POWER, {"power": "On"}) is False

    def test_request_error_returns_false(self) -> None:
        """Returns False on request error."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
        with patch.object(
            client,
            "_request_locked",
            side_effect=SamsungACRequestError("no response"),
        ):
            assert client._post(Resource.POWER, {"power": "On"}) is False


class TestSetTargetTemperature:
    """Tests for the resource and payload set_target_temperature writes."""

    def _client_after_polls(self, *responses: dict) -> SamsungACClient:
        """Create a client and run get_status once per canned response set."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
        for get_responses in responses:
            with patch.object(
                client,
                "_get_response",
                side_effect=_canned_get_response(get_responses),
            ):
                client.get_status()

        return client

    def _current(self, response: dict | tuple | None) -> dict:
        """Build responses where temperature/current/0 answers as given."""
        return {Resource.TEMPERATURE_CURRENT: response}

    def _written(self, client: SamsungACClient, temp: float) -> tuple:
        """Set the temperature and return the resource and payload written."""
        with patch.object(client, "_post", return_value=True) as mock_post:
            assert client.set_target_temperature(temp) is True

        return mock_post.call_args.args

    def test_items_written_when_current_not_found(self) -> None:
        """The temperature is written to temperatures/vs/0 when current is 4.04."""
        client = self._client_after_polls(self._current(("4.04", None)))
        assert self._written(client, 24) == (
            Resource.TEMPERATURES,
            {
                f"{SAMSUNG_PREFIX}items": [
                    {f"{SAMSUNG_PREFIX}id": "0", f"{SAMSUNG_PREFIX}desired": "24.0"},
                ],
            },
        )

    @pytest.mark.parametrize(
        "polls",
        [
            (),
            ({Resource.TEMPERATURE_CURRENT: {"temperature": 22.0}},),
            ({Resource.TEMPERATURE_CURRENT: None},),
            (
                {Resource.TEMPERATURE_CURRENT: ("4.04", None)},
                {Resource.TEMPERATURE_CURRENT: {"temperature": 22.0}},
            ),
            (
                {Resource.TEMPERATURE_CURRENT: ("4.04", None)},
                {Resource.TEMPERATURE_CURRENT: {}},
            ),
            (
                {Resource.TEMPERATURE_CURRENT: ("4.04", None)},
                {Resource.TEMPERATURE_CURRENT: ("2.05", None)},
            ),
        ],
        ids=[
            "before_poll",
            "current_answers",
            "current_fails",
            "current_returns",
            "current_returns_empty",
            "current_returns_undecodable",
        ],
    )
    def test_desired_written(self, polls: tuple[dict, ...]) -> None:
        """The temperature goes to temperature/desired/0 unless current is 4.04."""
        client = self._client_after_polls(*polls)
        assert self._written(client, 24.0) == (
            Resource.TEMPERATURE_DESIRED,
            {"temperature": 24.0},
        )

    def test_failed_current_poll_keeps_items(self) -> None:
        """A failed current poll after a 4.04 keeps writing to temperatures/vs/0."""
        client = self._client_after_polls(
            self._current(("4.04", None)), self._current(None)
        )
        resource, _ = self._written(client, 24.0)
        assert resource == Resource.TEMPERATURES


class TestSetSwingMode:
    """Tests for the resource and payload set_swing_mode writes."""

    def _client_after_polls(self, *responses: dict) -> SamsungACClient:
        """Create a client and run get_status once per canned response set."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
        for get_responses in responses:
            with patch.object(
                client, "_get_response", side_effect=_canned_get_response(get_responses)
            ):
                client.get_status()

        return client

    def _oscillation_poll(self) -> dict:
        """Build responses for an AC that swings through oscillation."""
        return {
            Resource.WIND_DIRECTION: {f"{SAMSUNG_PREFIX}supportedModes": ["Fix"]},
            Resource.WIND_OSCILLATION: {"vertical": "Fix", "horizontal": "Fix"},
        }

    def _direction_poll(self) -> dict:
        """Build responses for an AC that reports its mode in wind/direction."""
        return {Resource.WIND_DIRECTION: {f"{SAMSUNG_PREFIX}modes": "Fix"}}

    @pytest.mark.parametrize(
        ("mode", "vertical", "horizontal"),
        [
            (SwingMode.FIX, Oscillation.FIX, Oscillation.FIX),
            (SwingMode.VERTICAL, Oscillation.SWING, Oscillation.FIX),
            (SwingMode.HORIZONTAL, Oscillation.FIX, Oscillation.SWING),
            (SwingMode.ALL, Oscillation.SWING, Oscillation.SWING),
        ],
    )
    def test_oscillation_written(
        self, mode: SwingMode, vertical: Oscillation, horizontal: Oscillation
    ) -> None:
        """Swing is written to oscillation once the AC swings through it."""
        client = self._client_after_polls(self._oscillation_poll())

        with patch.object(client, "_post", return_value=True) as mock_post:
            assert client.set_swing_mode(mode) is True

        mock_post.assert_called_once_with(
            Resource.WIND_OSCILLATION,
            {"vertical": vertical.value, "horizontal": horizontal.value},
        )

    def test_direction_written_before_swing_poll(self) -> None:
        """Swing is written to wind/direction before the swing resources are known."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)

        with patch.object(client, "_post", return_value=True) as mock_post:
            assert client.set_swing_mode(SwingMode.ALL) is True

        mock_post.assert_called_once_with(
            Resource.WIND_DIRECTION, {f"{SAMSUNG_PREFIX}modes": "All"}
        )

    def test_direction_with_mode_returns_to_direction(self) -> None:
        """A direction resource reporting a mode again switches writes back to it."""
        client = self._client_after_polls(
            self._oscillation_poll(), self._direction_poll()
        )

        with patch.object(client, "_post", return_value=True) as mock_post:
            assert client.set_swing_mode(SwingMode.ALL) is True

        mock_post.assert_called_once_with(
            Resource.WIND_DIRECTION, {f"{SAMSUNG_PREFIX}modes": "All"}
        )

    def test_direction_written_without_oscillation(self) -> None:
        """Swing is written to wind/direction when oscillation gives no state."""
        no_oscillation = {
            Resource.WIND_DIRECTION: {f"{SAMSUNG_PREFIX}supportedModes": ["Fix"]},
        }
        client = self._client_after_polls(no_oscillation)

        with patch.object(client, "_post", return_value=True) as mock_post:
            assert client.set_swing_mode(SwingMode.ALL) is True

        mock_post.assert_called_once_with(
            Resource.WIND_DIRECTION, {f"{SAMSUNG_PREFIX}modes": "All"}
        )

    def test_failed_oscillation_poll_keeps_oscillation(self) -> None:
        """A failed oscillation poll keeps writing to oscillation."""
        failed_oscillation = {
            Resource.WIND_DIRECTION: {f"{SAMSUNG_PREFIX}supportedModes": ["Fix"]},
        }
        client = self._client_after_polls(self._oscillation_poll(), failed_oscillation)

        with patch.object(client, "_post", return_value=True) as mock_post:
            assert client.set_swing_mode(SwingMode.ALL) is True

        mock_post.assert_called_once_with(
            Resource.WIND_OSCILLATION,
            {"vertical": "Swing", "horizontal": "Swing"},
        )

    def test_failed_direction_poll_keeps_oscillation(self) -> None:
        """A failed wind/direction poll keeps writing to oscillation."""
        client = self._client_after_polls(self._oscillation_poll(), {})

        with patch.object(client, "_post", return_value=True) as mock_post:
            assert client.set_swing_mode(SwingMode.ALL) is True

        mock_post.assert_called_once_with(
            Resource.WIND_OSCILLATION,
            {"vertical": "Swing", "horizontal": "Swing"},
        )


class TestSetLight:
    """Tests for the resource and payload set_light writes."""

    def _client_after_polls(self, *responses: dict) -> SamsungACClient:
        """Create a client and run get_status once per canned response set."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
        for get_responses in responses:
            with patch.object(
                client, "_get_response", side_effect=_canned_get_response(get_responses)
            ):
                client.get_status()

        return client

    def _mode_options(self, options: list) -> dict:
        """Build a mode resource response with the given options."""
        return {Resource.MODE: {f"{SAMSUNG_PREFIX}options": options}}

    def test_turn_on_writes_light_off_option(self) -> None:
        """Turning the panel on writes the inverted Light_Off option alone."""
        client = self._client_after_polls(self._mode_options(["Light_On"]))

        with patch.object(client, "_post", return_value=True) as mock_post:
            assert client.set_light(LightMode.ON) is True

        mock_post.assert_called_once_with(
            Resource.MODE, {f"{SAMSUNG_PREFIX}options": ["Light_Off"]}
        )

    def test_turn_off_writes_light_on_option(self) -> None:
        """Turning the panel off writes the inverted Light_On option alone."""
        client = self._client_after_polls(
            self._mode_options(["Volume_100", "Light_Off"])
        )

        with patch.object(client, "_post", return_value=True) as mock_post:
            assert client.set_light(LightMode.OFF) is True

        mock_post.assert_called_once_with(
            Resource.MODE, {f"{SAMSUNG_PREFIX}options": ["Light_On"]}
        )

    def test_light_resource_written_before_mode_poll(self) -> None:
        """The light is written to /light/vs/0 before the options are known."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)

        with patch.object(client, "_post", return_value=True) as mock_post:
            assert client.set_light(LightMode.ON) is True

        mock_post.assert_called_once_with(Resource.LIGHT, {"mode": "On"})

    def test_light_resource_written_without_light_option(self) -> None:
        """The light is written to /light/vs/0 when the options have no Light."""
        client = self._client_after_polls(self._mode_options(["Volume_100"]))

        with patch.object(client, "_post", return_value=True) as mock_post:
            assert client.set_light(LightMode.OFF) is True

        mock_post.assert_called_once_with(Resource.LIGHT, {"mode": "Off"})

    def test_failed_mode_poll_keeps_light_option(self) -> None:
        """A failed mode poll keeps writing the Light option learned earlier."""
        client = self._client_after_polls(self._mode_options(["Light_On"]), {})

        with patch.object(client, "_post", return_value=True) as mock_post:
            assert client.set_light(LightMode.ON) is True

        mock_post.assert_called_once_with(
            Resource.MODE, {f"{SAMSUNG_PREFIX}options": ["Light_Off"]}
        )

    def test_options_without_light_return_to_light_resource(self) -> None:
        """Options that no longer have a Light option switch back to /light/vs/0."""
        client = self._client_after_polls(
            self._mode_options(["Light_On"]), self._mode_options(["Volume_100"])
        )

        with patch.object(client, "_post", return_value=True) as mock_post:
            assert client.set_light(LightMode.ON) is True

        mock_post.assert_called_once_with(Resource.LIGHT, {"mode": "On"})

    def test_non_list_options_keep_light_option(self) -> None:
        """Options that are not a list keep the Light option learned earlier."""
        client = self._client_after_polls(
            self._mode_options(["Light_On"]),
            {Resource.MODE: {f"{SAMSUNG_PREFIX}options": "Light_On"}},
        )

        with patch.object(client, "_post", return_value=True) as mock_post:
            assert client.set_light(LightMode.ON) is True

        mock_post.assert_called_once_with(
            Resource.MODE, {f"{SAMSUNG_PREFIX}options": ["Light_Off"]}
        )


class TestClientReconnect:
    """Tests for SamsungACClient reconnect-on-failure and basic properties."""

    def test_request_reconnects_on_failure(self) -> None:
        """A transport failure triggers one reconnect before succeeding."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
        transport = MagicMock()
        transport.connected = True
        transport.roundtrip.side_effect = [
            OSError("Connection reset"),
            ("2.05", {"key": "val"}),
        ]
        client._transport = transport

        code, data = client._request_locked(COAP_GET, "power/vs/0")

        assert code == "2.05"
        assert data == {"key": "val"}
        assert transport.roundtrip.call_count == 2
        transport.close.assert_called_once()

    def test_request_gives_up_after_second_failure(self) -> None:
        """A second consecutive failure raises SamsungACRequestError."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
        transport = MagicMock()
        transport.connected = True
        transport.roundtrip.side_effect = OSError("down")
        client._transport = transport

        with pytest.raises(SamsungACRequestError, match="failed"):
            client._request_locked(COAP_GET, "power/vs/0")

    def test_host_property(self) -> None:
        """Host property returns the configured address."""
        client = SamsungACClient("10.0.0.1", FAKE_CERT, FAKE_KEY)
        assert client.host == "10.0.0.1"

    def test_connected_property_false_initially(self) -> None:
        """Connected property is False before connect()."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
        assert client.connected is False


class TestGetWrapper:
    """Tests for _get convenience wrapper."""

    @pytest.mark.parametrize(
        ("reply", "expected"),
        [
            (("2.05", {"power": "On"}), ("2.05", {"power": "On"})),
            (("4.04", None), ("4.04", None)),
            (("2.05", [1, 2]), ("2.05", None)),
        ],
    )
    def test_get_response_returns_code(
        self, reply: tuple, expected: tuple[str | None, dict | None]
    ) -> None:
        """_get_response returns the response code with the dict payload or None."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
        with patch.object(client, "_request_locked", return_value=reply):
            assert client._get_response(Resource.POWER) == expected

    def test_get_response_request_error_has_no_code(self) -> None:
        """_get_response returns no code when the request fails."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
        with patch.object(
            client,
            "_request_locked",
            side_effect=SamsungACRequestError("no response"),
        ):
            assert client._get_response(Resource.POWER) == (None, None)

    def test_get_success_returns_dict(self) -> None:
        """Successful GET returns the dict payload."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
        expected = {"power": "On"}
        with patch.object(client, "_request_locked", return_value=("2.05", expected)):
            result = client._get(Resource.POWER)
        assert result == expected

    def test_get_non_success_code_returns_none(self) -> None:
        """Non-2.xx code returns None."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
        with patch.object(client, "_request_locked", return_value=("4.04", None)):
            result = client._get(Resource.POWER)
        assert result is None

    def test_get_non_dict_payload_returns_none(self) -> None:
        """Non-dict payload (e.g. firmware quirk) returns None."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
        with patch.object(client, "_request_locked", return_value=("2.05", [1, 2, 3])):
            result = client._get(Resource.POWER)
        assert result is None

    def test_get_connection_error_returns_none(self) -> None:
        """Connection error returns None without raising."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
        with patch.object(
            client,
            "_request_locked",
            side_effect=SamsungACConnectionError("fail"),
        ):
            result = client._get(Resource.POWER)
        assert result is None

    def test_get_request_error_returns_none(self) -> None:
        """Request error returns None without raising."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
        with patch.object(
            client,
            "_request_locked",
            side_effect=SamsungACRequestError("timeout"),
        ):
            result = client._get(Resource.POWER)
        assert result is None
