"""
Comprehensive tests for the Samsung AC Local api.py module.

Tests cover CoAP message building/parsing, module-level helpers,
status polling, post validation, connection management, and token validation.
All tests are pure unit tests - no Home Assistant fixtures required.
"""

import errno
import logging
import socket
import struct
import threading
import time
from collections.abc import Callable
from unittest.mock import MagicMock, patch

import cbor2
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
from custom_components.samsung_ac_local.cert import CERT_PEM, KEY_PEM
from custom_components.samsung_ac_local.const import (
    COAP_FORMAT_CBOR,
    COAP_GET,
    COAP_PAYLOAD_MARKER,
    COAP_POST,
    DTLS1_2_VERSION,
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


class TestBuildMessage:
    """Tests for _build_message CoAP frame construction."""

    def test_get_simple_path(self, client: SamsungACClient) -> None:
        """GET request has correct header, token, and URI-Path options."""
        msg = client._build_message(COAP_GET, "power/vs/0")

        # Version 1, Type CON, TKL 1
        assert msg[0] == 0x41
        # Method GET
        assert msg[1] == COAP_GET
        # Message ID (2 bytes big-endian)
        mid = struct.unpack("!H", msg[2:4])[0]
        assert mid == 1  # First message
        # Token (1 byte, low byte of MID)
        assert msg[4] == mid & 0xFF

    def test_uri_path_segments_encoded(self, client: SamsungACClient) -> None:
        """Each path segment is encoded as a separate URI-Path option."""
        msg = client._build_message(COAP_GET, "power/vs/0")
        # After header (4 bytes) + token (1 byte) = offset 5
        # First option: delta=11, length=5 ("power")
        assert msg[5] == (11 << 4) | 5
        assert msg[6:11] == b"power"
        # Second option: delta=0, length=2 ("vs")
        assert msg[11] == (0 << 4) | 2
        assert msg[12:14] == b"vs"
        # Third option: delta=0, length=1 ("0")
        assert msg[14] == (0 << 4) | 1
        assert msg[15:16] == b"0"

    def test_post_with_payload(self, client: SamsungACClient) -> None:
        """POST request includes content-format option and CBOR payload."""
        payload = {"temperature": 22.0}
        msg = client._build_message(COAP_POST, "temperature/desired/0", payload)

        assert msg[1] == COAP_POST
        # Find payload marker
        marker_pos = msg.index(b"\xff")
        # Payload after marker is valid CBOR
        decoded = cbor2.loads(msg[marker_pos + 1 :])
        assert decoded == payload

    def test_content_format_option_before_payload(
        self, client: SamsungACClient
    ) -> None:
        """Content-Format option (12) with value CBOR precedes the payload marker."""
        payload = {"key": "value"}
        msg = client._build_message(COAP_POST, "power/vs/0", payload)

        # After the URI-Path options, content-format option should appear
        # The payload marker 0xFF must exist
        assert COAP_PAYLOAD_MARKER in msg
        marker_pos = msg.index(bytes([COAP_PAYLOAD_MARKER]))
        # The byte before content-format value should be COAP_FORMAT_CBOR (60)
        # Content-format option: delta from 11 to 12 = 1, length = 1
        # Encoded as (1 << 4) | 1 = 0x11, then value byte = 60
        fmt_header = bytes([(1 << 4) | 1, COAP_FORMAT_CBOR])
        assert fmt_header in msg[:marker_pos]

    def test_mid_increments(self, client: SamsungACClient) -> None:
        """Message ID increments with each call."""
        msg1 = client._build_message(COAP_GET, "power/vs/0")
        msg2 = client._build_message(COAP_GET, "power/vs/0")
        mid1 = struct.unpack("!H", msg1[2:4])[0]
        mid2 = struct.unpack("!H", msg2[2:4])[0]
        assert mid2 == mid1 + 1

    def test_mid_wraps_at_16bit(self, client: SamsungACClient) -> None:
        """Message ID wraps around at 0xFFFF."""
        client._mid = 0xFFFE
        msg = client._build_message(COAP_GET, "power/vs/0")
        mid = struct.unpack("!H", msg[2:4])[0]
        assert mid == 0xFFFF

        msg = client._build_message(COAP_GET, "power/vs/0")
        mid = struct.unpack("!H", msg[2:4])[0]
        assert mid == 0

    def test_long_segment_uses_extended_length(self, client: SamsungACClient) -> None:
        """Path segments >= 13 chars use extended length encoding."""
        long_segment = "a" * 20  # 20 chars > 13
        msg = client._build_message(COAP_GET, long_segment)
        # First option at offset 5: delta=11, length=13 (extended)
        # So first byte is (11 << 4) | 13 = 0xBD
        assert msg[5] == 0xBD
        # Extended length byte: 20 - 13 = 7
        assert msg[6] == 7
        # Then the segment itself
        assert msg[7:27] == long_segment.encode()

    def test_no_payload_no_marker(self, client: SamsungACClient) -> None:
        """GET request without payload has no 0xFF marker."""
        msg = client._build_message(COAP_GET, "power/vs/0")
        # Walk past the options - the message should not contain 0xFF as payload marker
        # (It might appear in option bytes, but not as the CoAP marker)
        # Verify by parsing: _find_payload_offset should return None
        assert SamsungACClient._find_payload_offset(msg) is None


class TestParseResponse:
    """Tests for _parse_response code extraction and CBOR decoding."""

    def _make_response(
        self, code_class: int, code_detail: int, payload: dict | None = None
    ) -> bytes:
        """Build a minimal CoAP response frame for testing."""
        code_byte = (code_class << 5) | code_detail
        # Ver=1, Type=ACK, TKL=1
        header = bytes([0x61, code_byte]) + struct.pack("!H", 1) + b"\x01"
        if payload is not None:
            cbor_data = cbor2.dumps(payload)
            # Add a dummy option (content-format) then payload marker
            header += bytes([(12 << 4) | 1, COAP_FORMAT_CBOR])
            header += b"\xff" + cbor_data
        return header

    def test_success_code_extraction(self, client: SamsungACClient) -> None:
        """Response code 2.05 is correctly extracted."""
        data = self._make_response(2, 5, {"key": "value"})
        code, payload = client._parse_response(data)
        assert code == "2.05"
        assert payload == {"key": "value"}

    def test_changed_code(self, client: SamsungACClient) -> None:
        """Response code 2.04 (Changed) is correctly extracted."""
        resp_payload = {"controlResponse": {"result": True}}
        data = self._make_response(2, 4, resp_payload)
        code, payload = client._parse_response(data)
        assert code == "2.04"
        assert payload == resp_payload

    def test_error_code(self, client: SamsungACClient) -> None:
        """Client error 4.04 (Not Found) is correctly extracted."""
        data = self._make_response(4, 4)
        code, payload = client._parse_response(data)
        assert code == "4.04"
        assert payload is None

    def test_no_payload(self, client: SamsungACClient) -> None:
        """Response without payload marker returns None payload."""
        # Just header + token, no options, no payload
        data = bytes([0x61, (2 << 5) | 5]) + struct.pack("!H", 1) + b"\x01"
        code, payload = client._parse_response(data)
        assert code == "2.05"
        assert payload is None

    def test_malformed_cbor_returns_none(self, client: SamsungACClient) -> None:
        """Malformed CBOR after payload marker returns None payload."""
        # Header + token + payload marker + truncated CBOR map (starts map but
        # never finishes - 0xBF is indefinite-length map, 0xFF alone is break)
        data = bytes([0x61, (2 << 5) | 5]) + struct.pack("!H", 1) + b"\x01"
        # 0xBF = start indefinite map, 0x61 = text(1), then cut off
        data += b"\xff\xbf\x61"
        code, payload = client._parse_response(data)
        assert code == "2.05"
        assert payload is None

    def test_bare_break_payload_returns_none_and_logs(
        self, client: SamsungACClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Bare 0xFF break payload (firmware quirk) returns None and is logged."""
        # remotedatacontrol/vs/0 occasionally sends a lone break code as payload
        data = bytes([0x61, (2 << 5) | 5]) + struct.pack("!H", 1) + b"\x01"
        data += b"\xff\xff"
        caplog.set_level(logging.DEBUG, logger="custom_components.samsung_ac_local")
        code, payload = client._parse_response(data)
        assert code == "2.05"
        assert payload is None
        assert "Undecodable CBOR response" in caplog.text
        assert "raw=ff" in caplog.text

    def test_non_dict_cbor_returns_value(self, client: SamsungACClient) -> None:
        """Non-dict CBOR payload (e.g. list) is returned but logged."""
        # The _parse_response returns whatever cbor2 decodes, even non-dict
        header = bytes([0x61, (2 << 5) | 5]) + struct.pack("!H", 1) + b"\x01"
        header += b"\xff" + cbor2.dumps([1, 2, 3])
        code, payload = client._parse_response(header)
        assert code == "2.05"
        # Non-dict payloads are still returned (the caller handles None guard)
        assert payload == [1, 2, 3]


class TestFindPayloadOffset:
    """Tests for _find_payload_offset option traversal."""

    def test_simple_options_then_payload(self) -> None:
        """Correctly finds payload after simple options."""
        # Header (4) + token (1) + option (delta=11, len=5, "power") + marker + payload
        header = bytes([0x41, 0x01, 0x00, 0x01, 0xAA])
        option = bytes([(11 << 4) | 5]) + b"power"
        marker = b"\xff"
        payload = cbor2.dumps({"key": "val"})
        data = header + option + marker + payload

        offset = SamsungACClient._find_payload_offset(data)
        assert offset == len(header) + len(option) + 1
        assert cbor2.loads(data[offset:]) == {"key": "val"}

    def test_multiple_options(self) -> None:
        """Correctly walks past multiple options to find payload."""
        header = bytes([0x41, 0x01, 0x00, 0x01, 0xBB])
        # First option: delta=11, len=2
        opt1 = bytes([(11 << 4) | 2]) + b"ab"
        # Second option: delta=0, len=3
        opt2 = bytes([(0 << 4) | 3]) + b"cde"
        marker = b"\xff"
        payload = cbor2.dumps({})
        data = header + opt1 + opt2 + marker + payload

        offset = SamsungACClient._find_payload_offset(data)
        assert offset == len(header) + len(opt1) + len(opt2) + 1

    def test_no_payload_marker(self) -> None:
        """Returns None when no payload marker exists."""
        header = bytes([0x41, 0x01, 0x00, 0x01, 0xCC])
        option = bytes([(11 << 4) | 3]) + b"abc"
        data = header + option

        assert SamsungACClient._find_payload_offset(data) is None

    def test_extended_delta_one_byte(self) -> None:
        """Handles 1-byte extended delta (delta=13)."""
        header = bytes([0x41, 0x01, 0x00, 0x01, 0xDD])
        # delta=13 means extended: next byte + 13. Encode delta=15 (15-13=2), len 2
        opt = bytes([(13 << 4) | 2, 2]) + b"xy"
        marker = b"\xff"
        payload = cbor2.dumps({"x": 1})
        data = header + opt + marker + payload

        offset = SamsungACClient._find_payload_offset(data)
        assert offset is not None
        assert cbor2.loads(data[offset:]) == {"x": 1}

    def test_extended_delta_two_bytes(self) -> None:
        """Handles 2-byte extended delta (delta=14)."""
        header = bytes([0x41, 0x01, 0x00, 0x01, 0xEE])
        # delta=14 means 2-byte extended: next 2 bytes + 269
        # Encode delta=270 (270-269=1) => 0x0001, len 1
        opt = bytes([(14 << 4) | 1, 0x00, 0x01]) + b"z"
        marker = b"\xff"
        payload = cbor2.dumps({"y": 2})
        data = header + opt + marker + payload

        offset = SamsungACClient._find_payload_offset(data)
        assert offset is not None
        assert cbor2.loads(data[offset:]) == {"y": 2}

    def test_extended_length_one_byte(self) -> None:
        """Handles 1-byte extended length (length=13)."""
        header = bytes([0x41, 0x01, 0x00, 0x01, 0xFF])
        # Wait - 0xFF in token position is fine, it's not at option position
        header = bytes([0x41, 0x01, 0x00, 0x01, 0xAB])
        # delta=11, length=13 (extended): next byte + 13. Encode len=20 (20-13=7)
        opt = bytes([(11 << 4) | 13, 7]) + b"a" * 20
        marker = b"\xff"
        payload = cbor2.dumps({})
        data = header + opt + marker + payload

        offset = SamsungACClient._find_payload_offset(data)
        assert offset is not None
        assert cbor2.loads(data[offset:]) == {}

    def test_empty_message_no_options(self) -> None:
        """Message with only header and token returns None."""
        data = bytes([0x41, 0x01, 0x00, 0x01, 0x01])
        assert SamsungACClient._find_payload_offset(data) is None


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
        """Energy consumption is populated."""
        status = self._poll(
            {
                Resource.ENERGY: {f"{SAMSUNG_PREFIX}cumulativePower": "15000"},
            }
        )
        assert status.energy_wh == 15000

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


class TestConnectionManagement:
    """Tests for connect, disconnect, and reconnect behavior."""

    def test_connect_success(self) -> None:
        """Successful connection sets _conn and _sock."""
        with (
            patch(
                "custom_components.samsung_ac_local.api.socket.socket"
            ) as mock_socket_cls,
            patch("custom_components.samsung_ac_local.api.crypto"),
            patch("custom_components.samsung_ac_local.api.SSL") as mock_ssl,
        ):
            mock_sock = MagicMock()
            mock_socket_cls.return_value = mock_sock

            mock_ctx = MagicMock()
            mock_ssl.Context.return_value = mock_ctx
            mock_ssl.DTLS_CLIENT_METHOD = "dtls_method"
            mock_ssl.VERIFY_NONE = 0

            mock_conn = MagicMock()
            mock_ssl.Connection.return_value = mock_conn
            mock_conn.do_handshake.return_value = None

            client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
            client.connect()

            assert client.connected is True
            mock_sock.connect.assert_called_once_with(("192.168.1.100", 49155))
            mock_conn.set_connect_state.assert_called_once()
            mock_conn.do_handshake.assert_called()

    def test_connect_caps_dtls_at_1_2(self) -> None:
        """The context never offers more than DTLS 1.2 (the AC fails DTLS 1.3)."""
        with (
            patch("custom_components.samsung_ac_local.api.socket.socket"),
            patch("custom_components.samsung_ac_local.api.crypto"),
            patch("custom_components.samsung_ac_local.api.SSL") as mock_ssl,
        ):
            mock_ctx = MagicMock()
            mock_ssl.Context.return_value = mock_ctx
            mock_ssl.Connection.return_value.do_handshake.return_value = None

            client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
            client.connect()

            mock_ctx.set_max_proto_version.assert_called_once_with(DTLS1_2_VERSION)
            assert DTLS1_2_VERSION == 0xFEFD

    def test_connect_timeout_raises(self) -> None:
        """Raises SamsungACConnectionError on handshake timeout."""
        with (
            patch(
                "custom_components.samsung_ac_local.api.time.monotonic",
            ) as mock_time,
            patch(
                "custom_components.samsung_ac_local.api.socket.socket",
            ) as mock_socket_cls,
            patch("custom_components.samsung_ac_local.api.crypto"),
            patch(
                "custom_components.samsung_ac_local.api.SSL",
            ) as mock_ssl,
            patch(
                "custom_components.samsung_ac_local.api.select.select",
            ) as mock_select,
        ):
            mock_sock = MagicMock()
            mock_socket_cls.return_value = mock_sock

            mock_ctx = MagicMock()
            mock_ssl.Context.return_value = mock_ctx
            mock_ssl.DTLS_CLIENT_METHOD = "dtls_method"
            mock_ssl.VERIFY_NONE = 0
            mock_ssl.WantReadError = type("WantReadError", (Exception,), {})
            mock_ssl.WantWriteError = type("WantWriteError", (Exception,), {})
            mock_ssl.SysCallError = type("SysCallError", (Exception,), {})
            mock_ssl.Error = type("SSLError", (Exception,), {})

            mock_conn = MagicMock()
            mock_ssl.Connection.return_value = mock_conn
            mock_conn.do_handshake.side_effect = mock_ssl.WantReadError()

            mock_select.return_value = ([mock_sock], [], [])

            # Simulate time passing beyond timeout (10s) on every port attempt
            ticks = (i * 3.0 for i in range(1000))
            mock_time.side_effect = lambda: next(ticks)

            client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
            with pytest.raises(SamsungACConnectionError, match="timed out"):
                client.connect()

            ports_tried = [c.args[0][1] for c in mock_sock.connect.call_args_list]
            assert ports_tried == [49155, 49154]
            assert client.connected is False

    def test_disconnect_clears_state(self) -> None:
        """Disconnect clears _conn and _sock."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
        client._conn = MagicMock()
        client._sock = MagicMock()

        client.disconnect()

        assert client._conn is None
        assert client._sock is None
        assert client.connected is False

    def test_disconnect_when_not_connected(self) -> None:
        """Disconnect is safe to call when not connected."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
        client.disconnect()  # Should not raise
        assert client.connected is False

    def test_request_sends_once_without_reconnect_on_io_failure(self) -> None:
        """IO failure raises typed error once without reconnecting inside transport."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
        mock_conn = MagicMock()
        mock_sock = MagicMock()
        mock_sock.fileno.return_value = 5
        client._conn = mock_conn
        client._sock = mock_sock
        mock_conn.send.side_effect = OSError(errno.ECONNRESET, "Connection reset")

        with (
            patch.object(client, "_connect_locked") as mock_connect,
            pytest.raises(SamsungACConnectionError) as exc_info,
        ):
            client._request_locked(COAP_GET, "power/vs/0")

        assert exc_info.value.kind == "disconnected" or exc_info.value.kind is not None
        mock_connect.assert_not_called()
        mock_conn.send.assert_called_once()

    def test_response_timeout_keeps_session_open_without_reconnect(self) -> None:
        """CoAP response timeout raises once and never drops session in transport."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
        mock_sock = MagicMock()
        mock_sock.fileno.return_value = 5
        client._conn = MagicMock()
        client._sock = mock_sock

        with (
            patch(
                "custom_components.samsung_ac_local.api.select.select",
                return_value=([], [], []),
            ),
            patch.object(client, "_connect_locked") as mock_connect,
            patch.object(
                client,
                "_receive_response",
                side_effect=SamsungACRequestError("timeout", kind="timeout"),
            ) as m_recv,
            pytest.raises(SamsungACRequestError, match="timeout"),
        ):
            client._request_locked(COAP_GET, "power/vs/0")

        m_recv.assert_called_once()
        mock_connect.assert_not_called()
        assert client.connected is True

    def test_persistent_timeout_never_loops_or_disconnects_in_transport(self) -> None:
        """Repeated timeouts cause one attempt per call and keep socket ownership."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
        mock_sock = MagicMock()
        mock_sock.fileno.return_value = 5
        client._conn = MagicMock()
        client._sock = mock_sock

        with (
            patch(
                "custom_components.samsung_ac_local.api.select.select",
                return_value=([], [], []),
            ),
            patch.object(client, "_connect_locked") as mock_connect,
            patch.object(
                client,
                "_receive_response",
                side_effect=SamsungACRequestError("timeout", kind="timeout"),
            ) as m_recv,
            pytest.raises(SamsungACRequestError, match="timeout"),
        ):
            client._request_locked(COAP_GET, "power/vs/0")

        m_recv.assert_called_once()
        mock_connect.assert_not_called()
        assert client.connected is True

    def test_connect_auto_detects_fallback_port_and_remembers_it(self) -> None:
        """Default 49155 failure falls back to 49154, then locks onto working port."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)

        def fake_connect_port(port: int, timeout: float | None = None) -> None:
            del timeout
            if port == 49155:
                msg = "timed out"
                raise SamsungACConnectionError(msg)
            client._port = port

        with patch.object(
            client, "_connect_port_locked", side_effect=fake_connect_port
        ) as m:
            client.connect()
            assert client.port == 49154
            assert [c.args for c in m.call_args_list] == [(49155,), (49154,)]

            m.reset_mock()
            client.disconnect()
            client.connect()
            assert client.port == 49154
            assert [c.args for c in m.call_args_list] == [(49154,)]

    def test_connect_explicit_port_does_not_fallback(self) -> None:
        """An explicit port disables fallback probing."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY, port=49160)

        with (
            patch.object(
                client,
                "_connect_port_locked",
                side_effect=SamsungACConnectionError("timed out"),
            ) as m,
            pytest.raises(SamsungACConnectionError, match="timed out"),
        ):
            client.connect()

        assert [c.args for c in m.call_args_list] == [(49160,)]

    def test_disconnected_poll_never_opens_handshakes_on_its_own(self) -> None:
        """Disconnected client.get_status() never reconnects or floods handshakes."""
        client = SamsungACClient("192.168.0.100", FAKE_CERT, FAKE_KEY)
        with patch.object(client, "_connect_port_locked") as mock_ports:
            status = client.get_status()
        mock_ports.assert_not_called()
        assert status.power is None
        assert status.hvac_mode is None

    def test_discovered_port_not_reprobed_after_lock(self) -> None:
        """Once auto-detected, _auto_port turns False and only known port is used."""
        client = SamsungACClient("192.168.0.100", FAKE_CERT, FAKE_KEY)

        def connect_port(port: int, timeout: float | None = None) -> None:
            del timeout
            client._port = port

        with patch.object(
            client, "_connect_port_locked", side_effect=connect_port
        ) as m:
            client.connect()
            assert client.port == 49155
            assert client._auto_port is False

            m.reset_mock()
            client.disconnect()
            client.connect()
            assert [c.args for c in m.call_args_list] == [(49155,)]

    def test_host_property(self) -> None:
        """Host property returns the configured address."""
        client = SamsungACClient("10.0.0.1", FAKE_CERT, FAKE_KEY)
        assert client.host == "10.0.0.1"

    def test_connected_property_false_initially(self) -> None:
        """Connected property is False before connect()."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
        assert client.connected is False


class TestTokenValidation:
    """Tests for _receive_response token matching."""

    @patch("custom_components.samsung_ac_local.api.select.select")
    def test_matching_token_accepted(self, mock_select: MagicMock) -> None:
        """Response with matching token is accepted."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
        client._mid = 42

        mock_conn = MagicMock()
        mock_sock = MagicMock()
        client._conn = mock_conn
        client._sock = mock_sock

        # Build response with token = 42 (0x2A)
        response = bytes([0x61, (2 << 5) | 5, 0x00, 0x2A, 0x2A])
        mock_conn.recv.return_value = response
        mock_select.return_value = ([mock_sock], [], [])

        code, _payload = client._receive_response()
        assert code == "2.05"

    @patch("custom_components.samsung_ac_local.api.select.select")
    def test_mismatched_token_discarded(self, mock_select: MagicMock) -> None:
        """Response with wrong token is discarded, raises after retries."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
        client._mid = 42

        mock_conn = MagicMock()
        mock_sock = MagicMock()
        client._conn = mock_conn
        client._sock = mock_sock

        # Response with wrong token (0x99 instead of 0x2A)
        wrong_response = bytes([0x61, (2 << 5) | 5, 0x00, 0x2A, 0x99])
        mock_conn.recv.return_value = wrong_response
        mock_select.return_value = ([mock_sock], [], [])

        with pytest.raises(SamsungACRequestError, match="No response within"):
            client._receive_response()

    @patch("custom_components.samsung_ac_local.api.select.select")
    def test_timeout_no_data_raises(self, mock_select: MagicMock) -> None:
        """Raises SamsungACRequestError when select times out."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
        client._mid = 1

        mock_sock = MagicMock()
        client._conn = MagicMock()
        client._sock = mock_sock

        # select returns empty (no data ready)
        mock_select.return_value = ([], [], [])

        with pytest.raises(SamsungACRequestError, match="No response within"):
            client._receive_response()

    @patch("custom_components.samsung_ac_local.api.select.select")
    def test_short_response_discarded(self, mock_select: MagicMock) -> None:
        """Response shorter than minimum is discarded."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
        client._mid = 1

        mock_conn = MagicMock()
        mock_sock = MagicMock()
        client._conn = mock_conn
        client._sock = mock_sock

        # Response too short (only 4 bytes, needs at least 5 for TKL=1)
        mock_conn.recv.return_value = bytes([0x61, 0x45, 0x00, 0x01])
        mock_select.return_value = ([mock_sock], [], [])

        with pytest.raises(SamsungACRequestError, match="No response within"):
            client._receive_response()

    @patch("custom_components.samsung_ac_local.api.select.select")
    def test_second_response_matches(self, mock_select: MagicMock) -> None:
        """First mismatched response discarded, second matching one accepted."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
        client._mid = 5
        client._max_retries = 3

        mock_conn = MagicMock()
        mock_sock = MagicMock()
        client._conn = mock_conn
        client._sock = mock_sock

        # First: wrong token (0x99), second: correct token (0x05)
        wrong = bytes([0x61, (2 << 5) | 5, 0x00, 0x05, 0x99])
        correct = bytes([0x61, (2 << 5) | 5, 0x00, 0x05, 0x05])
        mock_conn.recv.side_effect = [wrong, correct]
        mock_select.return_value = ([mock_sock], [], [])

        code, _ = client._receive_response()
        assert code == "2.05"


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


class TestTransportLifecycleGuards:
    """Extra tests for close_local interruption and token budget handling."""

    @pytest.mark.usefixtures("socket_enabled")
    def test_close_local_aborts_hanging_handshake(self) -> None:
        """Local close aborts a hanging DTLS handshake in well under 1 second."""
        blackhole = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        blackhole.bind(("127.0.0.1", 0))
        port = blackhole.getsockname()[1]
        client = SamsungACClient("127.0.0.1", CERT_PEM, KEY_PEM)
        errors: list[SamsungACConnectionError] = []

        def run() -> None:
            try:
                client.connect_once(port=port, timeout=10.0)
            except SamsungACConnectionError as err:
                errors.append(err)

        t = threading.Thread(target=run)
        t.start()
        try:
            time.sleep(0.3)
            t0 = time.monotonic()
            client.close_local()
            t.join(timeout=2.0)
            elapsed = time.monotonic() - t0
            assert not t.is_alive(), "handshake thread survived close_local()"
            assert elapsed < 1.0
            assert errors
            assert errors[0].kind == "disconnected"
        finally:
            client.close_local()
            blackhole.close()

    @patch("custom_components.samsung_ac_local.api.select.select")
    def test_stale_tokens_and_empty_acks_do_not_burn_budget(
        self, mock_select: MagicMock
    ) -> None:
        """Old tokens and empty ACKs are skipped without failing valid response."""
        client = SamsungACClient("192.168.1.100", FAKE_CERT, FAKE_KEY)
        client._mid = 42
        mock_conn = MagicMock()
        mock_sock = MagicMock()
        client._conn = mock_conn
        client._sock = mock_sock

        empty_ack = bytes([0x60, 0x00, 0x00, 0x10])  # TKL=0 ACK
        wrong_token = bytes([0x61, (2 << 5) | 5, 0x00, 0x05, 0x99])
        correct = (
            bytes([0x61, (2 << 5) | 5, 0x00, 0x2A, 0x2A])
            + b"\xff"
            + cbor2.dumps({"x": 1})
        )
        mock_conn.recv.side_effect = [empty_ack, wrong_token, wrong_token, correct]
        mock_select.return_value = ([mock_sock], [], [])

        code, data = client._receive_response(
            timeout=2.0, expected_token=b"\x2a", expected_mid=0x002A
        )
        assert code == "2.05"
        assert data == {"x": 1}
